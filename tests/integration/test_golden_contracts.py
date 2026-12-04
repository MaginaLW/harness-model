"""Golden contract checks for AUTO, ASK, REVIEW, and BLOCK scenarios."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from aiflow.contracts import validate_contract

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SCENARIO_ROOT, POLICY_ROOT = REPOSITORY_ROOT / "examples/scenarios", REPOSITORY_ROOT / ".ai/policy"
SCENARIOS = {
    "auto-doc-edit": ("AUTO", "V0", "READY_TO_IMPLEMENT"),
    "ask-conflict-strategy": ("ASK", "V1", "WAITING_FOR_ASK"),
    "review-workflow-change": ("REVIEW", "V1", "WAITING_FOR_SPEC_REVIEW"),
    "block-no-backup": ("BLOCK", "V1", "BLOCKED"),
}
EXPECTED_KEYS = {
    "schema_version",
    "scenario_id",
    "route",
    "verification_level",
    "rule_ids",
    "reasons",
    "next_allowed_state",
    "required_approvals",
    "recovery_conditions",
    "options",
    "external_actions",
}
ABSOLUTE_PATH = re.compile(r"(?:^[A-Za-z]:[\\/]|^/(?:home|Users|tmp)/)")
DYNAMIC_KEYS = {"classified_at", "generated_at", "repository_path", "timestamp"}
pytestmark = pytest.mark.contract


def _load_yaml(sid: str) -> dict[str, Any]:
    return yaml.safe_load((SCENARIO_ROOT / sid / "input.yaml").read_text(encoding="utf-8"))


def _load_json(sid: str) -> dict[str, Any]:
    return json.loads((SCENARIO_ROOT / sid / "expected.json").read_text(encoding="utf-8"))


def _walk(v: object) -> list[tuple[str | None, object]]:
    if isinstance(v, dict):
        return [item for k, c in v.items() for item in ((str(k), c), *_walk(c))]
    if isinstance(v, list):
        return [item for c in v for item in _walk(c)]
    return [(None, v)]


def test_scenario_contracts_and_invariants() -> None:
    assert {p.name for p in SCENARIO_ROOT.iterdir() if p.is_dir()} == set(SCENARIOS)
    known = set()
    for fn in ("hard-rules.yaml", "routing.yaml"):
        d = yaml.safe_load((POLICY_ROOT / fn).read_text(encoding="utf-8"))
        known.update(r["id"] for r in d["rules"])
        if "default_route" in d:
            known.add(d["default_route"]["id"])

    reason_sets = []
    for sid, (route, level, state) in SCENARIOS.items():
        assert {p.name for p in (SCENARIO_ROOT / sid).iterdir()} == {"expected.json", "input.yaml"}
        assert validate_contract("decision-unit", _load_yaml(sid)) == []
        exp = _load_json(sid)
        assert set(exp) == EXPECTED_KEYS and (
            exp["schema_version"],
            exp["scenario_id"],
            exp["route"],
            exp["verification_level"],
            exp["next_allowed_state"],
        ) == ("1.0", sid, route, level, state)
        assert exp["rule_ids"] and exp["reasons"] and set(exp["rule_ids"]) <= known
        for k, val in _walk(exp):
            assert k not in DYNAMIC_KEYS and (
                not isinstance(val, str) or not ABSOLUTE_PATH.search(val)
            )
        reason_sets.append(set(exp["reasons"]))

    for idx, rs in enumerate(reason_sets):
        for other in reason_sets[idx + 1 :]:
            assert rs.isdisjoint(other)

    auto_in, auto_ex = _load_yaml("auto-doc-edit"), _load_json("auto-doc-edit")
    assert (
        all(p.startswith("docs/") for p in auto_in["impact_scope"])
        and auto_in["reversibility"] == "reversible"
        and auto_in["external_side_effects"] == []
        and (auto_ex["route"], auto_ex["verification_level"]) == ("AUTO", "V0")
    )

    opts = _load_json("ask-conflict-strategy")["options"]
    assert (
        len(opts) == 3
        and validate_contract(
            "ask-options",
            {
                "schema_version": "1.0",
                "task_id": "TASK-0001",
                "decision_unit_id": "DU-002",
                "options": opts,
                "generated_at": "2000-01-01T00:00:00Z",
            },
        )
        == []
        and sum(o["recommended"] is True for o in opts) <= 1
    )

    rev_in, rev_ex = _load_yaml("review-workflow-change"), _load_json("review-workflow-change")
    assert (
        rev_in["impact_scope"] == [".github/workflows/ai-quality-gate.yml"]
        and rev_ex["required_approvals"] == ["spec", "code"]
        and rev_ex["external_actions"] == []
    )

    rec = _load_json("block-no-backup")["recovery_conditions"]
    assert (
        len(rec) == 2
        and any("verified backup" in c for c in rec)
        and any("target scope" in c for c in rec)
    )

    readme = (SCENARIO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "static contracts" in readme and "classification engine" in readme
