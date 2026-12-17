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
from pathlib import Path
from time import monotonic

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


def test_observation_basics_exclusions_detached_dirty_and_nested(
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
    assert obs["root"] == repository.as_posix() and obs["head"] == git(
        repository, "rev-parse", "HEAD"
    )
    assert (
        obs["index_sha256"] == hashlib.sha256((repository / ".git/index").read_bytes()).hexdigest()
    )
    assert (
        obs["tracked_count"] == obs["file_count"] == 3
        and obs["python_source_count"] == 1
        and tree(repository) == before
    )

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
    assert (
        helper.observe_initialization_target(repository, exclude_initialization=True)[
            "untracked_count"
        ]
        == 1
    )

    git(repository, "switch", "-c", "DETACHED")
    br = helper.observe_initialization_target(repository)
    git(repository, "switch", "--detach", "HEAD")
    det = helper.observe_initialization_target(repository)
    assert (
        br["branch"]["kind"] == "branch"
        and det["branch"] == {"kind": "detached"}
        and br["head"] == det["head"]
    )

    for p in (repository / "source.py", repository / "untracked.py"):
        p.write_bytes(b"first\n")
        a = helper.observe_initialization_target(repository)
        p.write_bytes(b"second\n")
        b = helper.observe_initialization_target(repository)
        assert (
            a["worktree_sha256"] != b["worktree_sha256"] and a["index_sha256"] == b["index_sha256"]
        )

    nested = repository / "nested"
    shutil.copytree(git_seed, nested)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "not-git"))
    assert helper.observe_initialization_target(nested)["root"] == nested.as_posix()
    assert helper.resolve_initialization_root(nested) == nested


def test_security_refusals_limits_and_diagnostics(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repository / ".ai").mkdir()
    (repository / ".ai/repository-id").write_bytes(b"id\n")
    git(repository, "add", ".ai/repository-id")
    before = tree(repository)
    with pytest.raises(AiflowError) as e_id:
        helper.observe_initialization_target(repository, exclude_initialization=True)
    assert e_id.value.code == "INIT_EXISTING_IDENTITY" and tree(repository) == before
    git(repository, "reset", "-q", "HEAD", "--", ".ai/repository-id")
    shutil.rmtree(repository / ".ai")

    os.link(repository / "source.py", tmp_path / "shared.py")
    with pytest.raises(AiflowError):
        helper.observe_initialization_target(repository)
    (tmp_path / "shared.py").unlink()

    marker, script = repository / ".git/was-executed", repository / ".git/untrusted.py"
    script.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('bad')\n", encoding="utf-8"
    )
    git(repository, "config", "core.fsmonitor", f'"{sys.executable}" "{script}"')
    helper.observe_initialization_target(repository)
    assert not marker.exists()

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
    monkeypatch.undo()

    for limit in ("MAX_FILES", "MAX_FILE_BYTES", "OBSERVATION_TIMEOUT_SECONDS"):
        with monkeypatch.context() as mp:
            mp.setattr(helper, limit, 0 if limit == "OBSERVATION_TIMEOUT_SECONDS" else 1)
            with pytest.raises(AiflowError):
                helper.observe_initialization_target(repository)

    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    with pytest.raises(AiflowError) as no_git:
        helper.resolve_initialization_root(plain)
    assert no_git.value.code == "INIT_GIT_INVALID"

    empty = tmp_path / "empty-repo"
    empty.mkdir()
    git(empty, "init", "-b", "feature")
    with pytest.raises(AiflowError) as no_head:
        helper.observe_initialization_target(empty)
    assert no_head.value.code == "INIT_GIT_INVALID"

    secret = "https://user:super-secret-token@example.invalid/private.gitconfig"
    cfg = repository / ".git/config"
    cfg.write_text(cfg.read_text("utf-8") + f'\n[include]\n\tpath = "{secret}"\n', encoding="utf-8")
    with pytest.raises(AiflowError) as cfg_err:
        helper.resolve_initialization_root(repository)
    assert (
        cfg_err.value.code == "INIT_GIT_CONFIG_UNSUPPORTED" and secret not in cfg_err.value.message
    )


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


def test_runner_env_exit_codes_timeouts_and_stream_bounds(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for k, v in (("GIT_CONFIG_COUNT", "1"), ("NPM_TOKEN", "priv"), ("HTTPS_PROXY", "proxy")):
        monkeypatch.setenv(k, v)
    calls = _fake_runner(monkeypatch, FakeProcess())
    assert _run_fake(repository) == (0, b"facts\n")
    cmd, opts = calls[0]
    assert (
        "core.fsmonitor=false" in cmd
        and opts["shell"] is False
        and not {"GIT_CONFIG_COUNT", "NPM_TOKEN"}.intersection(opts["env"])
    )

    _fake_runner(monkeypatch, FakeProcess(code=1))
    assert _run_fake(repository, allowed=(0, 1)) == (1, b"facts\n")
    with pytest.raises(AiflowError):
        _run_fake(repository, allowed=(0,))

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

    monkeypatch.setattr(helper, "MAX_GIT_OUTPUT_BYTES", 4)
    for out, err in ((b"12345", b""), (b"123", b"45")):
        _fake_runner(monkeypatch, FakeProcess(stdout=out, stderr=err))
        with pytest.raises(AiflowError) as e_lim:
            _run_fake(repository)
        assert e_lim.value.code == "INIT_GIT_OUTPUT_LIMIT"


def test_git_protocol_paths_linked_worktree_and_tool_validation(
    repository: Path, git_seed: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proto = {
        ("rev-parse", "--show-toplevel"): (0, repository.as_posix().encode() + b"\n"),
        ("rev-parse", "--absolute-git-dir"): (0, (repository / ".git").as_posix().encode() + b"\n"),
        ("rev-parse", "--git-common-dir"): (0, b".git\n"),
        ("rev-parse", "--verify", "HEAD^{commit}"): (0, b"a" * 40 + b"\n"),
        ("symbolic-ref", "--quiet", "HEAD"): (0, b"refs/heads/feature\n"),
        ("ls-tree", "-r", "-z", "--name-only", "HEAD"): (0, b"source.py\0"),
        ("ls-files", "--stage", "-z"): (0, b"100644 " + b"b" * 40 + b" 0\tsource.py\0"),
        ("ls-files", "--others", "--exclude-standard", "-z"): (0, b""),
    }
    monkeypatch.setattr(helper, "_run_git", lambda _c, args, **_kw: proto[args])
    for k, val in (
        (("ls-files", "--stage", "-z"), b"no-tab\0"),
        (("rev-parse", "--verify", "HEAD^{commit}"), b"not-a-sha\n"),
        (("symbolic-ref", "--quiet", "HEAD"), b"HEAD\n"),
        (("ls-files", "--others", "--exclude-standard", "-z"), b"source.py\0"),
    ):
        saved = proto[k]
        proto[k] = (0, val)
        with pytest.raises(AiflowError):
            helper.observe_initialization_target(repository)
        proto[k] = saved
    monkeypatch.undo()

    for raw in (b"relative\\file", b"../outside", b"/absolute", b"\xff"):
        with pytest.raises(AiflowError):
            helper._relative_path(raw)
    for raw in (b"not-terminated", b"\0"):
        with pytest.raises(AiflowError):
            helper._records(raw)

    marker, relocated = repository / ".git", repository / "git-data"
    marker.rename(relocated)
    marker.write_text(f"gitdir: {relocated.as_posix()}\n", encoding="utf-8")
    with pytest.raises(AiflowError) as e_wt:
        helper.observe_initialization_target(repository)
    assert e_wt.value.code == "INIT_LINKED_WORKTREE_UNSUPPORTED"
    marker.unlink()
    relocated.rename(marker)

    with (repository / ".git/config").open("ab") as s:
        s.write(b'\n[include]\n path = "outside-config"\n')
    monkeypatch.setattr(helper.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned git"))
    with pytest.raises(AiflowError) as e_cfg:
        helper.observe_initialization_target(repository)
    assert e_cfg.value.code == "INIT_GIT_CONFIG_UNSUPPORTED"
    monkeypatch.undo()

    for kind in ("missing", "inside-target", "wrong-program"):
        cand = repository / "git.exe"
        if kind == "inside-target":
            cand.write_bytes(b"untrusted\n")
        found = (
            None
            if kind == "missing"
            else (str(cand) if kind == "inside-target" else sys.executable)
        )
        monkeypatch.setattr(helper.shutil, "which", lambda _n, f=found: f)
        with pytest.raises(AiflowError) as err:
            helper.resolve_initialization_root(repository)
        assert err.value.code == "INIT_GIT_UNAVAILABLE"

    root = repository / "nested"
    shutil.copytree(git_seed, root)
    child = root / "sub"
    child.mkdir()
    prog = repository / "bin/git.exe"
    prog.parent.mkdir()
    prog.write_bytes(b"untrusted\n")
    monkeypatch.setattr(helper.shutil, "which", lambda _n: str(prog))
    with pytest.raises(AiflowError):
        helper.observe_initialization_target(child)

    real, alias = tmp_path / "real-tools", tmp_path / "tool-alias"
    real.mkdir()
    (real / "git.exe").write_bytes(b"synthetic\n")
    try:
        alias.symlink_to(real, target_is_directory=True)
    except OSError:
        return
    monkeypatch.setattr(helper.shutil, "which", lambda _n: str(alias / "git.exe"))
    with pytest.raises(AiflowError):
        helper.resolve_initialization_root(repository)


def test_file_facts_cross_api_windows_and_posix_identity_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import stat
    from time import monotonic
    from types import SimpleNamespace

    target = tmp_path / "tracked.txt"
    payload = b"stable-content\n"
    target.write_bytes(payload)
    real = target.lstat()
    birth_ns = 1_700_000_000_000_000_000
    change_ns = birth_ns + 5_000_000

    def mkstat(*, ctime_ns: int, birth: object = "OMIT", **overrides: object) -> SimpleNamespace:
        data: dict[str, object] = {
            "st_mode": stat.S_IFREG | 0o644,
            "st_dev": real.st_dev,
            "st_ino": real.st_ino or 101,
            "st_nlink": 1,
            "st_size": len(payload),
            "st_mtime_ns": real.st_mtime_ns,
            "st_ctime_ns": ctime_ns,
            "st_file_attributes": 0,
        }
        if birth != "OMIT":
            data["st_birthtime_ns"] = birth
        data.update(overrides)
        return SimpleNamespace(**data)

    def run_facts(
        lstats: list[SimpleNamespace], fstats: list[SimpleNamespace], *, is_windows: bool
    ) -> tuple[str, int, int]:
        l_iter, f_iter = iter(lstats), iter(fstats)
        orig_lstat = Path.lstat
        with monkeypatch.context() as mp:
            mp.setattr(helper, "_is_windows", lambda: is_windows)
            mp.setattr(
                Path,
                "lstat",
                lambda self, *a, **kw: (
                    next(l_iter) if self == target else orig_lstat(self, *a, **kw)
                ),
            )
            mp.setattr(helper.os, "fstat", lambda _fd: next(f_iter))
            return helper._file_facts(target, 1024, monotonic() + 30.0)

    # Windows Py3.12+: lstat ctime=CreationTime, fstat ctime=ChangeTime, birthtime matches
    win_ls = mkstat(ctime_ns=birth_ns, birth=birth_ns)
    win_fs = mkstat(ctime_ns=change_ns, birth=birth_ns)
    digest, size, _mode = run_facts([win_ls, win_ls], [win_fs, win_fs], is_windows=True)
    assert digest == hashlib.sha256(payload).hexdigest() and size == len(payload)

    # Windows Python 3.11 / legacy mock without st_birthtime_ns
    leg_same = mkstat(ctime_ns=birth_ns)
    leg_diff = mkstat(ctime_ns=change_ns)
    assert run_facts([leg_same, leg_same], [leg_same, leg_same], is_windows=True)[1] == len(payload)
    with pytest.raises(AiflowError) as err:
        run_facts([leg_same, leg_same], [leg_diff, leg_diff], is_windows=True)
    assert err.value.code == "INIT_GIT_CHANGED"

    # Same-API ctime drift, birthtime drift/missing/invalid, and mtime drift must reject
    bad_cases = [
        ([win_ls, win_ls], [win_fs, mkstat(ctime_ns=change_ns + 1, birth=birth_ns)], True),
        ([win_ls, mkstat(ctime_ns=birth_ns + 1, birth=birth_ns)], [win_fs, win_fs], True),
        ([win_ls, win_ls], [mkstat(ctime_ns=change_ns, birth=birth_ns + 1)] * 2, True),
        ([win_ls, win_ls], [mkstat(ctime_ns=change_ns)] * 2, True),
        ([win_ls, mkstat(ctime_ns=birth_ns)], [win_fs, win_fs], True),
        ([win_ls, win_ls], [win_fs, mkstat(ctime_ns=change_ns)], True),
        ([win_ls, win_ls], [mkstat(ctime_ns=change_ns, birth=0)] * 2, True),
        ([win_ls, win_ls], [mkstat(ctime_ns=change_ns, birth=-1)] * 2, True),
        ([win_ls, win_ls], [mkstat(ctime_ns=change_ns, birth=True)] * 2, True),
        ([win_ls, win_ls], [mkstat(ctime_ns=change_ns, birth=None)] * 2, True),
        (
            [win_ls, win_ls],
            [mkstat(ctime_ns=change_ns, birth=birth_ns, st_mtime_ns=real.st_mtime_ns + 1)] * 2,
            True,
        ),
        # POSIX must reject diverging st_ctime_ns even when st_birthtime_ns matches
        ([win_ls, win_ls], [win_fs, win_fs], False),
    ]
    for lstats, fstats, is_win in bad_cases:
        with pytest.raises(AiflowError) as err:
            run_facts(lstats, fstats, is_windows=is_win)
        assert err.value.code == "INIT_GIT_CHANGED"

    # POSIX accepts matching st_ctime_ns
    assert run_facts([win_ls, win_ls], [win_ls, win_ls], is_windows=False)[1] == len(payload)
