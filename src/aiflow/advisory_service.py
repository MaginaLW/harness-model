"""Read-only, non-scoring advisory explanations over native AI Flow outputs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from aiflow.errors import AiflowError
from aiflow.gate import GateDecision, evaluate_gate
from aiflow.review_service import list_review_records
from aiflow.scope import assess_scope
from aiflow.status_service import StatusSummary, summarize_task
from aiflow.task_service import load_task_record

ADVISORY_SCHEMA_VERSION = "1.0"
ADVISORY_DESIGN_VERSION = "advisory-status-explanation-v0"
ADVISORY_MODE = "offline_advisory"
ADVISORY_PURPOSE = "offline_status_explanation"
ADVISORY_PROBABILITY_STATUS = "unestimated"

ADVICE_CATEGORIES = frozenset(
    "continue_mechanical complete_machine_evidence repair_in_scope "
    "residual_human_decision retain_unknown stop_out_of_scope".split()
)
_APPROVABLE_OUTCOMES = frozenset({"APPROVE", "APPROVE_WITH_CONDITIONS"})
_BLOCKING_SEVERITIES = frozenset({"critical", "high"})
_BLOCK_ESCALATION_EVENTS = frozenset(
    "task_blocked verification_blocked classification_blocked "
    "task_escalated verification_escalated".split()
)
_HUMAN_ESCALATION_REASONS = frozenset(
    "directional_discovery new_permissions credentials_required "
    "task_description_changed policy_changed spec_changed".split()
)
_CMAP = {
    "CM": "continue_mechanical",
    "ME": "complete_machine_evidence",
    "RS": "repair_in_scope",
    "HD": "residual_human_decision",
    "RU": "retain_unknown",
    "OS": "stop_out_of_scope",
}
_SPEC_TABLE = """
worktree_dirty_out_of_scope|OS|Dirty paths outside allowed_scope: {preview}{suffix}.|\
Revert out-of-scope edits or escalate for scope.|status:worktree_dirty,task:allowed_scope|0
worktree_dirty_paths_unknown|RU|Worktree is dirty without dirty_paths for scope check.|\
Inspect git status against allowed_scope.|status:worktree_dirty|0
GATE_SCOPE_OUT_OF_BOUNDS|OS|Gate reported out-of-bounds scope changes.|\
Verify changes against allowed_scope.|gate:GATE_SCOPE_OUT_OF_BOUNDS,task:allowed_scope|0
GATE_SCOPE_CHANGED|OS|Gate rejected scope (GATE_SCOPE_CHANGED).|\
Inspect paths against allowed_scope and clean.|gate:GATE_SCOPE_CHANGED,task:allowed_scope|0
GATE_REPOSITORY_CHANGED|OS|Git context diverges from recorded task binding.|\
Switch to recorded branch and check ancestry.|gate:GATE_REPOSITORY_CHANGED,status:observed_head|0
gate_evaluation_unavailable|ME|Status {current_state} ({merge_readiness}); Gate error {err_code}.|\
Restore missing Gate artifacts without overriding.|status:{current_state},gate:{err_code}|0
status_gate_mismatch|ME|\
Status ({current_state}/{merge_readiness}) differs from Gate ({gate_passed}).|\
Inspect and regenerate discrepant bindings/evidence.|status:summary,gate:decision|0
classification_stale|ME|Classification is stale relative to task or Policy.|\
Run `aiflow classify {task_id} --actor <ACTOR>`.|status:classification,task:classification.json|0
GATE_SPEC_STALE|ME|Spec digest differs from frozen_spec_sha256.|\
Run `aiflow freeze {task_id} --actor <ACTOR>`.|gate:GATE_SPEC_STALE,task:spec.md|0
review_changes|RS|{stage} review requested changes or has open findings.|\
Fix in scope, resolve findings, and re-review.||0
review_missing|CM|No approvable {stage} review record is present yet.|\
Run `aiflow review context/record {task_id} --stage {stage}`.||0
failed_with_evidence|RS|Task is FAILED with evidence (evidence={evidence}).|\
Repair in scope and retry `aiflow begin {task_id}`.||0
failed_no_evidence|RU|Task is FAILED without evidence or failure details.|\
Collect verification evidence before retrying.||0
resolved_after_block|CM|Resolution follows the latest block/escalation event.|\
Run `aiflow classify {task_id} --actor <ACTOR>`.||0
block_missing_cause|RU|Task is {current_state} without reason_code or blocking_reasons.|\
Inspect history for block cause before resolving.||0
escalation_human|HD|Task is ESCALATED for '{cause}'; human decision required.|\
Run `aiflow resolve {task_id} --condition {cause} ...`.||1
block_remediate|RS|Task is {current_state} due to '{cause}'{guidance}.|\
Remediate, run `aiflow resolve {task_id} --condition {cause_or_ph} ...`, classify.||0
reverify_classification|ME|Classification is stale relative to task or Policy.|\
Run `aiflow classify {task_id} --actor <ACTOR>` first.|\
status:classification,task:classification.json|0
reverify_subject_sync|CM|HEAD ({observed_head}) differs from subject ({subject_commit}).|\
Run `aiflow sync {task_id} --actor <ACTOR>`.|status:subject_commit,status:observed_head|0
reverify_evidence|CM|Evidence requires refresh (evidence={evidence}).|\
Run `aiflow verify {task_id} --actor <ACTOR>`.|status:evidence,task:evidence.json|0
reverify_approval|HD|Approvals are stale ({approvals}); fresh approval needed.|\
After verify, run `aiflow approve {task_id}` (or standing_delegation).|\
status:approvals,task:approvals.json|1
reverify_fallback|ME|Merge readiness is {merge_readiness}; reverification needed.|\
Inspect stale bindings and run `aiflow verify {task_id}`.|status:merge_readiness|0
merged|CM|Task is already in terminal state MERGED.|\
No ledger steps remain (execution_allowed=false).|status:MERGED|0
ask_answer|HD|Task is WAITING_FOR_ASK; explicit selection required.|\
Run `aiflow answer {task_id} --options-file <F> --select <O> ...`.|\
status:ask_answer,status:WAITING_FOR_ASK|1
verification_result|CM|Task is VERIFYING and awaits verification completion.|\
Run `aiflow verify {task_id} --finalize --actor <ACTOR>`.|\
status:VERIFYING,status:verification_result|0
finalization|CM|Implementation review recorded; V2 finalization remains.|\
Run `aiflow verify {task_id} --finalize --actor <ACTOR>`.|status:finalization,task:evidence.json|0
classify_required|CM|State {current_state} requires native classification.|\
Record facts if needed and run `aiflow classify {task_id}`.|status:{condition}|0
spec_frozen|CM|Specification is not yet frozen.|{freeze_step}|status:spec_frozen,task:spec.md|0
spec_approval|HD|Route {route} requires spec approval (approvals={approvals}).|\
After APPROVE review, `aiflow approve {task_id} --type spec` (or standing_delegation).|\
status:spec_approval,task:approvals.json|1
begin_classification|ME|READY_TO_IMPLEMENT has classification {classification}.|\
Run `aiflow classify {task_id} --actor <ACTOR>` first.|status:classification|0
begin_spec_approval|HD|READY_TO_IMPLEMENT under REVIEW has approvals {approvals}.|\
Run `aiflow approve {task_id} --type spec` first.|status:approvals,task:approvals.json|1
begin|CM|Prerequisites for READY_TO_IMPLEMENT are satisfied.|\
Run `aiflow begin {task_id} --actor <ACTOR>`.|status:READY_TO_IMPLEMENT,status:begin|0
impl_subject_sync|CM|Committed HEAD differs from subject_commit.|\
Run `aiflow sync {task_id} --actor <ACTOR>` when ready.|status:subject_commit,status:observed_head|0
implementation_result|CM|Task is IMPLEMENTING within scope; awaits verification.|\
Commit in-scope changes, sync, and run `aiflow verify {task_id}`.|\
status:IMPLEMENTING,status:implementation_result|0
final_route|CM|Task is VERIFIED and awaits final routing.|\
Run `aiflow verify {task_id} --finalize --actor <ACTOR>`.|status:VERIFIED,status:final_route|0
v2_finalization|CM|V2 evidence awaits review or finalization.|\
Run `aiflow verify {task_id} --finalize --actor <ACTOR>`.|status:evidence,task:evidence.json|0
verification_evidence|ME|Evidence is {evidence}; passed evidence required.|\
Run `aiflow verify {task_id} --actor <ACTOR>`.|status:evidence,task:evidence.json|0
code_approval|HD|WAITING_FOR_FINAL_REVIEW ({route}) needs code approval ({approvals}).|\
After APPROVE review, `aiflow approve {task_id} --type code` (or standing_delegation).|\
status:code_approval,task:approvals.json|1
external_merge_pass|CM|Gate passed (advisory execution_allowed=false).|\
Merge externally, then `aiflow close {task_id} --result merged`.|\
status:APPROVED_FOR_MERGE,gate:PASS|0
external_merge_reject|ME|External merge pending, but Gate has not passed.|\
Resolve Gate reason codes before merging.|status:external_merge,gate:REJECT|0
unknown_condition|RU|Unclassified missing condition '{condition}'.|\
Inspect `aiflow status {task_id}` and `aiflow gate {task_id}`.|status:{condition}|0
""".strip()

_SPECS = {
    k: (_CMAP[c], r, s, tuple(refs.split(",")) if refs else (), hum == "1")
    for row in _SPEC_TABLE.splitlines()
    for k, c, r, s, refs, hum in (row.split("|"),)
}


class _AdviceBuilder:
    """Collect ordered, deterministic advice items with sequential identifiers."""

    def __init__(self) -> None:
        self._items: list[dict[str, Any]] = []
        self._seen: set[tuple[str, str]] = set()

    def add(
        self,
        category: str,
        condition: str,
        reason: str,
        suggested_next_step: str,
        evidence_refs: Sequence[str],
        *,
        requires_human: bool = False,
    ) -> None:
        if category not in ADVICE_CATEGORIES:
            raise ValueError(f"Unsupported advice category: {category}")
        if (category, condition) in self._seen:
            return
        self._seen.add((category, condition))
        item = {
            "item_id": f"ADV-{len(self._items) + 1:03d}",
            "category": category,
            "condition": condition,
            "reason": reason,
            "suggested_next_step": suggested_next_step,
            "evidence_refs": list(dict.fromkeys(evidence_refs)),
            "requires_human": bool(requires_human),
        }
        self._items.append(item)

    def emit(
        self, key: str, cond: str | None = None, refs: Sequence[str] | None = None, **ctx: Any
    ) -> None:
        cat, rt, st, def_refs, hum = _SPECS[key]
        c = cond or key
        fmt = {"condition": c, **ctx}
        r_list = list(refs) if refs is not None else [r.format(**fmt) for r in def_refs]
        self.add(cat, c, rt.format(**fmt), st.format(**fmt), r_list, requires_human=hum)

    @property
    def items(self) -> list[dict[str, Any]]:
        return list(self._items)


def _dirty_oos(summary: StatusSummary, task: Mapping[str, Any]) -> tuple[str, ...]:
    if not summary.worktree_dirty or not summary.dirty_paths:
        return ()
    allowed = task.get("allowed_scope")
    valid = (
        isinstance(allowed, list)
        and bool(allowed)
        and all(isinstance(i, str) and i.strip() for i in allowed)
    )
    if not valid:
        return tuple(summary.dirty_paths)
    assert isinstance(allowed, list)
    try:
        return assess_scope(summary.dirty_paths, allowed, task_id=summary.task_id).out_of_scope
    except AiflowError:
        return tuple(summary.dirty_paths)


def _add_review_advice(
    b: _AdviceBuilder, tid: str, reviews: Sequence[Mapping[str, Any]], stage: str
) -> None:
    staged = [r for r in reviews if r.get("review_stage") == stage]
    refs = [f"reviews:{r.get('review_id')}-r{int(r.get('revision', 0)):04d}" for r in staged]
    for r in staged:
        fs = r.get("findings")
        blk = isinstance(fs, list) and any(
            isinstance(f, Mapping)
            and f.get("status") == "open"
            and f.get("severity") in _BLOCKING_SEVERITIES
            for f in fs
        )
        if r.get("outcome") == "REQUEST_CHANGES" or blk:
            b.emit("review_changes", f"{stage}_review", refs, stage=stage, task_id=tid)
            return
    if not any(r.get("outcome") in _APPROVABLE_OUTCOMES for r in staged):
        b.emit(
            "review_missing",
            f"{stage}_review",
            refs or [f"reviews:{stage}"],
            stage=stage,
            task_id=tid,
        )


def _add_blocked_advice(
    b: _AdviceBuilder, s: StatusSummary, events: Sequence[Mapping[str, Any]], cond: str
) -> None:
    tid, st = s.task_id, s.current_state
    ev = next(
        (e for e in reversed(events) if e.get("event_type") in _BLOCK_ESCALATION_EVENTS), None
    )
    seq = ev.get("sequence") if ev is not None else None
    resolved = isinstance(seq, int) and any(
        e.get("event_type") == "resolution_recorded"
        and isinstance(e.get("sequence"), int)
        and e["sequence"] > seq
        for e in events
    )
    if resolved:
        b.emit(
            "resolved_after_block",
            cond,
            [f"events:seq-{seq}", "events:resolution_recorded"],
            task_id=tid,
        )
        return
    pl = ev.get("payload") if ev is not None else None
    rc = pl.get("reason_code") if isinstance(pl, Mapping) else None
    br = pl.get("blocking_reasons") if isinstance(pl, Mapping) else None
    ns = pl.get("next_step") if isinstance(pl, Mapping) else None
    refs = [f"status:{st}"] + ([f"events:seq-{seq}"] if ev else [])
    has_rc, has_ns = (
        isinstance(rc, str) and bool(rc.strip()),
        isinstance(ns, str) and bool(ns.strip()),
    )
    if not (has_rc or (isinstance(br, list) and br) or has_ns):
        b.emit("block_missing_cause", cond, refs, current_state=st)
        return
    cause = str(rc) if has_rc else ", ".join(str(i) for i in br or [])
    if cond == "escalation_resolution" and isinstance(rc, str) and rc in _HUMAN_ESCALATION_REASONS:
        b.emit("escalation_human", cond, refs, cause=cause, task_id=tid)
        return
    g = f" ({ns})" if has_ns else ""
    b.emit(
        "block_remediate",
        cond,
        refs,
        current_state=st,
        cause=cause,
        guidance=g,
        task_id=tid,
        cause_or_ph=cause or "<CONDITION>",
    )


def _add_reverification(
    b: _AdviceBuilder, s: StatusSummary, codes: Sequence[str], dirty_oos: tuple[str, ...]
) -> None:
    tid, added = s.task_id, False
    if s.classification == "stale" or "GATE_CLASSIFICATION_STALE" in codes:
        b.emit("reverify_classification", "classification_stale", task_id=tid)
        added = True
    sync_needed = (
        s.subject_commit is not None
        and s.observed_head != s.subject_commit
        and not dirty_oos
        and "GATE_REPOSITORY_CHANGED" not in codes
    )
    if sync_needed:
        b.emit(
            "reverify_subject_sync",
            "subject_sync",
            task_id=tid,
            observed_head=s.observed_head,
            subject_commit=s.subject_commit,
        )
        added = True
    if (
        s.evidence != "passed"
        or "GATE_EVIDENCE_STALE" in codes
        or "GATE_EVIDENCE_NOT_PASSED" in codes
    ):
        b.emit("reverify_evidence", "reverification", task_id=tid, evidence=s.evidence)
        added = True
    if (
        s.approvals == "stale"
        or "GATE_SPEC_APPROVAL_STALE" in codes
        or "GATE_CODE_APPROVAL_STALE" in codes
    ):
        b.emit("reverify_approval", "approval_revalidation", task_id=tid, approvals=s.approvals)
        added = True
    if not added:
        b.emit(
            "reverify_fallback", "reverification", task_id=tid, merge_readiness=s.merge_readiness
        )


def _add_condition_advice(
    b: _AdviceBuilder,
    s: StatusSummary,
    events: Sequence[Mapping[str, Any]],
    reviews: Sequence[Mapping[str, Any]],
    gate: GateDecision | None,
    codes: Sequence[str],
    dirty_oos: tuple[str, ...],
) -> None:
    tid = s.task_id
    if s.current_state == "MERGED" and not s.missing_conditions:
        b.emit("merged")
        return
    for cond in s.missing_conditions:
        if cond in {"ask_answer", "verification_result", "finalization"}:
            b.emit(cond, task_id=tid)
        elif cond in {"classification", "route_resolution"}:
            b.emit("classify_required", cond, task_id=tid, current_state=s.current_state)
        elif cond == "spec_frozen":
            has_ask = any(e.get("event_type") == "ask_answered" for e in events)
            prefix = "" if has_ask else f"`aiflow answer {tid}` or "
            b.emit("spec_frozen", freeze_step=f"Run {prefix}`aiflow freeze {tid} --actor <ACTOR>`.")
        elif cond == "spec_approval":
            _add_review_advice(b, tid, reviews, "design")
            b.emit("spec_approval", task_id=tid, route=s.route, approvals=s.approvals)
        elif cond == "begin":
            if s.classification != "fresh":
                b.emit(
                    "begin_classification",
                    "classification_freshness",
                    task_id=tid,
                    classification=s.classification,
                )
            elif s.route == "REVIEW" and s.approvals != "current":
                b.emit("begin_spec_approval", "spec_approval", task_id=tid, approvals=s.approvals)
            elif not dirty_oos:
                b.emit("begin", task_id=tid)
        elif cond == "implementation_result" and not dirty_oos:
            if s.subject_commit is None or (
                s.observed_head != s.subject_commit and not s.worktree_dirty
            ):
                b.emit("impl_subject_sync", "subject_sync", task_id=tid)
            b.emit("implementation_result", task_id=tid)
        elif cond == "final_route":
            if s.route == "REVIEW":
                _add_review_advice(b, tid, reviews, "implementation")
            b.emit("final_route", task_id=tid)
        elif cond == "implementation_review":
            _add_review_advice(b, tid, reviews, "implementation")
        elif cond == "code_approval":
            if s.evidence == "awaiting_implementation_review_or_finalization":
                b.emit("v2_finalization", "verification_finalization", task_id=tid)
            elif s.evidence != "passed":
                b.emit("verification_evidence", task_id=tid, evidence=s.evidence)
            _add_review_advice(b, tid, reviews, "implementation")
            b.emit("code_approval", task_id=tid, route=s.route, approvals=s.approvals)
        elif cond == "external_merge":
            key = (
                "external_merge_pass"
                if gate is not None and gate.passed
                else "external_merge_reject"
            )
            b.emit(key, "external_merge", task_id=tid)
        elif cond == "reverification":
            _add_reverification(b, s, codes, dirty_oos)
        elif cond == "retry_reason_or_escalation" and not dirty_oos:
            fev = next(
                (e for e in reversed(events) if e.get("event_type") == "verification_failed"), None
            )
            pl = fev.get("payload") if fev is not None else None
            det = isinstance(pl, Mapping) and any(
                bool(pl.get(k))
                for k in ("reason", "failure_reason", "error", "failed_checks", "abandoned")
            )
            has_ev = (
                s.evidence != "not_available"
                or det
                or any(r.get("outcome") == "REQUEST_CHANGES" for r in reviews)
            )
            refs = ["status:FAILED", f"evidence:{s.evidence}"] + (
                [f"events:seq-{fev.get('sequence')}"] if fev else []
            )
            b.emit(
                "failed_with_evidence" if has_ev else "failed_no_evidence",
                cond,
                refs,
                task_id=tid,
                evidence=s.evidence,
            )
        elif cond in {"block_resolution", "escalation_resolution"}:
            _add_blocked_advice(b, s, events, cond)
        elif cond not in {"implementation_result", "retry_reason_or_escalation"}:
            b.emit("unknown_condition", cond, task_id=tid)


def _is_mismatch(s: StatusSummary, gate: GateDecision) -> bool:
    gc = gate.reason_codes
    code_app = s.current_state in {"WAITING_FOR_FINAL_REVIEW", "APPROVED_FOR_MERGE", "MERGED"}
    v2_bad = any(
        c.startswith("GATE_V2_")
        or c in {"GATE_SPEC_STALE", "GATE_ASK_UNANSWERED", "GATE_ROUTE_INVALID"}
        for c in gc
    )
    app_bad = s.current_state == "APPROVED_FOR_MERGE" and (
        (s.merge_readiness == "gate_required" and not gate.passed)
        or (s.merge_readiness in {"not_ready", "reverification_required"} and gate.passed)
        or (not gate.passed and v2_bad)
    )
    route_bad = s.route not in {"not_available", "stale"} and (
        s.route != gate.route or s.verification_level != gate.verification_level
    )
    ev_bad = s.evidence == "passed" and (
        "GATE_EVIDENCE_STALE" in gc or "GATE_EVIDENCE_NOT_PASSED" in gc
    )
    ap_bad = s.approvals == "current" and (
        "GATE_SPEC_APPROVAL_STALE" in gc or (code_app and "GATE_CODE_APPROVAL_STALE" in gc)
    )
    return (
        app_bad
        or (s.current_state != "APPROVED_FOR_MERGE" and gate.passed)
        or route_bad
        or (s.classification == "fresh" and "GATE_CLASSIFICATION_STALE" in gc)
        or ev_bad
        or ap_bad
    )


def advise_task(repository_root: Path, task_id: str) -> dict[str, Any]:
    """Compose a strictly read-only, non-scoring advisory report from native services."""
    s, rec, reviews = (
        summarize_task(repository_root, task_id),
        load_task_record(repository_root, task_id),
        list_review_records(repository_root, task_id),
    )
    gate: GateDecision | None = None
    gate_err: AiflowError | None = None
    try:
        gate = evaluate_gate(repository_root, task_id)
    except AiflowError as error:
        gate_err = error
    frozen_sha = r if isinstance((r := rec.task.get("frozen_spec_sha256")), str) else None
    policy_sha = next(
        (
            p["policy_sha256"]
            for e in reversed(rec.events)
            if isinstance((p := e.get("payload")), Mapping)
            and isinstance(p.get("policy_sha256"), str)
            and p["policy_sha256"]
        ),
        None,
    )
    codes, dirty_oos, b = (
        list(gate.reason_codes) if gate is not None else [],
        _dirty_oos(s, rec.task),
        _AdviceBuilder(),
    )
    if dirty_oos:
        sfx = f" (+{len(dirty_oos) - 5} more)" if len(dirty_oos) > 5 else ""
        b.emit("worktree_dirty_out_of_scope", preview=", ".join(dirty_oos[:5]), suffix=sfx)
    elif s.worktree_dirty and not s.dirty_paths:
        b.emit("worktree_dirty_paths_unknown")
    if "GATE_SCOPE_OUT_OF_BOUNDS" in codes:
        b.emit("GATE_SCOPE_OUT_OF_BOUNDS")
    elif (
        "GATE_SCOPE_CHANGED" in codes
        and not dirty_oos
        and (not s.worktree_dirty or s.current_state not in {"IMPLEMENTING", "FAILED"})
    ):
        b.emit("GATE_SCOPE_CHANGED")
    if "GATE_REPOSITORY_CHANGED" in codes:
        b.emit("GATE_REPOSITORY_CHANGED")
    if gate_err is not None:
        if s.current_state != "NEW":
            b.emit(
                "gate_evaluation_unavailable",
                current_state=s.current_state,
                merge_readiness=s.merge_readiness,
                err_code=gate_err.code,
            )
    else:
        assert gate is not None
        if _is_mismatch(s, gate):
            b.emit(
                "status_gate_mismatch",
                current_state=s.current_state,
                merge_readiness=s.merge_readiness,
                gate_passed=gate.passed,
            )
        if (
            s.classification == "stale"
            and s.current_state not in {"NEW", "MERGED"}
            and "reverification" not in s.missing_conditions
        ):
            b.emit("classification_stale", task_id=s.task_id)
        if (
            "GATE_SPEC_STALE" in gate.reason_codes
            and frozen_sha is not None
            and "reverification" not in s.missing_conditions
        ):
            b.emit("GATE_SPEC_STALE", task_id=s.task_id)
    _add_condition_advice(b, s, rec.events, reviews, gate, codes, dirty_oos)
    return {
        "schema_version": ADVISORY_SCHEMA_VERSION,
        "design_version": ADVISORY_DESIGN_VERSION,
        "mode": ADVISORY_MODE,
        "purpose": ADVISORY_PURPOSE,
        "probability_status": ADVISORY_PROBABILITY_STATUS,
        "execution_allowed": False,
        "permission_effect": "none",
        "ledger_effect": "none",
        "task_id": s.task_id,
        "repository_id": s.repository_id,
        "lifecycle_state": s.current_state,
        "merge_readiness": s.merge_readiness,
        "effective_route": s.route,
        "effective_verification_level": s.verification_level,
        "bindings": {
            "base_commit": s.base_commit or None,
            "subject_commit": s.subject_commit,
            "frozen_spec_sha256": frozen_sha,
            "policy_sha256": policy_sha,
            "worktree_dirty": bool(s.worktree_dirty),
        },
        "native_constraints": {
            "missing_conditions": list(s.missing_conditions),
            "gate_passed": gate.passed if gate is not None else None,
            "gate_reason_codes": codes,
            "classification_freshness": s.classification,
            "approval_freshness": s.approvals,
            "evidence_freshness": s.evidence,
        },
        "advice_items": b.items,
    }


def format_advisory_text(report: Mapping[str, Any]) -> str:
    """Render an advisory report dict into concise, non-authorizing human-readable text."""
    c, b = report.get("native_constraints", {}), report.get("bindings", {})
    gp = c.get("gate_passed")
    glabel = "NOT_EVALUATED" if gp is None else ("PASS" if gp else "REJECT")
    items = report.get("advice_items", ())
    ex_f = str(bool(report.get("execution_allowed"))).lower()
    dt_f = str(bool(b.get("worktree_dirty"))).lower()
    pe, le, ps = (
        report.get("permission_effect"),
        report.get("ledger_effect"),
        report.get("probability_status"),
    )
    ls, mr = report.get("lifecycle_state"), report.get("merge_readiness")
    er, ev = report.get("effective_route"), report.get("effective_verification_level")
    reasons = ", ".join(c.get("gate_reason_codes", ())) or "none"
    missing = ", ".join(c.get("missing_conditions", ())) or "none"
    lines = [
        f"Advisory: {report.get('task_id')} ({report.get('mode')} / {report.get('purpose')})",
        f"State: {ls} | Merge readiness: {mr}",
        f"Route / verification: {er} / {ev}",
        (
            f"Non-authorizing: execution_allowed={ex_f} | permission_effect={pe} | "
            f"ledger_effect={le} | probability_status={ps}"
        ),
        f"Gate: {glabel} (reasons: {reasons})",
        f"Missing: {missing}",
        (
            f"Freshness: classification={c.get('classification_freshness')}, "
            f"approvals={c.get('approval_freshness')}, evidence={c.get('evidence_freshness')}"
        ),
        (
            f"Bindings: base={b.get('base_commit')}, subject={b.get('subject_commit')}, "
            f"spec={b.get('frozen_spec_sha256')}, policy={b.get('policy_sha256')}, "
            f"worktree_dirty={dt_f}"
        ),
    ]
    if not items:
        return "\n".join([*lines, "Advice items (0): none"])
    lines.append(f"Advice items ({len(items)}):")
    for i in items:
        hum = str(bool(i.get("requires_human"))).lower()
        refs = ", ".join(i.get("evidence_refs", ())) or "none"
        lines.extend(
            [
                (
                    f"- [{i.get('item_id')}] {i.get('category')} ({i.get('condition')}) "
                    f"[requires_human={hum}]: {i.get('reason')}"
                ),
                f"  Next: {i.get('suggested_next_step')}",
                f"  Refs: {refs}",
            ]
        )
    return "\n".join(lines)
