"""Git context collection tests using isolated repositories."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiflow import git_context
from aiflow.contracts import validate_contract
from aiflow.errors import AiflowError
from aiflow.git_context import GIT_TIMEOUT_SECONDS, collect_git_context, task_numbers_in_refs
from tests._support import run_git

REPOSITORY_ID = "123e4567-e89b-42d3-a456-426614174000"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SEED_REPOSITORY: Path | None = None

STATUS_HEADERS = "# branch.oid " + "1" * 40 + "\0# branch.head main\0"
ORDINARY = "1 .M N... 100644 100644 100644 " + "2" * 40 + " " + "3" * 40 + " "
RENAME = "2 R. N... 100644 100644 100644 " + "2" * 40 + " " + "3" * 40 + " R100 "
UNMERGED = (
    "u UU N... 100644 100644 100644 100644 " + "2" * 40 + " " + "3" * 40 + " " + "4" * 40 + " "
)


def _commit_all(repository: Path, message: str) -> None:
    run_git(repository, "add", "-A")
    run_git(
        repository,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        message,
    )


def _init_seed(path: Path) -> Path:
    path.mkdir()
    run_git(path, "init", "-b", "main")
    (path / ".ai").mkdir()
    (path / ".ai" / "repository-id").write_text(f"{REPOSITORY_ID}\n", encoding="utf-8")
    (path / "tracked.txt").write_text("initial\n", encoding="utf-8")
    (path / "folder").mkdir()
    (path / "folder" / "nested.txt").write_text("nested\n", encoding="utf-8")
    _commit_all(path, "initial")
    return path


@pytest.fixture(scope="module", autouse=True)
def _git_context_seed_repository(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _SEED_REPOSITORY
    _SEED_REPOSITORY = _init_seed(tmp_path_factory.mktemp("git-context-seed") / "repo")
    try:
        yield
    finally:
        _SEED_REPOSITORY = None


def create_repository(path: Path) -> Path:
    if _SEED_REPOSITORY is not None:
        shutil.copytree(_SEED_REPOSITORY, path)
        return path
    return _init_seed(path)


def test_collect_clean_branch_detached_dirty_and_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "repository")
    tracked = repo / "tracked.txt"
    st = tracked.stat()
    os.utime(tracked, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    idx = repo / ".git" / "index"
    before = (idx.stat().st_ino, idx.stat().st_mtime_ns, idx.read_bytes())

    ctx = collect_git_context(repo)
    assert ctx.repository_id == REPOSITORY_ID
    assert ctx.repository_path == repo.resolve().as_posix()
    assert ctx.branch == "main" and ctx.head == run_git(repo, "rev-parse", "HEAD")
    assert not ctx.worktree_dirty and ctx.dirty_paths == ()
    assert (idx.stat().st_ino, idx.stat().st_mtime_ns, idx.read_bytes()) == before
    assert os.environ["GIT_OPTIONAL_LOCKS"] == "1"

    copied = tmp_path / "different absolute checkout"
    shutil.copytree(repo, copied)
    c_ctx = collect_git_context(copied)
    assert c_ctx.repository_id == ctx.repository_id and c_ctx.head == ctx.head
    assert c_ctx.repository_path != ctx.repository_path

    (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    (repo / "folder" / "nested.txt").write_text("changed nested\n", encoding="utf-8")
    dirty = collect_git_context(repo)
    assert dirty.worktree_dirty and dirty.dirty_paths == ("folder/nested.txt", "tracked.txt")

    run_git(repo, "switch", "-c", "feature/context")
    assert collect_git_context(repo).branch == "feature/context"
    run_git(repo, "checkout", "--detach", "HEAD")
    assert collect_git_context(repo).branch == "DETACHED"


@pytest.mark.parametrize(
    "dirty_path", ["folder/new.txt", "/absolute.txt", "../outside.txt", "folder\\file.txt"]
)
def test_task_contract_dirty_paths_validation(dirty_path: str) -> None:
    fixture = json.loads(
        (PROJECT_ROOT / "tests/fixtures/contracts/valid/task.json").read_text(encoding="utf-8")
    )
    fixture["worktree_dirty_paths"] = [dirty_path]
    errs = validate_contract("task", fixture)
    assert (errs == []) is (dirty_path == "folder/new.txt")


def test_git_context_error_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(AiflowError) as caught:
        collect_git_context(tmp_path)
    assert caught.value.code == "GIT_NOT_REPOSITORY" and "SHOULD_NOT_APPEAR" not in str(
        caught.value.to_dict()
    )

    empty = tmp_path / "empty"
    empty.mkdir()
    run_git(empty, "init", "-b", "main")
    (empty / ".ai").mkdir()
    (empty / ".ai/repository-id").write_text(f"{REPOSITORY_ID}\n", encoding="utf-8")
    with pytest.raises(AiflowError) as caught:
        collect_git_context(empty)
    assert caught.value.code == "GIT_HEAD_UNAVAILABLE"

    repo = create_repository(tmp_path / "bad_id")
    (repo / ".ai/repository-id").write_text("not-a-uuid\n", encoding="utf-8")
    with pytest.raises(AiflowError) as caught:
        collect_git_context(repo)
    assert caught.value.code == "GIT_REPOSITORY_ID_INVALID"

    orig = git_context._run_git
    monkeypatch.setattr(
        git_context,
        "_run_git",
        lambda cwd, args, *, failure_code: (
            "# branch.oid not-a-commit\0# branch.head main\0"
            if args[0] == "status"
            else orig(cwd, args, failure_code=failure_code)
        ),
    )
    with pytest.raises(AiflowError) as caught:
        collect_git_context(create_repository(tmp_path / "bad_head"))
    assert caught.value.code == "GIT_HEAD_INVALID"

    monkeypatch.setattr(
        git_context.subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(["git"], GIT_TIMEOUT_SECONDS)
        ),
    )
    with pytest.raises(AiflowError) as caught:
        collect_git_context(tmp_path)
    assert (
        caught.value.code == "GIT_COMMAND_TIMEOUT" and caught.value.details["timeout_seconds"] == 10
    )


def test_production_git_commands_use_fixed_argument_arrays_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repository"
    (repo / ".ai").mkdir(parents=True)
    (repo / ".ai/repository-id").write_text(f"{REPOSITORY_ID}\n", encoding="utf-8")
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    monkeypatch.setenv("AIFLOW_TEST_INHERITED", "preserved")
    parent_env = dict(os.environ)
    resps = iter(
        [
            (0, f"{repo}\n".encode()),
            (0, b"# branch.oid " + b"1" * 40 + b"\0# branch.head main\0"),
            (0, b"main\n"),
            (0, b""),
        ]
    )
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    def fake_run(args: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((tuple(args), kw))
        rc, out = next(resps)
        return subprocess.CompletedProcess(args, rc, stdout=out, stderr=b"")

    monkeypatch.setattr(git_context.subprocess, "run", fake_run)
    collect_git_context(repo)
    assert git_context._is_ancestor(repo, "1" * 40, "2" * 40)
    assert [a for a, _ in calls] == [
        ("git", "rev-parse", "--show-toplevel"),
        (
            "git",
            "status",
            "--porcelain=v2",
            "--branch",
            "--no-show-stash",
            "-z",
            "--untracked-files=all",
        ),
        ("git", "symbolic-ref", "--short", "-q", "HEAD"),
        ("git", "merge-base", "--is-ancestor", "1" * 40, "2" * 40),
    ]
    exp_env = {**parent_env, "GIT_OPTIONAL_LOCKS": "0"}
    assert all(
        kw["timeout"] == 10 and kw["cwd"] == repo and "shell" not in kw and kw["env"] == exp_env
        for _, kw in calls
    )
    assert dict(os.environ) == parent_env


def test_task_numbers_in_refs_reads_branches_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "repository")
    assert task_numbers_in_refs(repo) == frozenset()
    run_git(repo, "switch", "-c", "other")
    for n in ("TASK-0009", "TASK-nope", "notes"):
        (repo / ".ai/tasks" / n).mkdir(parents=True)
        (repo / ".ai/tasks" / n / "task.yaml").write_text("{}\n", encoding="utf-8")
    _commit_all(repo, "other branch task")
    run_git(repo, "switch", "main")
    (repo / ".ai/tasks/TASK-0003").mkdir(parents=True)
    (repo / ".ai/tasks/TASK-0003/task.yaml").write_text("{}\n", encoding="utf-8")
    assert task_numbers_in_refs(repo) == task_numbers_in_refs(repo / "folder") == frozenset({9})

    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(AiflowError) as caught:
        task_numbers_in_refs(tmp_path)
    assert caught.value.code == "GIT_TASK_REFS_UNAVAILABLE"


@pytest.mark.parametrize(
    ("record", "paths"),
    [
        ("", ()),
        (ORDINARY + "tracked.txt\0", ("tracked.txt",)),
        (RENAME + "new -> literal.txt\0old.txt\0", ("new -> literal.txt",)),
        (RENAME.replace("R100", "R0") + "renamed.txt\0old.txt\0", ("renamed.txt",)),
        (UNMERGED + "conflict.txt\0", ("conflict.txt",)),
        (ORDINARY.replace("N...", "SCMU") + "module\0", ("module",)),
        (
            '? folder/空 格.txt\0? "quoted" -> literal.txt\0',
            ('"quoted" -> literal.txt', "folder/空 格.txt"),
        ),
    ],
)
def test_porcelain_records_preserve_literal_paths(record: str, paths: tuple[str, ...]) -> None:
    assert git_context._parse_status(STATUS_HEADERS + record) == ("1" * 40, "main", paths, False)


@pytest.mark.parametrize(
    "suffix",
    ["# branch.upstream origin/main\0", "# branch.upstream origin/main\0# branch.ab +12 -0\0"],
)
def test_porcelain_accepts_tracking_headers(suffix: str) -> None:
    assert git_context._parse_status(STATUS_HEADERS + suffix) == ("1" * 40, "main", (), True)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS[:-1], "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + "\0", "GIT_STATUS_INVALID"),
        ("# branch.head main\0", "GIT_HEAD_UNAVAILABLE"),
        ("# branch.oid (initial)\0# branch.head main\0", "GIT_HEAD_UNAVAILABLE"),
        ("# branch.oid not-a-sha\0# branch.head main\0", "GIT_HEAD_INVALID"),
        ("# branch.oid " + "1" * 40 + "\0", "GIT_BRANCH_UNAVAILABLE"),
        (STATUS_HEADERS.replace("head main", "head "), "GIT_BRANCH_UNAVAILABLE"),
        (STATUS_HEADERS + "# branch.oid " + "1" * 40 + "\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + "# branch.head main\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + "# unknown value\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + "# branch.ab +0 -0\0", "GIT_STATUS_INVALID"),
        (
            STATUS_HEADERS + "# branch.upstream origin/main\0# branch.ab +? -?\0",
            "GIT_STATUS_INVALID",
        ),
        (STATUS_HEADERS + "# branch.upstream ../main\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + "? file\0# branch.ab +0 -0\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + "! ignored\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + "? file\0? file\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + "1 too-few-fields\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + ORDINARY.replace(".M", "..") + "file\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + ORDINARY.replace(".M", "U.") + "file\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + ORDINARY.replace(".M", "MMM") + "file\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + ORDINARY.replace("N...", "SXYZ") + "file\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + ORDINARY.replace("100644", "777777", 1) + "file\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + ORDINARY.replace("2" * 40, "bad-hash") + "file\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + RENAME.replace("R100", "R101") + "new\0old\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + RENAME.replace("R.", "M.") + "new\0old\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + RENAME + "new\0", "GIT_STATUS_INVALID"),
        (STATUS_HEADERS + UNMERGED.replace("UU", "MM") + "file\0", "GIT_STATUS_INVALID"),
    ],
)
def test_invalid_machine_status_fails_closed(status: str, code: str) -> None:
    with pytest.raises(AiflowError) as caught:
        git_context._parse_status(status)
    assert caught.value.code == code


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/absolute",
        "../escape",
        "folder/../escape",
        "./file",
        "a//b",
        "C:/outside",
        "a\\b",
        "line\nfeed",
        "del\x7f",
    ],
)
@pytest.mark.parametrize("record", ["? {path}\0", ORDINARY + "{path}\0", RENAME + "new\0{path}\0"])
def test_invalid_status_paths_are_rejected(path: str, record: str) -> None:
    with pytest.raises(AiflowError) as caught:
        git_context._parse_status(STATUS_HEADERS + record.format(path=path))
    assert caught.value.code == "GIT_STATUS_INVALID"


@pytest.mark.parametrize(
    "branch",
    [
        "@{bad",
        "tab\tbranch",
        "../escape",
        "/absolute",
        "a//b",
        "a/",
        "a.lock",
        ".hidden",
        "end.",
        "x@{y",
        "has space",
        "a\\b",
        "x~y",
        "x\x7fy",
    ],
)
def test_invalid_status_branch_is_rejected(branch: str) -> None:
    with pytest.raises(AiflowError) as caught:
        git_context._parse_status(STATUS_HEADERS.replace("head main", "head " + branch))
    assert caught.value.code == "GIT_BRANCH_UNAVAILABLE"


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        (1, "GIT_STATUS_UNAVAILABLE"),
        (b"\xff\0", "GIT_OUTPUT_INVALID"),
        ("spawn", "GIT_STATUS_UNAVAILABLE"),
        ("timeout", "GIT_COMMAND_TIMEOUT"),
    ],
)
def test_aggregate_failure_never_produces_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: object, code: str
) -> None:
    repo = create_repository(tmp_path / "repository")
    orig = git_context.subprocess.run

    def failed(args: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        if args[1] != "status":
            return orig(args, **kw)
        if outcome == "spawn":
            raise OSError("synthetic spawn failure")
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(args, 10)
        return subprocess.CompletedProcess(
            args,
            outcome if type(outcome) is int else 0,
            stdout=outcome if isinstance(outcome, bytes) else b"",
            stderr=b"private failure text",
        )

    monkeypatch.setattr(git_context.subprocess, "run", failed)
    with pytest.raises(AiflowError) as caught:
        collect_git_context(repo)
    assert caught.value.code == code and "private failure text" not in str(caught.value.to_dict())


def test_real_git_workflows_rename_conflict_submodule_and_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "repository")
    run_git(repo, "mv", "tracked.txt", "folder/空 格 literal.txt")
    (repo / "folder/新 文件.txt").write_text("new content\n", encoding="utf-8")
    ctx = collect_git_context(repo / "folder")
    assert (
        ctx.dirty_paths == ("folder/新 文件.txt", "folder/空 格 literal.txt") and ctx.worktree_dirty
    )

    r2 = create_repository(tmp_path / "conflict")
    run_git(r2, "switch", "-c", "other")
    (r2 / "tracked.txt").write_text("other\n", encoding="utf-8")
    _commit_all(r2, "other")
    run_git(r2, "switch", "main")
    (r2 / "tracked.txt").write_text("main\n", encoding="utf-8")
    _commit_all(r2, "main")
    res = subprocess.run(
        [
            "git",
            "-c",
            "user.name=AI Flow Tests",
            "-c",
            "user.email=aiflow@example.invalid",
            "merge",
            "other",
        ],
        cwd=r2,
        capture_output=True,
        timeout=10,
    )
    assert res.returncode == 1 and collect_git_context(r2).dirty_paths == ("tracked.txt",)

    r3 = create_repository(tmp_path / "sub")
    mod = create_repository(tmp_path / "mod")
    run_git(r3, "-c", "protocol.file.allow=always", "submodule", "add", str(mod), "module")
    _commit_all(r3, "add local submodule")
    assert not collect_git_context(r3).worktree_dirty
    (r3 / "module/tracked.txt").write_text("modified\n", encoding="utf-8")
    (r3 / "module/untracked.txt").write_text("new\n", encoding="utf-8")
    assert collect_git_context(r3).dirty_paths == ("module",)

    r4 = create_repository(tmp_path / "obs")
    b = collect_git_context(r4)
    (r4 / "tracked.txt").write_text("modified\n", encoding="utf-8")
    assert collect_git_context(r4).dirty_paths == ("tracked.txt",)
    _commit_all(r4, "changed")
    run_git(r4, "switch", "-c", "feature/新分支")
    a = collect_git_context(r4)
    assert not a.worktree_dirty and a.head != b.head and a.branch == "feature/新分支"

    r5 = create_repository(tmp_path / "lock")
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "0")
    idx = r5 / ".git/index"
    bef = (idx.read_bytes(), idx.stat().st_mtime_ns)
    orig = git_context.subprocess.run
    calls: list[Any] = []
    monkeypatch.setattr(
        git_context.subprocess, "run", lambda a, **kw: (calls.append(a), orig(a, **kw))[1]
    )
    collect_git_context(r5)
    assert (
        len(calls) == 3
        and (idx.read_bytes(), idx.stat().st_mtime_ns) == bef
        and not (r5 / ".git/index.lock").exists()
    )


def test_branch_edge_cases_nested_root_stash_and_forged_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "repo")
    nested = repo / "nested"
    nested.mkdir()
    (nested / ".git").write_text("gitdir: missing\n", encoding="utf-8")
    monkeypatch.setattr(git_context, "_run_git", lambda *_a, **_kw: str(repo))
    with pytest.raises(AiflowError) as caught:
        collect_git_context(nested)
    assert caught.value.code == "GIT_ROOT_INVALID"
    monkeypatch.undo()

    for br in ("DETACHED", "folder./feature"):
        assert (
            git_context._parse_status(
                STATUS_HEADERS.replace("head main", "head " + br)
                + "# branch.upstream origin/main\0"
            )[1]
            == br
        )

    run_git(repo, "tag", "main")
    assert (
        collect_git_context(repo).branch
        == run_git(repo, "symbolic-ref", "--short", "-q", "HEAD")
        == "heads/main"
    )

    r_stash = create_repository(tmp_path / "stash")
    run_git(r_stash, "branch", "peer")
    run_git(r_stash, "branch", "--set-upstream-to=peer", "main")
    run_git(r_stash, "config", "status.showStash", "true")
    run_git(r_stash, "config", "status.aheadBehind", "false")
    (r_stash / "tracked.txt").write_text("stash content\n", encoding="utf-8")
    run_git(
        r_stash,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "stash",
        "push",
        "-m",
        "local fixture",
    )
    ctx = collect_git_context(r_stash)
    assert (
        ctx.branch == "main"
        and ctx.head == run_git(r_stash, "rev-parse", "HEAD")
        and ctx.dirty_paths == ()
    )

    r_det = create_repository(tmp_path / "detached_tag")
    run_git(r_det, "switch", "-c", "DETACHED")
    run_git(r_det, "tag", "DETACHED")
    assert (
        collect_git_context(r_det).branch
        == run_git(r_det, "symbolic-ref", "--short", "-q", "HEAD")
        == "heads/DETACHED"
    )

    run_git(r_det, "checkout", "--detach", "HEAD")
    orig = git_context._run_git
    monkeypatch.setattr(
        git_context,
        "_run_git",
        lambda cwd, args, *, failure_code: (
            orig(cwd, args, failure_code=failure_code)
            + ("# branch.upstream origin/main\0" if args[0] == "status" else "")
        ),
    )
    with pytest.raises(AiflowError) as caught:
        collect_git_context(r_det)
    assert caught.value.code == "GIT_STATUS_INVALID"


@pytest.mark.parametrize(
    "status_branch,observed",
    [
        ("main", "other"),
        ("main", "DETACHED"),
        ("(detached)", "main"),
        ("(detached)", "heads/DETACHED"),
    ],
)
def test_branch_header_must_match_independent_symbolic_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status_branch: str, observed: str
) -> None:
    repo = create_repository(tmp_path / "repository")
    orig = git_context._run_git
    monkeypatch.setattr(
        git_context,
        "_run_git",
        lambda cwd, args, *, failure_code: (
            STATUS_HEADERS.replace("head main", "head " + status_branch)
            if args[0] == "status"
            else orig(cwd, args, failure_code=failure_code)
        ),
    )
    monkeypatch.setattr(git_context, "_read_branch", lambda _root: observed)
    with pytest.raises(AiflowError) as caught:
        collect_git_context(repo)
    assert caught.value.code == "GIT_BRANCH_UNAVAILABLE"


@pytest.mark.parametrize(
    ("branch", "upstream", "tag_collision"),
    [
        ("@", None, False),
        ("@", "main", False),
        ("main", "@", False),
        ("(detached)", None, False),
        ("(detached)", "main", False),
        ("(detached)", "main", True),
        ("(initial)", None, False),
        ("-option", None, False),
        ("main", "-option", False),
    ],
)
def test_git_full_ref_names_preserve_branch_and_upstream(
    tmp_path: Path, branch: str, upstream: str | None, tag_collision: bool
) -> None:
    repo = create_repository(tmp_path / "repository")
    for op in (
        ["check-ref-format", f"refs/heads/{branch}"],
        ["update-ref", f"refs/heads/{branch}", "HEAD"],
        ["symbolic-ref", "HEAD", f"refs/heads/{branch}"],
    ):
        run_git(repo, *op)
    if tag_collision:
        run_git(repo, "tag", branch)
    if upstream is not None:
        for op in (
            ["check-ref-format", f"refs/heads/{upstream}"],
            ["update-ref", f"refs/heads/{upstream}", "HEAD"],
            ["config", f"branch.{branch}.remote", "."],
            ["config", f"branch.{branch}.merge", f"refs/heads/{upstream}"],
        ):
            run_git(repo, *op)
    ctx = collect_git_context(repo)
    assert (
        ctx.branch == run_git(repo, "symbolic-ref", "--short", "-q", "HEAD")
        and ctx.dirty_paths == ()
    )


@pytest.mark.parametrize("platform", ["nt", "posix"])
@pytest.mark.parametrize(
    "path",
    ["name:part.txt", "folder/name:part.txt", "folder/a:b", "C:/outside", "C:relative", "z:part"],
)
@pytest.mark.parametrize(
    "record,dirty_path",
    [
        ("? {path}\0", "{path}"),
        (ORDINARY + "{path}\0", "{path}"),
        (RENAME + "{path}\0original.txt\0", "{path}"),
        (RENAME + "destination.txt\0{path}\0", "destination.txt"),
    ],
)
def test_status_colon_paths_follow_platform_and_task_schema(
    monkeypatch: pytest.MonkeyPatch, platform: str, path: str, record: str, dirty_path: str
) -> None:
    monkeypatch.setattr(git_context, "os", SimpleNamespace(name=platform), raising=False)
    st = STATUS_HEADERS + record.format(path=path)
    if platform == "nt" or path[:2] in {"C:", "z:"}:
        with pytest.raises(AiflowError) as caught:
            git_context._parse_status(st)
        assert caught.value.code == "GIT_STATUS_INVALID"
    else:
        assert git_context._parse_status(st)[2] == (dirty_path.format(path=path),)


@pytest.mark.skipif(os.name == "nt", reason="Windows filenames cannot contain colon characters")
def test_real_posix_colon_paths(tmp_path: Path) -> None:
    repo = create_repository(tmp_path / "repository")
    (repo / "name:before.txt").write_text("rename me\n", encoding="utf-8")
    (repo / "ordinary:part.txt").write_text("initial\n", encoding="utf-8")
    _commit_all(repo, "colon paths")
    run_git(repo, "mv", "name:before.txt", "name:after.txt")
    (repo / "ordinary:part.txt").write_text("changed\n", encoding="utf-8")
    (repo / "folder/untracked:part.txt").write_text("untracked\n", encoding="utf-8")
    assert collect_git_context(repo).dirty_paths == (
        "folder/untracked:part.txt",
        "name:after.txt",
        "ordinary:part.txt",
    )


def test_relative_git_environment_preserves_head_failure_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "repository")
    inv = repo / "folder/deep"
    inv.mkdir()
    monkeypatch.setenv("GIT_DIR", "../../.git")
    monkeypatch.setenv("GIT_WORK_TREE", "../..")
    assert git_context.resolve_repository_root(inv) == repo.resolve()
    with pytest.raises(AiflowError) as caught:
        collect_git_context(inv)
    assert caught.value.code == "GIT_HEAD_UNAVAILABLE"


@pytest.mark.parametrize(
    "head_code,head_output,branch_code,expected",
    [
        (128, b"", 0, "GIT_HEAD_UNAVAILABLE"),
        (0, b"invalid-head\n", 0, "GIT_HEAD_INVALID"),
        (0, b"1" * 40 + b"\n", 128, "GIT_BRANCH_UNAVAILABLE"),
        (0, b"1" * 40 + b"\n", 0, "GIT_STATUS_UNAVAILABLE"),
    ],
)
def test_aggregate_failure_replays_original_head_branch_error_priority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    head_code: int,
    head_output: bytes,
    branch_code: int,
    expected: str,
) -> None:
    repo = tmp_path / "repository"
    (repo / ".ai").mkdir(parents=True)
    (repo / ".ai/repository-id").write_text(REPOSITORY_ID + "\n", encoding="utf-8")
    calls: list[tuple[str, ...]] = []

    def failed(args: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        assert kw["env"] == {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
        calls.append(tuple(args[1:]))
        if args[1] == "rev-parse" and args[2] == "--show-toplevel":
            code, out = 0, str(repo).encode() + b"\n"
        elif args[1] == "status":
            code, out = 1, b""
        elif args[1] == "rev-parse":
            code, out = head_code, head_output
        else:
            code, out = branch_code, b"main\n"
        return subprocess.CompletedProcess(args, code, stdout=out, stderr=b"private error")

    monkeypatch.setattr(git_context.subprocess, "run", failed)
    with pytest.raises(AiflowError) as caught:
        collect_git_context(repo)
    assert caught.value.code == expected and len(calls) == (
        4 if expected in {"GIT_BRANCH_UNAVAILABLE", "GIT_STATUS_UNAVAILABLE"} else 3
    )
    if expected == "GIT_STATUS_UNAVAILABLE":
        assert (
            caught.value.details["command"] == calls[1] and caught.value.details["returncode"] == 1
        )
    assert "private error" not in str(caught.value.to_dict())


def test_task_numbers_in_refs_batches_many_branches_within_three_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "repository")
    run_git(repo, "switch", "-c", "no-tasks")
    (repo / "plain.txt").write_text("no tasks here\n", encoding="utf-8")
    _commit_all(repo, "branch without tasks")
    nt_head = run_git(repo, "rev-parse", "HEAD")
    for idx in range(1, 8):
        run_git(repo, "branch", f"plain-{idx:02d}", nt_head)
    expected = set()
    for idx in range(1, 20):
        run_git(repo, "switch", "-c", f"task-{idx:02d}", "main")
        num = 100 + idx
        expected.add(num)
        td = repo / f".ai/tasks/TASK-{num:04d}"
        td.mkdir(parents=True)
        (td / "task.yaml").write_text("{}\n", encoding="utf-8")
        _commit_all(repo, f"add TASK-{num:04d}")
    run_git(repo, "switch", "main")
    calls: list[tuple[str, ...]] = []
    real_run = git_context.subprocess.run
    monkeypatch.setattr(
        git_context.subprocess,
        "run",
        lambda a, **kw: (calls.append(tuple(a[1:])), real_run(a, **kw))[1],
    )
    assert task_numbers_in_refs(repo) == frozenset(expected)
    assert len(calls) <= 3 and calls[0][0] == "for-each-ref" and calls[1] == ("cat-file", "--batch")
    unborn = tmp_path / "empty-repo"
    unborn.mkdir()
    run_git(unborn, "init", "-b", "main")
    assert task_numbers_in_refs(unborn) == frozenset()


@pytest.mark.parametrize(
    ("mode", "payload"),
    [
        ("timeout_refs", b""),
        ("timeout_batch", b""),
        ("batch_failed", b""),
        ("invalid_oid", b"not-a-commit\n"),
        ("truncated_count", b""),
        ("incomplete_cat_header", b"a" * 40 + b" tree 0"),
        ("bad_cat_header", b"only two\n"),
        ("bad_cat_oid", b"zzzzzzzz tree 0\n\n"),
        ("truncated_payload", b"a" * 40 + b" tree 99\n40000 TASK-0001\x00"),
        ("bad_tree", b"a" * 40 + b" tree 5\n12345\n"),
        ("bad_tree_mode", b"a" * 40 + b" tree 30\nmode TASK-0001\x00" + b"\x00" * 20 + b"\n"),
        ("bad_tree_entry", b"a" * 40 + b" tree 7\n40000 \x00\n"),
    ],
)
def test_task_numbers_in_refs_fails_closed_on_corrupt_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, payload: bytes
) -> None:
    def fake_run(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        cmd = args[1]
        if cmd == "for-each-ref":
            if mode == "timeout_refs":
                raise subprocess.TimeoutExpired(args, GIT_TIMEOUT_SECONDS)
            return subprocess.CompletedProcess(
                args,
                0,
                stdout=payload if mode == "invalid_oid" else (b"a" * 40 + b"\n"),
                stderr=b"",
            )
        if mode == "timeout_batch":
            raise subprocess.TimeoutExpired(args, GIT_TIMEOUT_SECONDS)
        if mode == "batch_failed":
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"bad cat-file")
        return subprocess.CompletedProcess(args, 0, stdout=payload, stderr=b"")

    monkeypatch.setattr(git_context.subprocess, "run", fake_run)
    with pytest.raises(AiflowError) as caught:
        task_numbers_in_refs(tmp_path)
    assert caught.value.code == "GIT_TASK_REFS_UNAVAILABLE"


def test_worktree_scope_paths_reused_and_commits_are_ancestral(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiflow import scope

    repo = create_repository(tmp_path / "repository")
    run_git(repo, "mv", "tracked.txt", "renamed.txt")
    ctx = collect_git_context(repo)
    assert ctx.dirty_paths == ("renamed.txt",) and ctx.worktree_scope_paths == (
        "renamed.txt",
        "tracked.txt",
    )
    monkeypatch.setattr(
        scope, "_status_paths", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("reused"))
    )
    assert scope.collect_changed_paths(
        repo,
        base_commit=ctx.head,
        subject_commit=ctx.head,
        head_commit=ctx.head,
        worktree_paths=ctx.worktree_scope_paths,
    ).paths == ("renamed.txt", "tracked.txt")

    h0, h1 = "1" * 40, "2" * 40
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        git_context.subprocess,
        "run",
        lambda a, **_kw: (
            calls.append(tuple(a[1:])),
            subprocess.CompletedProcess(a, 0, stdout=b"", stderr=b""),
        )[1],
    )
    assert (
        git_context.commits_are_ancestral(
            tmp_path, base_commit=h0, subject_commit=h0, head_commit=h1
        )
        and len(calls) == 1
    )
    assert (
        git_context.commits_are_ancestral(
            tmp_path, base_commit=h0, subject_commit=h1, head_commit=h1
        )
        and len(calls) == 2
    )
    assert (
        not git_context.commits_are_ancestral(
            tmp_path, base_commit="bad", subject_commit="bad", head_commit=h1
        )
        and len(calls) == 2
    )
