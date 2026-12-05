"""Integration tests for the ``aiflow start`` command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from aiflow import task_service
from aiflow.cli import main
from aiflow.contracts import require_valid_contract
from aiflow.errors import AiflowError, StorageError
from tests._support import run_git
from tests.e2e.scenario_support import DEFAULT_REPO_ID, commit_git, create_test_repo

REPOSITORY_ID = DEFAULT_REPO_ID
DEFAULT_FORBIDDEN = {"deploy", "delete", "secret_export", "paid_external_call"}


def create_repository(path: Path) -> Path:
    return create_test_repo(path)


def _load_task(repo: Path, task_id: str = "TASK-0001") -> dict[str, object]:
    val = yaml.safe_load((repo / f".ai/tasks/{task_id}/task.yaml").read_text(encoding="utf-8"))
    assert isinstance(val, dict)
    return val


def test_start_creates_contract_valid_task_and_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_repository(tmp_path / "repository")
    monkeypatch.chdir(repo)
    head = run_git(repo, "rev-parse", "HEAD")
    assert (
        main(
            [
                "start",
                "--objective",
                "  Implement one bounded change  ",
                "--allow",
                "src/**",
                "--allow",
                "tests/**",
                "--forbid-action",
                "publish",
            ]
        )
        == 0
    )
    td = repo / ".ai/tasks/TASK-0001"
    assert capsys.readouterr().out.splitlines() == ["TASK-0001", str(td.resolve())]
    assert {p.name for p in td.iterdir()} == {
        "task.yaml",
        "events.jsonl",
        "spec.md",
        "approvals.json",
    }
    task = _load_task(repo)
    require_valid_contract("task", task)
    assert (task["goal"], task["base_commit"], task["subject_commit"], task["current_state"]) == (
        "Implement one bounded change",
        head,
        head,
        "NEW",
    )
    assert task["allowed_scope"] == ["src/**", "tests/**"]
    assert set(task["forbidden_actions"]) == DEFAULT_FORBIDDEN | {"publish"}  # type: ignore[arg-type]
    unit = task["decision_units"][0]  # type: ignore[index]
    assert isinstance(unit, dict) and not ({"impact_categories", "controlled_actions"} & set(unit))
    assert "repository_path_at_creation" not in task
    assert str(repo.resolve()) not in (td / "task.yaml").read_text(encoding="utf-8")
    evs = (td / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(evs) == 1
    ev = json.loads(evs[0])
    require_valid_contract("event", ev)
    assert ev["event_type"] == "task_created" and ev["from_state"] == ev["to_state"] == "NEW"
    assert json.loads((td / "approvals.json").read_text(encoding="utf-8")) == []
    assert (td / "spec.md").read_text(encoding="utf-8") == (
        repo / ".ai/templates/spec.md"
    ).read_text(encoding="utf-8")

    with pytest.raises(SystemExit) as caught:
        main(["start", "--help"])
    help_out = capsys.readouterr().out
    assert caught.value.code == 0 and all(
        opt in help_out
        for opt in ("--objective", "--allow", "--forbid-action", "--allow-detached", "--recover")
    )


@pytest.mark.parametrize(
    "arguments",
    [
        ["start", "--objective", "   ", "--allow", "src/**"],
        ["start", "--objective", "bounded"],
        ["start", "--objective", "unbounded", "--allow", "**"],
    ],
)
def test_start_rejects_invalid_objective_or_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
) -> None:
    repo = create_repository(tmp_path / "repository")
    monkeypatch.chdir(repo)
    assert main(arguments) == 1
    assert "Traceback" not in capsys.readouterr().err and not (repo / ".ai/tasks").exists()


def test_start_git_states_dirty_worktree_and_legacy_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ng = tmp_path / "ng"
    ng.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.chdir(ng)
    assert (
        main(["start", "--objective", "bounded", "--allow", "src/**"]) == 1
        and "Traceback" not in capsys.readouterr().err
    )

    repo = create_repository(tmp_path / "det")
    run_git(repo, "checkout", "--detach", "HEAD")
    monkeypatch.chdir(repo)
    args = ["start", "--objective", "bounded", "--allow", "src/**"]
    assert main(args) == 1 and "detached" in capsys.readouterr().err.lower()
    assert main([*args, "--allow-detached"]) == 0 and _load_task(repo)["branch"] == "DETACHED"

    repo_d = create_repository(tmp_path / "dirty")
    (repo_d / "tracked.txt").write_text("changed\n", encoding="utf-8")
    monkeypatch.chdir(repo_d)
    assert main(["start", "--objective", "bounded", "--allow", "src/**"]) == 0
    td = _load_task(repo_d)
    assert td["worktree_dirty"] is True and td["worktree_dirty_paths"] == ["tracked.txt"]

    tf = repo_d / ".ai/tasks/TASK-0001/task.yaml"
    td["repository_path_at_creation"] = "C:/legacy-machine/private-repository"
    tf.write_text(yaml.safe_dump(td, sort_keys=False), encoding="utf-8")
    before = tf.read_bytes()
    assert (
        task_service.load_task_record(repo_d, "TASK-0001").task["repository_path_at_creation"]
        == "C:/legacy-machine/private-repository"
    )
    assert tf.read_bytes() == before


def test_interrupted_creation_recovery_and_branch_id_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_repository(tmp_path / "rec")
    monkeypatch.chdir(repo)
    orig = task_service.atomic_write_text
    monkeypatch.setattr(
        task_service,
        "atomic_write_text",
        lambda tgt, c: (
            (_ for _ in ()).throw(StorageError("sim")) if tgt.name == "spec.md" else orig(tgt, c)
        ),
    )
    assert main(["start", "--objective", "recover me", "--allow", "src/**"]) == 1
    assert "--recover TASK-0001" in capsys.readouterr().err
    td = repo / ".ai/tasks/TASK-0001"
    mtxt = (td / "creation_failed.json").read_text(encoding="utf-8")
    assert (
        "repository_path_at_creation" not in json.loads(mtxt)["task"]
        and str(repo.resolve()) not in mtxt
    )

    monkeypatch.setattr(task_service, "atomic_write_text", orig)
    assert main(["start", "--objective", "second", "--allow", "tests/**"]) == 0
    assert (
        capsys.readouterr().out.splitlines()[0] == "TASK-0002"
        and (td / "creation_failed.json").is_file()
    )
    assert (
        main(["start", "--recover", "TASK-0001"]) == 0
        and not (td / "creation_failed.json").exists()
    )
    require_valid_contract("task", _load_task(repo))
    assert (
        main(["start", "--recover", "TASK-0001"]) == 1
        and "not recoverable" in capsys.readouterr().err.lower()
    )

    r2 = create_repository(tmp_path / "br")
    run_git(r2, "switch", "-c", "parallel")
    t9 = r2 / ".ai/tasks/TASK-0009"
    t9.mkdir(parents=True)
    (t9 / "task.yaml").write_text("{}\n", encoding="utf-8")
    commit_git(r2, "p", ".ai/tasks")
    run_git(r2, "switch", "main")
    monkeypatch.chdir(r2)
    assert main(["start", "--objective", "Parallel-safe ID", "--allow", "tracked.txt"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "TASK-0010"

    r3 = create_repository(tmp_path / "noref")
    monkeypatch.chdir(r3)
    monkeypatch.setattr(
        task_service,
        "task_numbers_in_refs",
        lambda _r: (_ for _ in ()).throw(
            AiflowError("refs unavailable", code="GIT_TASK_REFS_UNAVAILABLE")
        ),
    )
    assert main(["start", "--objective", "No ID", "--allow", "tracked.txt"]) != 0
    assert not (r3 / ".ai/tasks").exists() and "refs unavailable" in capsys.readouterr().err
