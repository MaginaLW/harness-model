"""Small deterministic predicate evaluator for Policy conditions."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from numbers import Real
from typing import cast

from aiflow.errors import ContractError, PolicyError
from aiflow.scope import normalize_repository_path

SUPPORTED_OPERATORS = frozenset(
    (
        "equals not_equals in contains_any contains_all exists is_empty "
        "greater_than_or_equal overlaps_paths"
    ).split()
)
MISSING_STRATEGIES = frozenset({"error", "match", "no_match"})
_PATH = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*$")
_MISSING = object()


@dataclass(frozen=True)
class PredicateResult:
    """The non-sensitive, stable outcome of one Policy condition."""

    matched: bool
    explanation: str


def _need(cond: bool, msg: str, code: str, **details: object) -> None:
    if not cond:
        raise PolicyError(msg, code=code, details=details)


def _req_seq(value: object, *, operator: str) -> Sequence[object]:
    _need(
        isinstance(value, Sequence) and not isinstance(value, (str, bytes)),
        "Predicate requires a list value",
        "PREDICATE_TYPE_INVALID",
        operator=operator,
    )
    assert isinstance(value, Sequence)
    return value


def _literal_prefix(pattern: object, *, operator: str) -> tuple[str, ...]:
    _need(
        isinstance(pattern, str),
        "Predicate requires path strings",
        "PREDICATE_TYPE_INVALID",
        operator=operator,
    )
    assert isinstance(pattern, str)
    try:
        norm = normalize_repository_path(pattern)
    except ContractError as error:
        raise PolicyError(
            "Predicate path is invalid",
            code="PREDICATE_TYPE_INVALID",
            details={"operator": operator},
        ) from error
    prefix: list[str] = []
    for seg in norm.casefold().split("/"):
        if any(c in seg for c in "*?["):
            break
        prefix.append(seg)
    return tuple(prefix)


def _paths_overlap(actual: object, expected: object, *, operator: str) -> bool:
    act = [_literal_prefix(i, operator=operator) for i in _req_seq(actual, operator=operator)]
    exp = [_literal_prefix(i, operator=operator) for i in _req_seq(expected, operator=operator)]
    return not act or any(
        left[: len(right)] == right or right[: len(left)] == left for left in act for right in exp
    )


def evaluate_predicate(
    condition: Mapping[str, object], facts: Mapping[str, object]
) -> PredicateResult:
    """Evaluate a fixed predicate vocabulary without exposing supplied values."""
    unknown = sorted(
        str(k) for k in condition if k not in {"field", "operator", "value", "missing"}
    )
    _need(not unknown, "Predicate has unknown fields", "PREDICATE_INVALID", fields=unknown)
    field, op = condition.get("field"), condition.get("operator")
    _need(
        isinstance(field, str) and _PATH.fullmatch(field) is not None,
        "Predicate field path is invalid",
        "PREDICATE_PATH_INVALID",
    )
    assert isinstance(field, str)
    _need(
        isinstance(op, str) and op in SUPPORTED_OPERATORS,
        "Predicate operator is not supported",
        "PREDICATE_OPERATOR_UNKNOWN",
    )
    assert isinstance(op, str)
    _need(
        op in {"exists", "is_empty"} or "value" in condition,
        "Predicate value is required",
        "PREDICATE_VALUE_MISSING",
        operator=op,
    )
    missing = condition.get("missing", "no_match")
    _need(
        isinstance(missing, str) and missing in MISSING_STRATEGIES,
        "Predicate missing strategy is invalid",
        "PREDICATE_MISSING_INVALID",
    )
    expected = condition.get("value")
    actual: object = facts
    for part in field.split("."):
        if not isinstance(actual, Mapping) or part not in actual:
            actual = _MISSING
            break
        actual = actual[part]
    if actual is _MISSING:
        _need(
            missing != "error",
            "Required predicate field is missing",
            "PREDICATE_FIELD_MISSING",
            field=field,
        )
        return PredicateResult(
            matched=missing == "match", explanation=f"{field}: missing ({missing})"
        )
    if op == "equals":
        matched = actual == expected
    elif op == "not_equals":
        matched = actual != expected
    elif op == "in":
        matched = actual in _req_seq(expected, operator=op)
    elif op in {"contains_any", "contains_all"}:
        vals, exp_vals = _req_seq(actual, operator=op), _req_seq(expected, operator=op)
        matched = (
            any(v in vals for v in exp_vals)
            if op == "contains_any"
            else all(v in vals for v in exp_vals)
        )
    elif op == "exists":
        matched = True
    elif op == "is_empty":
        _need(
            isinstance(actual, (str, bytes, Sequence, Mapping)),
            "Predicate requires a collection value",
            "PREDICATE_TYPE_INVALID",
            operator=op,
        )
        assert isinstance(actual, (str, bytes, Sequence, Mapping))
        matched = len(actual) == 0
    elif op == "overlaps_paths":
        matched = _paths_overlap(actual, expected, operator=op)
    else:
        num_ok = (
            isinstance(actual, Real)
            and not isinstance(actual, bool)
            and isinstance(expected, Real)
            and not isinstance(expected, bool)
        )
        _need(num_ok, "Predicate requires numeric values", "PREDICATE_TYPE_INVALID", operator=op)
        matched = cast(Real, actual) >= cast(Real, expected)
    return PredicateResult(matched=matched, explanation=f"{field}: {op} -> {str(matched).lower()}")
