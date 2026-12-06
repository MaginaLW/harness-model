"""Integration tests for the governed read-only `aiflow list` command."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from aiflow.cli import main
from aiflow.contracts import SCHEMA_RELATIVE_DIRECTORY, schema_directory_context
from aiflow.state import create_transition_event
from aiflow.storage import atomic_write_yaml, read_task_yaml, resolve_task_path
from aiflow.verification_checks import validate_task_artifacts
from tests._support import run_git
from tests.e2e.scenario_support import commit_git, create_test_repo, snap_tree

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _create_merged_task(repo: Path, task_id: str) -> None:
    assert main(["start", "--objective", f"Task {task_id}", "--allow", "tracked.txt"]) == 0
    run_git(repo, "switch", "-c", "feature/list-merge")
    (repo / "tracked.txt").write_text("feature\n", encoding="utf-8")
    f_head = commit_git(repo, "feat")
    run_git(repo, "switch", "main")
    run_git(
        repo,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "merge",
        "--no-ff",
        "feature/list-merge",
        "-m",
        "merge",
    )
    m_commit = run_git(repo, "rev-parse", "HEAD")
    ty, ep = (
        resolve_task_path(repo, task_id, "task.yaml"),
        resolve_task_path(repo, task_id, "events.jsonl"),
    )
    evs = [json.loads(ln) for ln in ep.read_text(encoding="utf-8").splitlines() if ln]
    task = read_task_yaml(repo, task_id, "task.yaml")
    task["subject_commit"] = f_head
    for tgt, etype, pre, pay in [
        ("CLASSIFIED", "classification_recorded", {"classification_available"}, {}),
        ("READY_TO_IMPLEMENT", "implementation_ready", {"classification_route_selected"}, {}),
        ("IMPLEMENTING", "implementation_started", {"readiness_satisfied"}, {}),
        ("VERIFYING", "verification_started", {"implementation_complete"}, {}),
        ("VERIFIED", "verification_passed", {"verification_passed"}, {}),
        ("APPROVED_FOR_MERGE", "merge_approved_automatically", {"final_review_not_required"}, {}),
        (
            "MERGED",
            "merge_recorded",
            {"merge_commit_verified"},
            {"result": "merged", "merge_commit": m_commit},
        ),
    ]:
        ev = create_transition_event(
            task,
            target_state=tgt,
            event_type=etype,
            actor="tester",
            payload=pay,
            sequence=len(evs) + 1,
            satisfied_preconditions=pre,
        )
        evs.append(ev)
        task["current_state"], task["updated_at"] = tgt, ev["occurred_at"]
    atomic_write_yaml(ty, task)
    ep.write_text("".join(json.dumps(i, sort_keys=True) + "\n" for i in evs), encoding="utf-8")


def test_list_command_zero_writes_filters_subdir_and_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_test_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    _create_merged_task(repo, "TASK-0001")
    assert main(["start", "--objective", "Active new task", "--allow", "tracked.txt"]) == 0
    (repo / ".ai/tasks/TASK-0003").mkdir()
    (repo / ".ai/tasks/TASK-0003/creation_failed.json").write_text(
        json.dumps({"status": "creation_failed", "task_id": "TASK-0003"}), encoding="utf-8"
    )
    (repo / ".ai/tasks/TASK-0165/logs").mkdir(parents=True)
    (repo / ".ai/tasks/TASK-0165/logs/run.log").write_text("runtime\n", encoding="utf-8")
    commit_git(repo, "track")
    capsys.readouterr()

    before = snap_tree(repo / ".ai")
    assert main(["list", "--format", "json"]) == 0
    dp = json.loads(capsys.readouterr().out)
    assert [i["task_id"] for i in dp["tasks"]] == ["TASK-0002"] and dp["counts_by_state"] == {
        "MERGED": 1,
        "NEW": 1,
    }
    assert dp["incomplete_tasks"] == ["TASK-0003"] and dp["logs_only_tasks"] == ["TASK-0165"]
    assert main(["list", "--all", "--format", "json"]) == 0
    ap = json.loads(capsys.readouterr().out)
    assert [i["task_id"] for i in ap["tasks"]] == ["TASK-0001", "TASK-0002"]
    assert main(["list", "--state", "MERGED", "--format", "json"]) == 0
    assert [i["task_id"] for i in json.loads(capsys.readouterr().out)["tasks"]] == ["TASK-0001"]
    assert main(["list"]) == 0 and "TASK-0002 [NEW]" in capsys.readouterr().out

    subdir = repo / "nested/dir"
    subdir.mkdir(parents=True)
    with monkeypatch.context() as mp:
        mp.chdir(subdir)
        mp.setattr(os, "chdir", lambda *_a: pytest.fail("CLI must never chdir"))
        assert (
            main(["list", "--all", "--format", "json"]) == 0
            and json.loads(capsys.readouterr().out) == ap
            and Path.cwd() == subdir
        )

    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-b", "wt-branch", str(wt))
    monkeypatch.chdir(wt)
    assert main(["list", "--all", "--format", "json"]) == 0
    wp = json.loads(capsys.readouterr().out)
    assert (
        wp["tasks"] == ap["tasks"]
        and wp["counts_by_state"] == ap["counts_by_state"]
        and snap_tree(repo / ".ai") == before
    )


def test_list_command_fails_closed_and_real_repo_smoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_test_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert main(["start", "--objective", "Pending task", "--allow", "tracked.txt"]) == 0
    (repo / ".ai/tasks/TASK-0001/task.yaml.next").write_text("pending: true\n", encoding="utf-8")
    capsys.readouterr()
    before = snap_tree(repo / ".ai")
    assert main(["list", "--format", "json"]) == 1
    cap = capsys.readouterr()
    assert (
        cap.out == ""
        and json.loads(cap.err)["code"] == "STATE_MATERIALIZATION_MISMATCH"
        and snap_tree(repo / ".ai") == before
    )

    (repo / ".ai/tasks/TASK-0001/task.yaml.next").unlink()
    _create_merged_task(repo, "TASK-0002")
    res = subprocess.run(
        [sys.executable, "-m", "aiflow", "list", "--all", "--format", "json"],
        cwd=repo,
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert res.returncode == 0 and res.stderr == "", res.stderr
    pl = json.loads(res.stdout)
    by_id = {i["task_id"]: i for i in pl["tasks"]}
    assert (pl["schema_version"], pl["kind"], pl["include_merged"], pl["total_tasks"]) == (
        "1.0",
        "aiflow-task-list",
        True,
        2,
    )
    assert (
        by_id["TASK-0001"]["current_state"] == "NEW"
        and by_id["TASK-0002"]["current_state"] == "MERGED"
    )


def test_list_command_real_repository_smoke_and_anchors() -> None:
    res_all = subprocess.run(
        [sys.executable, "-m", "aiflow", "list", "--all", "--format", "json"],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert res_all.returncode == 0 and res_all.stderr == "", res_all.stderr
    pl = json.loads(res_all.stdout)
    assert (pl["schema_version"], pl["kind"], pl["include_merged"]) == (
        "1.0",
        "aiflow-task-list",
        True,
    )
    assert pl["incomplete_tasks"] == []
    listed_ids = {item["task_id"] for item in pl["tasks"]}
    assert {"TASK-0001", "TASK-0025", "TASK-0028", "TASK-0209"} <= listed_ids

    res_def = subprocess.run(
        [sys.executable, "-m", "aiflow", "list", "--format", "json"],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert res_def.returncode == 0 and res_def.stderr == "", res_def.stderr
    def_ids = {item["task_id"] for item in json.loads(res_def.stdout)["tasks"]}
    assert "TASK-0028" in def_ids

    with schema_directory_context(PROJECT_ROOT / SCHEMA_RELATIVE_DIRECTORY):
        for entry in sorted((PROJECT_ROOT / ".ai/tasks").glob("TASK-*")):
            if (entry / "task.yaml").is_file():
                validate_task_artifacts(PROJECT_ROOT, entry.name)


def test_list_text_alignment_and_single_line_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_test_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert main(["start", "--objective", "Short first goal", "--allow", "tracked.txt"]) == 0
    long_branch = "codex/very-long-branch-name-exceeding-thirty-two-characters"
    long_goal = (
        "A deliberately long objective string that spans more than seventy six characters "
        "so single line truncation in text output is exercised cleanly"
    )
    run_git(repo, "checkout", "-b", long_branch)
    assert main(["start", "--objective", long_goal, "--allow", "tracked.txt"]) == 0
    capsys.readouterr()

    assert main(["list"]) == 0
    text_out = capsys.readouterr().out
    assert "TASK-0001 [NEW]" in text_out and "TASK-0002 [NEW]" in text_out
    row1 = next(ln for ln in text_out.splitlines() if ln.startswith("- TASK-0001"))
    row2 = next(ln for ln in text_out.splitlines() if ln.startswith("- TASK-0002"))
    # Branch suffix preserved and goals start at identical aligned column.
    assert f"({long_branch})" in row2
    assert row1.index("Short first goal") == row2.index("A deliberately long objective")
    assert row2.endswith("...")
    assert long_goal not in row2

    assert main(["list", "--format", "json"]) == 0
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["tasks"][1]["goal"] == long_goal
