"""Unit tests for strictly read-only task listing and CLI error contracts."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiflow import cli, status_service
from aiflow.errors import ContractError, StateTransitionError, StorageError
from aiflow.state import ALL_STATES
from aiflow.status_service import TaskListEntry, TaskListReport, list_tasks
from aiflow.task_service import TaskRecord
from tests.e2e.scenario_support import DEFAULT_REPO_ID

REPO_ID = DEFAULT_REPO_ID


def _make_task(
    tid: str, *, state: str = "NEW", goal: str = "Bounded task", branch: str = "codex/sample"
) -> TaskRecord:
    return TaskRecord(
        task={
            "schema_version": "1.0",
            "task_id": tid,
            "current_state": state,
            "goal": goal,
            "branch": branch,
            "created_at": "2026-11-27T10:00:00Z",
            "updated_at": "2026-11-27T10:05:00Z",
        },
        events=(),
    )


def _patch(mp: pytest.MonkeyPatch, records: dict[str, TaskRecord] | None = None) -> None:
    mp.setattr(
        status_service, "collect_git_context", lambda _p: SimpleNamespace(repository_id=REPO_ID)
    )
    if records is not None:
        mp.setattr(status_service, "read_task_record_strict", lambda _r, tid: records[tid])


def test_list_tasks_empty_and_filtering_behaviors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e_root = tmp_path / "empty"
    (e_root / ".ai").mkdir(parents=True)
    _patch(monkeypatch)
    rep0 = list_tasks(e_root)
    assert rep0 == TaskListReport(REPO_ID, False, (), {}, (), (), ())
    assert json.loads(rep0.to_json()) == {
        "schema_version": "1.0",
        "kind": "aiflow-task-list",
        "repository_id": REPO_ID,
        "include_merged": False,
        "states": [],
        "total_tasks": 0,
        "matched_tasks": 0,
        "counts_by_state": {},
        "tasks": [],
        "incomplete_tasks": [],
        "logs_only_tasks": [],
    }
    t0 = rep0.to_text()
    assert (
        f"Repository: {REPO_ID}" in t0
        and "Tasks: 0 shown (0 total)" in t0
        and "Counts by state: none" in t0
        and "No matching tasks." in t0
    )

    tr = tmp_path / "full/.ai/tasks"
    tr.mkdir(parents=True)
    (tr / "README.md").write_text("ignored\n", encoding="utf-8")
    (tr / "notes").mkdir()
    recs: dict[str, TaskRecord] = {}
    for tid, st in (
        ("TASK-0001", "MERGED"),
        ("TASK-0002", "NEW"),
        ("TASK-0003", "BLOCKED"),
        ("TASK-0004", "IMPLEMENTING"),
    ):
        td = tr / tid
        td.mkdir()
        (td / "task.yaml").write_text("p\n", encoding="utf-8")
        recs[tid] = _make_task(tid, state=st, goal=f"Goal {tid}")
    (tr / "TASK-0005").mkdir()
    (tr / "TASK-0005/creation_failed.json").write_text(
        json.dumps({"status": "creation_failed", "task_id": "TASK-0005"}), encoding="utf-8"
    )
    (tr / "TASK-0006").mkdir()
    (tr / "TASK-0165/logs").mkdir(parents=True)
    (tr / "TASK-0165/logs/run-1.log").write_text("log\n", encoding="utf-8")
    _patch(monkeypatch, recs)

    drep = list_tasks(tmp_path / "full")
    assert [e.task_id for e in drep.tasks] == ["TASK-0002", "TASK-0003", "TASK-0004"]
    assert drep.counts_by_state == {"BLOCKED": 1, "IMPLEMENTING": 1, "MERGED": 1, "NEW": 1}
    assert drep.incomplete_tasks == ("TASK-0005",) and drep.logs_only_tasks == (
        "TASK-0006",
        "TASK-0165",
    )
    arep = list_tasks(tmp_path / "full", include_merged=True)
    assert [e.task_id for e in arep.tasks] == ["TASK-0001", "TASK-0002", "TASK-0003", "TASK-0004"]
    frep = list_tasks(tmp_path / "full", states=["MERGED", "NEW", "MERGED"])
    assert frep.states == ("MERGED", "NEW") and [e.task_id for e in frep.tasks] == [
        "TASK-0001",
        "TASK-0002",
    ]
    assert [e.task_id for e in list_tasks(tmp_path / "full", states=[]).tasks] == [
        "TASK-0002",
        "TASK-0003",
        "TASK-0004",
    ]
    txt = arep.to_text()
    assert (
        "Tasks: 4 shown (4 total)" in txt
        and "- TASK-0001 [MERGED]       (codex/sample) Goal TASK-0001" in txt
    )
    assert "Incomplete tasks: TASK-0005" in txt and "Logs-only tasks: TASK-0006, TASK-0165" in txt


def test_list_tasks_accepts_every_canonical_state_and_rejects_bad_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    td = tmp_path / ".ai/tasks/TASK-0010"
    td.mkdir(parents=True)
    (td / "task.yaml").write_text("p\n", encoding="utf-8")
    for st in sorted(ALL_STATES):
        _patch(monkeypatch, {"TASK-0010": _make_task("TASK-0010", state=st)})
        assert list_tasks(tmp_path, states=[st]).tasks == (
            TaskListEntry(
                "TASK-0010",
                st,
                "Bounded task",
                "codex/sample",
                "2026-11-27T10:00:00Z",
                "2026-11-27T10:05:00Z",
            ),
        )
    for bad_st, inc_m in [(["UNKNOWN"], False), ("NEW", False), (["NEW"], True)]:
        with pytest.raises(ContractError) as caught:
            list_tasks(tmp_path, states=bad_st, include_merged=inc_m)  # type: ignore[arg-type]
        assert caught.value.code == "TASK_LIST_FILTER_INVALID"


def test_list_tasks_failure_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for fn, fname, content, code in [
        ("stray", "stray.txt", "x\n", "STORAGE_READ_FAILED"),
        ("logsfile", "logs", "x\n", "STORAGE_READ_FAILED"),
        ("badmarker", "creation_failed.json", "[]", "STORAGE_PARSE_FAILED"),
    ]:
        r = tmp_path / fn
        _patch(monkeypatch)
        td = r / ".ai/tasks/TASK-0020"
        td.mkdir(parents=True)
        (td / fname).write_text(content, encoding="utf-8")
        with pytest.raises(StorageError) as caught:
            list_tasks(r)
        assert caught.value.code == code

    r2 = tmp_path / "nondir"
    (r2 / ".ai").mkdir(parents=True)
    _patch(monkeypatch)
    (r2 / ".ai/tasks").write_text("f\n", encoding="utf-8")
    for op in (
        lambda: None,
        lambda: (
            (r2 / ".ai/tasks").unlink(),
            (r2 / ".ai/tasks").mkdir(),
            (r2 / ".ai/tasks/TASK-0030").write_text("f\n", encoding="utf-8"),
        ),
    ):
        op()
        with pytest.raises(StorageError) as cr:
            list_tasks(r2)
        assert cr.value.code == "STORAGE_READ_FAILED"

    r3 = tmp_path / "reparse"
    td3 = r3 / ".ai/tasks/TASK-0040"
    td3.mkdir(parents=True)
    m = td3 / "creation_failed.json"
    m.write_text("{}", encoding="utf-8")
    _patch(monkeypatch)
    orig_lstat = Path.lstat
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda s: (
            SimpleNamespace(st_mode=orig_lstat(s).st_mode, st_file_attributes=0x400)
            if s == m
            else orig_lstat(s)
        ),
    )  # type: ignore[arg-type]
    with pytest.raises(StorageError) as cl:
        list_tasks(r3)
    assert cl.value.code == "STORAGE_READ_FAILED"

    monkeypatch.undo()
    _patch(monkeypatch)
    monkeypatch.setattr(Path, "iterdir", lambda _s: (_ for _ in ()).throw(OSError("denied")))
    with pytest.raises(StorageError) as ci:
        list_tasks(r3)
    assert ci.value.code == "STORAGE_READ_FAILED"

    monkeypatch.undo()
    r4 = tmp_path / "strict"
    (r4 / ".ai/tasks/TASK-0050").mkdir(parents=True)
    (r4 / ".ai/tasks/TASK-0050/task.yaml.next").write_text("pending\n", encoding="utf-8")
    _patch(monkeypatch)
    monkeypatch.setattr(
        status_service,
        "read_task_record_strict",
        lambda _r, _t: (_ for _ in ()).throw(
            StateTransitionError("pending", code="STATE_MATERIALIZATION_MISMATCH")
        ),
    )
    with pytest.raises(StateTransitionError) as cs:
        list_tasks(r4)
    assert cs.value.code == "STATE_MATERIALIZATION_MISMATCH"


def test_list_cli_dispatch_help_and_json_error_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    report = TaskListReport(
        REPO_ID,
        True,
        (),
        {"NEW": 1},
        (
            TaskListEntry(
                "TASK-0001",
                "NEW",
                "Sample 中文 🎯",
                "main",
                "2026-11-27T10:00:00Z",
                "2026-11-27T10:00:00Z",
            ),
        ),
        (),
        (),
    )
    assert (
        report.to_json().isascii()
        and json.loads(report.to_json())["tasks"][0]["goal"] == "Sample 中文 🎯"
    )
    monkeypatch.setattr(cli, "resolve_repository_root", lambda _c: tmp_path)
    monkeypatch.setattr(cli, "list_tasks", lambda *_a, **_k: report)
    assert cli.main(["list", "--all", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == report.to_dict()
    assert cli.main(["list"]) == 0 and capsys.readouterr().out == report.to_text() + "\n"
    with pytest.raises(SystemExit) as he:
        cli.main(["list", "--help"])
    assert he.value.code == 0 and "--all" in capsys.readouterr().out
    for bad in (["list", "--all", "--state", "NEW"], ["list", "--state", "BOGUS"]):
        with pytest.raises(SystemExit) as be:
            cli.main(bad)
        assert be.value.code == 2 and "usage:" in capsys.readouterr().err
    monkeypatch.setattr(
        cli,
        "list_tasks",
        lambda *_a, **_k: (_ for _ in ()).throw(
            StorageError(
                "Task directory anomaly",
                code="STORAGE_READ_FAILED",
                details={"secret": "private-marker"},
            )
        ),
    )
    assert cli.main(["list", "--format", "json"]) == 1
    ec = capsys.readouterr()
    assert ec.out == "" and json.loads(ec.err) == {
        "code": "STORAGE_READ_FAILED",
        "message": "Task directory anomaly",
    }
    assert "private-marker" not in ec.err and "Traceback" not in ec.err


def test_task_list_to_text_aligns_variable_id_width_and_combining_marks() -> None:
    import unicodedata

    def _cells(text: str) -> int:
        return sum(
            0
            if (unicodedata.combining(ch) or unicodedata.category(ch) in {"Mn", "Me", "Cf"})
            else (2 if unicodedata.east_asian_width(ch) in {"F", "W"} else 1)
            for ch in text
        )

    ts = "2026-12-06T00:00:00Z"
    report = TaskListReport(
        REPO_ID,
        True,
        (),
        {"MERGED": 1, "NEW": 2},
        (
            TaskListEntry("TASK-9999", "NEW", "Alpha goal", "main", ts, ts),
            TaskListEntry("TASK-10000", "MERGED", "Beta goal", "cafe\u0301", ts, ts),
            TaskListEntry("TASK-10001", "NEW", "Gamma goal", "中文", ts, ts),
        ),
        (),
        (),
    )
    rows = [ln for ln in report.to_text().splitlines() if ln.startswith("- ")]
    assert len(rows) == 3
    assert "TASK-9999 [NEW]" in rows[0] and "TASK-10000 [MERGED]" in rows[1]
    state_cols = [_cells(r.split("[", 1)[0]) for r in rows]
    branch_cols = [_cells(r.split("(", 1)[0]) for r in rows]
    goal_cols = [
        _cells(r.split(marker, 1)[0])
        for r, marker in zip(rows, ("Alpha goal", "Beta goal", "Gamma goal"), strict=True)
    ]
    assert len(set(state_cols)) == 1, rows
    assert len(set(branch_cols)) == 1, rows
    assert len(set(goal_cols)) == 1, rows
