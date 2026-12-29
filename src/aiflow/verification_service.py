"""Verification orchestration across plan, runner, Git binding, evidence, and state."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Literal, cast

from aiflow import evidence as ev_m
from aiflow import verification as vf_m
from aiflow import verifier_service as vs
from aiflow.contracts import require_valid_contract
from aiflow.decision_units import parse_decision_units
from aiflow.errors import AiflowError, ContractError
from aiflow.evidence import save_evidence, validate_v2_snapshot
from aiflow.freshness import current_classification_input_digest, evaluate_freshness
from aiflow.git_context import (
    VerificationGitAssessment,
    VerificationGitBinding,
    evaluate_verification_git_context,
)
from aiflow.mutation_evidence import (
    TargetedMutationFacts,
    consume_targeted_mutation_evidence,
    record_targeted_mutation_evidence,
)
from aiflow.policy import PolicyBundle, is_node_policy, is_node_policy_candidate, load_policy_bundle
from aiflow.process_runner import ProcessResult, run_execution
from aiflow.review_service import ReviewAssessment, latest_review_assessment
from aiflow.specification import specification_digest
from aiflow.state import utc_timestamp
from aiflow.storage import read_task_json, resolve_task_path
from aiflow.task_service import (
    TaskRecord,
    evaluate_and_sync_verification_subject,
    load_task_record,
    read_task_record_strict,
    transition_task_record,
)
from aiflow.verification import VerificationContext, VerificationPlan, parse_verification_plan
from aiflow.verifier_service import (
    build_verifier_context,
    load_verifier_context,
    validate_verifier_actor,
    validate_verifier_context_current,
)

VersionProbe = Callable[[vf_m.VerificationCheck], str]
_V2_CH11_IDS = frozenset({"targeted_mutation"})
_MUT_VER = "aiflow-mutation-evidence-v2"
_ACTOR_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]*")
_IMUT_RE = re.compile(r"IMUT-[0-9a-f]{16}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")


def _req(ok: bool, code: str, msg: str = "") -> None:
    if not ok:
        raise ContractError(msg or f"Verification failed: {code}", code=code)


@dataclass(frozen=True)
class VerifyResult:
    """One completed verification run and its externally useful outcome."""

    task_id: str
    conclusion: Literal["passed", "failed", "provisional"]
    state: str | None
    evidence_path: Path
    reason_codes: tuple[str, ...]


def _v2_targeted_mutation_artifact(root: Path, tid: str, subj: str) -> TargetedMutationFacts:
    """Collect once, then replay the exact immutable task-bound artifact."""
    rec = record_targeted_mutation_evidence(root, tid, subj)
    return consume_targeted_mutation_evidence(root, tid, {}, recorded_artifact=rec)


def _missing_mutation_projection(task_id: str) -> dict[str, object]:
    """Return a schema-shaped sentinel that the public consumer rejects."""
    return {
        "evidence_ref": (
            f".ai/tasks/{task_id}/logs/MUTRUN-19700101T000000Z-0000000000000000/"
            "targeted-mutation/evidence.json"
        ),
        "mutation_evidence_sha256": "0" * 64,
        "manifest_ref": ".ai/mutations/phase-02-critical-manifest.json",
        "results": [
            {"mutation_id": f"MUT-V2-{i:03d}", "outcome": "unverified", "log_ref": None}
            for i in range(1, 6)
        ],
    }


def _mut_from_facts(
    tid: str, f: TargetedMutationFacts | None, err_code: str = "MUTATION_EVIDENCE_INVALID"
) -> tuple[dict[str, object], TargetedMutationFacts]:
    ok = (
        f is not None
        and isinstance(f.evidence_ref, str)
        and isinstance(f.mutation_evidence_sha256, str)
        and isinstance(f.manifest_ref, str)
        and len(f.results) == 5
    )
    if ok and f is not None:
        return {
            "evidence_ref": f.evidence_ref,
            "mutation_evidence_sha256": f.mutation_evidence_sha256,
            "manifest_ref": f.manifest_ref,
            "results": [dict(i) for i in f.results],
        }, f
    p = _missing_mutation_projection(tid)
    if f is None:
        res = cast(list[Mapping[str, object]], p["results"])
        f = TargetedMutationFacts(
            False, err_code, str(p["evidence_ref"]), "0" * 64, str(p["manifest_ref"]), tuple(res)
        )
    return p, f


def _targeted_mut(
    root: Path,
    tid: str,
    subj: str,
    collect: bool,
    *,
    missing_reason: str = "MUTATION_EVIDENCE_MISSING",
) -> tuple[dict[str, object], TargetedMutationFacts]:
    if not collect:
        return _mut_from_facts(tid, None, missing_reason)
    try:
        return _mut_from_facts(tid, _v2_targeted_mutation_artifact(root, tid, subj))
    except AiflowError as err:
        return _mut_from_facts(
            tid, None, err.code if err.code.startswith("ACTION_") else "MUTATION_EVIDENCE_INVALID"
        )


def _run_id() -> str:
    return datetime.now(timezone.utc).strftime("run-%Y%m%dT%H%M%S%fZ")


def _default_version_probe(chk: vf_m.VerificationCheck) -> str:
    if len(chk.argv) >= 3 and chk.argv[1] == "-m":
        pkg: str | None = chk.argv[2].split(".", 1)[0]
    else:
        pkg = "diff-cover" if Path(chk.argv[0]).name.startswith("diff-cover") else None
    if pkg == "aiflow":
        return "aiflow-local"
    if pkg is None:
        return f"{Path(chk.argv[0]).name}:available"
    try:
        return f"{pkg}:{version(pkg)}"
    except PackageNotFoundError:
        return f"{pkg}:available"


def _read_spec(root: Path, tid: str) -> str:
    return vs.read_spec_digest(root, tid, code="VERIFY_SPEC_STALE")[0]


def _classification(root: Path, tid: str) -> dict[str, object]:
    val = read_task_json(root, tid, "classification.json", contract_name="classification")
    _req(isinstance(val, dict), "VERIFY_CLASSIFICATION_STALE")
    assert isinstance(val, dict)
    return val


def _require_fresh_inputs(
    root: Path, rec: TaskRecord, cls: Mapping[str, object], bundle: PolicyBundle, spec_sha: str
) -> None:
    task = rec.task
    dig, synced = current_classification_input_digest(
        task, parse_decision_units(task), cls, rec.events
    )
    cur = vs.base_freshness(task, bundle.sha256, spec_sha, dig, subject_synchronized=synced)
    _req(
        evaluate_freshness("classification", cls, cur).status == "fresh",
        "VERIFY_CLASSIFICATION_STALE",
    )
    _req(task.get("frozen_spec_sha256") == spec_sha, "VERIFY_SPEC_STALE")
    raw_c = cls.get("classifications")
    entries = raw_c if isinstance(raw_c, list) else ()
    rev_ids = {
        str(e["decision_unit_id"])
        for e in entries
        if isinstance(e, Mapping) and e.get("route") == "REVIEW"
    }
    if not rev_ids:
        return
    tid = str(task["task_id"])
    _req(resolve_task_path(root, tid, "approvals.json").is_file(), "VERIFY_APPROVAL_STALE")
    apps = read_task_json(root, tid, "approvals.json")
    _req(isinstance(apps, list), "VERIFY_APPROVAL_STALE")
    assert isinstance(apps, list)
    cur_apps: set[str] = set()
    for app in apps:
        if not isinstance(app, dict):
            continue
        try:
            require_valid_contract("approval", app)
        except ContractError:
            continue
        if (
            app.get("approval_type") == "spec"
            and evaluate_freshness("spec_approval", app, cur).status == "fresh"
        ):
            cur_apps.add(str(app.get("decision_unit_id")))
    _req(rev_ids.issubset(cur_apps), "VERIFY_APPROVAL_STALE")


def _load_fresh(
    root: Path, tid: str, rec: TaskRecord
) -> tuple[dict[str, object], PolicyBundle, str]:
    cls, bundle, spec_sha = (
        _classification(root, tid),
        load_policy_bundle(root),
        specification_digest(_read_spec(root, tid)),
    )
    _require_fresh_inputs(root, rec, cls, bundle, spec_sha)
    return cls, bundle, spec_sha


def _ci_paths(ci_run_dir: Path | None, output: Path | None) -> tuple[Path, Path]:
    _req(ci_run_dir is not None and output is not None, "CI_RUN_DIR_INVALID")
    assert ci_run_dir is not None and output is not None
    root, target = ci_run_dir.resolve(), output.resolve()
    _req(root.is_dir() and target != root and target.parent == root, "CI_OUTPUT_INVALID")
    try:
        target.relative_to(root)
    except ValueError as err:
        raise ContractError("CI output escapes run directory", code="CI_OUTPUT_INVALID") from err
    return root, target


def _ci_git_assessment(root: Path, tid: str, rec: TaskRecord) -> VerificationGitAssessment:
    t, fields = rec.task, ("repository_id", "branch", "base_commit", "subject_commit")
    sc = t.get("allowed_scope")
    ok_sc = isinstance(sc, list) and all(isinstance(i, str) for i in sc)
    _req(ok_sc and all(isinstance(t.get(f), str) for f in fields), "VERIFY_BINDING_INVALID")
    assert isinstance(sc, list)
    bnd = VerificationGitBinding(*(str(t[f]) for f in fields))
    res = evaluate_verification_git_context(
        root, task_id=tid, allowed_scope=tuple(sc), binding=bnd, mode="final"
    )
    _req(res.gate_eligible, "VERIFY_GIT_STALE")
    return res


def _selected_plan(plan: VerificationPlan, check_ids: Sequence[str]) -> VerificationPlan:
    sel = tuple(dict.fromkeys(check_ids))
    if not sel:
        return plan
    known = {c.check_id for c in plan.checks}
    _req(not any(i not in known for i in sel), "VERIFY_CHECK_UNKNOWN")
    w = set(sel)
    chks = tuple(c for c in plan.checks if c.check_id in w)
    exs = []
    for ex in plan.executions:
        if ret := tuple(i for i in ex.check_ids if i in w):
            to = max(c.timeout_seconds for c in chks if c.check_id in ret)
            exs.append(
                vf_m.VerificationExecution(
                    ex.execution_id, ex.argv, ex.environment, ex.cwd, to, ret
                )
            )
    blk = tuple(r for r in plan.blocking_reasons if r.rsplit(":", 1)[-1] in w)
    unv = tuple(i for i in plan.unverified_check_ids if i in w)
    return VerificationPlan(
        plan.level, plan.run_dir, chks, tuple(exs), blk, unv, plan.comparison_subject
    )


def _empty_plan(plan: VerificationPlan) -> VerificationPlan:
    return VerificationPlan(plan.level, plan.run_dir, (), (), (), (), plan.comparison_subject)


def _v2_plans(
    plan: VerificationPlan, check_ids: Sequence[str]
) -> tuple[VerificationPlan, tuple[vf_m.VerificationCheck, ...]]:
    """Execute V1 plus runnable V2 checks, retaining pending mutation evidence."""
    sel = tuple(dict.fromkeys(check_ids))
    known = {c.check_id for c in plan.checks}
    _req(not any(i not in known for i in sel), "VERIFY_CHECK_UNKNOWN")
    dflts = (*vf_m.V1_CHECK_IDS, "acceptance", "integration")
    runnable = frozenset(dflts)
    ex_ids = tuple(i for i in (sel or dflts) if i in known and i in runnable)
    ep = _selected_plan(plan, ex_ids) if ex_ids else _empty_plan(plan)
    ev_ids = set(ex_ids) | set(vf_m.V2_EXTRA_CHECK_IDS)
    return ep, tuple(c for c in plan.checks if c.check_id in ev_ids)


def _review_ref(a: ReviewAssessment) -> dict[str, str]:
    return {
        "review_id": str(a.record["review_id"]),
        "context_sha256": str(a.context["context_sha256"]),
    }


def _independent_verifier_result() -> ProcessResult:
    now = utc_timestamp()
    msg = "task-local implementer and verifier actor labels differ; identity is unauthenticated"
    return ProcessResult(
        "ROLE-CHECK", "independent_verifier", msg, now, now, 0, 0, False, "", "", "passed", None
    )


def _upgrade_v2_pre_evidence(
    evidence: dict[str, object],
    mutation_projection: Mapping[str, object],
    mutation_facts: TargetedMutationFacts,
    verifier_actor: str,
    verifier_context_sha256: str,
    design_review: ReviewAssessment,
    provisional_check_ids: Sequence[str] = (),
) -> dict[str, object]:
    ev, mut_proj, mut_facts = evidence, mutation_projection, mutation_facts
    actor, ctx_sha, design, prov_ids = (
        verifier_actor,
        verifier_context_sha256,
        design_review,
        provisional_check_ids,
    )
    chks = ev.get("checks") if isinstance(ev.get("checks"), list) else []
    assert isinstance(chks, list)
    ok_m, m_rc = mut_facts.passed, mut_facts.reason_code
    mut_upd = {
        "status": "passed" if ok_m else "failed",
        "reason_code": m_rc,
        "exit_code": 0 if ok_m else 1,
        "timed_out": False,
        "duration_ms": 0,
        "stdout_log_ref": None,
        "stderr_log_ref": None,
        "command_summary": "loader-validated targeted mutation evidence",
        "tool_version": _MUT_VER,
    }
    for c in chks:
        if isinstance(c, dict) and c.get("check_id") in _V2_CH11_IDS:
            c.update(mut_upd)
    raw_u = ev.get("unverified_scenarios")
    unv_in = raw_u if isinstance(raw_u, list) else ()
    unv = {str(r) for r in unv_in if not any(f"check:{i}:" in str(r) for i in _V2_CH11_IDS)}
    if not ok_m:
        unv.add(f"check:targeted_mutation:{m_rc or 'MUTATION_EVIDENCE_INVALID'}")
    by_id = {
        str(c["check_id"]): c
        for c in chks
        if isinstance(c, dict) and isinstance(c.get("check_id"), str)
    }
    sel_ok = bool(prov_ids) and all(
        isinstance(by_id.get(i), dict) and by_id[i].get("status") == "passed" for i in prov_ids
    )
    role_ok = (
        isinstance(iv := by_id.get("independent_verifier"), dict) and iv.get("status") == "passed"
    )
    req_ok = bool(chks) and all(
        c.get("required") is not True or c.get("status") == "passed"
        for c in chks
        if isinstance(c, dict)
    )
    cleanup_unconfirmed = any(
        isinstance(c, Mapping) and c.get("reason_code") == "RUNNER_CLEANUP_UNCONFIRMED"
        for c in chks
    )
    conc = (
        "failed"
        if cleanup_unconfirmed
        else (
            "provisional"
            if prov_ids and sel_ok and role_ok and ok_m
            else ("passed" if not prov_ids and req_ok else "failed")
        )
    )
    ev.update(
        schema_version="2.0",
        verification_level="V2",
        unverified_scenarios=sorted(unv),
        conclusion=conc,
        verifier_actor=actor,
        verifier_context_sha256=ctx_sha,
        review_refs={"design": _review_ref(design)},
        targeted_mutation=dict(mut_proj),
    )
    return ev_m.prepare_v2_pre_evidence(ev)


def _execute_plan(root: Path, plan: VerificationPlan) -> list[ProcessResult]:
    missing = {
        r.rsplit(":", 1)[-1]
        for r in plan.blocking_reasons
        if r.startswith("VERIFICATION_TOOL_MISSING:")
    }
    by_id = {c.check_id: c for c in plan.checks}
    out: list[ProcessResult] = []
    for seq, ex in enumerate(plan.executions, 1):
        if not any(i in missing for i in ex.check_ids):
            batch = run_execution(
                ex,
                by_id,
                run_dir=plan.run_dir,
                allowed_run_root=plan.run_dir.parent,
                repository_root=root,
                sequence=seq,
            )
            out.extend(batch)
            if any(r.reason_code == "RUNNER_CLEANUP_UNCONFIRMED" for r in batch):
                break
    return out


def _tr(
    root: Path,
    tid: str,
    tgt: str,
    ev: str,
    actor: str,
    pre: str,
    payload: dict[str, object] | None = None,
) -> Any:
    return transition_task_record(
        root,
        tid,
        target_state=tgt,
        event_type=ev,
        actor=actor,
        payload=payload or {},
        satisfied_preconditions={pre},
    )


def _start_local_verification(root: Path, tid: str, rec: TaskRecord, actor: str) -> None:
    st = rec.task.get("current_state")
    if st == "IMPLEMENTING":
        ev, pre = "verification_started", "implementation_complete"
    elif st in {"VERIFIED", "WAITING_FOR_FINAL_REVIEW", "APPROVED_FOR_MERGE"}:
        ev, pre = "verification_restarted", "reverification_requested"
    else:
        raise ContractError("Task is not ready for verification", code="VERIFY_STATE_INVALID")
    _tr(root, tid, "VERIFYING", ev, actor, pre)


def _abandon_interrupted_verification(
    root: Path, tid: str, *, actor: str | None, reason: str | None
) -> VerifyResult:
    """Record an interrupted verification run as failed without inventing evidence."""
    n_act, n_rsn = (actor or "").strip(), (reason or "").strip()
    _req(bool(n_act), "VERIFY_ACTOR_REQUIRED")
    _req(bool(n_rsn), "VERIFY_ABANDON_REASON_REQUIRED")
    rr = root.resolve()
    st = str(load_task_record(rr, tid).task.get("current_state"))
    if st != "VERIFYING":
        raise ContractError(
            "Task has no interrupted verification run to abandon",
            code="VERIFY_ABANDON_STATE_INVALID",
            details={"current_state": st},
        )
    pay: dict[str, object] = {"conclusion": "failed", "abandoned": True, "reason": n_rsn}
    res = _tr(rr, tid, "FAILED", "verification_failed", n_act, "verification_failed", pay)
    ep = resolve_task_path(rr, tid, "evidence.json")
    return VerifyResult(
        tid, "failed", str(res.task["current_state"]), ep, ("VERIFY_RUN_ABANDONED",)
    )


def _finish_local_verification(
    root: Path, tid: str, *, actor: str, conclusion: str, route: str
) -> str:
    if conclusion == "provisional":
        r = _tr(
            root,
            tid,
            "IMPLEMENTING",
            "verification_checked",
            actor,
            "provisional_complete",
            {"conclusion": conclusion},
        )
        return str(r.task["current_state"])
    ok = conclusion == "passed"
    ev = "verification_passed" if ok else "verification_failed"
    first = _tr(
        root, tid, "VERIFIED" if ok else "FAILED", ev, actor, ev, {"conclusion": conclusion}
    )
    if not ok:
        return str(first.task["current_state"])
    rev = route == "REVIEW"
    tgt = "WAITING_FOR_FINAL_REVIEW" if rev else "APPROVED_FOR_MERGE"
    ev2 = "final_review_required" if rev else "merge_approved_automatically"
    pre2 = "final_review_required" if rev else "final_review_not_required"
    return str(_tr(root, tid, tgt, ev2, actor, pre2).task["current_state"])


def _read_v2_local_ev(
    root: Path, tid: str, *, schema: str, phase: str, need_pass: bool = False
) -> tuple[Path, dict[str, object]]:
    ep = resolve_task_path(root, tid, "evidence.json")
    _req(ep.is_file(), "VERIFY_FINALIZE_EVIDENCE_INVALID")
    ev = read_task_json(root, tid, "evidence.json", contract_name="evidence")
    ok_base = (
        isinstance(ev, dict)
        and ev.get("schema_version") == schema
        and ev.get("verification_level") == "V2"
    )
    ok = (
        ok_base
        and ev.get("phase") == phase
        and ev.get("mode") == "local"
        and (not need_pass or ev.get("conclusion") == "passed")
    )
    _req(ok, "VERIFY_FINALIZE_EVIDENCE_INVALID")
    assert isinstance(ev, dict)
    return ep, ev


def _verify_v2_ctx_and_reviews(
    root: Path, tid: str, ev: Mapping[str, object], rec: TaskRecord
) -> tuple[str, ReviewAssessment, ReviewAssessment, Mapping[str, object]]:
    ctx_dig = ev.get("verifier_context_sha256")
    _req(isinstance(ctx_dig, str), "VERIFY_FINALIZE_CONTEXT_INVALID")
    assert isinstance(ctx_dig, str)
    validate_verifier_context_current(
        load_verifier_context(root, tid, ctx_dig), build_verifier_context(root, tid)
    )
    dids = tuple(str(u["decision_unit_id"]) for u in rec.task["decision_units"])
    design = latest_review_assessment(root, tid, "design", decision_unit_ids=dids)
    refs = ev.get("review_refs")
    _req(
        isinstance(refs, Mapping) and refs.get("design") == _review_ref(design),
        "VERIFY_FINALIZE_REVIEW_STALE",
    )
    assert isinstance(refs, Mapping)
    snap = ev.get("verification_snapshot_sha256")
    _req(isinstance(snap, str), "VERIFY_FINALIZE_EVIDENCE_INVALID")
    assert isinstance(snap, str)
    impl_rev = latest_review_assessment(
        root, tid, "implementation", decision_unit_ids=dids, verification_snapshot_sha256=snap
    )
    return ctx_dig, design, impl_rev, refs


def _recheck_node(root: Path, tid: str, ev: Mapping[str, object]) -> dict[str, object]:
    nf, fields = vs.node_recheck_fields(root, tid, ev)
    _req(
        nf.current and nf.passed and nf.installed_mutation_facts is not None, "NODE_EVIDENCE_STALE"
    )
    return fields


def _repro(tid: str, *args: str) -> tuple[str, ...]:
    return ("python", "-m", "aiflow", "verify", tid, *args)


def _v2_fresh_and_reviews(
    root: Path,
    tid: str,
    rec: TaskRecord,
    cls: Mapping[str, object],
    bundle: PolicyBundle,
    spec_sha: str,
    ev: Mapping[str, object],
    *,
    node: bool = False,
) -> tuple[str, ReviewAssessment, ReviewAssessment, Mapping[str, object]]:
    validate_v2_snapshot(ev)
    cur = vs.base_freshness(
        rec.task,
        bundle.sha256,
        spec_sha,
        cls.get("classification_input_sha256"),
        verification_level="V2",
    )
    if node:
        cur.update(_recheck_node(root, tid, ev))
    _req(
        evaluate_freshness("evidence", ev, cur).status == "fresh", "VERIFY_FINALIZE_EVIDENCE_STALE"
    )
    return _verify_v2_ctx_and_reviews(root, tid, ev, rec)


def _finalize_v2_task(
    repository_root: Path,
    task_id: str,
    *,
    actor: str | None,
    check_ids: Sequence[str],
    ci: bool,
    ci_run_dir: Path | None,
    output: Path | None,
) -> VerifyResult:
    root = repository_root.resolve()
    tb = _verification_policy(root)
    node = is_node_policy(tb)
    ci_args = ci or ci_run_dir is not None or output is not None
    if node:
        _req(not ci_args, "VERIFY_NODE_CI_UNSUPPORTED")
        _req(
            tb.policy_version == "3.2.0"
            and _classification(root, task_id).get("effective_verification_level") == "V2",
            "NODE_CAPABILITY_UNAVAILABLE",
        )
    _req(not (ci_args or check_ids), "VERIFY_FINALIZE_ARGUMENT_INVALID")
    rec = read_task_record_strict(root, task_id) if node else load_task_record(root, task_id)
    cls, bundle, spec_sha = _load_fresh(root, task_id, rec)
    _req(cls.get("effective_verification_level") == "V2", "VERIFY_FINALIZE_LEVEL_INVALID")
    _ci_git_assessment(root, task_id, rec)
    _impl, verifier = validate_verifier_actor(vs.current_implementer_actor(rec.events), actor or "")
    _req(not node or _ACTOR_RE.fullmatch(verifier) is not None, "VERIFY_ACTOR_REQUIRED")
    ep, ev = _read_v2_local_ev(
        root, task_id, schema="3.2" if node else "2.0", phase="pre_implementation_review"
    )
    validate_v2_snapshot(ev)
    _req(ev.get("verifier_actor") == verifier, "VERIFY_FINALIZE_ACTOR_STALE")
    _ctx, _des, impl_rev, _refs = _v2_fresh_and_reviews(
        root, task_id, rec, cls, bundle, spec_sha, ev, node=node
    )
    final = ev_m.finalize_v2_evidence(ev, impl_rev.record)
    if node:
        _recheck_node(root, task_id, final)
    save_evidence(ep, final)
    return VerifyResult(task_id, "passed", str(rec.task.get("current_state")), ep, ())


def _load_v2_ci_source_evidence(
    root: Path,
    tid: str,
    rec: TaskRecord,
    cls: Mapping[str, object],
    bundle: PolicyBundle,
    spec_sha: str,
    actor: str | None,
) -> tuple[dict[str, object], str, str, ReviewAssessment, dict[str, object], TargetedMutationFacts]:
    """Load the local-final V2 authority without mutating the task directory."""
    _ep, ev = _read_v2_local_ev(root, tid, schema="2.0", phase="final", need_pass=True)
    ctx_dig, design, impl_rev, refs = _v2_fresh_and_reviews(
        root, tid, rec, cls, bundle, spec_sha, ev
    )
    _impl, verifier = validate_verifier_actor(
        vs.current_implementer_actor(rec.events), str(ev.get("verifier_actor") or "")
    )
    _req(actor is None or actor.strip() == verifier, "VERIFY_FINALIZE_ACTOR_STALE")
    _req(refs.get("implementation") == _review_ref(impl_rev), "VERIFY_FINALIZE_REVIEW_STALE")
    try:
        facts: TargetedMutationFacts | None = consume_targeted_mutation_evidence(root, tid, ev)
    except AiflowError:
        facts = None
    mut_proj, mut_facts = _mut_from_facts(tid, facts)
    _req(mut_facts.passed, mut_facts.reason_code or "MUTATION_EVIDENCE_INVALID")
    return ev, verifier, ctx_dig, design, mut_proj, mut_facts


def _verification_policy(root: Path) -> PolicyBundle:
    """Establish trusted capability before any recovery-capable task read."""
    bundle = load_policy_bundle(root)
    bad = is_node_policy_candidate(bundle.documents) and not is_node_policy(bundle)
    _req(not bad, "VERIFICATION_POLICY_INVALID")
    return bundle


def _make_facts(
    rec: TaskRecord,
    cls: Mapping[str, object],
    spec: str,
    bnd: PolicyBundle,
    lvl: Literal["V0", "V1"],
    ident: str,
    rdir: Path,
    subj: str,
    repro: tuple[str, ...],
    ci_ass: VerificationGitAssessment | None = None,
) -> ev_m.EvidenceFacts:
    t, ah = rec.task, ci_ass.attestation_head if ci_ass else None
    ag = (ci_ass.attestation_scope.passed and ci_ass.worktree_scope.passed) if ci_ass else None
    dids = tuple(str(u["decision_unit_id"]) for u in t["decision_units"])
    csha = str(cls["classification_input_sha256"])
    return ev_m.EvidenceFacts(
        str(t["task_id"]),
        dids,
        str(t["repository_id"]),
        str(t["branch"]),
        str(t["base_commit"]),
        subj,
        spec,
        bnd.sha256,
        csha,
        lvl,
        "ci" if ci_ass else "local",
        ident,
        rdir,
        utc_timestamp(),
        repro,
        ah,
        ag,
    )


def _prepare_v2_design(
    root: Path, tid: str, rec: TaskRecord, *, save_ctx: bool
) -> tuple[str, ReviewAssessment]:
    cur_ctx = build_verifier_context(root, tid)
    vctx_sha = str(cur_ctx["context_sha256"])
    if save_ctx:
        vs.save_verifier_context(root, tid, cur_ctx)
    else:
        validate_verifier_context_current(load_verifier_context(root, tid, vctx_sha), cur_ctx)
    dids = tuple(str(u["decision_unit_id"]) for u in rec.task["decision_units"])
    return vctx_sha, latest_review_assessment(root, tid, "design", decision_unit_ids=dids)


def _verify_node_local(
    root: Path,
    task_id: str,
    *,
    actor: str,
    context: VerificationContext,
    bundle: PolicyBundle,
    record: TaskRecord,
    classification: Mapping[str, object],
    spec_sha256: str,
    materials: str,
    installed_run: str | None = None,
) -> VerifyResult:
    from aiflow import node_execution as node
    from aiflow.installed_mutations import InstalledMutationReference

    tid, ctx, rec, cls = task_id, context, record, classification
    lvl = cast(Literal["V0", "V1", "V2"], cls["effective_verification_level"])
    rdir = root / ".ai/tasks" / tid / "logs" / ctx.run_id
    ep = resolve_task_path(root, tid, "evidence.json")
    ref = claim_id = vctx_sha = design = None
    if lvl == "V2":
        ok_im = (
            isinstance(installed_run, str)
            and _IMUT_RE.fullmatch(installed_run) is not None
            and ctx.run_id == installed_run
        )
        _req(bundle.policy_version == "3.2.0" and ok_im, "NODE_MUTATIONS_INVALID")
        _impl, actor = validate_verifier_actor(vs.current_implementer_actor(rec.events), actor)
        _req(_ACTOR_RE.fullmatch(actor) is not None, "VERIFY_ACTOR_REQUIRED")
        _req(rec.task.get("current_state") == "IMPLEMENTING", "VERIFY_STATE_INVALID")
        vctx_sha, design = _prepare_v2_design(root, tid, rec, save_ctx=False)
        raw = node._read(rdir / "run.json", limit=node.MAX_JSON_BYTES)
        ref = InstalledMutationReference(
            (rdir / "run.json").relative_to(root).as_posix(), len(raw), node._sha(raw)
        )
        binding, _b = node._binding(root, tid)
        _p, manifests = node._load_prepared(root, tid, materials, binding)
        cur, inst = node._installed_for_node(
            root, tid, ref, verifier_actor=actor, binding=binding, manifests=manifests
        )
        _req(
            inst.current and inst.passed and cur.inputs.verifier_context_sha256 == vctx_sha,
            "NODE_MUTATIONS_INVALID",
        )
        claim_id = node.claim_node_v2_run(root, tid, reference=ref, verifier_actor=actor)
    else:
        _req(installed_run is None, "NODE_MUTATIONS_INVALID")
    im_args = ("--installed-mutations", installed_run) if installed_run is not None else ()
    repro = _repro(tid, "--actor", actor, "--node-materials", materials, *im_args)
    el, ss, sc = cast(Literal["V0", "V1"], lvl), spec_sha256, ctx.subject_commit
    facts = _make_facts(rec, cls, ss, bundle, el, ctx.run_id, rdir, sc, repro)
    _start_local_verification(root, tid, rec, actor)
    kw: dict[str, Any] = (
        {"installed_reference": ref, "node_claim_identity": claim_id} if lvl == "V2" else {}
    )
    ev = node.execute_node_verification(
        root, tid, material_sha256=materials, context=ctx, bundle=bundle, facts=facts, **kw
    )
    if lvl == "V2":
        assert vctx_sha is not None and design is not None
        rr = {"design": _review_ref(design)}
        ev.update(verifier_actor=actor, verifier_context_sha256=vctx_sha, review_refs=rr)
        ev_m.validate_node_evidence(ev := ev_m.prepare_v2_pre_evidence(ev))
    chk = node.recheck_node_evidence(root, tid, ev)
    _req(
        not (ev["conclusion"] == "passed" and not (chk.current and chk.passed)),
        "NODE_EVIDENCE_STALE",
    )
    if lvl == "V2":
        node._write_new(rdir / "evidence.json", node._canonical(ev))
    save_evidence(ep, ev, archive_path=None if lvl == "V2" else rdir / "evidence.json")
    conc = cast(Literal["passed", "failed"], ev["conclusion"])
    route = str(cls["effective_route"])
    st = _finish_local_verification(root, tid, actor=actor, conclusion=conc, route=route)
    return VerifyResult(tid, conc, st, ep, chk.reason_codes)


def _validate_node_inputs(
    root: Path,
    tid: str,
    bnd: PolicyBundle,
    ci_args: bool,
    unsup: bool,
    abandon: bool,
    run_id: str | None,
    actor: str | None,
    mats: str | None,
    im: str | None,
) -> tuple[bool, str | None]:
    _req(not ci_args, "VERIFY_NODE_CI_UNSUPPORTED")
    _req(not unsup, "NODE_CAPABILITY_UNAVAILABLE")
    nlvl = _classification(root, tid).get("effective_verification_level")
    nv2 = bnd.policy_version == "3.2.0" and nlvl == "V2"
    _req(
        nlvl in ({"V0", "V1", "V2"} if bnd.policy_version == "3.2.0" else {"V0", "V1"}),
        "NODE_CAPABILITY_UNAVAILABLE",
    )
    _req(im is None or nv2, "NODE_MUTATIONS_INVALID")
    _req(not (nv2 and not abandon and im is None), "NODE_MUTATIONS_INVALID")
    if not abandon:
        _req(
            isinstance(mats, str) and _SHA_RE.fullmatch(mats) is not None, "NODE_MATERIALS_REQUIRED"
        )
        if nv2 and isinstance(actor, str):
            actor = actor.strip()
        _req(
            isinstance(actor, str) and _ACTOR_RE.fullmatch(actor) is not None,
            "VERIFY_ACTOR_REQUIRED",
        )
        if run_id is not None:
            from aiflow.node_verification import validate_canonical_path

            _req(
                isinstance(run_id, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", run_id) is not None,
                "VERIFICATION_RUN_ID_INVALID",
            )
            assert isinstance(run_id, str)
            validate_canonical_path(run_id)
            _req(
                not (root / ".ai/tasks" / tid / "logs" / run_id).exists(),
                "VERIFICATION_RUN_ID_INVALID",
            )
        from aiflow.node_execution import precheck_node_materials

        precheck_node_materials(root, tid, cast(str, mats))
    return nv2, actor


def verify_task(
    repository_root: Path,
    task_id: str,
    *,
    actor: str | None = None,
    check_ids: Sequence[str] = (),
    provisional: bool = False,
    run_id: str | None = None,
    ci: bool = False,
    ci_run_dir: Path | None = None,
    output: Path | None = None,
    finalize: bool = False,
    abandon: bool = False,
    reason: str | None = None,
    node_materials_sha256: str | None = None,
    node_installed_mutation_run: str | None = None,
    version_probe: VersionProbe = _default_version_probe,
) -> VerifyResult:
    """Execute one governed local verification or read-only CI attestation."""
    root, tid = repository_root.resolve(), task_id
    im, mat = node_installed_mutation_run, node_materials_sha256
    ci_args = ci or ci_run_dir is not None or output is not None
    if im is not None:
        _req(isinstance(im, str) and _IMUT_RE.fullmatch(im) is not None, "NODE_MUTATIONS_INVALID")
        bad_im = (
            ci_args or bool(check_ids) or provisional or run_id is not None or finalize or abandon
        )
        _req(not bad_im, "NODE_CAPABILITY_UNAVAILABLE")
    if finalize and not abandon and mat is None:
        bad_fin = (provisional or run_id is not None) and is_node_policy(_verification_policy(root))
        _req(not bad_fin, "NODE_CAPABILITY_UNAVAILABLE")
        return _finalize_v2_task(
            root, tid, actor=actor, check_ids=check_ids, ci=ci, ci_run_dir=ci_run_dir, output=output
        )
    bundle = _verification_policy(root)
    node, node_v2 = is_node_policy(bundle), False
    if node:
        unsup = bool(check_ids) or provisional or finalize
        node_v2, actor = _validate_node_inputs(
            root, tid, bundle, ci_args, unsup, abandon, run_id, actor, mat, im
        )
    else:
        _req(im is None, "NODE_MUTATIONS_INVALID")
        _req(mat is None, "NODE_MATERIALS_UNEXPECTED")
    if abandon:
        _req(not (ci_args or check_ids or finalize), "VERIFY_ABANDON_ARGUMENT_INVALID")
        return _abandon_interrupted_verification(root, tid, actor=actor, reason=reason)
    rec = (
        read_task_record_strict(root, tid)
        if ci or (node and node_v2)
        else load_task_record(root, tid)
    )
    if ci:
        ci_st = {"VERIFIED", "WAITING_FOR_FINAL_REVIEW", "APPROVED_FOR_MERGE"}
        _req(str(rec.task.get("current_state")) in ci_st, "VERIFY_STATE_INVALID")
        rdir, ep = _ci_paths(ci_run_dir, output)
    else:
        rdir, ep = Path(), resolve_task_path(root, tid, "evidence.json")
    cls, bundle, spec_sha = _load_fresh(root, tid, rec)
    lvl = cls.get("effective_verification_level")
    _req(lvl in {"V0", "V1", "V2"}, "VERIFY_LEVEL_INVALID")
    _req(not (ci and lvl == "V2" and (check_ids or provisional)), "VERIFY_CI_V2_PARTIAL_INVALID")
    v_actor: str | None = None
    ci_v2: tuple[Any, ...] | None = None
    if lvl == "V2":
        if ci:
            ci_v2 = _load_v2_ci_source_evidence(root, tid, rec, cls, bundle, spec_sha, actor)
            v_actor = ci_v2[1]
        else:
            _impl, v_actor = validate_verifier_actor(
                vs.current_implementer_actor(rec.events), actor or ""
            )
    elif not ci:
        _req(actor is not None and bool(actor.strip()), "VERIFY_ACTOR_REQUIRED")
    act_s = cast(str, v_actor if lvl == "V2" else actor)
    if ci or (node and lvl == "V2"):
        ass = _ci_git_assessment(root, tid, rec)
        _req(ci or ass.subject_commit == rec.task["subject_commit"], "VERIFY_GIT_STALE")
        ident, subj = (rdir.name if ci else cast(str, im)), ass.subject_commit
    else:
        mode: Literal["final", "provisional"] = (
            "provisional" if check_ids or provisional else "final"
        )
        ass = evaluate_and_sync_verification_subject(root, tid, mode=mode, actor=act_s)
        _req(bool(check_ids) or ass.gate_eligible, "VERIFY_GIT_STALE")
        rec = load_task_record(root, tid)
        _require_fresh_inputs(root, rec, cls, bundle, spec_sha)
        ident, subj = run_id or _run_id(), ass.subject_commit
    ctx = VerificationContext(
        root, tid, str(rec.task["base_commit"]), subj, sys.executable, ident, rdir if ci else None
    )
    if node:
        kw_n: dict[str, Any] = dict(
            actor=act_s,
            context=ctx,
            bundle=bundle,
            record=rec,
            classification=cls,
            spec_sha256=spec_sha,
            materials=cast(str, mat),
            **({"installed_run": im} if lvl == "V2" else {}),
        )
        return _verify_node_local(root, tid, **kw_n)
    full_plan = parse_verification_plan(bundle, ctx, level=cast(Literal["V0", "V1", "V2"], lvl))
    design_rev: ReviewAssessment | None = None
    vctx_sha: str | None = None
    if lvl == "V2":
        vctx_sha, design_rev = (
            (ci_v2[2], ci_v2[3])
            if ci and ci_v2
            else _prepare_v2_design(root, tid, rec, save_ctx=True)
        )
        exec_plan, planned_chks = _v2_plans(full_plan, check_ids)
    else:
        exec_plan, planned_chks = (
            _selected_plan(full_plan, check_ids),
            full_plan.checks if not check_ids else (),
        )
        if check_ids:
            planned_chks = exec_plan.checks
    if not ci:
        _start_local_verification(root, tid, rec, act_s)
    results = _execute_plan(root, exec_plan)
    cleanup_unconfirmed = any(r.reason_code == "RUNNER_CLEANUP_UNCONFIRMED" for r in results)
    mut_proj: dict[str, object] | None = None
    mut_facts: TargetedMutationFacts | None = None
    if lvl == "V2":
        results.append(_independent_verifier_result())
        if ci and ci_v2:
            mut_proj, mut_facts = ci_v2[4], ci_v2[5]
        elif cleanup_unconfirmed:
            mut_proj, mut_facts = _targeted_mut(
                root, tid, subj, False, missing_reason="RUNNER_CLEANUP_UNCONFIRMED"
            )
        else:
            mut_proj, mut_facts = _targeted_mut(
                root, tid, subj, not check_ids or "targeted_mutation" in check_ids
            )
    versions = {
        c.check_id: _MUT_VER
        if c.check_id in _V2_CH11_IDS
        else ("aiflow-local" if c.check_id == "independent_verifier" else version_probe(c))
        for c in planned_chks
    }
    act_f = ("--actor", cast(str, v_actor)) if lvl == "V2" else ()
    ci_t = ("--ci", "--ci-run-dir", "${CI_RUN_DIR}", "--output", "${CI_EVIDENCE}", *act_f)
    loc_t = ("--actor", act_s, *(a for cid in check_ids for a in ("--check", cid)))
    el = cast(Literal["V0", "V1"], "V1" if lvl == "V2" else lvl)
    repro, rd, ca = _repro(tid, *(ci_t if ci else loc_t)), full_plan.run_dir, (ass if ci else None)
    facts = _make_facts(rec, cls, spec_sha, bundle, el, ident, rd, subj, repro, ca)
    unv = (*exec_plan.unverified_check_ids, *exec_plan.blocking_reasons)
    ev = ev_m.build_evidence(
        facts,
        planned_chks,
        results,
        tool_versions=versions,
        unverified_scenarios=unv,
        provisional=bool(check_ids) or provisional,
    )
    if lvl == "V2":
        assert (
            v_actor and vctx_sha and design_rev and mut_proj is not None and mut_facts is not None
        )
        ev = _upgrade_v2_pre_evidence(
            ev, mut_proj, mut_facts, v_actor, vctx_sha, design_rev, check_ids or ()
        )
    try:
        save_evidence(ep, ev, archive_path=rd / "evidence.json" if not ci else None)
    except AiflowError:
        if not ci:
            p_f: dict[str, object] = {
                "conclusion": "failed",
                "reason_code": "EVIDENCE_WRITE_FAILED",
            }
            _tr(root, tid, "FAILED", "verification_failed", act_s, "verification_failed", p_f)
        raise
    conc = cast(Literal["passed", "failed", "provisional"], ev["conclusion"])
    route = str(cls["effective_route"])
    final_st = (
        None
        if ci
        else _finish_local_verification(root, tid, actor=act_s, conclusion=conc, route=route)
    )
    raw_c = ev.get("checks")
    chks = raw_c if isinstance(raw_c, list) else ()
    reasons = tuple(
        sorted(
            {str(c["reason_code"]) for c in chks if isinstance(c, Mapping) and c.get("reason_code")}
        )
    )
    return VerifyResult(tid, conc, final_st, ep, reasons)
