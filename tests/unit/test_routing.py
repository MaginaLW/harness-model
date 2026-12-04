from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from aiflow.policy import PolicyBundle, load_policy_bundle
from aiflow.routing import entry_requires_ask, route_decision_unit, route_task

ROOT = Path(__file__).parents[2]


def _bundle() -> PolicyBundle:
    return load_policy_bundle(ROOT)


def _unit(identifier: str, facts: dict[str, object], **extra: object) -> dict[str, object]:
    return {"decision_unit_id": identifier, "impact_scope": ["docs/example.md"], **facts, **extra}


def _facts(
    *,
    automatic: bool = True,
    clear: bool = True,
    impact: str = "low",
    directions: int = 1,
    **extra: object,
) -> dict[str, object]:
    return {
        "external_side_effects": [],
        "reversibility": "reversible",
        "protections": {"verified_backup": True, "dry_run": False},
        "verification": {"tools_missing": False, "automatic": automatic},
        "scope": {"clear": clear},
        "impact": {"level": impact},
        "planned_actions": ["change"],
        "controlled_actions": [],
        "impact_categories": [],
        "business_direction_count": directions,
        **extra,
    }


def _alter(bundle: PolicyBundle, mutate: Any) -> PolicyBundle:
    docs = deepcopy(bundle.documents)
    mutate(docs)
    return PolicyBundle(docs, bundle.policy_version, bundle.sha256)


def test_decision_table_routes_every_policy_rule() -> None:
    table = json.loads((ROOT / "tests/fixtures/routing/decision-table.json").read_text("utf-8"))
    for idx, case in enumerate(table["unit_cases"]):
        dec = route_decision_unit(_unit(f"DU-{idx:03}", case["facts"]), _bundle())
        assert dec.route == case["expected_route"], case["id"]
        assert table["expected_rule_ids"][case["id"]] in dec.matched_rule_ids, case["id"]

    for case in table["configuration_cases"]:

        def conflict(docs: dict[str, Any]) -> None:
            for tag, r in (("", case["routes"][0]), ("SECOND-", case["routes"][1])):
                rule = deepcopy(docs["routing.yaml"]["rules"][1])
                rule["id"], rule["priority"], rule["route"] = (
                    f"ROUTE-CONFLICT-{tag}{case['id']}",
                    case["priority"],
                    r,
                )
                if r == "BLOCK":
                    rule["recovery_conditions"] = ["Recover before retrying."]
                docs["routing.yaml"]["rules"].append(rule)

        dec = route_decision_unit(_unit("DU-001", {}), _alter(_bundle(), conflict))
        assert (
            dec.route == case["expected_route"]
            and "ROUTING_PRIORITY_CONFLICT" in dec.matched_rule_ids[0]
        )

    auto = _unit("DU-001", _facts())
    ask = _unit("DU-002", _facts(automatic=False, clear=False, impact="medium", directions=2))
    block = _unit("DU-003", _facts(external_side_effects=["credential_export"]))
    cases = {
        "multi-unit-highest-unfinished": [auto, ask],
        "completed-unit-excluded": [{**block, "completed": True}, ask],
        "all-completed": [{**auto, "status": "COMPLETED"}, {**ask, "completed": True}],
    }
    for case in table["task_cases"]:
        res = route_task({"decision_units": cases[case["id"]]}, _bundle())
        assert res.route == case["expected_route"], case["id"]
        if case["id"] == "completed-unit-excluded":
            assert res.unit_decisions[0].route == "BLOCK"


def test_safety_ordering_predicates_and_ask_obligations() -> None:
    dec = route_decision_unit(
        _unit(
            "DU-001",
            _facts(
                automatic=False,
                clear=False,
                impact="medium",
                directions=2,
                external_side_effects=["credential_export"],
                planned_actions=["deploy"],
                impact_categories=["ci"],
            ),
        ),
        _bundle(),
    )
    assert dec.route == "BLOCK"
    assert [h.priority for h in dec.matched_rules] == sorted(
        (h.priority for h in dec.matched_rules), reverse=True
    )
    assert {
        "HARD-BLOCK-EXTERNAL-SENSITIVE",
        "HARD-REVIEW-DEPLOYMENT",
        "ROUTE-ASK-MULTIPLE-DIRECTIONS",
    } <= set(dec.matched_rule_ids)

    pred = route_decision_unit(_unit("DU-001", {}), _bundle())
    assert pred.route == "BLOCK" and "PREDICATE_FIELD_MISSING" in pred.matched_rule_ids[0]

    co = route_decision_unit(
        _unit(
            "DU-001",
            _facts(
                automatic=False,
                clear=False,
                impact="medium",
                directions=2,
                impact_categories=["ci"],
            ),
        ),
        _bundle(),
    ).to_dict()
    assert (
        co["route"] == "REVIEW"
        and {r["rule_id"] for r in co["matched_rules"]}
        == {"HARD-REVIEW-CI-CD", "ROUTE-ASK-MULTIPLE-DIRECTIONS"}
        and entry_requires_ask(co)
    )
    no_ask = route_decision_unit(
        _unit(
            "DU-001",
            _facts(automatic=False, clear=False, impact="medium", impact_categories=["ci"]),
        ),
        _bundle(),
    ).to_dict()
    assert no_ask["route"] == "REVIEW" and not entry_requires_ask(no_ask)
    blk = route_decision_unit(
        _unit(
            "DU-001",
            _facts(
                automatic=False,
                clear=False,
                impact="medium",
                directions=2,
                external_side_effects=["credential_export"],
            ),
        ),
        _bundle(),
    ).to_dict()
    assert blk["route"] == "BLOCK" and entry_requires_ask(blk)
    assert entry_requires_ask({"route": "ASK", "matched_rules": "bad"}) and not entry_requires_ask(
        {"route": "REVIEW", "matched_rules": "bad"}
    )
    assert entry_requires_ask({"route": "REVIEW", "matched_rules": ["bad", {"route": "ASK"}]})


@pytest.mark.parametrize(
    "mutation",
    [
        lambda d: d["routing.yaml"]["rules"].append(
            {**d["routing.yaml"]["rules"][0], "id": "ROUTE-CONFLICT", "route": "AUTO"}
        ),
        lambda d: d["hard-rules.yaml"]["rules"][0].pop("recovery_conditions"),
        lambda d: d["routing.yaml"]["rules"][1]["conditions"].pop(),
    ],
)
def test_configuration_errors_are_explainable_blocks(mutation: Any) -> None:
    dec = route_decision_unit(_unit("DU-001", {}), _alter(_bundle(), mutation))
    assert dec.route == "BLOCK" and dec.matched_rule_ids[0].startswith("ROUTING-")


@pytest.mark.parametrize(
    ("action", "rule_id"),
    [
        ("production_data_delete", "HARD-REVIEW-PRODUCTION-DATA-DELETE"),
        ("deploy", "HARD-REVIEW-DEPLOYMENT"),
    ],
)
@pytest.mark.parametrize("field", ["controlled_actions", "planned_actions"])
def test_explicit_and_legacy_action_risks_remain_review(
    action: str, rule_id: str, field: str
) -> None:
    dec = route_decision_unit(_unit("DU-001", _facts(**{field: [action]})), _bundle())
    assert dec.route == "REVIEW" and rule_id in dec.matched_rule_ids


def test_action_risk_multi_unit_incomplete_and_category_routing() -> None:
    multi = route_decision_unit(
        _unit("DU-001", _facts(controlled_actions=["deploy", "production_data_delete"])), _bundle()
    )
    assert multi.route == "REVIEW" and {
        "HARD-REVIEW-DEPLOYMENT",
        "HARD-REVIEW-PRODUCTION-DATA-DELETE",
    } <= set(multi.matched_rule_ids)

    for fld in ("impact_categories", "controlled_actions"):
        f = _facts()
        del f[fld]
        d = route_decision_unit(_unit("DU-001", f), _bundle())
        assert d.route == "BLOCK" and d.matched_rule_ids == ("ROUTING-PREDICATE_FIELD_MISSING",)

    for cat in ("secrets", "authentication", "ci", "cd"):
        assert (
            route_decision_unit(_unit("DU-001", _facts(impact_categories=[cat])), _bundle()).route
            == "REVIEW"
        )

    prose = route_decision_unit(
        _unit("DU-001", _facts(planned_actions=["describe deploy production in a document"])),
        _bundle(),
    )
    assert prose.route == "AUTO" and not any(
        r.startswith("HARD-REVIEW-") for r in prose.matched_rule_ids
    )

    res = route_task(
        {
            "decision_units": [
                _unit("DU-001", _facts()),
                _unit("DU-002", _facts(controlled_actions=["deploy"])),
            ]
        },
        _bundle(),
    )
    assert res.route == "REVIEW" and [u.route for u in res.unit_decisions] == ["AUTO", "REVIEW"]


@pytest.mark.parametrize(
    ("impact_scope", "expected"),
    [
        (["src/aiflow/storage.py"], "REVIEW"),
        (["**"], "REVIEW"),
        (["src/**"], "REVIEW"),
        (["[s]rc/**"], "REVIEW"),
        (["SRC/AIFLOW/x.py"], "REVIEW"),
        (["s?c/aiflow/x.py"], "REVIEW"),
        ([r"src\aiflow\x.py"], "REVIEW"),
        (["docs/s?c/x.md"], "AUTO"),
        ([".github/workflows/ci.yml"], "REVIEW"),
        (["AGENTS.md"], "REVIEW"),
        (["docs/**", "tests/**"], "AUTO"),
        (["docs/operations/x.md"], "AUTO"),
    ],
)
def test_governance_surface_floor_ignores_low_impact(
    impact_scope: list[str], expected: str
) -> None:
    dec = route_decision_unit(_unit("DU-001", _facts(), impact_scope=impact_scope), _bundle())
    assert dec.route == expected and ("HARD-REVIEW-GOVERNANCE-SURFACE" in dec.matched_rule_ids) is (
        expected == "REVIEW"
    )


def test_missing_empty_or_invalid_impact_scope_routing() -> None:
    f = _facts()
    assert route_decision_unit({"decision_unit_id": "DU-001", **f}, _bundle()).route == "REVIEW"
    assert route_decision_unit(_unit("DU-002", f, impact_scope=[]), _bundle()).route == "REVIEW"
    for bad in (["../outside"], ["/abs/path"], ["a/./b"], [7]):
        assert route_decision_unit(_unit("DU-001", f, impact_scope=bad), _bundle()).route == "BLOCK"
