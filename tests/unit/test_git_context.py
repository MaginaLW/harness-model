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

from aiflow import git_context, scope
from aiflow.contracts import validate_contract
from aiflow.errors import AiflowError
from aiflow.git_context import GIT_TIMEOUT_SECONDS, collect_git_context, task_numbers_in_refs
from tests._support import run_git

RID = "123e4567-e89b-42d3-a456-426614174000"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SEED: Path | None = None

HDR = "# branch.oid " + "1" * 40 + "\0# branch.head main\0"
ORD = "1 .M N... 100644 100644 100644 " + "2" * 40 + " " + "3" * 40 + " "
REN = "2 R. N... 100644 100644 100644 " + "2" * 40 + " " + "3" * 40 + " R100 "
UNM = "u UU N... 100644 100644 100644 100644 " + "2" * 40 + " " + "3" * 40 + " " + "4" * 40 + " "


def _commit_all(repo: Path, msg: str) -> None:
    run_git(repo, "add", "-A")
    run_git(repo, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-m", msg)


def _init_seed(path: Path) -> Path:
    path.mkdir()
    run_git(path, "init", "-b", "main")
    (path / ".ai").mkdir()
    (path / ".ai/repository-id").write_text(f"{RID}\n", encoding="utf-8")
    (path / "tracked.txt").write_text("initial\n", encoding="utf-8")
    (path / "folder").mkdir()
    (path / "folder/nested.txt").write_text("nested\n", encoding="utf-8")
    _commit_all(path, "initial")
    return path


@pytest.fixture(scope="module", autouse=True)
def _seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _SEED
    _SEED = _init_seed(tmp_path_factory.mktemp("git-context-seed") / "repo")
    try:
        yield
    finally:
        _SEED = None


def create_repository(path: Path) -> Path:
    if _SEED is not None:
        shutil.copytree(_SEED, path)
        return path
    return _init_seed(path)


def _err(fn: Any, *a: Any, code: str) -> AiflowError:
    with pytest.raises(AiflowError) as caught:
        fn(*a)
    assert caught.value.code == code
    return caught.value


def test_collect_clean_branch_detached_dirty_and_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "repository")
    tracked = repo / "tracked.txt"
    st = tracked.stat()
    os.utime(tracked, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    idx = repo / ".git/index"
    before = (idx.stat().st_ino, idx.stat().st_mtime_ns, idx.read_bytes())

    ctx = collect_git_context(repo)
    assert ctx.repository_id == RID and ctx.branch == "main"
    assert ctx.repository_path == repo.resolve().as_posix() and ctx.head == run_git(
        repo, "rev-parse", "HEAD"
    )
    assert not ctx.worktree_dirty and ctx.dirty_paths == ()
    assert (idx.stat().st_ino, idx.stat().st_mtime_ns, idx.read_bytes()) == before
    assert os.environ["GIT_OPTIONAL_LOCKS"] == "1"

    copied = tmp_path / "copied checkout"
    shutil.copytree(repo, copied)
    c_ctx = collect_git_context(copied)
    assert c_ctx.repository_id == ctx.repository_id and c_ctx.head == ctx.head
    assert c_ctx.repository_path != ctx.repository_path

    (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    (repo / "folder/nested.txt").write_text("changed nested\n", encoding="utf-8")
    dirty = collect_git_context(repo)
    assert dirty.worktree_dirty and dirty.dirty_paths == ("folder/nested.txt", "tracked.txt")

    run_git(repo, "switch", "-c", "feature/context")
    assert collect_git_context(repo).branch == "feature/context"
    run_git(repo, "checkout", "--detach", "HEAD")
    assert collect_git_context(repo).branch == "DETACHED"

    fx = json.loads(
        (PROJECT_ROOT / "tests/fixtures/contracts/valid/task.json").read_text(encoding="utf-8")
    )
    for p in ("folder/new.txt", "/abs.txt", "../out.txt", "a\\b.txt"):
        fx["worktree_dirty_paths"] = [p]
        assert (validate_contract("task", fx) == []) is (p == "folder/new.txt")


def test_git_context_error_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    _err(collect_git_context, tmp_path, code="GIT_NOT_REPOSITORY")

    empty = tmp_path / "empty"
    empty.mkdir()
    run_git(empty, "init", "-b", "main")
    (empty / ".ai").mkdir()
    (empty / ".ai/repository-id").write_text(f"{RID}\n", encoding="utf-8")
    _err(collect_git_context, empty, code="GIT_HEAD_UNAVAILABLE")

    repo = create_repository(tmp_path / "bad_id")
    (repo / ".ai/repository-id").write_text("not-a-uuid\n", encoding="utf-8")
    _err(collect_git_context, repo, code="GIT_REPOSITORY_ID_INVALID")

    orig = git_context._run_git

    def bad_st(cwd: Path, a: list[str], *, failure_code: str) -> str:
        return (
            "# branch.oid bad\0# branch.head main\0"
            if a[0] == "status"
            else orig(cwd, a, failure_code=failure_code)
        )

    monkeypatch.setattr(git_context, "_run_git", bad_st)
    _err(collect_git_context, create_repository(tmp_path / "bad_head"), code="GIT_HEAD_INVALID")

    def to_run(*_a: Any, **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(["git"], GIT_TIMEOUT_SECONDS)

    monkeypatch.setattr(git_context.subprocess, "run", to_run)
    assert (
        _err(collect_git_context, tmp_path, code="GIT_COMMAND_TIMEOUT").details["timeout_seconds"]
        == 10
    )


def test_production_git_commands_and_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repository"
    (repo / ".ai").mkdir(parents=True)
    (repo / ".ai/repository-id").write_text(f"{RID}\n", encoding="utf-8")
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    parent_env = dict(os.environ)
    resps = iter(
        [
            (0, f"{repo}\n".encode()),
            (0, b"# branch.oid " + b"1" * 40 + b"\0# branch.head main\0"),
            (0, b"main\n"),
            (0, b""),
            (0, b""),
        ]
    )
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    def fake_run(a: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((tuple(a), kw))
        return subprocess.CompletedProcess(a, *next(resps), stderr=b"")

    monkeypatch.setattr(git_context.subprocess, "run", fake_run)
    collect_git_context(repo)
    assert git_context._check_ancestor(repo, "1" * 40, "2" * 40)
    assert [a[1] for a, _ in calls] == [
        "rev-parse",
        "status",
        "symbolic-ref",
        "ls-files",
        "merge-base",
    ]
    assert "--ignore-submodules=none" in calls[1][0]
    exp_env = {
        **parent_env,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
    }
    assert all(
        kw["timeout"] == 10 and kw["env"] == exp_env and "shell" not in kw for _, kw in calls
    )
    monkeypatch.undo()

    r2 = create_repository(tmp_path / "refs")
    assert task_numbers_in_refs(r2) == frozenset()
    run_git(r2, "switch", "-c", "other")
    for n in ("TASK-0009", "TASK-nope"):
        (r2 / ".ai/tasks" / n).mkdir(parents=True)
        (r2 / ".ai/tasks" / n / "task.yaml").write_text("{}\n", encoding="utf-8")
    _commit_all(r2, "other branch")
    run_git(r2, "switch", "main")
    (r2 / ".ai/tasks/TASK-0003").mkdir(parents=True)
    (r2 / ".ai/tasks/TASK-0003/task.yaml").write_text("{}\n", encoding="utf-8")
    assert task_numbers_in_refs(r2) == task_numbers_in_refs(r2 / "folder") == frozenset({9})

    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    _err(task_numbers_in_refs, tmp_path, code="GIT_TASK_REFS_UNAVAILABLE")


def test_porcelain_parsing_valid_and_invalid_inputs() -> None:
    ps = git_context._parse_status
    for rec, paths in [
        ("", ()),
        (ORD + "tracked.txt\0", ("tracked.txt",)),
        (REN + "new -> literal.txt\0old.txt\0", ("new -> literal.txt",)),
        (UNM + "conflict.txt\0", ("conflict.txt",)),
        (ORD.replace("N...", "SCMU") + "module\0", ("module",)),
        ('? folder/空 格.txt\0? "quoted".txt\0', ('"quoted".txt', "folder/空 格.txt")),
    ]:
        assert ps(HDR + rec) == ("1" * 40, "main", paths, False)
    assert ps(HDR + "# branch.upstream origin/main\0# branch.ab +1 -0\0") == (
        "1" * 40,
        "main",
        (),
        True,
    )

    for status, code in [
        ("", "GIT_STATUS_INVALID"),
        (HDR[:-1], "GIT_STATUS_INVALID"),
        (HDR + "\0", "GIT_STATUS_INVALID"),
        ("# branch.head main\0", "GIT_HEAD_UNAVAILABLE"),
        ("# branch.oid (initial)\0# branch.head main\0", "GIT_HEAD_UNAVAILABLE"),
        ("# branch.oid bad\0# branch.head main\0", "GIT_HEAD_INVALID"),
        ("# branch.oid " + "1" * 40 + "\0", "GIT_BRANCH_UNAVAILABLE"),
        (HDR.replace("head main", "head "), "GIT_BRANCH_UNAVAILABLE"),
        (HDR + "# unknown\0", "GIT_STATUS_INVALID"),
        (HDR + "# branch.ab +0 -0\0", "GIT_STATUS_INVALID"),
        (HDR + "# branch.upstream ../main\0", "GIT_STATUS_INVALID"),
        (HDR + "! ignored\0", "GIT_STATUS_INVALID"),
        (HDR + "? f\0? f\0", "GIT_STATUS_INVALID"),
        (HDR + "1 short\0", "GIT_STATUS_INVALID"),
        (HDR + ORD.replace(".M", "..") + "f\0", "GIT_STATUS_INVALID"),
        (HDR + ORD.replace(".M", "U.") + "f\0", "GIT_STATUS_INVALID"),
        (HDR + ORD.replace("N...", "SXYZ") + "f\0", "GIT_STATUS_INVALID"),
        (HDR + ORD.replace("100644", "777777", 1) + "f\0", "GIT_STATUS_INVALID"),
        (HDR + ORD.replace("2" * 40, "bad") + "f\0", "GIT_STATUS_INVALID"),
        (HDR + REN.replace("R100", "R101") + "n\0o\0", "GIT_STATUS_INVALID"),
        (HDR + REN + "only_new\0", "GIT_STATUS_INVALID"),
        (HDR + UNM.replace("UU", "MM") + "f\0", "GIT_STATUS_INVALID"),
    ]:
        _err(ps, status, code=code)

    for bad_p in ("", "/abs", "../esc", "a//b", "a\\b", "l\nf", "d\x7f"):
        for rec in (f"? {bad_p}\0", f"{ORD}{bad_p}\0", f"{REN}n\0{bad_p}\0"):
            _err(ps, HDR + rec, code="GIT_STATUS_INVALID")

    for br in ("@{bad", "../esc", "/abs", "a//b", "a.lock", ".hid", "end.", "has space", "x~y"):
        _err(ps, HDR.replace("head main", "head " + br), code="GIT_BRANCH_UNAVAILABLE")


@pytest.mark.parametrize(
    "outcome,code",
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
    repo, orig = create_repository(tmp_path / "repository"), git_context.subprocess.run

    def failed(a: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        if a[1] != "status":
            return orig(a, **kw)
        if outcome == "spawn":
            raise OSError("spawn fail")
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(a, 10)
        rc = outcome if type(outcome) is int else 0
        out = outcome if isinstance(outcome, bytes) else b""
        return subprocess.CompletedProcess(a, rc, stdout=out, stderr=b"private failure text")

    monkeypatch.setattr(git_context.subprocess, "run", failed)
    err = _err(collect_git_context, repo, code=code)
    assert "private failure text" not in str(err.to_dict())


def test_real_git_workflows_rename_conflict_submodule_and_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "repository")
    run_git(repo, "mv", "tracked.txt", "folder/空 格 literal.txt")
    (repo / "folder/新 文件.txt").write_text("new\n", encoding="utf-8")
    ctx = collect_git_context(repo / "folder")
    assert (
        ctx.dirty_paths == ("folder/新 文件.txt", "folder/空 格 literal.txt") and ctx.worktree_dirty
    )

    r2 = create_repository(tmp_path / "conflict")
    for br, txt in (("other", "other\n"), ("main", "main\n")):
        run_git(r2, "switch", *(["-c", br] if br == "other" else [br]))
        (r2 / "tracked.txt").write_text(txt, encoding="utf-8")
        _commit_all(r2, br)
    cmd = ["git", "-c", "user.name=T", "-c", "user.email=t@e.i", "merge", "other"]
    res = subprocess.run(cmd, cwd=r2, capture_output=True, timeout=10)
    assert res.returncode == 1 and collect_git_context(r2).dirty_paths == ("tracked.txt",)

    r3, mod = create_repository(tmp_path / "sub"), create_repository(tmp_path / "mod")
    run_git(r3, "-c", "protocol.file.allow=always", "submodule", "add", str(mod), "module")
    _commit_all(r3, "add sub")
    assert not collect_git_context(r3).worktree_dirty
    (r3 / "module/tracked.txt").write_text("mod\n", encoding="utf-8")
    assert collect_git_context(r3).dirty_paths == ("module",)

    r4 = create_repository(tmp_path / "lock")
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "0")
    idx = r4 / ".git/index"
    bef = (idx.read_bytes(), idx.stat().st_mtime_ns)
    orig, calls = git_context.subprocess.run, []
    monkeypatch.setattr(
        git_context.subprocess, "run", lambda a, **kw: (calls.append(a), orig(a, **kw))[1]
    )
    collect_git_context(r4)
    assert len(calls) == 4 and (idx.read_bytes(), idx.stat().st_mtime_ns) == bef


def test_branch_edge_cases_nested_root_stash_and_forged_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "repo")
    nested = repo / "nested"
    nested.mkdir()
    (nested / ".git").write_text("gitdir: missing\n", encoding="utf-8")
    monkeypatch.setattr(git_context, "_run_git", lambda *_a, **_kw: str(repo))
    _err(collect_git_context, nested, code="GIT_ROOT_INVALID")
    monkeypatch.undo()

    assert (
        git_context._parse_status(
            HDR.replace("head main", "head DETACHED") + "# branch.upstream o\0"
        )[1]
        == "DETACHED"
    )
    run_git(repo, "tag", "main")
    assert (
        collect_git_context(repo).branch
        == run_git(repo, "symbolic-ref", "--short", "-q", "HEAD")
        == "heads/main"
    )

    rs = create_repository(tmp_path / "stash")
    for op in (
        ("branch", "peer"),
        ("branch", "--set-upstream-to=peer", "main"),
        ("config", "status.showStash", "true"),
    ):
        run_git(rs, *op)
    (rs / "tracked.txt").write_text("stash\n", encoding="utf-8")
    run_git(rs, "-c", "user.name=T", "-c", "user.email=t@e.i", "stash", "push", "-m", "s")
    assert collect_git_context(rs).branch == "main" and collect_git_context(rs).dirty_paths == ()

    rdet = create_repository(tmp_path / "detached_tag")
    run_git(rdet, "switch", "-c", "DETACHED")
    run_git(rdet, "tag", "DETACHED")
    assert collect_git_context(rdet).branch == "heads/DETACHED"
    run_git(rdet, "checkout", "--detach", "HEAD")
    orig = git_context._run_git

    def bad_up(cwd: Path, a: list[str], *, failure_code: str) -> str:
        suf = "# branch.upstream origin/main\0" if a[0] == "status" else ""
        return orig(cwd, a, failure_code=failure_code) + suf

    monkeypatch.setattr(git_context, "_run_git", bad_up)
    _err(collect_git_context, rdet, code="GIT_STATUS_INVALID")


@pytest.mark.parametrize(
    "s_br,obs", [("main", "other"), ("main", "DETACHED"), ("(detached)", "main")]
)
def test_branch_header_must_match_symbolic_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, s_br: str, obs: str
) -> None:
    repo, orig = create_repository(tmp_path / "repository"), git_context._run_git

    def fake(cwd: Path, a: list[str], *, failure_code: str) -> str:
        return (
            HDR.replace("head main", "head " + s_br)
            if a[0] == "status"
            else orig(cwd, a, failure_code=failure_code)
        )

    monkeypatch.setattr(git_context, "_run_git", fake)
    monkeypatch.setattr(git_context, "_read_branch", lambda _r: obs)
    _err(collect_git_context, repo, code="GIT_BRANCH_UNAVAILABLE")


@pytest.mark.parametrize(
    "branch,up,tag", [("@", "main", False), ("(detached)", "main", True), ("-option", None, False)]
)
def test_git_full_ref_names_preserve_branch_and_upstream(
    tmp_path: Path, branch: str, up: str | None, tag: bool
) -> None:
    repo = create_repository(tmp_path / "repository")
    run_git(repo, "update-ref", f"refs/heads/{branch}", "HEAD")
    run_git(repo, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    if tag:
        run_git(repo, "tag", branch)
    if up is not None:
        run_git(repo, "config", f"branch.{branch}.remote", ".")
        run_git(repo, "config", f"branch.{branch}.merge", f"refs/heads/{up}")
    ctx = collect_git_context(repo)
    assert (
        ctx.branch == run_git(repo, "symbolic-ref", "--short", "-q", "HEAD")
        and ctx.dirty_paths == ()
    )


def test_colon_paths_platform_and_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for plat in ("nt", "posix"):
        monkeypatch.setattr(git_context, "os", SimpleNamespace(name=plat), raising=False)
        for p in ("name:part.txt", "C:/outside", "z:part"):
            for rec in (f"? {p}\0", f"{ORD}{p}\0", f"{REN}{p}\0orig.txt\0"):
                st = HDR + rec
                if plat == "nt" or p[:2] in {"C:", "z:"}:
                    _err(git_context._parse_status, st, code="GIT_STATUS_INVALID")
                else:
                    assert git_context._parse_status(st)[2] == (p,)
    monkeypatch.undo()

    repo = create_repository(tmp_path / "relenv")
    inv = repo / "folder/deep"
    inv.mkdir()
    monkeypatch.setenv("GIT_DIR", "../../.git")
    monkeypatch.setenv("GIT_WORK_TREE", "../..")
    assert git_context.resolve_repository_root(inv) == repo.resolve()
    _err(collect_git_context, inv, code="GIT_HEAD_UNAVAILABLE")


@pytest.mark.skipif(os.name == "nt", reason="Windows filenames cannot contain colon characters")
def test_real_posix_colon_paths(tmp_path: Path) -> None:
    repo = create_repository(tmp_path / "repository")
    (repo / "name:before.txt").write_text("rename\n", encoding="utf-8")
    _commit_all(repo, "colon")
    run_git(repo, "mv", "name:before.txt", "name:after.txt")
    assert collect_git_context(repo).dirty_paths == ("name:after.txt",)


@pytest.mark.parametrize(
    "hc,ho,bc,exp",
    [
        (128, b"", 0, "GIT_HEAD_UNAVAILABLE"),
        (0, b"bad\n", 0, "GIT_HEAD_INVALID"),
        (0, b"1" * 40 + b"\n", 128, "GIT_BRANCH_UNAVAILABLE"),
        (0, b"1" * 40 + b"\n", 0, "GIT_STATUS_UNAVAILABLE"),
    ],
)
def test_aggregate_failure_replays_original_error_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hc: int, ho: bytes, bc: int, exp: str
) -> None:
    repo = tmp_path / "repository"
    (repo / ".ai").mkdir(parents=True)
    (repo / ".ai/repository-id").write_text(RID + "\n", encoding="utf-8")
    calls: list[tuple[str, ...]] = []

    def failed(a: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        assert kw["env"] == {
            **os.environ,
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_NO_LAZY_FETCH": "1",
        }
        calls.append(tuple(a[1:]))
        if a[1] == "rev-parse" and a[2] == "--show-toplevel":
            code, out = 0, str(repo).encode() + b"\n"
        elif a[1] == "status":
            code, out = 1, b""
        else:
            code, out = (hc, ho) if a[1] == "rev-parse" else (bc, b"main\n")
        return subprocess.CompletedProcess(a, code, stdout=out, stderr=b"private")

    monkeypatch.setattr(git_context.subprocess, "run", failed)
    err = _err(collect_git_context, repo, code=exp)
    assert "private" not in str(err.to_dict())
    if exp == "GIT_STATUS_UNAVAILABLE":
        assert err.details["command"] == calls[1]


def test_task_numbers_in_refs_and_scope_ancestry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "repository")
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
    assert task_numbers_in_refs(repo) == frozenset(expected)

    unborn = tmp_path / "empty-repo"
    unborn.mkdir()
    run_git(unborn, "init", "-b", "main")
    assert task_numbers_in_refs(unborn) == frozenset()

    for mode, payload in [
        ("timeout_refs", b""),
        ("timeout_batch", b""),
        ("batch_failed", b""),
        ("invalid_oid", b"not-a-commit\n"),
        ("bad_cat_header", b"only two\n"),
        ("truncated_payload", b"a" * 40 + b" tree 99\n40000 TASK-0001\x00"),
        ("bad_tree", b"a" * 40 + b" tree 5\n12345\n"),
    ]:

        def fake_run(
            a: list[str], m: str = mode, p: bytes = payload, **_kw: Any
        ) -> subprocess.CompletedProcess[bytes]:
            if a[1] == "for-each-ref":
                if m == "timeout_refs":
                    raise subprocess.TimeoutExpired(a, GIT_TIMEOUT_SECONDS)
                return subprocess.CompletedProcess(
                    a, 0, stdout=p if m == "invalid_oid" else (b"a" * 40 + b"\n"), stderr=b""
                )
            if m == "timeout_batch":
                raise subprocess.TimeoutExpired(a, GIT_TIMEOUT_SECONDS)
            if m == "batch_failed":
                return subprocess.CompletedProcess(a, 1, stdout=b"", stderr=b"bad")
            return subprocess.CompletedProcess(a, 0, stdout=p, stderr=b"")

        monkeypatch.setattr(git_context.subprocess, "run", fake_run)
        _err(task_numbers_in_refs, tmp_path, code="GIT_TASK_REFS_UNAVAILABLE")

    monkeypatch.undo()
    rs = create_repository(tmp_path / "scope_repo")
    run_git(rs, "mv", "tracked.txt", "renamed.txt")
    ctx = collect_git_context(rs)
    assert ctx.dirty_paths == ("renamed.txt",) and ctx.worktree_scope_paths == (
        "renamed.txt",
        "tracked.txt",
    )
    monkeypatch.setattr(scope, "_status_paths", lambda *_a, **_kw: pytest.fail("should reuse"))
    got = scope.collect_changed_paths(
        rs,
        base_commit=ctx.head,
        subject_commit=ctx.head,
        head_commit=ctx.head,
        worktree_paths=ctx.worktree_scope_paths,
    )
    assert got.paths == ("renamed.txt", "tracked.txt")

    h0, h1 = "1" * 40, "2" * 40
    calls: list[tuple[str, ...]] = []

    def ok_run(a: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(tuple(a[1:]))
        if a[1] == "cat-file":
            cnt = len(kw["input"].decode("ascii").splitlines())
            return subprocess.CompletedProcess(a, 0, stdout=(b"commit\n" * cnt), stderr=b"")
        return subprocess.CompletedProcess(a, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(git_context.subprocess, "run", ok_run)
    assert git_context.commits_are_ancestral(
        tmp_path, base_commit=h0, subject_commit=h0, head_commit=h1
    )
    assert [c[0] for c in calls] == ["cat-file", "merge-base"]
    assert not git_context.commits_are_ancestral(
        tmp_path, base_commit="bad", subject_commit="bad", head_commit=h1
    )


def test_ls_files_hidden_flags_parsing_and_real_git_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parse = git_context._parse_ls_files_hidden_flags
    assert parse(b"") == ()
    assert parse(b"H tracked.txt\x00M conflict.txt\x00M conflict.txt\x00") == ()
    assert parse(
        b"H tracked.txt\x00h hidden.txt\x00S skipped.txt\x00m conflict.txt\x00m conflict.txt\x00"
    ) == ("conflict.txt", "hidden.txt", "skipped.txt")
    for bad in (
        b"H no_nul",
        b"H ok.txt\x00\x00",
        b"H\x00",
        b"H:bad.txt\x00",
        b"X bad_tag.txt\x00",
        b"H ../escape.txt\x00",
        b"H a\\b.txt\x00",
    ):
        _err(parse, bad, code="GIT_STATUS_INVALID")
    _err(parse, b"H \xff.txt\x00", code="GIT_OUTPUT_INVALID")
    _err(parse, b"H \xff.txt", code="GIT_OUTPUT_INVALID")

    monkeypatch.setattr(git_context, "os", SimpleNamespace(name="posix"), raising=False)
    assert parse(b"H .ai/tasks/TASK-0001/line1\nline2.md\x00") == ()
    for bad_nl in (
        b"h .ai/tasks/TASK-0001/line1\nline2.md\x00",
        b"S line1\nline2.md\x00",
        b"H line1\rline2.md\x00",
    ):
        _err(parse, bad_nl, code="GIT_STATUS_INVALID")
    monkeypatch.setattr(git_context, "os", SimpleNamespace(name="nt"), raising=False)
    _err(parse, b"H line1\nline2.md\x00", code="GIT_STATUS_INVALID")
    monkeypatch.undo()

    repo = create_repository(tmp_path / "flags")
    run_git(repo, "update-index", "--assume-unchanged", "tracked.txt")
    run_git(repo, "update-index", "--skip-worktree", "folder/nested.txt")
    ctx = collect_git_context(repo)
    assert ctx.unverifiable_index_paths == ("folder/nested.txt", "tracked.txt")
    assert ctx.worktree_dirty is True
    assert ctx.dirty_paths == ("folder/nested.txt", "tracked.txt")
    assert ctx.worktree_scope_paths == ("folder/nested.txt", "tracked.txt")


def test_ignore_all_submodule_and_repository_id_hardening(tmp_path: Path) -> None:
    rsub, mod = create_repository(tmp_path / "rsub"), create_repository(tmp_path / "mod")
    run_git(rsub, "-c", "protocol.file.allow=always", "submodule", "add", str(mod), "module")
    _commit_all(rsub, "add sub")
    run_git(rsub, "config", "submodule.module.ignore", "all")
    (rsub / "module/tracked.txt").write_text("changed\n", encoding="utf-8")
    ctx = collect_git_context(rsub)
    assert ctx.worktree_dirty and "module" in ctx.dirty_paths

    # Hardlinked .ai/repository-id rejected
    rhl = create_repository(tmp_path / "hardlink_rid")
    rid_p = rhl / ".ai/repository-id"
    alias = tmp_path / "rid-hardlink"
    try:
        os.link(rid_p, alias)
    except OSError:
        pass
    else:
        _err(collect_git_context, rhl, code="GIT_REPOSITORY_ID_INVALID")

    # Directory in place of .ai/repository-id rejected
    rdir = create_repository(tmp_path / "dir_rid")
    (rdir / ".ai/repository-id").unlink()
    (rdir / ".ai/repository-id").mkdir()
    _err(collect_git_context, rdir, code="GIT_REPOSITORY_ID_INVALID")

    # Symlinked .ai/repository-id rejected
    rsym = create_repository(tmp_path / "sym_rid")
    outside_rid = tmp_path / "outside-rid"
    outside_rid.write_text(f"{RID}\n", encoding="utf-8")
    (rsym / ".ai/repository-id").unlink()
    try:
        (rsym / ".ai/repository-id").symlink_to(outside_rid)
    except OSError:
        pass
    else:
        _err(collect_git_context, rsym, code="GIT_REPOSITORY_ID_INVALID")


def test_inspect_commits_ancestry_and_operational_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "anc")
    c1 = run_git(repo, "rev-parse", "HEAD")
    (repo / "tracked.txt").write_text("v2\n", encoding="utf-8")
    _commit_all(repo, "c2")
    c2 = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "-c", "user.name=T", "-c", "user.email=t@e.i", "tag", "-a", "v1", "-m", "t", c2)
    tag_sha = run_git(repo, "rev-parse", "v1")
    tree_sha = run_git(repo, "rev-parse", f"{c2}^{{tree}}")
    blob_sha = run_git(repo, "rev-parse", f"{c2}:tracked.txt")
    missing_sha = "0" * 40

    assert git_context._inspect_commits(repo, ()) == {}
    assert git_context._inspect_commits(
        repo, (c1, c2, tag_sha, tree_sha, blob_sha, missing_sha)
    ) == {
        c1: "commit",
        c2: "commit",
        tag_sha: "wrong_type",
        tree_sha: "wrong_type",
        blob_sha: "wrong_type",
        missing_sha: "missing",
    }
    assert git_context.commits_are_ancestral(
        repo, base_commit=c1, subject_commit=c2, head_commit=c2
    )
    assert git_context.commits_are_ancestral(
        repo, base_commit=c2, subject_commit=c2, head_commit=c2
    )
    assert not git_context.commits_are_ancestral(
        repo, base_commit=c2, subject_commit=c1, head_commit=c2
    )
    assert not git_context.commits_are_ancestral(
        repo, base_commit=c1, subject_commit=tag_sha, head_commit=c2
    )
    assert not git_context.commits_are_ancestral(
        repo, base_commit=c1, subject_commit=missing_sha, head_commit=c2
    )
    assert not git_context.commits_are_ancestral(
        repo, base_commit=c1, subject_commit=c2, head_commit=c1
    )

    # Operational failures propagate instead of folding to False
    for mode, exc_code in (
        ("timeout_cat", "GIT_COMMAND_TIMEOUT"),
        ("oserr_cat", "GIT_ANCESTRY_FAILED"),
        ("rc_cat", "GIT_ANCESTRY_FAILED"),
        ("trunc_cat", "GIT_ANCESTRY_FAILED"),
        ("bad_utf8", "GIT_ANCESTRY_FAILED"),
        ("bad_count", "GIT_ANCESTRY_FAILED"),
        ("bad_line", "GIT_ANCESTRY_FAILED"),
        ("vtab_cat", "GIT_ANCESTRY_FAILED"),
        ("rc_mb", "GIT_ANCESTRY_FAILED"),
        ("timeout_mb", "GIT_COMMAND_TIMEOUT"),
    ):
        seen: list[str] = []

        def fake_run(
            a: list[str], m: str = mode, s: list[str] = seen, **_kw: Any
        ) -> subprocess.CompletedProcess[bytes]:
            s.append(a[1])
            if a[1] == "cat-file":
                if m == "timeout_cat":
                    raise subprocess.TimeoutExpired(a, GIT_TIMEOUT_SECONDS)
                if m == "oserr_cat":
                    raise OSError("boom")
                if m == "rc_cat":
                    return subprocess.CompletedProcess(a, 128, stdout=b"", stderr=b"")
                if m == "trunc_cat":
                    return subprocess.CompletedProcess(a, 0, stdout=b"commit", stderr=b"")
                if m == "bad_utf8":
                    return subprocess.CompletedProcess(a, 0, stdout=b"\xff\n", stderr=b"")
                if m == "bad_count":
                    return subprocess.CompletedProcess(a, 0, stdout=b"commit\n", stderr=b"")
                if m == "bad_line":
                    return subprocess.CompletedProcess(a, 0, stdout=b"weird\ncommit\n", stderr=b"")
                if m == "vtab_cat":
                    return subprocess.CompletedProcess(
                        a, 0, stdout=b"commit\x0bcommit\n", stderr=b""
                    )
                return subprocess.CompletedProcess(a, 0, stdout=b"commit\ncommit\n", stderr=b"")
            if m == "timeout_mb":
                raise subprocess.TimeoutExpired(a, GIT_TIMEOUT_SECONDS)
            return subprocess.CompletedProcess(a, 128, stdout=b"", stderr=b"")

        monkeypatch.setattr(git_context.subprocess, "run", fake_run)
        with pytest.raises(AiflowError) as caught:
            git_context.commits_are_ancestral(
                repo, base_commit=c1, subject_commit=c1, head_commit=c2
            )
        assert caught.value.code == exc_code
        if mode not in {"rc_mb", "timeout_mb"}:
            assert seen == ["cat-file"]

    monkeypatch.setattr(
        git_context.subprocess,
        "run",
        lambda a, **_kw: subprocess.CompletedProcess(
            a, 0, stdout=b"commit\x0bcommit\n", stderr=b""
        ),
    )
    _err(git_context._inspect_commits, repo, (c1, c2), code="GIT_ANCESTRY_FAILED")


def test_evaluate_verification_git_context_hardening_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "eval_edge")
    c1 = run_git(repo, "rev-parse", "HEAD")
    (repo / "tracked.txt").write_text("v2\n", encoding="utf-8")
    _commit_all(repo, "c2")
    c2 = run_git(repo, "rev-parse", "HEAD")

    # Invalid binding SHAs -> VERIFY_BINDING_INVALID
    with pytest.raises(AiflowError) as caught:
        git_context.evaluate_verification_git_context(
            repo,
            task_id="TASK-0001",
            allowed_scope=("tracked.txt",),
            binding=git_context.VerificationGitBinding(RID, "main", "not-a-sha", c2),
            mode="final",
        )
    assert caught.value.code == "VERIFY_BINDING_INVALID"

    # Reversed ancestry (subject < base <= head) -> VERIFY_SUBJECT_UNREACHABLE, no sync
    rev = git_context.evaluate_verification_git_context(
        repo,
        task_id="TASK-0001",
        allowed_scope=("tracked.txt",),
        binding=git_context.VerificationGitBinding(RID, "main", c2, c1),
        mode="final",
    )
    assert (
        not rev.gate_eligible
        and "VERIFY_SUBJECT_UNREACHABLE" in rev.reason_codes
        and rev.subject_sync_event is None
    )

    # sync_cand reuses worktree_scope_paths without calling scope._status_paths
    monkeypatch.setattr(scope, "_status_paths", lambda *_a, **_kw: pytest.fail("should reuse"))
    synced = git_context.evaluate_verification_git_context(
        repo,
        task_id="TASK-0001",
        allowed_scope=("tracked.txt",),
        binding=git_context.VerificationGitBinding(RID, "main", c1, c1),
        mode="final",
    )
    assert synced.gate_eligible and synced.subject_sync_event is not None

    # Symlinked .ai directory fails with SCOPE_PATH_ESCAPE BEFORE reading .ai/repository-id
    rsym = create_repository(tmp_path / "sym_ai")
    outside_ai = tmp_path / "outside_ai"
    outside_ai.mkdir()
    (outside_ai / "repository-id").write_text(f"{RID}\n", encoding="utf-8")
    shutil.rmtree(rsym / ".ai")
    try:
        (rsym / ".ai").symlink_to(outside_ai, target_is_directory=True)
    except OSError:
        pass
    else:
        shead = run_git(rsym, "rev-parse", "HEAD")
        for m in ("final", "provisional"):
            with pytest.raises(AiflowError) as caught:
                git_context.evaluate_verification_git_context(
                    rsym,
                    task_id="TASK-0001",
                    allowed_scope=("tracked.txt",),
                    binding=git_context.VerificationGitBinding(RID, "main", shead, shead),
                    mode=m,  # type: ignore[arg-type]
                )
            assert caught.value.code == "SCOPE_PATH_ESCAPE"
