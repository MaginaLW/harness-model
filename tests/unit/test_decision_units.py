from __future__ import annotations

from copy import deepcopy

import pytest

from aiflow.decision_units import parse_decision_units
from aiflow.errors import PolicyError


def _unit(identifier: str = "DU-001") -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "decision_unit_id": identifier,
        "goal": "Bounded change",
        "inputs": ["design"],
        "planned_actions": ["change"],
        "impact_scope": ["src/a.py"],
        "reversibility": "reversible",
        "verification_methods": ["pytest"],
        "external_side_effects": [],
        "permission_requirements": [],
    }


def _task(*units: dict[str, object]) -> dict[str, object]:
    return {"task_id": "TASK-0001", "decision_units": list(units)}


def test_parse_decision_units_sorting_copying_errors_and_permissions() -> None:
    first, second = _unit("DU-002"), _unit("DU-001")
    res = parse_decision_units(_task(first, second))
    assert [u["decision_unit_id"] for u in res] == ["DU-001", "DU-002"]
    res[0]["goal"] = "changed"
    assert second["goal"] == "Bounded change"

    for ch, code in [
        ({"impact_scope": []}, "DECISION_UNIT_SCHEMA_INVALID"),
        ({"reversibility": "eventually"}, "DECISION_UNIT_SCHEMA_INVALID"),
        ({"permission_requirements": ["untrusted"]}, "DECISION_UNIT_PERMISSION_UNDECLARED"),
    ]:
        with pytest.raises(PolicyError) as err:
            parse_decision_units(_task({**_unit(), **ch}))
        assert err.value.code == code

    with pytest.raises(PolicyError) as dup:
        parse_decision_units(_task(_unit(), _unit()))
    assert dup.value.code == "DECISION_UNIT_ID_DUPLICATE"
    mis = deepcopy(_unit())
    mis["task_id"] = "TASK-0002"
    with pytest.raises(PolicyError) as tm:
        parse_decision_units(_task(mis))
    assert tm.value.code == "DECISION_UNIT_TASK_MISMATCH"

    perm_u = {**_unit(), "permission_requirements": ["spec_approval"]}
    assert parse_decision_units(_task(perm_u))[0]["permission_requirements"] == ["spec_approval"]
    with pytest.raises(PolicyError) as pe:
        parse_decision_units(_task(perm_u), declared_permissions=frozenset())
    assert pe.value.code == "DECISION_UNIT_PERMISSION_UNDECLARED"


@pytest.mark.parametrize("acts", [[], ["deploy"], ["production_data_delete", "deploy"]])
def test_parse_decision_units_accepts_optional_controlled_actions(acts: list[str]) -> None:
    assert (
        parse_decision_units(_task({**_unit(), "controlled_actions": acts}))[0][
            "controlled_actions"
        ]
        == acts
    )


@pytest.mark.parametrize("acts", [["deploy", "deploy"], ["unknown"], "deploy"])
def test_parse_decision_units_rejects_invalid_controlled_actions(acts: object) -> None:
    with pytest.raises(PolicyError) as err:
        parse_decision_units(_task({**_unit(), "controlled_actions": acts}))
    assert err.value.code == "DECISION_UNIT_SCHEMA_INVALID"
