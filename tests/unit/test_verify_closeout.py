"""Exercise closeout CI with the Git snapshots produced by the native close command."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from aiflow import closeout_check
from aiflow.cli import main as aiflow
from aiflow.storage import atomic_write_yaml
from aiflow.task_service import close_task
from tests._support import seed_tree_sha256
from tests.integration.test_begin_close_commands import (
    close_commit,
    commit_all,
    create_repository,
    make_approved,
    make_failed,
    make_ready,
    run_git,
    start,
)
from tools.ci import verify_closeout as verify_closeout_wrapper
from tools.ci.verify_closeout import verify_closeout, verify_retained

TASK = "TASK-0001"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/contracts/valid"


def _cli_sub(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run(
        [sys.executable, "-m", "aiflow.closeout_check", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


@pytest.fixture(scope="module")
def _closed_seed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Path, str, str]]:
    root = create_repository(tmp_path_factory.mktemp("closeout-closed-seed") / "repo")
    initial = run_git(root, "rev-parse", "HEAD")
    with pytest.MonkeyPatch.context() as mp:
        start(root, mp)
        make_ready(root)
        assert aiflow(["begin", TASK, "--actor", "implementer"]) == 0
        make_approved(root)
        commit_all(root, "approved candidate")
        approved = run_git(root, "rev-parse", "HEAD")
        target = close_commit(root, "target advances", initial)
        merge = close_commit(root, "merge implementation", target, approved)
        run_git(root, "switch", "-c", "closeout", merge)
        close_task(root, TASK, actor="closer", result="merged", merge_commit=merge)
        commit_all(root, "record native close")
    head = run_git(root, "rev-parse", "HEAD")
    expected = seed_tree_sha256(root)
    yield root, merge, head
    assert seed_tree_sha256(root) == expected


@pytest.fixture
def closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _closed_seed: tuple[Path, str, str]
) -> tuple[Path, str, str]:
    seed_root, merge, head = _closed_seed
    root = tmp_path / "repo"
    shutil.copytree(seed_root, root, copy_function=shutil.copyfile)
    monkeypatch.chdir(root)
    return root, merge, head


@pytest.fixture(scope="module")
def _failed_seed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Path, str, str]]:
    root = create_repository(tmp_path_factory.mktemp("closeout-failed-seed") / "repo")
    with pytest.MonkeyPatch.context() as mp:
        start(root, mp)
        make_ready(root)
        assert aiflow(["begin", TASK, "--actor", "implementer"]) == 0
        d = root / f".ai/tasks/{TASK}"
        (d / "evidence.json").write_bytes((FIXTURES / "evidence.json").read_bytes())
        commit_all(root, "keep implementation and original evidence")
        before = run_git(root, "rev-parse", "HEAD")
        make_failed(root, {"conclusion": "failed"})
        (d / "failure-notes.md").write_text("Preserve the failed verification.\n", encoding="utf-8")
        commit_all(root, "retain failed verification")
    head = run_git(root, "rev-parse", "HEAD")
    expected = seed_tree_sha256(root)
    yield root, before, head
    assert seed_tree_sha256(root) == expected


@pytest.fixture
def failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _failed_seed: tuple[Path, str, str]
) -> tuple[Path, str, str]:
    seed_root, before, head = _failed_seed
    root = tmp_path / "repo"
    shutil.copytree(seed_root, root, copy_function=shutil.copyfile)
    monkeypatch.chdir(root)
    return root, before, head


def test_native_closeout_target_advance_and_merge_history(closed: tuple[Path, str, str]) -> None:
    root, merge, head = closed
    advanced = close_commit(root, "later target change", merge)
    run_git(root, "switch", "--detach", advanced)
    verify_closeout(root, advanced, head, TASK)

    approved = run_git(root, "rev-parse", merge + "^2")
    with pytest.raises(ValueError, match="not in the target branch history"):
        verify_closeout(root, approved, head, TASK)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("prior_event", "exactly one appended"),
        ("materialized_task", "native close transition"),
        ("close_payload", "native merge event payload"),
        ("existing_spec", "update only task.yaml and events.jsonl"),
    ],
)
def test_closeout_accepts_only_native_changes(
    closed: tuple[Path, str, str], change: str, reason: str
) -> None:
    root, merge, _ = closed
    d = root / f".ai/tasks/{TASK}"
    ep = d / "events.jsonl"
    if change == "prior_event":
        ep.write_bytes(b" " + ep.read_bytes())
    elif change == "materialized_task":
        task = yaml.safe_load((d / "task.yaml").read_bytes())
        task["branch"] = "another-branch"
        atomic_write_yaml(d / "task.yaml", task)
    elif change == "close_payload":
        lines = ep.read_bytes().splitlines(keepends=True)
        last = json.loads(lines[-1])
        last["payload"]["note"] = "additional data"
        ep.write_bytes(b"".join(lines[:-1]) + json.dumps(last).encode() + b"\n")
    else:
        (d / "spec.md").write_text("changed after approval\n", encoding="utf-8")
    commit_all(root, f"change {change}")
    with pytest.raises(ValueError, match=reason):
        verify_closeout(root, merge, run_git(root, "rev-parse", "HEAD"), TASK)


def test_retained_new_ledger_and_existing_task_transition(failed: tuple[Path, str, str]) -> None:
    root, before, head = failed
    verify_retained(root, before + "^", head, TASK)
    verify_retained(root, before, head, TASK)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("replace_evidence", "retained originals"),
        ("delete_classification", "retained originals"),
        ("rewrite_events", "event history was rewritten"),
        ("change_binding", "differs from its event projection"),
        ("unrecorded_approval", "append the recorded approvals"),
    ],
)
def test_retained_existing_ledger_preserves_originals(
    failed: tuple[Path, str, str], change: str, reason: str
) -> None:
    root, base, _ = failed
    d = root / f".ai/tasks/{TASK}"
    if change == "replace_evidence":
        ev = json.loads((d / "evidence.json").read_bytes())
        ev["subject_commit"] = "a" * 40
        (d / "evidence.json").write_text(json.dumps(ev), encoding="utf-8")
    elif change == "delete_classification":
        (d / "classification.json").unlink()
    elif change == "rewrite_events":
        (d / "events.jsonl").write_bytes(b" " + (d / "events.jsonl").read_bytes())
    elif change == "change_binding":
        task = yaml.safe_load((d / "task.yaml").read_bytes())
        task["branch"] = "unrecorded-branch"
        atomic_write_yaml(d / "task.yaml", task)
    else:
        (d / "approvals.json").write_text(
            json.dumps([json.loads((FIXTURES / "approval.json").read_bytes())]), encoding="utf-8"
        )
    commit_all(root, f"change {change}")
    with pytest.raises(ValueError, match=reason):
        verify_retained(root, base, run_git(root, "rev-parse", "HEAD"), TASK)


def test_portable_closeout_check_api_and_subprocess_for_closed(
    closed: tuple[Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, merge, head = closed
    advanced = close_commit(root, "later target change", merge)
    monkeypatch.chdir(root.parent)
    closeout_check.verify_closeout(root, advanced, head, TASK)

    res = _cli_sub(root, "--base", advanced, "--head", head, "--task", TASK)
    assert res.returncode == 0 and f"Verified closeout for {TASK}" in res.stdout, res.stderr

    monkeypatch.chdir(root)
    for fn in (closeout_check.main, verify_closeout_wrapper.main):
        assert fn(["--base", advanced, "--head", head, "--task", TASK]) == 0
        assert f"Verified closeout for {TASK}" in capsys.readouterr().out
    assert verify_closeout_wrapper.main(["--base", advanced, "--head", head, "--task", "BAD"]) == 1
    assert "Ledger verification failed:" in capsys.readouterr().err

    (root / f".ai/tasks/{TASK}/spec.md").write_text("tampered after merge\n", encoding="utf-8")
    commit_all(root, "tamper closeout")
    bad_sub = _cli_sub(
        root, "--base", merge, "--head", run_git(root, "rev-parse", "HEAD"), "--task", TASK
    )
    assert bad_sub.returncode == 1 and "Ledger verification failed:" in bad_sub.stderr

    assert closeout_check.main(["--base", merge, "--head", head, "--task", "INVALID"]) == 1
    assert "invalid task ID" in capsys.readouterr().err
    assert closeout_check.main(["--base", "0" * 40, "--head", head, "--task", TASK]) == 1
    assert "Ledger verification failed:" in capsys.readouterr().err

    run_git(root, "switch", "--detach", advanced)
    (root / ".ai/repository-id").write_text(
        "00000000-0000-4000-8000-000000000000\n", encoding="utf-8"
    )
    commit_all(root, "different repository")
    with pytest.raises(ValueError, match="approved and belong to this repository"):
        closeout_check.verify_closeout(root, run_git(root, "rev-parse", "HEAD"), head, TASK)

    monkeypatch.chdir(root.parent)
    (root / ".ai/schemas/task.schema.json").unlink()
    with pytest.raises(FileNotFoundError):
        closeout_check.verify_closeout(root, advanced, head, TASK)


def test_portable_closeout_check_api_and_subprocess_for_retained(
    failed: tuple[Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, before, head = failed
    monkeypatch.chdir(root.parent)
    closeout_check.verify_retained(root, before, head, TASK)

    ok = _cli_sub(root, "--retained", "--base", before, "--head", head, "--task", TASK)
    assert ok.returncode == 0 and f"Verified retained record for {TASK}" in ok.stdout, ok.stderr

    monkeypatch.chdir(root)
    assert (
        closeout_check.main(["--retained", "--base", before, "--head", head, "--task", TASK]) == 0
    )
    assert f"Verified retained record for {TASK}" in capsys.readouterr().out

    (root / f".ai/tasks/{TASK}/classification.json").unlink()
    commit_all(root, "tamper retained")
    bad = _cli_sub(
        root,
        "--retained",
        "--base",
        before,
        "--head",
        run_git(root, "rev-parse", "HEAD"),
        "--task",
        TASK,
    )
    assert bad.returncode == 1 and "Ledger verification failed:" in bad.stderr


def test_portable_closeout_check_retained_sync_and_frozen_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = create_repository(tmp_path / "repo")
    with monkeypatch.context() as mp:
        start(root, mp)
        commit_all(root, "started")
        fork = run_git(root, "rev-parse", "HEAD")
        make_ready(root)
        assert aiflow(["begin", TASK, "--actor", "implementer"]) == 0
        (root / "src").mkdir(exist_ok=True)
        (root / "src/app.py").write_text("VALUE = 1\n", encoding="utf-8")
        commit_all(root, "subject change")
        assert aiflow(["sync", TASK, "--actor", "implementer"]) == 0
        make_failed(root, {"conclusion": "failed"})
        commit_all(root, "retained failed after sync")
    head = run_git(root, "rev-parse", "HEAD")
    monkeypatch.chdir(tmp_path)
    closeout_check.verify_retained(root, fork, head, TASK)
    (root / ".ai/repository-id").write_text("00000000-0000-4000-8000-000000000000\n")
    commit_all(root, "different repo")
    with pytest.raises(ValueError, match="failed or blocked task"):
        closeout_check.verify_retained(root, run_git(root, "rev-parse", "HEAD"), head, TASK)
