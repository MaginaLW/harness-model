"""Read-only, non-scoring advisory explanations over native AI Flow outputs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from aiflow.errors import AiflowError, ContractError
from aiflow.gate import GateDecision, evaluate_gate, needs_ask_renewal, needs_design_reapproval
from aiflow.git_context import AdvisoryGitError, guard_advisory_checkout
from aiflow.review_service import (
    latest_review_assessment,
    latest_review_event_from_log,
    list_review_records,
)
from aiflow.scope import assess_scope, reuse_advisory_commit_paths
from aiflow.status_service import StatusSummary, summarize_task
from aiflow.storage import read_task_dict
from aiflow.task_limits import design_only
from aiflow.task_service import ESCALATING_FAILURE_MARKERS, read_task_record_strict

ADVISORY_SCHEMA_VERSION, ADVISORY_DESIGN_VERSION = "1.0", "advisory-status-explanation-v0"
ADVISORY_MODE, ADVISORY_PURPOSE = "offline_advisory", "offline_status_explanation"
ADVISORY_PROBABILITY_STATUS = "unestimated"
ADVICE_CATEGORIES = frozenset(
    "continue_mechanical complete_machine_evidence repair_in_scope "
    "residual_human_decision retain_unknown stop_out_of_scope".split()
)
_BLOCKING_SEV = frozenset({"critical", "high"})
_BLOCK_EVENTS = frozenset(
    "task_blocked verification_blocked classification_blocked "
    "task_escalated verification_escalated".split()
)
_HUMAN_REASONS = frozenset(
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
design_review_stop|HD|Task scope ends at design review.|\
Keep the review record. Work beyond design review requires a separate mandate.|\
task:forbidden_actions,task:events.jsonl|1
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
review_missing|CM|No current approvable {stage} review is available.|\
Run `aiflow review context/record {task_id} --stage {stage}`.||0
failed_with_evidence|RS|Task is FAILED with evidence (evidence={evidence}).|\
Repair in scope and retry `aiflow begin {task_id}`.||0
failed_no_evidence|RU|Task is FAILED without evidence or failure details.|\
Collect verification evidence before retrying.||0
failed_escalation_required|HD|\
Task is FAILED with an escalating failure marker; retry is blocked until escalation.|\
Run `aiflow escalate {task_id} ...` before retrying.|status:FAILED|1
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
renew_code_approval|HD|The code approval no longer covers the current review.|\
Verify again, obtain a current implementation review and seek separate code approval.|\
gate:GATE_CODE_APPROVAL_STALE,task:approvals.json|1
renew_design_approval|HD|The design approval no longer covers the current review.|\
Reopen spec review via authorized escalation and reclassification or start a new task. \
Obtain a current design review and separate spec approval before continuing.|\
gate:GATE_SPEC_APPROVAL_STALE,task:approvals.json|1
reverify_fallback|ME|Merge readiness is {merge_readiness}; reverification needed.|\
Inspect stale bindings and run `aiflow verify {task_id}`.|status:merge_readiness|0
merged|CM|Task is already in terminal state MERGED{merge_note}.|\
No ledger steps remain (execution_allowed=false).|status:MERGED|0
ask_answer|HD|Task is WAITING_FOR_ASK; explicit selection required.|\
Run `aiflow answer {task_id} --options-file <F> --select <O> ...`.|\
status:ask_answer,status:WAITING_FOR_ASK|1
renew_ask|HD|The current specification lacks a matching ASK answer.|\
Escalate the changed specification on the current route (spec_changed), record the resolution, \
then reclassify. Obtain a new human selection in WAITING_FOR_ASK and complete any required \
design review and spec approval.|gate:GATE_ASK_UNANSWERED,task:events.jsonl|1
verification_result|CM|Task is VERIFYING and awaits verification completion.|\
Run `aiflow verify {task_id} --finalize --actor <ACTOR>`.|\
status:VERIFYING,status:verification_result|0
finalization|CM|Implementation review recorded; V2 finalization remains.|\
Run `aiflow verify {task_id} --finalize --actor <ACTOR>`.|status:finalization,task:evidence.json|0
classify_required|CM|State {current_state} requires native classification.|\
Record facts if needed and run `aiflow classify {task_id}`.|status:{condition}|0
spec_frozen|CM|Specification is not yet frozen.|{freeze_step}|status:spec_frozen,task:spec.md|0
spec_approval|HD|Route {route} requires spec approval (approvals={approvals}).|\
Once in scope with a current approvable review, seek separate spec approval \
via `aiflow approve {task_id} --type spec` (or standing_delegation).|\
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
Once in scope with passed verification and a current approvable review, seek separate code \
approval via `aiflow approve {task_id} --type code` (or standing_delegation).|\
status:code_approval,task:approvals.json|1
external_merge_pass|CM|Gate passed (advisory execution_allowed=false).|\
Merge externally, then `aiflow close {task_id} --result merged`.|\
status:APPROVED_FOR_MERGE,gate:PASS|0
external_merge_reject|ME|External merge pending, but Gate has not passed.|\
Resolve Gate reason codes before merging.|status:external_merge,gate:REJECT|0
verification_not_started|ME|\
Unverified changes exist with no active verification run ({drift_reason}; \
not REC-11 VERIFYING).|{next_step}|status:verification_run_state,status:{drift_reason}|0
verification_policy_unavailable|RU|\
Active Policy could not be established to guide verification ({policy_note}).|\
Restore or validate the repository Policy bundle before running verification.|\
status:verification_run_state|0
committed_scope_out_of_scope|OS|Committed paths outside allowed_scope: {preview}{suffix}.|\
Revert out-of-scope commits or escalate for scope before syncing or verifying.|\
status:observed_head,task:allowed_scope|0
committed_scope_unknown|RU|Committed paths could not be checked against allowed_scope.|\
Inspect git diff against allowed_scope before syncing or verifying.|\
status:observed_head|0
subject_sync_ineligible|RS|\
In-scope changes touch only other-task .ai/tasks/ paths ({preview}{suffix}), \
which cannot advance subject_commit via aiflow sync (VERIFY_SCOPE_EXCEEDED).|\
Revert those .ai/tasks/ changes, pair them with an in-scope non-.ai/tasks/ change, \
or handle them in their owning task before syncing or verifying.|\
status:observed_head,status:worktree_dirty|0
unknown_condition|RU|Unclassified missing condition '{condition}'.|\
Inspect `aiflow status {task_id}` and `aiflow gate {task_id}`.|status:{condition}|0
""".strip()
_SPECS = {
    k: (_CMAP[c], r, s, tuple(refs.split(",")) if refs else (), hum == "1")
    for row in _SPEC_TABLE.splitlines()
    for k, c, r, s, refs, hum in (row.split("|"),)
}
_BASE_KEYS = (
    "task_id current_state route approvals evidence classification "
    "merge_readiness observed_head subject_commit"
).split()


class _AdviceBuilder:
    """Collect ordered, deterministic advice items with sequential identifiers."""

    def __init__(self, s: StatusSummary | None = None, *, stopped: bool = False) -> None:
        self.stopped = stopped
        self._items: list[dict[str, Any]] = []
        self._seen: set[tuple[str, str]] = set()
        self._base: dict[str, Any] = {k: getattr(s, k) for k in _BASE_KEYS} if s is not None else {}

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
        self._items.append(
            {
                "item_id": f"ADV-{len(self._items) + 1:03d}",
                "category": category,
                "condition": condition,
                "reason": reason,
                "suggested_next_step": suggested_next_step,
                "evidence_refs": list(dict.fromkeys(evidence_refs)),
                "requires_human": bool(requires_human),
            }
        )

    def emit(
        self, key: str, cond: str | None = None, refs: Sequence[str] | None = None, **ctx: Any
    ) -> None:
        cat, rt, st, def_refs, hum = _SPECS[key]
        if self.stopped and key not in {
            "design_review_stop",
            "review_changes",
            "review_missing",
            "classify_required",
            "ask_answer",
            "spec_frozen",
            "failed_escalation_required",
        }:
            st = "Preserve existing files and report this constraint without changing the task."
        c = cond or key
        fmt = {**self._base, "condition": c, **ctx}
        r_list = list(refs) if refs is not None else [r.format(**fmt) for r in def_refs]
        self.add(cat, c, rt.format(**fmt), st.format(**fmt), r_list, requires_human=hum)

    @property
    def items(self) -> list[dict[str, Any]]:
        return list(self._items)


def _dirty_oos(
    summary: StatusSummary, task: Mapping[str, Any], repository_root: Path | None = None
) -> tuple[str, ...]:
    paths = tuple(dict.fromkeys((*summary.dirty_paths, *(summary.worktree_scope_paths or ()))))
    if not summary.worktree_dirty or not paths:
        return ()
    alw = task.get("allowed_scope")
    if isinstance(alw, list) and alw and all(isinstance(i, str) and i.strip() for i in alw):
        try:
            return assess_scope(
                paths,
                alw,
                task_id=summary.task_id,
                repository_root=repository_root,
                cache_patterns=(),
            ).out_of_scope
        except AiflowError:
            pass
    return paths


def _latest_reviews(
    root: Path, task_id: str, events: Sequence[Mapping[str, Any]]
) -> dict[str, Mapping[str, Any]]:
    """Use registration order for selection, even when an older review has a higher ID."""
    latest = {
        stage: latest_review_event_from_log(events, stage) for stage in ("design", "implementation")
    }
    # The event and record services each validate their own contiguous revision chains.
    records = {(r["review_id"], r["revision"]): r for r in list_review_records(root, task_id)}
    history: dict[str, list[Mapping[str, Any]]] = {}
    for event in events:
        if event.get("event_type") in {"review_recorded", "review_finding_resolved"}:
            payload = event["payload"]
            history.setdefault(payload["review_id"], []).append(payload)
    if any(rid not in history for rid, _ in records):
        raise ContractError("Unregistered review", code="REVIEW_IMMUTABLE_CONFLICT")
    if set(records) != {(rid, len(chain)) for rid, chain in history.items()}:
        raise ContractError("Review revision state mismatch", code="REVIEW_RECORD_INVALID")
    for (rid, _), record in records.items():
        initial, *resolutions = history[rid]
        if any(initial[k] != record[k] for k in ("review_stage", "context_sha256")):
            raise ContractError("Review context mismatch", code="REVIEW_CONTEXT_MISMATCH")
        # Each revision resolves exactly one finding. Match that transition to its event.
        for resolution in reversed(resolutions):
            path = Path("reviews") / f"{rid}-r{resolution['revision'] - 1:04d}.json"
            prior = read_task_dict(root, task_id, path, contract_name="review-record")
            changed = {
                new["finding_id"]
                for old, new in zip(prior["findings"], record["findings"], strict=True)
                if old["status"] != new["status"]
            }
            if changed != {resolution["finding_id"]}:
                raise ContractError("Review revision state mismatch", code="REVIEW_RECORD_INVALID")
            record = prior
    return {stage: records[ref] for stage, ref in latest.items() if ref is not None}


def _review_advice(
    root: Path, s: StatusSummary, stage: str, review: Mapping[str, Any] | None
) -> str | None:
    """Rebuild context only for a pending decision that needs this stage."""
    if review is None or s.classification == "not_available" or s.policy_kind == "unavailable":
        return "review_missing"
    if stage == "implementation" and (s.evidence == "not_available" or s.subject_commit is None):
        return "review_missing"
    try:
        latest_review_assessment(root, s.task_id, stage)
    except ContractError as error:
        if error.code in {"REVIEW_RECORD_MISSING", "REVIEW_RECORD_STALE"}:
            return "review_missing"
        if error.code != "REVIEW_OUTCOME_NOT_APPROVABLE":
            raise
    else:
        return None
    if review["outcome"] == "REQUEST_CHANGES" or any(
        f["status"] == "open" and f["severity"] in _BLOCKING_SEV for f in review["findings"]
    ):
        return "review_changes"
    return "review_missing"


def _add_blocked_advice(
    b: _AdviceBuilder, s: StatusSummary, events: Sequence[Mapping[str, Any]], cond: str
) -> None:
    ev = next((e for e in reversed(events) if e.get("event_type") in _BLOCK_EVENTS), None)
    seq = ev.get("sequence") if ev is not None else None
    resolved = isinstance(seq, int) and any(
        e.get("event_type") == "resolution_recorded"
        and isinstance(e.get("sequence"), int)
        and e["sequence"] > seq
        for e in events
    )
    if resolved:
        b.emit("resolved_after_block", cond, [f"events:seq-{seq}", "events:resolution_recorded"])
        return
    pl = ev.get("payload") if ev is not None else None
    rc, br, ns = (
        pl.get(k) if isinstance(pl, Mapping) else None
        for k in ("reason_code", "blocking_reasons", "next_step")
    )
    refs = [f"status:{s.current_state}"] + ([f"events:seq-{seq}"] if ev else [])
    has_rc, has_ns = (
        isinstance(rc, str) and bool(rc.strip()),
        isinstance(ns, str) and bool(ns.strip()),
    )
    if not (has_rc or (isinstance(br, list) and br) or has_ns):
        b.emit("block_missing_cause", cond, refs)
        return
    cause = str(rc) if has_rc else ", ".join(str(i) for i in br or [])
    if cond == "escalation_resolution" and isinstance(rc, str) and rc in _HUMAN_REASONS:
        b.emit("escalation_human", cond, refs, cause=cause)
        return
    g = f" ({ns})" if has_ns and not b.stopped else ""
    b.emit(
        "block_remediate", cond, refs, cause=cause, guidance=g, cause_or_ph=cause or "<CONDITION>"
    )


_VERIFY_CONDITIONS = frozenset(
    {
        "implementation_result",
        "verification_result",
        "finalization",
        "final_route",
        "code_approval",
        "reverification",
        "retry_reason_or_escalation",
    }
)


def _add_reverification(
    b: _AdviceBuilder,
    s: StatusSummary,
    codes: Sequence[str],
    *,
    scope_blocked: bool = False,
    policy_known: bool = True,
) -> None:
    suppress_verify = s.verification_run_state == "not_started" or scope_blocked or not policy_known
    sync_hit = (
        not suppress_verify
        and s.subject_commit is not None
        and s.observed_head != s.subject_commit
        and "GATE_REPOSITORY_CHANGED" not in codes
    )
    ev_hit = not suppress_verify and (
        s.evidence != "passed"
        or "GATE_EVIDENCE_STALE" in codes
        or "GATE_EVIDENCE_NOT_PASSED" in codes
    )
    app_hit = (
        s.approvals == "stale"
        or "GATE_SPEC_APPROVAL_STALE" in codes
        or "GATE_CODE_APPROVAL_STALE" in codes
    )
    rules = (
        (
            s.classification == "stale" or "GATE_CLASSIFICATION_STALE" in codes,
            "reverify_classification",
            "classification_stale",
        ),
        (sync_hit, "reverify_subject_sync", "subject_sync"),
        (ev_hit, "reverify_evidence", "reverification"),
        (app_hit, "reverify_approval", "approval_revalidation"),
    )
    added = False
    for hit, key, cond in rules:
        if hit:
            b.emit(key, cond)
            added = True
    if not added and not suppress_verify:
        b.emit("reverify_fallback", "reverification")


def _has_escalating_failure_marker(events: Sequence[Mapping[str, Any]]) -> bool:
    fail = next((e for e in reversed(events) if e.get("event_type") == "verification_failed"), None)
    pl = fail.get("payload") if fail is not None else None
    return isinstance(pl, Mapping) and any(bool(pl.get(m)) for m in ESCALATING_FAILURE_MARKERS)


def _verification_not_started_step(
    task_id: str,
    state: str,
    reason: str,
    *,
    escalating_failure: bool,
    node_policy: bool = False,
    node_v2: bool = False,
    head_matches_subject: bool = True,
    net_revert_to_subject: bool = False,
    restored_untracked_paths: tuple[str, ...] = (),
) -> str:
    if state == "FAILED" and escalating_failure:
        return (
            f"Failure recorded an escalating marker; run `aiflow escalate {task_id} ...` "
            "before retrying."
        )
    if restored_untracked_paths and reason == "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE":
        preview = ", ".join(restored_untracked_paths[:5])
        suffix = (
            f" (+{len(restored_untracked_paths) - 5} more)"
            if len(restored_untracked_paths) > 5
            else ""
        )
        return (
            f"Restored previously-deleted paths ({preview}{suffix}) are untracked, so net "
            f"sync eligibility relative to subject_commit cannot be determined until staged; "
            f"stage or discard them in scope, then re-run `aiflow status {task_id}` and "
            f"`aiflow advise {task_id}` to reassess before syncing, retrying, or verifying."
        )
    if net_revert_to_subject and reason == "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE":
        return (
            f"Worktree changes revert pending edits back to subject_commit (net non-governance "
            f"diff is empty, so `aiflow sync {task_id}` will not advance `subject_commit`); "
            f"commit or discard the revert in scope, then re-run `aiflow status {task_id}` and "
            f"`aiflow advise {task_id}` to reassess before syncing, retrying, or verifying."
        )
    verify_cmd = f"aiflow verify {task_id} --actor <VERIFIER>"
    if node_policy:
        verify_cmd += " --node-materials <SHA256>"
        if node_v2:
            verify_cmd += " --installed-mutations <IMUT-ID>"
    if node_v2 and state in {"VERIFIED", "WAITING_FOR_FINAL_REVIEW", "APPROVED_FOR_MERGE"}:
        new_verify_cmd = verify_cmd.replace(f"verify {task_id}", "verify <NEW-TASK-ID>", 1)
        if reason == "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT" and not head_matches_subject:
            return (
                f"Node V2 verification requires IMPLEMENTING ({state} is rejected with "
                f"VERIFY_STATE_INVALID) and HEAD differs from subject_commit (same-task "
                f"recovery classification fails with CLASSIFICATION_GIT_MISMATCH because sync "
                f"will not advance over task-only commits); start a new task <NEW-TASK-ID> on "
                f"the target HEAD, prepare fresh installed mutations, then run `{new_verify_cmd}`."
            )
        reenter = (
            f"Node V2 verification requires IMPLEMENTING ({state} is rejected with "
            f"VERIFY_STATE_INVALID and sync preserves {state}); re-enter IMPLEMENTING via "
            f"`aiflow escalate {task_id} ...` -> `aiflow resolve` (with applicable authorization) "
            f"-> `aiflow classify` -> required ASK `answer` and/or design review + "
            f"`approve --type spec` to reach READY_TO_IMPLEMENT -> `aiflow begin`, prepare "
            f"fresh installed mutations, and run `{verify_cmd}` (or start a new task "
            f"<NEW-TASK-ID> and run `{new_verify_cmd}`)."
        )
        if reason == "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE":
            return (
                f"Commit in-scope changes, run `aiflow sync {task_id} --actor <ACTOR>` and "
                f"confirm `subject_commit` advances to HEAD. {reenter}"
            )
        if reason == "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT":
            return (
                f"Run `aiflow sync {task_id} --actor <ACTOR>` and confirm `subject_commit` "
                f"advances to HEAD. {reenter}"
            )
        return reenter
    if state == "FAILED":
        if reason == "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE":
            return (
                f"Check scope, commit in-scope changes, run `aiflow sync {task_id} "
                f"--actor <ACTOR>` and confirm `subject_commit` advances to HEAD, then run "
                f"`aiflow begin {task_id} --actor <ACTOR> --reason <FIX>` and `{verify_cmd}`."
            )
        if reason == "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT":
            return (
                f"Check scope, run `aiflow sync {task_id} --actor <ACTOR>` and confirm "
                f"`subject_commit` advances to HEAD, then run "
                f"`aiflow begin {task_id} --actor <ACTOR> --reason <FIX>` and "
                f"`{verify_cmd}`."
            )
        return (
            f"Run `aiflow begin {task_id} --actor <ACTOR> --reason <FIX>`, then run `{verify_cmd}`."
        )
    if reason == "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE":
        return (
            f"Commit in-scope changes, run `aiflow sync {task_id} --actor <ACTOR>` and confirm "
            f"`subject_commit` advances to HEAD, then run `{verify_cmd}`."
        )
    if reason == "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT":
        return (
            f"Run `aiflow sync {task_id} --actor <ACTOR>` and confirm `subject_commit` advances "
            f"to HEAD, then run `{verify_cmd}`."
        )
    return f"Run `{verify_cmd}` (task is not in VERIFYING / REC-11)."


def _merged_commit(events: Sequence[Mapping[str, Any]]) -> str | None:
    for ev in reversed(events):
        if ev.get("event_type") != "merge_recorded":
            continue
        payload = ev.get("payload")
        if isinstance(payload, Mapping):
            mc = payload.get("merge_commit")
            return mc.strip() if isinstance(mc, str) and mc.strip() else None
        return None
    return None


def _add_condition_advice(
    b: _AdviceBuilder,
    root: Path,
    s: StatusSummary,
    events: Sequence[Mapping[str, Any]],
    reviews: Mapping[str, Mapping[str, Any]],
    gate: GateDecision | None,
    codes: Sequence[str],
    *,
    scope_blocked: bool = False,
    policy_known: bool = True,
    new_task_only: bool = False,
    escalating_failure: bool = False,
) -> None:
    def add_review(stage: str) -> None:
        review = reviews.get(stage)
        key = _review_advice(root, s, stage, review)
        if key:
            ref = f"{review['review_id']}-r{review['revision']:04d}" if review else stage
            b.emit(key, f"{stage}_review", [f"reviews:{ref}"], stage=stage)

    if s.current_state == "MERGED" and not s.missing_conditions:
        mc = _merged_commit(events)
        b.emit("merged", merge_note=f" (merge commit {mc[:12]})" if mc else "")
        return
    if b.stopped and s.current_state not in {"NEW", "CLASSIFIED", "WAITING_FOR_ASK"}:
        if s.current_state in {"WAITING_FOR_SPEC_REVIEW", "READY_TO_IMPLEMENT"}:
            add_review("design")
        elif s.current_state in {"BLOCKED", "ESCALATED"}:
            for cond in s.missing_conditions:
                _add_blocked_advice(b, s, events, cond)
        b.emit("design_review_stop")
        return
    if needs_ask_renewal(s.current_state, codes):
        b.emit("renew_ask", "ask_answer")
        return
    block_verify = s.verification_run_state == "not_started" or scope_blocked or not policy_known
    # Scope and classification blockers must not hide a lost design approval.
    renew_design = needs_design_reapproval(s.current_state, s.verification_level, codes)
    renew_code = (
        s.verification_level in {"V0", "V1"}
        and s.classification == "fresh"
        and s.current_state == "APPROVED_FOR_MERGE"
        and not block_verify
        and s.evidence == "passed"
        and "GATE_CODE_APPROVAL_STALE" in codes
    )
    if renew_design:
        add_review("design")
    if renew_code:
        add_review("implementation")
    if renew_design or renew_code:
        b.emit(
            "renew_design_approval" if renew_design else "renew_code_approval",
            "approval_revalidation",
        )
        return
    for cond in s.missing_conditions:
        if cond == "ask_answer":
            b.emit(cond)
        elif cond == "verification_result":
            if not scope_blocked and policy_known:
                b.emit(cond)
        elif cond == "finalization":
            if not block_verify:
                b.emit(cond)
        elif cond in {"classification", "route_resolution"}:
            b.emit("classify_required", cond)
        elif cond == "spec_frozen":
            has_ask = any(e.get("event_type") == "ask_answered" for e in events)
            prefix = "" if has_ask else f"`aiflow answer {s.task_id}` or "
            b.emit(
                "spec_frozen",
                freeze_step=f"Run {prefix}`aiflow freeze {s.task_id} --actor <ACTOR>`.",
            )
        elif cond == "spec_approval":
            add_review("design")
            b.emit("spec_approval")
        elif cond == "begin":
            if s.classification != "fresh":
                b.emit("begin_classification", "classification_freshness")
            elif s.route == "REVIEW" and s.approvals != "current":
                b.emit("begin_spec_approval", "spec_approval")
            elif not scope_blocked:
                b.emit("begin")
        elif cond == "implementation_result" and not block_verify:
            if s.subject_commit is None or (
                s.observed_head != s.subject_commit and not s.worktree_dirty
            ):
                b.emit("impl_subject_sync", "subject_sync")
            b.emit("implementation_result")
        elif cond == "final_route":
            if not block_verify:
                if s.route == "REVIEW":
                    add_review("implementation")
                b.emit("final_route")
        elif cond == "implementation_review":
            if not new_task_only:
                add_review("implementation")
        elif cond == "code_approval":
            if s.evidence == "awaiting_implementation_review_or_finalization" and not block_verify:
                b.emit("v2_finalization", "verification_finalization")
            elif s.evidence != "passed" and not block_verify:
                b.emit("verification_evidence")
            if not new_task_only:
                add_review("implementation")
                b.emit("code_approval")
        elif cond == "external_merge":
            k = (
                "external_merge_pass"
                if gate is not None and gate.passed and not block_verify
                else "external_merge_reject"
            )
            b.emit(k, "external_merge")
        elif cond == "reverification":
            if not new_task_only:
                _add_reverification(
                    b, s, codes, scope_blocked=scope_blocked, policy_known=policy_known
                )
        elif cond == "retry_reason_or_escalation" and not block_verify and not escalating_failure:
            fev = next(
                (e for e in reversed(events) if e.get("event_type") == "verification_failed"), None
            )
            pl = fev.get("payload") if fev is not None else None
            fail_k = ("reason", "failure_reason", "error", "failed_checks", "abandoned")
            det = isinstance(pl, Mapping) and any(bool(pl.get(k)) for k in fail_k)
            has_ev = (
                s.evidence != "not_available"
                or det
                or any(
                    r["outcome"] == "REQUEST_CHANGES"
                    and _review_advice(root, s, stage, r) == "review_changes"
                    for stage, r in reviews.items()
                )
            )
            refs = ["status:FAILED", f"evidence:{s.evidence}"] + (
                [f"events:seq-{fev.get('sequence')}"] if fev else []
            )
            b.emit("failed_with_evidence" if has_ev else "failed_no_evidence", cond, refs)
        elif cond in {"block_resolution", "escalation_resolution"}:
            _add_blocked_advice(b, s, events, cond)
        elif cond not in {"implementation_result", "retry_reason_or_escalation"}:
            b.emit("unknown_condition", cond)


def _is_mismatch(s: StatusSummary, gate: GateDecision) -> bool:
    gc = gate.reason_codes
    code_app = s.current_state in {"WAITING_FOR_FINAL_REVIEW", "APPROVED_FOR_MERGE", "MERGED"}
    v2_codes = {"GATE_SPEC_STALE", "GATE_ASK_UNANSWERED", "GATE_ROUTE_INVALID"}
    v2_bad = any(c.startswith("GATE_V2_") or c in v2_codes for c in gc)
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
    with guard_advisory_checkout(), reuse_advisory_commit_paths():
        s = summarize_task(repository_root, task_id)
        rec = read_task_record_strict(repository_root, task_id)
        reviews = _latest_reviews(repository_root, task_id, rec.events)
        gate: GateDecision | None = None
        gate_err: AiflowError | None = None
        try:
            gate = evaluate_gate(repository_root, task_id)
        except AdvisoryGitError:
            raise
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
    codes = list(gate.reason_codes) if gate is not None else []
    renew_design = needs_design_reapproval(s.current_state, s.verification_level, codes)
    dirty_oos = _dirty_oos(s, rec.task, repository_root)
    unknown_dirty = s.worktree_dirty and not s.dirty_paths and not s.worktree_scope_paths
    committed_oos = s.committed_scope_oos
    committed_unknown = committed_oos is None
    sync_ineligible = tuple(
        p for p in s.sync_ineligible_paths if p not in dirty_oos and p not in (committed_oos or ())
    )
    policy_known = s.policy_kind in {"python", "node", "node_3_2"}
    scope_blocked = (
        bool(dirty_oos)
        or unknown_dirty
        or bool(committed_oos)
        or committed_unknown
        or bool(sync_ineligible)
        or "GATE_SCOPE_OUT_OF_BOUNDS" in codes
        or ("GATE_REPOSITORY_CHANGED" in codes and s.current_state != "MERGED")
    )
    verify_relevant = s.verification_run_state == "not_started" or any(
        c in _VERIFY_CONDITIONS for c in s.missing_conditions
    )
    head_matches_subject = s.subject_commit is not None and s.observed_head == s.subject_commit
    node_v2 = s.policy_kind == "node_3_2" and s.verification_level == "V2"
    new_task_only = (
        not scope_blocked
        and policy_known
        and node_v2
        and s.current_state in {"VERIFIED", "WAITING_FOR_FINAL_REVIEW", "APPROVED_FOR_MERGE"}
        and s.verification_run_state == "not_started"
        and s.verification_drift_reason == "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
        and not head_matches_subject
    )
    stopped = s.current_state != "MERGED" and design_only(rec.task, rec.events)
    b = _AdviceBuilder(s, stopped=stopped)
    terminal_merged = s.current_state == "MERGED" and not s.missing_conditions and gate_err is None
    if not terminal_merged:
        if dirty_oos:
            sfx = f" (+{len(dirty_oos) - 5} more)" if len(dirty_oos) > 5 else ""
            b.emit("worktree_dirty_out_of_scope", preview=", ".join(dirty_oos[:5]), suffix=sfx)
        elif unknown_dirty:
            b.emit("worktree_dirty_paths_unknown")
        if committed_oos:
            csfx = f" (+{len(committed_oos) - 5} more)" if len(committed_oos) > 5 else ""
            b.emit(
                "committed_scope_out_of_scope", preview=", ".join(committed_oos[:5]), suffix=csfx
            )
        elif committed_unknown:
            b.emit("committed_scope_unknown")
        if sync_ineligible:
            ssfx = f" (+{len(sync_ineligible) - 5} more)" if len(sync_ineligible) > 5 else ""
            b.emit(
                "subject_sync_ineligible",
                preview=", ".join(sync_ineligible[:5]),
                suffix=ssfx,
            )
        for gcode in ("GATE_SCOPE_OUT_OF_BOUNDS", "GATE_REPOSITORY_CHANGED"):
            if gcode in codes:
                b.emit(gcode)
        if (
            "GATE_SCOPE_OUT_OF_BOUNDS" not in codes
            and "GATE_SCOPE_CHANGED" in codes
            and not dirty_oos
            and not committed_oos
            and not sync_ineligible
            and (not s.worktree_dirty or s.current_state not in {"IMPLEMENTING", "FAILED"})
        ):
            b.emit("GATE_SCOPE_CHANGED")
        if gate_err is not None:
            if s.current_state != "NEW":
                b.emit("gate_evaluation_unavailable", err_code=gate_err.code)
        else:
            assert gate is not None
            if _is_mismatch(s, gate):
                b.emit("status_gate_mismatch", gate_passed=gate.passed)
            if ("reverification" not in s.missing_conditions or renew_design) and not new_task_only:
                if s.classification == "stale" and s.current_state not in {"NEW", "MERGED"}:
                    b.emit("classification_stale")
                if "GATE_SPEC_STALE" in gate.reason_codes and frozen_sha is not None:
                    b.emit("GATE_SPEC_STALE")
        if not policy_known and verify_relevant:
            b.emit(
                "verification_policy_unavailable",
                policy_note=s.verification_drift_reason or s.verification_run_state,
            )
        escalating_failure = s.current_state == "FAILED" and _has_escalating_failure_marker(
            rec.events
        )
        emitted_drift_escalation = False
        if (
            not stopped
            and not scope_blocked
            and policy_known
            and not renew_design
            and s.verification_run_state == "not_started"
            and s.verification_drift_reason is not None
        ):
            is_node = s.policy_kind != "python"
            emitted_drift_escalation = escalating_failure
            b.emit(
                "verification_not_started",
                drift_reason=s.verification_drift_reason,
                next_step=_verification_not_started_step(
                    s.task_id,
                    s.current_state,
                    s.verification_drift_reason,
                    escalating_failure=escalating_failure,
                    node_policy=is_node,
                    node_v2=node_v2,
                    head_matches_subject=head_matches_subject,
                    net_revert_to_subject=s.net_revert_to_subject,
                    restored_untracked_paths=s.restored_untracked_paths,
                ),
            )
        if escalating_failure and not emitted_drift_escalation:
            fev = next(
                (e for e in reversed(rec.events) if e.get("event_type") == "verification_failed"),
                None,
            )
            esc_refs = ["status:FAILED"] + (
                [f"events:seq-{fev.get('sequence')}"] if fev is not None else []
            )
            b.emit("failed_escalation_required", "retry_reason_or_escalation", esc_refs)
    else:
        escalating_failure = False
    _add_condition_advice(
        b,
        repository_root,
        s,
        rec.events,
        reviews,
        gate,
        codes,
        scope_blocked=scope_blocked,
        policy_known=policy_known,
        new_task_only=new_task_only,
        escalating_failure=escalating_failure,
    )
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
            "verification_run_state": s.verification_run_state,
            "verification_drift_reason": s.verification_drift_reason,
        },
        "advice_items": b.items,
    }


def compact_advisory(report: Mapping[str, Any]) -> dict[str, Any]:
    """Project one report without recomputing decisions or losing recovery constraints."""
    # The same condition can require escalation, reassessment, or a normal retry.
    fields = ["category", "condition", "requires_human", "evidence_refs", "suggested_next_step"]
    if report["lifecycle_state"] in {"BLOCKED", "ESCALATED"}:
        fields.append("reason")
    bindings = report["bindings"]
    return {
        "task_id": report["task_id"],
        "lifecycle_state": report["lifecycle_state"],
        "merge_readiness": report["merge_readiness"],
        "effective_route": report["effective_route"],
        "effective_verification_level": report["effective_verification_level"],
        "execution_allowed": report["execution_allowed"],
        "bindings": {key: bindings[key] for key in ("subject_commit", "worktree_dirty")},
        "native_constraints": report["native_constraints"],
        "advice_items": [{key: item[key] for key in fields} for item in report["advice_items"]],
    }


def format_advisory_text(report: Mapping[str, Any]) -> str:
    """Render an advisory report dict into concise, non-authorizing human-readable text."""
    r, c, b = report, report.get("native_constraints", {}), report.get("bindings", {})
    gp = c.get("gate_passed")
    terminal_merged = (
        r.get("lifecycle_state") == "MERGED" and not c.get("missing_conditions") and gp is not None
    )
    glabel = "NOT_EVALUATED" if gp is None else ("PASS" if gp else "REJECT")
    gate_line = (
        "Gate: HISTORICAL (terminal MERGED)"
        if terminal_merged
        else f"Gate: {glabel} (reasons: {', '.join(c.get('gate_reason_codes', ())) or 'none'})"
    )
    items = r.get("advice_items", ())

    def _low(v: Any) -> str:
        return str(bool(v)).lower()

    na = (
        f"Non-authorizing: execution_allowed={_low(r.get('execution_allowed'))} | "
        f"permission_effect={r.get('permission_effect')} | "
        f"ledger_effect={r.get('ledger_effect')} | "
        f"probability_status={r.get('probability_status')}"
    )
    fr = (
        f"Freshness: classification={c.get('classification_freshness')}, "
        f"approvals={c.get('approval_freshness')}, evidence={c.get('evidence_freshness')}"
    )
    bd = (
        f"Bindings: base={b.get('base_commit')}, subject={b.get('subject_commit')}, "
        f"spec={b.get('frozen_spec_sha256')}, policy={b.get('policy_sha256')}, "
        f"worktree_dirty={_low(b.get('worktree_dirty'))}"
    )
    vstate, vreason = c.get("verification_run_state"), c.get("verification_drift_reason")
    vlines = (
        [
            "Verification run: "
            + vstate
            + (f" ({vreason})" if isinstance(vreason, str) and vreason else "")
        ]
        if isinstance(vstate, str)
        else []
    )
    lines = [
        f"Advisory: {r.get('task_id')} ({r.get('mode')} / {r.get('purpose')})",
        f"State: {r.get('lifecycle_state')} | Merge readiness: {r.get('merge_readiness')}",
        f"Route / verification: {r.get('effective_route')} / "
        f"{r.get('effective_verification_level')}",
        na,
        gate_line,
        f"Missing: {', '.join(c.get('missing_conditions', ())) or 'none'}",
        fr,
        *vlines,
        bd,
    ]
    if not items:
        return "\n".join([*lines, "Advice items (0): none"])
    lines.append(f"Advice items ({len(items)}):")
    for i in items:
        refs = ", ".join(i.get("evidence_refs", ())) or "none"
        hdr = (
            f"- [{i.get('item_id')}] {i.get('category')} ({i.get('condition')}) "
            f"[requires_human={_low(i.get('requires_human'))}]: {i.get('reason')}"
        )
        lines.extend([hdr, f"  Next: {i.get('suggested_next_step')}", f"  Refs: {refs}"])
    return "\n".join(lines)
