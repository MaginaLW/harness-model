"""Pure preparation and freshness checks for independent approval types."""

from __future__ import annotations

import re
import stat
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from aiflow import (
    contracts,
    errors,
    git_context,
    review,
    review_service,
    specification,
    state,
    task_limits,
)
from aiflow.decision_units import parse_decision_units
from aiflow.evidence import V2_FINAL, validate_v2_snapshot
from aiflow.freshness import current_classification_input_digest
from aiflow.policy import PolicyBundle, is_node_policy, is_node_policy_candidate, load_policy_bundle
from aiflow.review_service import latest_review_assessment
from aiflow.storage import (
    atomic_write_json,
    canonical_json_bytes,
    canonical_sha256,
    is_reparse_or_symlink,
    read_json_object,
    read_spec_text,
    read_task_approvals,
    read_task_json,
    read_utf8_text,
    resolve_task_path,
)
from aiflow.task_service import (
    TaskRecord,
    complete_pending_marker_commit,
    load_task_record,
    persist_event_and_task,
    read_task_record_strict,
    require_task_progress,
)
from aiflow.verifier_service import (
    build_verifier_context,
    current_implementer_actor,
    load_verifier_context,
    validate_verifier_actor,
    validate_verifier_context_current,
)

if TYPE_CHECKING:
    from aiflow.mutation_evidence import TargetedMutationFacts
    from aiflow.node_execution import NodeEvidenceFacts

_persist_event_and_task = persist_event_and_task
ApprovalType = Literal["spec", "code", "action"]
_APPROVAL_STATES: Mapping[ApprovalType, str | None] = {
    "spec": "WAITING_FOR_SPEC_REVIEW",
    "code": "WAITING_FOR_FINAL_REVIEW",
    "action": None,
}
APPROVAL_MARKER = "approval_pending.json"
_HEX64 = re.compile(r"[0-9a-f]{64}")


def consume_targeted_mutation_evidence(
    repository_root: Path, task_id: str, ev: Mapping[str, object]
) -> "TargetedMutationFacts":
    """Lazily delegate to the shared consumer without an import cycle."""
    from aiflow.mutation_evidence import consume_targeted_mutation_evidence as consume_mutation

    return consume_mutation(repository_root, task_id, ev)


@dataclass(frozen=True)
class ApprovalContext:
    """Version facts an approval must bind before persistence."""

    task_id: str
    decision_unit_id: str
    task_state: str
    spec_sha256: str
    policy_sha256: str
    base_commit: str
    subject_commit: str
    action_sha256: str | None = None


@dataclass(frozen=True)
class ApprovalPreparation:
    """Schema-valid approval record and optional action metadata for its event."""

    record: Mapping[str, object]
    action: Mapping[str, object] | None


@dataclass(frozen=True)
class ApprovalResult:
    """Persisted current approvals and the optional new audit event."""

    task: Mapping[str, object]
    approvals: tuple[Mapping[str, object], ...]
    event: Mapping[str, object] | None


def _need(
    cond: bool, msg: str, code: str, cls: type[errors.AiflowError] = errors.ContractError
) -> None:
    if not cond:
        raise cls(msg, code=code)


def _nonempty(value: str, code: str) -> str:
    norm = value.strip()
    _need(bool(norm), "Approval input is required", code)
    return norm


def parse_utc_iso(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise errors.ContractError(
            "Invalid timestamp", code="APPROVAL_TIMESTAMP_INVALID"
        ) from error
    _need(parsed.tzinfo is not None, "Invalid timestamp", "APPROVAL_TIMESTAMP_INVALID")
    return parsed.astimezone(timezone.utc)


def validate_action_file(
    action_file: Mapping[str, object], *, subject_commit: str, now: str | None = None
) -> Mapping[str, object]:
    """Validate exact, single-use action authorization data without executing it."""
    allowed = {
        "decision_unit_id",
        "classification_input_sha256",
        "action_type",
        "target",
        "parameter_summary",
        "parameters_summary",
        "subject_commit",
        "conditions",
        "expires_at",
        "single_use",
    }
    _need(not (set(action_file) - allowed), "Unknown action fields", "ACTION_FILE_INVALID")
    conflict = (
        "parameter_summary" in action_file
        and "parameters_summary" in action_file
        and action_file["parameter_summary"] != action_file["parameters_summary"]
    )
    _need(not conflict, "Parameter summaries conflict", "ACTION_FILE_INVALID")
    val: dict[str, object] = {
        k: action_file.get(k)
        for k in (
            "action_type",
            "target",
            "subject_commit",
            "conditions",
            "expires_at",
            "single_use",
        )
    }
    val["parameter_summary"] = action_file.get(
        "parameter_summary", action_file.get("parameters_summary")
    )
    for k in ("decision_unit_id", "classification_input_sha256"):
        if k in action_file:
            val[k] = action_file[k]
    for k in ("action_type", "target", "parameter_summary", "subject_commit", "expires_at"):
        f = val[k]
        _need(
            isinstance(f, str) and bool(f.strip()), "Incomplete action file", "ACTION_FILE_INVALID"
        )
    _need(val["subject_commit"] == subject_commit, "Subject mismatch", "ACTION_SUBJECT_MISMATCH")
    conds = val["conditions"]
    _need(
        isinstance(conds, list) and all(isinstance(c, str) and bool(c.strip()) for c in conds),
        "Invalid conditions",
        "ACTION_FILE_INVALID",
    )
    assert isinstance(conds, list)
    _need(val["single_use"] is True, "Must be single use", "ACTION_SINGLE_USE_REQUIRED")
    du, csha = val.get("decision_unit_id"), val.get("classification_input_sha256")
    _need(
        du is None or (isinstance(du, str) and re.fullmatch(r"DU-[0-9]{3,}", du) is not None),
        "Invalid unit",
        "ACTION_FILE_INVALID",
    )
    _need(
        csha is None or (isinstance(csha, str) and _HEX64.fullmatch(csha) is not None),
        "Invalid cls sha",
        "ACTION_FILE_INVALID",
    )
    exp = parse_utc_iso(str(val["expires_at"]))
    _need(now is None or exp > parse_utc_iso(now), "Action expired", "ACTION_APPROVAL_EXPIRED")
    return {**val, "conditions": list(conds)}


def canonical_action_sha256(action: Mapping[str, object]) -> str:
    """Return the approval-bound digest of one normalized action."""
    try:
        return canonical_sha256(action)
    except (TypeError, ValueError) as error:
        raise errors.ContractError("Invalid action file", code="ACTION_FILE_INVALID") from error


def prepare_approval(
    *,
    approval_type: ApprovalType,
    context: ApprovalContext,
    actor: str,
    reason: str,
    approved_at: str,
    review_package: str | None = None,
    evidence_current: bool = False,
    worktree_governance_only: bool = False,
    subject_commit_current: bool = True,
    action_file: Mapping[str, object] | None = None,
    authorization_mode: str | None = None,
) -> ApprovalPreparation:
    """Prepare one independent, version-bound approval without writing it."""
    _need(approval_type in _APPROVAL_STATES, "Unsupported approval type", "APPROVAL_TYPE_INVALID")
    exp_st = _APPROVAL_STATES[approval_type]
    _need(
        exp_st is None or context.task_state == exp_st,
        "Invalid state",
        "APPROVAL_STATE_INVALID",
        errors.StateTransitionError,
    )
    n_act, n_rsn = (
        _nonempty(actor, "APPROVAL_ACTOR_INVALID"),
        _nonempty(reason, "APPROVAL_REASON_REQUIRED"),
    )
    parse_utc_iso(approved_at)
    if approval_type == "code":
        _need(review_package is not None, "Review package missing", "CODE_REVIEW_PACKAGE_MISSING")
        assert review_package is not None
        review.validate_review_package(review_package)
        _need(evidence_current, "Evidence stale", "CODE_EVIDENCE_STALE")
        _need(worktree_governance_only, "Worktree dirty", "CODE_WORKTREE_DIRTY")
        _need(subject_commit_current, "Subject stale", "CODE_SUBJECT_STALE")
    action = None
    if approval_type == "action":
        _need(action_file is not None, "Action file required", "ACTION_FILE_REQUIRED")
        assert action_file is not None
        action = validate_action_file(
            action_file, subject_commit=context.subject_commit, now=approved_at
        )
    raw: dict[str, object] = {
        "schema_version": "1.0",
        "task_id": context.task_id,
        "decision_unit_id": context.decision_unit_id,
        "approval_type": approval_type,
        "actor": n_act,
        "reason": n_rsn,
        "spec_sha256": context.spec_sha256,
        "policy_sha256": context.policy_sha256,
        "base_commit": context.base_commit,
        "subject_commit": context.subject_commit,
        "approved_at": approved_at,
    }
    if authorization_mode is not None:
        _need(
            authorization_mode in {"direct_human", "standing_delegation"},
            "Invalid auth mode",
            "APPROVAL_AUTHORIZATION_MODE_INVALID",
        )
        raw["authorization_mode"] = authorization_mode
    if action is not None:
        raw.update(
            action_sha256=canonical_action_sha256(action),
            expires_at=action["expires_at"],
            single_use=True,
        )
    contracts.require_valid_contract("approval", raw)
    return ApprovalPreparation(record=raw, action=action)


def approval_is_current(
    approval: Mapping[str, object], context: ApprovalContext, *, now: str | None = None
) -> bool:
    """Check immutable version bindings; approval type remains a caller-specific gate."""
    try:
        contracts.require_valid_contract("approval", dict(approval))
    except errors.ContractError:
        return False
    fields = {
        "task_id": context.task_id,
        "decision_unit_id": context.decision_unit_id,
        "spec_sha256": context.spec_sha256,
        "policy_sha256": context.policy_sha256,
        "base_commit": context.base_commit,
    }
    if approval.get("approval_type") != "spec":
        fields["subject_commit"] = context.subject_commit
    cur = all(approval.get(k) == v for k, v in fields.items())
    if approval.get("approval_type") == "action":
        exp = approval.get("expires_at")
        if not isinstance(exp, str):
            return False
        try:
            unexpired = parse_utc_iso(exp) > parse_utc_iso(now or state.utc_timestamp())
        except errors.ContractError:
            return False
        return (
            cur
            and unexpired
            and context.action_sha256 is not None
            and approval.get("action_sha256") == context.action_sha256
        )
    return cur


def matching_approval(
    approvals: Sequence[Mapping[str, object]],
    *,
    approval_type: ApprovalType,
    context: ApprovalContext,
) -> Mapping[str, object] | None:
    """Return the first current approval of the requested independent type."""
    return next(
        (
            a
            for a in approvals
            if a.get("approval_type") == approval_type and approval_is_current(a, context)
        ),
        None,
    )


def _load_record(root: Path, tid: str, *, node_policy: bool) -> TaskRecord:
    if node_policy:
        record = read_task_record_strict(root, tid)
        task_limits.require_progress(record.task, record.events)
        return record
    require_task_progress(root, tid)
    return load_task_record(root, tid)


def _load_trusted_policy(repository_root: Path) -> tuple[PolicyBundle, bool]:
    bundle = load_policy_bundle(repository_root)
    node_pol = is_node_policy_candidate(bundle.documents)
    _need(
        not node_pol or is_node_policy(bundle),
        "Node Policy cannot be trusted",
        "POLICY_NODE_INVALID",
    )
    return bundle, node_pol


def _load_approvals(root: Path, tid: str) -> list[dict[str, Any]]:
    return read_task_approvals(root, tid, code="APPROVAL_RECORD_INVALID")


def _remove_marker(path: Path) -> None:
    path.unlink(missing_ok=True)


def _governance_only(root: Path, tid: str, subject_commit: str) -> bool:
    ctx = git_context.collect_git_context(root)
    prefix = f".ai/tasks/{tid}/"
    if any(p != prefix.rstrip("/") and not p.startswith(prefix) for p in ctx.dirty_paths):
        return False
    try:
        res = subprocess.run(
            ["git", "diff", "--name-only", "-z", f"{subject_commit}..{ctx.head}"],
            cwd=root,
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise errors.ContractError("Git error", code="APPROVAL_GIT_INVALID") from error
    _need(res.returncode == 0, "Git error", "APPROVAL_GIT_INVALID")
    try:
        paths = [p for p in res.stdout.decode("utf-8").split("\0") if p]
    except UnicodeDecodeError as error:
        raise errors.ContractError("Git error", code="APPROVAL_GIT_INVALID") from error
    return all(p.startswith(prefix) for p in paths)


def _v2_checks(pol: PolicyBundle) -> list[Mapping[str, object]]:
    levels = pol.documents["verification-levels.yaml"].get("levels")
    if not isinstance(levels, list):
        return []
    checks: object = next(
        (lvl.get("checks") for lvl in levels if isinstance(lvl, Mapping) and lvl.get("id") == "V2"),
        [],
    )
    return [c for c in checks if isinstance(c, Mapping)] if isinstance(checks, list) else []


def _check_node_ev(
    root: Path,
    tid: str,
    val: Mapping[str, object],
    pol: PolicyBundle,
    events: Sequence[Mapping[str, object]],
    v2_checks: Sequence[Mapping[str, object]],
) -> tuple[bool, str | None]:
    from aiflow.node_execution import recheck_node_evidence

    _need(is_node_policy(pol), "Node Policy invalid", "POLICY_NODE_INVALID")
    nf = recheck_node_evidence(root, tid, val)
    cur = nf.current and nf.passed
    if val.get("verification_level") == "V2":
        cur = cur and _v2_evidence_current(
            root, tid, val, events=events, policy_checks=v2_checks, node_facts=nf
        )
    return cur, nf.evidence_sha256


def _evidence(
    repository_root: Path,
    task_id: str,
    *,
    task: Mapping[str, object],
    classification: Mapping[str, object],
    spec_sha256: str,
    policy: PolicyBundle,
    review_ids: set[str],
    events: Sequence[Mapping[str, object]],
    policy_checks: Sequence[Mapping[str, object]],
) -> tuple[bool, str | None, Mapping[str, object] | None]:
    root, tid, cls, pol = repository_root, task_id, classification, policy
    if not resolve_task_path(root, tid, "evidence.json").is_file():
        return False, None, None
    val = read_task_json(root, tid, "evidence.json", contract_name="evidence")
    if not isinstance(val, Mapping):
        return False, None, None
    if is_node_policy_candidate(pol.documents):
        cur, sha = _check_node_ev(root, tid, val, pol, events, policy_checks)
        return cur, sha, val
    checks = val.get("checks")
    cur = (
        val.get("task_id") == tid
        and all(
            val.get(k) == task.get(k)
            for k in ("repository_id", "branch", "base_commit", "subject_commit")
        )
        and val.get("spec_sha256") == spec_sha256
        and val.get("policy_sha256") == pol.sha256
        and val.get("classification_input_sha256") == cls.get("classification_input_sha256")
        and val.get("verification_level") == cls.get("effective_verification_level")
        and val.get("conclusion") == "passed"
        and isinstance(checks, list)
        and any(isinstance(c, Mapping) and c.get("required") is True for c in checks)
        and all(
            isinstance(c, Mapping)
            and (c.get("required") is not True or c.get("status") == "passed")
            for c in checks
        )
        and isinstance(val.get("decision_unit_ids"), list)
        and review_ids.issubset(set(val["decision_unit_ids"]))
    )
    if val.get("schema_version") == "2.0":
        cur = cur and _v2_evidence_current(
            root, tid, val, events=events, policy_checks=policy_checks
        )
    return cur, canonical_sha256(val), val


def _v2_evidence_current(
    repository_root: Path,
    task_id: str,
    evidence: Mapping[str, object],
    *,
    events: Sequence[Mapping[str, object]],
    policy_checks: Sequence[Mapping[str, object]],
    node_facts: NodeEvidenceFacts | None = None,
) -> bool:
    """Require the V2 final facts that make local code approval meaningful."""
    if evidence.get("phase") != V2_FINAL or evidence.get("mode") != "local":
        return False
    try:
        validate_v2_snapshot(evidence)
        ver, digest = evidence.get("verifier_actor"), evidence.get("verifier_context_sha256")
        if not isinstance(ver, str) or not isinstance(digest, str):
            return False
        validate_verifier_actor(current_implementer_actor(events), ver)
        validate_verifier_context_current(
            load_verifier_context(repository_root, task_id, digest),
            build_verifier_context(repository_root, task_id),
        )
    except errors.ContractError:
        return False
    expected = {
        str(c.get("id"))
        for c in policy_checks
        if c.get("required") is True and isinstance(c.get("id"), str)
    }
    checks = evidence.get("checks")
    if not isinstance(checks, list):
        return False
    by_id = {
        str(c.get("check_id")): c
        for c in checks
        if isinstance(c, Mapping) and isinstance(c.get("check_id"), str)
    }
    if len(by_id) != len(checks) or not expected.issubset(by_id):
        return False
    if any(by_id[identifier].get("status") != "passed" for identifier in expected):
        return False
    if evidence.get("schema_version") == "3.2":
        return (
            node_facts is not None
            and node_facts.current
            and node_facts.passed
            and node_facts.installed_mutation_facts is not None
            and node_facts.installed_mutation_facts.passed
        )
    return consume_targeted_mutation_evidence(repository_root, task_id, evidence).passed


def logical_identity(approval: Mapping[str, object]) -> str:
    return canonical_json_bytes({k: v for k, v in approval.items() if k != "approved_at"}).decode(
        "utf-8"
    )


def _marker_same(left: object, right: object) -> bool:
    try:
        return canonical_json_bytes(left, allow_nan=False) == canonical_json_bytes(
            right, allow_nan=False
        )
    except (TypeError, ValueError):
        return False


def _validate_node_approval_marker_envelope(
    marker: object,
    *,
    task_id: str,
    current_task: Mapping[str, object],
    current_events: Sequence[Mapping[str, object]],
    current_approvals: Sequence[Mapping[str, object]],
) -> tuple[Mapping[str, object], list[Mapping[str, object]]]:
    """Validate only the existing staged approval transaction, without I/O."""

    def inv(cond: bool) -> None:
        _need(cond, "Node approval marker is invalid", "APPROVAL_RECOVERY_INVALID")

    if not isinstance(marker, Mapping):
        inv(False)
        raise AssertionError
    inv_m = (
        set(marker) == {"schema_version", "task_id", "task", "event", "approvals"}
        and marker["schema_version"] == "1.0"
        and marker["task_id"] == task_id
    )
    inv(inv_m)
    task, event, final = marker["task"], marker["event"], marker["approvals"]
    inv(isinstance(task, Mapping) and isinstance(event, Mapping) and isinstance(final, list))
    assert isinstance(task, Mapping) and isinstance(event, Mapping) and isinstance(final, list)
    contracts.require_valid_contract("task", task)
    contracts.require_valid_contract("event", event)
    pl, seq = event.get("payload"), event.get("sequence")
    inv(isinstance(pl, Mapping) and type(seq) is int)
    assert isinstance(pl, Mapping) and isinstance(seq, int)
    kind = pl.get("approval_type")
    exp_event = {"spec": "spec_approved", "code": "code_approved", "action": "approval_recorded"}
    inv(isinstance(kind, str) and kind in exp_event)
    exp_fields = {"approval_type", "approvals"} | (
        {"structured_review"} if kind != "action" else set()
    )
    additions = pl.get("approvals")
    pl_ok = (
        set(pl) == exp_fields
        and event.get("event_type") == exp_event[str(kind)]
        and isinstance(additions, list)
        and bool(additions)
        and len(final) >= len(additions)
    )
    inv(pl_ok)
    assert isinstance(additions, list)
    if seq == len(current_events) + 1:
        history = [*current_events, event]
        exp_task = {
            **current_task,
            "current_state": event.get("to_state"),
            "updated_at": event.get("occurred_at"),
        }
    else:
        same_ev = (
            bool(current_events)
            and seq == len(current_events)
            and _marker_same(event, current_events[-1])
            and _marker_same(current_approvals, final)
        )
        inv(same_ev)
        history, exp_task = list(current_events), dict(current_task)
    state.assert_task_matches_events(task, history)
    inv(_marker_same(task, exp_task))
    for app in [*final, *current_approvals, *additions]:
        inv(isinstance(app, Mapping))
        assert isinstance(app, Mapping)
        contracts.require_valid_contract("approval", app)
    prefix = final[: -len(additions)]
    ok = (
        _marker_same(final[-len(additions) :], additions)
        and (_marker_same(current_approvals, prefix) or _marker_same(current_approvals, final))
        and len({logical_identity(i) for i in final}) == len(final)
    )
    inv(ok)
    candidates: list[Mapping[str, object]] = []
    for app in additions:
        inv(
            isinstance(app, Mapping)
            and app.get("approval_type") == kind
            and app.get("task_id") == task_id
            and app.get("actor") == event.get("actor")
        )
        assert isinstance(app, Mapping)
        candidates.append(app)
    return pl, candidates


def validate_node_code_approval_marker(
    marker: object,
    *,
    task_id: str,
    current_task: Mapping[str, object],
    current_events: Sequence[Mapping[str, object]],
    current_approvals: Sequence[Mapping[str, object]],
    policy_sha256: str,
    classification_sha256: str,
    evidence_sha256: str,
    implementation_review: Mapping[str, object],
    review_context: Mapping[str, object],
    review_unit_ids: set[str],
    verification_snapshot_sha256: str | None = None,
) -> None:
    """Check a current code marker using existing replay/review facts; never recover it."""

    def stale(cond: bool) -> None:
        _need(cond, "Node code marker is stale", "APPROVAL_RECOVERY_INVALID")

    pl, candidates = _validate_node_approval_marker_envelope(
        marker,
        task_id=task_id,
        current_task=current_task,
        current_events=current_events,
        current_approvals=current_approvals,
    )
    ref = pl.get("structured_review")
    ref_ok = (
        pl.get("approval_type") == "code"
        and isinstance(ref, Mapping)
        and set(ref) == {"review_id", "revision", "review_stage", "context_sha256"}
        and type(ref.get("revision")) is int
        and ref.get("review_stage") == "implementation"
        and bool(review_unit_ids)
    )
    stale(ref_ok)
    assert isinstance(ref, Mapping)
    stale(
        all(
            _marker_same(ref.get(k), implementation_review.get(k))
            for k in ("review_id", "revision", "review_stage", "context_sha256")
        )
    )
    selected = review_service.latest_review_event_from_log(
        current_events, "implementation", strict_code="APPROVAL_RECOVERY_INVALID"
    )
    stale(selected == (ref["review_id"], ref["revision"]))
    review_service.validate_review_record(implementation_review, review_context)
    stale(review_service.review_is_approvable(implementation_review))
    exp_ctx: dict[str, object] = {
        "task_id": task_id,
        "review_stage": "implementation",
        "repository_id": current_task.get("repository_id"),
        "branch": current_task.get("branch"),
        "base_commit": current_task.get("base_commit"),
        "subject_commit": current_task.get("subject_commit"),
        "spec_sha256": current_task.get("frozen_spec_sha256"),
        "policy_sha256": policy_sha256,
        "classification_input_sha256": classification_sha256,
        "evidence_sha256": evidence_sha256,
    }
    if verification_snapshot_sha256 is not None:
        stale(_HEX64.fullmatch(verification_snapshot_sha256) is not None)
        exp_ctx.pop("evidence_sha256")
        exp_ctx.update(
            schema_version="2.0", verification_snapshot_sha256=verification_snapshot_sha256
        )
    stale(all(_marker_same(review_context.get(k), v) for k, v in exp_ctx.items()))
    ctx_units = review_context.get("decision_unit_ids")
    u_ok = (
        isinstance(ctx_units, list)
        and review_unit_ids.issubset(set(ctx_units))
        and {c.get("decision_unit_id") for c in candidates} == review_unit_ids
        and len(candidates) == len(review_unit_ids)
    )
    stale(u_ok)
    exp_app = {
        "approval_type": "code",
        "task_id": task_id,
        "base_commit": current_task.get("base_commit"),
        "subject_commit": current_task.get("subject_commit"),
        "spec_sha256": current_task.get("frozen_spec_sha256"),
        "policy_sha256": policy_sha256,
        "evidence_sha256": evidence_sha256,
    }
    stale(all(_marker_same(c.get(k), v) for c in candidates for k, v in exp_app.items()))


_validate_node_code_approval_marker = validate_node_code_approval_marker


def _complete_marker(root: Path, tid: str) -> ApprovalResult:
    pol, node_pol = _load_trusted_policy(root)
    marker_path = resolve_task_path(root, tid, APPROVAL_MARKER)
    marker = read_task_json(root, tid, APPROVAL_MARKER)
    st_err = errors.StorageError
    _need(
        isinstance(marker, dict) and marker.get("task_id") == tid,
        "Invalid recovery marker",
        "APPROVAL_RECOVERY_INVALID",
        st_err,
    )
    assert isinstance(marker, dict)
    task, event, approvals = marker.get("task"), marker.get("event"), marker.get("approvals")
    _need(
        isinstance(task, dict) and isinstance(event, dict) and isinstance(approvals, list),
        "Incomplete recovery marker",
        "APPROVAL_RECOVERY_INVALID",
        st_err,
    )
    assert isinstance(task, dict) and isinstance(event, dict) and isinstance(approvals, list)
    contracts.require_valid_contract("task", task)
    contracts.require_valid_contract("event", event)
    for app in approvals:
        contracts.require_valid_contract("approval", app)
    cur_rec = _load_record(root, tid, node_policy=node_pol)
    _need(
        task["forbidden_actions"] == cur_rec.task["forbidden_actions"],
        "Approval recovery conflicts with task limits",
        "TASK_LIMITS_INVALID",
    )
    if node_pol:
        _validate_node_approval_marker_envelope(
            marker,
            task_id=tid,
            current_task=cur_rec.task,
            current_events=cur_rec.events,
            current_approvals=_load_approvals(root, tid),
        )
        pl = event.get("payload")
        _need(
            isinstance(pl, Mapping) and isinstance(pl.get("approvals"), list),
            "Invalid node marker",
            "APPROVAL_RECOVERY_INVALID",
        )
        assert isinstance(pl, Mapping) and isinstance(pl["approvals"], list)
        ev_digest = None
        if pl.get("approval_type") == "code":
            ev = read_task_json(root, tid, "evidence.json", contract_name="evidence")
            _need(isinstance(ev, Mapping), "Node evidence missing", "CODE_EVIDENCE_STALE")
            assert isinstance(ev, Mapping)
            ok, ev_digest = _check_node_ev(root, tid, ev, pol, cur_rec.events, _v2_checks(pol))
            _need(ok, "Node evidence stale", "CODE_EVIDENCE_STALE")
        for c in pl["approvals"]:
            c_ok = (
                isinstance(c, Mapping)
                and c.get("policy_sha256") == pol.sha256
                and c.get("spec_sha256") == cur_rec.task.get("frozen_spec_sha256")
                and c.get("base_commit") == cur_rec.task.get("base_commit")
                and (ev_digest is None or c.get("evidence_sha256") == ev_digest)
            )
            _need(c_ok, "Node marker stale", "APPROVAL_RECOVERY_INVALID")
    atomic_write_json(resolve_task_path(root, tid, "approvals.json"), approvals)
    res_task = complete_pending_marker_commit(
        root,
        tid,
        marker_path,
        task,
        event,
        record=cur_rec,
        persist_fn=_persist_event_and_task,
        unlink_fn=_remove_marker,
        conflict_msg="Approval recovery conflicts with task history",
        conflict_code="APPROVAL_RECOVERY_CONFLICT",
        unlink_msg="Approval completed but recovery marker remains",
        unlink_code="APPROVAL_MARKER_REMOVE_FAILED",
    )
    return ApprovalResult(res_task, tuple(approvals), event)


def approve_task(
    repository_root: Path,
    task_id: str,
    *,
    approval_type: ApprovalType,
    actor: str,
    reason: str,
    action_file: Path | None = None,
    authorization_mode: str | None = None,
) -> ApprovalResult:
    """Validate and persist one independent approval type without executing actions."""
    root, tid = repository_root, task_id
    _need(
        approval_type == "action" or action_file is None,
        "Action file disallowed",
        "ACTION_FILE_NOT_ALLOWED",
    )
    marker = resolve_task_path(root, tid) / APPROVAL_MARKER
    try:
        info = marker.lstat()
    except FileNotFoundError:
        info = None
    _need(
        info is None or (stat.S_ISREG(info.st_mode) and not is_reparse_or_symlink(info)),
        "Approval recovery marker is not a regular file",
        "APPROVAL_RECOVERY_INVALID",
    )
    pol, node_pol = _load_trusted_policy(root)
    if info is not None:
        return _complete_marker(root, tid)
    rec = _load_record(root, tid, node_policy=node_pol)
    spec_sha = rec.task.get("frozen_spec_sha256")
    _need(isinstance(spec_sha, str), "Frozen spec required", "APPROVAL_SPEC_NOT_FROZEN")
    assert isinstance(spec_sha, str)
    cur_spec = specification.specification_digest(
        read_spec_text(root, tid, code="APPROVAL_SPEC_READ_FAILED")
    )
    _need(cur_spec == spec_sha, "Spec is stale", "APPROVAL_SPEC_STALE")
    cls = read_task_json(root, tid, "classification.json", contract_name="classification")
    _need(
        isinstance(cls, dict),
        "Task document must be an object",
        "APPROVAL_CLASSIFICATION_INVALID",
    )
    assert isinstance(cls, dict)
    in_sha, synced = current_classification_input_digest(
        rec.task, parse_decision_units(rec.task), cls, rec.events
    )
    cls_ok = (
        cls.get("classification_input_sha256") == in_sha
        and cls.get("policy_sha256") == pol.sha256
        and (cls.get("subject_commit") == rec.task.get("subject_commit") or synced)
    )
    _need(cls_ok, "Classification is stale", "APPROVAL_CLASSIFICATION_STALE")
    entries = cls.get("classifications")
    assert isinstance(entries, list)
    review_ids = {
        str(e["decision_unit_id"])
        for e in entries
        if isinstance(e, Mapping) and e.get("route") == "REVIEW"
    }
    approved_at = state.utc_timestamp()
    rev_pkg, ev_cur, ev_sha, gov_only = None, False, None, True
    action_val: Mapping[str, object] | None = None
    structured_rev: review_service.ReviewAssessment | None = None
    if approval_type == "code":
        rev_pkg = read_utf8_text(
            resolve_task_path(root, tid, "review-package.md"),
            message="Review package missing",
            code="CODE_REVIEW_PACKAGE_MISSING",
        )
        ev_cur, ev_sha, ev_val = _evidence(
            root,
            tid,
            task=rec.task,
            classification=cls,
            spec_sha256=spec_sha,
            policy=pol,
            review_ids=review_ids,
            events=rec.events,
            policy_checks=_v2_checks(pol),
        )
        gov_only = _governance_only(root, tid, str(rec.task.get("subject_commit")))
        is_v2_ev = (
            isinstance(ev_val, Mapping)
            and ev_val.get("schema_version") in {"2.0", "3.2"}
            and ev_val.get("verification_level") == "V2"
        )
        snap = ev_val.get("verification_snapshot_sha256") if is_v2_ev and ev_val else None
        structured_rev = latest_review_assessment(
            root,
            tid,
            "implementation",
            decision_unit_ids=sorted(review_ids),
            evidence_sha256=ev_sha if snap is None else None,
            verification_snapshot_sha256=snap if isinstance(snap, str) else None,
        )
        if is_v2_ev and ev_val is not None:
            refs = ev_val.get("review_refs")
            _need(isinstance(refs, Mapping), "V2 review refs invalid", "CODE_EVIDENCE_STALE")
            assert isinstance(refs, Mapping)
            design = latest_review_assessment(
                root, tid, "design", decision_unit_ids=sorted(review_ids)
            )
            refs_ok = all(
                isinstance(ref, Mapping)
                and ref.get("review_id") == a.record.get("review_id")
                and ref.get("context_sha256") == a.record.get("context_sha256")
                for ref, a in (
                    (refs.get("design"), design),
                    (refs.get("implementation"), structured_rev),
                )
            )
            _need(refs_ok, "V2 review refs stale", "CODE_EVIDENCE_STALE")
    elif approval_type == "spec":
        structured_rev = latest_review_assessment(
            root, tid, "design", decision_unit_ids=sorted(review_ids)
        )
    action_du: str | None = None
    if approval_type == "action":
        _need(action_file is not None, "Action file required", "ACTION_FILE_REQUIRED")
        assert action_file is not None
        action_val = read_json_object(
            action_file,
            message="Unreadable action",
            code="ACTION_FILE_INVALID",
            error_cls=errors.StorageError,
        )
        mut_ok = (
            action_val.get("action_type") != "targeted_mutation_v2"
            or action_val.get("classification_input_sha256") == in_sha
        )
        _need(mut_ok, "Mutation cls mismatch", "ACTION_CLASSIFICATION_MISMATCH")
        raw_du = action_val.get("decision_unit_id")
        valid_dus = {
            u.get("decision_unit_id")
            for u in rec.task.get("decision_units", [])
            if isinstance(u, Mapping)
        }
        _need(
            isinstance(raw_du, str) and raw_du in valid_dus,
            "Action unit invalid",
            "ACTION_DECISION_UNIT_INVALID",
        )
        action_du = str(raw_du)
    target_ids = [action_du] if action_du else sorted(review_ids)
    _need(bool(target_ids), "No applicable decision unit", "APPROVAL_UNIT_MISSING")
    act_st = str(rec.task.get("current_state"))
    retry_tgt = {"spec": "READY_TO_IMPLEMENT", "code": "APPROVED_FOR_MERGE"}.get(approval_type)
    prep_st = (
        ("WAITING_FOR_SPEC_REVIEW" if approval_type == "spec" else "WAITING_FOR_FINAL_REVIEW")
        if act_st == retry_tgt
        else act_st
    )
    candidates: list[dict[str, object]] = []
    for du_id in target_ids:
        ctx_obj = ApprovalContext(
            tid,
            du_id,
            prep_st,
            spec_sha,
            pol.sha256,
            str(rec.task.get("base_commit")),
            str(rec.task.get("subject_commit")),
        )
        prep = prepare_approval(
            approval_type=approval_type,
            context=ctx_obj,
            actor=actor,
            reason=reason,
            approved_at=approved_at,
            review_package=rev_pkg,
            evidence_current=ev_cur,
            worktree_governance_only=gov_only,
            subject_commit_current=gov_only,
            action_file=action_val,
            authorization_mode=authorization_mode,
        )
        cand = dict(prep.record)
        if ev_sha is not None:
            cand["evidence_sha256"] = ev_sha
            contracts.require_valid_contract("approval", cand)
        candidates.append(cand)
    approvals = _load_approvals(root, tid)
    existing_ids = {logical_identity(a) for a in approvals}
    additions = [c for c in candidates if logical_identity(c) not in existing_ids]
    if approval_type in {"spec", "code"} and act_st == retry_tgt:
        _need(not additions, "Invalid state", "APPROVAL_STATE_INVALID", errors.StateTransitionError)
        return ApprovalResult(rec.task, tuple(approvals), None)
    if not additions and approval_type == "action":
        return ApprovalResult(rec.task, tuple(approvals), None)
    final_approvals = [*approvals, *additions]
    if approval_type == "action":
        event = state.create_record_event(
            rec.task,
            event_type="approval_recorded",
            actor=str(candidates[0]["actor"]),
            payload={"approval_type": approval_type, "approvals": additions},
            sequence=len(rec.events) + 1,
        )
        task = {**rec.task, "updated_at": event["occurred_at"]}
    else:
        tgt_st = "READY_TO_IMPLEMENT" if approval_type == "spec" else "APPROVED_FOR_MERGE"
        ev_type = "spec_approved" if approval_type == "spec" else "code_approved"
        pre = (
            {"spec_frozen", "spec_approval_valid"}
            if approval_type == "spec"
            else {"code_approval_valid"}
        )
        rev_pl = (
            {
                k: structured_rev.record[k]
                for k in ("review_id", "revision", "review_stage", "context_sha256")
            }
            if structured_rev is not None
            else None
        )
        event = state.create_transition_event(
            rec.task,
            target_state=tgt_st,
            event_type=ev_type,
            actor=str(candidates[0]["actor"]),
            payload={
                "approval_type": approval_type,
                "approvals": additions or candidates,
                "structured_review": rev_pl,
            },
            sequence=len(rec.events) + 1,
            satisfied_preconditions=pre,
        )
        task = {**rec.task, "current_state": tgt_st, "updated_at": event["occurred_at"]}
    contracts.require_valid_contract("task", task)
    atomic_write_json(
        marker,
        {
            "schema_version": "1.0",
            "task_id": tid,
            "task": task,
            "event": event,
            "approvals": final_approvals,
        },
    )
    return _complete_marker(root, tid)
