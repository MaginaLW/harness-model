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
    root = tmp_path / "failed-repo"
    shutil.copytree(seed_root, root, copy_function=shutil.copyfile)
    monkeypatch.chdir(root)
    return root, before, head


def test_native_closeout_and_rejection_cases(closed: tuple[Path, str, str]) -> None:
    root, merge, head = closed
    advanced = close_commit(root, "later target change", merge)
    run_git(root, "switch", "--detach", advanced)
    verify_closeout(root, advanced, head, TASK)

    approved = run_git(root, "rev-parse", merge + "^2")
    with pytest.raises(ValueError, match="not in the target branch history"):
        verify_closeout(root, approved, head, TASK)

    for chg, reason in [
        ("prior_event", "exactly one appended"),
        ("materialized_task", "native close transition"),
        ("close_payload", "native merge event payload"),
        ("existing_spec", "update only task.yaml and events.jsonl"),
    ]:
        sub = root.parent / f"case-{chg}"
        shutil.copytree(root, sub, copy_function=shutil.copyfile)
        run_git(sub, "switch", "--detach", head)
        sd = sub / f".ai/tasks/{TASK}"
        sep = sd / "events.jsonl"
        if chg == "prior_event":
            sep.write_bytes(b" " + sep.read_bytes())
        elif chg == "materialized_task":
            task = yaml.safe_load((sd / "task.yaml").read_bytes())
            task["branch"] = "another-branch"
            atomic_write_yaml(sd / "task.yaml", task)
        elif chg == "close_payload":
            lines = sep.read_bytes().splitlines(keepends=True)
            last = json.loads(lines[-1])
            last["payload"]["note"] = "additional data"
            sep.write_bytes(b"".join(lines[:-1]) + json.dumps(last).encode() + b"\n")
        else:
            (sd / "spec.md").write_text("changed after approval\n", encoding="utf-8")
        commit_all(sub, f"change {chg}")
        with pytest.raises(ValueError, match=reason):
            verify_closeout(sub, merge, run_git(sub, "rev-parse", "HEAD"), TASK)


def test_retained_ledger_preserves_originals(failed: tuple[Path, str, str]) -> None:
    root, before, head = failed
    verify_retained(root, before + "^", head, TASK)
    verify_retained(root, before, head, TASK)
    d = root / f".ai/tasks/{TASK}"
    for chg, reason in [
        ("replace_evidence", "retained originals"),
        ("delete_classification", "retained originals"),
        ("rewrite_events", "event history was rewritten"),
        ("change_binding", "differs from its event projection"),
    ]:
        if chg == "replace_evidence":
            ev = json.loads((d / "evidence.json").read_bytes())
            ev["subject_commit"] = "a" * 40
            (d / "evidence.json").write_text(json.dumps(ev), encoding="utf-8")
        elif chg == "delete_classification":
            (d / "classification.json").unlink()
        elif chg == "rewrite_events":
            (d / "events.jsonl").write_bytes(b" " + (d / "events.jsonl").read_bytes())
        else:
            task = yaml.safe_load((d / "task.yaml").read_bytes())
            task["branch"] = "unrecorded-branch"
            atomic_write_yaml(d / "task.yaml", task)
        commit_all(root, f"change {chg}")
        with pytest.raises(ValueError, match=reason):
            verify_retained(root, before, run_git(root, "rev-parse", "HEAD"), TASK)
        run_git(root, "checkout", head, "--", str(d))
        commit_all(root, f"restore {chg}")


def test_portable_closeout_check_api_and_subprocess(
    closed: tuple[Path, str, str],
    failed: tuple[Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    root, merge, head = closed
    advanced = close_commit(root, "later target change", merge)
    monkeypatch.chdir(root.parent)
    closeout_check.verify_closeout(root, advanced, head, TASK)
    assert _cli_sub(root, "--base", advanced, "--head", head, "--task", TASK).returncode == 0

    monkeypatch.chdir(root)
    for fn in (closeout_check.main, verify_closeout_wrapper.main):
        assert (
            fn(["--base", advanced, "--head", head, "--task", TASK]) == 0
            and f"Verified closeout for {TASK}" in capsys.readouterr().out
        )
    assert (
        verify_closeout_wrapper.main(["--base", advanced, "--head", head, "--task", "BAD"]) == 1
        and "Ledger verification failed:" in capsys.readouterr().err
    )

    (root / f".ai/tasks/{TASK}/spec.md").write_text("tampered\n", encoding="utf-8")
    commit_all(root, "tamper closeout")
    assert (
        _cli_sub(
            root, "--base", merge, "--head", run_git(root, "rev-parse", "HEAD"), "--task", TASK
        ).returncode
        == 1
    )
    assert closeout_check.main(["--base", merge, "--head", head, "--task", "INVALID"]) == 1

    froot, fbefore, fhead = failed
    assert (
        _cli_sub(froot, "--retained", "--base", fbefore, "--head", fhead, "--task", TASK).returncode
        == 0
    )
    (froot / f".ai/tasks/{TASK}/classification.json").unlink()
    commit_all(froot, "tamper retained")
    assert (
        _cli_sub(
            froot,
            "--retained",
            "--base",
            fbefore,
            "--head",
            run_git(froot, "rev-parse", "HEAD"),
            "--task",
            TASK,
        ).returncode
        == 1
    )
