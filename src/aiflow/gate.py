"""Read-only deterministic merge gate decisions."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiflow.approval import logical_identity
from aiflow.contracts import require_valid_contract
from aiflow.decision_units import parse_decision_units
from aiflow.errors import ContractError
from aiflow.evidence import V2_FINAL, V2_PRE_IMPLEMENTATION_REVIEW, validate_v2_snapshot
from aiflow.freshness import current_classification_input_digest, evaluate_freshness
from aiflow.git_context import collect_git_context, commits_are_ancestral
from aiflow.mutation_evidence import consume_targeted_mutation_evidence
from aiflow.policy import PolicyBundle, is_node_policy, is_node_policy_candidate, load_policy_bundle
from aiflow.review_service import latest_review_assessment, latest_review_event_from_log
from aiflow.routing import ROUTE_ORDER, entry_requires_ask, route_task
from aiflow.scope import (
    AutoPreflightFacts,
    assess_auto_scope,
    assess_governance_only_scope,
    assess_scope,
    collect_verification_changed_paths,
    evaluate_auto_preflight,
    forbidden_action_present,
)
from aiflow.storage import read_task_json, resolve_task_path
from aiflow.task_limits import design_only
from aiflow.task_service import read_task_record_strict
from aiflow.verification_level import verification_for_task
from aiflow.verifier_service import (
    base_freshness,
    build_verifier_context,
    canonical_json,
    current_implementer_actor,
    load_verifier_context,
    node_recheck_fields,
    read_spec_digest,
    validate_verifier_actor,
    validate_verifier_context_current,
)

if TYPE_CHECKING:
    from aiflow.installed_mutations import InstalledMutationFacts
    from aiflow.mutation_evidence import TargetedMutationFacts
    from aiflow.node_execution import NodeEvidenceFacts

_REASON_ORDER = tuple(
    "GATE_BLOCKED GATE_DESIGN_REVIEW_STOP GATE_STATE_INVALID GATE_REPOSITORY_CHANGED "
    "GATE_SCOPE_CHANGED "
    "GATE_CLASSIFICATION_STALE GATE_ROUTE_INVALID GATE_SPEC_STALE GATE_ASK_UNANSWERED "
    "GATE_SPEC_APPROVAL_STALE GATE_EVIDENCE_STALE GATE_EVIDENCE_NOT_PASSED "
    "GATE_V2_EVIDENCE_NOT_FINAL GATE_V2_SNAPSHOT_STALE GATE_V2_VERIFIER_NOT_INDEPENDENT "
    "GATE_V2_CONTEXT_STALE GATE_V2_REVIEW_STALE GATE_V2_CHECKS_INCOMPLETE "
    "GATE_V2_MUTATION_NOT_KILLED GATE_CODE_APPROVAL_STALE".split()
)


def _gcheck(ok: bool, msg: str, code: str) -> None:
    if not ok:
        raise ContractError(msg, code=code)


@dataclass(frozen=True)
class GateFacts:
    """Closed, content-free facts consumed by the Gate decision table."""

    task_id: str
    current_state: str
    route: str
    verification_level: str
    ask_required: bool = False
    review_required: bool = False
    repository_current: bool = False
    scope_current: bool = False
    classification_current: bool = False
    specification_current: bool = False
    ask_answered: bool = False
    spec_approval_current: bool = False
    evidence_current: bool = False
    evidence_passed: bool = False
    code_approval_current: bool = False
    unresolved_block_or_escalation: bool = False
    v2_final_evidence: bool = False
    v2_snapshot_current: bool = False
    v2_verifier_independent: bool = False
    v2_context_current: bool = False
    v2_reviews_current: bool = False
    v2_checks_current: bool = False
    v2_mutation_killed: bool = False
    design_review_stop: bool = False


@dataclass(frozen=True)
class GateDecision:
    """Stable output shared by text, JSON, and CI exit-code handling."""

    task_id: str
    passed: bool
    route: str
    verification_level: str
    reason_codes: tuple[str, ...]
    recovery_argv: tuple[tuple[str, ...], ...]

    def to_dict(self) -> dict[str, object]:
        val = asdict(self)
        val["reason_codes"] = list(self.reason_codes)
        val["recovery_argv"] = [list(cmd) for cmd in self.recovery_argv]
        return val

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=True, sort_keys=True)

    def to_text(self) -> str:
        out = "PASS" if self.passed else "REJECT"
        reasons = ", ".join(self.reason_codes) or "none"
        recovery = "; ".join(" ".join(cmd) for cmd in self.recovery_argv) or "none"
        return "\n".join(
            (
                f"Gate: {out}",
                f"Task: {self.task_id}",
                f"Route / verification: {self.route} / {self.verification_level}",
                f"Reasons: {reasons}",
                f"Recovery: {recovery}",
            )
        )


def needs_design_reapproval(state: str, level: str, codes: Sequence[str]) -> bool:
    """Identify a lost design approval after entering the implementation lifecycle."""
    return (
        level in {"V0", "V1"}
        and "GATE_SPEC_APPROVAL_STALE" in codes
        and state
        in {
            "READY_TO_IMPLEMENT",
            "IMPLEMENTING",
            "VERIFYING",
            "FAILED",
            "VERIFIED",
            "WAITING_FOR_FINAL_REVIEW",
            "APPROVED_FOR_MERGE",
        }
    )


def evaluate_gate_facts(facts: GateFacts) -> GateDecision:
    """Apply the sole merge decision table without reading or mutating files."""
    f, tid = facts, facts.task_id
    vc, cc = ("aiflow", "verify", tid), ("aiflow", "classify", tid)
    rev, v2 = f.route == "REVIEW" or f.review_required, f.verification_level == "V2"
    bad_rt = f.route not in ROUTE_ORDER or f.verification_level not in {"V0", "V1", "V2"}
    blk = f.unresolved_block_or_escalation or f.route == "BLOCK"
    ask = (f.route == "ASK" or f.ask_required) and not f.ask_answered
    spec_app = ("aiflow", "approve", tid, "--type", "spec")
    code_app = ("aiflow", "approve", tid, "--type", "code")
    rules: tuple[tuple[str, bool, tuple[str, ...]], ...] = (
        ("GATE_BLOCKED", blk, ("aiflow", "resolve", tid)),
        ("GATE_DESIGN_REVIEW_STOP", f.design_review_stop, ("aiflow", "status", tid)),
        ("GATE_STATE_INVALID", f.current_state != "APPROVED_FOR_MERGE", vc),
        (
            "GATE_REPOSITORY_CHANGED",
            not f.repository_current,
            ("git", "checkout", "<recorded-branch>"),
        ),
        ("GATE_SCOPE_CHANGED", not f.scope_current, vc),
        ("GATE_CLASSIFICATION_STALE", not f.classification_current, cc),
        ("GATE_ROUTE_INVALID", bad_rt, cc),
        ("GATE_SPEC_STALE", not f.specification_current, ("aiflow", "freeze", tid)),
        ("GATE_ASK_UNANSWERED", ask, ("aiflow", "answer", tid)),
        ("GATE_SPEC_APPROVAL_STALE", rev and not f.spec_approval_current, spec_app),
        ("GATE_EVIDENCE_STALE", not f.evidence_current, vc),
        ("GATE_EVIDENCE_NOT_PASSED", not f.evidence_passed, vc),
        ("GATE_V2_EVIDENCE_NOT_FINAL", v2 and not f.v2_final_evidence, (*vc, "--finalize")),
        ("GATE_V2_SNAPSHOT_STALE", v2 and not f.v2_snapshot_current, vc),
        ("GATE_V2_VERIFIER_NOT_INDEPENDENT", v2 and not f.v2_verifier_independent, vc),
        ("GATE_V2_CONTEXT_STALE", v2 and not f.v2_context_current, vc),
        ("GATE_V2_REVIEW_STALE", v2 and not f.v2_reviews_current, ("aiflow", "review", tid)),
        ("GATE_V2_CHECKS_INCOMPLETE", v2 and not f.v2_checks_current, vc),
        ("GATE_V2_MUTATION_NOT_KILLED", v2 and not f.v2_mutation_killed, vc),
        ("GATE_CODE_APPROVAL_STALE", rev and not f.code_approval_current, code_app),
    )
    hit = {code: cmd for code, bad, cmd in rules if bad}
    ordered = tuple(c for c in _REASON_ORDER if c in hit)
    rec = tuple(dict.fromkeys(hit[c] for c in ordered))
    if f.design_review_stop:
        rec = (hit["GATE_DESIGN_REVIEW_STOP"],)
    elif needs_design_reapproval(f.current_state, f.verification_level, ordered) or (
        not v2 and f.current_state == "APPROVED_FOR_MERGE" and "GATE_CODE_APPROVAL_STALE" in hit
    ):
        # An approval retry here is invalid or idempotent and cannot bind a new review.
        rec = (("aiflow", "advise", tid),)
    return GateDecision(tid, not ordered, f.route, f.verification_level, ordered, rec)


def _read_external_evidence(path: Path) -> dict[str, Any]:
    try:
        val = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as err:
        raise ContractError("Gate evidence is unreadable", code="GATE_INPUT_INVALID") from err
    _gcheck(isinstance(val, dict), "Gate evidence is invalid", "GATE_INPUT_INVALID")
    assert isinstance(val, dict)
    require_valid_contract("evidence", val)
    return val


def _digest(value: Mapping[str, object]) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _read_approvals(repository_root: Path, task_id: str) -> tuple[dict[str, Any], ...]:
    if not resolve_task_path(repository_root, task_id, "approvals.json").is_file():
        return ()
    val = read_task_json(repository_root, task_id, "approvals.json")
    ok = isinstance(val, list) and all(isinstance(x, dict) for x in val)
    _gcheck(ok, "Gate approvals are invalid", "GATE_INPUT_INVALID")
    assert isinstance(val, list)
    for item in val:
        require_valid_contract("approval", item)
    return tuple(val)


def _review_matches_approval(
    root: Path,
    tid: str,
    kind: str,
    events: Sequence[Mapping[str, Any]],
    review_ids: set[str],
    fresh: Sequence[Mapping[str, Any]],
) -> bool:
    """Match the latest approval event to the latest approvable revision of its stage."""
    index = next(
        (i for i in reversed(range(len(events))) if events[i]["event_type"] == f"{kind}_approved"),
        None,
    )
    if index is None:
        return False
    event = events[index]
    payload = event["payload"]
    ref = payload.get("structured_review")
    if not isinstance(ref, Mapping) or type(ref.get("revision")) is not int:
        return False
    recorded = payload.get("approvals")
    if payload.get("approval_type") != kind or not isinstance(recorded, list) or not recorded:
        return False
    identities = {logical_identity(app) for app in fresh if app["task_id"] == tid}
    stage = "design" if kind == "spec" else "implementation"
    try:
        for app in recorded:
            require_valid_contract("approval", app)
            if (
                app["decision_unit_id"] not in review_ids
                or app["actor"] != event["actor"]
                or logical_identity(app) not in identities
            ):
                return False
        # approve may log only additions. The same approval must exist for every REVIEW unit.
        if any(
            logical_identity({**recorded[0], "decision_unit_id": uid}) not in identities
            for uid in review_ids
        ):
            return False
        if latest_review_event_from_log(events[:index], stage) != (
            ref.get("review_id"),
            ref["revision"],
        ):
            return False
        # Even with external CI evidence the approval binds the local review context.
        review = latest_review_assessment(root, tid, stage, decision_unit_ids=sorted(review_ids))
    except ContractError:
        return False
    return ref == {
        k: review.record[k] for k in ("review_id", "revision", "review_stage", "context_sha256")
    }


def current_approval_types(
    root: Path,
    tid: str,
    approvals: Sequence[Mapping[str, Any]],
    current: Mapping[str, object],
    *,
    review_ids: set[str],
    events: Sequence[Mapping[str, Any]],
    state: str,
) -> set[str]:
    """Require current approvals for all REVIEW units and their shared stage review."""
    covered: dict[str, list[Mapping[str, Any]]] = {"spec": [], "code": []}
    for app in approvals:
        kind = app.get("approval_type")
        if kind not in covered:
            continue
        report = evaluate_freshness(
            "spec_approval" if kind == "spec" else "code_approval", app, current
        )
        if report.status == "fresh":
            covered[kind].append(app)
    valid = {
        kind
        for kind, apps in covered.items()
        if review_ids.issubset(app["decision_unit_id"] for app in apps)
    }
    if not review_ids or state == "MERGED" or current.get("verification_level") not in ("V0", "V1"):
        return valid
    # Legacy preparation records may predate structured reviews. They cannot authorize merge.
    if state != "APPROVED_FOR_MERGE" and not any(
        e["event_type"] in {"review_recorded", "spec_approved", "code_approved"} for e in events
    ):
        return valid
    return {
        kind
        for kind in valid
        if _review_matches_approval(root, tid, kind, events, review_ids, covered[kind])
    }


def _read_local_evidence(repository_root: Path, task_id: str) -> dict[str, Any] | None:
    if not resolve_task_path(repository_root, task_id, "evidence.json").is_file():
        return None
    val = read_task_json(repository_root, task_id, "evidence.json", contract_name="evidence")
    _gcheck(isinstance(val, dict), "Gate evidence is invalid", "GATE_INPUT_INVALID")
    assert isinstance(val, dict)
    return val


def _v2_gate_facts(
    repository_root: Path,
    task_id: str,
    evidence: Mapping[str, object] | None,
    *,
    events: tuple[Mapping[str, object], ...],
    policy_checks: list[Mapping[str, object]],
    decision_unit_ids: list[str],
    review_stages: tuple[str, ...] = ("design", "implementation"),
    node_facts: NodeEvidenceFacts | None = None,
) -> dict[str, bool]:
    """Derive the extra V2 final-evidence predicates without changing V0/V1 paths."""
    result = dict.fromkeys(
        (
            "v2_final_evidence",
            "v2_snapshot_current",
            "v2_verifier_independent",
            "v2_context_current",
            "v2_reviews_current",
            "v2_checks_current",
            "v2_mutation_killed",
        ),
        False,
    )
    if not isinstance(evidence, Mapping) or evidence.get("schema_version") not in {"2.0", "3.2"}:
        return result
    result["v2_final_evidence"] = evidence.get("phase") == V2_FINAL
    try:
        validate_v2_snapshot(evidence)
        result["v2_snapshot_current"] = True
        impl = current_implementer_actor(events)
        if isinstance(ver := evidence.get("verifier_actor"), str):
            validate_verifier_actor(impl, ver)
            result["v2_verifier_independent"] = True
        if isinstance(dig := evidence.get("verifier_context_sha256"), str):
            ctx = load_verifier_context(repository_root, task_id, dig)
            cur_ctx = build_verifier_context(repository_root, task_id)
            validate_verifier_context_current(ctx, cur_ctx)
            result["v2_context_current"] = True
        exp = {
            str(c["id"])
            for c in policy_checks
            if c.get("required") is True and isinstance(c.get("id"), str)
        }
        if isinstance(chks := evidence.get("checks"), list):
            by_id = {
                str(c["check_id"]): c
                for c in chks
                if isinstance(c, Mapping) and isinstance(c.get("check_id"), str)
            }
            ok_len = len(by_id) == len(chks) and exp.issubset(by_id)
            result["v2_checks_current"] = ok_len and all(
                by_id[i].get("status") == "passed" for i in exp
            )
        mutation_facts: InstalledMutationFacts | TargetedMutationFacts | None
        if evidence.get("schema_version") == "3.2":
            nf = node_facts
            if nf is None or not nf.current or not nf.passed or nf.installed_mutation_facts is None:
                return result
            mutation_facts = nf.installed_mutation_facts
        else:
            mutation_facts = consume_targeted_mutation_evidence(repository_root, task_id, evidence)
        result["v2_mutation_killed"] = mutation_facts.passed
        refs, snap = evidence.get("review_refs"), evidence.get("verification_snapshot_sha256")
        if isinstance(refs, Mapping) and isinstance(snap, str):
            ok_revs = True
            for st in review_stages:
                kw: dict[str, str] = (
                    {"verification_snapshot_sha256": snap} if st == "implementation" else {}
                )
                a = latest_review_assessment(
                    repository_root, task_id, st, decision_unit_ids=decision_unit_ids, **kw
                )
                ref = refs.get(st)
                ok_ref = (
                    isinstance(ref, Mapping)
                    and ref.get("review_id") == a.record.get("review_id")
                    and ref.get("context_sha256") == a.record.get("context_sha256")
                )
                if not ok_ref:
                    ok_revs = False
                    break
            result["v2_reviews_current"] = ok_revs
    except ContractError:
        return result
    return result


v2_gate_facts = _v2_gate_facts


def classification_matches_policy(
    task: Mapping[str, Any], classification: Mapping[str, Any], policy: PolicyBundle
) -> bool:
    """Return whether persisted classification routing and verification still match Policy."""
    routes, verif = route_task(task, policy), verification_for_task(task, policy)
    r_by = {d.decision_unit_id: d.effective_route for d in routes.unit_decisions}
    v_by = {d.decision_unit_id: d.level for d in verif.unit_decisions}
    entries = classification.get("classifications")
    _gcheck(isinstance(entries, list), "Gate classification is invalid", "GATE_INPUT_INVALID")
    assert isinstance(entries, list)
    eids = {str(e.get("decision_unit_id")) for e in entries if isinstance(e, Mapping)}
    top_ok = (
        routes.effective_route == classification.get("effective_route")
        and verif.level == classification.get("effective_verification_level")
        and len(entries) == len(eids)
        and eids == set(r_by) == set(v_by)
    )
    return top_ok and all(
        isinstance(e, Mapping)
        and r_by.get(str(e.get("decision_unit_id"))) == e.get("route")
        and v_by.get(str(e.get("decision_unit_id"))) == e.get("verification_level")
        for e in entries
    )


def policy_v2_checks(policy: PolicyBundle) -> list[Mapping[str, object]]:
    """Return configured V2 checks from the loaded policy verification levels."""
    doc = policy.documents.get("verification-levels.yaml")
    lvls = doc.get("levels") if isinstance(doc, Mapping) else None
    if not isinstance(lvls, list):
        return []
    v2_c: object = next(
        (x.get("checks") for x in lvls if isinstance(x, Mapping) and x.get("id") == "V2"), []
    )
    return [c for c in v2_c if isinstance(c, Mapping)] if isinstance(v2_c, list) else []


def _units_match(ev: Mapping[str, object] | None, exp_ids: set[str]) -> bool:
    ids = ev.get("decision_unit_ids") if ev is not None else None
    return isinstance(ids, list) and len(ids) == len(exp_ids) and exp_ids == {str(i) for i in ids}


def _auto_preflight_ok(
    root: Path,
    tid: str,
    task: Mapping[str, Any],
    units: Sequence[Mapping[str, Any]],
    policy: PolicyBundle,
    committed: tuple[str, ...],
    allowed: tuple[str, ...],
    spec_sha: str,
    cls_cur: bool,
) -> bool:
    unf = [u for u in units if u.get("completed") is not True]
    r_by = {d.decision_unit_id: d.effective_route for d in route_task(task, policy).unit_decisions}
    auto_sc = tuple(
        tuple(str(p) for p in u.get("impact_scope", []))
        for u in unf
        if r_by.get(str(u["decision_unit_id"])) == "AUTO"
    )
    forb = forbidden_action_present(
        (
            *task.get("forbidden_actions", []),
            *policy.documents["permissions.yaml"]["forbidden_automatic_actions"],
        ),
        tuple(a for u in unf for a in u.get("planned_actions", [])),
    )
    asc = assess_auto_scope(committed, allowed, auto_sc, task_id=tid, repository_root=root)
    facts = AutoPreflightFacts(
        tuple(r_by.get(str(u["decision_unit_id"]), "BLOCK") for u in unf),
        task.get("frozen_spec_sha256") == spec_sha,
        any(bool(u.get("permission_requirements")) for u in unf),
        forb,
        asc,
        cls_cur,
    )
    return evaluate_auto_preflight(facts).passed


def evaluate_gate(
    repository_root: Path, task_id: str, *, evidence_path: Path | None = None
) -> GateDecision:
    """Read current immutable facts and return a Gate decision without writes."""
    root = repository_root.resolve()
    rec = read_task_record_strict(root, task_id)
    task, ctx = rec.task, collect_git_context(root)
    cls = read_task_json(root, task_id, "classification.json", contract_name="classification")
    _gcheck(isinstance(cls, dict), "Gate classification is invalid", "GATE_INPUT_INVALID")
    assert isinstance(cls, dict)
    policy = load_policy_bundle(root)
    node_pol = is_node_policy_candidate(policy.documents)
    level = cls.get("effective_verification_level")
    if node_pol:
        _gcheck(is_node_policy(policy), "Node Policy cannot be trusted", "POLICY_NODE_INVALID")
        _gcheck(
            evidence_path is None, "Node CI evidence is unsupported", "VERIFY_NODE_CI_UNSUPPORTED"
        )
        ok_n = level in {"V0", "V1"} or (policy.policy_version == "3.2.0" and level == "V2")
        _gcheck(ok_n, "Node V2 is unsupported", "VERIFY_NODE_V2_UNSUPPORTED")
    _spec, spec_sha = read_spec_digest(root, task_id, code="GATE_INPUT_INVALID")
    units = parse_decision_units(task)
    in_sha, synced = current_classification_input_digest(task, units, cls, rec.events)
    subj, base, allowed = (
        task.get("subject_commit"),
        task.get("base_commit"),
        task.get("allowed_scope"),
    )
    _gcheck(
        isinstance(subj, str) and isinstance(base, str), "Gate Git invalid", "GATE_INPUT_INVALID"
    )
    ok_all = isinstance(allowed, list) and all(isinstance(i, str) for i in allowed)
    _gcheck(ok_all, "Gate scope is invalid", "GATE_INPUT_INVALID")
    assert isinstance(subj, str) and isinstance(base, str) and isinstance(allowed, list)
    wt = getattr(ctx, "worktree_scope_paths", None)
    ch = collect_verification_changed_paths(
        root, base_commit=base, subject_commit=subj, head_commit=ctx.head, worktree_paths=wt
    )
    c_sc = assess_scope(
        ch.committed, tuple(allowed), task_id=task_id, repository_root=root, cache_patterns=()
    )
    g_sc = assess_governance_only_scope(
        (*ch.attestation, *ch.worktree), task_id=task_id, repository_root=root
    )
    cur = base_freshness(
        task,
        policy.sha256,
        spec_sha,
        in_sha,
        node_policy=node_pol,
        subject_synchronized=synced,
        verification_level=level,
        attestation_head=ctx.head,
        governance_only=g_sc.passed,
        attestation_governance_only=g_sc.passed,
    )
    cls_cur = evaluate_freshness(
        "classification", cls, cur
    ).status == "fresh" and classification_matches_policy(task, cls, policy)
    local_ev = _read_local_evidence(root, task_id)
    ext_ev = _read_external_evidence(evidence_path) if evidence_path is not None else None
    ev = ext_ev if ext_ev is not None else local_ev
    node_facts = None
    if node_pol and local_ev is not None:
        node_facts, nfields = node_recheck_fields(root, task_id, local_ev)
        cur.update(nfields)
    ev_rep = evaluate_freshness("evidence", ev, cur) if ev is not None else None
    loc_rep = evaluate_freshness("evidence", local_ev, cur) if local_ev is not None else None
    exp_ids = {str(u["decision_unit_id"]) for u in units}
    v2_facts: dict[str, bool] = {}
    if level == "V2":
        v2_chks, uids_s = policy_v2_checks(policy), sorted(exp_ids)
        loc_v2 = _v2_gate_facts(
            root,
            task_id,
            local_ev,
            events=rec.events,
            policy_checks=v2_chks,
            decision_unit_ids=uids_s,
            node_facts=node_facts,
        )
        if ext_ev is None:
            v2_facts = loc_v2
        else:
            ci_v2 = _v2_gate_facts(
                root,
                task_id,
                ext_ev,
                events=rec.events,
                policy_checks=v2_chks,
                decision_unit_ids=uids_s,
                review_stages=("design",),
            )
            v2_facts = {
                k: (loc_v2[k] if k == "v2_final_evidence" else loc_v2[k] and ci_v2[k])
                for k in loc_v2
            }
    loc_fresh = loc_rep is not None and loc_rep.status == "fresh"
    app_facts = {
        **cur,
        **v2_facts,
        "evidence_sha256": _digest(local_ev) if local_ev is not None else None,
        "evidence_current": loc_fresh,
    }
    entries = cls["classifications"]
    ask_ids = {
        str(e["decision_unit_id"])
        for e in entries
        if isinstance(e, Mapping) and entry_requires_ask(e)
    }
    rev_ids = {
        str(e["decision_unit_id"])
        for e in entries
        if isinstance(e, Mapping) and e.get("route") == "REVIEW"
    }
    app_cur = current_approval_types(
        root,
        task_id,
        _read_approvals(root, task_id),
        app_facts,
        review_ids=rev_ids,
        events=rec.events,
        state=str(task["current_state"]),
    )
    block_hit = any(isinstance(e, Mapping) and e.get("route") == "BLOCK" for e in entries)
    auto_ok = str(cls.get("effective_route")) != "AUTO" or _auto_preflight_ok(
        root, task_id, task, units, policy, ch.committed, tuple(allowed), spec_sha, cls_cur
    )
    ans_ids = {
        str(opts.get("decision_unit_id"))
        for e in rec.events
        if e.get("event_type") == "ask_answered"
        and isinstance((p := e.get("payload")), Mapping)
        and isinstance((opts := p.get("options")), Mapping)
        and p.get("specification_sha256") == spec_sha
        and p.get("policy_sha256") == policy.sha256
        and p.get("classification_input_sha256") == cls.get("classification_input_sha256")
    }
    ext_v2 = level == "V2" and ext_ev is not None
    loc_v2_ok = not ext_v2 or (
        loc_fresh
        and _units_match(local_ev, exp_ids)
        and local_ev is not None
        and local_ev.get("mode") == "local"
    )
    loc_v2_pass = not ext_v2 or (local_ev is not None and local_ev.get("conclusion") == "passed")
    ext_ph = not ext_v2 or (
        ext_ev is not None and ext_ev.get("phase") == V2_PRE_IMPLEMENTATION_REVIEW
    )
    repo_ok = (
        ctx.repository_id == task.get("repository_id")
        and ctx.branch == task.get("branch")
        and commits_are_ancestral(root, base_commit=base, subject_commit=subj, head_commit=ctx.head)
    )
    ev_cur = (
        ev_rep is not None
        and ev_rep.status == "fresh"
        and _units_match(ev, exp_ids)
        and ev is not None
        and ev.get("mode") == ("ci" if ext_ev is not None else "local")
        and ext_ph
        and loc_v2_ok
    )
    ev_pass = (
        ev is not None
        and ev.get("conclusion") == "passed"
        and loc_v2_pass
        and (not node_pol or cur.get("node_evidence_passed") is True)
    )
    return evaluate_gate_facts(
        GateFacts(
            task_id,
            str(task.get("current_state")),
            str(cls.get("effective_route")),
            str(level),
            bool(ask_ids),
            bool(rev_ids),
            repo_ok,
            c_sc.passed and g_sc.passed and auto_ok,
            cls_cur,
            task.get("frozen_spec_sha256") == spec_sha,
            ask_ids.issubset(ans_ids),
            "spec" in app_cur,
            ev_cur,
            ev_pass,
            "code" in app_cur,
            block_hit or task.get("current_state") in {"BLOCKED", "ESCALATED"},
            design_review_stop=task.get("current_state") != "MERGED"
            and design_only(task, rec.events),
            **v2_facts,
        )
    )
