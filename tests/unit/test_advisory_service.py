"""Unit tests for the read-only non-scoring advisory service."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiflow import advisory_service
from aiflow.advisory_service import ADVICE_CATEGORIES, advise_task, format_advisory_text
from aiflow.errors import StorageError
from aiflow.gate import GateDecision
from aiflow.status_service import StatusSummary
from aiflow.task_service import TaskRecord

COMMIT_A, COMMIT_B = "a" * 40, "b" * 40
HASH_SPEC, HASH_POLICY = "c" * 64, "d" * 64
REPO_ID = "123e4567-e89b-42d3-a456-426614174000"


def _summary(**overrides: Any) -> StatusSummary:
    return StatusSummary(
        **{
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
            **overrides,
        }
    )


def _record(
    *,
    allowed_scope: list[str] | None = None,
    frozen_spec_sha256: str | None = HASH_SPEC,
    events: tuple[dict[str, Any], ...] | None = None,
) -> TaskRecord:
    task: dict[str, Any] = {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "allowed_scope": ["src/aiflow/**"] if allowed_scope is None else allowed_scope,
    }
    if frozen_spec_sha256 is not None:
        task["frozen_spec_sha256"] = frozen_spec_sha256
    default_ev = (
        {
            "sequence": 1,
            "event_type": "task_created",
            "payload": {"objective": "Bounded advisory test"},
        },
        {
            "sequence": 2,
            "event_type": "classification_recorded",
            "payload": {"policy_sha256": HASH_POLICY},
        },
    )
    return TaskRecord(task=task, events=default_ev if events is None else events)


def _gate(
    *,
    passed: bool = False,
    route: str = "REVIEW",
    verification_level: str = "V1",
    reason_codes: tuple[str, ...] = ("GATE_STATE_INVALID",),
) -> GateDecision:
    return GateDecision("TASK-0001", passed, route, verification_level, reason_codes, ())


def _patch_native(
    monkeypatch: pytest.MonkeyPatch,
    *,
    summary: StatusSummary,
    record: TaskRecord | None = None,
    reviews: tuple[dict[str, Any], ...] = (),
    gate: GateDecision | Exception | None = None,
) -> None:
    monkeypatch.setattr(advisory_service, "summarize_task", lambda _r, _t: summary)
    monkeypatch.setattr(
        advisory_service,
        "load_task_record",
        lambda _r, _t: record if record is not None else _record(),
    )
    monkeypatch.setattr(advisory_service, "list_review_records", lambda _r, _t: reviews)

    def fake_gate(_r: Path, _t: str) -> GateDecision:
        if isinstance(gate, Exception):
            raise gate
        return gate if gate is not None else _gate()

    monkeypatch.setattr(advisory_service, "evaluate_gate", fake_gate)


def _assert_invariants(report: dict[str, Any]) -> None:
    assert report["schema_version"] == "1.0"
    assert report["design_version"] == "advisory-status-explanation-v0"
    assert (
        report["mode"] == "offline_advisory" and report["purpose"] == "offline_status_explanation"
    )
    assert report["probability_status"] == "unestimated" and report["execution_allowed"] is False
    assert report["permission_effect"] == "none" and report["ledger_effect"] == "none"
    for i in report["advice_items"]:
        assert i["category"] in ADVICE_CATEGORIES and isinstance(i["requires_human"], bool)


def test_mechanical_states_and_bindings_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="NEW",
            route="not_available",
            verification_level="not_available",
            missing_conditions=("classification",),
            base_commit="",
            subject_commit=None,
            classification="not_available",
            approvals="not_available",
            evidence="not_available",
        ),
        record=_record(
            frozen_spec_sha256=None, events=({"sequence": 1, "event_type": "task_created"},)
        ),
        gate=StorageError("missing classification", code="STORAGE_READ_FAILED"),
    )
    rep = advise_task(tmp_path, "TASK-0001")
    _assert_invariants(rep)
    assert rep["bindings"] == {
        "base_commit": None,
        "subject_commit": None,
        "frozen_spec_sha256": None,
        "policy_sha256": None,
        "worktree_dirty": False,
    }
    assert rep["native_constraints"]["gate_passed"] is None
    assert [(i["category"], i["requires_human"]) for i in rep["advice_items"]] == [
        ("continue_mechanical", False)
    ]

    for state, missing, extra in [
        ("CLASSIFIED", ("route_resolution",), {}),
        ("READY_TO_IMPLEMENT", ("begin",), {}),
        (
            "IMPLEMENTING",
            ("implementation_result",),
            {"observed_head": COMMIT_B, "worktree_dirty": False},
        ),
        ("VERIFYING", ("verification_result",), {}),
        ("VERIFIED", ("final_route",), {"route": "AUTO", "approvals": "not_applicable"}),
        ("VERIFIED", ("final_route",), {"route": "REVIEW", "approvals": "not_applicable"}),
        ("MERGED", (), {"approvals": "current", "evidence": "passed"}),
    ]:
        _patch_native(
            monkeypatch,
            summary=_summary(current_state=state, missing_conditions=missing, **extra),
            gate=_gate(route=extra.get("route", "REVIEW")),
        )
        r = advise_task(tmp_path, "TASK-0001")
        _assert_invariants(r)
        assert all(
            i["category"] == "continue_mechanical" and not i["requires_human"]
            for i in r["advice_items"]
        )
        if state == "IMPLEMENTING":
            assert [i["condition"] for i in r["advice_items"]] == [
                "subject_sync",
                "implementation_result",
            ]

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="APPROVED_FOR_MERGE",
            merge_readiness="gate_required",
            missing_conditions=("external_merge",),
            evidence="passed",
        ),
        gate=_gate(passed=True, reason_codes=()),
    )
    app = advise_task(tmp_path, "TASK-0001")
    _assert_invariants(app)
    assert app["native_constraints"]["gate_passed"] is True
    assert (app["advice_items"][0]["category"], app["advice_items"][0]["condition"]) == (
        "continue_mechanical",
        "external_merge",
    )


def test_human_decisions_and_review_postures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="WAITING_FOR_ASK",
            route="ASK",
            missing_conditions=("ask_answer", "spec_frozen"),
        ),
        gate=_gate(route="ASK"),
    )
    assert [
        (i["category"], i["condition"], i["requires_human"])
        for i in advise_task(tmp_path, "TASK-0001")["advice_items"]
    ] == [
        ("residual_human_decision", "ask_answer", True),
        ("continue_mechanical", "spec_frozen", False),
    ]

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="WAITING_FOR_ASK", route="ASK", missing_conditions=("spec_frozen",)
        ),
        record=_record(
            events=(
                {
                    "sequence": 1,
                    "event_type": "ask_answered",
                    "payload": {"policy_sha256": HASH_POLICY},
                },
            )
        ),
        gate=_gate(route="ASK"),
    )
    assert (
        "aiflow freeze"
        in advise_task(tmp_path, "TASK-0001")["advice_items"][0]["suggested_next_step"]
    )

    cases = [
        (
            (),
            [
                ("continue_mechanical", "design_review"),
                ("residual_human_decision", "spec_approval"),
            ],
            "standing_delegation",
        ),
        (
            (
                {
                    "review_id": "REV-0001",
                    "revision": 1,
                    "review_stage": "design",
                    "outcome": "APPROVE_WITH_CONDITIONS",
                    "findings": [{"status": "open", "severity": "critical"}],
                },
            ),
            [("repair_in_scope", "design_review"), ("residual_human_decision", "spec_approval")],
            None,
        ),
        (
            (
                {
                    "review_id": "REV-0001",
                    "revision": 1,
                    "review_stage": "design",
                    "outcome": "APPROVE",
                    "findings": [],
                },
            ),
            [("residual_human_decision", "spec_approval")],
            None,
        ),
    ]
    for revs, expected, step_sub in cases:
        _patch_native(
            monkeypatch,
            summary=_summary(
                current_state="WAITING_FOR_SPEC_REVIEW",
                missing_conditions=("spec_approval",),
                approvals="not_available",
            ),
            reviews=revs,
        )
        rep = advise_task(tmp_path, "TASK-0001")
        assert [(i["category"], i["condition"]) for i in rep["advice_items"]] == expected
        if step_sub:
            assert step_sub in rep["advice_items"][1]["suggested_next_step"]

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="WAITING_FOR_FINAL_REVIEW",
            missing_conditions=("code_approval",),
            evidence="stale",
            approvals="not_available",
        ),
        reviews=(
            {
                "review_id": "REV-0002",
                "revision": 1,
                "review_stage": "implementation",
                "outcome": "COMMENT_ONLY",
                "findings": [],
            },
        ),
    )
    assert [
        (i["category"], i["condition"]) for i in advise_task(tmp_path, "TASK-0001")["advice_items"]
    ] == [
        ("complete_machine_evidence", "verification_evidence"),
        ("continue_mechanical", "implementation_review"),
        ("residual_human_decision", "code_approval"),
    ]

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="WAITING_FOR_FINAL_REVIEW",
            missing_conditions=("code_approval",),
            evidence="awaiting_implementation_review_or_finalization",
            approvals="not_available",
        ),
        reviews=(
            {
                "review_id": "REV-0002",
                "revision": 1,
                "review_stage": "implementation",
                "outcome": "APPROVE",
                "findings": [],
            },
        ),
    )
    assert [i["condition"] for i in advise_task(tmp_path, "TASK-0001")["advice_items"]] == [
        "verification_finalization",
        "code_approval",
    ]

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="READY_TO_IMPLEMENT", missing_conditions=("begin",), approvals="stale"
        ),
    )
    assert (
        advise_task(tmp_path, "TASK-0001")["advice_items"][0]["category"]
        == "residual_human_decision"
    )


@pytest.mark.parametrize(
    ("st", "route", "missing", "ev", "events", "codes", "exp_cat", "exp_hum"),
    [
        (
            "FAILED",
            "REVIEW",
            ("retry_reason_or_escalation",),
            "stale",
            (
                {
                    "sequence": 1,
                    "event_type": "verification_failed",
                    "payload": {"conclusion": "failed"},
                },
            ),
            ("GATE_STATE_INVALID",),
            "repair_in_scope",
            False,
        ),
        (
            "FAILED",
            "REVIEW",
            ("retry_reason_or_escalation",),
            "not_available",
            ({"sequence": 1, "event_type": "verification_failed", "payload": {}},),
            ("GATE_STATE_INVALID",),
            "retain_unknown",
            False,
        ),
        (
            "BLOCKED",
            "BLOCK",
            ("block_resolution",),
            "not_available",
            (
                {
                    "sequence": 3,
                    "event_type": "task_blocked",
                    "payload": {
                        "reason_code": "verification_unavailable",
                        "next_step": "restore test runner",
                    },
                },
            ),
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
                {
                    "sequence": 3,
                    "event_type": "task_blocked",
                    "payload": {"reason_code": "backup_invalid"},
                },
                {
                    "sequence": 4,
                    "event_type": "resolution_recorded",
                    "payload": {"reason": "fixed"},
                },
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
            (
                {
                    "sequence": 3,
                    "event_type": "task_escalated",
                    "payload": {"reason_code": "directional_discovery"},
                },
            ),
            ("GATE_STATE_INVALID",),
            "residual_human_decision",
            True,
        ),
    ],
)
def test_failed_blocked_escalated_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    st: str,
    route: str,
    missing: tuple[str, ...],
    ev: str,
    events: tuple[dict[str, Any], ...],
    codes: tuple[str, ...],
    exp_cat: str,
    exp_hum: bool,
) -> None:
    _patch_native(
        monkeypatch,
        summary=_summary(current_state=st, route=route, missing_conditions=missing, evidence=ev),
        record=_record(events=events),
        gate=_gate(route=route, reason_codes=codes),
    )
    item = advise_task(tmp_path, "TASK-0001")["advice_items"][0]
    assert item["category"] == exp_cat and item["requires_human"] is exp_hum


def test_status_gate_mismatch_stale_reverification_and_misc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="APPROVED_FOR_MERGE",
            merge_readiness="gate_required",
            missing_conditions=("external_merge",),
            evidence="passed",
        ),
        gate=_gate(passed=False, reason_codes=("GATE_V2_MUTATION_NOT_KILLED",)),
    )
    mm = advise_task(tmp_path, "TASK-0001")
    cats = {i["condition"]: i["category"] for i in mm["advice_items"]}
    assert cats["status_gate_mismatch"] == cats["external_merge"] == "complete_machine_evidence"
    assert (
        mm["merge_readiness"] == "gate_required"
        and mm["native_constraints"]["gate_passed"] is False
    )

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="APPROVED_FOR_MERGE",
            merge_readiness="gate_required",
            missing_conditions=("external_merge",),
        ),
        gate=StorageError("missing spec", code="GATE_INPUT_INVALID"),
    )
    assert (
        advise_task(tmp_path, "TASK-0001")["advice_items"][0]["condition"]
        == "gate_evaluation_unavailable"
    )

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="APPROVED_FOR_MERGE",
            merge_readiness="reverification_required",
            missing_conditions=("reverification",),
            observed_head=COMMIT_B,
            classification="stale",
            approvals="stale",
            evidence="stale",
        ),
        gate=_gate(
            passed=False,
            reason_codes=(
                "GATE_CLASSIFICATION_STALE",
                "GATE_EVIDENCE_STALE",
                "GATE_CODE_APPROVAL_STALE",
            ),
        ),
    )
    assert [
        (i["category"], i["condition"]) for i in advise_task(tmp_path, "TASK-0001")["advice_items"]
    ] == [
        ("complete_machine_evidence", "classification_stale"),
        ("continue_mechanical", "subject_sync"),
        ("continue_mechanical", "reverification"),
        ("residual_human_decision", "approval_revalidation"),
    ]

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="READY_TO_IMPLEMENT",
            classification="stale",
            missing_conditions=("begin", "implementation_review", "finalization", "mystery_gap"),
        ),
        gate=_gate(passed=False, reason_codes=("GATE_STATE_INVALID", "GATE_SPEC_STALE")),
    )
    c2c = {
        i["condition"]: i["category"] for i in advise_task(tmp_path, "TASK-0001")["advice_items"]
    }
    assert (
        c2c["classification_stale"]
        == c2c["GATE_SPEC_STALE"]
        == c2c["classification_freshness"]
        == "complete_machine_evidence"
    )
    assert (
        c2c["implementation_review"] == c2c["finalization"] == "continue_mechanical"
        and c2c["mystery_gap"] == "retain_unknown"
    )

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="APPROVED_FOR_MERGE",
            merge_readiness="reverification_required",
            missing_conditions=("reverification",),
            approvals="current",
            evidence="passed",
        ),
    )
    fb = advise_task(tmp_path, "TASK-0001")["advice_items"][0]
    assert (fb["condition"], fb["category"]) == ("reverification", "complete_machine_evidence")


def test_out_of_scope_dirty_paths_and_formatting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dirty = tuple(f"outside/file_{i}.py" for i in range(6))
    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="READY_TO_IMPLEMENT",
            missing_conditions=("begin",),
            worktree_dirty=True,
            dirty_paths=dirty,
        ),
        gate=_gate(reason_codes=("GATE_SCOPE_OUT_OF_BOUNDS", "GATE_REPOSITORY_CHANGED")),
    )
    oos = advise_task(tmp_path, "TASK-0001")
    assert [i["category"] for i in oos["advice_items"]] == [
        "stop_out_of_scope"
    ] * 3 and "(+1 more)" in oos["advice_items"][0]["reason"]

    _patch_native(
        monkeypatch,
        summary=_summary(
            missing_conditions=("implementation_result",), worktree_dirty=True, dirty_paths=()
        ),
    )
    assert advise_task(tmp_path, "TASK-0001")["advice_items"][0]["category"] == "retain_unknown"

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="FAILED",
            missing_conditions=("retry_reason_or_escalation",),
            worktree_dirty=True,
            dirty_paths=("src/aiflow/cli.py",),
        ),
        record=_record(allowed_scope=[]),
        gate=_gate(reason_codes=("GATE_SCOPE_CHANGED",)),
    )
    assert (
        advise_task(tmp_path, "TASK-0001")["advice_items"][0]["condition"]
        == "worktree_dirty_out_of_scope"
    )

    _patch_native(
        monkeypatch,
        summary=_summary(worktree_dirty=True, dirty_paths=("src/aiflow/cli.py",)),
        gate=_gate(reason_codes=("GATE_STATE_INVALID", "GATE_SCOPE_CHANGED")),
    )
    assert [i["category"] for i in advise_task(tmp_path, "TASK-0001")["advice_items"]] == [
        "continue_mechanical"
    ]

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="APPROVED_FOR_MERGE",
            merge_readiness="reverification_required",
            missing_conditions=("reverification",),
        ),
        gate=_gate(reason_codes=("GATE_SCOPE_CHANGED",)),
    )
    assert (
        advise_task(tmp_path, "TASK-0001")["advice_items"][0]["condition"] == "GATE_SCOPE_CHANGED"
    )

    _patch_native(
        monkeypatch,
        summary=_summary(worktree_dirty=True, dirty_paths=("outside/file.py",)),
        gate=_gate(reason_codes=("GATE_STATE_INVALID", "GATE_SCOPE_CHANGED")),
    )
    assert [i["category"] for i in advise_task(tmp_path, "TASK-0001")["advice_items"]] == [
        "stop_out_of_scope"
    ]

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="WAITING_FOR_FINAL_REVIEW",
            missing_conditions=("code_approval",),
            evidence="passed",
            approvals="not_available",
        ),
        reviews=(
            {
                "review_id": "REV-0002",
                "revision": 1,
                "review_stage": "implementation",
                "outcome": "APPROVE",
                "findings": [],
            },
        ),
    )
    assert [
        (i["category"], i["condition"]) for i in advise_task(tmp_path, "TASK-0001")["advice_items"]
    ] == [("residual_human_decision", "code_approval")]

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="READY_TO_IMPLEMENT",
            missing_conditions=("begin",),
            worktree_dirty=True,
            dirty_paths=("src/aiflow/cli.py",),
        ),
        record=_record(allowed_scope=["/absolute/invalid"]),
    )
    assert advise_task(tmp_path, "TASK-0001")["advice_items"][0]["category"] == "stop_out_of_scope"

    empty_txt = format_advisory_text(
        {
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
    )
    assert (
        "Gate: NOT_EVALUATED" in empty_txt
        and "Advice items (0): none" in empty_txt
        and "execution_allowed=false" in empty_txt
    )

    _patch_native(
        monkeypatch,
        summary=_summary(
            current_state="APPROVED_FOR_MERGE",
            merge_readiness="gate_required",
            missing_conditions=("external_merge",),
            evidence="passed",
        ),
        gate=_gate(passed=True, reason_codes=()),
    )
    rendered = format_advisory_text(advise_task(tmp_path, "TASK-0001"))
    assert "Gate: PASS" in rendered and "[ADV-001] continue_mechanical (external_merge)" in rendered

    b = advisory_service._AdviceBuilder()
    with pytest.raises(ValueError, match="Unsupported advice category"):
        b.add(
            category="invalid", condition="x", reason="x", suggested_next_step="x", evidence_refs=[]
        )
    b.add(
        category="continue_mechanical",
        condition="dup",
        reason="first",
        suggested_next_step="next",
        evidence_refs=["ref1", "ref1"],
    )
    b.add(
        category="continue_mechanical",
        condition="dup",
        reason="second",
        suggested_next_step="next",
        evidence_refs=["ref2"],
    )
    assert len(b.items) == 1 and b.items[0]["evidence_refs"] == ["ref1"]

    monkeypatch.setattr(
        advisory_service,
        "summarize_task",
        lambda _r, _t: (_ for _ in ()).throw(
            StorageError("Missing task", code="STORAGE_READ_FAILED")
        ),
    )
    with pytest.raises(StorageError, match="Missing task"):
        advise_task(tmp_path, "TASK-9999")
