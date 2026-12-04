from __future__ import annotations

from pathlib import Path

import pytest

from aiflow.errors import ContractError
from tests._support import run_git
from tests.e2e.scenario_runner import (
    ScenarioDefinition,
    ScenarioOperation,
    prepare_scenario_repository,
    run_scenario,
)

ROOT = Path(__file__).resolve().parents[2]


def _status(root: Path) -> str:
    return run_git(root, "status", "--porcelain=v1", "-uall")


def _defn() -> ScenarioDefinition:
    return ScenarioDefinition(
        "auto-doc-edit",
        (
            ScenarioOperation(
                ("start", "--objective", "Run isolated scenario", "--allow", "docs/example.md"),
                None,
                (),
                "NEW",
            ),
            ScenarioOperation(("status", "{task_id}", "--format", "json"), None, (), "NEW"),
        ),
    )


def test_scenario_runner_isolation_errors_and_determinism(tmp_path: Path) -> None:
    before = _status(ROOT)
    r1 = prepare_scenario_repository(ROOT, tmp_path / "r1", "auto-doc-edit")
    r2 = prepare_scenario_repository(ROOT, tmp_path / "r2", "auto-doc-edit")
    for p in (r1, r2):
        assert (
            len(p.initial_commit) == 40
            and (p.root / "scenario/input.yaml").is_file()
            and (p.root / ".ai/policy/routing.yaml").is_file()
        )
        assert (
            (p.root / ".ai/templates/task.yaml").is_file()
            and not (p.root / ".ai/tasks").exists()
            and _status(p.root) == ""
        )
    assert _status(ROOT) == before

    with pytest.raises(ContractError, match="input is missing"):
        prepare_scenario_repository(ROOT, tmp_path / "missing", "not-a-scenario")
    ex = tmp_path / "existing"
    ex.mkdir()
    with pytest.raises(ContractError, match="already exists"):
        prepare_scenario_repository(ROOT, ex, "auto-doc-edit")

    res1, res2 = run_scenario(r1, _defn()), run_scenario(r2, _defn())
    assert res1.materialized_state == res1.replayed_state == "NEW" and res1.event_states == ("NEW",)
    assert (
        [c.exit_code for c in res1.commands] == [0, 0]
        and res1.classification is None
        and res1.approvals == ()
        and res1.evidence is None
    )
    assert res1.semantic_view() == res2.semantic_view()

    r3 = prepare_scenario_repository(ROOT, tmp_path / "dirty", "auto-doc-edit")
    (r3.root / "outside.txt").write_text("unexpected\n", encoding="utf-8")
    with pytest.raises(ContractError, match="must start clean"):
        run_scenario(r3, _defn())
