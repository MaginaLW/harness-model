"""Deterministic Policy routing for decision units and whole tasks."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from aiflow.errors import PolicyError
from aiflow.policy import PolicyBundle
from aiflow.predicates import evaluate_predicate

ROUTE_ORDER = ("AUTO", "ASK", "REVIEW", "BLOCK")
_ROUTES = frozenset(ROUTE_ORDER)
_AUTO_GUARDS = frozenset(
    {
        ("scope.clear", "equals", True, "error"),
        ("impact.level", "equals", "low", "error"),
        ("reversibility", "in", ("conditionally_reversible", "reversible"), "error"),
        ("verification.automatic", "equals", True, "error"),
        ("external_side_effects", "is_empty", None, "error"),
    }
)


@dataclass(frozen=True)
class RuleHit:
    """An auditable match which deliberately excludes input values."""

    rule_id: str
    priority: int
    route: str
    explanation: str
    predicate_explanations: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "rule_id": self.rule_id,
            "priority": self.priority,
            "route": self.route,
            "explanation": self.explanation,
            "predicate_explanations": list(self.predicate_explanations),
        }


@dataclass(frozen=True)
class RouteDecision:
    """The complete deterministic route decision for one decision unit."""

    decision_unit_id: str
    effective_route: str
    matched_rules: tuple[RuleHit, ...]
    explanations: tuple[str, ...]

    @property
    def route(self) -> str:
        return self.effective_route

    @property
    def matched_rule_ids(self) -> tuple[str, ...]:
        return tuple(hit.rule_id for hit in self.matched_rules)

    def to_dict(self) -> dict[str, object]:
        return {
            "decision_unit_id": self.decision_unit_id,
            "route": self.effective_route,
            "matched_rules": [h.to_dict() for h in self.matched_rules],
            "explanations": list(self.explanations),
        }


@dataclass(frozen=True)
class TaskRouteDecision:
    """A task summary that never rewrites individual unit decisions."""

    effective_route: str
    unit_decisions: tuple[RouteDecision, ...]

    @property
    def route(self) -> str:
        return self.effective_route

    def to_dict(self) -> dict[str, object]:
        return {
            "effective_route": self.effective_route,
            "unit_decisions": [d.to_dict() for d in self.unit_decisions],
        }


def _block(uid: str, rule_id: str, exp: str) -> RouteDecision:
    return RouteDecision(uid, "BLOCK", (RuleHit(rule_id, -1, "BLOCK", exp, ()),), (exp,))


def _need(cond: bool, msg: str, code: str) -> None:
    if not cond:
        raise PolicyError(msg, code=code)


def _guard_key(cond: Mapping[str, object]) -> tuple[str, str, object, object]:
    field, op, val = cond.get("field"), cond.get("operator"), cond.get("value")
    if op == "in" and isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
        val = tuple(sorted(str(i) for i in val))
    if op == "is_empty":
        val = None
    _need(
        isinstance(field, str) and isinstance(op, str),
        "Routing rule is malformed",
        "ROUTING_CONFIGURATION_INVALID",
    )
    return str(field), str(op), val, cond.get("missing")


def _validate_configuration(
    bundle: PolicyBundle,
) -> tuple[list[Mapping[str, object]], Mapping[str, object]]:
    try:
        hard, routing = bundle.documents["hard-rules.yaml"], bundle.documents["routing.yaml"]
    except KeyError as error:
        raise PolicyError(
            "Required routing Policy is missing", code="ROUTING_CONFIGURATION_INVALID"
        ) from error
    rules: list[Mapping[str, object]] = []
    for doc in (hard, routing):
        rs = doc.get("rules")
        _need(
            isinstance(rs, list) and all(isinstance(r, Mapping) for r in rs),
            "Routing rules are invalid",
            "ROUTING_CONFIGURATION_INVALID",
        )
        assert isinstance(rs, list)
        rules.extend(rs)
    priorities: dict[int, set[str]] = defaultdict(set)
    for r in rules:
        rid, route, prio, exp, match, conds = (
            r.get("id"),
            r.get("route"),
            r.get("priority"),
            r.get("explanation"),
            r.get("match"),
            r.get("conditions"),
        )
        ok = (
            isinstance(rid, str)
            and bool(rid)
            and isinstance(route, str)
            and route in _ROUTES
            and isinstance(prio, int)
            and not isinstance(prio, bool)
            and isinstance(conds, list)
            and all(isinstance(c, Mapping) for c in conds)
            and isinstance(exp, str)
            and bool(exp.strip())
            and match in {"all", "any"}
        )
        _need(ok, "Routing rule is malformed", "ROUTING_CONFIGURATION_INVALID")
        assert isinstance(prio, int) and isinstance(route, str) and isinstance(conds, list)
        priorities[prio].add(route)
        if route == "BLOCK":
            rec = r.get("recovery_conditions")
            _need(
                isinstance(rec, list)
                and bool(rec)
                and all(isinstance(i, str) and bool(i.strip()) for i in rec),
                "BLOCK rules require recovery conditions",
                "ROUTING_BLOCK_RECOVERY_MISSING",
            )
        if route == "AUTO":
            _need(
                _AUTO_GUARDS.issubset({_guard_key(c) for c in conds}),
                "AUTO rule lacks complete guards",
                "ROUTING_AUTO_GUARDS_INCOMPLETE",
            )
    _need(
        not any(len(rs) > 1 for rs in priorities.values()),
        "Same-priority routes conflict",
        "ROUTING_PRIORITY_CONFLICT",
    )
    default = routing.get("default_route")
    def_ok = (
        isinstance(default, Mapping)
        and default.get("id") == "ROUTE-DEFAULT-REVIEW"
        and default.get("route") == "REVIEW"
        and isinstance(default.get("explanation"), str)
        and bool(default["explanation"].strip())
    )
    _need(def_ok, "Default REVIEW route is invalid", "ROUTING_DEFAULT_INVALID")
    assert isinstance(default, Mapping)
    return rules, default


def route_decision_unit(unit: Mapping[str, object], bundle: PolicyBundle) -> RouteDecision:
    """Route one unit, turning malformed Policy or incomplete facts into BLOCK."""
    uid = unit.get("decision_unit_id")
    if not isinstance(uid, str) or not uid:
        return _block(
            "unknown", "ROUTING-DECISION-UNIT-INVALID", "Decision unit ID is required for routing."
        )
    try:
        rules, default = _validate_configuration(bundle)
        hits: list[RuleHit] = []
        for r in sorted(
            rules,
            key=lambda x: (
                -(p if isinstance(p := x.get("priority"), int) else -1),
                str(x.get("id", "")),
            ),
        ):
            conds = r["conditions"]
            _need(
                isinstance(conds, list),
                "Routing rule is malformed",
                "ROUTING_CONFIGURATION_INVALID",
            )
            assert isinstance(conds, list)
            res = tuple(evaluate_predicate(c, unit) for c in conds if isinstance(c, Mapping))
            match = r.get("match")
            _need(
                match in {"all", "any"},
                "Routing rule match mode is invalid",
                "ROUTING_CONFIGURATION_INVALID",
            )
            if all(x.matched for x in res) if match == "all" else any(x.matched for x in res):
                prio = r["priority"] if isinstance(r["priority"], int) else -1
                hits.append(
                    RuleHit(
                        str(r["id"]),
                        prio,
                        str(r["route"]),
                        str(r["explanation"]),
                        tuple(x.explanation for x in res),
                    )
                )
    except PolicyError as error:
        return _block(uid, f"ROUTING-{error.code}", f"Routing blocked: {error.code}.")
    hits.sort(key=lambda h: (-h.priority, h.rule_id))
    if not hits:
        dp = default.get("priority")
        dh = RuleHit(
            str(default["id"]),
            dp if isinstance(dp, int) else 0,
            "REVIEW",
            str(default["explanation"]),
            (),
        )
        return RouteDecision(uid, "REVIEW", (dh,), (dh.explanation,))
    return RouteDecision(
        uid,
        max((h.route for h in hits), key=ROUTE_ORDER.index),
        tuple(hits),
        tuple(h.explanation for h in hits),
    )


def entry_requires_ask(entry: Mapping[str, object]) -> bool:
    """Read the ASK obligation from a validated classification entry."""
    if entry.get("route") == "ASK":
        return True
    rules = entry.get("matched_rules")
    return isinstance(rules, list) and any(
        isinstance(r, Mapping) and r.get("route") == "ASK" for r in rules
    )


def summarize_task_routes(
    units: Sequence[Mapping[str, object]], bundle: PolicyBundle
) -> TaskRouteDecision:
    """Route units independently and aggregate only unfinished work."""
    decisions = tuple(route_decision_unit(u, bundle) for u in units)
    unfinished = [
        d
        for u, d in zip(units, decisions, strict=True)
        if not (
            u.get("completed") is True
            or str(u.get("status", u.get("state", ""))).upper() == "COMPLETED"
        )
    ]
    return TaskRouteDecision(
        max((d.effective_route for d in unfinished), key=ROUTE_ORDER.index)
        if unfinished
        else "completed",
        decisions,
    )


def route_task(task: Mapping[str, object], bundle: PolicyBundle) -> TaskRouteDecision:
    """Route a task record containing decision units."""
    units = task.get("decision_units")
    if not isinstance(units, list) or not all(isinstance(u, Mapping) for u in units):
        return TaskRouteDecision(
            "BLOCK",
            (_block("unknown", "ROUTING-DECISION-UNITS-INVALID", "Decision units are required."),),
        )
    return summarize_task_routes(units, bundle)


evaluate_route = route_decision_unit
aggregate_routes = summarize_task_routes
