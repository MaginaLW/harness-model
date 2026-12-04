"""Integration tests for the ``aiflow start`` command."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

from aiflow import task_service
from aiflow.cli import main
from aiflow.contracts import require_valid_contract
from aiflow.errors import AiflowError, StorageError
from tests._support import run_git

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_ID = "123e4567-e89b-42d3-a456-426614174000"
DEFAULT_FORBIDDEN = {"deploy", "delete", "secret_export", "paid_external_call"}
_TEMPLATE: list[tempfile.TemporaryDirectory[str]] = []


def _populate_repository(path: Path) -> Path:
    run_git(path, "init", "-b", "main")
    ai = path / ".ai"
    ai.mkdir()
    for folder in ("schemas", "policy", "templates"):
        shutil.copytree(PROJECT_ROOT / ".ai" / folder, ai / folder)
    (ai / "repository-id").write_text(f"{REPOSITORY_ID}\n", encoding="utf-8")
    (path / "tracked.txt").write_text("initial\n", encoding="utf-8")
    run_git(path, "add", ".ai", "tracked.txt")
    run_git(
        path,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        "initial",
    )
    return path


def create_repository(path: Path) -> Path:
    if not _TEMPLATE:
        tpl = tempfile.TemporaryDirectory(
            prefix="aiflow-start-template-", ignore_cleanup_errors=True
        )
        _populate_repository(Path(tpl.name))
        _TEMPLATE.append(tpl)
    copied = Path(shutil.copytree(_TEMPLATE[0].name, path))
    subprocess.run(
        ["git", "update-index", "--refresh", "-q"],
        cwd=copied,
        capture_output=True,
        check=False,
        timeout=10,
    )
    return copied


def load_task(repo: Path, task_id: str = "TASK-0001") -> dict[str, object]:
    val = yaml.safe_load(
        (repo / ".ai" / "tasks" / task_id / "task.yaml").read_text(encoding="utf-8")
    )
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

    td = repo / ".ai" / "tasks" / "TASK-0001"
    assert capsys.readouterr().out.splitlines() == ["TASK-0001", str(td.resolve())]
    assert {p.name for p in td.iterdir()} == {
        "task.yaml",
        "events.jsonl",
        "spec.md",
        "approvals.json",
    }
    task = load_task(repo)
    require_valid_contract("task", task)
    assert (task["goal"], task["base_commit"], task["subject_commit"], task["current_state"]) == (
        "Implement one bounded change",
        head,
        head,
        "NEW",
    )
    assert task["allowed_scope"] == ["src/**", "tests/**"] and set(
        task["forbidden_actions"]
    ) == DEFAULT_FORBIDDEN | {"publish"}
    unit = task["decision_units"][0]
    assert (
        isinstance(unit, dict)
        and "impact_categories" not in unit
        and "controlled_actions" not in unit
        and "repository_path_at_creation" not in task
    )
    ttxt = (td / "task.yaml").read_text(encoding="utf-8")
    assert repo.resolve().as_posix() not in ttxt and str(repo.resolve()) not in ttxt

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
    assert "Traceback" not in capsys.readouterr().err and not (repo / ".ai" / "tasks").exists()


def test_start_git_states_dirty_worktree_and_legacy_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    non_git = tmp_path / "ng"
    non_git.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.chdir(non_git)
    assert (
        main(["start", "--objective", "bounded", "--allow", "src/**"]) == 1
        and "Traceback" not in capsys.readouterr().err
    )

    repo = create_repository(tmp_path / "det")
    run_git(repo, "checkout", "--detach", "HEAD")
    monkeypatch.chdir(repo)
    args = ["start", "--objective", "bounded", "--allow", "src/**"]
    assert main(args) == 1 and "detached" in capsys.readouterr().err.lower()
    assert main([*args, "--allow-detached"]) == 0 and load_task(repo)["branch"] == "DETACHED"

    repo_d = create_repository(tmp_path / "dirty")
    (repo_d / "tracked.txt").write_text("changed\n", encoding="utf-8")
    monkeypatch.chdir(repo_d)
    assert main(["start", "--objective", "bounded", "--allow", "src/**"]) == 0
    td = load_task(repo_d)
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


def test_interrupted_creation_recovery_legacy_and_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_repository(tmp_path / "rec")
    monkeypatch.chdir(repo)
    orig = task_service.atomic_write_text
    monkeypatch.setattr(
        task_service,
        "atomic_write_text",
        lambda tgt, content: (
            (_ for _ in ()).throw(StorageError("sim"))
            if tgt.name == "spec.md"
            else orig(tgt, content)
        ),
    )
    assert main(["start", "--objective", "recover me", "--allow", "src/**"]) == 1
    assert "--recover TASK-0001" in capsys.readouterr().err
    td = repo / ".ai/tasks/TASK-0001"
    mtxt = (td / "creation_failed.json").read_text(encoding="utf-8")
    assert (
        "repository_path_at_creation" not in json.loads(mtxt)["task"]
        and repo.resolve().as_posix() not in mtxt
        and str(repo.resolve()) not in mtxt
    )

    monkeypatch.setattr(task_service, "atomic_write_text", orig)
    assert main(["start", "--objective", "second", "--allow", "tests/**"]) == 0
    assert (
        capsys.readouterr().out.splitlines()[0] == "TASK-0002"
        and (td / "creation_failed.json").is_file()
        and load_task(repo, "TASK-0002")["goal"] == "second"
    )

    assert (
        main(["start", "--recover", "TASK-0001"]) == 0
        and not (td / "creation_failed.json").exists()
    )
    require_valid_contract("task", load_task(repo))
    assert (
        main(["start", "--recover", "TASK-0001"]) == 1
        and "not recoverable" in capsys.readouterr().err.lower()
    )

    repo2 = create_repository(tmp_path / "leg")
    monkeypatch.chdir(repo2)
    monkeypatch.setattr(
        task_service,
        "atomic_write_text",
        lambda tgt, content: (
            (_ for _ in ()).throw(StorageError("sim"))
            if tgt.name == "spec.md"
            else orig(tgt, content)
        ),
    )
    assert main(["start", "--objective", "legacy", "--allow", "src/**"]) == 1
    mp = repo2 / ".ai/tasks/TASK-0001/creation_failed.json"
    leg = json.loads(mp.read_text(encoding="utf-8"))
    leg["task"]["repository_path_at_creation"] = "C:/legacy-machine/private-repository"
    mp.write_text(json.dumps(leg), encoding="utf-8")
    monkeypatch.setattr(task_service, "atomic_write_text", orig)
    assert main(["start", "--recover", "TASK-0001"]) == 0
    assert load_task(repo2)["repository_path_at_creation"] == "C:/legacy-machine/private-repository"


def test_start_branch_task_id_allocation_and_refs_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_repository(tmp_path / "br")
    run_git(repo, "switch", "-c", "parallel")
    t9 = repo / ".ai/tasks/TASK-0009"
    t9.mkdir(parents=True)
    (t9 / "task.yaml").write_text("{}\n", encoding="utf-8")
    run_git(repo, "add", ".ai/tasks")
    run_git(
        repo,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        "p",
    )
    run_git(repo, "switch", "main")
    monkeypatch.chdir(repo)
    assert main(["start", "--objective", "Parallel-safe ID", "--allow", "tracked.txt"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "TASK-0010"

    repo2 = create_repository(tmp_path / "noref")
    monkeypatch.chdir(repo2)
    monkeypatch.setattr(
        task_service,
        "task_numbers_in_refs",
        lambda _r: (_ for _ in ()).throw(
            AiflowError("refs unavailable", code="GIT_TASK_REFS_UNAVAILABLE")
        ),
    )
    assert main(["start", "--objective", "No ID", "--allow", "tracked.txt"]) != 0
    assert not (repo2 / ".ai/tasks").exists() and "refs unavailable" in capsys.readouterr().err
