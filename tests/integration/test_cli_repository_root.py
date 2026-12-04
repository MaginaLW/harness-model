"""Acceptance checks for CLI roots, invocation paths, and Git boundary failures."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_start_command import create_repository, run_git

from aiflow import cli, contracts, git_context
from aiflow.errors import AiflowError
from tests.e2e.scenario_support import snap_tree


def _deep(repo: Path) -> Path:
    p = repo / "folder/nested"
    p.mkdir(parents=True)
    return p


def test_real_start_status_validate_and_entry_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for from_sub in (False, True):
        repo = create_repository(tmp_path / f"s_{from_sub}")
        inv = _deep(repo) if from_sub else repo
        monkeypatch.chdir(inv)
        assert (
            cli.main(["start", "--objective", "bounded root task", "--allow", "tracked.txt"]) == 0
        )
        task = repo / ".ai/tasks/TASK-0001"
        assert capsys.readouterr().out.splitlines() == ["TASK-0001", str(task.resolve())]
        assert (
            (task / "task.yaml").is_file()
            and Path.cwd() == inv
            and (not from_sub or not (inv / ".ai").exists())
        )

    repo = create_repository(tmp_path / "eq")
    inv = _deep(repo)
    monkeypatch.chdir(repo)
    assert cli.main(["start", "--objective", "same", "--allow", "tracked.txt"]) == 0
    capsys.readouterr()
    assert cli.main(["status", "TASK-0001", "--format", "json"]) == 0
    exp_st = json.loads(capsys.readouterr().out)
    assert (
        cli.main(["validate", "TASK-0001"]) == 0 and capsys.readouterr().out == "TASK-0001 valid\n"
    )
    bef = snap_tree(repo / ".ai")
    monkeypatch.chdir(inv)
    monkeypatch.setattr(os, "chdir", lambda *_a: pytest.fail("CLI must never chdir"))
    assert (
        cli.main(["status", "TASK-0001", "--format", "json"]) == 0
        and json.loads(capsys.readouterr().out) == exp_st
    )
    assert (
        cli.main(["validate", "TASK-0001"]) == 0 and capsys.readouterr().out == "TASK-0001 valid\n"
    )
    assert snap_tree(repo / ".ai") == bef and Path.cwd() == inv
    monkeypatch.undo()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(git_context, "_run_git", lambda *_a, **_kw: pytest.fail("entry Git"))
    monkeypatch.setattr(cli, "summarize_task", lambda *_a: pytest.fail("entry service"))
    for argv, exp in [
        ([], None),
        (["--help"], 0),
        (["--version"], 0),
        (["status", "--help"], 0),
        (["--unknown"], 2),
        (["status"], 2),
    ]:
        if exp is None:
            assert cli.main(argv) == 0
        else:
            with pytest.raises(SystemExit) as caught:
                cli.main(argv)
            assert caught.value.code == exp
        cap = capsys.readouterr()
        assert "Traceback" not in cap.out + cap.err and Path.cwd() == tmp_path


@pytest.mark.parametrize(
    "cmd",
    [
        "answer",
        "approve",
        "review-record",
        "observe",
        "gate",
        "verify",
        "review-output",
        "begin",
        "start-recover",
    ],
)
def test_commands_use_invocation_paths_and_one_root_schema_scope(
    cmd: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_repository(tmp_path / "repository")
    inv = _deep(repo)
    sp = repo / ".ai/schemas/task.schema.json"
    sp.write_text(
        json.dumps({**json.loads(sp.read_text(encoding="utf-8")), "title": "dispatch schema"}),
        encoding="utf-8",
    )
    for d, mk in ((repo, "root-decoy"), (inv, "invocation")):
        (d / "request.json").write_text(mk, encoding="utf-8")
        (d / "result.json").write_text(mk, encoding="utf-8")
        (d / "runs").mkdir()
        (d / "runs/marker").write_text(mk, encoding="utf-8")
    bef = snap_tree(repo / ".ai")
    monkeypatch.chdir(inv)
    monkeypatch.setattr(os, "chdir", lambda *_a: pytest.fail("chdir"))
    seen: list[Path] = []
    tid, rdir = "TASK-0001", repo / ".ai/tasks/TASK-0001"

    def chk(root: Path, path: Path | None = None) -> None:
        assert (
            root == repo.resolve()
            and Path.cwd() == inv
            and contracts.load_schema("task")["title"] == "dispatch schema"
        )
        if path is not None:
            assert (
                path.resolve() == inv / "request.json"
                and path.read_text(encoding="utf-8") == "invocation"
            )
        seen.append(root)

    def _ver(r: Path, _t: str, **kw: Any) -> SimpleNamespace:
        chk(r)
        assert (
            kw["ci_run_dir"].resolve() == inv / "runs"
            and (kw["ci_run_dir"] / "marker").read_text() == "invocation"
        )
        kw["output"].write_text("native-output", encoding="utf-8")
        return SimpleNamespace(task_id=tid, state=None, conclusion="passed")

    table: dict[str, tuple[str, str, Any, str, int]] = {
        "answer": (
            "answer TASK-0001 --options-file request.json --select A --actor o --reason c",
            "answer_task",
            lambda r, _t, **kw: (
                chk(r, kw["options_file"]),
                SimpleNamespace(task={"current_state": "READY_TO_IMPLEMENT"}),
            )[1],
            "",
            0,
        ),
        "approve": (
            "approve TASK-0001 --type action --action-file request.json --actor o --reason a",
            "approve_task",
            lambda r, _t, **kw: (
                chk(r, kw["action_file"]),
                SimpleNamespace(task={"current_state": "READY_TO_IMPLEMENT"}),
            )[1],
            "",
            0,
        ),
        "review-record": (
            "review record TASK-0001 --input request.json --actor reviewer",
            "record_review",
            lambda r, _t, **kw: (
                chk(r, kw["input_path"]),
                SimpleNamespace(record={"review_id": "REV-0001", "revision": 1}),
            )[1],
            "",
            0,
        ),
        "observe": (
            "observe TASK-0001 --input request.json --mode dry-run",
            "run_observation_file",
            lambda r, _t, ip, **_kw: (
                chk(r, ip),
                SimpleNamespace(decision=SimpleNamespace(execution_allowed=False)),
            )[1],
            "",
            2,
        ),
        "gate": (
            "gate TASK-0001 --evidence request.json",
            "evaluate_gate",
            lambda r, _t, **kw: (
                chk(r, kw["evidence_path"]),
                SimpleNamespace(passed=True, to_text=lambda: "native Gate"),
            )[1],
            "",
            0,
        ),
        "verify": (
            "verify TASK-0001 --ci --ci-run-dir runs --output result.json",
            "verify_task",
            _ver,
            "",
            0,
        ),
        "review-output": (
            "review context TASK-0001 --stage design --output result.json",
            "build_review_context",
            lambda r, _t, _s: (chk(r), {"resource": "selected-root"})[1],
            f"{(inv / 'result.json').resolve()}\n",
            0,
        ),
        "begin": (
            f"begin {tid} --actor impl",
            "begin_task",
            SimpleNamespace(task={"current_state": "IMPLEMENTING"}),
            f"{tid} IMPLEMENTING\n",
            0,
        ),
        "start-recover": (
            f"start --recover {tid}",
            "recover_task",
            SimpleNamespace(task_id=tid, task_directory=rdir),
            f"{tid}\n{rdir.resolve()}\n",
            0,
        ),
    }
    raw_cmd, svc, val_or_fn, exp_out, rc = table[cmd]
    monkeypatch.setattr(
        cli, svc, val_or_fn if callable(val_or_fn) else lambda r, *_a, **_kw: (chk(r), val_or_fn)[1]
    )
    monkeypatch.setattr(cli, "serialize_observation_result", lambda _v: {"native": True})
    assert (
        cli.main(raw_cmd.split()) == rc
        and seen == [repo.resolve()]
        and snap_tree(repo / ".ai") == bef
    )
    assert (repo / "result.json").read_text(encoding="utf-8") == "root-decoy"
    if exp_out:
        assert capsys.readouterr().out == exp_out


def test_schema_restoration_single_lookup_and_git_boundary_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = create_repository(tmp_path / "first"), create_repository(tmp_path / "second")
    for r in (first, second):
        sp = r / ".ai/schemas/task.schema.json"
        sp.write_text(
            json.dumps({**json.loads(sp.read_text(encoding="utf-8")), "title": r.name}),
            encoding="utf-8",
        )

    def st(root: Path, _t: str) -> SimpleNamespace:
        assert contracts.load_schema("task")["title"] == root.name
        if root == second:
            raise AiflowError("sentinel", code="TEST_FAILURE")
        return SimpleNamespace(to_text=lambda: "ok")

    monkeypatch.setattr(cli, "summarize_task", st)
    with contracts.schema_directory_context(first / ".ai/schemas"):
        for r, rc in ((first, 0), (second, 1)):
            monkeypatch.chdir(_deep(r))
            assert (
                cli.main(["status", "TASK-0001"]) == rc
                and contracts.load_schema("task")["title"] == "first"
            )

    r_once = create_repository(tmp_path / "once")
    monkeypatch.chdir(_deep(r_once))
    orig, seen = git_context._run_git, []
    monkeypatch.setattr(
        git_context,
        "_run_git",
        lambda cwd, a, *, failure_code: (seen.append(a), orig(cwd, a, failure_code=failure_code))[
            1
        ],
    )
    monkeypatch.setattr(cli, "summarize_task", lambda r, _t: SimpleNamespace(to_text=lambda: "ok"))
    assert cli.main(["status", "TASK-0001"]) == 0 and seen == [("rev-parse", "--show-toplevel")]
    monkeypatch.undo()

    wt = tmp_path / "linked"
    run_git(r_once, "worktree", "add", "--detach", str(wt), "HEAD")
    assert git_context.resolve_repository_root(_deep(wt)) == wt.resolve()

    parent = create_repository(tmp_path / "parent")
    nested = parent / "nested"
    nested.mkdir()
    run_git(nested, "init", "-b", "main")
    bef = snap_tree(parent / ".ai")
    monkeypatch.chdir(nested)
    assert (
        cli.main(["start", "--objective", "r", "--allow", "tracked.txt"]) == 1
        and snap_tree(parent / ".ai") == bef
    )

    for mkr in ("directory", "file"):
        p2 = create_repository(tmp_path / f"p_{mkr}")
        n2 = p2 / "nested"
        n2.mkdir()
        run_git(n2, "init", "-b", "main") if mkr == "directory" else run_git(
            p2, "worktree", "add", "--detach", str(n2), "HEAD"
        )
        if mkr == "file":
            for f in (n2 / ".ai").rglob("*"):
                if f.is_file():
                    f.unlink()
        inv = _deep(n2)
        monkeypatch.setenv("GIT_DIR", str(p2 / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(p2))
        monkeypatch.chdir(inv)
        assert cli.main(["start", "--objective", "r", "--allow", "tracked.txt"]) == 1
        with pytest.raises(AiflowError) as c0:
            git_context.resolve_repository_root(inv)
        assert c0.value.code == "GIT_ROOT_INVALID"

    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    for bare in (False, True):
        tgt = tmp_path / f"nw_{bare}/t"
        tgt.mkdir(parents=True)
        run_git(tgt, "init", "--bare") if bare else (tgt.parent / ".git").write_text(
            "gitdir: absent\n", encoding="utf-8"
        )
        with pytest.raises(AiflowError) as c1:
            git_context.resolve_repository_root(tgt)
        assert c1.value.code == "GIT_NOT_REPOSITORY"

    with monkeypatch.context() as mp:
        mp.setattr(git_context, "_run_git", lambda *_a, **_kw: str(tmp_path / "elsewhere"))
        with pytest.raises(AiflowError):
            git_context.resolve_repository_root(tmp_path)
    monkeypatch.setattr(
        git_context.subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(["git"], 10)),
    )
    with pytest.raises(AiflowError) as c2:
        git_context.resolve_repository_root(tmp_path)
    assert c2.value.code == "GIT_COMMAND_TIMEOUT"
    monkeypatch.setattr(
        git_context.subprocess,
        "run",
        lambda *a, **_kw: subprocess.CompletedProcess(a, 0, stdout=b"\xff", stderr=b""),
    )
    with pytest.raises(AiflowError) as c3:
        git_context.resolve_repository_root(tmp_path)
    assert c3.value.code == "GIT_OUTPUT_INVALID"
