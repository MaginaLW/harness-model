import json
from pathlib import Path

import pytest

from aiflow.gate import GateFacts, evaluate_gate_facts

_PASSING_PROOFS = {
    "repository_current": True,
    "scope_current": True,
    "classification_current": True,
    "specification_current": True,
    "ask_answered": True,
    "spec_approval_current": True,
    "evidence_current": True,
    "evidence_passed": True,
    "code_approval_current": True,
    "v2_final_evidence": True,
    "v2_snapshot_current": True,
    "v2_verifier_independent": True,
    "v2_context_current": True,
    "v2_reviews_current": True,
    "v2_checks_current": True,
    "v2_mutation_killed": True,
}
BASELINE = {
    "task_id": "TASK-0001",
    "current_state": "APPROVED_FOR_MERGE",
    "route": "AUTO",
    "verification_level": "V1",
    **_PASSING_PROOFS,
}
_V2_FALSE = {
    k: False
    for k in (
        "v2_final_evidence",
        "v2_snapshot_current",
        "v2_verifier_independent",
        "v2_context_current",
        "v2_reviews_current",
        "v2_checks_current",
        "v2_mutation_killed",
    )
}


@pytest.mark.parametrize(
    "row",
    json.loads(
        (Path(__file__).parents[1] / "fixtures/gate/decision-table.json").read_text("utf-8")
    ),
    ids=lambda row: row["name"],
)
def test_gate_decision_table(row: dict[str, object]) -> None:
    changes = row["changes"]
    assert isinstance(changes, dict)
    decision = evaluate_gate_facts(GateFacts(**{**BASELINE, **changes}))  # type: ignore[arg-type]
    assert (
        decision.passed is row["passed"]
        and decision.reason_codes == tuple(row["reasons"])
        and decision.task_id == "TASK-0001"
    )
    if decision.passed:
        assert decision.recovery_argv == ()
    else:
        assert all("TASK-0001" in cmd or cmd[0] == "git" for cmd in decision.recovery_argv)


def test_gate_json_stability_and_v2_predicates() -> None:
    decision = evaluate_gate_facts(GateFacts(**BASELINE))  # type: ignore[arg-type]
    assert decision.to_json() == decision.to_json() and "time" not in decision.to_json().lower()
    assert evaluate_gate_facts(GateFacts(**{**BASELINE, "verification_level": "V2"})).passed is True  # type: ignore[arg-type]
    assert evaluate_gate_facts(GateFacts(**{**BASELINE, **_V2_FALSE})).passed is True  # type: ignore[arg-type]
    v2_fail = evaluate_gate_facts(
        GateFacts(**{**BASELINE, "verification_level": "V2", **_V2_FALSE})
    )  # type: ignore[arg-type]
    assert v2_fail.reason_codes == (
        "GATE_V2_EVIDENCE_NOT_FINAL",
        "GATE_V2_SNAPSHOT_STALE",
        "GATE_V2_VERIFIER_NOT_INDEPENDENT",
        "GATE_V2_CONTEXT_STALE",
        "GATE_V2_REVIEW_STALE",
        "GATE_V2_CHECKS_INCOMPLETE",
        "GATE_V2_MUTATION_NOT_KILLED",
    )


def test_gate_facts_minimal_constructor_fails_closed() -> None:
    v1_decision = evaluate_gate_facts(
        GateFacts(
            task_id="TASK-0001",
            current_state="APPROVED_FOR_MERGE",
            route="REVIEW",
            verification_level="V1",
        )
    )
    assert v1_decision.passed is False
    assert v1_decision.reason_codes == (
        "GATE_REPOSITORY_CHANGED",
        "GATE_SCOPE_CHANGED",
        "GATE_CLASSIFICATION_STALE",
        "GATE_SPEC_STALE",
        "GATE_SPEC_APPROVAL_STALE",
        "GATE_EVIDENCE_STALE",
        "GATE_EVIDENCE_NOT_PASSED",
        "GATE_CODE_APPROVAL_STALE",
    )

    v2_decision = evaluate_gate_facts(
        GateFacts(
            task_id="TASK-0001",
            current_state="APPROVED_FOR_MERGE",
            route="REVIEW",
            verification_level="V2",
        )
    )
    assert v2_decision.passed is False
    assert v2_decision.reason_codes == (
        "GATE_REPOSITORY_CHANGED",
        "GATE_SCOPE_CHANGED",
        "GATE_CLASSIFICATION_STALE",
        "GATE_SPEC_STALE",
        "GATE_SPEC_APPROVAL_STALE",
        "GATE_EVIDENCE_STALE",
        "GATE_EVIDENCE_NOT_PASSED",
        "GATE_V2_EVIDENCE_NOT_FINAL",
        "GATE_V2_SNAPSHOT_STALE",
        "GATE_V2_VERIFIER_NOT_INDEPENDENT",
        "GATE_V2_CONTEXT_STALE",
        "GATE_V2_REVIEW_STALE",
        "GATE_V2_CHECKS_INCOMPLETE",
        "GATE_V2_MUTATION_NOT_KILLED",
        "GATE_CODE_APPROVAL_STALE",
    )

    ask_decision = evaluate_gate_facts(
        GateFacts(
            task_id="TASK-0001",
            current_state="APPROVED_FOR_MERGE",
            route="ASK",
            verification_level="V1",
        )
    )
    assert ask_decision.passed is False
    assert "GATE_ASK_UNANSWERED" in ask_decision.reason_codes
