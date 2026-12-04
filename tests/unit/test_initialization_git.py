"""Read-only initialization facts and bounded Git process failures."""

from __future__ import annotations

import hashlib
import importlib
import io
import os
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest
from initialization_helpers import fixture_git as git
from initialization_helpers import snapshot_tree as tree

from aiflow.errors import AiflowError

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src/aiflow/initialization_git.py"
try:
    SOURCE.lstat()
except FileNotFoundError:
    pytestmark = pytest.mark.skip(reason="initialization Git helper is not implemented")
else:
    helper = importlib.import_module("aiflow.initialization_git")
    if helper.__file__ is None or Path(helper.__file__).resolve() != SOURCE.resolve():
        raise ImportError("initialization Git helper is not from the tested checkout")


@pytest.fixture(scope="session")
def git_seed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("initialization-git-seed")
    git(root, "init", "-b", "feature")
    (root / ".gitignore").write_bytes(b".private/\n")
    (root / "source.py").write_bytes(b"x = 1\n")
    (root / "readme.txt").write_bytes(b"source fixture\n")
    git(root, "add", ".gitignore", "source.py", "readme.txt")
    git(
        root,
        "-c",
        "user.name=AI Flow Test",
        "-c",
        "user.email=init@example.invalid",
        "commit",
        "-m",
        "fixture",
    )
    return root


@pytest.fixture
def repository(tmp_path: Path, git_seed: Path) -> Path:
    root = tmp_path / "repository"
    shutil.copytree(git_seed, root)
    return root


def test_observation_basics_branch_ignored_exclusion_and_nested(
    repository: Path, git_seed: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = repository / "folder"
    child.mkdir()
    before = tree(repository)
    assert (
        helper.resolve_initialization_root(repository)
        == helper.resolve_initialization_root(child)
        == repository
    )

    obs = helper.observe_initialization_target(repository)
    assert (
        obs["root"] == repository.as_posix()
        and obs["git_dir"] == obs["common_dir"] == (repository / ".git").as_posix()
    )
    assert obs["head"] == git(repository, "rev-parse", "HEAD") and obs["branch"] == {
        "kind": "branch",
        "name": "feature",
    }
    assert obs["root_identity"] == {
        "device": repository.stat().st_dev,
        "inode": repository.stat().st_ino,
    }
    assert (
        obs["index_sha256"] == hashlib.sha256((repository / ".git/index").read_bytes()).hexdigest()
    )
    assert (
        obs["tracked_count"] == obs["file_count"] == 3
        and obs["untracked_count"] == 0
        and obs["python_source_count"] == 1
    )
    assert tree(repository) == before

    # Ignored bytes & exact installation exclusions
    priv = repository / ".private"
    priv.mkdir()
    (priv / "credentials.txt").write_bytes(b"secret1\n")
    first = helper.observe_initialization_target(repository)
    (priv / "credentials.txt").write_bytes(b"secret2\n")
    assert helper.observe_initialization_target(repository) == first

    ai = repository / ".ai"
    ai.mkdir()
    (ai / "init-state.json").write_bytes(b"state\n")
    assert helper.observe_initialization_target(repository, exclude_initialization=True) == first
    (ai / "unrelated.txt").write_bytes(b"unknown\n")
    unk = helper.observe_initialization_target(repository, exclude_initialization=True)
    assert unk["worktree_sha256"] != first["worktree_sha256"] and unk["untracked_count"] == 1

    # Detached vs branch named DETACHED
    git(repository, "switch", "-c", "DETACHED")
    br = helper.observe_initialization_target(repository)
    git(repository, "switch", "--detach", "HEAD")
    det = helper.observe_initialization_target(repository)
    assert (
        br["branch"] == {"kind": "branch", "name": "DETACHED"}
        and det["branch"] == {"kind": "detached"}
        and br["head"] == det["head"]
    )

    # Tracked / untracked dirty edits & deleted tracked file
    for p in (repository / "source.py", repository / "untracked.py"):
        p.write_bytes(b"first\n")
        a = helper.observe_initialization_target(repository)
        p.write_bytes(b"second\n")
        b = helper.observe_initialization_target(repository)
        assert (
            a["worktree_sha256"] != b["worktree_sha256"] and a["index_sha256"] == b["index_sha256"]
        )
    (repository / "untracked.py").unlink()
    (repository / "source.py").unlink()
    deleted = helper.observe_initialization_target(repository)
    assert (
        deleted["tracked_count"] == first["tracked_count"] and deleted["python_source_count"] == 0
    )

    # Nested repo independent & GIT_* injection ignored
    nested = repository / "nested"
    shutil.copytree(git_seed, nested)
    assert helper.observe_initialization_target(nested)["root"] == nested.as_posix()
    evil = tmp_path / "not-git"
    evil.mkdir()
    monkeypatch.setenv("GIT_DIR", str(evil))
    monkeypatch.setenv("GIT_WORK_TREE", str(evil))
    assert helper.resolve_initialization_root(nested) == nested


def test_security_refusals_and_inflight_drift(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Tracked .ai/repository-id rejected
    (repository / ".ai").mkdir()
    (repository / ".ai/repository-id").write_bytes(b"id\n")
    git(repository, "add", ".ai/repository-id")
    before = tree(repository)
    with pytest.raises(AiflowError) as e_id:
        helper.observe_initialization_target(repository, exclude_initialization=True)
    assert e_id.value.code == "INIT_EXISTING_IDENTITY" and tree(repository) == before
    git(repository, "reset", "-q", "HEAD", "--", ".ai/repository-id")
    shutil.rmtree(repository / ".ai")

    # Hardlinked input rejected
    os.link(repository / "source.py", tmp_path / "shared.py")
    with pytest.raises(AiflowError):
        helper.observe_initialization_target(repository)
    (tmp_path / "shared.py").unlink()

    # fsmonitor never executed
    marker, script = repository / ".git/was-executed", repository / ".git/untrusted.py"
    script.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('bad')\n", encoding="utf-8"
    )
    git(repository, "config", "core.fsmonitor", f'"{sys.executable}" "{script}"')
    helper.observe_initialization_target(repository)
    assert not marker.exists()

    # Inflight HEAD drift rejected
    orig_head, calls = helper._head_and_branch, 0

    def changed(*args):
        nonlocal calls
        calls += 1
        head, br = orig_head(*args)
        return (head, br) if calls == 1 else ("0" * 40, br)

    monkeypatch.setattr(helper, "_head_and_branch", changed)
    with pytest.raises(AiflowError) as e_chg:
        helper.observe_initialization_target(repository)
    assert e_chg.value.code == "INIT_GIT_CHANGED"


@pytest.mark.parametrize(
    "limit",
    [
        "MAX_FILES",
        "MAX_FILE_BYTES",
        "MAX_TOTAL_BYTES",
        "MAX_INDEX_BYTES",
        "MAX_GIT_OUTPUT_BYTES",
        "OBSERVATION_TIMEOUT_SECONDS",
    ],
)
def test_observation_limits_and_deadline_reject_read_only(
    repository: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    monkeypatch.setattr(helper, limit, 0 if limit == "OBSERVATION_TIMEOUT_SECONDS" else 1)
    before = tree(repository)
    with pytest.raises(AiflowError) as err:
        helper.observe_initialization_target(repository)
    if limit == "OBSERVATION_TIMEOUT_SECONDS":
        assert err.value.code == "INIT_GIT_TIMEOUT"
    assert tree(repository) == before


def test_nongit_unborn_linked_worktree_and_diagnostics(tmp_path: Path, repository: Path) -> None:
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    with pytest.raises(AiflowError) as no_git:
        helper.resolve_initialization_root(plain)
    assert no_git.value.code == "INIT_GIT_INVALID" and "git init" in no_git.value.message
    (tmp_path / ".git").write_text("gitdir: absent-fixture-git\n", encoding="utf-8")
    with pytest.raises(AiflowError):
        helper.resolve_initialization_root(plain)
    (tmp_path / ".git").unlink()

    empty = tmp_path / "empty-repo"
    empty.mkdir()
    git(empty, "init", "-b", "feature")
    assert (
        Path(git(empty, "rev-parse", "--show-toplevel")) == empty
        and git(empty, "symbolic-ref", "HEAD") == "refs/heads/feature"
    )
    with pytest.raises(AiflowError) as no_head:
        helper.observe_initialization_target(empty)
    assert no_head.value.code == "INIT_GIT_INVALID" and "HEAD" in no_head.value.message

    secret = "https://user:super-secret-token@example.invalid/private.gitconfig"
    cfg = repository / ".git/config"
    cfg.write_text(
        cfg.read_text(encoding="utf-8") + f'\n[include]\n\tpath = "{secret}"\n', encoding="utf-8"
    )
    with pytest.raises(AiflowError) as cfg_err:
        helper.resolve_initialization_root(repository)
    assert cfg_err.value.code == "INIT_GIT_CONFIG_UNSUPPORTED"
    assert ".git/config" in cfg_err.value.message and "include" in cfg_err.value.message
    assert secret not in cfg_err.value.message and secret not in str(cfg_err.value.details)


class FakeProcess:
    def __init__(self, stdout=b"facts\n", stderr=b"", code=0, running=False):
        self.stdout, self.stderr = io.BytesIO(stdout), io.BytesIO(stderr)
        self.returncode = None if running else code
        self.killed = self.fail_cleanup = False

    def poll(self):
        return self.returncode

    def kill(self):
        if self.fail_cleanup:
            raise OSError("kill failed")
        self.killed, self.returncode = True, -9

    def wait(self, timeout=None):
        if self.fail_cleanup:
            raise subprocess.TimeoutExpired("fixture", timeout)
        return self.returncode


def _fake_runner(monkeypatch: pytest.MonkeyPatch, process: FakeProcess) -> list:
    calls = []
    monkeypatch.setattr(
        helper.subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)) or process
    )
    return calls


def _run_fake(repo: Path, *, allowed=(0,), deadline=None):
    return helper._run_git(
        repo,
        ("rev-parse", "--show-toplevel"),
        deadline=monotonic() + 1 if deadline is None else deadline,
        allowed_returncodes=allowed,
        program=Path(sys.executable),
    )


def test_runner_argv_env_streams_exit_codes_and_timeouts(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for k, v in (("GIT_CONFIG_COUNT", "1"), ("NPM_TOKEN", "priv"), ("HTTPS_PROXY", "proxy")):
        monkeypatch.setenv(k, v)
    calls = _fake_runner(monkeypatch, FakeProcess())
    assert _run_fake(repository) == (0, b"facts\n")
    cmd, opts = calls[0]
    assert (
        cmd[-2:] == ["rev-parse", "--show-toplevel"]
        and "core.fsmonitor=false" in cmd
        and opts["shell"] is False
        and opts["stdout"] == opts["stderr"] == subprocess.PIPE
    )
    env = opts["env"]
    assert (
        env["GIT_OPTIONAL_LOCKS"] == "0"
        and env["GIT_NO_LAZY_FETCH"] == "1"
        and env["GIT_CONFIG_NOSYSTEM"] == "1"
        and env["GIT_TERMINAL_PROMPT"] == "0"
    )
    assert not {"GIT_CONFIG_COUNT", "NPM_TOKEN", "HTTPS_PROXY"}.intersection(env)

    _fake_runner(monkeypatch, FakeProcess(code=1))
    assert _run_fake(repository, allowed=(0, 1)) == (1, b"facts\n")
    for code, allowed in ((1, (0,)), (2, (0, 1)), (-9, (0,))):
        _fake_runner(monkeypatch, FakeProcess(code=code))
        with pytest.raises(AiflowError):
            _run_fake(repository, allowed=allowed)

    c_exp = _fake_runner(monkeypatch, FakeProcess())
    with pytest.raises(AiflowError):
        _run_fake(repository, deadline=monotonic() - 1)
    assert not c_exp

    monkeypatch.setattr(helper, "GIT_TIMEOUT_SECONDS", 0.02)
    proc = FakeProcess(stdout=b"", running=True)
    _fake_runner(monkeypatch, proc)
    with pytest.raises(AiflowError) as e_to:
        _run_fake(repository)
    assert e_to.value.code == "INIT_GIT_TIMEOUT" and proc.killed

    proc2 = FakeProcess(stdout=b"", running=True)
    proc2.fail_cleanup = True
    _fake_runner(monkeypatch, proc2)
    with pytest.raises(AiflowError) as e_cu:
        _run_fake(repository)
    assert e_cu.value.code == "INIT_GIT_CLEANUP_UNCONFIRMED"

    release = threading.Event()

    class HeldPipe(io.BytesIO):
        def read1(self, size=-1):
            release.wait()
            return b""

    hp = FakeProcess(stdout=b"")
    hp.stdout = HeldPipe()
    _fake_runner(monkeypatch, hp)
    try:
        with pytest.raises(AiflowError) as e_eof:
            _run_fake(repository)
        assert e_eof.value.code == "INIT_GIT_CLEANUP_UNCONFIRMED"
    finally:
        release.set()

    monkeypatch.setattr(helper, "os", SimpleNamespace(**{**vars(os), "name": "posix"}))
    assert "SystemRoot" not in helper._environment(Path(sys.executable))
    monkeypatch.setattr(helper, "os", SimpleNamespace(**{**vars(os), "name": "nt", "environ": {}}))
    with pytest.raises(AiflowError):
        helper._environment(Path(sys.executable))
    monkeypatch.setattr(helper, "os", os)

    monkeypatch.setattr(
        helper.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(OSError("spawn"))
    )
    with pytest.raises(AiflowError) as e_sp:
        _run_fake(repository)
    assert e_sp.value.code == "INIT_GIT_UNAVAILABLE"

    class BrokenPipe:
        def read1(self, _sz=-1):
            raise OSError("pipe")

        def close(self):
            pass

    bp = FakeProcess()
    bp.stdout = BrokenPipe()
    _fake_runner(monkeypatch, bp)
    with pytest.raises(AiflowError) as e_bp:
        _run_fake(repository)
    assert e_bp.value.code == "INIT_GIT_OUTPUT_LIMIT"


@pytest.mark.parametrize("stream", ["stdout", "stderr", "aggregate"])
def test_runner_bounds_output_streams(
    repository: Path, monkeypatch: pytest.MonkeyPatch, stream: str
) -> None:
    monkeypatch.setattr(helper, "MAX_GIT_OUTPUT_BYTES", 4)
    _fake_runner(
        monkeypatch,
        FakeProcess(
            stdout=b"12345" if stream == "stdout" else b"123",
            stderr=b"12345" if stream == "stderr" else (b"45" if stream == "aggregate" else b""),
        ),
    )
    with pytest.raises(AiflowError) as err:
        _run_fake(repository)
    assert err.value.code == "INIT_GIT_OUTPUT_LIMIT"


def _fake_git_protocol(repo: Path, monkeypatch: pytest.MonkeyPatch, names=("source.py",)) -> dict:
    protocol = {
        ("rev-parse", "--show-toplevel"): (0, repo.as_posix().encode() + b"\n"),
        ("rev-parse", "--absolute-git-dir"): (0, (repo / ".git").as_posix().encode() + b"\n"),
        ("rev-parse", "--git-common-dir"): (0, b".git\n"),
        ("rev-parse", "--verify", "HEAD^{commit}"): (0, b"a" * 40 + b"\n"),
        ("symbolic-ref", "--quiet", "HEAD"): (0, b"refs/heads/feature\n"),
        ("ls-tree", "-r", "-z", "--name-only", "HEAD"): (
            0,
            b"\0".join(n.encode() for n in names) + b"\0",
        ),
        ("ls-files", "--stage", "-z"): (
            0,
            b"".join(b"100644 " + b"b" * 40 + b" 0\t" + n.encode() + b"\0" for n in names),
        ),
        ("ls-files", "--others", "--exclude-standard", "-z"): (0, b""),
    }
    monkeypatch.setattr(helper, "_run_git", lambda _c, args, **_kw: protocol[args])
    return protocol


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (("ls-files", "--stage", "-z"), b"no-tab\0"),
        (("ls-files", "--stage", "-z"), b"100644\tfile\0"),
        (("ls-files", "--stage", "-z"), b"120000 " + b"a" * 40 + b" 0\tfile\0"),
        (("ls-files", "--stage", "-z"), b"100644 invalid-sha 0\tfile\0"),
        (("ls-files", "--stage", "-z"), b"100644 " + b"a" * 40 + b" 1\tfile\0"),
        (("ls-files", "--stage", "-z"), (b"100644 " + b"a" * 40 + b" 0\tsource.py\0") * 2),
        (("rev-parse", "--verify", "HEAD^{commit}"), b"not-a-sha\n"),
        (("rev-parse", "--verify", "HEAD^{commit}"), b"\xff\n"),
        (("symbolic-ref", "--quiet", "HEAD"), b""),
        (("symbolic-ref", "--quiet", "HEAD"), b"HEAD\n"),
        (("symbolic-ref", "--quiet", "HEAD"), b"refs/heads/\n"),
        (("ls-files", "--others", "--exclude-standard", "-z"), b"new.py\0new.py\0"),
        (("ls-files", "--others", "--exclude-standard", "-z"), b"source.py\0"),
        (("ls-files", "--others", "--exclude-standard", "-z"), b"missing.py\0"),
    ],
)
def test_fake_git_protocol_rejects_malformed_records(
    repository: Path, monkeypatch: pytest.MonkeyPatch, key: tuple, value: bytes
) -> None:
    proto = _fake_git_protocol(repository, monkeypatch)
    proto[key] = (0, value)
    with pytest.raises(AiflowError):
        helper.observe_initialization_target(repository)


def test_git_paths_records_targets_count_missing_parent_and_linked_worktree(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for raw in (b"relative\\file", b"../outside", b"/absolute", b"C:/outside", b"a//b", b"\xff"):
        with pytest.raises(AiflowError):
            helper._relative_path(raw)
    for raw in (b"not-terminated", b"\0", b"one\0\0"):
        with pytest.raises(AiflowError):
            helper._records(raw)
    for p in (repository / "absent", repository / "source.py", repository / "folder/../source.py"):
        with pytest.raises(AiflowError):
            helper.resolve_initialization_root(p)

    # Linked worktree
    marker, relocated = repository / ".git", repository / "git-data"
    marker.rename(relocated)
    marker.write_text(f"gitdir: {relocated.as_posix()}\n", encoding="utf-8")
    before = tree(repository)
    with pytest.raises(AiflowError) as e_wt:
        helper.observe_initialization_target(repository)
    assert e_wt.value.code == "INIT_LINKED_WORKTREE_UNSUPPORTED" and tree(repository) == before
    marker.unlink()
    relocated.rename(marker)

    # External [include] rejected before spawning git
    with (repository / ".git/config").open("ab") as s:
        s.write(b'\n[include]\n path = "outside-config"\n')
    monkeypatch.setattr(helper.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned git"))
    with pytest.raises(AiflowError) as e_cfg:
        helper.observe_initialization_target(repository)
    assert e_cfg.value.code == "INIT_GIT_CONFIG_UNSUPPORTED"


def test_protocol_file_count_and_missing_tracked_parent(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proto = _fake_git_protocol(repository, monkeypatch)
    proto[("ls-files", "--stage", "-z")] = (
        0,
        b"100644 " + b"a" * 40 + b" 0\tmissing/deep/source.py\0",
    )
    obs = helper.observe_initialization_target(repository)
    assert obs["tracked_count"] == obs["file_count"] == 1 and obs["python_source_count"] == 0

    proto = _fake_git_protocol(
        repository, monkeypatch, names=("source.py", ".gitignore", "readme.txt")
    )
    (repository / "new.py").write_bytes(b"new\n")
    proto[("ls-files", "--others", "--exclude-standard", "-z")] = (0, b"new.py\0")
    monkeypatch.setattr(helper, "MAX_FILES", 3)
    with pytest.raises(AiflowError) as err:
        helper.observe_initialization_target(repository)
    assert err.value.code == "INIT_GIT_FILE_LIMIT"


def test_file_facts_drift_growth_and_missing(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(AiflowError) as e_miss:
        helper._file_facts(repository / "missing", 1024, monotonic() + 5)
    assert e_miss.value.code == "INIT_GIT_READ_FAILED"

    for stage in ("opened", "after-read"):
        orig, calls = os.fstat, 0

        def changed(desc, s=stage, o=orig):
            nonlocal calls
            calls += 1
            info = o(desc)
            if (s == "opened" and calls == 1) or (s == "after-read" and calls == 2):
                f = {n: getattr(info, n) for n in dir(info) if n.startswith("st_")}
                f["st_ino" if s == "opened" else "st_mtime_ns"] += 1
                return SimpleNamespace(**f)
            return info

        monkeypatch.setattr(helper, "os", SimpleNamespace(**{**vars(os), "fstat": changed}))
        with pytest.raises(AiflowError) as e_dr:
            helper._file_facts(repository / "source.py", 1024, monotonic() + 5)
        assert e_dr.value.code == "INIT_GIT_CHANGED"

    monkeypatch.undo()
    path = repository / "source.py"
    for bound in ("individual", "total"):
        path.write_bytes(b"1234")
        real_fdopen = os.fdopen

        class GrowingReader:
            def __init__(self, stream):
                self.stream, self.grown = stream, False

            def fileno(self):
                return self.stream.fileno()

            def read(self, size):
                if not self.grown:
                    with path.open("ab") as out:
                        out.write(b"5")
                    self.grown = True
                return self.stream.read(size)

        @contextmanager
        def fdopen(desc, mode):
            with real_fdopen(desc, mode) as st:
                yield GrowingReader(st)

        monkeypatch.setattr(helper, "os", SimpleNamespace(**{**vars(os), "fdopen": fdopen}))
        with pytest.raises(AiflowError) as e_gr:
            helper._file_facts(
                path,
                4 if bound == "individual" else 100,
                monotonic() + 5,
                total_remaining=None if bound == "individual" else 4,
            )
        assert e_gr.value.code == "INIT_GIT_FILE_LIMIT"
        monkeypatch.undo()


@pytest.mark.parametrize("kind", ["missing", "inside-target", "wrong-program"])
def test_git_program_validation(
    repository: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    if kind == "missing":
        found = None
    elif kind == "inside-target":
        cand = repository / "git.exe"
        cand.write_bytes(b"untrusted\n")
        found = str(cand)
    else:
        found = sys.executable
    monkeypatch.setattr(helper.shutil, "which", lambda _n: found)
    with pytest.raises(AiflowError) as err:
        helper.resolve_initialization_root(repository)
    assert err.value.code == "INIT_GIT_UNAVAILABLE"


@pytest.mark.parametrize("entry", ["resolve", "observe", "runner"])
@pytest.mark.parametrize("nested,outer_tool", [(False, False), (True, False), (True, True)])
def test_subdirectory_rejects_enclosing_tools(
    repository: Path,
    git_seed: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    nested: bool,
    outer_tool: bool,
) -> None:
    root = repository / "nested" if nested else repository
    if nested:
        shutil.copytree(git_seed, root)
    child = root / "sub"
    child.mkdir()
    prog = (repository if outer_tool else root) / "bin/git.exe"
    prog.parent.mkdir()
    prog.write_bytes(b"untrusted\n")
    monkeypatch.setattr(helper.shutil, "which", lambda _n: str(prog))
    monkeypatch.setattr(
        helper.subprocess, "Popen", lambda *a, **k: pytest.fail("executed target git")
    )
    with pytest.raises(AiflowError) as err:
        if entry == "resolve":
            helper.resolve_initialization_root(child)
        elif entry == "observe":
            helper.observe_initialization_target(child)
        else:
            helper._run_git(child, ("rev-parse", "--show-toplevel"), deadline=monotonic() + 1)
    assert err.value.code == "INIT_GIT_UNAVAILABLE"


@pytest.mark.parametrize("kind", ["file-link", "directory-link", "junction"])
def test_git_program_aliases_rejected(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    real = tmp_path / "real-tools"
    real.mkdir()
    (real / "git.exe").write_bytes(b"synthetic\n")
    alias = tmp_path / "tool-alias"
    if kind == "file-link":
        alias.mkdir()
        try:
            (alias / "git.exe").symlink_to(real / "git.exe")
        except OSError as error:
            pytest.skip(f"file symlinks unavailable: {error}")
    elif kind == "directory-link":
        try:
            alias.symlink_to(real, target_is_directory=True)
        except OSError as error:
            pytest.skip(f"directory symlinks unavailable: {error}")
    elif sys.platform != "win32":
        pytest.skip("junction creation is Windows-specific")
    else:
        subprocess.run(
            ["cmd", "/d", "/c", "mklink", "/J", str(alias), str(real)],
            capture_output=True,
            check=True,
            timeout=15,
        )
    monkeypatch.setattr(helper.shutil, "which", lambda _n: str(alias / "git.exe"))
    monkeypatch.setattr(
        helper.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned via alias")
    )
    with pytest.raises(AiflowError) as err:
        helper.resolve_initialization_root(repository)
    assert err.value.code == "INIT_GIT_UNAVAILABLE"
