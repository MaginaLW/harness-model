"""Parsing and validation for independently classifiable decision units."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from copy import deepcopy
from typing import Any

from aiflow.contracts import require_valid_contract, validate_contract
from aiflow.errors import ContractError, PolicyError
from aiflow.storage import canonical_sha256

KNOWN_REVERSIBILITY = frozenset({"reversible", "conditionally_reversible", "irreversible"})
DECLARED_PERMISSION_REQUIREMENTS = frozenset({"spec_approval", "code_approval", "action_approval"})
RISK_FACT_FIELDS = frozenset(
    "scope impact protections verification impact_categories controlled_actions "
    "business_direction_count change_characteristics verification_requirements "
    "reversibility external_side_effects permission_requirements".split()
)


def _need(cond: bool, msg: str, code: str, **details: object) -> None:
    if not cond:
        raise PolicyError(msg, code=code, details=details)


def parse_decision_units(
    task: Mapping[str, object],
    *,
    declared_permissions: Collection[str] = DECLARED_PERMISSION_REQUIREMENTS,
) -> tuple[dict[str, Any], ...]:
    """Return task decision units in stable ID order after strict validation."""
    units = task.get("decision_units")
    _need(
        isinstance(units, Sequence) and not isinstance(units, (str, bytes)),
        "Task decision units must be a list",
        "DECISION_UNITS_INVALID",
    )
    assert isinstance(units, Sequence)
    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    task_id = task.get("task_id")
    for idx, raw in enumerate(units):
        _need(
            isinstance(raw, Mapping),
            "Decision unit must be an object",
            "DECISION_UNIT_INVALID",
            index=idx,
        )
        assert isinstance(raw, Mapping)
        unit = dict(raw)
        errors = validate_contract("decision-unit", unit)
        _need(
            not errors,
            "Decision unit does not satisfy its Schema",
            "DECISION_UNIT_SCHEMA_INVALID",
            index=idx,
            errors=errors,
        )
        uid = unit["decision_unit_id"]
        _need(
            isinstance(uid, str),
            "Decision unit ID must be a string",
            "DECISION_UNIT_INVALID",
            index=idx,
        )
        assert isinstance(uid, str)
        _need(
            uid not in seen,
            "Decision unit IDs must be unique",
            "DECISION_UNIT_ID_DUPLICATE",
            id=uid,
        )
        seen.add(uid)
        _need(
            unit.get("task_id") == task_id,
            "Decision unit task ID must match its task",
            "DECISION_UNIT_TASK_MISMATCH",
            id=uid,
        )
        impact = unit.get("impact_scope")
        _need(
            isinstance(impact, list) and any(isinstance(i, str) and i.strip() for i in impact),
            "Decision unit impact scope must not be empty",
            "DECISION_UNIT_IMPACT_EMPTY",
            id=uid,
        )
        _need(
            unit.get("reversibility") in KNOWN_REVERSIBILITY,
            "Decision unit reversibility is not recognized",
            "DECISION_UNIT_REVERSIBILITY_UNKNOWN",
            id=uid,
        )
        reqs = unit.get("permission_requirements")
        _need(
            isinstance(reqs, list),
            "Decision unit permissions must be a list",
            "DECISION_UNIT_INVALID",
            id=uid,
        )
        assert isinstance(reqs, list)
        unknown = sorted(r for r in reqs if not isinstance(r, str) or r not in declared_permissions)
        _need(
            not unknown,
            "Decision unit references an undeclared permission",
            "DECISION_UNIT_PERMISSION_UNDECLARED",
            id=uid,
            permissions=unknown,
        )
        parsed.append(deepcopy(unit))
    return tuple(sorted(parsed, key=lambda u: str(u["decision_unit_id"])))


def classification_input_digest(
    task: Mapping[str, object], units: Sequence[Mapping[str, object]]
) -> str:
    """Hash only stable task and decision facts used to classify a task."""
    return canonical_sha256(
        {
            "task_id": task.get("task_id"),
            "goal": task.get("goal"),
            "allowed_scope": task.get("allowed_scope"),
            "forbidden_actions": task.get("forbidden_actions"),
            "base_commit": task.get("base_commit"),
            "subject_commit": task.get("subject_commit"),
            "decision_units": units,
        }
    )


def risk_facts(unit: Mapping[str, object]) -> dict[str, Any]:
    """Project only present explicit risk fields, without inferring missing facts."""
    return {k: deepcopy(unit[k]) for k in sorted(RISK_FACT_FIELDS) if k in unit}


def apply_risk_facts(
    task: Mapping[str, object], decision_unit_id: str, facts: Mapping[str, object]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Replace supplied top-level facts of one existing, fully validated unit."""
    if not facts or set(facts) - RISK_FACT_FIELDS:
        raise ContractError(
            "Risk facts must contain only supported explicit risk fields",
            code="FACTS_FIELDS_INVALID",
        )
    require_valid_contract("task", task)
    if not any(u["decision_unit_id"] == decision_unit_id for u in parse_decision_units(task)):
        raise ContractError("Decision unit does not exist", code="FACTS_UNIT_NOT_FOUND")
    updated: dict[str, Any] = deepcopy(dict(task))
    unit = next(u for u in updated["decision_units"] if u["decision_unit_id"] == decision_unit_id)
    before = risk_facts(unit)
    unit.update(deepcopy(dict(facts)))
    parse_decision_units(updated)
    require_valid_contract("task", updated)
    return updated, before, risk_facts(unit)
