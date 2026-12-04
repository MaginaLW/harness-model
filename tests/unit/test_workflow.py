"""Shared workflow precondition tests."""

from __future__ import annotations

from aiflow.workflow import WorkflowFacts, evaluate_preconditions


def ready_facts(**changes: object) -> WorkflowFacts:
    vals: dict[str, object] = {
        "current_state": "CLASSIFIED",
        "allowed_states": frozenset({"CLASSIFIED"}),
        "specification_frozen": True,
        "require_specification_frozen": True,
        **changes,
    }
    return WorkflowFacts(**vals)  # type: ignore[arg-type]


def test_workflow_preconditions_and_safety_sorting() -> None:
    res = evaluate_preconditions(ready_facts())
    by_name = {i.name: i.status for i in res.results}
    assert (
        res.passed and res.failure_codes == () and by_name["approvals_present"] == "not_applicable"
    )
    assert (
        by_name["specification_complete"]
        == by_name["specification_frozen"]
        == by_name["specification_summary_matches"]
        == "pass"
    )

    assert evaluate_preconditions(ready_facts(approvals_required=True)).failure_codes == (
        "REQUIRED_APPROVAL_MISSING",
    )
    assert evaluate_preconditions(
        ready_facts(specification_summary_matches=False)
    ).failure_codes == ("SPECIFICATION_TAMPERED",)
    assert evaluate_preconditions(
        ready_facts(
            require_verification_configuration=True, verification_configuration_complete=False
        )
    ).failure_codes == ("VERIFICATION_CONFIGURATION_INCOMPLETE",)

    unfrozen = evaluate_preconditions(
        ready_facts(specification_frozen=False, require_specification_frozen=False)
    )
    ub = {i.name: i.status for i in unfrozen.results}
    assert (
        unfrozen.passed
        and ub["specification_frozen"] == ub["specification_summary_matches"] == "not_applicable"
    )

    tamp = evaluate_preconditions(
        ready_facts(
            specification_frozen=True,
            require_specification_frozen=False,
            specification_summary_matches=False,
        )
    )
    assert (
        tamp.failure_codes == ("SPECIFICATION_TAMPERED",)
        and next(i for i in tamp.results if i.name == "specification_frozen").status
        == "not_applicable"
    )

    multi = evaluate_preconditions(
        ready_facts(
            current_state="NEW",
            action_allowed=False,
            scope_unchanged=False,
            git_context_valid=False,
            classification_fresh=False,
        )
    )
    assert multi.failure_codes == (
        "ACTION_PERMISSION_DENIED",
        "SCOPE_EXPANDED",
        "GIT_CONTEXT_INVALID",
        "CLASSIFICATION_STALE",
        "STATE_NOT_ALLOWED",
    )
