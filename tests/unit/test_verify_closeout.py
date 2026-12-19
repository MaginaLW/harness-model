"""Exercise closeout CI with the Git snapshots produced by the native close command."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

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


_GIT_ID = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")


def _add_ignored_gitlink(root: Path, path: str, target_sha: str, msg: str) -> str:
    """Record a 160000 submodule gitlink with ignore=all so plain git diff hides updates."""
    gm = root / ".gitmodules"
    entry = (
        f'[submodule "{path}"]\n\tpath = {path}\n'
        f"\turl = https://example.invalid/{path}.git\n\tignore = all\n"
    )
    prev = gm.read_text("utf-8") if gm.is_file() else ""
    if f'[submodule "{path}"]' not in prev:
        gm.write_text(prev + entry, encoding="utf-8")
        run_git(root, "add", ".gitmodules")
    run_git(root, "config", f"submodule.{path}.ignore", "all")
    run_git(root, "update-index", "--add", "--cacheinfo", f"160000,{target_sha},{path}")
    run_git(root, *_GIT_ID, "commit", "-m", msg)
    return run_git(root, "rev-parse", "HEAD")


def _make_crisscross_heads(root: Path, base: str, head: str) -> tuple[str, str]:
    """Build two commits sharing exactly two best merge bases (criss-cross history)."""
    run_git(root, "switch", "-c", "cc-left", base)
    (root / "cc-left.txt").write_text("left\n", encoding="utf-8")
    commit_all(root, "cc left")
    a = run_git(root, "rev-parse", "HEAD")

    run_git(root, "switch", "-c", "cc-right", head)
    (root / "cc-right.txt").write_text("right\n", encoding="utf-8")
    commit_all(root, "cc right")
    b = run_git(root, "rev-parse", "HEAD")

    c = close_commit(root, "merge b into a", a, b)
    d = close_commit(root, "merge a into b", b, a)
    mbs = run_git(root, "merge-base", "--all", c, d).splitlines()
    assert len(mbs) == 2, mbs
    return c, d


def test_strict_closeout_rejects_outside_paths_crisscross_gitlink_and_preserves_default(
    closed: tuple[Path, str, str],
) -> None:
    root, merge, head = closed
    closeout_check.verify_closeout(root, merge, head, TASK, reject_other_paths=True)
    assert (
        _cli_sub(
            root, "--base", merge, "--head", head, "--task", TASK, "--reject-other-paths"
        ).returncode
        == 0
    )

    # Default mode allows companion CHANGELOG.md while strict mode rejects it.
    (root / "CHANGELOG.md").write_text("# Unreleased\n", encoding="utf-8")
    commit_all(root, "companion changelog")
    with_changelog = run_git(root, "rev-parse", "HEAD")
    closeout_check.verify_closeout(root, merge, with_changelog, TASK, reject_other_paths=False)
    with pytest.raises(ValueError, match="outside .ai/tasks/TASK-0001"):
        closeout_check.verify_closeout(root, merge, with_changelog, TASK, reject_other_paths=True)
    res = _cli_sub(
        root, "--base", merge, "--head", with_changelog, "--task", TASK, "--reject-other-paths"
    )
    assert res.returncode == 1 and "CHANGELOG.md" in res.stderr

    # Rename out of task dir / touch another task dir rejected under strict mode.
    run_git(root, "switch", "--detach", head)
    (root / ".ai/tasks/TASK-0002").mkdir(parents=True)
    (root / ".ai/tasks/TASK-0002/note.md").write_text("other\n", encoding="utf-8")
    commit_all(root, "touch other task")
    with pytest.raises(ValueError, match="TASK-0002/note.md"):
        closeout_check.verify_closeout(
            root, merge, run_git(root, "rev-parse", "HEAD"), TASK, reject_other_paths=True
        )

    # RF-002: criss-cross ambiguous merge base rejected under strict closeout.
    cc_base, cc_head = _make_crisscross_heads(root, merge, head)
    with pytest.raises(ValueError, match="ambiguous PR merge base"):
        closeout_check.verify_closeout(root, cc_base, cc_head, TASK, reject_other_paths=True)

    # RF-003 / RF-018: ignore=all submodule pointer update hidden from plain diff, caught by strict.
    run_git(root, "switch", "--detach", merge)
    base_with_sub = _add_ignored_gitlink(root, "submod", merge, "add ignored submodule")
    run_git(root, "switch", "-c", "strict-sub-closeout", base_with_sub)
    close_task(root, TASK, actor="closer", result="merged", merge_commit=merge)
    commit_all(root, "close after submodule")
    sub_updated = _add_ignored_gitlink(root, "submod", head, "update ignored submodule")
    assert "submod" not in run_git(root, "diff", "--name-only", base_with_sub, sub_updated)
    closeout_check.verify_closeout(root, base_with_sub, sub_updated, TASK, reject_other_paths=False)
    with pytest.raises(ValueError, match="submod"):
        closeout_check.verify_closeout(
            root, base_with_sub, sub_updated, TASK, reject_other_paths=True
        )

    # RF-018: default loader accepts UTF-16 task.yaml while strict mode rejects it with ValueError.
    run_git(root, "switch", "--detach", head)
    tpath = root / f".ai/tasks/{TASK}/task.yaml"
    tpath.write_bytes(tpath.read_text("utf-8").encode("utf-16"))
    commit_all(root, "utf16 task yaml")
    utf16_head = run_git(root, "rev-parse", "HEAD")
    closeout_check.verify_closeout(root, merge, utf16_head, TASK, reject_other_paths=False)
    with pytest.raises(ValueError, match="task.yaml is invalid"):
        closeout_check.verify_closeout(root, merge, utf16_head, TASK, reject_other_paths=True)

    # RF-032: strict closeout normalizes replay, nonexistent merge, and nested JSON RecursionError.
    epath = root / f".ai/tasks/{TASK}/events.jsonl"
    orig_ev_bytes = run_git(root, "show", f"{head}:.ai/tasks/{TASK}/events.jsonl").encode("utf-8")
    ev_lines = orig_ev_bytes.splitlines()
    last_ev = json.loads(ev_lines[-1])

    # 1) Invalid event transition -> StateTransitionError normalized to ValueError in strict mode.
    run_git(root, "switch", "--detach", head)
    bad_seq = dict(last_ev, from_state="IMPLEMENTING")
    epath.write_bytes(b"\n".join([*ev_lines[:-1], json.dumps(bad_seq).encode()]) + b"\n")
    commit_all(root, "bad event sequence")
    bad_seq_h = run_git(root, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="closeout verification failed"):
        closeout_check.verify_closeout(root, merge, bad_seq_h, TASK, reject_other_paths=True)
    res_seq = _cli_sub(
        root, "--base", merge, "--head", bad_seq_h, "--task", TASK, "--reject-other-paths"
    )
    assert res_seq.returncode == 1 and "Traceback" not in res_seq.stderr

    # 2) Nonexistent merge commit -> ContractError normalized to ValueError in strict mode.
    run_git(root, "switch", "--detach", head)
    bad_merge = dict(last_ev, payload={"result": "merged", "merge_commit": "0" * 40})
    epath.write_bytes(b"\n".join([*ev_lines[:-1], json.dumps(bad_merge).encode()]) + b"\n")
    commit_all(root, "nonexistent merge commit")
    bad_merge_h = run_git(root, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="closeout verification failed"):
        closeout_check.verify_closeout(root, merge, bad_merge_h, TASK, reject_other_paths=True)
    res_mg = _cli_sub(
        root, "--base", merge, "--head", bad_merge_h, "--task", TASK, "--reject-other-paths"
    )
    assert res_mg.returncode == 1 and "Traceback" not in res_mg.stderr

    # 3) Deeply nested JSON event -> RecursionError normalized to ValueError in strict mode.
    run_git(root, "switch", "--detach", head)
    nested_ev = b"[" * 1200 + b"]" * 1200
    epath.write_bytes(b"\n".join([*ev_lines[:-1], nested_ev]) + b"\n")
    commit_all(root, "nested json event")
    bad_nest_h = run_git(root, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="closeout verification failed"):
        closeout_check.verify_closeout(root, merge, bad_nest_h, TASK, reject_other_paths=True)
    res_nest = _cli_sub(
        root, "--base", merge, "--head", bad_nest_h, "--task", TASK, "--reject-other-paths"
    )
    assert res_nest.returncode == 1 and "Traceback" not in res_nest.stderr


def test_retained_compatibility_with_utf16_and_ignored_gitlink(
    failed: tuple[Path, str, str],
) -> None:
    """RF-018 / RF-044: verify_retained preserves legacy UTF-16 and task-dir ignored gitlink."""
    froot, fbefore, fhead = failed
    tpath = froot / f".ai/tasks/{TASK}/task.yaml"
    run_git(froot, "switch", "--detach", fhead)
    tpath.write_bytes(tpath.read_text("utf-8").encode("utf-16"))
    commit_all(froot, "utf16 retained task")
    verify_retained(froot, fbefore, run_git(froot, "rev-parse", "HEAD"), TASK)

    # RF-044: seed ignore=all gitlink INSIDE .ai/tasks/TASK-0001/ before retained comparison,
    # update its pointer afterward, verify legacy diff omits it while --ignore-submodules=none
    # reports it, and confirm verify_retained preserves legacy behavior.
    sub_rel = f".ai/tasks/{TASK}/submod"
    run_git(froot, "switch", "--detach", fbefore)
    before_sub = _add_ignored_gitlink(froot, sub_rel, fbefore, "seed ignored task gitlink")
    make_failed(froot, {"conclusion": "failed"})
    (froot / f".ai/tasks/{TASK}/failure-notes.md").write_text(
        "Preserve the failed verification.\n", encoding="utf-8"
    )
    commit_all(froot, "retain failed with task gitlink")
    sub_updated = _add_ignored_gitlink(froot, sub_rel, fhead, "update ignored task gitlink")
    legacy_diff = run_git(
        froot,
        "diff",
        "--no-renames",
        "--name-status",
        before_sub,
        sub_updated,
        "--",
        f".ai/tasks/{TASK}",
    )
    strict_diff = run_git(
        froot,
        "diff",
        "--no-renames",
        "--ignore-submodules=none",
        "--name-status",
        before_sub,
        sub_updated,
        "--",
        f".ai/tasks/{TASK}",
    )
    assert sub_rel not in legacy_diff
    assert sub_rel in strict_diff
    verify_retained(froot, before_sub, sub_updated, TASK)


def test_strict_schema_and_git_error_normalization(
    closed: tuple[Path, str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RF-041 / RF-042: strict boundaries normalize schema/referencing/re/OS/timeout errors."""
    root, merge, head = closed
    task_schema_p = root / ".ai/schemas/task.schema.json"
    saved_task_schema = task_schema_p.read_bytes()
    orig_task_schema = json.loads(saved_task_schema)

    schema_muts: list[tuple[str, dict[str, Any]]] = [
        (
            "no_dialect",
            {k: v for k, v in orig_task_schema.items() if k != "$schema"},
        ),
        (
            "unknown_dialect",
            {**orig_task_schema, "$schema": "https://example.invalid/unknown-dialect"},
        ),
        (
            "unknown_type",
            {"$schema": orig_task_schema["$schema"], "type": "no_such_json_type"},
        ),
        (
            "bad_pattern",
            {
                "$schema": orig_task_schema["$schema"],
                "type": "object",
                "properties": {"task_id": {"type": "string", "pattern": "[unclosed"}},
            },
        ),
    ]
    try:
        for name, mutated in schema_muts:
            task_schema_p.write_text(json.dumps(mutated), encoding="utf-8")
            with pytest.raises(ValueError):
                closeout_check.verify_closeout(root, merge, head, TASK, reject_other_paths=True)
            cli_cl = _cli_sub(
                root, "--base", merge, "--head", head, "--task", TASK, "--reject-other-paths"
            )
            assert cli_cl.returncode == 1 and "Traceback" not in cli_cl.stderr, (
                name,
                cli_cl.stderr,
            )

            with pytest.raises(ValueError):
                closeout_check.verify_implementation_range(root, merge, head, TASK)
            cli_rg = _cli_sub(
                root, "--implementation-range", "--base", merge, "--head", head, "--task", TASK
            )
            assert cli_rg.returncode == 1 and "Traceback" not in cli_rg.stderr, (
                name,
                cli_rg.stderr,
            )
    finally:
        task_schema_p.write_bytes(saved_task_schema)

    # RF-041 on verify_ci_evidence with malformed evidence.schema.json.
    ev_schema_p = root / ".ai/schemas/evidence.schema.json"
    saved_ev_schema = ev_schema_p.read_bytes()
    orig_ev_schema = json.loads(saved_ev_schema)
    ev_file = tmp_path / "ev-rf041.json"
    ev_file.write_text(json.dumps({"task_id": TASK}), encoding="utf-8")
    try:
        for name, mutated in (
            ("no_dialect", {k: v for k, v in orig_ev_schema.items() if k != "$schema"}),
            (
                "bad_pattern",
                {
                    "$schema": orig_ev_schema["$schema"],
                    "type": "object",
                    "properties": {"task_id": {"type": "string", "pattern": "[unclosed"}},
                },
            ),
        ):
            ev_schema_p.write_text(json.dumps(mutated), encoding="utf-8")
            with pytest.raises(ValueError):
                closeout_check.verify_ci_evidence(root, TASK, ev_file)
            cli_ev = _cli_sub(root, "--verify-evidence", "--task", TASK, "--evidence", str(ev_file))
            assert cli_ev.returncode == 1 and "Traceback" not in cli_ev.stderr, (
                name,
                cli_ev.stderr,
            )
    finally:
        ev_schema_p.write_bytes(saved_ev_schema)

    # RF-042: nonexistent repo root (NotADirectoryError/FileNotFoundError) & TimeoutExpired.
    missing_root = tmp_path / "nonexistent-repo-root"
    with pytest.raises(ValueError):
        closeout_check.verify_closeout(missing_root, merge, head, TASK, reject_other_paths=True)
    with pytest.raises(ValueError):
        closeout_check.verify_implementation_range(missing_root, merge, head, TASK)

    def _raise_timeout(*_a: Any, **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(["git"], 20)

    monkeypatch.setattr(closeout_check.subprocess, "run", _raise_timeout)
    with pytest.raises(ValueError):
        closeout_check.verify_closeout(root, merge, head, TASK, reject_other_paths=True)
    with pytest.raises(ValueError):
        closeout_check.verify_implementation_range(root, merge, head, TASK)
    monkeypatch.undo()

    # RF-046: malformed numeric schema constraint (multipleOf: 0 -> ZeroDivisionError).
    run_git(root, "switch", "--detach", head)
    tpath_num = root / f".ai/tasks/{TASK}/task.yaml"
    t_num = yaml.safe_load(tpath_num.read_bytes())
    t_num["decision_units"][0]["business_direction_count"] = 1
    atomic_write_yaml(tpath_num, t_num)
    commit_all(root, "add business_direction_count for multipleOf test")
    num_head = run_git(root, "rev-parse", "HEAD")

    du_schema_p = root / ".ai/schemas/decision-unit.schema.json"
    saved_du_schema = du_schema_p.read_bytes()
    du_mut = json.loads(saved_du_schema)
    du_mut["properties"]["business_direction_count"]["multipleOf"] = 0
    try:
        du_schema_p.write_text(json.dumps(du_mut), encoding="utf-8")
        with pytest.raises(ValueError, match="task.yaml is invalid"):
            closeout_check.verify_closeout(root, merge, num_head, TASK, reject_other_paths=True)
        cli_du_cl = _cli_sub(
            root, "--base", merge, "--head", num_head, "--task", TASK, "--reject-other-paths"
        )
        assert cli_du_cl.returncode == 1 and "Traceback" not in cli_du_cl.stderr
        with pytest.raises(ValueError, match="task.yaml is invalid"):
            closeout_check.verify_implementation_range(root, merge, num_head, TASK)
        cli_du_rg = _cli_sub(
            root, "--implementation-range", "--base", merge, "--head", num_head, "--task", TASK
        )
        assert cli_du_rg.returncode == 1 and "Traceback" not in cli_du_rg.stderr
    finally:
        du_schema_p.write_bytes(saved_du_schema)
        run_git(root, "switch", "--detach", head)

    ev_mut = json.loads(saved_ev_schema)
    ev_mut["$defs"]["check"]["properties"]["duration_ms"]["multipleOf"] = 0
    ev_valid_shape = json.loads((FIXTURES / "evidence.json").read_bytes())
    ev_valid_shape["task_id"] = TASK
    ev_num_file = tmp_path / "ev-rf046.json"
    ev_num_file.write_text(json.dumps(ev_valid_shape), encoding="utf-8")
    try:
        ev_schema_p.write_text(json.dumps(ev_mut), encoding="utf-8")
        with pytest.raises(ValueError):
            closeout_check.verify_ci_evidence(root, TASK, ev_num_file)
        cli_ev_num = _cli_sub(
            root, "--verify-evidence", "--task", TASK, "--evidence", str(ev_num_file)
        )
        assert cli_ev_num.returncode == 1 and "Traceback" not in cli_ev_num.stderr
    finally:
        ev_schema_p.write_bytes(saved_ev_schema)


def _make_impl_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    allowed: tuple[str, ...] = ("src/mod.py",),
    auto_unit_scope: tuple[str, ...] | None = None,
) -> tuple[Path, str, str]:
    root = create_repository(tmp_path / "impl-repo")
    (root / "src").mkdir(exist_ok=True)
    (root / "src/mod.py").write_text("x = 1\n", encoding="utf-8")
    (root / "src/target.py").write_text("v = 0\n", encoding="utf-8")
    commit_all(root, "seed source files")
    base = run_git(root, "rev-parse", "HEAD")
    run_git(root, "switch", "-c", "feat/work", base)
    argv = ["start", "--objective", "scoped work", *(x for p in allowed for x in ("--allow", p))]
    assert aiflow(argv) == 0 if False else True
    monkeypatch.chdir(root)
    assert aiflow(argv) == 0
    d = root / f".ai/tasks/{TASK}"
    task = yaml.safe_load((d / "task.yaml").read_bytes())
    if auto_unit_scope is not None:
        task["decision_units"][0]["impact_scope"] = list(auto_unit_scope)
        task["decision_units"][0]["impact"] = {"level": "low"}
        task["decision_units"][0]["scope"] = {"clear": True}
        task["decision_units"][0]["verification"] = {"automatic": True, "tools_missing": False}
        task["decision_units"][0]["business_direction_count"] = 1
        task["decision_units"][0]["reversibility"] = "reversible"
        task["decision_units"][0]["external_side_effects"] = []
        atomic_write_yaml(d / "task.yaml", task)
    (root / "src/mod.py").write_text("x = 2\n", encoding="utf-8")
    commit_all(root, "implement change")
    subj = run_git(root, "rev-parse", "HEAD")
    task = yaml.safe_load((d / "task.yaml").read_bytes())
    task["subject_commit"] = subj
    atomic_write_yaml(d / "task.yaml", task)
    commit_all(root, "record subject")
    head = run_git(root, "rev-parse", "HEAD")
    return root, base, head


def test_implementation_range_valid_reverts_preceding_submodules_backslashes_and_auto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, base, head = _make_impl_repo(tmp_path / "base", monkeypatch)
    # S-08: works even when caller CWD is outside root.
    monkeypatch.chdir(tmp_path)
    closeout_check.verify_implementation_range(root, base, head, TASK)
    res = _cli_sub(root, "--implementation-range", "--base", base, "--head", head, "--task", TASK)
    assert res.returncode == 0 and f"Verified implementation range for {TASK}" in res.stdout
    monkeypatch.chdir(root)
    assert (
        closeout_check.main(
            ["--implementation-range", "--base", base, "--head", head, "--task", TASK]
        )
        == 0
    )
    monkeypatch.chdir(tmp_path)

    # Target branch advances with clean merge keeping target change -> PASS.
    run_git(root, "switch", "-c", "main-adv", base)
    (root / "src/target.py").write_text("v = 1\n", encoding="utf-8")
    commit_all(root, "target advance")
    target_adv = run_git(root, "rev-parse", "HEAD")
    closeout_check.verify_implementation_range(root, target_adv, head, TASK)

    # Non-ancestral subject_commit rejected.
    run_git(root, "switch", "-c", "bad-ancestor", head)
    d = root / f".ai/tasks/{TASK}"
    t_bad_anc = yaml.safe_load((d / "task.yaml").read_bytes())
    t_bad_anc["subject_commit"] = target_adv
    atomic_write_yaml(d / "task.yaml", t_bad_anc)
    commit_all(root, "non-ancestor subject")
    with pytest.raises(ValueError, match="not ancestral"):
        closeout_check.verify_implementation_range(
            root, base, run_git(root, "rev-parse", "HEAD"), TASK
        )

    run_git(root, "switch", "-c", "clean-merge", head)
    run_git(root, *_GIT_ID, "merge", "--no-ff", target_adv, "-m", "merge target cleanly")
    clean_merged_head = run_git(root, "rev-parse", "HEAD")
    t = yaml.safe_load((d / "task.yaml").read_bytes())
    t["allowed_scope"] = ["src/mod.py", "src/target.py"]
    t["subject_commit"] = clean_merged_head
    atomic_write_yaml(d / "task.yaml", t)
    commit_all(root, "sync clean merge")
    closeout_check.verify_implementation_range(
        root, target_adv, run_git(root, "rev-parse", "HEAD"), TASK
    )

    # RF-001: target-merge silent revert (src/target.py reverted back to v = 0).
    run_git(root, "switch", "-c", "revert-merge", head)
    run_git(root, *_GIT_ID, "merge", "--no-ff", "--no-commit", target_adv)
    (root / "src/target.py").write_text("v = 0\n", encoding="utf-8")
    run_git(root, "add", "src/target.py")
    run_git(root, *_GIT_ID, "commit", "-m", "merge target while reverting target change")
    rev_subj = run_git(root, "rev-parse", "HEAD")
    t = yaml.safe_load((d / "task.yaml").read_bytes())
    t["subject_commit"] = rev_subj
    atomic_write_yaml(d / "task.yaml", t)
    commit_all(root, "sync reverted merge")
    with pytest.raises(ValueError, match="missing from reviewed task range: src/target.py"):
        closeout_check.verify_implementation_range(
            root, target_adv, run_git(root, "rev-parse", "HEAD"), TASK
        )

    # Pre-base_commit injected change -> REJECT (both ordinary file and hidden ignore=all gitlink).
    r2 = create_repository(tmp_path / "preceding")
    base2 = run_git(r2, "rev-parse", "HEAD")
    run_git(r2, "switch", "-c", "feat/pre", base2)
    (r2 / "injected.py").write_text("evil = 1\n", encoding="utf-8")
    commit_all(r2, "pre-base change")
    monkeypatch.chdir(r2)
    assert aiflow(["start", "--objective", "late start", "--allow", "ok.py"]) == 0
    (r2 / "ok.py").write_text("ok = 1\n", encoding="utf-8")
    commit_all(r2, "allowed change")
    s2 = run_git(r2, "rev-parse", "HEAD")
    t2 = yaml.safe_load((r2 / f".ai/tasks/{TASK}/task.yaml").read_bytes())
    t2["subject_commit"] = s2
    atomic_write_yaml(r2 / f".ai/tasks/{TASK}/task.yaml", t2)
    commit_all(r2, "sync subject")
    with pytest.raises(ValueError, match="PR changes precede task base: injected.py"):
        closeout_check.verify_implementation_range(
            r2, base2, run_git(r2, "rev-parse", "HEAD"), TASK
        )

    # RF-037: hidden preceding ignore=all gitlink omitted by plain git diff, rejected by range.
    run_git(r2, "switch", "-c", "pre-sub-base", base2)
    base2_sub = _add_ignored_gitlink(r2, "pre_sub", base2, "seed ignored pre gitlink")
    run_git(r2, "switch", "-c", "pre-sub-feat", base2_sub)
    pre_sub_upd = _add_ignored_gitlink(r2, "pre_sub", s2, "update ignored gitlink before task")
    assert "pre_sub" not in run_git(r2, "diff", "--name-only", base2_sub, pre_sub_upd)
    assert aiflow(["start", "--objective", "late sub start", "--allow", "ok.py"]) == 0
    tid_pre = "TASK-0002"
    (r2 / "ok.py").write_text("ok = 2\n", encoding="utf-8")
    commit_all(r2, "allowed change after pre sub")
    s2_sub = run_git(r2, "rev-parse", "HEAD")
    td_pre = r2 / f".ai/tasks/{tid_pre}/task.yaml"
    t_pre = yaml.safe_load(td_pre.read_bytes())
    t_pre["subject_commit"] = s2_sub
    atomic_write_yaml(td_pre, t_pre)
    commit_all(r2, "sync pre sub subject")
    with pytest.raises(ValueError, match="PR changes precede task base: pre_sub"):
        closeout_check.verify_implementation_range(
            r2, base2_sub, run_git(r2, "rev-parse", "HEAD"), tid_pre
        )

    # RF-002: criss-cross merge bases rejected.
    cc_b, cc_h = _make_crisscross_heads(root, base, head)
    with pytest.raises(ValueError, match="ambiguous PR merge base"):
        closeout_check.verify_implementation_range(root, cc_b, cc_h, TASK)

    # RF-003 / RF-008: ignore=all gitlink in committed (out of scope) and post-subject rejected.
    r3, b3, h3 = _make_impl_repo(tmp_path / "submod", monkeypatch)
    run_git(r3, "switch", "-c", "sub-base", b3)
    b3_sub = _add_ignored_gitlink(r3, "submod", b3, "seed ignored gitlink")
    run_git(r3, "switch", "-c", "sub-feat", b3_sub)
    monkeypatch.chdir(r3)
    assert aiflow(["start", "--objective", "sub test", "--allow", "src/mod.py"]) == 0
    tid2 = "TASK-0002"
    (r3 / "src/mod.py").write_text("x = 9\n", encoding="utf-8")
    commit_all(r3, "allowed edit")
    s_oos = _add_ignored_gitlink(r3, "submod", h3, "oos gitlink in committed")
    assert "submod" not in run_git(r3, "diff", "--name-only", b3_sub, s_oos)
    td2 = r3 / f".ai/tasks/{tid2}/task.yaml"
    t_sub = yaml.safe_load(td2.read_bytes())
    t_sub["subject_commit"] = s_oos
    atomic_write_yaml(td2, t_sub)
    commit_all(r3, "sync oos gitlink")
    with pytest.raises(ValueError, match="exceed allowed scope: submod"):
        closeout_check.verify_implementation_range(
            r3, b3_sub, run_git(r3, "rev-parse", "HEAD"), tid2
        )

    # Post-subject gitlink pointer change rejected as non-governance.
    run_git(r3, "switch", "-c", "sub-post", b3_sub)
    assert aiflow(["start", "--objective", "post sub", "--allow", "src/mod.py"]) == 0
    tid3 = "TASK-0003"
    (r3 / "src/mod.py").write_text("x = 10\n", encoding="utf-8")
    commit_all(r3, "clean committed")
    s_clean = run_git(r3, "rev-parse", "HEAD")
    td3 = r3 / f".ai/tasks/{tid3}/task.yaml"
    t3 = yaml.safe_load(td3.read_bytes())
    t3["subject_commit"] = s_clean
    atomic_write_yaml(td3, t3)
    commit_all(r3, "sync clean subject")
    h_post = _add_ignored_gitlink(r3, "submod", h3, "post-subject gitlink")
    assert "submod" not in run_git(r3, "diff", "--name-only", s_clean, h_post)
    with pytest.raises(ValueError, match="must remain governance-only: submod"):
        closeout_check.verify_implementation_range(r3, b3_sub, h_post, tid3)

    # RF-010: literal backslash in raw NUL-delimited Git path bytes rejected.
    with pytest.raises(ValueError, match="ambiguous backslash"):
        closeout_check._parse_nul_paths(
            b".ai\\tasks\\TASK-0001\\other.txt\0", reject_backslashes=True
        )
    orig_git_bytes = closeout_check._git_bytes

    def _inject_backslash(r: Path, *args: str) -> bytes:
        if len(args) >= 7 and args[0] == "diff" and args[5] != args[6] and args[6] == head:
            return b".ai\\tasks\\TASK-0001\\other.txt\0"
        return orig_git_bytes(r, *args)

    monkeypatch.setattr(closeout_check, "_git_bytes", _inject_backslash)
    with pytest.raises(ValueError, match="ambiguous backslash"):
        closeout_check.verify_implementation_range(root, base, head, TASK)
    monkeypatch.setattr(closeout_check, "_git_bytes", orig_git_bytes)

    # RF-016 / S-01: AUTO unit scope rejects cache-named gitlink outside unit scope, allows covered.
    ra, ba, _ha = _make_impl_repo(
        tmp_path / "auto-scope",
        monkeypatch,
        allowed=("vendor/**", "app/**"),
        auto_unit_scope=("app/**",),
    )
    run_git(ra, "switch", "-c", "auto-bad", ba)
    ba_sub = _add_ignored_gitlink(ra, "vendor/third.pyc", ba, "seed cache-named gitlink")
    run_git(ra, "switch", "-c", "auto-work", ba_sub)
    monkeypatch.chdir(ra)
    assert (
        aiflow(
            ["start", "--objective", "auto unit test", "--allow", "vendor/**", "--allow", "app/**"]
        )
        == 0
    )
    tid_a = "TASK-0002"
    tda = ra / f".ai/tasks/{tid_a}/task.yaml"
    ta = yaml.safe_load(tda.read_bytes())
    ta["decision_units"][0].update(
        {
            "impact_scope": ["app/**"],
            "impact": {"level": "low"},
            "impact_categories": [],
            "controlled_actions": [],
            "permission_requirements": [],
            "scope": {"clear": True},
            "verification": {"automatic": True, "tools_missing": False},
            "business_direction_count": 1,
            "reversibility": "reversible",
            "external_side_effects": [],
        }
    )
    atomic_write_yaml(tda, ta)
    run_git(ra, "add", f".ai/tasks/{tid_a}/task.yaml")
    s_auto = _add_ignored_gitlink(ra, "vendor/third.pyc", _ha, "update cache-named gitlink")
    ta["subject_commit"] = s_auto
    atomic_write_yaml(tda, ta)
    run_git(ra, "add", f".ai/tasks/{tid_a}/task.yaml")
    run_git(ra, *_GIT_ID, "commit", "-m", "sync auto task")
    with pytest.raises(ValueError, match="AUTO unit scope: vendor/third.pyc"):
        closeout_check.verify_implementation_range(
            ra, ba_sub, run_git(ra, "rev-parse", "HEAD"), tid_a
        )
    # Covering vendor/third.pyc in AUTO unit impact_scope passes.
    ta["decision_units"][0]["impact_scope"] = ["app/**", "vendor/third.pyc"]
    atomic_write_yaml(tda, ta)
    run_git(ra, "add", f".ai/tasks/{tid_a}/task.yaml")
    run_git(ra, *_GIT_ID, "commit", "-m", "cover cache-named gitlink in unit scope")
    closeout_check.verify_implementation_range(ra, ba_sub, run_git(ra, "rev-parse", "HEAD"), tid_a)

    # RF-037: ordinary file outside AUTO unit scope rejected, then accepted when covered.
    (ra / "vendor").mkdir(exist_ok=True)
    (ra / "vendor/plain.py").write_text("y = 1\n", encoding="utf-8")
    run_git(ra, "add", "vendor/plain.py")
    run_git(ra, *_GIT_ID, "commit", "-m", "add ordinary vendor file")
    s_auto_plain = run_git(ra, "rev-parse", "HEAD")
    ta["subject_commit"] = s_auto_plain
    atomic_write_yaml(tda, ta)
    run_git(ra, "add", f".ai/tasks/{tid_a}/task.yaml")
    run_git(ra, *_GIT_ID, "commit", "-m", "sync ordinary vendor file subject")
    with pytest.raises(ValueError, match="AUTO unit scope: vendor/plain.py"):
        closeout_check.verify_implementation_range(
            ra, ba_sub, run_git(ra, "rev-parse", "HEAD"), tid_a
        )
    ta["decision_units"][0]["impact_scope"] = ["app/**", "vendor/third.pyc", "vendor/plain.py"]
    atomic_write_yaml(tda, ta)
    run_git(ra, "add", f".ai/tasks/{tid_a}/task.yaml")
    run_git(ra, *_GIT_ID, "commit", "-m", "cover ordinary vendor file in unit scope")
    closeout_check.verify_implementation_range(ra, ba_sub, run_git(ra, "rev-parse", "HEAD"), tid_a)


def test_strict_yaml_errors_unresolvable_and_cli_mode_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, base, head = _make_impl_repo(tmp_path / "yaml-errs", monkeypatch)
    d = root / f".ai/tasks/{TASK}"
    raw_valid = (d / "task.yaml").read_text("utf-8")

    bad_payloads: list[tuple[str, bytes]] = [
        ("utf16", raw_valid.encode("utf-16")),
        ("malformed", b": [unclosed\n"),
        (
            "timestamp_null",
            re.sub(r"created_at: .*", "created_at: !!timestamp null", raw_valid).encode(),
        ),
        (
            "bool_bad",
            re.sub(
                r"worktree_dirty: .*", "worktree_dirty: !!bool no_such_value", raw_valid
            ).encode(),
        ),
        ("int_empty", re.sub(r"base_commit: .*", "base_commit: !!int ''", raw_valid).encode()),
        (
            "float_bad",
            re.sub(r"subject_commit: .*", "subject_commit: !!float _", raw_valid).encode(),
        ),
        ("overflow", re.sub(r"goal: .*", lambda _: 'goal: "\\UFFFFFFFF"', raw_valid).encode()),
        ("recursion", b"[" * 600 + b"]" * 600 + b"\n"),
        ("base_null", re.sub(r"base_commit: .*", "base_commit: null", raw_valid).encode()),
        (
            "base_nonhex",
            re.sub(r"base_commit: .*", "base_commit: not-a-hex-sha", raw_valid).encode(),
        ),
        ("subj_null", re.sub(r"subject_commit: .*", "subject_commit: null", raw_valid).encode()),
    ]
    for name, payload in bad_payloads:
        run_git(root, "switch", "-c", f"bad-{name}", head)
        (d / "task.yaml").write_bytes(payload)
        commit_all(root, f"bad yaml {name}")
        bad_h = run_git(root, "rev-parse", "HEAD")
        with pytest.raises(ValueError):
            closeout_check.verify_implementation_range(root, base, bad_h, TASK)
        cli_res = _cli_sub(
            root, "--implementation-range", "--base", base, "--head", bad_h, "--task", TASK
        )
        assert cli_res.returncode == 1 and "Traceback" not in cli_res.stderr, (name, cli_res.stderr)

    # RF-029 / RF-033: missing schema files & malformed tagged policy YAML -> ValueError & CLI 1.
    run_git(root, "switch", "--detach", head)
    for rel_schema in (".ai/schemas/decision-unit.schema.json", ".ai/schemas/task.schema.json"):
        sp = root / rel_schema
        saved_s = sp.read_bytes()
        sp.unlink()
        try:
            with pytest.raises(ValueError, match="task.yaml is invalid"):
                closeout_check.verify_implementation_range(root, base, head, TASK)
            cli_u = _cli_sub(
                root, "--implementation-range", "--base", base, "--head", head, "--task", TASK
            )
            assert cli_u.returncode == 1 and "Traceback" not in cli_u.stderr
        finally:
            sp.write_bytes(saved_s)

    routing_p = root / ".ai/policy/routing.yaml"
    saved_rt = routing_p.read_bytes()
    try:
        routing_p.write_text("schema_version: !!int ''\n", encoding="utf-8")
        with pytest.raises(ValueError, match="scope or policy check failed"):
            closeout_check.verify_implementation_range(root, base, head, TASK)
        cli_pol = _cli_sub(
            root, "--implementation-range", "--base", base, "--head", head, "--task", TASK
        )
        assert cli_pol.returncode == 1 and "Traceback" not in cli_pol.stderr
    finally:
        routing_p.write_bytes(saved_rt)

    # S-09 / RF-038: every conflicting/incomplete CLI invocation exits 1, while --help exits 0.
    assert _cli_sub(root, "--help").returncode == 0
    ev_dummy = tmp_path / "ev.json"
    ev_dummy.write_text("{}\n", encoding="utf-8")
    conflict_cases = [
        ["--retained", "--implementation-range"],
        ["--verify-evidence", "--task", TASK, "--evidence"],
        ["--retained", "--implementation-range", "--base", base, "--head", head, "--task", TASK],
        ["--retained", "--verify-evidence", "--task", TASK, "--evidence", str(ev_dummy)],
        [
            "--implementation-range",
            "--verify-evidence",
            "--task",
            TASK,
            "--evidence",
            str(ev_dummy),
        ],
        ["--retained", "--reject-other-paths", "--base", base, "--head", head, "--task", TASK],
        [
            "--implementation-range",
            "--reject-other-paths",
            "--base",
            base,
            "--head",
            head,
            "--task",
            TASK,
        ],
        ["--verify-evidence", "--reject-other-paths", "--task", TASK, "--evidence", str(ev_dummy)],
        ["--verify-evidence", "--base", base, "--task", TASK, "--evidence", str(ev_dummy)],
        ["--verify-evidence", "--task", TASK],
        ["--base", base, "--head", head, "--task", TASK, "--evidence", str(ev_dummy)],
        ["--task", TASK],
    ]
    monkeypatch.chdir(root)
    for argv in conflict_cases:
        assert closeout_check.main(argv) == 1, argv
        out = _cli_sub(root, *argv)
        assert out.returncode == 1 and "Ledger verification failed:" in out.stderr, (
            argv,
            out.stderr,
        )


def test_verify_ci_evidence_plan_checks_and_policy_blockers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, base, head = _make_impl_repo(tmp_path / "ci-ev", monkeypatch)
    d = root / f".ai/tasks/{TASK}"
    task = yaml.safe_load((d / "task.yaml").read_bytes())
    task["decision_units"][0]["change_characteristics"] = {
        "mechanical": False,
        "behavior_changed": True,
        "code_modified": True,
        "interaction_scope": "cross_file",
        "regression_risk": True,
        "error_detectability": "high",
    }
    atomic_write_yaml(d / "task.yaml", task)
    cls = json.loads((FIXTURES / "classification.json").read_bytes())
    cls["task_id"] = TASK
    cls["base_commit"] = task["base_commit"]
    cls["subject_commit"] = task["subject_commit"]
    cls["effective_verification_level"] = "V1"
    (d / "classification.json").write_text(json.dumps(cls), encoding="utf-8")

    # Build a valid V1 CI evidence document matching all 10 planned checks.
    v1_ids = (
        "contract",
        "scope",
        "ruff_check",
        "ruff_format_check",
        "smoke",
        "unit_tests",
        "regression_tests",
        "mypy",
        "coverage_xml",
        "diff_coverage",
    )
    base_ev = json.loads((FIXTURES / "evidence.json").read_bytes())
    tmpl_chk = dict(base_ev["checks"][0])
    base_ev["task_id"] = TASK
    base_ev["mode"] = "ci"
    base_ev["conclusion"] = "passed"
    base_ev["verification_level"] = "V1"
    base_ev["attestation_governance_only"] = True
    base_ev["attestation_head"] = head
    base_ev["checks"] = [
        {
            **tmpl_chk,
            "check_id": cid,
            "category": cid,
            "required": True,
            "status": "passed",
            "exit_code": 0,
            "timed_out": False,
            "duration_ms": 10,
            "command_summary": f"python -m {cid}",
        }
        for cid in v1_ids
    ]
    ev_file = tmp_path / "valid-evidence.json"
    ev_file.write_text(json.dumps(base_ev), encoding="utf-8")

    closeout_check.verify_ci_evidence(root, TASK, ev_file)
    monkeypatch.chdir(root)
    assert (
        closeout_check.main(["--verify-evidence", "--task", TASK, "--evidence", str(ev_file)]) == 0
    )
    ok_cli = _cli_sub(root, "--verify-evidence", "--task", TASK, "--evidence", str(ev_file))
    assert ok_cli.returncode == 0 and f"Verified CI evidence for {TASK}" in ok_cli.stdout

    # Separate malformed evidence cases (RF-014, S-03, S-04).
    def _write_mut(name: str, mutate: Any) -> Path:
        obj = json.loads(json.dumps(base_ev))
        mutate(obj)
        p = tmp_path / f"ev-{name}.json"
        p.write_text(json.dumps(obj), encoding="utf-8")
        return p

    cases = [
        ("one_check", lambda o: o.__setitem__("checks", o["checks"][:1]), "do not match planned"),
        (
            "duplicate",
            lambda o: o["checks"].__setitem__(1, dict(o["checks"][0])),
            "duplicate or invalid",
        ),
        ("wrong_task", lambda o: o.__setitem__("task_id", "TASK-9999"), "task_id mismatch"),
        ("req_false", lambda o: o["checks"][0].__setitem__("required", False), "required flag"),
        (
            "failed_chk",
            lambda o: o["checks"][0].__setitem__("status", "failed"),
            "incomplete required check|did not pass",
        ),
        ("exit_nonzero", lambda o: o["checks"][0].__setitem__("exit_code", 1), "contradictory"),
        ("exit_null", lambda o: o["checks"][0].__setitem__("exit_code", None), "contradictory"),
        ("timed_out", lambda o: o["checks"][0].__setitem__("timed_out", True), "contradictory"),
        (
            "local_mode",
            lambda o: (
                o.__setitem__("mode", "local"),
                o.pop("attestation_head", None),
                o.pop("attestation_governance_only", None),
            ),
            "mode must be 'ci'",
        ),
        ("failed_conc", lambda o: o.__setitem__("conclusion", "failed"), "conclusion must be"),
    ]
    for name, fn, pat in cases:
        ep = _write_mut(name, fn)
        with pytest.raises(ValueError, match=pat):
            closeout_check.verify_ci_evidence(root, TASK, ep)
        cli_bad = _cli_sub(root, "--verify-evidence", "--task", TASK, "--evidence", str(ep))
        assert cli_bad.returncode == 1

    # Symlink evidence file rejected.
    sym = tmp_path / "sym-evidence.json"
    try:
        sym.symlink_to(ev_file)
    except OSError:
        pass
    else:
        with pytest.raises(ValueError, match="existing regular file"):
            closeout_check.verify_ci_evidence(root, TASK, sym)

    # S-04: classification.json missing or task_id mismatch rejected.
    saved_cls = (d / "classification.json").read_bytes()
    (d / "classification.json").unlink()
    with pytest.raises(ValueError, match="policy or classification is invalid"):
        closeout_check.verify_ci_evidence(root, TASK, ev_file)
    bad_cls = json.loads(saved_cls)
    bad_cls["task_id"] = "TASK-9999"
    (d / "classification.json").write_text(json.dumps(bad_cls), encoding="utf-8")
    with pytest.raises(ValueError, match="classification.json task_id mismatch"):
        closeout_check.verify_ci_evidence(root, TASK, ev_file)
    (d / "classification.json").write_bytes(saved_cls)

    # S-02 / RF-021 / RF-029: reduced V1 policy, optional contract blocker, and 1-arg unit_tests.
    pol_path = root / ".ai/policy/verification-levels.yaml"
    saved_pol = pol_path.read_bytes()
    try:
        # Missing diff_coverage in V1/V2.
        pol_doc = yaml.safe_load(saved_pol)
        for lv in pol_doc["levels"]:
            lv["checks"] = [c for c in lv["checks"] if c["id"] != "diff_coverage"]
        atomic_write_yaml(pol_path, pol_doc)
        with pytest.raises(ValueError, match="verification plan is invalid"):
            closeout_check.verify_ci_evidence(root, TASK, ev_file)

        # diff_coverage set required: false -> rejected by parse_verification_plan (S-02).
        pol_doc = yaml.safe_load(saved_pol)
        for lv in pol_doc["levels"]:
            for c in lv["checks"]:
                if c["id"] == "diff_coverage":
                    c["required"] = False
        atomic_write_yaml(pol_path, pol_doc)
        with pytest.raises(ValueError, match="verification plan is invalid"):
            closeout_check.verify_ci_evidence(root, TASK, ev_file)

        # Contract optional -> verification_for_task.blocking_reasons non-empty (RF-021).
        pol_doc = yaml.safe_load(saved_pol)
        for lv in pol_doc["levels"]:
            for c in lv["checks"]:
                if c["id"] == "contract":
                    c["required"] = False
        atomic_write_yaml(pol_path, pol_doc)
        with pytest.raises(ValueError, match="task verification decision is blocked"):
            closeout_check.verify_ci_evidence(root, TASK, ev_file)

        # unit_tests command with only ["{python}"] -> IndexError normalized to ValueError (RF-029).
        pol_doc = yaml.safe_load(saved_pol)
        for lv in pol_doc["levels"]:
            for c in lv["checks"]:
                if c["id"] == "unit_tests":
                    c["command"] = ["{python}"]
        atomic_write_yaml(pol_path, pol_doc)
        with pytest.raises(ValueError, match="verification plan is invalid"):
            closeout_check.verify_ci_evidence(root, TASK, ev_file)
        cli_idx = _cli_sub(root, "--verify-evidence", "--task", TASK, "--evidence", str(ev_file))
        assert cli_idx.returncode == 1 and "Traceback" not in cli_idx.stderr
    finally:
        pol_path.write_bytes(saved_pol)

    # RF-033: deeply nested evidence JSON (RecursionError) & non-object evidence schema (TypeError).
    nested_ev_file = tmp_path / "nested-ev.json"
    nested_ev_file.write_bytes(b"[" * 1200 + b"]" * 1200)
    with pytest.raises(ValueError, match="CI evidence is invalid"):
        closeout_check.verify_ci_evidence(root, TASK, nested_ev_file)
    cli_nest = _cli_sub(
        root, "--verify-evidence", "--task", TASK, "--evidence", str(nested_ev_file)
    )
    assert cli_nest.returncode == 1 and "Traceback" not in cli_nest.stderr

    ev_schema_p = root / ".ai/schemas/evidence.schema.json"
    saved_ev_schema = ev_schema_p.read_bytes()
    try:
        ev_schema_p.write_text("[]\n", encoding="utf-8")
        with pytest.raises(ValueError, match="CI evidence is invalid"):
            closeout_check.verify_ci_evidence(root, TASK, ev_file)
        cli_sch = _cli_sub(root, "--verify-evidence", "--task", TASK, "--evidence", str(ev_file))
        assert cli_sch.returncode == 1 and "Traceback" not in cli_sch.stderr
    finally:
        ev_schema_p.write_bytes(saved_ev_schema)

    # RF-047 / RF-049: symlink loop ELOOP (Python 3.11 Path.resolve() RuntimeError) against
    # verified passing implementation-range and V1 CI evidence fixtures.
    closeout_check.verify_implementation_range(root, base, head, TASK)
    closeout_check.verify_ci_evidence(root, TASK, ev_file)
    orig_resolve = Path.resolve

    def _eloop_for(target_name: str) -> Any:
        def _fake_resolve(self: Path, strict: bool = False) -> Path:
            if self.name == target_name:
                raise RuntimeError(f"Symlink loop from {self}")
            return orig_resolve(self, strict=strict)

        return _fake_resolve

    # Case A: changed-path ELOOP in verify_implementation_range.
    monkeypatch.setattr(Path, "resolve", _eloop_for("mod.py"))
    with pytest.raises(ValueError, match="committed PR paths exceed allowed scope: src/mod\\.py"):
        closeout_check.verify_implementation_range(root, base, head, TASK)
    monkeypatch.chdir(root)
    assert (
        closeout_check.main(
            ["--implementation-range", "--base", base, "--head", head, "--task", TASK]
        )
        == 1
    )

    # Case B: classification.json ELOOP in verify_ci_evidence.
    monkeypatch.setattr(Path, "resolve", _eloop_for("classification.json"))
    with pytest.raises(ValueError, match="Symlink loop"):
        closeout_check.verify_ci_evidence(root, TASK, ev_file)
    assert (
        closeout_check.main(["--verify-evidence", "--task", TASK, "--evidence", str(ev_file)]) == 1
    )

    # Case C: logs directory ELOOP in verify_ci_evidence.
    monkeypatch.setattr(Path, "resolve", _eloop_for("logs"))
    with pytest.raises(ValueError, match="Symlink loop"):
        closeout_check.verify_ci_evidence(root, TASK, ev_file)
    assert (
        closeout_check.main(["--verify-evidence", "--task", TASK, "--evidence", str(ev_file)]) == 1
    )
    monkeypatch.setattr(Path, "resolve", orig_resolve)

    # Case D: real 2-node symlink loop on classification.json using the passing V1 CI ev_file.
    cls_p = d / "classification.json"
    saved_cls_loop = cls_p.read_bytes()
    loop_b = d / ".loop-b.json"
    try:
        cls_p.unlink()
        cls_p.symlink_to(loop_b)
        loop_b.symlink_to(cls_p)
    except OSError:
        if not cls_p.exists():
            cls_p.write_bytes(saved_cls_loop)
    else:
        try:
            with pytest.raises(ValueError, match="policy or classification is invalid"):
                closeout_check.verify_ci_evidence(root, TASK, ev_file)
            cli_loop = _cli_sub(
                root, "--verify-evidence", "--task", TASK, "--evidence", str(ev_file)
            )
            assert (
                cli_loop.returncode == 1
                and "Traceback" not in cli_loop.stderr
                and "policy or classification is invalid" in cli_loop.stderr
            )
        finally:
            if cls_p.is_symlink() or cls_p.exists():
                cls_p.unlink()
            if loop_b.is_symlink() or loop_b.exists():
                loop_b.unlink()
            cls_p.write_bytes(saved_cls_loop)
