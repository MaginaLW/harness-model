from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from aiflow.policy import PolicyBundle, load_policy_bundle
from aiflow.verification_level import (
    V0,
    V1,
    V2,
    determine_verification_level,
    summarize_task_verification,
)

ROOT = Path(__file__).parents[2]
V0_FACTS: dict[str, object] = {
    "mechanical": True,
    "behavior_changed": False,
    "code_modified": False,
    "interaction_scope": "local",
    "regression_risk": False,
    "error_detectability": "high",
}


def _bundle() -> PolicyBundle:
    return load_policy_bundle(ROOT)


def _unit(
    identifier: str, characteristics: dict[str, object], **extra: object
) -> dict[str, object]:
    return {
        "decision_unit_id": identifier,
        "change_characteristics": characteristics,
        "verification": {"tools_missing": False},
        **extra,
    }


def test_level_table_is_route_independent() -> None:
    table = json.loads((ROOT / "tests/fixtures/verification/level-table.json").read_text("utf-8"))
    for idx, case in enumerate(table["unit_cases"]):
        assert (
            determine_verification_level(_unit(f"DU-{idx:03}", case["facts"]), _bundle()).level
            == case["expected_level"]
        ), case["id"]


@pytest.mark.parametrize(
    ("field", "value", "rule_id"),
    [
        ("mechanical", False, "VERIFICATION-NON-MECHANICAL"),
        ("behavior_changed", True, "VERIFICATION-BEHAVIOR-CHANGED"),
        ("code_modified", True, "VERIFICATION-CODE-MODIFIED"),
        ("interaction_scope", "cross_file", "VERIFICATION-CROSS-FILE"),
        ("interaction_scope", "cross_module", "VERIFICATION-CROSS-MODULE"),
        ("regression_risk", True, "VERIFICATION-REGRESSION-RISK"),
        ("error_detectability", "low", "VERIFICATION-LOW-DETECTABILITY"),
    ],
)
def test_each_v1_characteristic_has_an_auditable_rule(
    field: str, value: object, rule_id: str
) -> None:
    res = determine_verification_level(_unit("DU-001", {**V0_FACTS, field: value}), _bundle())
    assert (
        res.level == V1 and rule_id in res.rule_ids and len(res.rule_ids) == len(res.explanations)
    )


@pytest.mark.parametrize(
    ("unit", "rule_id"),
    [
        ({"decision_unit_id": "DU-001"}, "VERIFICATION-FACTS-INCOMPLETE"),
        (
            _unit("DU-001", V0_FACTS, verification_requirements="not-an-object"),
            "VERIFICATION-V2-FACTS-INVALID",
        ),
        (
            _unit("DU-001", V0_FACTS, verification_requirements={"unknown_required": True}),
            "VERIFICATION-V2-FACTS-INVALID",
        ),
        (
            _unit("DU-001", V0_FACTS, verification_requirements={"acceptance_required": "yes"}),
            "VERIFICATION-V2-FACTS-INVALID",
        ),
    ],
)
def test_invalid_or_missing_characteristics_are_conservative_v1(
    unit: dict[str, object], rule_id: str
) -> None:
    res = determine_verification_level(unit, _bundle())
    assert res.level == V1 and res.rule_ids == (rule_id,)


@pytest.mark.parametrize("corruption", ["missing_document", "wrong_levels", "invalid_checks"])
def test_explicit_v2_is_blocked_when_v2_policy_is_incomplete(corruption: str) -> None:
    bundle = _bundle()
    docs = deepcopy(bundle.documents)
    policy = docs["verification-levels.yaml"]
    if corruption == "missing_document":
        del docs["verification-levels.yaml"]
    elif corruption == "wrong_levels":
        policy["levels"] = policy["levels"][:2]
    else:
        policy["levels"][2]["checks"] = "invalid"
    res = determine_verification_level(
        _unit("DU-001", V0_FACTS, verification_requirements={"acceptance_required": True}),
        PolicyBundle(docs, bundle.policy_version, bundle.sha256),
    )
    assert res.level == V1
    assert res.rule_ids == ("VERIFICATION-V2-POLICY-INCOMPLETE",)
    assert res.blocking_reasons == ("VERIFICATION-V2-POLICY-INCOMPLETE",)


@pytest.mark.parametrize(
    ("requirement", "rule_id"),
    [
        ("acceptance_required", "VERIFICATION-V2-ACCEPTANCE-REQUIRED"),
        ("integration_required", "VERIFICATION-V2-INTEGRATION-REQUIRED"),
        ("targeted_mutation_required", "VERIFICATION-V2-TARGETED-MUTATION-REQUIRED"),
        ("independent_verifier_required", "VERIFICATION-V2-INDEPENDENT-VERIFIER-REQUIRED"),
    ],
)
def test_each_explicit_v2_requirement_selects_v2_with_a_stable_rule(
    requirement: str, rule_id: str
) -> None:
    res = determine_verification_level(
        _unit("DU-001", V0_FACTS, verification_requirements={requirement: True}), _bundle()
    )
    assert res.level == V2 and res.rule_ids == (rule_id,)


@pytest.mark.parametrize("behavior_changed,expected_level", [(False, V0), (True, V1)])
def test_tools_missing_blocks_without_downgrade(
    behavior_changed: bool, expected_level: str
) -> None:
    unit = _unit(
        "DU-001",
        {**V0_FACTS, "behavior_changed": behavior_changed},
        verification={"tools_missing": True},
    )
    assert determine_verification_level(unit, _bundle()).level == expected_level
    assert determine_verification_level(unit, _bundle()).blocking_reasons == (
        "VERIFICATION-TOOLS-MISSING",
    )
    assert summarize_task_verification([unit], _bundle()).blocking_reasons == (
        "VERIFICATION-TOOLS-MISSING",
    )


def test_incomplete_v0_policy_and_aggregation_exclusions() -> None:
    bundle = _bundle()
    docs = deepcopy(bundle.documents)
    docs["verification-levels.yaml"]["levels"][0]["checks"].pop()
    res = determine_verification_level(
        _unit("DU-001", V0_FACTS), PolicyBundle(docs, bundle.policy_version, bundle.sha256)
    )
    assert (
        res.level == V1
        and res.rule_ids == ("VERIFICATION-V1-POLICY-INCOMPLETE",)
        and res.blocking_reasons == ("VERIFICATION-V0-POLICY-INCOMPLETE",)
    )

    false_v2 = {
        "acceptance_required": False,
        "integration_required": False,
        "targeted_mutation_required": False,
        "independent_verifier_required": False,
    }
    assert (
        determine_verification_level(
            _unit("DU-001", V0_FACTS, verification_requirements=false_v2), bundle
        ).level
        == V0
    )

    v2_agg = summarize_task_verification(
        [
            _unit(
                "DU-001",
                V0_FACTS,
                completed=True,
                verification_requirements={"acceptance_required": True},
            ),
            _unit("DU-002", V0_FACTS),
        ],
        bundle,
    )
    assert v2_agg.level == V0 and [d.level for d in v2_agg.unit_decisions] == [V2, V0]

    completed = _unit("DU-001", {**V0_FACTS, "behavior_changed": True}, completed=True)
    active = _unit("DU-002", V0_FACTS)
    agg = summarize_task_verification([completed, active], bundle)
    assert agg.level == V0 and [d.level for d in agg.unit_decisions] == [V1, V0]
    assert (
        summarize_task_verification([completed, {**active, "status": "COMPLETED"}], bundle).level
        == "completed"
    )
