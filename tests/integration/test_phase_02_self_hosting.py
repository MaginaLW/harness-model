"""Offline integration contracts for the Chapter 13.2 REVIEW/V2 self-hosting trial."""

from __future__ import annotations

import json
from pathlib import Path

from aiflow.evidence import finalize_v2_evidence, prepare_v2_pre_evidence, validate_v2_snapshot
from aiflow.gate import GateFacts, evaluate_gate_facts
from aiflow.observation import parse_observation
from aiflow.observation_decision import DecisionRoute, VerificationLevel, decide_observation
from aiflow.storage import read_task_json
from aiflow.task_service import load_task_record
from aiflow.verification import V2_CHECK_IDS

ROOT = Path(__file__).resolve().parents[2]
TASK_ID = "TASK-0025"
BASE_COMMIT = "7c0bfd807954df8be934d99c7e0a565e4fa2ddcb"
APPROVED_SUBJECT = "fe30565e669aa047088b0c25c085effeb2b4bdbc"
CLASSIFICATION_INPUT_SHA256 = "2d6cc68d05c4b89d0749700f71ddd98c1c3336cf7d227d59425af802c33e4bd4"
POLICY_SHA256 = "f4854d7fa05e5bddc21303350476bf47568bfe50f64c9d1f9199c0d744321bbf"
SPEC_SHA256 = "04f951e922a1183b750111b101b9e47532c9bd9261225c289e6faa5237262318"
DESIGN_CONTEXT_SHA256 = "cbdf00194a21d792a13f7b14c75298b1cf1bff67a479feabe5a413c1876dc599"


def test_current_task_records_design_review_then_spec_approval_before_implementation() -> None:
    record = load_task_record(ROOT, TASK_ID)
    approvals = read_task_json(ROOT, TASK_ID, "approvals.json")
    cls = read_task_json(ROOT, TASK_ID, "classification.json", contract_name="classification")
    review = read_task_json(
        ROOT, TASK_ID, Path("reviews/REV-0046-r0001.json"), contract_name="review-record"
    )
    assert isinstance(approvals, list) and isinstance(cls, dict) and isinstance(review, dict)
    assert (
        cls["classification_input_sha256"],
        cls["policy_sha256"],
        cls["effective_route"],
        cls["effective_verification_level"],
    ) == (CLASSIFICATION_INPUT_SHA256, POLICY_SHA256, "REVIEW", "V2")
    assert (review["review_stage"], review["outcome"], review["context_sha256"]) == (
        "design",
        "APPROVE",
        DESIGN_CONTEXT_SHA256,
    )
    assert all(f["status"] == "resolved" for f in review["findings"])

    cur = [
        a
        for a in approvals
        if a["approval_type"] == "spec"
        and a["spec_sha256"] == SPEC_SHA256
        and a["policy_sha256"] == POLICY_SHA256
    ]
    assert len(cur) == 1
    ca = cur[0]
    assert (ca["task_id"], ca["decision_unit_id"], ca["base_commit"], ca["subject_commit"]) == (
        TASK_ID,
        "DU-001",
        BASE_COMMIT,
        APPROVED_SUBJECT,
    ) and CLASSIFICATION_INPUT_SHA256 in ca["reason"]
    frozen_ev = next(
        e
        for e in record.events
        if e["event_type"] == "spec_frozen" and e["payload"]["spec_sha256"] == SPEC_SHA256
    )
    review_ev = next(
        e
        for e in record.events
        if e["event_type"] == "review_recorded" and e["payload"]["review_id"] == "REV-0046"
    )
    approval_ev = next(
        e
        for e in record.events
        if e["event_type"] == "spec_approved"
        and e["payload"]["structured_review"]["review_id"] == "REV-0046"
    )
    impl_ev = next(
        e
        for e in reversed(record.events)
        if e["event_type"] == "implementation_started" and e["sequence"] > approval_ev["sequence"]
    )
    exp_bind = {
        "context_sha256": DESIGN_CONTEXT_SHA256,
        "review_id": "REV-0046",
        "review_stage": "design",
        "revision": 1,
    }
    assert review_ev["payload"] == approval_ev["payload"][
        "structured_review"
    ] == exp_bind and approval_ev["payload"]["approvals"] == [ca]
    assert (
        frozen_ev["sequence"]
        < review_ev["sequence"]
        < approval_ev["sequence"]
        < impl_ev["sequence"]
    )


def test_v2_snapshot_finalization_binds_implementation_review_without_mutating_checks() -> None:
    """Finalize is a pure second review phase; it cannot change verification facts."""
    source = json.loads(
        (ROOT / "tests/fixtures/contracts/valid/evidence-v2.json").read_text(encoding="utf-8")
    )
    source.pop("phase")
    source.pop("verification_snapshot_sha256")
    by_id = {c["check_id"]: c for c in source["checks"]}
    source["checks"] = [
        dict(
            by_id.get(
                cid,
                {
                    "check_id": cid,
                    "category": cid,
                    "status": "passed",
                    "reason_code": None,
                    "required": True,
                    "exit_code": 0,
                    "timed_out": False,
                    "duration_ms": 0,
                    "stdout_log_ref": None,
                    "stderr_log_ref": None,
                    "command_summary": cid,
                    "tool_version": "offline-test",
                },
            )
        )
        for cid in V2_CHECK_IDS
    ]
    pre = prepare_v2_pre_evidence(source)
    finalized = finalize_v2_evidence(pre, {"review_id": "REV-9999", "context_sha256": "f" * 64})
    validate_v2_snapshot(finalized)
    assert (
        finalized["phase"] == "final"
        and finalized["verification_snapshot_sha256"] == pre["verification_snapshot_sha256"]
        and finalized["checks"] == pre["checks"]
    )
    assert finalized["review_refs"]["implementation"]["review_id"] == "REV-9999"


def test_v2_gate_requires_all_current_final_review_and_approval_facts() -> None:
    baseline = GateFacts(
        task_id=TASK_ID,
        current_state="APPROVED_FOR_MERGE",
        route="REVIEW",
        verification_level="V2",
        review_required=True,
        repository_current=True,
        scope_current=True,
        classification_current=True,
        specification_current=True,
        ask_answered=True,
        spec_approval_current=True,
        evidence_current=True,
        evidence_passed=True,
        code_approval_current=True,
        v2_final_evidence=True,
        v2_snapshot_current=True,
        v2_verifier_independent=True,
        v2_context_current=True,
        v2_reviews_current=True,
        v2_checks_current=True,
        v2_mutation_killed=True,
    )
    assert evaluate_gate_facts(baseline).passed is True
    for field, reason in (
        ("v2_final_evidence", "GATE_V2_EVIDENCE_NOT_FINAL"),
        ("v2_snapshot_current", "GATE_V2_SNAPSHOT_STALE"),
        ("v2_verifier_independent", "GATE_V2_VERIFIER_NOT_INDEPENDENT"),
        ("v2_reviews_current", "GATE_V2_REVIEW_STALE"),
        ("v2_checks_current", "GATE_V2_CHECKS_INCOMPLETE"),
        ("v2_mutation_killed", "GATE_V2_MUTATION_NOT_KILLED"),
        ("code_approval_current", "GATE_CODE_APPROVAL_STALE"),
    ):
        assert (
            reason
            in evaluate_gate_facts(GateFacts(**{**baseline.__dict__, field: False})).reason_codes
        )


def test_supported_hook_cli_ci_observations_have_the_same_non_authorizing_decision() -> None:
    decs = [
        (
            r.disposition.value,
            r.reason_code.value,
            r.execution_allowed,
            tuple(r.required_conditions),
        )
        for src in ("hook_pre_commit", "hook_pre_command", "cli", "ci")
        for r in (
            decide_observation(
                parse_observation(
                    {
                        "schema_version": "1.0",
                        "task_id": TASK_ID,
                        "base_commit": "a" * 40,
                        "subject_commit": "b" * 40,
                        "policy_sha256": "c" * 64,
                        "source": src,
                        "kind": "high_risk_command",
                        "summary": {"action": "push", "target_ref": "origin/main"},
                    }
                ),
                DecisionRoute.REVIEW,
                VerificationLevel.V2,
            ),
        )
    ]
    assert decs == [decs[0]] * 4 and decs[0][2] is False
