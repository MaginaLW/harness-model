"""CLI regression tests for approval recovery and invalid Policy inputs."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import test_approve_command as helpers
import yaml
from test_begin_close_commands import _populate_repository

import aiflow
from aiflow import approval as approval_service
from aiflow.cli import main
from aiflow.contracts import schema_directory_context
from aiflow.errors import AiflowError, StorageError
from aiflow.storage import resolve_task_path
from aiflow.task_service import load_task_record

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))

from _support import run_git  # noqa: E402
from node_helpers import ROOT, assert_checkout_module  # noqa: E402

assert_checkout_module(aiflow, "src/aiflow/__init__.py")

ARGUMENTS = [
    "approve",
    "TASK-0001",
    "--type",
    "spec",
    "--actor",
    "reviewer",
    "--reason",
    "direction approved",
]
SOURCE = ROOT / "src"


def _isolate_environment(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git = shutil.which("git")
    assert git, "Git is required for synthetic recovery tests"
    git_dir = Path(git).resolve(strict=True).parent
    root.mkdir()
    home, hooks, template, probe = (root / d for d in ("home", "hooks", "template", "python-probe"))
    for d in (home, hooks, template, probe):
        d.mkdir()
    (probe / "sitecustomize.py").write_text(
        "import atexit, os, sys\n"
        "atexit.register(lambda: open(os.environ['AIFLOW_TEST_MODULE_PATH'], 'x', "
        "encoding='utf-8').write(str(getattr(sys.modules.get('aiflow'), '__file__', ''))))\n",
        encoding="utf-8",
    )
    git_config = home / "gitconfig"
    git_config.write_bytes(b"")
    for name in tuple(os.environ):
        if name.upper().startswith("GIT_") or name in {"PYTHONHOME", "PYTHONUSERBASE"}:
            monkeypatch.delenv(name, raising=False)
    extra = (
        [
            str(Path(os.environ["SystemRoot"]).resolve(strict=True) / "System32"),
            os.environ["SystemRoot"],
        ]
        if os.name == "nt"
        else ["/usr/bin", "/bin"]
    )
    for key, value in {
        "PATH": os.pathsep.join([str(git_dir), *extra]),
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home),
        "GIT_CONFIG_GLOBAL": str(git_config),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TEMPLATE_DIR": str(template),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": str(hooks),
        "GIT_CONFIG_KEY_1": "core.fsmonitor",
        "GIT_CONFIG_VALUE_1": "false",
        "PYTHONPATH": os.pathsep.join((str(probe), str(SOURCE))),
        "AIFLOW_TEST_MODULE_PATH": str(root / "cli-module-path.txt"),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }.items():
        monkeypatch.setenv(key, value)


@pytest.fixture(autouse=True)
def _isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_environment(tmp_path / "git-isolation", monkeypatch)


def test_synthetic_git_ignores_inherited_config_and_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    untrusted = tmp_path / "untrusted"
    (untrusted / "template/hooks").mkdir(parents=True)
    (untrusted / "template/hooks/pre-commit").write_text("synthetic hook", encoding="utf-8")
    cfg = untrusted / "gitconfig"
    cfg.write_text("[core]\n  fsmonitor = malicious-monitor\n", encoding="utf-8")
    for k, v in {
        "HOME": untrusted,
        "USERPROFILE": untrusted,
        "GIT_DIR": untrusted,
        "GIT_CONFIG_GLOBAL": cfg,
        "GIT_CONFIG_SYSTEM": cfg,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": "malicious-monitor",
        "GIT_TEMPLATE_DIR": untrusted / "template",
    }.items():
        monkeypatch.setenv(k, str(v))
    isolated = tmp_path / "rechecked-isolation"
    _isolate_environment(isolated, monkeypatch)
    assert "GIT_DIR" not in os.environ and "GIT_CONFIG_SYSTEM" not in os.environ
    assert os.environ["GIT_CONFIG_NOSYSTEM"] == "1" and os.environ["GIT_CONFIG_VALUE_1"] == "false"
    assert Path(os.environ["GIT_CONFIG_GLOBAL"]) == isolated / "home/gitconfig"
    assert Path(os.environ["GIT_TEMPLATE_DIR"]) == isolated / "template"
    assert all(Path(p).is_absolute() for p in os.environ["PATH"].split(os.pathsep))
    repo = tmp_path / "synthetic-git"
    repo.mkdir()
    run_git(repo, "init", "-b", "main")
    assert not (repo / ".git/hooks/pre-commit").exists()
    assert (
        Path(run_git(repo, "config", "--get", "core.hooksPath")).resolve()
        == (isolated / "hooks").resolve()
    )


def _prepare_real_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(
        helpers, "create_repository", lambda p: (p.mkdir(), _populate_repository(p))[1]
    )
    repo = helpers._prepare(tmp_path, monkeypatch, state="WAITING_FOR_SPEC_REVIEW")
    helpers._record_review(repo, tmp_path, stage="design", review_id="REV-0004")
    return repo


def _pending_approval(repository: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    with monkeypatch.context() as patch:
        patch.setattr(
            approval_service,
            "_persist_event_and_task",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                StorageError("injected", code="STORAGE_WRITE_FAILED")
            ),
        )
        assert main(ARGUMENTS) == 1
    marker = resolve_task_path(repository, "TASK-0001", "approval_pending.json")
    assert (
        marker.is_file() and resolve_task_path(repository, "TASK-0001", "approvals.json").is_file()
    )
    return marker


def _run_cli(repository: Path) -> subprocess.CompletedProcess[str]:
    probe = Path(os.environ["AIFLOW_TEST_MODULE_PATH"])
    assert not probe.exists()
    result = subprocess.run(
        [sys.executable, "-B", "-m", "aiflow", *ARGUMENTS],
        cwd=repository,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert (
        Path(probe.read_text(encoding="utf-8")).resolve()
        == (SOURCE / "aiflow/__init__.py").resolve()
    )
    return result


def _assert_error_code(repository: Path, code: str) -> None:
    with schema_directory_context(repository / ".ai/schemas"), pytest.raises(AiflowError) as caught:
        approval_service.approve_task(
            repository,
            "TASK-0001",
            approval_type="spec",
            actor="reviewer",
            reason="direction approved",
        )
    assert caught.value.code == code


def _snapshot(root: Path) -> dict[str, tuple[str, bytes | str]]:
    return {
        p.relative_to(root).as_posix(): (
            ("symlink", os.readlink(p))
            if p.is_symlink()
            else (("directory", "") if p.is_dir() else ("file", p.read_bytes()))
        )
        for p in root.rglob("*")
    }


def _state(repository: Path) -> tuple[dict[str, tuple[str, bytes | str]], ...]:
    return _snapshot(repository / ".ai/tasks/TASK-0001"), _snapshot(repository / ".ai/policy")


def test_valid_python_policy_recovers_real_pending_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _prepare_real_repository(tmp_path, monkeypatch)
    marker = _pending_approval(repo, monkeypatch)
    assert _run_cli(repo).returncode == 0 and not marker.exists()
    record = load_task_record(repo, "TASK-0001")
    assert (
        record.task["current_state"] == "READY_TO_IMPLEMENT"
        and [e["event_type"] for e in record.events].count("spec_approved") == 1
    )


@pytest.mark.parametrize(
    "variant,expected_code,expected_error",
    [
        ("missing", "POLICY_FILE_MISSING", "Required Policy file is missing"),
        ("corrupt", "POLICY_READ_FAILED", "Could not read or parse Policy file"),
        ("unsupported", "POLICY_LEVEL_INVALID", "Policy version is unsupported"),
        ("unshipped30", "POLICY_LEVEL_INVALID", "Policy version is unsupported"),
    ],
)
def test_invalid_policy_blocks_pending_recovery_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
    expected_code: str,
    expected_error: str,
) -> None:
    repo = _prepare_real_repository(tmp_path, monkeypatch)
    _pending_approval(repo, monkeypatch)
    policy = repo / ".ai/policy"
    if variant == "missing":
        (policy / "routing.yaml").unlink()
    elif variant == "corrupt":
        (policy / "routing.yaml").write_bytes(b"[invalid policy\n")
    else:
        for path in sorted(policy.glob("*.yaml")):
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            doc["policy_version"] = "3.0.0" if variant == "unshipped30" else "9.0.0"
            path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    before = _state(repo)
    _assert_error_code(repo, expected_code)
    assert _state(repo) == before
    result = _run_cli(repo)
    assert result.returncode == 1 and expected_error in result.stderr and _state(repo) == before


@pytest.mark.parametrize("kind", ["directory", "dangling_symlink"])
def test_nonregular_marker_is_rejected_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    repo = _prepare_real_repository(tmp_path, monkeypatch)
    marker = resolve_task_path(repo, "TASK-0001") / "approval_pending.json"
    if kind == "directory":
        marker.mkdir()
    else:
        try:
            marker.symlink_to("missing-marker-target")
        except (OSError, NotImplementedError) as error:
            pytest.skip(f"file symlink creation is unavailable: {error}")
        assert marker.is_symlink() and not marker.exists()
    before = _state(repo)
    _assert_error_code(repo, "APPROVAL_RECOVERY_INVALID")
    assert _state(repo) == before
    result = _run_cli(repo)
    assert (
        result.returncode == 1
        and "Approval recovery marker is not a regular file" in result.stderr
        and _state(repo) == before
    )
