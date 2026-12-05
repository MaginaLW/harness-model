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


def test_level_table_and_v1_v2_characteristic_rules() -> None:
    bundle = _bundle()
    table = json.loads((ROOT / "tests/fixtures/verification/level-table.json").read_text("utf-8"))
    for idx, case in enumerate(table["unit_cases"]):
        assert (
            determine_verification_level(_unit(f"DU-{idx:03}", case["facts"]), bundle).level
            == case["expected_level"]
        ), case["id"]

    for field, value, rule_id in (
        ("mechanical", False, "VERIFICATION-NON-MECHANICAL"),
        ("behavior_changed", True, "VERIFICATION-BEHAVIOR-CHANGED"),
        ("code_modified", True, "VERIFICATION-CODE-MODIFIED"),
        ("interaction_scope", "cross_file", "VERIFICATION-CROSS-FILE"),
        ("interaction_scope", "cross_module", "VERIFICATION-CROSS-MODULE"),
        ("regression_risk", True, "VERIFICATION-REGRESSION-RISK"),
        ("error_detectability", "low", "VERIFICATION-LOW-DETECTABILITY"),
    ):
        res = determine_verification_level(_unit("DU-001", {**V0_FACTS, field: value}), bundle)
        assert (
            res.level == V1
            and rule_id in res.rule_ids
            and len(res.rule_ids) == len(res.explanations)
        )

    for req, rule_id in (
        ("acceptance_required", "VERIFICATION-V2-ACCEPTANCE-REQUIRED"),
        ("integration_required", "VERIFICATION-V2-INTEGRATION-REQUIRED"),
        ("targeted_mutation_required", "VERIFICATION-V2-TARGETED-MUTATION-REQUIRED"),
        ("independent_verifier_required", "VERIFICATION-V2-INDEPENDENT-VERIFIER-REQUIRED"),
    ):
        res = determine_verification_level(
            _unit("DU-001", V0_FACTS, verification_requirements={req: True}), bundle
        )
        assert res.level == V2 and res.rule_ids == (rule_id,)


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


def test_incomplete_policy_tools_missing_and_aggregation() -> None:
    bundle = _bundle()
    for chg in ("missing_document", "wrong_levels", "invalid_checks"):
        docs = deepcopy(bundle.documents)
        if chg == "missing_document":
            del docs["verification-levels.yaml"]
        elif chg == "wrong_levels":
            docs["verification-levels.yaml"]["levels"] = docs["verification-levels.yaml"]["levels"][
                :2
            ]
        else:
            docs["verification-levels.yaml"]["levels"][2]["checks"] = "invalid"
        res = determine_verification_level(
            _unit("DU-001", V0_FACTS, verification_requirements={"acceptance_required": True}),
            PolicyBundle(docs, bundle.policy_version, bundle.sha256),
        )
        assert res.level == V1 and res.blocking_reasons == ("VERIFICATION-V2-POLICY-INCOMPLETE",)

    docs0 = deepcopy(bundle.documents)
    docs0["verification-levels.yaml"]["levels"][0]["checks"].pop()
    res0 = determine_verification_level(
        _unit("DU-001", V0_FACTS), PolicyBundle(docs0, bundle.policy_version, bundle.sha256)
    )
    assert res0.level == V1 and res0.blocking_reasons == ("VERIFICATION-V0-POLICY-INCOMPLETE",)

    for chg, exp in ((False, V0), (True, V1)):
        u = _unit(
            "DU-001", {**V0_FACTS, "behavior_changed": chg}, verification={"tools_missing": True}
        )
        assert determine_verification_level(u, bundle).level == exp
        assert summarize_task_verification([u], bundle).blocking_reasons == (
            "VERIFICATION-TOOLS-MISSING",
        )

    completed = _unit("DU-001", {**V0_FACTS, "behavior_changed": True}, completed=True)
    active = _unit("DU-002", V0_FACTS)
    agg = summarize_task_verification([completed, active], bundle)
    assert agg.level == V0 and [d.level for d in agg.unit_decisions] == [V1, V0]
    assert (
        summarize_task_verification([completed, {**active, "status": "COMPLETED"}], bundle).level
        == "completed"
    )
