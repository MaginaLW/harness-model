"""Compact end-to-end replay coverage for the four Chapter 4 governance paths."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from test_answer_command import _prepare_repository
from test_approve_command import _evidence, _record_review, review_package
from test_approve_command import _prepare as prepare_review
from test_begin_close_commands import create_repository, make_ready, start

from aiflow.cli import main
from aiflow.storage import (
    atomic_write_json,
    atomic_write_yaml,
    read_task_json,
    read_task_yaml,
    resolve_task_path,
)
from aiflow.task_service import load_task_record, specification_is_current


def _auto_unit(task_id: str) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "task_id": task_id,
        "decision_unit_id": "DU-001",
        "goal": "bounded documentation edit",
        "inputs": [],
        "planned_actions": ["edit"],
        "controlled_actions": [],
        "impact_categories": [],
        "impact_scope": ["src/module.py"],
        "reversibility": "reversible",
        "verification_methods": ["pytest"],
        "external_side_effects": [],
        "permission_requirements": [],
        "scope": {"clear": True},
        "impact": {"level": "low"},
        "protections": {"verified_backup": True, "dry_run": True},
        "verification": {"automatic": True, "tools_missing": False},
        "change_characteristics": {
            "mechanical": True,
            "behavior_changed": False,
            "code_modified": False,
            "interaction_scope": "local",
            "regression_risk": False,
            "error_detectability": "high",
        },
    }


def test_auto_path_replays_classification_freeze_begin_then_scope_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "repository")
    (repo / "src").mkdir()
    (repo / "src" / "module.py").write_text("changed\n", encoding="utf-8")
    start(repo, monkeypatch)
    tp = resolve_task_path(repo, "TASK-0001", "task.yaml")
    task = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(task, dict)
    task["decision_units"] = [_auto_unit("TASK-0001")]
    atomic_write_yaml(tp, task)
    assert main(["classify", "TASK-0001", "--actor", "c"]) == 0
    assert main(["freeze", "TASK-0001", "--actor", "s"]) == 0
    assert main(["begin", "TASK-0001", "--actor", "i"]) == 0
    assert load_task_record(repo, "TASK-0001").task["current_state"] == "IMPLEMENTING"

    (repo / "outside.txt").write_text("scope expanded\n", encoding="utf-8")
    assert (
        main(
            [
                "escalate",
                "TASK-0001",
                "--to",
                "REVIEW",
                "--reason-code",
                "scope_expanded",
                "--impact",
                "outside",
                "--next-step",
                "reclassify",
                "--actor",
                "i",
            ]
        )
        == 0
    )
    rec = load_task_record(repo, "TASK-0001")
    assert (
        rec.task["current_state"] == "ESCALATED"
        and rec.events[-1]["payload"]["new_route"] == "REVIEW"
    )


@pytest.mark.parametrize("mixed", [False, True])
def test_ask_and_mixed_ask_review_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mixed: bool
) -> None:
    repo, opt_p = _prepare_repository(tmp_path, monkeypatch, mixed=mixed)
    assert main(["begin", "TASK-0001", "--actor", "impl"]) == 1
    assert (
        main(
            [
                "answer",
                "TASK-0001",
                "--options-file",
                str(opt_p),
                "--select",
                "OPT-01" if mixed else "OPT-02",
                "--actor",
                "op",
                "--reason",
                "choice",
            ]
        )
        == 0
    )
    rec = load_task_record(repo, "TASK-0001")
    if not mixed:
        assert (
            rec.task["current_state"] == "READY_TO_IMPLEMENT"
            and rec.events[-1]["event_type"] == "ask_answered"
        )
        assert specification_is_current(repo, "TASK-0001") and "OPT-02" in resolve_task_path(
            repo, "TASK-0001", "decisions.md"
        ).read_text(encoding="utf-8")
    else:
        assert (
            rec.task["current_state"] == "WAITING_FOR_SPEC_REVIEW"
            and main(["begin", "TASK-0001", "--actor", "impl"]) == 1
        )
        _record_review(repo, tmp_path, stage="design", review_id="REV-9001")
        assert (
            main(["approve", "TASK-0001", "--type", "spec", "--actor", "rev", "--reason", "ok"])
            == 0
        )
        assert (
            main(["begin", "TASK-0001", "--actor", "impl"]) == 0
            and load_task_record(repo, "TASK-0001").task["current_state"] == "IMPLEMENTING"
        )


@pytest.mark.parametrize("staleness", ("policy", "controlled_actions"))
def test_review_begin_rejects_stale_classification_before_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    staleness: str,
) -> None:
    repo = create_repository(tmp_path / "repository")
    start(repo, monkeypatch)
    make_ready(repo, route="REVIEW", valid_approval=True)
    td = resolve_task_path(repo, "TASK-0001")
    if staleness == "policy":
        rp = repo / ".ai/policy/routing.yaml"
        r = yaml.safe_load(rp.read_text(encoding="utf-8"))
        r["rules"][0]["explanation"] = "Changed."
        atomic_write_yaml(rp, r)
    else:
        tp = resolve_task_path(repo, "TASK-0001", "task.yaml")
        t = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
        assert isinstance(t, dict)
        t["decision_units"][0]["controlled_actions"] = ["deploy"]
        atomic_write_yaml(tp, t)
    before = {p.relative_to(td): p.read_bytes() for p in td.rglob("*") if p.is_file()}
    assert (
        main(["begin", "TASK-0001", "--actor", "impl"]) == 1
        and capsys.readouterr().err == "Current classification is stale\n"
    )
    assert {p.relative_to(td): p.read_bytes() for p in td.rglob("*") if p.is_file()} == before
    assert load_task_record(repo, "TASK-0001").task["current_state"] == "READY_TO_IMPLEMENT"


def test_review_code_action_independent_and_block_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r1 = prepare_review(tmp_path / "rev", monkeypatch, state="WAITING_FOR_FINAL_REVIEW")
    act_p = tmp_path / "action.json"
    act_p.write_text(
        json.dumps(
            {
                "action_type": "notify",
                "decision_unit_id": "DU-001",
                "target": "issue-123",
                "parameter_summary": "n",
                "subject_commit": load_task_record(r1, "TASK-0001").task["subject_commit"],
                "conditions": ["ok"],
                "expires_at": "2099-01-01T00:00:00Z",
                "single_use": True,
            }
        ),
        encoding="utf-8",
    )
    assert (
        main(
            [
                "approve",
                "TASK-0001",
                "--type",
                "action",
                "--action-file",
                str(act_p),
                "--actor",
                "rev",
                "--reason",
                "ok",
            ]
        )
        == 0
    )
    assert load_task_record(r1, "TASK-0001").task["current_state"] == "WAITING_FOR_FINAL_REVIEW"

    resolve_task_path(r1, "TASK-0001", "review-package.md").write_text(
        review_package(), encoding="utf-8"
    )
    atomic_write_json(resolve_task_path(r1, "TASK-0001", "evidence.json"), _evidence(r1))
    _record_review(r1, tmp_path / "rev", stage="implementation", review_id="REV-9002")
    assert main(["approve", "TASK-0001", "--type", "code", "--actor", "rev", "--reason", "ok"]) == 0
    apps = read_task_json(r1, "TASK-0001", "approvals.json")
    assert isinstance(apps, list) and {i["approval_type"] for i in apps} == {"action", "code"}
    assert load_task_record(r1, "TASK-0001").task["current_state"] == "APPROVED_FOR_MERGE"

    r2 = create_repository(tmp_path / "blk")
    start(r2, monkeypatch)
    tp = resolve_task_path(r2, "TASK-0001", "task.yaml")
    t = read_task_yaml(r2, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(t, dict)
    t["decision_units"][0].update(impact_categories=[], controlled_actions=[])
    atomic_write_yaml(tp, t)
    make_ready(r2, route="REVIEW")
    assert (
        main(
            [
                "escalate",
                "TASK-0001",
                "--to",
                "BLOCK",
                "--reason-code",
                "credentials_required",
                "--impact",
                "unavail",
                "--next-step",
                "rm",
                "--actor",
                "a",
            ]
        )
        == 0
    )
    assert main(["classify", "TASK-0001", "--actor", "c"]) == 1
    resolve_task_path(r2, "TASK-0001", "resolution.md").write_text("resolved\n", encoding="utf-8")
    assert (
        main(
            [
                "resolve",
                "TASK-0001",
                "--condition",
                "credentials_required",
                "--evidence-ref",
                "resolution.md",
                "--reason",
                "rm",
                "--actor",
                "r",
                "--authorize-downgrade",
            ]
        )
        == 0
    )
    assert main(["classify", "TASK-0001", "--actor", "c"]) == 0
    evs = [e["event_type"] for e in load_task_record(r2, "TASK-0001").events]
    assert "block_resolved" in evs and "resolution_recorded" in evs
