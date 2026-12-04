"""Focused tests for deterministic observation decision mapping."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import FrozenInstanceError

import pytest

from aiflow.contracts import ContractValidationError, validate_contract
from aiflow.errors import ContractError
from aiflow.observation import parse_observation
from aiflow.observation_decision import (
    DecisionDisposition,
    DecisionRoute,
    ObservationDecision,
    RequiredCondition,
    VerificationLevel,
    decide_observation,
    observation_digest,
    parse_observation_decision,
    serialize_observation_decision,
)

_SUMMARIES = {
    "scope_out_of_bounds": {"paths": ["src/outside.py"]},
    "policy_changed": {"paths": [".ai/policy/routing.yaml"]},
    "controlled_file_changed": {"paths": [".github/workflows/gate.yml"]},
    "high_risk_command": {"action": "push", "target_ref": "origin/main"},
    "evidence_missing": {"artifact": "evidence", "reason_code": "stale"},
}


def _obs(kind: str, source: str = "cli"):
    return parse_observation(
        {
            "schema_version": "1.0",
            "task_id": "TASK-0001",
            "base_commit": "1" * 40,
            "subject_commit": "2" * 40,
            "policy_sha256": "a" * 64,
            "source": source,
            "kind": kind,
            "summary": _SUMMARIES[kind],
        }
    )


@pytest.mark.parametrize("kind", sorted(_SUMMARIES))
@pytest.mark.parametrize("route", list(DecisionRoute))
@pytest.mark.parametrize("level", list(VerificationLevel))
def test_matrix_and_source_invariance(
    kind: str, route: DecisionRoute, level: VerificationLevel
) -> None:
    decs = [
        decide_observation(_obs(kind, s), route, level)
        for s in ("hook_pre_commit", "hook_pre_command", "cli", "ci")
    ]
    assert (
        len(
            {
                (
                    d.schema_version,
                    d.disposition,
                    d.reason_code,
                    d.current_route,
                    d.current_verification_level,
                    d.execution_allowed,
                    d.required_conditions,
                    d.target_route,
                )
                for d in decs
            }
        )
        == 1
    )
    assert len({d.observation_sha256 for d in decs}) == 4
    d = decs[0]
    assert (
        d.execution_allowed is False
        and d.current_route is route
        and d.current_verification_level is level
        and d.required_conditions
    )
    if d.target_route is not None:
        assert (
            list(DecisionRoute).index(d.target_route) >= list(DecisionRoute).index(route)
            and d.disposition is DecisionDisposition.ESCALATE
        )


@pytest.mark.parametrize(
    ("kind", "route", "disp", "target", "reason", "cond"),
    [
        (
            "scope_out_of_bounds",
            DecisionRoute.AUTO,
            DecisionDisposition.ESCALATE,
            DecisionRoute.REVIEW,
            None,
            None,
        ),
        (
            "scope_out_of_bounds",
            DecisionRoute.ASK,
            DecisionDisposition.ESCALATE,
            DecisionRoute.REVIEW,
            None,
            None,
        ),
        ("scope_out_of_bounds", DecisionRoute.REVIEW, DecisionDisposition.REFUSE, None, None, None),
        (
            "scope_out_of_bounds",
            DecisionRoute.BLOCK,
            DecisionDisposition.RECORD,
            None,
            "scope_reclassification_required",
            "scope_reclassification_and_spec_freeze",
        ),
        (
            "policy_changed",
            DecisionRoute.AUTO,
            DecisionDisposition.ESCALATE,
            DecisionRoute.REVIEW,
            None,
            None,
        ),
        (
            "policy_changed",
            DecisionRoute.ASK,
            DecisionDisposition.ESCALATE,
            DecisionRoute.REVIEW,
            None,
            None,
        ),
        (
            "policy_changed",
            DecisionRoute.REVIEW,
            DecisionDisposition.ESCALATE,
            DecisionRoute.REVIEW,
            None,
            "policy_reclassification",
        ),
        (
            "policy_changed",
            DecisionRoute.BLOCK,
            DecisionDisposition.RECORD,
            None,
            "policy_changed",
            "policy_reclassification",
        ),
        (
            "controlled_file_changed",
            DecisionRoute.AUTO,
            DecisionDisposition.REFUSE,
            None,
            None,
            None,
        ),
        (
            "controlled_file_changed",
            DecisionRoute.ASK,
            DecisionDisposition.REFUSE,
            None,
            None,
            None,
        ),
        (
            "controlled_file_changed",
            DecisionRoute.REVIEW,
            DecisionDisposition.REFUSE,
            None,
            None,
            None,
        ),
        (
            "controlled_file_changed",
            DecisionRoute.BLOCK,
            DecisionDisposition.RECORD,
            None,
            "controlled_file_changed",
            "controlled_file_confirmation_and_reclassification",
        ),
        ("high_risk_command", DecisionRoute.AUTO, DecisionDisposition.REFUSE, None, None, None),
        ("high_risk_command", DecisionRoute.ASK, DecisionDisposition.REFUSE, None, None, None),
        ("high_risk_command", DecisionRoute.REVIEW, DecisionDisposition.REFUSE, None, None, None),
        ("high_risk_command", DecisionRoute.BLOCK, DecisionDisposition.REFUSE, None, None, None),
        ("evidence_missing", DecisionRoute.AUTO, DecisionDisposition.REFUSE, None, None, None),
        ("evidence_missing", DecisionRoute.ASK, DecisionDisposition.REFUSE, None, None, None),
        ("evidence_missing", DecisionRoute.REVIEW, DecisionDisposition.REFUSE, None, None, None),
        (
            "evidence_missing",
            DecisionRoute.BLOCK,
            DecisionDisposition.RECORD,
            None,
            "evidence_current_and_passed_required",
            "artifact_current_and_passed",
        ),
    ],
)
def test_fixed_kind_route_matrix(
    kind: str,
    route: DecisionRoute,
    disp: DecisionDisposition,
    target: DecisionRoute | None,
    reason: str | None,
    cond: str | None,
) -> None:
    d = decide_observation(
        _obs(kind), route, VerificationLevel.V1 if reason else VerificationLevel.V0
    )
    assert (d.disposition, d.target_route) == (disp, target)
    if reason:
        assert (
            d.reason_code.value == reason
            and parse_observation_decision(serialize_observation_decision(d)) == d
        )
    if cond:
        assert tuple(i.value for i in d.required_conditions) == (cond,)


def test_digest_round_trip_and_manual_serializer_checks() -> None:
    obs, same, diff = (
        _obs("scope_out_of_bounds"),
        _obs("scope_out_of_bounds"),
        _obs("scope_out_of_bounds", "ci"),
    )
    assert len(observation_digest(obs)) == 64 and observation_digest(obs) == observation_digest(
        same
    ) != observation_digest(diff)

    d = decide_observation(obs, DecisionRoute.AUTO, VerificationLevel.V1)
    val = serialize_observation_decision(d)
    orig = deepcopy(val)
    parsed = parse_observation_decision(val)
    assert parsed == d and serialize_observation_decision(parsed) == val and val == orig
    with pytest.raises(FrozenInstanceError):
        parsed.execution_allowed = True  # type: ignore[misc]

    bad_man = ObservationDecision(
        "1.0",
        "a" * 64,
        DecisionDisposition.REFUSE,
        decide_observation(
            _obs("high_risk_command"), DecisionRoute.AUTO, VerificationLevel.V1
        ).reason_code,
        DecisionRoute.AUTO,
        VerificationLevel.V1,
        False,
        (RequiredCondition.CURRENT_VERSION_SINGLE_USE_ACTION_APPROVAL,),
        DecisionRoute.REVIEW,
    )
    with pytest.raises(ContractValidationError):
        serialize_observation_decision(bad_man)

    secret_val = {
        "schema_version": "1.0",
        "observation_sha256": "a" * 64,
        "disposition": "refuse",
        "reason_code": "action_approval_required",
        "current_route": "REVIEW",
        "current_verification_level": "V1",
        "execution_allowed": False,
        "required_conditions": ["current_version_single_use_action_approval"],
        "stdout": "SUPER_SECRET_VALUE",
    }
    with pytest.raises(ContractValidationError) as err:
        parse_observation_decision(secret_val)
    assert "SUPER_SECRET_VALUE" not in str(err.value)


@pytest.mark.parametrize(
    ("repl", "schema_rejects", "code"),
    [
        ({"disposition": "refuse", "target_route": "REVIEW"}, True, None),
        ({"disposition": "escalate", "target_route": "AUTO"}, True, None),
        (
            {"disposition": "escalate", "target_route": "REVIEW", "current_route": "BLOCK"},
            False,
            None,
        ),
        ({"reason_code": "policy_changed"}, False, "OBSERVATION_DECISION_INVALID"),
        (
            {"required_conditions": ["policy_reclassification"]},
            False,
            "OBSERVATION_DECISION_INVALID",
        ),
        ({"disposition": "record", "target_route": "REVIEW"}, True, "CONTRACT_VALIDATION_FAILED"),
        (
            {"current_route": "REVIEW", "disposition": "escalate", "target_route": "BLOCK"},
            False,
            "OBSERVATION_DECISION_INVALID",
        ),
    ],
)
def test_parser_rejects_invalid_shapes_and_matrix_inconsistencies(
    repl: dict[str, object], schema_rejects: bool, code: str | None
) -> None:
    val = serialize_observation_decision(
        decide_observation(_obs("scope_out_of_bounds"), DecisionRoute.AUTO, VerificationLevel.V1)
    )
    val.update(repl)
    assert bool(validate_contract("observation-decision", val)) is schema_rejects
    with pytest.raises(ContractError) as caught:
        parse_observation_decision(val)
    if code:
        assert caught.value.code == code
