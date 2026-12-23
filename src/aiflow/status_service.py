"""Strictly read-only task status summaries."""

from __future__ import annotations

import json
import stat
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiflow import (
    errors,
    freshness,
    gate,
    git_context,
    policy,
    routing,
    scope,
    specification,
    state,
    storage,
)
from aiflow.decision_units import parse_decision_units
from aiflow.freshness import V2_CODE_APPROVAL_FACTS, evaluate_freshness
from aiflow.gate import classification_matches_policy
from aiflow.git_context import collect_git_context
from aiflow.policy import load_policy_bundle
from aiflow.storage import canonical_sha256, read_task_json, resolve_task_path
from aiflow.task_limits import PROGRESS_EVENTS, design_only
from aiflow.task_service import TaskRecord, read_task_record_strict

MISSING_BY_STATE: dict[str, tuple[str, ...]] = {
    "NEW": ("classification",),
    "CLASSIFIED": ("route_resolution",),
    "WAITING_FOR_ASK": ("ask_answer", "spec_frozen"),
    "WAITING_FOR_SPEC_REVIEW": ("spec_approval",),
    "READY_TO_IMPLEMENT": ("begin",),
    "BLOCKED": ("block_resolution",),
    "IMPLEMENTING": ("implementation_result",),
    "VERIFYING": ("verification_result",),
    "VERIFIED": ("final_route",),
    "FAILED": ("retry_reason_or_escalation",),
    "ESCALATED": ("escalation_resolution",),
    "WAITING_FOR_FINAL_REVIEW": ("code_approval",),
    "APPROVED_FOR_MERGE": ("external_merge",),
    "MERGED": (),
}
_ACTIVE_VERIFICATION_STATES = frozenset(
    {
        "IMPLEMENTING",
        "VERIFYING",
        "FAILED",
        "VERIFIED",
        "WAITING_FOR_FINAL_REVIEW",
        "APPROVED_FOR_MERGE",
    }
)
_RETRY_BOUNDARY_EVENTS = frozenset(
    {
        "implementation_started",
        "implementation_retried",
        "verification_started",
        "verification_restarted",
    }
)
_RUN_BOUNDARY_EVENTS = frozenset(
    {
        "implementation_started",
        "implementation_retried",
        "subject_commit_synchronized",
        "verification_started",
        "verification_restarted",
        "verification_passed",
        "verification_failed",
        "verification_checked",
    }
)


class _JsonReport:
    def to_dict(self) -> dict[str, Any]:
        raise NotImplementedError

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=True, sort_keys=True)


@dataclass(frozen=True)
class StatusSummary(_JsonReport):
    task_id: str
    goal: str
    repository_id: str
    current_state: str
    merge_readiness: str
    route: str
    verification_level: str
    next_events: tuple[str, ...]
    missing_conditions: tuple[str, ...]
    base_commit: str
    subject_commit: str | None
    observed_head: str
    worktree_dirty: bool
    dirty_paths: tuple[str, ...]
    classification: str
    approvals: str
    evidence: str
    merge_commit: str | None = field(default=None, repr=False)
    verification_run_state: str = field(default="not_applicable", kw_only=True)
    verification_drift_reason: str | None = field(default=None, kw_only=True)
    worktree_scope_paths: tuple[str, ...] | None = field(
        default=None, repr=False, compare=False, kw_only=True
    )
    policy_kind: str | None = field(default=None, repr=False, compare=False, kw_only=True)
    committed_scope_oos: tuple[str, ...] | None = field(
        default=(), repr=False, compare=False, kw_only=True
    )
    sync_ineligible_paths: tuple[str, ...] = field(
        default=(), repr=False, compare=False, kw_only=True
    )
    net_revert_to_subject: bool = field(default=False, repr=False, compare=False, kw_only=True)
    restored_untracked_paths: tuple[str, ...] = field(
        default=(), repr=False, compare=False, kw_only=True
    )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("merge_commit", None)
        d.pop("worktree_scope_paths", None)
        d.pop("policy_kind", None)
        d.pop("committed_scope_oos", None)
        d.pop("sync_ineligible_paths", None)
        d.pop("net_revert_to_subject", None)
        d.pop("restored_untracked_paths", None)
        for k in ("next_events", "missing_conditions", "dirty_paths"):
            d[k] = list(d[k])
        return d

    def to_text(self) -> str:
        freshness = f"{self.classification} / {self.approvals} / {self.evidence}"
        if self.current_state == "MERGED":
            freshness += " (historical — task MERGED)"
        lines = [
            f"Task: {self.task_id}",
            f"Goal: {self.goal}",
            f"State: {self.current_state}",
        ]
        if self.current_state == "MERGED" and self.merge_commit:
            lines.append(f"Merge commit: {self.merge_commit}")
        lines.extend(
            (
                f"Merge readiness: {self.merge_readiness}",
                f"Route / verification: {self.route} / {self.verification_level}",
                f"Next events: {', '.join(self.next_events) or 'none'}",
                f"Missing: {', '.join(self.missing_conditions) or 'none'}",
                f"Subject / observed HEAD: {self.subject_commit} / {self.observed_head}",
                f"Worktree dirty: {str(self.worktree_dirty).lower()}",
                f"Classification / approvals / evidence: {freshness}",
                "Verification run: "
                + self.verification_run_state
                + (
                    f" ({self.verification_drift_reason})" if self.verification_drift_reason else ""
                ),
            )
        )
        return "\n".join(lines)


def _read_optional_dict(
    root: Path, tid: str, filename: str, contract: str
) -> tuple[dict[str, Any] | None, bool]:
    if not resolve_task_path(root, tid, filename).is_file():
        return None, False
    try:
        val = read_task_json(root, tid, filename, contract_name=contract)
    except errors.AiflowError:
        return None, True
    return (val, False) if isinstance(val, dict) else (None, True)


def _classification(
    repository_root: Path, task_id: str
) -> tuple[str, str, dict[str, Any] | None, bool]:
    cls_val, cls_inv = _read_optional_dict(
        repository_root, task_id, "classification.json", "classification"
    )
    if cls_val is None:
        return (
            ("stale", "stale", None, True)
            if cls_inv
            else ("not_available", "not_available", None, False)
        )
    r, v = cls_val.get("effective_route"), cls_val.get("effective_verification_level")
    if r not in routing.ROUTE_ORDER or v not in {"V0", "V1", "V2"}:
        return "stale", "stale", cls_val, True
    return str(r), str(v), cls_val, cls_inv


def _unit_ids(task: dict[str, Any]) -> list[str]:
    units = task.get("decision_units", [])
    return sorted(
        str(u["decision_unit_id"]) for u in units if isinstance(u, dict) and "decision_unit_id" in u
    )


def _apply_v2_facts(
    facts: dict[str, object],
    root: Path,
    tid: str,
    task: dict[str, Any],
    ev: dict[str, Any],
    events: tuple[dict[str, Any], ...],
    bundle: policy.PolicyBundle,
    node_facts: Any = None,
) -> None:
    facts.update(
        gate.v2_gate_facts(
            root,
            tid,
            ev,
            events=events,
            policy_checks=gate.policy_v2_checks(bundle),
            decision_unit_ids=_unit_ids(task),
            node_facts=node_facts,
        )
    )


def _net_subject_to_worktree_paths(
    root: Path, subject_commit: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return (definite_paths, restored_untracked_paths) between subject_commit and worktree."""
    diff_out = scope._run_git(root, ("diff", "--name-status", "-z", "--no-renames", subject_commit))
    parts = [p for p in diff_out.split(b"\0") if p]
    deleted: set[str] = set()
    other_tracked: set[str] = set()
    for i in range(0, len(parts) - 1, 2):
        code = parts[i]
        rel = scope.normalize_repository_path(parts[i + 1].decode("utf-8"))
        if code == b"D":
            deleted.add(rel)
        else:
            other_tracked.add(rel)
    untracked_out = scope._run_git(root, ("ls-files", "--others", "--exclude-standard", "-z"))
    untracked = {
        scope.normalize_repository_path(p) for p in untracked_out.decode("utf-8").split("\0") if p
    }
    ambiguous = deleted & untracked
    definite = (deleted - ambiguous) | other_tracked | (untracked - ambiguous)
    return tuple(sorted(definite)), tuple(sorted(ambiguous))


def _current_facts(
    repository_root: Path,
    task_id: str,
    task: dict[str, Any],
    *,
    observed_head: str,
    classification: dict[str, Any] | None,
    events: tuple[dict[str, Any], ...],
    context: git_context.GitContext | None = None,
    evidence: dict[str, Any] | None = None,
) -> dict[str, object]:
    """Collect the current public bindings once for every freshness consumer."""
    root, tid, cls = repository_root, task_id, classification
    facts: dict[str, object] = {
        **{k: task.get(k) for k in ("repository_id", "branch", "base_commit", "subject_commit")},
        "task_id": tid,
        "attestation_head": observed_head,
        "used_action_sha256s": (),
        "node_policy": True,
        "policy_kind": "unavailable",
        "now": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }
    try:
        bundle = load_policy_bundle(root)
        facts["policy_sha256"] = bundle.sha256
        cand = facts["node_policy"] = policy.is_node_policy_candidate(bundle.documents)
        if cand and not policy.is_node_policy(bundle):
            facts["policy_sha256"] = "unavailable"
        else:
            facts["policy_kind"] = (
                ("node_3_2" if bundle.policy_version == "3.2.0" else "node") if cand else "python"
            )
            if cls is not None:
                try:
                    facts["classification_policy_current"] = classification_matches_policy(
                        task, cls, bundle
                    )
                except errors.AiflowError:
                    facts["classification_policy_current"] = False
            if not cand and cls is not None and cls.get("effective_verification_level") == "V2":
                facts.update(dict.fromkeys(V2_CODE_APPROVAL_FACTS, False))
                if evidence is not None:
                    _apply_v2_facts(facts, root, tid, task, evidence, events, bundle)
    except errors.AiflowError:
        facts["policy_sha256"] = "unavailable"
    try:
        spec_txt = resolve_task_path(root, tid, "spec.md").read_text(encoding="utf-8")
        facts["spec_sha256"] = specification.specification_digest(spec_txt)
    except (OSError, UnicodeError):
        facts["spec_sha256"] = "unavailable"
    try:
        units = parse_decision_units(task)
        if cls is None:
            raise errors.ContractError("Classification is unavailable")
        facts["classification_input_sha256"], facts["subject_synchronized"] = (
            freshness.current_classification_input_digest(task, units, cls, events)
        )
    except errors.AiflowError:
        facts["classification_input_sha256"] = "unavailable"
    if cls is not None:
        facts["verification_level"] = cls.get("effective_verification_level")
    subj, base = task.get("subject_commit"), task.get("base_commit")
    gov_only = merge_scope = repo_ok = False
    worktree_non_gov = head_ahead_non_gov = subject_non_gov = False
    committed_scope_oos: tuple[str, ...] | None = ()
    sync_ineligible_paths: tuple[str, ...] = ()
    net_revert_to_subject = False
    restored_untracked_paths: tuple[str, ...] = ()
    allowed = task.get("allowed_scope")
    allowed_strs: tuple[str, ...] | None = (
        tuple(allowed)
        if isinstance(allowed, list)
        and allowed
        and all(isinstance(i, str) and i.strip() for i in allowed)
        else None
    )
    if context is not None and context.worktree_dirty:
        wt_scope = getattr(context, "worktree_scope_paths", None)
        wt_paths = wt_scope if wt_scope is not None else context.dirty_paths
        if not wt_paths:
            worktree_non_gov = True
        else:
            try:
                worktree_non_gov = not scope.assess_governance_only_scope(
                    wt_paths, task_id=tid, repository_root=root
                ).passed
            except errors.AiflowError:
                worktree_non_gov = True
    if isinstance(subj, str) and isinstance(base, str):
        try:
            paths = scope.collect_verification_changed_paths(
                root,
                base_commit=base,
                subject_commit=subj,
                head_commit=observed_head,
                worktree_paths=getattr(context, "worktree_scope_paths", None),
            )
            pending_sc = scope.assess_governance_only_scope(
                (*paths.attestation, *paths.worktree), task_id=tid, repository_root=root
            )
            gov_only = pending_sc.passed
            if not pending_sc.passed:
                if bool(paths.worktree):
                    definite, ambiguous = _net_subject_to_worktree_paths(root, subj)
                    def_sc = scope.assess_governance_only_scope(
                        definite, task_id=tid, repository_root=root
                    )
                    amb_sc = scope.assess_governance_only_scope(
                        ambiguous, task_id=tid, repository_root=root
                    )
                    if not any(not p.startswith(".ai/tasks/") for p in def_sc.out_of_scope):
                        if amb_sc.out_of_scope:
                            restored_untracked_paths = amb_sc.out_of_scope
                        elif def_sc.passed:
                            net_revert_to_subject = True
                        else:
                            sync_ineligible_paths = def_sc.out_of_scope
                elif not any(not p.startswith(".ai/tasks/") for p in pending_sc.out_of_scope):
                    sync_ineligible_paths = pending_sc.out_of_scope
            att_sc = scope.assess_governance_only_scope(
                paths.attestation, task_id=tid, repository_root=root
            )
            head_ahead_non_gov = observed_head != subj and not att_sc.passed
            subject_non_gov = (
                subj != base
                and not scope.assess_governance_only_scope(
                    paths.committed, task_id=tid, repository_root=root
                ).passed
            )
            comm_ok = (
                isinstance(allowed, list)
                and all(isinstance(i, str) for i in allowed)
                and scope.assess_scope(
                    paths.committed,
                    tuple(allowed),
                    task_id=tid,
                    repository_root=root,
                    cache_patterns=(),
                ).passed
            )
            cand_paths = tuple(dict.fromkeys((*paths.committed, *paths.attestation)))
            if cand_paths:
                committed_scope_oos = (
                    scope.assess_scope(
                        cand_paths,
                        allowed_strs,
                        task_id=tid,
                        repository_root=root,
                        cache_patterns=(),
                    ).out_of_scope
                    if allowed_strs is not None
                    else None
                )
            merge_scope = comm_ok and gov_only
        except errors.AiflowError:
            gov_only = merge_scope = False
            head_ahead_non_gov = observed_head != subj
            subject_non_gov = True
            committed_scope_oos = None
        if context is not None:
            try:
                repo_ok = (
                    context.repository_id == task.get("repository_id")
                    and context.branch == task.get("branch")
                    and git_context.commits_are_ancestral(
                        root, base_commit=base, subject_commit=subj, head_commit=observed_head
                    )
                )
            except errors.AiflowError:
                repo_ok = False
    elif subj is None and isinstance(base, str) and observed_head != base:
        try:
            paths = scope.collect_verification_changed_paths(
                root,
                base_commit=base,
                subject_commit=observed_head,
                head_commit=observed_head,
                worktree_paths=(),
            )
            head_ahead_non_gov = not scope.assess_governance_only_scope(
                paths.committed, task_id=tid, repository_root=root
            ).passed
            if paths.committed:
                committed_scope_oos = (
                    scope.assess_scope(
                        paths.committed,
                        allowed_strs,
                        task_id=tid,
                        repository_root=root,
                        cache_patterns=(),
                    ).out_of_scope
                    if allowed_strs is not None
                    else None
                )
        except errors.AiflowError:
            head_ahead_non_gov = True
            committed_scope_oos = None
    elif not isinstance(base, str):
        head_ahead_non_gov = observed_head != subj
    if context is not None and all(
        getattr(context, k, None) is not None for k in ("repository_id", "branch")
    ):
        facts["merge_repository_current"] = repo_ok
    facts.update(
        governance_only=gov_only,
        attestation_governance_only=gov_only,
        merge_scope_current=merge_scope,
        worktree_non_gov=worktree_non_gov,
        head_ahead_non_gov=head_ahead_non_gov,
        subject_non_gov=subject_non_gov,
        committed_scope_oos=committed_scope_oos,
        sync_ineligible_paths=sync_ineligible_paths,
        net_revert_to_subject=net_revert_to_subject,
        restored_untracked_paths=restored_untracked_paths,
    )
    return facts


def _evidence_status(value: dict[str, Any] | None, current: dict[str, object]) -> str:
    if value is None:
        return "not_available"
    if evaluate_freshness("evidence", value, current).status != "fresh":
        return "stale"
    if (
        value.get("schema_version") in {"2.0", "3.2"}
        and value.get("verification_level") == "V2"
        and value.get("phase") == "pre_implementation_review"
    ):
        return "awaiting_implementation_review_or_finalization"
    if current.get("verification_level") == "V2" and any(
        current.get(k) is not True for k in V2_CODE_APPROVAL_FACTS
    ):
        return "stale"
    return "passed"


def _approval_status(
    root: Path,
    tid: str,
    current: dict[str, object],
    evidence: dict[str, Any] | None,
    *,
    classification: dict[str, Any] | None,
    state: str,
) -> str:
    if not resolve_task_path(root, tid, "approvals.json").is_file():
        return "not_available"
    try:
        value = storage.read_task_approvals(root, tid)
    except errors.AiflowError:
        return "stale"
    if not value:
        return "not_available"
    ev_cur = _evidence_status(evidence, current) == "passed"
    ev_bind = (
        {"evidence_sha256": canonical_sha256(evidence), "evidence_current": ev_cur}
        if evidence is not None
        else {"evidence_current": False}
    )
    app_facts = {**current, **ev_bind}
    relevant = [i for i in value if i.get("approval_type") != "action"]
    if not relevant:
        return "not_applicable"
    if classification is None:
        return "stale"
    review_ids = {
        e["decision_unit_id"] for e in classification["classifications"] if e["route"] == "REVIEW"
    }
    if not review_ids:
        return "not_applicable"
    req = {"spec"} | (
        {"code"} if state in {"WAITING_FOR_FINAL_REVIEW", "APPROVED_FOR_MERGE", "MERGED"} else set()
    )
    covered: dict[str, set[str]] = {k: set() for k in req}
    for item in relevant:
        kind = item["approval_type"]
        if (
            kind in req
            and evaluate_freshness(
                "spec_approval" if kind == "spec" else "code_approval", item, app_facts
            ).status
            == "fresh"
        ):
            covered[kind].add(item["decision_unit_id"])
    return "current" if all(review_ids.issubset(c) for c in covered.values()) else "stale"


_artifact_digest = canonical_sha256


def _verification_event_facts(
    events: Sequence[Mapping[str, Any]],
) -> tuple[bool, bool, bool, bool]:
    retried_without_verify = False
    for ev in reversed(events):
        et = ev.get("event_type")
        if et in _RETRY_BOUNDARY_EVENTS:
            retried_without_verify = et == "implementation_retried"
            break
    synced_since_run = latest_run_passed = provisional_checked = False
    for ev in reversed(events):
        et = ev.get("event_type")
        if et in _RUN_BOUNDARY_EVENTS:
            synced_since_run = et == "subject_commit_synchronized"
            latest_run_passed = et == "verification_passed"
            provisional_checked = et == "verification_checked"
            break
    return retried_without_verify, synced_since_run, latest_run_passed, provisional_checked


def _verification_run_status(
    *,
    state: str,
    evidence: str,
    worktree_non_gov: bool,
    head_ahead_non_gov: bool,
    subject_non_gov: bool,
    retried_without_verify: bool,
    synced_since_run: bool,
    latest_run_passed: bool,
    provisional_checked: bool,
) -> tuple[str, str | None]:
    if state not in _ACTIVE_VERIFICATION_STATES:
        return "not_applicable", None
    if state == "VERIFYING":
        return "verifying", None
    if worktree_non_gov:
        return "not_started", "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE"
    if head_ahead_non_gov:
        return "not_started", "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT"
    if state == "FAILED":
        if synced_since_run:
            return "not_started", "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
        return "failed", None
    if state == "IMPLEMENTING":
        if subject_non_gov or synced_since_run or retried_without_verify or provisional_checked:
            return "not_started", "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
        return "no_changes", None
    if latest_run_passed and evidence == "awaiting_implementation_review_or_finalization":
        return "awaiting_finalization", None
    if latest_run_passed and evidence == "passed":
        return "passed", None
    return "not_started", "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"


def _merge_readiness(
    *,
    state: str,
    route: str,
    classification: str,
    approvals: str,
    evidence: str,
    policy_ready: bool = False,
    repository_ready: bool = False,
    scope_ready: bool = False,
) -> str:
    if state != "APPROVED_FOR_MERGE":
        return "not_applicable"
    if evidence == "awaiting_implementation_review_or_finalization":
        return "not_ready"
    cur = (
        classification == "fresh"
        and evidence == "passed"
        and policy_ready
        and repository_ready
        and scope_ready
        and (route != "REVIEW" or approvals == "current")
    )
    return "gate_required" if cur else "reverification_required"


def summarize_task(repository_root: Path, task_id: str) -> StatusSummary:
    """Build a status summary without changing task files or events."""
    root, tid = repository_root, task_id
    record: TaskRecord = read_task_record_strict(root, tid)
    task, ctx = record.task, collect_git_context(root)
    st_val = str(task["current_state"])
    route, ver_lvl, cls_val, cls_inv = _classification(root, tid)
    ev_val, ev_inv = _read_optional_dict(root, tid, "evidence.json", "evidence")
    current = _current_facts(
        root,
        tid,
        task,
        observed_head=ctx.head,
        classification=cls_val,
        events=record.events,
        context=ctx,
        evidence=ev_val,
    )
    cls_status = evaluate_freshness("classification", cls_val, current, invalid=cls_inv).status
    is_v2 = ver_lvl == "V2"
    node_v2 = current.get("node_policy") is True and is_v2
    if node_v2:
        current.update(dict.fromkeys(V2_CODE_APPROVAL_FACTS, False))
    elif is_v2:
        for k in V2_CODE_APPROVAL_FACTS:
            current.setdefault(k, False)
    if current.get("node_policy") is True and ev_val is not None:
        from aiflow.node_execution import recheck_node_evidence

        nf = recheck_node_evidence(root, tid, ev_val)
        current.update(
            node_evidence_current=nf.current,
            node_evidence_passed=nf.passed,
            node_evidence_sha256=nf.evidence_sha256,
            node_materials_sha256=nf.materials_sha256,
        )
        if node_v2 and nf.current and nf.passed:
            try:
                bundle = load_policy_bundle(root)
                if policy.is_node_policy(bundle) and bundle.policy_version == "3.2.0":
                    _apply_v2_facts(current, root, tid, task, ev_val, record.events, bundle, nf)
            except errors.AiflowError:
                pass
    ev_status = "stale" if ev_inv else _evidence_status(ev_val, current)
    app_status = _approval_status(root, tid, current, ev_val, classification=cls_val, state=st_val)
    readiness = _merge_readiness(
        state=st_val,
        route=route,
        classification=cls_status,
        approvals=app_status,
        evidence=ev_status,
        policy_ready=current.get("classification_policy_current") is True,
        repository_ready=current.get("merge_repository_current") is True,
        scope_ready=current.get("merge_scope_current") is True,
    )
    v2_code_ok = not is_v2 or all(current.get(k) is True for k in V2_CODE_APPROVAL_FACTS)
    stopped = st_val != "MERGED" and design_only(task, record.events)
    if stopped and st_val == "APPROVED_FOR_MERGE":
        readiness = "not_ready"
    next_events = tuple(
        sorted(
            r.event_type
            for (src, _), r in state.TRANSITIONS.items()
            if src == st_val
            and (r.event_type != "code_approved" or v2_code_ok)
            and not (stopped and r.event_type in PROGRESS_EVENTS)
        )
    )
    retried_no_v, synced_since_run, latest_passed, prov_checked = _verification_event_facts(
        record.events
    )
    v_state, v_reason = _verification_run_status(
        state=st_val,
        evidence=ev_status,
        worktree_non_gov=current.get("worktree_non_gov") is True,
        head_ahead_non_gov=current.get("head_ahead_non_gov") is True,
        subject_non_gov=current.get("subject_non_gov") is True,
        retried_without_verify=retried_no_v,
        synced_since_run=synced_since_run,
        latest_run_passed=latest_passed,
        provisional_checked=prov_checked,
    )
    missing = MISSING_BY_STATE[st_val]
    if v_state == "awaiting_finalization" and ev_val is not None:
        from aiflow.review_service import latest_review_assessment

        missing = ("implementation_review", "finalization")
        try:
            latest_review_assessment(
                root,
                tid,
                "implementation",
                decision_unit_ids=_unit_ids(task),
                verification_snapshot_sha256=ev_val["verification_snapshot_sha256"],
            )
        except errors.ContractError:
            pass
        else:
            missing = ("finalization",)
    elif readiness == "reverification_required":
        missing = ("reverification",)
    subj = str(task["subject_commit"]) if task.get("subject_commit") else None
    g, rid, base = str(task["goal"]), str(task["repository_id"]), str(task["base_commit"])
    merge_commit: str | None = None
    for ev in reversed(record.events):
        if ev.get("event_type") == "merge_recorded":
            payload = ev.get("payload")
            if isinstance(payload, dict):
                mc = payload.get("merge_commit")
                if isinstance(mc, str) and mc.strip():
                    merge_commit = mc.strip()
            break
    raw_committed_oos = current.get("committed_scope_oos")
    committed_oos: tuple[str, ...] | None = (
        tuple(str(p) for p in raw_committed_oos) if isinstance(raw_committed_oos, tuple) else None
    )
    raw_sync = current.get("sync_ineligible_paths")
    sync_ineligible = tuple(str(p) for p in raw_sync) if isinstance(raw_sync, tuple) else ()
    raw_restored = current.get("restored_untracked_paths")
    restored_untracked = (
        tuple(str(p) for p in raw_restored) if isinstance(raw_restored, tuple) else ()
    )
    return StatusSummary(
        *(tid, g, rid, st_val, readiness, route, ver_lvl, next_events, missing),
        *(base, subj, ctx.head, ctx.worktree_dirty, ctx.dirty_paths, cls_status, app_status),
        ev_status,
        merge_commit=merge_commit,
        verification_run_state=v_state,
        verification_drift_reason=v_reason,
        worktree_scope_paths=getattr(ctx, "worktree_scope_paths", None),
        policy_kind=str(current.get("policy_kind", "unavailable")),
        committed_scope_oos=committed_oos,
        sync_ineligible_paths=sync_ineligible,
        net_revert_to_subject=bool(current.get("net_revert_to_subject")),
        restored_untracked_paths=restored_untracked,
    )


@dataclass(frozen=True)
class TaskListEntry:
    """Summary of one materialized AI Flow task in ``aiflow list``."""

    task_id: str
    current_state: str
    goal: str
    branch: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TaskListReport(_JsonReport):
    """Strictly read-only listing of local AI Flow tasks and directory anomalies."""

    repository_id: str
    include_merged: bool
    states: tuple[str, ...]
    counts_by_state: dict[str, int]
    tasks: tuple[TaskListEntry, ...]
    incomplete_tasks: tuple[str, ...]
    logs_only_tasks: tuple[str, ...]
    schema_version: str = "1.0"
    kind: str = "aiflow-task-list"

    def to_dict(self) -> dict[str, Any]:
        counts = dict(sorted(self.counts_by_state.items()))
        return {
            **asdict(self),
            "states": list(self.states),
            "total_tasks": sum(counts.values()),
            "matched_tasks": len(self.tasks),
            "counts_by_state": counts,
            "tasks": [e.to_dict() for e in self.tasks],
            "incomplete_tasks": list(self.incomplete_tasks),
            "logs_only_tasks": list(self.logs_only_tasks),
        }

    def to_text(self) -> str:
        counts = dict(sorted(self.counts_by_state.items()))
        ctext = ", ".join(f"{s}={c}" for s, c in counts.items()) or "none"

        def _dw(text: str) -> int:
            total = 0
            for c in text:
                if unicodedata.combining(c) or unicodedata.category(c) in {"Mn", "Me", "Cf"}:
                    continue
                total += 2 if unicodedata.east_asian_width(c) in {"F", "W"} else 1
            return total

        def _pad(text: str, width: int) -> str:
            return text + " " * max(0, width - _dw(text))

        rows: list[str] = []
        if self.tasks:
            id_w = max(len(e.task_id) for e in self.tasks)
            st_w = max(len(e.current_state) + 2 for e in self.tasks)
            br_w = max(_dw(f"({e.branch})") for e in self.tasks)
            for e in self.tasks:
                id_tok = e.task_id.rjust(id_w)
                st_tok = f"[{e.current_state}]".ljust(st_w)
                br_tok = _pad(f"({e.branch})", br_w)
                goal = " ".join(e.goal.split())
                goal_txt = goal if len(goal) <= 76 else f"{goal[:73]}..."
                rows.append(f"- {id_tok} {st_tok} {br_tok} {goal_txt}")
        lines = [
            f"Repository: {self.repository_id}",
            f"Tasks: {len(self.tasks)} shown ({sum(counts.values())} total)",
            f"Counts by state: {ctext}",
            *(rows or ["No matching tasks."]),
        ]
        for label, vals in (
            ("Incomplete tasks", self.incomplete_tasks),
            ("Logs-only tasks", self.logs_only_tasks),
        ):
            if vals:
                lines.append(f"{label}: {', '.join(vals)}")
        return "\n".join(lines)


def _st_err(msg: str) -> errors.StorageError:
    return errors.StorageError(msg, code="STORAGE_READ_FAILED")


def _require_plain_entry(
    path: Path, message: str, *, is_dir: bool = True, allow_missing: bool = False
) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if allow_missing:
            return False
        raise _st_err(message) from None
    except OSError as error:
        raise _st_err(message) from error
    ok_kind = stat.S_ISDIR(info.st_mode) if is_dir else stat.S_ISREG(info.st_mode)
    if storage.is_reparse_or_symlink(info) or not ok_kind:
        raise _st_err(message)
    return True


def _sorted_children(path: Path, message: str) -> list[Path]:
    try:
        return sorted(path.iterdir(), key=lambda i: i.name)
    except OSError as error:
        raise _st_err(message) from error


def list_tasks(
    repository_root: Path, *, states: Sequence[str] | None = None, include_merged: bool = False
) -> TaskListReport:
    """Scan ``.ai/tasks/`` strictly read-only and summarize governed tasks."""
    root = repository_root
    if isinstance(states, str):
        raise errors.ContractError("State filter must be sequence", code="TASK_LIST_FILTER_INVALID")
    norm_states = tuple(dict.fromkeys(states or ()))
    if [s for s in norm_states if s not in state.ALL_STATES] or (include_merged and norm_states):
        raise errors.ContractError("Invalid state filter", code="TASK_LIST_FILTER_INVALID")
    repo_id = collect_git_context(root).repository_id
    if not _require_plain_entry(
        root / ".ai" / "tasks", "Task root must be plain dir", allow_missing=True
    ):
        storage.task_root(root)
        return TaskListReport(repo_id, include_merged, norm_states, {}, (), (), ())
    counts: dict[str, int] = {}
    matched, incomplete, logs_only, state_filter = [], [], [], set(norm_states)
    for entry in _sorted_children(storage.task_root(root), "Cannot list task root"):
        if storage.TASK_ID_PATTERN.fullmatch(entry.name) is None:
            continue
        tid = entry.name
        _require_plain_entry(entry, "Task entry must be plain dir")
        children = _sorted_children(entry, "Cannot read task dir")
        names = {c.name: c for c in children}
        if any(n in names for n in ("task.yaml", "events.jsonl", "task.yaml.next")):
            t = read_task_record_strict(root, tid).task
            st = str(t["current_state"])
            counts[st] = counts.get(st, 0) + 1
            if (st in state_filter) if state_filter else (include_merged or st != "MERGED"):
                g, b, ca, ua = (str(t[k]) for k in ("goal", "branch", "created_at", "updated_at"))
                matched.append(TaskListEntry(tid, st, g, b, ca, ua))
        elif "creation_failed.json" in names:
            _require_plain_entry(
                names["creation_failed.json"], "Marker must be plain file", is_dir=False
            )
            if not isinstance(read_task_json(root, tid, "creation_failed.json"), dict):
                raise errors.StorageError("Invalid marker", code="STORAGE_PARSE_FAILED")
            incomplete.append(tid)
        elif not children or (len(children) == 1 and children[0].name == "logs"):
            if children:
                _require_plain_entry(children[0], "Logs entry must be plain dir")
            logs_only.append(tid)
        else:
            raise errors.StorageError("Unexpected task dir entries", code="STORAGE_READ_FAILED")
    return TaskListReport(
        *(repo_id, include_merged, norm_states, dict(sorted(counts.items()))),
        *(tuple(matched), tuple(incomplete), tuple(logs_only)),
    )
