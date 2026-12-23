"""Unit tests for the read-only non-scoring advisory service."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from aiflow import advisory_service
from aiflow.advisory_service import ADVICE_CATEGORIES, advise_task, format_advisory_text
from aiflow.errors import ContractError, StorageError
from aiflow.gate import GateDecision
from aiflow.review_service import (
    ReviewAssessment,
    latest_review_event_from_log,
    review_is_approvable,
)
from aiflow.status_service import StatusSummary
from aiflow.task_service import TaskRecord

COMMIT_A, COMMIT_B = "a" * 40, "b" * 40
HASH_SPEC, HASH_POLICY = "c" * 64, "d" * 64
REPO_ID = "123e4567-e89b-42d3-a456-426614174000"


def _summary(**kw: Any) -> StatusSummary:
    base: dict[str, Any] = {
        "task_id": "TASK-0001",
        "goal": "Bounded advisory test",
        "repository_id": REPO_ID,
        "current_state": "IMPLEMENTING",
        "merge_readiness": "not_applicable",
        "route": "REVIEW",
        "verification_level": "V1",
        "next_events": ("verification_started",),
        "missing_conditions": ("implementation_result",),
        "base_commit": COMMIT_A,
        "subject_commit": COMMIT_A,
        "observed_head": COMMIT_A,
        "worktree_dirty": False,
        "dirty_paths": (),
        "classification": "fresh",
        "approvals": "current",
        "evidence": "not_available",
        "policy_kind": "python",
        "committed_scope_oos": (),
        "sync_ineligible_paths": (),
        "net_revert_to_subject": False,
        "restored_untracked_paths": (),
    }
    return StatusSummary(**{**base, **kw})


def _ev(etype: str, seq: int = 1, **payload: Any) -> dict[str, Any]:
    return {"sequence": seq, "event_type": etype, "payload": payload}


def _rev(
    stage: str, outcome: str, findings: list[dict[str, str]] | None = None, *, rid: str = "REV-0001"
) -> tuple[dict[str, Any], ...]:
    return (
        {
            "review_id": rid,
            "context_sha256": HASH_SPEC,
            "revision": 1,
            "review_stage": stage,
            "outcome": outcome,
            "findings": findings or [],
        },
    )


@pytest.fixture
def run_adv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., dict[str, Any]]:
    def _run(
        *,
        gate: GateDecision | Exception | None = None,
        gate_passed: bool = False,
        gate_codes: tuple[str, ...] = ("GATE_STATE_INVALID",),
        scope: list[str] | None = None,
        spec_sha: str | None = HASH_SPEC,
        events: tuple[dict[str, Any], ...] | None = None,
        reviews: tuple[dict[str, Any], ...] = (),
        assessment_error: str | None = None,
        **sum_kw: Any,
    ) -> dict[str, Any]:
        summary = _summary(**sum_kw)
        task: dict[str, Any] = {
            "schema_version": "1.0",
            "task_id": "TASK-0001",
            "allowed_scope": ["src/aiflow/**"] if scope is None else scope,
        }
        if spec_sha is not None:
            task["frozen_spec_sha256"] = spec_sha
        evs = (
            _ev("task_created", 1, objective="Bounded advisory test"),
            _ev("classification_recorded", 2, policy_sha256=HASH_POLICY),
        )
        if events is None:
            events = evs + tuple(_ev("review_recorded", n, **r) for n, r in enumerate(reviews, 3))
        rec = TaskRecord(task=task, events=events)
        g_res = (
            gate
            if gate is not None
            else GateDecision("TASK-0001", gate_passed, summary.route, "V1", gate_codes, ())
        )

        def fake_gate(_r: Path, _t: str) -> GateDecision:
            if isinstance(g_res, Exception):
                raise g_res
            return g_res

        def assess(_r: Path, _t: str, stage: str) -> ReviewAssessment:
            if assessment_error:
                raise ContractError("Review assessment failed", code=assessment_error)
            ref = latest_review_event_from_log(rec.events, stage)
            assert ref is not None
            r = next(r for r in reviews if r["review_id"] == ref[0])
            if not review_is_approvable(r):
                raise ContractError("Not approvable", code="REVIEW_OUTCOME_NOT_APPROVABLE")
            return ReviewAssessment({}, r)

        monkeypatch.setattr(advisory_service, "summarize_task", lambda _r, _t: summary)
        monkeypatch.setattr(advisory_service, "read_task_record_strict", lambda _r, _t: rec)
        monkeypatch.setattr(advisory_service, "latest_review_assessment", assess)
        by_id = tuple(sorted(reviews, key=lambda r: r["review_id"]))
        monkeypatch.setattr(advisory_service, "list_review_records", lambda _r, _t: by_id)
        monkeypatch.setattr(advisory_service, "evaluate_gate", fake_gate)
        rep = advise_task(tmp_path, "TASK-0001")
        assert rep["schema_version"] == "1.0" and not rep["execution_allowed"]
        assert all(i["category"] in ADVICE_CATEGORIES for i in rep["advice_items"])
        return rep

    return _run


def test_mechanical_states_and_bindings_when_absent(run_adv: Callable[..., dict[str, Any]]) -> None:
    rep = run_adv(
        current_state="NEW",
        route="not_available",
        verification_level="not_available",
        missing_conditions=("classification",),
        base_commit="",
        subject_commit=None,
        classification="not_available",
        approvals="not_available",
        spec_sha=None,
        events=({"sequence": 1, "event_type": "task_created"},),
        gate=StorageError("missing", code="STORAGE_READ_FAILED"),
    )
    exp_b = {
        "base_commit": None,
        "subject_commit": None,
        "frozen_spec_sha256": None,
        "policy_sha256": None,
        "worktree_dirty": False,
    }
    assert rep["bindings"] == exp_b and rep["native_constraints"]["gate_passed"] is None
    assert [(i["category"], i["requires_human"]) for i in rep["advice_items"]] == [
        ("continue_mechanical", False)
    ]

    for st, miss, extra in [
        ("CLASSIFIED", ("route_resolution",), {}),
        ("READY_TO_IMPLEMENT", ("begin",), {}),
        ("IMPLEMENTING", ("implementation_result",), {"observed_head": COMMIT_B}),
        ("VERIFYING", ("verification_result",), {}),
        ("VERIFIED", ("final_route",), {"route": "AUTO", "approvals": "not_applicable"}),
        ("VERIFIED", ("final_route",), {"route": "REVIEW", "approvals": "not_applicable"}),
        ("MERGED", (), {"approvals": "current", "evidence": "passed"}),
    ]:
        r = run_adv(current_state=st, missing_conditions=miss, **extra)
        assert all(
            i["category"] == "continue_mechanical" and not i["requires_human"]
            for i in r["advice_items"]
        )
        if st == "IMPLEMENTING":
            assert [i["condition"] for i in r["advice_items"]] == [
                "subject_sync",
                "implementation_result",
            ]

    app = run_adv(
        current_state="APPROVED_FOR_MERGE",
        merge_readiness="gate_required",
        missing_conditions=("external_merge",),
        evidence="passed",
        gate_passed=True,
        gate_codes=(),
    )
    item = app["advice_items"][0]
    assert app["native_constraints"]["gate_passed"] is True
    assert (item["category"], item["condition"]) == ("continue_mechanical", "external_merge")


def test_human_decisions_and_review_postures(run_adv: Callable[..., dict[str, Any]]) -> None:
    ask = run_adv(
        current_state="WAITING_FOR_ASK",
        route="ASK",
        missing_conditions=("ask_answer", "spec_frozen"),
    )
    assert [(i["category"], i["condition"], i["requires_human"]) for i in ask["advice_items"]] == [
        ("residual_human_decision", "ask_answer", True),
        ("continue_mechanical", "spec_frozen", False),
    ]
    frz = run_adv(
        current_state="WAITING_FOR_ASK",
        route="ASK",
        missing_conditions=("spec_frozen",),
        events=(_ev("ask_answered", 1, policy_sha256=HASH_POLICY),),
    )
    assert "aiflow freeze" in frz["advice_items"][0]["suggested_next_step"]

    c_open = _rev("design", "BLOCKED", [{"status": "open", "severity": "critical"}])
    for revs, expected, sub in [
        (
            (),
            [
                ("continue_mechanical", "design_review"),
                ("residual_human_decision", "spec_approval"),
            ],
            "standing_delegation",
        ),
        (
            c_open,
            [("repair_in_scope", "design_review"), ("residual_human_decision", "spec_approval")],
            None,
        ),
        (_rev("design", "APPROVE"), [("residual_human_decision", "spec_approval")], None),
    ]:
        rep = run_adv(
            current_state="WAITING_FOR_SPEC_REVIEW",
            missing_conditions=("spec_approval",),
            approvals="not_available",
            reviews=revs,
        )
        assert [(i["category"], i["condition"]) for i in rep["advice_items"]] == expected
        if sub:
            assert sub in rep["advice_items"][1]["suggested_next_step"]

    c_stale = run_adv(
        current_state="WAITING_FOR_FINAL_REVIEW",
        missing_conditions=("code_approval",),
        evidence="stale",
        approvals="not_available",
        reviews=_rev("implementation", "REJECT"),
    )
    assert [i["condition"] for i in c_stale["advice_items"]] == [
        "verification_evidence",
        "implementation_review",
        "code_approval",
    ]

    v2_fin = run_adv(
        current_state="WAITING_FOR_FINAL_REVIEW",
        missing_conditions=("code_approval",),
        evidence="awaiting_implementation_review_or_finalization",
        approvals="not_available",
        reviews=_rev("implementation", "APPROVE"),
    )
    assert [i["condition"] for i in v2_fin["advice_items"]] == [
        "verification_finalization",
        "code_approval",
    ]
    rdy = run_adv(
        current_state="READY_TO_IMPLEMENT", missing_conditions=("begin",), approvals="stale"
    )
    assert rdy["advice_items"][0]["category"] == "residual_human_decision"


def test_interleaved_reviews_and_failed_retry_evidence(
    run_adv: Callable[..., dict[str, Any]],
) -> None:
    old = _rev("design", "APPROVE", rid="REV-0009")
    impl = _rev("implementation", "APPROVE_WITH_CONDITIONS", rid="REV-0005")
    changes = _rev("design", "REQUEST_CHANGES", rid="REV-0003")
    reviews = old + impl + changes
    report = run_adv(
        current_state="WAITING_FOR_SPEC_REVIEW",
        missing_conditions=("spec_approval",),
        reviews=reviews,
        evidence="passed",
    )
    item, approval = report["advice_items"]
    assert (item["category"], item["evidence_refs"]) == (
        "repair_in_scope",
        ["reviews:REV-0003-r0001"],
    )
    assert approval["condition"] == "spec_approval" and approval["requires_human"]
    final = run_adv(
        current_state="VERIFIED",
        missing_conditions=("implementation_review", "finalization"),
        reviews=reviews,
        evidence="awaiting_implementation_review_or_finalization",
    )
    assert [i["condition"] for i in final["advice_items"]] == ["finalization"]

    def failed(records: tuple[dict[str, Any], ...], **payload: Any) -> str:
        events = tuple(_ev("review_recorded", n, **r) for n, r in enumerate(records, 1))
        result = run_adv(
            current_state="FAILED",
            missing_conditions=("retry_reason_or_escalation",),
            reviews=records,
            events=events + (_ev("verification_failed", len(events) + 1, **payload),),
        )
        return str(result["advice_items"][0]["category"])

    superseded = reviews + _rev("design", "APPROVE")
    assert failed(reviews) == "repair_in_scope"
    assert failed(superseded) == "retain_unknown"
    assert failed(superseded, failed_checks=["lint"]) == "repair_in_scope"
    assert failed(superseded, scope_expanded=True) == "residual_human_decision"
    assert failed(_rev("implementation", "REQUEST_CHANGES")) == "retain_unknown"
    for state, missing, category in (
        ("MERGED", (), "continue_mechanical"),
        ("FAILED", ("retry_reason_or_escalation",), "repair_in_scope"),
    ):
        rep = run_adv(
            current_state=state,
            missing_conditions=missing,
            reviews=_rev("implementation", "REQUEST_CHANGES"),
            evidence="stale",
            assessment_error="REVIEW_EVIDENCE_INVALID",
        )
        assert rep["advice_items"][0]["category"] == category


def test_review_context_unavailable_or_inconsistent(run_adv: Callable[..., dict[str, Any]]) -> None:
    reviews = _rev("design", "APPROVE") + _rev("design", "APPROVE", rid="REV-0002")
    for kwargs in (
        {"assessment_error": "REVIEW_RECORD_STALE"},
        {"assessment_error": "REVIEW_RECORD_MISSING"},
        {"classification": "not_available"},
    ):
        rep = run_adv(
            current_state="WAITING_FOR_SPEC_REVIEW",
            missing_conditions=("spec_approval",),
            reviews=reviews,
            **kwargs,
        )
        assert [i["condition"] for i in rep["advice_items"]] == ["design_review", "spec_approval"]
    impl = run_adv(
        current_state="WAITING_FOR_FINAL_REVIEW",
        missing_conditions=("code_approval",),
        reviews=_rev("implementation", "APPROVE"),
        assessment_error="STORAGE_READ_FAILED",
    )
    assert [i["condition"] for i in impl["advice_items"]] == [
        "verification_evidence",
        "implementation_review",
        "code_approval",
    ]
    recorded = _ev("review_recorded", **reviews[0])
    for records, events, code in (
        (reviews, (recorded,), "REVIEW_IMMUTABLE_CONFLICT"),
        ((), (recorded,), "REVIEW_RECORD_INVALID"),
        (({**reviews[0], "revision": 2},), (recorded,), "REVIEW_RECORD_INVALID"),
    ):
        with pytest.raises(ContractError) as caught:
            run_adv(reviews=records, events=events)
        assert caught.value.code == code
    with pytest.raises(ContractError, match="Review assessment failed"):
        run_adv(
            current_state="WAITING_FOR_SPEC_REVIEW",
            missing_conditions=("spec_approval",),
            reviews=reviews,
            assessment_error="REVIEW_CONTEXT_MISMATCH",
        )


@pytest.mark.parametrize(
    ("st", "route", "miss", "ev", "events", "codes", "cat", "hum"),
    [
        (
            "FAILED",
            "REVIEW",
            ("retry_reason_or_escalation",),
            "stale",
            (_ev("verification_failed", 1, conclusion="failed"),),
            ("GATE_STATE_INVALID",),
            "repair_in_scope",
            False,
        ),
        (
            "FAILED",
            "REVIEW",
            ("retry_reason_or_escalation",),
            "not_available",
            (_ev("verification_failed"),),
            ("GATE_STATE_INVALID",),
            "retain_unknown",
            False,
        ),
        (
            "BLOCKED",
            "BLOCK",
            ("block_resolution",),
            "not_available",
            (_ev("task_blocked", 3, reason_code="verification_unavailable", next_step="restore"),),
            ("GATE_BLOCKED", "GATE_STATE_INVALID"),
            "repair_in_scope",
            False,
        ),
        (
            "BLOCKED",
            "BLOCK",
            ("block_resolution",),
            "not_available",
            (
                _ev("task_blocked", 3, reason_code="backup_invalid"),
                _ev("resolution_recorded", 4, reason="fixed"),
            ),
            ("GATE_BLOCKED", "GATE_STATE_INVALID"),
            "continue_mechanical",
            False,
        ),
        (
            "BLOCKED",
            "BLOCK",
            ("block_resolution",),
            "not_available",
            (),
            ("GATE_BLOCKED", "GATE_STATE_INVALID"),
            "retain_unknown",
            False,
        ),
        (
            "ESCALATED",
            "REVIEW",
            ("escalation_resolution",),
            "not_available",
            (_ev("task_escalated", 3, reason_code="directional_discovery"),),
            ("GATE_STATE_INVALID",),
            "residual_human_decision",
            True,
        ),
    ],
)
def test_failed_blocked_escalated_branches(
    run_adv: Callable[..., dict[str, Any]],
    st: str,
    route: str,
    miss: tuple[str, ...],
    ev: str,
    events: tuple[dict[str, Any], ...],
    codes: tuple[str, ...],
    cat: str,
    hum: bool,
) -> None:
    rep = run_adv(
        current_state=st,
        route=route,
        missing_conditions=miss,
        evidence=ev,
        events=events,
        gate_codes=codes,
    )
    item = rep["advice_items"][0]
    assert item["category"] == cat and item["requires_human"] is hum


def test_mismatch_stale_reverification_scope_and_formatting(
    run_adv: Callable[..., dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mm = run_adv(
        current_state="APPROVED_FOR_MERGE",
        merge_readiness="gate_required",
        missing_conditions=("external_merge",),
        evidence="passed",
        gate_codes=("GATE_V2_MUTATION_NOT_KILLED",),
    )
    cats = {i["condition"]: i["category"] for i in mm["advice_items"]}
    assert cats["status_gate_mismatch"] == cats["external_merge"] == "complete_machine_evidence"

    unav = run_adv(
        current_state="APPROVED_FOR_MERGE",
        merge_readiness="gate_required",
        missing_conditions=("external_merge",),
        gate=StorageError("m", code="GATE_INPUT_INVALID"),
    )
    assert unav["advice_items"][0]["condition"] == "gate_evaluation_unavailable"

    rev_rep = run_adv(
        current_state="APPROVED_FOR_MERGE",
        merge_readiness="reverification_required",
        missing_conditions=("reverification",),
        observed_head=COMMIT_B,
        classification="stale",
        approvals="stale",
        evidence="stale",
        gate_codes=("GATE_CLASSIFICATION_STALE", "GATE_EVIDENCE_STALE", "GATE_CODE_APPROVAL_STALE"),
    )
    assert [(i["category"], i["condition"]) for i in rev_rep["advice_items"]] == [
        ("complete_machine_evidence", "classification_stale"),
        ("continue_mechanical", "subject_sync"),
        ("continue_mechanical", "reverification"),
        ("residual_human_decision", "approval_revalidation"),
    ]

    mixed = run_adv(
        current_state="READY_TO_IMPLEMENT",
        classification="stale",
        missing_conditions=("begin", "implementation_review", "finalization", "mystery"),
        gate_codes=("GATE_STATE_INVALID", "GATE_SPEC_STALE"),
    )
    c2c = {i["condition"]: i["category"] for i in mixed["advice_items"]}
    assert (
        c2c["classification_stale"]
        == c2c["GATE_SPEC_STALE"]
        == c2c["classification_freshness"]
        == "complete_machine_evidence"
    )
    assert (
        c2c["implementation_review"] == c2c["finalization"] == "continue_mechanical"
        and c2c["mystery"] == "retain_unknown"
    )
    fb = run_adv(
        current_state="APPROVED_FOR_MERGE",
        merge_readiness="reverification_required",
        missing_conditions=("reverification",),
        evidence="passed",
    )
    assert fb["advice_items"][0]["category"] == "complete_machine_evidence"

    dirty = tuple(f"outside/file_{i}.py" for i in range(6))
    oos = run_adv(
        current_state="READY_TO_IMPLEMENT",
        missing_conditions=("begin",),
        worktree_dirty=True,
        dirty_paths=dirty,
        gate_codes=("GATE_SCOPE_OUT_OF_BOUNDS", "GATE_REPOSITORY_CHANGED"),
    )
    assert [i["category"] for i in oos["advice_items"]] == [
        "stop_out_of_scope"
    ] * 3 and "(+1 more)" in oos["advice_items"][0]["reason"]
    assert run_adv(worktree_dirty=True)["advice_items"][0]["category"] == "retain_unknown"
    r1 = run_adv(
        current_state="FAILED",
        missing_conditions=("retry_reason_or_escalation",),
        worktree_dirty=True,
        dirty_paths=("src/aiflow/cli.py",),
        scope=[],
        gate_codes=("GATE_SCOPE_CHANGED",),
    )
    assert r1["advice_items"][0]["condition"] == "worktree_dirty_out_of_scope"
    r2 = run_adv(
        worktree_dirty=True,
        dirty_paths=("src/aiflow/cli.py",),
        gate_codes=("GATE_STATE_INVALID", "GATE_SCOPE_CHANGED"),
    )
    assert [i["category"] for i in r2["advice_items"]] == ["continue_mechanical"]
    r3 = run_adv(
        current_state="APPROVED_FOR_MERGE",
        merge_readiness="reverification_required",
        missing_conditions=("reverification",),
        gate_codes=("GATE_SCOPE_CHANGED",),
    )
    assert r3["advice_items"][0]["condition"] == "GATE_SCOPE_CHANGED"
    r4 = run_adv(
        current_state="READY_TO_IMPLEMENT",
        missing_conditions=("begin",),
        worktree_dirty=True,
        dirty_paths=("src/aiflow/cli.py",),
        scope=["/abs/bad"],
    )
    assert r4["advice_items"][0]["category"] == "stop_out_of_scope"
    r5 = run_adv(
        current_state="WAITING_FOR_FINAL_REVIEW",
        missing_conditions=("code_approval",),
        evidence="passed",
        approvals="not_available",
        reviews=_rev("implementation", "APPROVE"),
    )
    assert [(i["category"], i["condition"]) for i in r5["advice_items"]] == [
        ("residual_human_decision", "code_approval")
    ]

    empty_doc = {
        "task_id": "TASK-0001",
        "mode": "offline_advisory",
        "purpose": "offline_status_explanation",
        "lifecycle_state": "NEW",
        "merge_readiness": "not_applicable",
        "effective_route": "not_available",
        "effective_verification_level": "not_available",
        "execution_allowed": False,
        "permission_effect": "none",
        "ledger_effect": "none",
        "probability_status": "unestimated",
        "bindings": {},
        "native_constraints": {"gate_passed": None},
        "advice_items": [],
    }
    empty_txt = format_advisory_text(empty_doc)
    assert "Gate: NOT_EVALUATED" in empty_txt and "Advice items (0): none" in empty_txt
    rendered = format_advisory_text(
        run_adv(
            current_state="APPROVED_FOR_MERGE",
            merge_readiness="gate_required",
            missing_conditions=("external_merge",),
            evidence="passed",
            gate_passed=True,
            gate_codes=(),
        )
    )
    assert "Gate: PASS" in rendered and "[ADV-001] continue_mechanical (external_merge)" in rendered

    b = advisory_service._AdviceBuilder()
    with pytest.raises(ValueError, match="Unsupported advice category"):
        b.add(
            category="invalid", condition="x", reason="x", suggested_next_step="x", evidence_refs=[]
        )
    for rsn, ref in [("first", ["r1", "r1"]), ("second", ["r2"])]:
        b.add(
            category="continue_mechanical",
            condition="dup",
            reason=rsn,
            suggested_next_step="next",
            evidence_refs=ref,
        )
    assert len(b.items) == 1 and b.items[0]["evidence_refs"] == ["r1"]

    err = StorageError("Missing task", code="STORAGE_READ_FAILED")

    def _missing(*_a: Any) -> Any:
        raise err

    monkeypatch.setattr(advisory_service, "summarize_task", _missing)
    with pytest.raises(StorageError, match="Missing task"):
        advise_task(tmp_path, "TASK-9999")


def test_verification_not_started_advisory_matrix_and_guardrails(
    run_adv: Callable[..., dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not hasattr(advisory_service, "load_policy_bundle")

    # 1. IMPLEMENTING across all 3 drift reasons + text rendering + distinct verifier placeholder;
    #    legacy implementation_result / subject_sync must be suppressed so no bare verify leaks.
    for reason, expected_cmd in (
        ("VERIFICATION_NOT_STARTED_DIRTY_WORKTREE", "Commit in-scope changes"),
        ("VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT", "aiflow sync TASK-0001"),
        ("VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT", "not in VERIFYING / REC-11"),
    ):
        rep = run_adv(
            current_state="IMPLEMENTING",
            missing_conditions=("implementation_result",),
            observed_head=COMMIT_B
            if reason == "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT"
            else COMMIT_A,
            verification_run_state="not_started",
            verification_drift_reason=reason,
        )
        assert rep["native_constraints"]["verification_run_state"] == "not_started"
        assert rep["native_constraints"]["verification_drift_reason"] == reason
        assert [i["condition"] for i in rep["advice_items"]] == ["verification_not_started"]
        item = rep["advice_items"][0]
        assert item["category"] == "complete_machine_evidence"
        assert expected_cmd in item["suggested_next_step"]
        assert "--actor <VERIFIER>" in item["suggested_next_step"]
        if reason in {
            "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
            "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT",
        }:
            assert "confirm `subject_commit` advances to HEAD" in item["suggested_next_step"]
        txt = format_advisory_text(rep)
        assert f"Verification run: not_started ({reason})" in txt

    # Node V1 and Node 3.2 V2 guidance from preserved StatusSummary.policy_kind (no Policy reread)
    n1 = run_adv(
        current_state="IMPLEMENTING",
        verification_level="V1",
        policy_kind="node",
        missing_conditions=("implementation_result",),
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT",
    )
    assert [i["condition"] for i in n1["advice_items"]] == ["verification_not_started"]
    step_n1 = n1["advice_items"][0]["suggested_next_step"]
    assert "--node-materials <SHA256>" in step_n1 and "--installed-mutations" not in step_n1

    n2_gate = GateDecision("TASK-0001", False, "REVIEW", "V2", ("GATE_STATE_INVALID",), ())
    n2 = run_adv(
        current_state="IMPLEMENTING",
        verification_level="V2",
        policy_kind="node_3_2",
        gate=n2_gate,
        missing_conditions=("implementation_result",),
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT",
    )
    assert [i["condition"] for i in n2["advice_items"]] == ["verification_not_started"]
    step_n2 = n2["advice_items"][0]["suggested_next_step"]
    assert (
        "--actor <VERIFIER>" in step_n2
        and "--node-materials <SHA256>" in step_n2
        and "--installed-mutations <IMUT-ID>" in step_n2
    )

    # Policy unavailable or omitted fails closed as retain_unknown with zero actionable verify
    for bad_pk in ("unavailable", None):
        pk_rep = run_adv(
            current_state="IMPLEMENTING",
            verification_level="V2",
            policy_kind=bad_pk,
            gate=n2_gate,
            missing_conditions=("implementation_result",),
            verification_run_state="not_started",
            verification_drift_reason="VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT",
        )
        assert [(i["category"], i["condition"]) for i in pk_rep["advice_items"]] == [
            ("retain_unknown", "verification_policy_unavailable")
        ]
        assert "aiflow verify" not in pk_rep["advice_items"][0]["suggested_next_step"]

    # Node 3.2 V2 in VERIFIED / WAITING_FOR_FINAL_REVIEW / APPROVED_FOR_MERGE (including
    # final_route, code_approval, reverification, and external_merge):
    # direct verify is rejected (VERIFY_STATE_INVALID) and sync preserves state -> must guide
    # full lawful re-entry through READY_TO_IMPLEMENT before begin, with no bare verify.
    for st, miss, reason, need_sync, exp_conds in (
        (
            "VERIFIED",
            ("final_route",),
            "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
            True,
            ["verification_not_started"],
        ),
        (
            "WAITING_FOR_FINAL_REVIEW",
            ("reverification",),
            "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT",
            True,
            ["verification_not_started"],
        ),
        (
            "WAITING_FOR_FINAL_REVIEW",
            ("code_approval",),
            "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT",
            False,
            ["verification_not_started", "implementation_review", "code_approval"],
        ),
        (
            "APPROVED_FOR_MERGE",
            ("reverification",),
            "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT",
            False,
            ["verification_not_started"],
        ),
        (
            "APPROVED_FOR_MERGE",
            ("external_merge",),
            "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT",
            False,
            ["verification_not_started", "external_merge"],
        ),
    ):
        nv2_rep = run_adv(
            current_state=st,
            verification_level="V2",
            policy_kind="node_3_2",
            gate=n2_gate,
            missing_conditions=miss,
            observed_head=COMMIT_B if need_sync else COMMIT_A,
            evidence="stale",
            verification_run_state="not_started",
            verification_drift_reason=reason,
        )
        assert [i["condition"] for i in nv2_rep["advice_items"]] == exp_conds
        step_nv2 = nv2_rep["advice_items"][0]["suggested_next_step"]
        assert (
            "IMPLEMENTING" in step_nv2
            and "VERIFY_STATE_INVALID" in step_nv2
            and "aiflow escalate TASK-0001" in step_nv2
            and "aiflow resolve" in step_nv2
            and "aiflow classify" in step_nv2
            and "answer" in step_nv2
            and "approve --type spec" in step_nv2
            and "READY_TO_IMPLEMENT" in step_nv2
            and "aiflow begin" in step_nv2
            and "--actor <VERIFIER>" in step_nv2
            and "--node-materials <SHA256>" in step_nv2
            and "--installed-mutations <IMUT-ID>" in step_nv2
            and (("aiflow sync TASK-0001" in step_nv2) == need_sync)
        )

    # 2. FAILED: no conflicting legacy retry_reason_or_escalation item on drift;
    #    sync before begin on dirty/unsynced, begin->verify on synced, escalate on marker.
    f_dirty = run_adv(
        current_state="FAILED",
        missing_conditions=("retry_reason_or_escalation",),
        evidence="stale",
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
    )
    assert [i["condition"] for i in f_dirty["advice_items"]] == ["verification_not_started"]
    step_fd = f_dirty["advice_items"][0]["suggested_next_step"]
    assert (
        step_fd.index("aiflow sync") < step_fd.index("aiflow begin")
        and "--actor <VERIFIER>" in step_fd
    )

    f_unsync = run_adv(
        current_state="FAILED",
        missing_conditions=("retry_reason_or_escalation",),
        evidence="stale",
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT",
    )
    assert [i["condition"] for i in f_unsync["advice_items"]] == ["verification_not_started"]
    step_fu = f_unsync["advice_items"][0]["suggested_next_step"]
    assert step_fu.index("aiflow sync") < step_fu.index("aiflow begin")

    f_sync = run_adv(
        current_state="FAILED",
        missing_conditions=("retry_reason_or_escalation",),
        evidence="stale",
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT",
    )
    assert [i["condition"] for i in f_sync["advice_items"]] == ["verification_not_started"]
    step_fs = f_sync["advice_items"][0]["suggested_next_step"]
    assert (
        "aiflow begin TASK-0001" in step_fs
        and "aiflow verify TASK-0001 --actor <VERIFIER>" in step_fs
    )

    f_esc = run_adv(
        current_state="FAILED",
        missing_conditions=("retry_reason_or_escalation",),
        evidence="stale",
        events=(_ev("verification_failed", 3, scope_expanded=True),),
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
    )
    assert [i["condition"] for i in f_esc["advice_items"]] == ["verification_not_started"]
    step_fe = f_esc["advice_items"][0]["suggested_next_step"]
    assert "aiflow escalate TASK-0001" in step_fe and "aiflow begin" not in step_fe

    # 3. VERIFIED suppresses final_route; APPROVED_FOR_MERGE refuses external_merge_pass;
    #    WAITING_FOR_FINAL_REVIEW suppresses both v2_finalization & verification_evidence;
    #    reverification suppresses legacy sync/evidence/fallback (keeps stale class/approval);
    #    unknown_dirty suppresses verification_not_started and implementation_result;
    #    finalization is suppressed during not_started drift.
    ver_drift = run_adv(
        current_state="VERIFIED",
        missing_conditions=("final_route",),
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
    )
    assert [i["condition"] for i in ver_drift["advice_items"]] == ["verification_not_started"]

    app_drift = run_adv(
        current_state="APPROVED_FOR_MERGE",
        merge_readiness="gate_required",
        missing_conditions=("external_merge",),
        evidence="passed",
        gate_passed=True,
        gate_codes=(),
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
    )
    ext_item = next(i for i in app_drift["advice_items"] if i["condition"] == "external_merge")
    assert ext_item["category"] == "complete_machine_evidence"

    wfr_v2_drift = run_adv(
        current_state="WAITING_FOR_FINAL_REVIEW",
        missing_conditions=("code_approval",),
        evidence="awaiting_implementation_review_or_finalization",
        approvals="not_available",
        reviews=_rev("implementation", "APPROVE"),
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT",
    )
    assert [i["condition"] for i in wfr_v2_drift["advice_items"]] == [
        "verification_not_started",
        "code_approval",
    ]

    rev_drift = run_adv(
        current_state="APPROVED_FOR_MERGE",
        merge_readiness="reverification_required",
        missing_conditions=("reverification",),
        observed_head=COMMIT_B,
        classification="stale",
        approvals="stale",
        evidence="stale",
        gate_codes=("GATE_CLASSIFICATION_STALE", "GATE_EVIDENCE_STALE", "GATE_CODE_APPROVAL_STALE"),
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT",
    )
    assert [i["condition"] for i in rev_drift["advice_items"]] == [
        "verification_not_started",
        "classification_stale",
        "approval_revalidation",
    ]

    unk_drift = run_adv(
        current_state="IMPLEMENTING",
        missing_conditions=("implementation_result",),
        worktree_dirty=True,
        dirty_paths=(),
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
    )
    assert [i["condition"] for i in unk_drift["advice_items"]] == ["worktree_dirty_paths_unknown"]

    fin_drift = run_adv(
        current_state="WAITING_FOR_FINAL_REVIEW",
        missing_conditions=("finalization",),
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT",
    )
    assert [i["condition"] for i in fin_drift["advice_items"]] == ["verification_not_started"]

    # APPROVED_FOR_MERGE reverification with out-of-scope or unknown dirty paths must NOT leak
    # reverify_evidence or reverify_fallback (bare verify commands).
    app_oos = run_adv(
        current_state="APPROVED_FOR_MERGE",
        merge_readiness="reverification_required",
        missing_conditions=("reverification",),
        worktree_dirty=True,
        dirty_paths=("outside.txt",),
        evidence="stale",
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
    )
    assert [i["condition"] for i in app_oos["advice_items"]] == ["worktree_dirty_out_of_scope"]

    for ev_st in ("stale", "passed"):
        app_unk = run_adv(
            current_state="APPROVED_FOR_MERGE",
            merge_readiness="reverification_required",
            missing_conditions=("reverification",),
            worktree_dirty=True,
            dirty_paths=(),
            evidence=ev_st,
            verification_run_state="not_started",
            verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
        )
        assert [i["condition"] for i in app_unk["advice_items"]] == ["worktree_dirty_paths_unknown"]

    # Escaping symlink under an allowed path must be rejected by _dirty_oos via repository_root.
    outside_f = tmp_path.parent / "advise-symlink-escape.txt"
    outside_f.write_text("escape\n", encoding="utf-8")
    link_p = tmp_path / "src/aiflow/escaped.py"
    link_p.parent.mkdir(parents=True, exist_ok=True)
    used_real_symlink = False
    try:
        link_p.symlink_to(outside_f)
        used_real_symlink = True
    except OSError:
        link_p.write_text("stub\n", encoding="utf-8")
    with monkeypatch.context() as mp:
        if not used_real_symlink:
            from aiflow import scope as scope_mod
            from aiflow.errors import ContractError

            mp.setattr(
                scope_mod,
                "resolve_repository_path",
                lambda *_a, **_kw: (_ for _ in ()).throw(
                    ContractError("symlink escape", code="SCOPE_PATH_ESCAPE")
                ),
            )
        esc_rep = run_adv(
            current_state="IMPLEMENTING",
            missing_conditions=("implementation_result",),
            worktree_dirty=True,
            dirty_paths=("src/aiflow/escaped.py",),
            verification_run_state="not_started",
            verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
        )
        assert [i["condition"] for i in esc_rep["advice_items"]] == ["worktree_dirty_out_of_scope"]

    # RF-004: VERIFYING suppresses verification_result (aiflow verify --finalize) on out-of-scope
    # or unknown dirty paths while preserving REC-11 when clean.
    ver_clean = run_adv(
        current_state="VERIFYING",
        missing_conditions=("verification_result",),
        verification_run_state="verifying",
    )
    assert [i["condition"] for i in ver_clean["advice_items"]] == ["verification_result"]
    ver_oos = run_adv(
        current_state="VERIFYING",
        missing_conditions=("verification_result",),
        worktree_dirty=True,
        dirty_paths=("outside.txt",),
        verification_run_state="verifying",
    )
    assert [i["condition"] for i in ver_oos["advice_items"]] == ["worktree_dirty_out_of_scope"]
    ver_unk = run_adv(
        current_state="VERIFYING",
        missing_conditions=("verification_result",),
        worktree_dirty=True,
        dirty_paths=(),
        verification_run_state="verifying",
    )
    assert [i["condition"] for i in ver_unk["advice_items"]] == ["worktree_dirty_paths_unknown"]

    # RF-007: Node 3.2 V2 with task-only attestation ahead of subject (HEAD != subject_commit on
    # UNVERIFIED_SUBJECT) directs to new task <NEW-TASK-ID> across all 3 post-verify states and
    # suppresses old-task review/code_approval/reverification/freeze/classify even under
    # concurrent specification and classification staleness.
    n2_stale_gate = GateDecision(
        "TASK-0001",
        False,
        "REVIEW",
        "V2",
        ("GATE_STATE_INVALID", "GATE_CLASSIFICATION_STALE", "GATE_SPEC_STALE"),
        (),
    )
    for st_att, miss_att, exp_att_conds in (
        ("VERIFIED", ("final_route",), ["verification_not_started"]),
        ("WAITING_FOR_FINAL_REVIEW", ("code_approval",), ["verification_not_started"]),
        ("WAITING_FOR_FINAL_REVIEW", ("implementation_review",), ["verification_not_started"]),
        ("WAITING_FOR_FINAL_REVIEW", ("reverification",), ["verification_not_started"]),
        (
            "APPROVED_FOR_MERGE",
            ("reverification",),
            ["status_gate_mismatch", "verification_not_started"],
        ),
        (
            "APPROVED_FOR_MERGE",
            ("external_merge",),
            ["status_gate_mismatch", "verification_not_started", "external_merge"],
        ),
    ):
        nv2_att = run_adv(
            current_state=st_att,
            verification_level="V2",
            policy_kind="node_3_2",
            classification="stale",
            gate=n2_stale_gate,
            missing_conditions=miss_att,
            observed_head=COMMIT_B,
            evidence="stale",
            verification_run_state="not_started",
            verification_drift_reason="VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT",
        )
        assert [i["condition"] for i in nv2_att["advice_items"]] == exp_att_conds
        step_att = next(
            i["suggested_next_step"]
            for i in nv2_att["advice_items"]
            if i["condition"] == "verification_not_started"
        )
        assert (
            "CLASSIFICATION_GIT_MISMATCH" in step_att
            and "aiflow verify <NEW-TASK-ID> --actor <VERIFIER> --node-materials <SHA256> "
            "--installed-mutations <IMUT-ID>"
            in step_att
            and "aiflow escalate" not in step_att
            and all(
                "aiflow verify TASK-0001" not in i["suggested_next_step"]
                and "aiflow freeze" not in i["suggested_next_step"]
                and "aiflow classify" not in i["suggested_next_step"]
                for i in nv2_att["advice_items"]
            )
        )

    # RF-010: Policy unavailable fails closed on non-drift IMPLEMENTING (no_changes) & VERIFYING,
    # and still emits verification_policy_unavailable alongside a scope blocker.
    for st_p, miss_p, vst_p in (
        ("IMPLEMENTING", ("implementation_result",), "no_changes"),
        ("VERIFYING", ("verification_result",), "verifying"),
    ):
        pol_rep = run_adv(
            current_state=st_p,
            policy_kind="unavailable",
            missing_conditions=miss_p,
            verification_run_state=vst_p,
        )
        assert [(i["category"], i["condition"]) for i in pol_rep["advice_items"]] == [
            ("retain_unknown", "verification_policy_unavailable")
        ]
        assert "aiflow verify" not in pol_rep["advice_items"][0]["suggested_next_step"]

    pol_oos = run_adv(
        current_state="VERIFYING",
        policy_kind="unavailable",
        missing_conditions=("verification_result",),
        worktree_dirty=True,
        dirty_paths=(".ai/policy/permissions.yaml",),
        verification_run_state="verifying",
    )
    assert [(i["category"], i["condition"]) for i in pol_oos["advice_items"]] == [
        ("stop_out_of_scope", "worktree_dirty_out_of_scope"),
        ("retain_unknown", "verification_policy_unavailable"),
    ]
    assert all("aiflow verify" not in i["suggested_next_step"] for i in pol_oos["advice_items"])

    # RF-011: Committed out-of-scope or unknown committed scope blocks sync/begin/verify.
    for st_c, miss_c in (
        ("IMPLEMENTING", ("implementation_result",)),
        ("FAILED", ("retry_reason_or_escalation",)),
    ):
        coos_rep = run_adv(
            current_state=st_c,
            missing_conditions=miss_c,
            committed_scope_oos=("tracked.txt",),
            verification_run_state="not_started",
            verification_drift_reason="VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT",
        )
        assert [(i["category"], i["condition"]) for i in coos_rep["advice_items"]] == [
            ("stop_out_of_scope", "committed_scope_out_of_scope")
        ]
        cunk_rep = run_adv(
            current_state=st_c,
            missing_conditions=miss_c,
            committed_scope_oos=None,
            verification_run_state="not_started",
            verification_drift_reason="VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT",
        )
        assert [(i["category"], i["condition"]) for i in cunk_rep["advice_items"]] == [
            ("retain_unknown", "committed_scope_unknown")
        ]
        inel_rep = run_adv(
            current_state=st_c,
            missing_conditions=miss_c,
            sync_ineligible_paths=(".ai/tasks/TASK-0002/task.yaml",),
            verification_run_state="not_started",
            verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
        )
        assert [(i["category"], i["condition"]) for i in inel_rep["advice_items"]] == [
            ("repair_in_scope", "subject_sync_ineligible")
        ]
        nrev_rep = run_adv(
            current_state=st_c,
            missing_conditions=miss_c,
            net_revert_to_subject=True,
            verification_run_state="not_started",
            verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
        )
        assert [i["condition"] for i in nrev_rep["advice_items"]] == ["verification_not_started"]
        step_nr = nrev_rep["advice_items"][0]["suggested_next_step"]
        assert (
            "aiflow status TASK-0001" in step_nr
            and "aiflow advise TASK-0001" in step_nr
            and "confirm `subject_commit` advances to HEAD" not in step_nr
            and "aiflow verify" not in step_nr
        )
        rest_rep = run_adv(
            current_state=st_c,
            missing_conditions=miss_c,
            restored_untracked_paths=("tracked.txt",),
            verification_run_state="not_started",
            verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
        )
        assert [i["condition"] for i in rest_rep["advice_items"]] == ["verification_not_started"]
        step_rs = rest_rep["advice_items"][0]["suggested_next_step"]
        assert (
            "aiflow status TASK-0001" in step_rs
            and "aiflow advise TASK-0001" in step_rs
            and "aiflow sync" not in step_rs
            and "aiflow begin" not in step_rs
            and "aiflow verify" not in step_rs
        )

    nrev_esc = run_adv(
        current_state="FAILED",
        missing_conditions=("retry_reason_or_escalation",),
        events=(_ev("verification_failed", 3, scope_expanded=True),),
        net_revert_to_subject=True,
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
    )
    assert [i["condition"] for i in nrev_esc["advice_items"]] == ["verification_not_started"]
    assert "aiflow escalate TASK-0001" in nrev_esc["advice_items"][0]["suggested_next_step"]

    rest_esc = run_adv(
        current_state="FAILED",
        missing_conditions=("retry_reason_or_escalation",),
        events=(_ev("verification_failed", 3, scope_expanded=True),),
        restored_untracked_paths=("tracked.txt",),
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
    )
    assert [i["condition"] for i in rest_esc["advice_items"]] == ["verification_not_started"]
    assert "aiflow escalate TASK-0001" in rest_esc["advice_items"][0]["suggested_next_step"]

    # RF-016: FAILED with escalating failure marker preserves mandatory escalation even when
    # scope_blocked (sync_ineligible, out-of-scope dirty) or non-drifted FAILED.
    esc_inel = run_adv(
        current_state="FAILED",
        missing_conditions=("retry_reason_or_escalation",),
        events=(_ev("verification_failed", 3, scope_expanded=True),),
        sync_ineligible_paths=(".ai/tasks/TASK-0002/task.yaml",),
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
    )
    assert [(i["category"], i["condition"]) for i in esc_inel["advice_items"]] == [
        ("repair_in_scope", "subject_sync_ineligible"),
        ("residual_human_decision", "retry_reason_or_escalation"),
    ]
    assert any(
        "aiflow escalate TASK-0001" in i["suggested_next_step"] for i in esc_inel["advice_items"]
    )
    assert all(
        "aiflow sync" not in i["suggested_next_step"]
        and "aiflow begin" not in i["suggested_next_step"]
        and "aiflow verify" not in i["suggested_next_step"]
        for i in esc_inel["advice_items"]
    )

    esc_oos = run_adv(
        current_state="FAILED",
        missing_conditions=("retry_reason_or_escalation",),
        events=(_ev("verification_failed", 3, scope_expanded=True),),
        worktree_dirty=True,
        dirty_paths=("outside.txt",),
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
    )
    assert [(i["category"], i["condition"]) for i in esc_oos["advice_items"]] == [
        ("stop_out_of_scope", "worktree_dirty_out_of_scope"),
        ("residual_human_decision", "retry_reason_or_escalation"),
    ]
    assert any(
        "aiflow escalate TASK-0001" in i["suggested_next_step"] for i in esc_oos["advice_items"]
    )

    esc_clean = run_adv(
        current_state="FAILED",
        missing_conditions=("retry_reason_or_escalation",),
        events=(_ev("verification_failed", 3, scope_expanded=True),),
        verification_run_state="failed",
        verification_drift_reason=None,
    )
    assert [(i["category"], i["condition"]) for i in esc_clean["advice_items"]] == [
        ("residual_human_decision", "retry_reason_or_escalation")
    ]
    assert "aiflow escalate TASK-0001" in esc_clean["advice_items"][0]["suggested_next_step"]
    assert "aiflow begin" not in esc_clean["advice_items"][0]["suggested_next_step"]

    # 4. Non-drifted run states never emit verification_not_started
    for vstate in (
        "verifying",
        "failed",
        "no_changes",
        "awaiting_finalization",
        "passed",
        "not_applicable",
    ):
        clean_rep = run_adv(
            current_state="IMPLEMENTING",
            missing_conditions=("implementation_result",),
            verification_run_state=vstate,
            verification_drift_reason=None,
        )
        assert not any(
            i["condition"] == "verification_not_started" for i in clean_rep["advice_items"]
        )
