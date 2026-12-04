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


def _deep(repo: Path) -> Path:
    p = repo / "folder/nested"
    p.mkdir(parents=True)
    return p


def _snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
        for p in root.rglob("*")
    }


@pytest.mark.parametrize("from_sub", [False, True])
def test_real_start_writes_only_discovered_root_and_preserves_cwd(
    from_sub: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = create_repository(tmp_path / "repository")
    inv = _deep(repo) if from_sub else repo
    monkeypatch.chdir(inv)
    assert cli.main(["start", "--objective", "bounded root task", "--allow", "tracked.txt"]) == 0
    task = repo / ".ai/tasks/TASK-0001"
    assert capsys.readouterr().out.splitlines() == ["TASK-0001", str(task.resolve())]
    assert (
        (task / "task.yaml").is_file()
        and Path.cwd() == inv
        and (not from_sub or not (inv / ".ai").exists())
    )


def test_real_status_and_validate_identical_at_root_and_deep_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_repository(tmp_path / "repository")
    inv = _deep(repo)
    monkeypatch.chdir(repo)
    assert cli.main(["start", "--objective", "same task", "--allow", "tracked.txt"]) == 0
    capsys.readouterr()
    assert cli.main(["status", "TASK-0001", "--format", "json"]) == 0
    exp_st = json.loads(capsys.readouterr().out)
    assert cli.main(["validate", "TASK-0001"]) == 0
    exp_val = capsys.readouterr()
    assert exp_val.out == "TASK-0001 valid\n" and exp_val.err == ""
    before = _snapshot(repo / ".ai")
    monkeypatch.chdir(inv)
    monkeypatch.setattr(os, "chdir", lambda *_a: pytest.fail("CLI must never chdir"))

    assert cli.main(["status", "TASK-0001", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == exp_st
    assert cli.main(["validate", "TASK-0001"]) == 0
    act_val = capsys.readouterr()
    assert (act_val.out, act_val.err) == (exp_val.out, exp_val.err)
    assert _snapshot(repo / ".ai") == before and Path.cwd() == inv


@pytest.mark.parametrize(
    "arguments, expected",
    [
        ([], None),
        (["--help"], 0),
        (["--version"], 0),
        (["status", "--help"], 0),
        (["--unknown"], 2),
        (["status"], 2),
    ],
)
def test_repository_free_entry_points(
    arguments: list[str],
    expected: int | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(git_context, "_run_git", lambda *_a, **_kw: pytest.fail("entry Git"))
    monkeypatch.setattr(cli, "summarize_task", lambda *_a: pytest.fail("entry service"))
    if expected is None:
        assert cli.main(arguments) == 0
    else:
        with pytest.raises(SystemExit) as caught:
            cli.main(arguments)
        assert caught.value.code == expected
    cap = capsys.readouterr()
    assert "Traceback" not in cap.out + cap.err and Path.cwd() == tmp_path


@pytest.mark.parametrize(
    "command", ["answer", "approve", "review-record", "observe", "gate", "verify", "review-output"]
)
def test_explicit_file_arguments_stay_relative_to_invocation(
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = create_repository(tmp_path / "repository")
    inv = _deep(repo)
    for d, mk in ((repo, "root-decoy"), (inv, "invocation")):
        (d / "request.json").write_text(mk, encoding="utf-8")
        (d / "result.json").write_text(mk, encoding="utf-8")
        (d / "runs").mkdir()
        (d / "runs/marker").write_text(mk, encoding="utf-8")
    monkeypatch.chdir(inv)
    monkeypatch.setattr(os, "chdir", lambda *_a: pytest.fail("chdir"))
    seen: list[Path] = []

    def chk(root: Path, path: Path | None = None) -> None:
        assert (
            root == repo.resolve()
            and Path.cwd() == inv
            and contracts.load_schema("task")["title"] == "AI Flow task"
        )
        if path is not None:
            assert (
                path.resolve() == inv / "request.json"
                and path.read_text(encoding="utf-8") == "invocation"
            )
        seen.append(root)

    def _tr(r: Path, _t: str, **kw: Any) -> SimpleNamespace:
        chk(r, kw["options_file"] if command == "answer" else kw["action_file"])
        return SimpleNamespace(task={"current_state": "READY_TO_IMPLEMENT"})

    def _ver(r: Path, _t: str, **kw: Any) -> SimpleNamespace:
        chk(r)
        assert (
            kw["ci_run_dir"].resolve() == inv / "runs"
            and (kw["ci_run_dir"] / "marker").read_text(encoding="utf-8") == "invocation"
        )
        assert kw["output"].resolve() == inv / "result.json"
        kw["output"].write_text("native-output", encoding="utf-8")
        return SimpleNamespace(task_id="TASK-0001", state=None, conclusion="passed")

    patches = {
        "answer_task": _tr,
        "approve_task": _tr,
        "record_review": lambda r, _t, **kw: (
            chk(r, kw["input_path"]),
            SimpleNamespace(record={"review_id": "REV-0001", "revision": 1}),
        )[1],
        "run_observation_file": lambda r, _t, ip, **_kw: (
            chk(r, ip),
            SimpleNamespace(decision=SimpleNamespace(execution_allowed=False)),
        )[1],
        "evaluate_gate": lambda r, _t, **kw: (
            chk(r, kw["evidence_path"]),
            SimpleNamespace(passed=True, to_text=lambda: "native Gate"),
        )[1],
        "verify_task": _ver,
        "build_review_context": lambda r, _t, _s: (chk(r), {"resource": "selected-root"})[1],
        "serialize_observation_result": lambda _v: {"native": True},
    }
    for k, fn in patches.items():
        monkeypatch.setattr(cli, k, fn)
    args = {
        "answer": [
            "answer",
            "TASK-0001",
            "--options-file",
            "request.json",
            "--select",
            "A",
            "--actor",
            "owner",
            "--reason",
            "choice",
        ],
        "approve": [
            "approve",
            "TASK-0001",
            "--type",
            "action",
            "--action-file",
            "request.json",
            "--actor",
            "owner",
            "--reason",
            "action",
        ],
        "review-record": [
            "review",
            "record",
            "TASK-0001",
            "--input",
            "request.json",
            "--actor",
            "reviewer",
        ],
        "observe": ["observe", "TASK-0001", "--input", "request.json", "--mode", "dry-run"],
        "gate": ["gate", "TASK-0001", "--evidence", "request.json"],
        "verify": [
            "verify",
            "TASK-0001",
            "--ci",
            "--ci-run-dir",
            "runs",
            "--output",
            "result.json",
        ],
        "review-output": [
            "review",
            "context",
            "TASK-0001",
            "--stage",
            "design",
            "--output",
            "result.json",
        ],
    }[command]
    assert cli.main(args) == (2 if command == "observe" else 0)
    assert (
        seen == [repo.resolve()]
        and (repo / "result.json").read_text(encoding="utf-8") == "root-decoy"
        and Path.cwd() == inv
    )
    if command == "verify":
        assert (inv / "result.json").read_text(encoding="utf-8") == "native-output"
    elif command == "review-output":
        assert json.loads((inv / "result.json").read_text(encoding="utf-8")) == {
            "resource": "selected-root"
        }
        assert capsys.readouterr().out.strip() == str((inv / "result.json").resolve())


@pytest.mark.parametrize(
    "command",
    [
        "begin",
        "close",
        "classify",
        "freeze",
        "escalate",
        "resolve",
        "review-show",
        "review-resolve",
        "scope",
        "sync",
        "start-recover",
    ],
)
def test_remaining_business_dispatches_use_one_root_schema_scope(
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = create_repository(tmp_path / "repository")
    inv = _deep(repo)
    sp = repo / ".ai/schemas/task.schema.json"
    sp.write_text(
        json.dumps(
            {**json.loads(sp.read_text(encoding="utf-8")), "title": "dispatch repository schema"}
        ),
        encoding="utf-8",
    )
    before = _snapshot(repo / ".ai")
    monkeypatch.chdir(inv)
    monkeypatch.setattr(os, "chdir", lambda *_a: pytest.fail("chdir"))
    seen: list[Path] = []
    tid, subj, rdir = "TASK-0001", "a" * 40, repo / ".ai/tasks/TASK-0001"
    table = {
        "begin": (
            ["begin", tid, "--actor", "implementer"],
            "begin_task",
            SimpleNamespace(task={"current_state": "IMPLEMENTING"}),
            f"{tid} IMPLEMENTING\n",
        ),
        "close": (
            ["close", tid, "--result", "merged", "--merge-commit", subj, "--actor", "owner"],
            "close_task",
            SimpleNamespace(task={"current_state": "MERGED"}),
            f"{tid} MERGED\n",
        ),
        "classify": (
            ["classify", tid, "--actor", "classifier"],
            "classify_task",
            {"effective_route": "REVIEW"},
            f"{tid} REVIEW\n",
        ),
        "freeze": (
            ["freeze", tid, "--actor", "specifier"],
            "freeze_task",
            SimpleNamespace(task={"current_state": "READY_TO_IMPLEMENT"}),
            f"{tid} READY_TO_IMPLEMENT\n",
        ),
        "escalate": (
            [
                "escalate",
                tid,
                "--to",
                "REVIEW",
                "--reason-code",
                "scope_expanded",
                "--impact",
                "bounded scope",
                "--next-step",
                "review scope",
                "--actor",
                "reviewer",
            ],
            "escalate_task",
            SimpleNamespace(task={"current_state": "ESCALATED"}),
            f"{tid} ESCALATED\n",
        ),
        "resolve": (
            [
                "resolve",
                tid,
                "--condition",
                "scope assessed",
                "--evidence-ref",
                "reviews/REV-0001-r0001.json",
                "--reason",
                "existing evidence",
                "--actor",
                "owner",
            ],
            "record_resolution",
            SimpleNamespace(task={"current_state": "ESCALATED"}),
            f"{tid} ESCALATED\n",
        ),
        "review-show": (
            ["review", "show", tid, "--format", "json"],
            "list_review_records",
            (),
            json.dumps({"task_id": tid, "reviews": []}, sort_keys=True) + "\n",
        ),
        "review-resolve": (
            [
                "review",
                "resolve",
                tid,
                "--review",
                "REV-0001",
                "--finding",
                "F-001",
                "--reason",
                "resolved",
                "--actor",
                "reviewer",
            ],
            "resolve_review_finding",
            SimpleNamespace(record={"review_id": "REV-0001", "revision": 2}),
            f"{tid} REV-0001 r0002\n",
        ),
        "scope": (["scope", tid], "validate_task_scope", None, f"{tid} scope-valid\n"),
        "sync": (
            ["sync", tid, "--actor", "verifier"],
            "evaluate_and_sync_verification_subject",
            SimpleNamespace(subject_commit=subj),
            f"{tid} {subj}\n",
        ),
        "start-recover": (
            ["start", "--recover", tid],
            "recover_task",
            SimpleNamespace(task_id=tid, task_directory=rdir),
            f"{tid}\n{rdir.resolve()}\n",
        ),
    }
    argv, svc, res, exp_out = table[command]

    def business(root: Path, *_a: object, **_kw: Any) -> Any:
        assert (
            root == repo.resolve()
            and Path.cwd() == inv
            and contracts.load_schema("task")["title"] == "dispatch repository schema"
        )
        seen.append(root)
        return res

    monkeypatch.setattr(cli, svc, business)
    assert cli.main(argv) == 0 and Path.cwd() == inv and _snapshot(repo / ".ai") == before
    cap = capsys.readouterr()
    assert cap.out == exp_out and cap.err == "" and seen == [repo.resolve()]


def test_schema_restoration_single_lookup_and_worktree_roots(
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
            raise AiflowError("business sentinel", code="TEST_BUSINESS_FAILURE")
        return SimpleNamespace(to_text=lambda: "native summary")

    monkeypatch.setattr(cli, "summarize_task", st)
    with contracts.schema_directory_context(first / ".ai/schemas"):
        for r, rc in ((first, 0), (second, 1)):
            inv = _deep(r)
            monkeypatch.chdir(inv)
            assert (
                cli.main(["status", "TASK-0001"]) == rc
                and contracts.load_schema("task")["title"] == "first"
                and Path.cwd() == inv
            )

    r_once = create_repository(tmp_path / "once")
    inv_once = _deep(r_once)
    monkeypatch.chdir(inv_once)
    orig, seen = git_context._run_git, []
    monkeypatch.setattr(
        git_context,
        "_run_git",
        lambda cwd, args, *, failure_code: (
            seen.append(args),
            orig(cwd, args, failure_code=failure_code),
        )[1],
    )
    monkeypatch.setattr(
        cli,
        "summarize_task",
        lambda r, _t: (
            assert_eq := r == r_once.resolve(),
            SimpleNamespace(to_text=lambda: "ok" if assert_eq else ""),
        )[1],
    )
    assert cli.main(["status", "TASK-0001"]) == 0 and seen == [("rev-parse", "--show-toplevel")]
    monkeypatch.undo()

    wt = tmp_path / "linked"
    run_git(r_once, "worktree", "add", "--detach", str(wt), "HEAD")
    assert (wt / ".git").is_file() and git_context.resolve_repository_root(
        _deep(wt)
    ) == wt.resolve()
    assert git_context.collect_git_context(wt).repository_path == wt.resolve().as_posix()


def test_git_boundary_isolations_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = create_repository(tmp_path / "parent")
    nested = parent / "nested"
    nested.mkdir()
    run_git(nested, "init", "-b", "main")
    bef = _snapshot(parent / ".ai")
    monkeypatch.chdir(nested)
    assert cli.main(["start", "--objective", "reject", "--allow", "tracked.txt"]) == 1
    assert (
        not (nested / ".ai").exists() and _snapshot(parent / ".ai") == bef and Path.cwd() == nested
    )

    for marker in ("directory", "file"):
        p2 = create_repository(tmp_path / f"p_{marker}")
        n2 = p2 / "nested"
        n2.mkdir()
        if marker == "directory":
            run_git(n2, "init", "-b", "main")
        else:
            run_git(p2, "worktree", "add", "--detach", str(n2), "HEAD")
            for f in (n2 / ".ai").rglob("*"):
                if f.is_file():
                    f.unlink()
        inv = _deep(n2)
        monkeypatch.setenv("GIT_DIR", str(p2 / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(p2))
        monkeypatch.chdir(inv)
        b2 = _snapshot(p2 / ".ai")
        assert (
            cli.main(["start", "--objective", "reject", "--allow", "tracked.txt"]) == 1
            and _snapshot(p2 / ".ai") == b2
        )
        with pytest.raises(AiflowError) as caught:
            git_context.resolve_repository_root(inv)
        assert caught.value.code == "GIT_ROOT_INVALID" and Path.cwd() == inv

    r_rel = create_repository(tmp_path / "rel")
    inv_r = _deep(r_rel)
    monkeypatch.setenv("GIT_DIR", "../../.git")
    monkeypatch.setenv("GIT_WORK_TREE", "../..")
    assert git_context.resolve_repository_root(inv_r) == r_rel.resolve()
    with pytest.raises(AiflowError) as caught:
        git_context.collect_git_context(inv_r)
    assert caught.value.code == "GIT_HEAD_UNAVAILABLE"

    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    for bare in (False, True):
        tgt = tmp_path / f"nw_{bare}" / "t"
        tgt.mkdir(parents=True)
        if bare:
            run_git(tgt, "init", "--bare")
        else:
            (tgt.parent / ".git").write_text("gitdir: absent\n", encoding="utf-8")
        with pytest.raises(AiflowError) as caught:
            git_context.resolve_repository_root(tgt)
        assert caught.value.code == "GIT_NOT_REPOSITORY"

    req = tmp_path / "repository-extra"
    req.mkdir()
    with monkeypatch.context() as mp:
        for out in ("", "repository", str(tmp_path / "elsewhere"), str(tmp_path / "repository")):
            mp.setattr(git_context, "_run_git", lambda *_a, o=out, **_kw: o)
            with pytest.raises(AiflowError):
                git_context.resolve_repository_root(req)

    monkeypatch.setattr(
        git_context.subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(["git"], git_context.GIT_TIMEOUT_SECONDS)
        ),
    )
    with pytest.raises(AiflowError) as c1:
        git_context.resolve_repository_root(tmp_path)
    assert c1.value.code == "GIT_COMMAND_TIMEOUT" and c1.value.details["timeout_seconds"] == 10
    monkeypatch.setattr(
        git_context.subprocess,
        "run",
        lambda *a, **_kw: subprocess.CompletedProcess(a, 0, stdout=b"\xff", stderr=b""),
    )
    with pytest.raises(AiflowError) as c2:
        git_context.resolve_repository_root(tmp_path)
    assert c2.value.code == "GIT_OUTPUT_INVALID"
