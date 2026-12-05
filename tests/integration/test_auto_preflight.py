"""AUTO begin preflight integration tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from aiflow.cli import main
from aiflow.storage import atomic_write_yaml, resolve_task_path
from aiflow.task_service import load_task_record
from tests.integration.test_begin_close_commands import create_repository, make_ready, start


def _prepare_auto(repo: Path, mp: pytest.MonkeyPatch, *, dirty_path: str | None = None) -> None:
    if dirty_path is not None:
        p = repo / dirty_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("pending\n", encoding="utf-8")
    start(repo, mp)
    make_ready(repo)
    assert load_task_record(repo, "TASK-0001").task["current_state"] == "READY_TO_IMPLEMENT"


def test_auto_begin_accepts_in_scope_and_rejects_stale_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    r1 = create_repository(tmp_path / "ok")
    _prepare_auto(r1, monkeypatch, dirty_path="src/module.py")
    assert main(["begin", "TASK-0001", "--actor", "impl"]) == 0
    assert load_task_record(r1, "TASK-0001").task["current_state"] == "IMPLEMENTING"

    r2 = create_repository(tmp_path / "stale")
    _prepare_auto(r2, monkeypatch)
    task = load_task_record(r2, "TASK-0001").task
    task["decision_units"][0]["planned_actions"] = ["changed after classification"]
    atomic_write_yaml(resolve_task_path(r2, "TASK-0001", "task.yaml"), task)
    capsys.readouterr()
    td = resolve_task_path(r2, "TASK-0001")
    before = {p.relative_to(td): p.read_bytes() for p in td.rglob("*") if p.is_file()}
    assert main(["begin", "TASK-0001", "--actor", "impl"]) == 1
    assert "Current classification is stale" in capsys.readouterr().err
    assert load_task_record(r2, "TASK-0001").task["current_state"] == "READY_TO_IMPLEMENT"
    assert {p.relative_to(td): p.read_bytes() for p in td.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("dirty_path", ["outside.txt", "SRC/module.py"])
def test_auto_begin_rejects_baseline_path_outside_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dirty_path: str,
) -> None:
    repo = create_repository(tmp_path / "repository")
    _prepare_auto(repo, monkeypatch, dirty_path=dirty_path)
    capsys.readouterr()
    assert main(["begin", "TASK-0001", "--actor", "impl"]) == 1
    assert "AUTO preflight" in capsys.readouterr().err
    assert load_task_record(repo, "TASK-0001").task["current_state"] == "READY_TO_IMPLEMENT"
