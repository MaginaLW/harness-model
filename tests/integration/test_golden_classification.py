"""Runtime golden classifications and conservative routing metamorphic checks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiflow.classification_service import _stable_input, classify_task
from aiflow.cli import main
from aiflow.decision_units import parse_decision_units
from aiflow.policy import load_policy_bundle
from aiflow.status_service import summarize_task
from aiflow.storage import atomic_write_yaml, read_task_json, read_task_yaml, resolve_task_path
from aiflow.task_service import load_task_record, record_task_event
from tests.e2e.scenario_support import (
    TASK_ID,
    create_test_repo,
    scenario_expected,
    scenario_input,
    snap_tree,
    start_task_cli,
)


def _prepare(repo: Path, mp: pytest.MonkeyPatch, unit: dict[str, Any]) -> None:
    start_task_cli(
        repo, mp, objective="golden", allow=("docs/**", "src/**", ".github/**", "data/**")
    )
    tp = resolve_task_path(repo, TASK_ID, "task.yaml")
    task = read_task_yaml(repo, TASK_ID, "task.yaml", contract_name="task")
    assert isinstance(task, dict)
    task["decision_units"] = [unit]
    atomic_write_yaml(tp, task)


def _classify_fresh(
    directory: Path, mp: pytest.MonkeyPatch, unit: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    repo = create_test_repo(directory)
    _prepare(repo, mp, unit)
    cls = classify_task(repo, TASK_ID, actor="golden")
    return cls, str(load_task_record(repo, TASK_ID).task["current_state"])


@pytest.mark.parametrize(
    "sid", ("auto-doc-edit", "ask-conflict-strategy", "review-workflow-change", "block-no-backup")
)
def test_runtime_classification_matches_frozen_golden_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sid: str
) -> None:
    repo = create_test_repo(tmp_path / sid)
    unit, exp = scenario_input(sid), scenario_expected(sid)
    unit["decision_unit_id"] = unit.get("decision_unit_id", "DU-001")
    _prepare(repo, monkeypatch, unit)
    cls = classify_task(repo, TASK_ID, actor="golden")
    assert main(["classify", TASK_ID, "--actor", "golden-cli"]) == 0
    rec = load_task_record(repo, TASK_ID)
    assert (
        cls["effective_route"],
        cls["effective_verification_level"],
        rec.task["current_state"],
    ) == (exp["route"], exp["verification_level"], exp["next_allowed_state"])
    assert (
        len(cls["classifications"]) == 1
        and cls["classifications"][0]["decision_unit_id"] == unit["decision_unit_id"]
    )
    assert [r["rule_id"] for r in cls["classifications"][0]["matched_rules"]] == exp[
        "rule_ids"
    ] and cls["classifications"][0]["explanations"] == exp["reasons"]


def test_auto_facts_monotonic_and_controlled_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = scenario_input("auto-doc-edit")
    assert _classify_fresh(tmp_path / "b", monkeypatch, base)[0]["effective_route"] == "AUTO"
    for name, patch, routes, states in [
        ("ci", {"impact_categories": ["ci"]}, {"REVIEW"}, {"WAITING_FOR_SPEC_REVIEW"}),
        (
            "ext",
            {"external_side_effects": ["notification"]},
            {"REVIEW", "BLOCK"},
            {"WAITING_FOR_SPEC_REVIEW", "BLOCKED"},
        ),
        (
            "miss",
            {"verification": {"automatic": True, "tools_missing": True}},
            {"BLOCK"},
            {"BLOCKED"},
        ),
    ]:
        cls, st = _classify_fresh(tmp_path / name, monkeypatch, {**base, **patch})
        assert cls["effective_route"] in routes and st in states
    for idx, acts in enumerate(
        (["deploy"], ["production_data_delete"], ["deploy", "production_data_delete"])
    ):
        c, s = _classify_fresh(
            tmp_path / f"ctl_{idx}", monkeypatch, {**base, "controlled_actions": acts}
        )
        assert (c["effective_route"], s, c["effective_verification_level"]) == (
            "REVIEW",
            "WAITING_FOR_SPEC_REVIEW",
            scenario_expected("auto-doc-edit")["verification_level"],
        )


@pytest.mark.parametrize(
    ("field", "value"), [("controlled_actions", ["deploy"]), ("impact_categories", ["ci"])]
)
def test_risk_fact_changes_invalidate_without_status_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: list[str]
) -> None:
    repo = create_test_repo(tmp_path / "freshness")
    _prepare(repo, monkeypatch, scenario_input("auto-doc-edit"))
    initial = classify_task(repo, TASK_ID, actor="golden")
    assert summarize_task(repo, TASK_ID).classification == "fresh"
    task = load_task_record(repo, TASK_ID).task
    task["decision_units"][0][field] = value
    assert _stable_input(task, parse_decision_units(task)) != initial["classification_input_sha256"]
    atomic_write_yaml(resolve_task_path(repo, TASK_ID, "task.yaml"), task)
    d = repo / ".ai/tasks" / TASK_ID
    before = snap_tree(d)
    assert (
        summarize_task(repo, TASK_ID).classification == "stale"
        and main(["validate", TASK_ID]) == 0
        and snap_tree(d) == before
    )


def test_auto_restored_after_bound_authorized_block_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_test_repo(tmp_path / "restoration")
    _prepare(
        repo,
        monkeypatch,
        {
            **scenario_input("auto-doc-edit"),
            "verification": {"automatic": True, "tools_missing": True},
        },
    )
    initial = classify_task(repo, TASK_ID, actor="golden")
    assert initial["effective_route"] == "BLOCK"
    tp = resolve_task_path(repo, TASK_ID, "task.yaml")
    task = read_task_yaml(repo, TASK_ID, "task.yaml", contract_name="task")
    assert isinstance(task, dict)
    task["decision_units"] = [scenario_input("auto-doc-edit")]
    atomic_write_yaml(tp, task)
    record_task_event(
        repo,
        TASK_ID,
        event_type="resolution_recorded",
        actor="reviewer",
        payload={
            "reason": "restored",
            "evidence_refs": ["evidence-tools-restored"],
            "previous_classification_input_sha256": initial["classification_input_sha256"],
            "previous_policy_sha256": initial["policy_sha256"],
            "manual_authorization": True,
            "authorized_by": "reviewer",
            "authorized_classification_input_sha256": _stable_input(
                task, parse_decision_units(task)
            ),
            "authorized_policy_sha256": load_policy_bundle(repo).sha256,
        },
    )
    restored = classify_task(repo, TASK_ID, actor="golden")
    persisted = read_task_json(repo, TASK_ID, "classification.json", contract_name="classification")
    assert (
        isinstance(persisted, dict)
        and restored["effective_route"] == persisted["effective_route"] == "AUTO"
    )
    assert load_task_record(repo, TASK_ID).task["current_state"] == "READY_TO_IMPLEMENT"
