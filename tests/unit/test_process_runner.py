"""Controlled process runner tests using short local Python commands only."""

from __future__ import annotations

import ctypes as c
import errno
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from aiflow import process_runner
from aiflow.errors import ContractError
from aiflow.process_runner import run_execution
from aiflow.verification import VerificationCheck, VerificationExecution

_NT_R, _NT_D = r"C:\Work\Repo", r"C:\Work\Repo\logs\run"
_PX_R, _PX_D = "/srv/Work/repo", "/srv/Work/repo/logs/run"


class _OsProxy:
    """Module-level os proxy so cross-platform tests never mutate global os.name."""

    def __init__(self, **overrides: Any) -> None:
        self._overrides = overrides

    def __getattr__(self, name: str) -> Any:
        if name in self._overrides:
            return self._overrides[name]
        return getattr(os, name)


def check(
    argv: tuple[str, ...], *, timeout: int = 2, environment: dict[str, str] | None = None
) -> VerificationCheck:
    return VerificationCheck(
        "check", "V0", argv, environment or {}, Path.cwd(), timeout, True, "exit_zero"
    )


def execution(item: VerificationCheck) -> VerificationExecution:
    return VerificationExecution(
        "EXEC-001", item.argv, item.environment, item.cwd, item.timeout_seconds, ("check",)
    )


def _run(
    item: VerificationCheck,
    tmp_path: Path,
    *,
    exc: VerificationExecution | None = None,
    run_dir: Path | None = None,
    repo: Path | None = None,
    seq: int = 1,
    sensitive: list[str] | None = None,
):
    return run_execution(
        exc or execution(item),
        {item.check_id: item},
        run_dir=run_dir or (tmp_path / "logs/run"),
        allowed_run_root=tmp_path / "logs",
        repository_root=repo or Path.cwd(),
        sequence=seq,
        sensitive_values=sensitive or (),
    )[0]


@pytest.mark.parametrize("limit", [0, 1024 * 1024 + 1, True])
def test_invalid_output_limit_is_rejected_before_process_creation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, limit: int
) -> None:
    monkeypatch.setattr(
        process_runner, "_node_kernel", lambda: pytest.fail("invalid limits must be rejected first")
    )
    res = process_runner.run_node_process(
        (sys.executable,), cwd=tmp_path, environment={}, timeout_seconds=2, max_output_bytes=limit
    )
    assert res.cleanup == "not_started" and res.execution_error


@pytest.mark.skipif(os.name != "nt", reason="Windows Job output boundary")
def test_configured_limit_detects_the_first_excess_byte_per_stream(tmp_path: Path) -> None:
    limit = 16 * 1024
    res = process_runner.run_node_process(
        (
            sys.executable,
            "-I",
            "-S",
            "-c",
            f"import os; os.write(1, b'A' * {limit}); os.write(2, b'B' * {limit + 1})",
        ),
        cwd=tmp_path,
        environment={"SystemRoot": os.environ["SystemRoot"]},
        timeout_seconds=10,
        max_output_bytes=limit,
    )
    assert (
        res.returncode in {0, 138}
        and not res.timed_out
        and not res.execution_error
        and res.cleanup == "confirmed"
    )
    assert res.stdout == b"A" * limit and not res.stdout_overflow
    assert res.stderr == b"B" * limit and res.stderr_overflow


def test_runner_captures_success_redaction_and_failure_modes(tmp_path: Path) -> None:
    ok = _run(
        check((sys.executable, "-c", "import sys; print('TOKEN=secret-value'); sys.exit(0)")),
        tmp_path,
        sensitive=["secret-value"],
    )
    assert ok.conclusion == "passed" and not ok.stdout_log_ref.startswith("/")
    assert "secret-value" not in (tmp_path / "logs/run" / ok.stdout_log_ref).read_text()

    ordinary = _run(
        check((sys.executable, "-c", "print('ordinary-check')")),
        tmp_path,
        run_dir=tmp_path / "logs/ord",
    )
    assert (
        ordinary.returncode == 0
        and ordinary.conclusion == "passed"
        and "ordinary-check" in ordinary.command_summary
    )
    assert (
        _run(
            check((sys.executable, "-c", "import sys; sys.exit(3)")),
            tmp_path,
            run_dir=tmp_path / "logs/one",
            seq=1,
        ).conclusion
        == "failed"
    )
    assert (
        _run(
            check((sys.executable, "-c", "import time; time.sleep(2)"), timeout=1),
            tmp_path,
            run_dir=tmp_path / "logs/two",
            seq=2,
        ).timed_out
        is True
    )
    assert (
        _run(
            check(("not-a-real-program",), timeout=1),
            tmp_path,
            run_dir=tmp_path / "logs/three",
            seq=3,
        ).conclusion
        == "failed"
    )


def test_runner_rejects_escapes_and_replaced_execution_data(tmp_path: Path) -> None:
    item = check((sys.executable, "-c", "print('ok')"))
    with pytest.raises(ContractError):
        _run(item, tmp_path, run_dir=tmp_path / "outside")
    with pytest.raises(ContractError):
        _run(item, tmp_path, repo=tmp_path)
    with pytest.raises(ContractError):
        _run(
            check(
                (sys.executable, "-c", "print('ok')"),
                environment={"COVERAGE_FILE": str(tmp_path / "outside.coverage")},
            ),
            tmp_path,
        )

    cov_item = check(
        (sys.executable, "-c", "print('ok')"),
        environment={"COVERAGE_FILE": str(tmp_path / "logs/coverage")},
    )
    for patch in [
        {"environment": {}},
        {"timeout_seconds": 3},
        {"check_ids": ("check", "check")},
        {"check_ids": ("unknown",)},
    ]:
        with pytest.raises(ContractError) as err:
            _run(cov_item, tmp_path, exc=replace(execution(cov_item), **patch))  # type: ignore[arg-type]
        assert err.value.code == "RUNNER_EXECUTION_INVALID"


def test_timeout_kills_child_process_tree(tmp_path: Path) -> None:
    sentinel = tmp_path / "child-survived.txt"
    child = (
        f"import pathlib, time; time.sleep(2); pathlib.Path({str(sentinel)!r}).write_text('alive')"
    )
    parent = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(10)"
    )
    assert _run(check((sys.executable, "-c", parent), timeout=1), tmp_path).timed_out is True
    time.sleep(3)
    assert not sentinel.exists()


def _observe_posix_popen(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[dict[str, Any]], list[int | None]]:
    """Observe real Popen/communicate arguments on POSIX without blocking auxiliary calls."""
    real_popen = process_runner.subprocess.Popen
    calls: list[dict[str, Any]] = []
    timeouts: list[int | None] = []

    def launch(argv: Any, **kwargs: Any) -> Any:
        calls.append({"argv": argv, **kwargs})
        proc = real_popen(argv, **kwargs)
        real_communicate = proc.communicate

        def communicate(*cargs: Any, **ckwargs: Any) -> Any:
            timeouts.append(ckwargs.get("timeout", cargs[0] if cargs else None))
            return real_communicate(*cargs, **ckwargs)

        proc.communicate = communicate  # type: ignore[method-assign]
        return proc

    monkeypatch.setattr(process_runner.subprocess, "Popen", launch)
    return calls, timeouts


def _observe_windows_create(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Verify Windows generic runs never call Popen and capture real CreateProcessW inputs."""
    monkeypatch.setattr(
        process_runner.subprocess,
        "Popen",
        lambda *_a, **_k: pytest.fail("Windows generic runner must not call Popen"),
    )
    real_kernel, real_last_error = process_runner._node_kernel()
    observed: list[dict[str, Any]] = []
    orig_create = real_kernel.CreateProcessW

    class _CreateSpy:
        def __init__(self) -> None:
            self.restype: Any = None
            self.argtypes: Any = None

        def __call__(self, *cargs: Any) -> Any:
            orig_create.restype, orig_create.argtypes = self.restype, self.argtypes
            env_block = cargs[6][:]
            env_map = dict(
                entry.split("=", 1) for entry in env_block.split("\0") if entry and "=" in entry
            )
            observed.append(
                {
                    "app": cargs[0],
                    "cmd": cargs[1].value,
                    "inherit": cargs[4],
                    "flags": cargs[5],
                    "env": env_map,
                    "cwd": cargs[7],
                }
            )
            return orig_create(*cargs)

    class _KernelSpy:
        CreateProcessW = _CreateSpy()

        def __getattr__(self, name: str) -> Any:
            return getattr(real_kernel, name)

    monkeypatch.setattr(process_runner, "_node_kernel", lambda: (_KernelSpy(), real_last_error))
    return observed


def test_runner_minimal_env_and_path_hiding_without_changing_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, run_dir = tmp_path / "repo 中文", tmp_path / "logs/run dir"
    repo.mkdir()
    args = (
        "ordinary-check",
        f"--root={repo / 'config.toml'}",
        f"--cov-report=xml:{run_dir / 'coverage.xml'}",
        "--run-dir",
        str(run_dir),
        "",
        'a "quoted" value',
        "ending in space and slash \\",
        "%SystemRoot% & $PATH | *",
    )
    script = (
        "import json, os, sys; assert sys.argv[-1] == '--token=top-secret'; "
        "print(json.dumps([os.getcwd(), sys.argv[1:-1], dict(os.environ)]))"
    )
    item = replace(
        check(
            (sys.executable, "-I", "-B", "-c", script, *args, "--token=top-secret"),
            environment={"COVERAGE_FILE": str(run_dir / ".coverage")},
        ),
        cwd=repo,
    )
    posix_calls: list[dict[str, Any]] = []
    posix_timeouts: list[int | None] = []
    win_calls: list[dict[str, Any]] = []
    if os.name == "nt":
        win_calls = _observe_windows_create(monkeypatch)
        win_job_ctx = mock.patch.object(
            process_runner, "_run_win32_job", wraps=process_runner._run_win32_job
        )
    else:
        posix_calls, posix_timeouts = _observe_posix_popen(monkeypatch)
        win_job_ctx = mock.MagicMock()

    with (
        mock.patch.object(process_runner, "_run_child", wraps=process_runner._run_child) as launch,
        win_job_ctx as win_job,
    ):
        res = _run(item, tmp_path, run_dir=run_dir, repo=repo, sensitive=["top-secret"])

    launch.assert_called_once_with(item.argv, repo.resolve(), mock.ANY, item.timeout_seconds)
    child_cwd, child_args, child_env = json.loads((run_dir / res.stdout_log_ref).read_text("utf-8"))
    assert res.conclusion == "passed" and res.returncode == 0 and not res.timed_out
    assert child_cwd == str(repo.resolve()) and child_args == list(args)
    assert (run_dir / res.stderr_log_ref).read_bytes() == b""

    allowed_keys = {
        "PATH",
        "SystemRoot",
        "ProgramData",
        "COVERAGE_FILE",
        "TEMP",
        "TMP",
        "TMPDIR",
    }
    if os.name == "nt":
        assert len(win_calls) == 1
        actual = win_calls[0]
        assert actual["app"] == sys.executable and actual["inherit"] is True
        assert actual["flags"] == 0x08080604 and actual["cwd"] == str(repo.resolve())
        env = actual["env"]
        assert isinstance(env, dict) and env == launch.call_args.args[2]
        assert win_job.call_args.kwargs["timeout_seconds"] == item.timeout_seconds
        assert {k.upper() for k in child_env} <= {k.upper() for k in allowed_keys}
        assert child_env["COVERAGE_FILE"] == str(run_dir / ".coverage")
    else:
        assert len(posix_calls) == 1 and posix_timeouts == [item.timeout_seconds]
        actual = posix_calls[0]
        assert actual["argv"] == list(item.argv) and actual["shell"] is False
        assert actual["start_new_session"] is True
        env = actual["env"]
        assert isinstance(env, dict) and env == launch.call_args.args[2]
        extra = set(child_env) - set(env)
        assert extra <= {"LC_CTYPE"}
        if "LC_CTYPE" in extra:
            assert child_env["LC_CTYPE"].upper() in {"C.UTF-8", "C.UTF8", "POSIX.UTF-8"}
        assert {k: v for k, v in child_env.items() if k not in extra} == env

    assert set(env) <= allowed_keys
    defaults = {
        os.path.realpath(e) if os.name == "posix" and os.path.isabs(e) else e
        for e in os.defpath.split(os.pathsep)
        if e
    }
    assert defaults <= set(env["PATH"].split(os.pathsep)) and env["COVERAGE_FILE"] == str(
        run_dir / ".coverage"
    )
    for key in ("SystemRoot", "ProgramData"):
        assert (
            (env.get(key) == os.environ[key])
            if (os.name == "nt" and os.environ.get(key))
            else (key not in env)
        )
    for forbidden in (sys.executable, str(repo / "config.toml"), str(run_dir), "top-secret"):
        assert forbidden not in res.command_summary
    for token in (
        "${PYTHON}",
        "--root=${REPO_ROOT}",
        "--cov-report=xml:${RUN_DIR}",
        "--run-dir ${RUN_DIR}",
        "config.toml",
        "coverage.xml",
        "ordinary-check",
    ):
        assert token in res.command_summary


def test_runner_keeps_both_large_streams_and_parses_before_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Split a UTF-8 character and a sensitive value across successive 16 KiB boundaries.
    script = r"""
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

Path("started").touch(exist_ok=False)
def emit(stream, pad, tail):
    data = pad * 16383 + b"\xe4\xb8\xad" + pad * 16378 + b"cut-across"
    data += b"\xff\r\nTOKEN=hidden\rprivate-123\n" + pad * (1024 * 1024) + tail
    stream.buffer.write(data)
    stream.buffer.flush()

with ThreadPoolExecutor(max_workers=2) as pool:
    out = pool.submit(emit, sys.stdout, b"A", b"stdout-end\r\n")
    err = pool.submit(emit, sys.stderr, b"B", b"TOTAL 95.25%\r\n")
    out.result()
    err.result()
"""
    run_dir = tmp_path / "logs/run"
    item = replace(
        check((sys.executable, "-I", "-B", "-c", script), timeout=15),
        cwd=tmp_path,
        result_parser="diff_cover",
        threshold=90,
    )
    strict = replace(item, check_id="strict", threshold=96)
    checks = {item.check_id: item, strict.check_id: strict}
    if os.name == "nt":
        monkeypatch.setattr(
            process_runner.subprocess,
            "Popen",
            lambda *_a, **_k: pytest.fail("Windows generic runner must not call Popen"),
        )
        posix_calls: list[dict[str, Any]] = []
    else:
        posix_calls, _ = _observe_posix_popen(monkeypatch)
    passed, failed = run_execution(
        replace(execution(item), check_ids=tuple(checks)),
        checks,
        run_dir=run_dir,
        allowed_run_root=tmp_path / "logs",
        repository_root=tmp_path,
        sequence=7,
        sensitive_values=("cut-across", "95.25%"),
        extra_redaction_patterns=(r"private-\d+",),
    )
    if os.name != "nt":
        assert len(posix_calls) == 1 and posix_calls[0]["shell"] is False
    assert (tmp_path / "started").is_file()
    assert passed.conclusion == "passed" and passed.reason_code is None
    assert failed.conclusion == "failed"
    assert failed.reason_code == "VERIFICATION_DIFF_COVERAGE_BELOW_THRESHOLD"
    assert failed == replace(
        passed, check_id="strict", conclusion="failed", reason_code=failed.reason_code
    )
    assert passed.returncode == 0 and not passed.timed_out
    assert passed.stdout_log_ref == "check-007.stdout.log"
    assert passed.stderr_log_ref == "check-007.stderr.log"
    for ref, pad, tail in (
        (passed.stdout_log_ref, "A", "stdout-end\n"),
        (passed.stderr_log_ref, "B", "TOTAL [REDACTED]\n"),
    ):
        expected = pad * 16383 + "中" + pad * 16378 + "[REDACTED]\ufffd\n"
        expected += "TOKEN=[REDACTED]\n[REDACTED]\n" + pad * (1024 * 1024) + tail
        assert (run_dir / ref).read_bytes() == expected.encode("utf-8")


@pytest.mark.parametrize("git_in_defaults", [False, True])
def test_runner_preserves_search_order_for_default_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_in_defaults: bool
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    if os.name == "posix":
        alias = tmp_path / "alias"
        alias.symlink_to(first, target_is_directory=True)
        defaults, expected = (
            [str(alias), str(second), str(first)],
            [str(first.resolve()), str(second.resolve())],
        )
    else:
        defaults, expected = [".", str(first), str(second)], [".", str(first), str(second)]
    git_dir = first if git_in_defaults else tmp_path / "extra"
    if not git_in_defaults:
        git_dir.mkdir()
        expected.append(str(git_dir.resolve()))
    monkeypatch.setattr(os, "defpath", os.pathsep.join(defaults))
    monkeypatch.setattr(process_runner.shutil, "which", lambda _: str(git_dir / "git"))
    res = _run(check((sys.executable, "-c", "import os; print(os.environ['PATH'])")), tmp_path)
    assert (tmp_path / "logs/run" / res.stdout_log_ref).read_text("utf-8").strip().split(
        os.pathsep
    ) == expected


@pytest.mark.parametrize("case", ["distinct", "shared", "missing_ssh_keygen"])
def test_runner_includes_git_and_ssh_keygen_directories_in_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    default_d, git_d, ssh_d = ((tmp_path / n).resolve() for n in ("default", "git-bin", "ssh-bin"))
    for d in (default_d, git_d, ssh_d):
        d.mkdir()
    progs = {
        "distinct": (
            {"git": str(git_d / "git"), "ssh-keygen": str(ssh_d / "ssh-keygen")},
            [str(default_d), str(git_d), str(ssh_d)],
        ),
        "shared": (
            {"git": str(git_d / "git"), "ssh-keygen": str(git_d / "ssh-keygen")},
            [str(default_d), str(git_d)],
        ),
        "missing_ssh_keygen": (
            {"git": str(git_d / "git"), "ssh-keygen": None},
            [str(default_d), str(git_d)],
        ),
    }[case]
    monkeypatch.setattr(os, "defpath", str(default_d))
    monkeypatch.setattr(process_runner.shutil, "which", lambda prog: progs[0].get(prog))
    res = _run(check((sys.executable, "-c", "import os; print(os.environ['PATH'])")), tmp_path)
    assert (tmp_path / "logs/run" / res.stdout_log_ref).read_text("utf-8").strip().split(
        os.pathsep
    ) == progs[1]


@pytest.mark.parametrize(
    ("platform", "program_data", "expected"),
    [
        ("nt", "C:\\ProgramData", {"SystemRoot": "C:\\Windows", "ProgramData": "C:\\ProgramData"}),
        ("nt", None, {"SystemRoot": "C:\\Windows"}),
        ("posix", "C:\\ProgramData", {}),
    ],
)
def test_environment_forwards_windows_system_variables_only_on_nt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    program_data: str | None,
    expected: dict[str, str],
) -> None:
    run_dir, temp_root = tmp_path / "run", tmp_path / "temp"
    run_dir.mkdir(mode=0o700)
    temp_root.mkdir(mode=0o700)
    fake_root = process_runner.PinnedDir(temp_root, (1, 1))
    fake_child = process_runner.PinnedDir(temp_root / "aiflow-check-unit", (1, 2))
    monkeypatch.setattr(process_runner, "pin_existing_dir", lambda _p: fake_root)
    monkeypatch.setattr(process_runner, "create_private_dir", lambda *_a, **_k: fake_child)
    monkeypatch.setattr(
        process_runner,
        "os",
        SimpleNamespace(
            name=platform, defpath=os.defpath, pathsep=os.pathsep, path=os.path, environ=os.environ
        ),
    )
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setenv("ProgramData", program_data) if program_data else monkeypatch.delenv(
        "ProgramData", raising=False
    )
    env, tdir_pin, troot_pin = process_runner._environment(
        check((sys.executable, "-c", "pass")), run_dir, temp_root
    )
    assert tdir_pin is fake_child and troot_pin is fake_root
    tdir_pin.close()
    troot_pin.close()
    for k in ("SystemRoot", "ProgramData"):
        assert (env[k] == expected[k]) if k in expected else (k not in env)


@pytest.mark.parametrize("selected", ["TMPDIR", "TEMP", "TMP", "default"])
def test_runner_gives_each_child_a_private_temp_in_selected_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected: str
) -> None:
    roots = {k: tmp_path / k.lower() for k in ("TMPDIR", "TEMP", "TMP", "default")}
    for r in roots.values():
        r.mkdir(mode=0o700)
    order = ["TMPDIR", "TEMP", "TMP"]
    for idx, k in enumerate(order):
        monkeypatch.delenv(k, raising=False) if (
            selected == "default" or idx < order.index(selected)
        ) else monkeypatch.setenv(k, str(roots[k]))
    if selected == "default":
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(roots["default"]))
    for k in ("PYTHONPATH", "PYTHONOPTIMIZE", "PYTEST_ADDOPTS", "NODE_OPTIONS", "API_TOKEN"):
        monkeypatch.setenv(k, "must-not-be-inherited")
    before = dict(os.environ)
    script = (
        "import json, os, sys, tempfile\nfrom pathlib import Path\nroot = Path(sys.argv[1])\n"
        "roles = [os.environ.get(k) for k in ('TEMP', 'TMP', 'TMPDIR')]\n"
        "assert all(roles) and len(set(roles)) == 1\npriv = Path(roles[0])\n"
        "assert priv.parent == root and priv.name.startswith('aiflow-check-')\n"
        "assert not any(k in os.environ for k in ('PYTHONPATH', 'PYTHONOPTIMIZE', "
        "'PYTEST_ADDOPTS', 'NODE_OPTIONS', 'API_TOKEN'))\n"
        "assert Path(tempfile.gettempdir()) == priv\n"
        "fd, fn = tempfile.mkstemp(); os.close(fd); assert Path(fn).parent == priv\n"
        "print(json.dumps({'private': str(priv), 'file': fn}))\n"
    )
    item = check((sys.executable, "-B", "-c", script, str(roots[selected])), timeout=10)
    observed = []
    for seq in (1, 2):
        rd = tmp_path / f"logs/run-{seq}"
        res = _run(item, tmp_path, run_dir=rd, seq=seq)
        assert res.conclusion == "passed", (rd / res.stderr_log_ref).read_text("utf8")
        rep = json.loads((rd / res.stdout_log_ref).read_text("utf8"))
        priv, created = Path(rep["private"]), Path(rep["file"])
        assert (
            priv.parent == roots[selected]
            and not priv.is_relative_to(rd)
            and not priv.exists()
            and not created.exists()
        )
        observed.append(priv)
    assert observed[0] != observed[1] and dict(os.environ) == before


def test_runner_rejects_temp_and_policy_env_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "selected-temp"
    root.mkdir(mode=0o700)
    marker = root / "existing.txt"
    marker.write_bytes(b"preserved owned material")
    ident = root.stat()
    monkeypatch.setenv("TMPDIR", str(root))
    before, failure, attempts = (
        dict(os.environ),
        OSError("synthetic temporary storage unavailable"),
        [],
    )

    def unavailable(parent: Path, prefix: str, *, random_suffix: bool = False, **_k: Any) -> Any:
        assert prefix == "aiflow-check-" and random_suffix is True
        attempts.append(Path(parent))
        raise failure

    monkeypatch.setattr(process_runner, "create_private_dir", unavailable)
    monkeypatch.setattr(
        process_runner, "_run_child", lambda *_a, **_k: pytest.fail("reached launch")
    )
    with pytest.raises(ContractError) as caught:
        _run(check((sys.executable, "-c", "print('must not execute')")), tmp_path)
    assert caught.value.code == "RUNNER_TEMP_ROOT_INVALID" and caught.value.__cause__ is failure
    assert attempts == [root] and dict(os.environ) == before and list(root.iterdir()) == [marker]
    assert (root.stat().st_dev, root.stat().st_ino) == (
        ident.st_dev,
        ident.st_ino,
    ) and marker.read_bytes() == b"preserved owned material"
    monkeypatch.undo()

    monkeypatch.setattr(
        process_runner, "_run_child", lambda *_a, **_k: pytest.fail("reached process")
    )
    for key in ("TEMP", "TMP", "TMPDIR", "PYTHONPATH"):
        with pytest.raises(ContractError, match="environment"):
            _run(check((sys.executable, "-c", "pass"), environment={key: str(tmp_path)}), tmp_path)


@pytest.mark.parametrize(
    ("kind", "selected"), [("relative", "TMPDIR"), ("file", "TMP"), ("linked-parent", "TEMP")]
)
def test_runner_rejects_invalid_explicit_temp_before_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, selected: str
) -> None:
    if kind == "relative":
        root = Path("relative-temp-root")
    elif kind == "missing":
        root = tmp_path / "missing"
    elif kind == "file":
        root = tmp_path / "file"
        root.write_text("not a directory", encoding="utf8")
    else:
        actual = tmp_path / "actual"
        (actual / "child").mkdir(parents=True)
        linked = tmp_path / "linked"
        try:
            linked.symlink_to(actual, target_is_directory=True)
        except (OSError, NotImplementedError) as err:
            pytest.skip(f"directory symlinks unavailable: {err}")
        root = linked / "child" if kind == "linked-parent" else linked
    order = ["TMPDIR", "TEMP", "TMP"]
    for idx, k in enumerate(order):
        monkeypatch.delenv(k, raising=False) if idx < order.index(selected) else monkeypatch.setenv(
            k, str(root if k == selected else tmp_path)
        )
    calls: list[object] = []

    def forbidden(*args: object, **_kwargs: object) -> None:
        calls.append(args)
        pytest.fail("invalid explicit temp reached a probe, mkdir or process")

    for target, attr in [
        (process_runner, "_run_child"),
        (os, "mkdir"),
        (tempfile, "gettempdir"),
        (tempfile, "mkdtemp"),
    ]:
        monkeypatch.setattr(target, attr, forbidden)
    with pytest.raises(ContractError):
        _run(check((sys.executable, "-c", "pass")), tmp_path)
    assert calls == []


@pytest.mark.parametrize(
    ("platform", "argument", "expected"),
    [
        ("nt", "--root=(c:/WORK/REPO)", "--root=(${REPO_ROOT})"),
        ("nt", r"--root=C:\Work\Repo-other\config", r"--root=C:\Work\Repo-other\config"),
        (
            "nt",
            r"--cov-report=xml:c:/WORK\REPO/logs\run/coverage.xml",
            "--cov-report=xml:${RUN_DIR}/coverage.xml",
        ),
        ("posix", "--root=[/srv/Work/repo]", "--root=[${REPO_ROOT}]"),
        ("posix", "--root=/srv/work/repo", "--root=/srv/work/repo"),
        (
            "posix",
            "--cov-report=xml:/srv/Work/repo/logs/run/coverage.xml",
            "--cov-report=xml:${RUN_DIR}/coverage.xml",
        ),
        ("posix", "/srv/Work/repo,next", "${REPO_ROOT},next"),
        ("posix", "x/srv/Work/repo", "x/srv/Work/repo"),
    ],
)
def test_summary_path_boundaries_and_longest_match(
    monkeypatch: pytest.MonkeyPatch, platform: str, argument: str, expected: str
) -> None:
    monkeypatch.setattr(process_runner, "os", SimpleNamespace(name=platform))
    pure, repo, run = (
        (PureWindowsPath, _NT_R, _NT_D) if platform == "nt" else (PurePosixPath, _PX_R, _PX_D)
    )
    assert (
        process_runner._summary_paths(argument, repository_root=pure(repo), run_dir=pure(run))
        == expected
    )


def test_long_path_and_canon_path_normalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = tmp_path / "AlphaDir"
    d.mkdir()
    if os.name == "nt":
        assert process_runner._win_long_path(d).startswith("\\\\?\\")
        assert process_runner._win_long_path("\\\\?\\C:\\x") == "\\\\?\\C:\\x"
        assert process_runner._win_long_path("\\\\.\\C:\\x") == "\\\\.\\C:\\x"
        assert (
            process_runner._win_long_path("\\\\server\\share\\dir")
            == "\\\\?\\UNC\\server\\share\\dir"
        )
        assert process_runner._strip_win_prefix("\\\\?\\UNC\\srv\\sh\\a") == "\\\\srv\\sh\\a"
        c1 = process_runner._canon_path(d)
        c2 = process_runner._canon_path("\\\\?\\" + str(d))
        c3 = process_runner._canon_path("\\\\.\\" + str(d))
        assert c1 == c2 == c3
    else:
        assert not process_runner._win_long_path(d).startswith("\\\\?\\")
        assert process_runner._canon_path(d) == str(d.resolve(strict=True))
    with pytest.raises(FileNotFoundError):
        process_runner._canon_path(tmp_path / "does-not-exist", strict=True)
    # Cross-platform coverage of Windows prefix helpers on POSIX too.
    assert process_runner._strip_win_prefix("\\\\?\\UNC\\srv\\share\\f") == "\\\\srv\\share\\f"
    assert process_runner._strip_win_prefix("\\\\.\\C:\\x") == "C:\\x"
    assert process_runner._strip_win_prefix("/plain/path") == "/plain/path"
    monkeypatch.setattr(
        process_runner,
        "os",
        SimpleNamespace(
            name="nt",
            fspath=os.fspath,
            path=SimpleNamespace(
                abspath=lambda p: p, isabs=lambda _p: True, normcase=lambda p: p.lower()
            ),
        ),
    )
    assert process_runner._win_long_path("\\\\srv\\sh\\a") == "\\\\?\\UNC\\srv\\sh\\a"
    assert process_runner._win_long_path("\\\\.\\C:\\x") == "\\\\.\\C:\\x"
    assert process_runner._win_long_path("C:\\a\\b") == "\\\\?\\C:\\a\\b"


def test_single_shot_verify_owned_child_dir_and_absent(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    parent.mkdir(mode=0o700)
    with process_runner.pin_existing_dir(parent) as p_pin:
        with process_runner.create_private_dir(parent, "child") as c_pin:
            ok = process_runner.verify_owned_child_dir(
                parent,
                c_pin.path,
                parent_identity=p_pin.identity,
                expected_identity=c_pin.identity,
                pin=c_pin,
            )
            assert ok is not None and ok[1] == c_pin.identity
            assert not process_runner.verify_owned_child_absent(
                parent, c_pin.path, parent_identity=p_pin.identity, parent_pin=p_pin
            )
            # Non-direct missing path MUST return None / False, NEVER ("absent", None) / True.
            non_direct = parent / "sub" / "missing"
            assert (
                process_runner.verify_owned_child_dir(
                    parent,
                    non_direct,
                    parent_identity=p_pin.identity,
                    expected_identity=c_pin.identity,
                    pin=None,
                )
                is None
            )
            assert not process_runner.verify_owned_child_absent(
                parent, non_direct, parent_identity=p_pin.identity, parent_pin=p_pin
            )
            # Invalid identities or mismatching expected identity -> None.
            assert (
                process_runner.verify_owned_child_dir(
                    parent,
                    c_pin.path,
                    parent_identity=(0, 0),
                    expected_identity=c_pin.identity,
                )
                is None
            )
            assert (
                process_runner.verify_owned_child_dir(
                    parent,
                    c_pin.path,
                    parent_identity=p_pin.identity,
                    expected_identity=(999, 999),
                )
                is None
            )
            # Regular file -> None.
            reg = parent / "file.txt"
            reg.write_text("x", encoding="utf-8")
            rst = os.lstat(reg)
            assert (
                process_runner.verify_owned_child_dir(
                    parent,
                    reg,
                    parent_identity=p_pin.identity,
                    expected_identity=(rst.st_dev, rst.st_ino),
                )
                is None
            )
            # Remove child, then check pin-dead vs pin=None precedence!
            c_path, c_id = c_pin.path, c_pin.identity
            c_pin.close()
            c_path.rmdir()
            # Closed/dead pin + missing entry -> MUST return None (takes precedence over absent!).
            assert (
                process_runner.verify_owned_child_dir(
                    parent,
                    c_path,
                    parent_identity=p_pin.identity,
                    expected_identity=c_id,
                    pin=c_pin,
                )
                is None
            )
            # pin=None + direct missing child -> ("absent", None) and absent check True.
            assert process_runner.verify_owned_child_dir(
                parent, c_path, parent_identity=p_pin.identity, expected_identity=c_id, pin=None
            ) == ("absent", None)
            assert process_runner.verify_owned_child_absent(
                parent, c_path, parent_identity=p_pin.identity, parent_pin=p_pin
            )
        p_pin.close()
        assert not process_runner.verify_owned_child_absent(
            parent, parent / "missing", parent_identity=p_pin.identity, parent_pin=p_pin
        )


def test_create_private_dir_rejects_bad_names_and_existing_entry(tmp_path: Path) -> None:
    for bad in ("", ".", "..", "a/b", "a\\b"):
        with pytest.raises(ValueError):
            process_runner.create_private_dir(tmp_path, bad)
    existing = tmp_path / "existing"
    existing.mkdir()
    marker = existing / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        process_runner.create_private_dir(tmp_path, "existing", random_suffix=False)
    assert marker.read_text("utf-8") == "keep"


def test_win_handle_identity_311_and_312_and_dacl_verification_synthetic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exercise both Python 3.11 BHFI and 3.12+ FileIdInfo widths and DACL checks on all OSes."""
    sid_map = {1001: "S-1-5-21-1000", 1002: "S-1-5-18", 1003: "S-1-1-0"}
    ace_buf = c.create_string_buffer(32)
    ace_obj: Any = c.cast(ace_buf, c.POINTER(process_runner._AccessAllowedAce)).contents
    ace_obj.header.ace_type = 0
    ace_obj.mask = 0x10000000
    ace_ptr_addr = c.addressof(ace_buf)
    state: dict[str, Any] = {
        "fid_ok": True,
        "bhfi_ok": True,
        "sec_rc": 0,
        "ctrl": process_runner._WIN_SE_DACL_PROTECTED,
        "owner": 1001,
        "dacl_present": True,
        "ace_count": 1,
        "ace_sid": 1001,
        "ace_type": 0,
        "last_err": 0,
    }

    class _FakeApi:
        def last_error(self) -> int:
            return int(state["last_err"])

        def wstring_at(self, ptr: int) -> str:
            return sid_map[ptr]

        def LocalFree(self, _p: Any) -> int:
            return 0

        def CloseHandle(self, _h: Any) -> int:
            return 1

        def GetCurrentProcess(self) -> int:
            return 99

        def OpenProcessToken(self, _p: Any, _acc: int, tok_out: Any) -> int:
            tok_out._obj.value = 55
            return 1

        def GetTokenInformation(
            self, _t: Any, _cls: int, buf: Any, size: int, needed_out: Any
        ) -> int:
            sz = c.sizeof(process_runner._TokenUser)
            needed_out._obj.value = sz
            if buf is None:
                return 0
            tu: Any = c.cast(buf, c.POINTER(process_runner._TokenUser)).contents
            tu.user.sid = 1001
            return 1

        def ConvertSidToStringSidW(self, sid_ptr: Any, out_ptr: Any) -> int:
            val = sid_ptr if isinstance(sid_ptr, int) else getattr(sid_ptr, "value", 0)
            if val == ace_ptr_addr + 8:
                out_ptr._obj.value = state["ace_sid"]
            else:
                out_ptr._obj.value = val
            return 1

        def GetFileInformationByHandleEx(self, _h: Any, _cls: int, buf_ptr: Any, _sz: int) -> int:
            if not state["fid_ok"]:
                return 0
            fid: Any = buf_ptr._obj
            fid.vol_sn = 0x1122334455667788
            raw_id = (0xAABBCCDDEEFF00112233445566778899).to_bytes(16, "little")
            for i, b in enumerate(raw_id):
                fid.file_id[i] = b
            return 1

        def GetFileInformationByHandle(self, _h: Any, buf_ptr: Any) -> int:
            if not state["bhfi_ok"]:
                state["last_err"] = 5
                return 0
            bhfi: Any = buf_ptr._obj
            bhfi.attrs = process_runner._WIN_ATTR_DIRECTORY
            bhfi.vol_sn = 0x12345678
            bhfi.idx_hi = 0x0000000A
            bhfi.idx_lo = 0x0000000B
            bhfi.links = 1
            return 1

        def GetSecurityInfo(
            self,
            _h: Any,
            _ot: int,
            _si: int,
            owner_p: Any,
            _g: Any,
            dacl_p: Any,
            _s: Any,
            sd_p: Any,
        ) -> int:
            if state["sec_rc"] != 0:
                return int(state["sec_rc"])
            owner_p._obj.value = state["owner"]
            dacl_p._obj.value = 777 if state["dacl_present"] else 0
            sd_p._obj.value = 888
            return 0

        def GetSecurityDescriptorControl(self, _sd: Any, ctrl_p: Any, _rev: Any) -> int:
            ctrl_p._obj.value = state["ctrl"]
            return 1

        def GetAclInformation(self, _dacl: Any, info_p: Any, _sz: int, _cls: int) -> int:
            info_p._obj.ace_count = state["ace_count"]
            return 1

        def GetAce(self, _dacl: Any, _idx: int, ptr_p: Any) -> int:
            ace_obj.header.ace_type = state["ace_type"]
            ptr_p._obj.value = ace_ptr_addr
            return 1

        def ConvertStringSecurityDescriptorToSecurityDescriptorW(
            self, _sddl: str, _rev: int, sd_p: Any, _sz: Any
        ) -> int:
            sd_p._obj.value = 999
            return 1

        def GetSecurityDescriptorDacl(self, _sd: Any, pres_p: Any, dacl_p: Any, _def_p: Any) -> int:
            pres_p._obj.value = 1
            dacl_p._obj.value = 777
            return 1

        def SetSecurityInfo(self, *_a: Any) -> int:
            return int(state["sec_rc"])

    monkeypatch.setattr(process_runner, "_win_fs_api", lambda: _FakeApi())
    assert process_runner._win_current_user_sid() == "S-1-5-21-1000"

    # Python 3.12+ FileIdInfo (64-bit vol + 128-bit id)
    monkeypatch.setattr(process_runner.sys, "version_info", (3, 12, 14, "final", 0))
    assert process_runner._win_handle_identity(1) == (
        0x1122334455667788,
        0xAABBCCDDEEFF00112233445566778899,
    )
    # Fallback to BHFI when FileIdInfo returns 0 (e.g. non-NTFS volume)
    state["fid_ok"] = False
    assert process_runner._win_handle_identity(1) == (0x12345678, (0xA << 32) | 0xB)
    # Python 3.11 directly uses BHFI
    state["fid_ok"] = True
    monkeypatch.setattr(process_runner.sys, "version_info", (3, 11, 9, "final", 0))
    assert process_runner._win_handle_identity(1) == (0x12345678, (0xA << 32) | 0xB)

    # DACL verification positive & negative paths
    assert process_runner._verify_win_private_dacl(1, "S-1-5-21-1000") is True
    state["ace_type"] = 1  # ACCESS_DENIED_ACE_TYPE allowed
    assert process_runner._verify_win_private_dacl(1, "S-1-5-21-1000") is True
    state["ace_type"] = 5  # unexpected ACE type rejected
    assert process_runner._verify_win_private_dacl(1, "S-1-5-21-1000") is False
    state["ace_type"] = 0
    state["ace_sid"] = 1003  # Everyone write ACE rejected
    assert process_runner._verify_win_private_dacl(1, "S-1-5-21-1000") is False
    state["ace_sid"] = 1001
    state["owner"] = 1003  # untrusted owner rejected
    assert process_runner._verify_win_private_dacl(1, "S-1-5-21-1000") is False
    state["owner"] = 1001
    state["ctrl"] = 0  # missing SE_DACL_PROTECTED rejected
    assert process_runner._verify_win_private_dacl(1, "S-1-5-21-1000") is False
    state["ctrl"] = process_runner._WIN_SE_DACL_PROTECTED
    state["dacl_present"] = False  # NULL DACL rejected
    assert process_runner._verify_win_private_dacl(1, "S-1-5-21-1000") is False
    state["dacl_present"] = True
    state["sec_rc"] = 5
    assert process_runner._verify_win_private_dacl(1, "S-1-5-21-1000") is False
    with pytest.raises(OSError):
        process_runner._win_set_protected_dacl(1, "D:P")
    state["sec_rc"] = 0
    process_runner._win_set_protected_dacl(1, "D:P")


@pytest.mark.skipif(os.name != "nt", reason="Live Windows NTFS/DACL/reparse tests")
def test_windows_live_private_dacl_long_path_junction_hardlink_and_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "win_parent"
    parent.mkdir(mode=0o700)
    with process_runner.pin_existing_dir(parent) as p_pin:
        # 1. Both 0x00020081 and 0x00060081 pass live GetSecurityInfo(OWNER|DACL) & block rename.
        for write_dac in (False, True):
            with process_runner.create_private_dir(
                parent, "priv-", random_suffix=True, allow_write_dac=write_dac
            ) as d_pin:
                assert d_pin.handle is not None
                assert process_runner._verify_win_private_dacl(
                    d_pin.handle, process_runner._win_current_user_sid()
                )
                with pytest.raises(PermissionError):
                    os.rename(d_pin.path, parent / "renamed-blocked")
                assert process_runner.remove_owned_tree(
                    parent,
                    d_pin.path,
                    parent_identity=p_pin.identity,
                    expected_identity=d_pin.identity,
                    pin=d_pin,
                    parent_pin=p_pin,
                )
                assert not d_pin.path.exists()

        # 2. >260 char deep read-only tree + NTFS junction (target untouched!)
        target_outside = tmp_path / "junction_target"
        target_outside.mkdir()
        target_marker = target_outside / "must_survive.txt"
        target_marker.write_text("safe", encoding="utf-8")
        with process_runner.create_private_dir(parent, "deep_ro") as d_pin:
            deep = d_pin.path
            for idx in range(10):
                deep = deep / f"segment_{idx:02d}_xxxxxxxxxxxxxxxxxxxx"
            deep_lp = process_runner._win_long_path(deep)
            os.makedirs(deep_lp, exist_ok=True)
            ro_file = f"{deep_lp}\\readonly.txt"
            with open(ro_file, "w", encoding="utf-8") as fh:
                fh.write("data")
            os.chmod(ro_file, stat.S_IREAD)
            junc = d_pin.path / "link_out"
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc), str(target_outside)],
                check=True,
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            assert len(ro_file) > 260
            # require_empty=True refuses non-empty dir
            assert not process_runner.remove_owned_tree(
                parent,
                d_pin.path,
                parent_identity=p_pin.identity,
                expected_identity=d_pin.identity,
                pin=d_pin,
                parent_pin=p_pin,
                require_empty=True,
            )
            assert process_runner.remove_owned_tree(
                parent,
                d_pin.path,
                parent_identity=p_pin.identity,
                expected_identity=d_pin.identity,
                pin=d_pin,
                parent_pin=p_pin,
            )
            assert not d_pin.path.exists() and target_marker.read_text("utf-8") == "safe"

        # 3. Multi-hardlink read-only file MUST be refused without clearing readonly or tampering.
        outside_hl = tmp_path / "hardlink_outside.txt"
        outside_hl.write_text("shared", encoding="utf-8")
        with process_runner.create_private_dir(parent, "hl_tree") as d_pin:
            inner_hl = d_pin.path / "linked.txt"
            os.link(outside_hl, inner_hl)
            os.chmod(inner_hl, stat.S_IREAD)
            tampered: list[bool] = []
            assert not process_runner.remove_owned_tree(
                parent,
                d_pin.path,
                parent_identity=p_pin.identity,
                expected_identity=d_pin.identity,
                pin=d_pin,
                parent_pin=p_pin,
                on_tampering=lambda: tampered.append(True),
            )
            assert tampered == []
            assert (os.lstat(outside_hl).st_mode & stat.S_IWRITE) == 0
            os.chmod(outside_hl, stat.S_IWRITE | stat.S_IREAD)
            assert process_runner.remove_owned_tree(
                parent,
                d_pin.path,
                parent_identity=p_pin.identity,
                expected_identity=d_pin.identity,
                pin=d_pin,
                parent_pin=p_pin,
            )

        # 4. Final empty-dir del_h handoff sharing violation (32) -> immediate stop, ZERO retries!
        with process_runner.create_private_dir(parent, "handoff_32") as d_pin:
            real_api = process_runner._win_fs_api()
            del_opens: list[int] = []

            class _FailDelH:
                def __getattr__(self, name: str) -> Any:
                    return getattr(real_api, name)

                def CreateFileW(self, lp: str, access: int, *rest: Any) -> Any:
                    if access == process_runner._WIN_DELETE_ACCESS:
                        del_opens.append(access)
                        return c.c_void_p(-1).value
                    return real_api.CreateFileW(lp, access, *rest)

                def last_error(self) -> int:
                    return 32 if del_opens else real_api.last_error()

            tampered_h: list[bool] = []
            with monkeypatch.context() as mp:
                mp.setattr(process_runner, "_win_fs_api", lambda: _FailDelH())
                assert not process_runner.remove_owned_tree(
                    parent,
                    d_pin.path,
                    parent_identity=p_pin.identity,
                    expected_identity=d_pin.identity,
                    pin=d_pin,
                    parent_pin=p_pin,
                    attempts=3,
                    on_tampering=lambda: tampered_h.append(True),
                )
            assert len(del_opens) == 1 and tampered_h == [] and d_pin.path.is_dir()
            d_pin.path.rmdir()

        # 5. No-pin initial open sharing violation (32) counts retry and succeeds on next pass.
        no_pin_dir = parent / "nopin_retry"
        no_pin_dir.mkdir()
        np_st = os.lstat(no_pin_dir)
        np_id = (np_st.st_dev, np_st.st_ino)
        real_api = process_runner._win_fs_api()
        np_opens = [0]

        class _TransientOpen:
            def __getattr__(self, name: str) -> Any:
                return getattr(real_api, name)

            def CreateFileW(self, lp: str, access: int, *rest: Any) -> Any:
                if lp.endswith("\\nopin_retry") and access == process_runner._WIN_PIN_ACCESS:
                    np_opens[0] += 1
                    if np_opens[0] == 1:
                        return c.c_void_p(-1).value
                return real_api.CreateFileW(lp, access, *rest)

            def last_error(self) -> int:
                return 32 if np_opens[0] == 1 else real_api.last_error()

        with monkeypatch.context() as mp:
            mp.setattr(process_runner, "_win_fs_api", lambda: _TransientOpen())
            mp.setattr(process_runner, "sleep", lambda _s: None)
            assert process_runner.remove_owned_tree(
                parent,
                no_pin_dir,
                parent_identity=p_pin.identity,
                expected_identity=np_id,
                pin=None,
                parent_pin=p_pin,
                attempts=3,
            )
        assert np_opens[0] == 2 and not no_pin_dir.exists()


@pytest.mark.skipif(os.name == "nt", reason="Live POSIX O_PATH/fchmod/dir_fd tree tests")
def test_posix_live_deep_locked_tree_hardlink_and_sticky_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "px_parent"
    parent.mkdir(mode=0o700)
    with process_runner.pin_existing_dir(parent) as p_pin:
        # 3+ level nested 0o000 / 0o400 / 0o555 dirs + multi-hardlink readonly file untouched
        outside_hl = tmp_path / "px_hl.txt"
        outside_hl.write_text("hl", encoding="utf-8")
        os.chmod(outside_hl, 0o444)
        with process_runner.create_private_dir(parent, "locked_tree") as d_pin:
            l1 = d_pin.path / "l1"
            l2 = l1 / "l2"
            l3 = l2 / "l3"
            l4 = l3 / "l4"
            l4.mkdir(parents=True)
            os.link(outside_hl, l4 / "shared.txt")
            os.chmod(l4, 0o000)
            os.chmod(l3, 0o000)
            os.chmod(l2, 0o400)
            os.chmod(l1, 0o555)
            # Exhausting max_unlock_passes=1 stops cleanly without deleting
            # (l1/l2 unlock in-place on pass 1, l3 triggers retry 1, l4 exhausts pass limit)
            assert not process_runner.remove_owned_tree(
                parent,
                d_pin.path,
                parent_identity=p_pin.identity,
                expected_identity=d_pin.identity,
                pin=d_pin,
                parent_pin=p_pin,
                max_unlock_passes=1,
            )
            assert d_pin.path.exists()
            assert process_runner.remove_owned_tree(
                parent,
                d_pin.path,
                parent_identity=p_pin.identity,
                expected_identity=d_pin.identity,
                pin=d_pin,
                parent_pin=p_pin,
            )
            assert not d_pin.path.exists()
            # Hardlink file mode MUST NOT have been modified
            assert stat.S_IMODE(os.lstat(outside_hl).st_mode) == 0o444


def test_posix_tree_removal_guards_synthetic_cross_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise POSIX trusted-parent, inode reuse, EBUSY pin.fd, O_PATH, and post-rmdir checks."""
    euid = 1000
    # 1. Trusted parent guard: non-root foreign UID sticky parent rejected; root sticky allowed.
    monkeypatch.setattr(process_runner, "os", SimpleNamespace(geteuid=lambda: euid))
    owned_p = SimpleNamespace(st_uid=1000, st_mode=stat.S_IFDIR | 0o700)
    gw_p = SimpleNamespace(st_uid=1000, st_mode=stat.S_IFDIR | 0o775)
    root_sticky = SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o1777)
    foreign_sticky = SimpleNamespace(st_uid=2000, st_mode=stat.S_IFDIR | 0o1777)
    owned_c = SimpleNamespace(st_uid=1000, st_mode=stat.S_IFDIR | 0o700)
    foreign_c = SimpleNamespace(st_uid=2000, st_mode=stat.S_IFDIR | 0o700)
    assert process_runner._posix_parent_trusted(owned_p, owned_c) is True
    assert process_runner._posix_parent_trusted(gw_p, owned_c) is False
    assert process_runner._posix_parent_trusted(root_sticky, owned_c) is True
    assert process_runner._posix_parent_trusted(root_sticky, foreign_c) is False
    assert process_runner._posix_parent_trusted(foreign_sticky, owned_c) is False
    monkeypatch.undo()

    # 2. Synthetic POSIX state machine covering:
    #    (a) unlinked pin (st_nlink==0) + same numeric inode reuse -> tampering + False
    #    (b) rmdir EBUSY retry keeping pin.fd open -> succeeds on retry
    #    (c) post-rmdir new entry observed -> tampering + False
    #    (d) missing O_PATH -> never falls back to by-name chmod
    #    (e) parent renamed -> False
    #    (f) O_PATH unlock + nested dir/file/symlink deletion + max_unlock_passes exhaustion
    parent = PurePosixPath("/fake/parent")
    child = parent / "child"
    p_id = (1, 10)
    c_id = (1, 20)

    def run_scenario(mode: str, *, max_unlocks: int = 4) -> tuple[bool, list[str]]:
        events: list[str] = []
        rmdir_calls = [0]
        unlinked_pin = mode == "inode_reuse"
        parent_renamed = mode == "parent_renamed"
        post_tamper = mode == "post_rmdir_tamper"
        need_opath = mode == "no_opath"
        deep_unlock = mode in {"opath_deep", "unlock_exhaust"}
        locked_mode = [0o000]
        root_mode = [0o500 if deep_unlock else 0o700]
        chmod_calls: list[Any] = []
        unlinked_files: list[str] = []

        def fake_stat_obj(dev: int, ino: int, st_mode: int, nlink: int = 2, uid: int = 1000) -> Any:
            return SimpleNamespace(
                st_dev=dev, st_ino=ino, st_mode=st_mode, st_nlink=nlink, st_uid=uid
            )

        def fake_lstat(p: str) -> Any:
            if p == str(parent):
                return fake_stat_obj(1, 999 if parent_renamed else 10, stat.S_IFDIR | 0o700)
            raise FileNotFoundError(p)

        def fake_fstat(fd: int) -> Any:
            if fd == 100:
                return fake_stat_obj(1, 10, stat.S_IFDIR | 0o700)
            if fd == 200:
                return fake_stat_obj(
                    1, 20, stat.S_IFDIR | root_mode[0], nlink=0 if unlinked_pin else 2
                )
            if fd == 300:
                return fake_stat_obj(1, 30, stat.S_IFDIR | locked_mode[0])
            if fd == 400:
                return fake_stat_obj(1, 40, stat.S_IFDIR | locked2_mode[0])
            raise OSError("bad fd")

        locked2_mode = [0o000]

        def fake_stat(name: str, *, dir_fd: int | None = None, follow_symlinks: bool = True) -> Any:
            if name == "/proc/self/fd/301":
                return fake_stat_obj(1, 30, stat.S_IFDIR | locked_mode[0])
            if name == "/proc/self/fd/401":
                return fake_stat_obj(1, 40, stat.S_IFDIR | locked2_mode[0])
            if dir_fd == 100 and name == "child":
                if rmdir_calls[0] >= 1 and mode in {"ebusy_retry", "opath_deep"}:
                    if mode == "opath_deep" or rmdir_calls[0] >= 2:
                        raise FileNotFoundError(name)
                if rmdir_calls[0] >= 1 and post_tamper:
                    return fake_stat_obj(1, 777, stat.S_IFDIR | 0o700)
                return fake_stat_obj(1, 20, stat.S_IFDIR | root_mode[0])
            if dir_fd == 200 and name == "locked":
                return fake_stat_obj(1, 30, stat.S_IFDIR | locked_mode[0])
            if dir_fd == 200 and name == "sym":
                return fake_stat_obj(1, 31, stat.S_IFLNK | 0o777)
            if dir_fd == 300 and name == "locked2":
                return fake_stat_obj(1, 40, stat.S_IFDIR | locked2_mode[0])
            if dir_fd == 400 and name == "leaf.txt":
                return fake_stat_obj(1, 32, stat.S_IFREG | 0o444)
            raise FileNotFoundError(name)

        def fake_open(p: str, flags: int, dir_fd: int | None = None) -> int:
            if dir_fd == 200 and p == "locked":
                if flags & 0x200000:
                    return 301
                if locked_mode[0] == 0o000:
                    raise PermissionError("locked")
                return 300
            if dir_fd == 300 and p == "locked2":
                if flags & 0x200000:
                    return 401
                if locked2_mode[0] == 0o000:
                    raise PermissionError("locked2")
                return 400
            return 100

        def fake_listdir(fd: int) -> list[str]:
            if fd == 200:
                if need_opath:
                    return ["locked"]
                if deep_unlock:
                    return ["locked", "sym"] if "locked" not in unlinked_files else []
            if fd == 300:
                return ["locked2"] if "locked2" not in unlinked_files else []
            if fd == 400:
                return ["leaf.txt"] if "leaf.txt" not in unlinked_files else []
            return []

        def fake_rmdir(name: str, *, dir_fd: int = -1) -> None:
            if dir_fd == 300 and name == "locked2":
                unlinked_files.append("locked2")
                return
            if dir_fd == 200 and name == "locked":
                unlinked_files.append("locked")
                return
            rmdir_calls[0] += 1
            events.append(f"rmdir:{rmdir_calls[0]}:pin_closed={c_pin.is_closed}")
            if mode == "ebusy_retry" and rmdir_calls[0] == 1:
                raise OSError(errno.EBUSY, "busy")

        def fake_unlink(name: str, *, dir_fd: int = -1) -> None:
            unlinked_files.append(name)

        def fake_chmod(p: str, m: int) -> None:
            chmod_calls.append((p, m))
            if p == "/proc/self/fd/301":
                locked_mode[0] = m
            elif p == "/proc/self/fd/401":
                locked2_mode[0] = m

        def fake_fchmod(fd: int, m: int) -> None:
            if fd == 200:
                root_mode[0] = m
            elif fd == 300:
                locked_mode[0] = m
            elif fd == 400:
                locked2_mode[0] = m

        ns_kw: dict[str, Any] = dict(
            name="posix",
            O_RDONLY=0,
            O_DIRECTORY=0,
            O_NOFOLLOW=0,
            O_CLOEXEC=0,
            fspath=str,
            path=SimpleNamespace(
                split=lambda p: p.rsplit("/", 1) if "/" in p else ("", p),
                normcase=lambda p: p,
            ),
            lstat=fake_lstat,
            fstat=fake_fstat,
            stat=fake_stat,
            open=fake_open,
            close=lambda _fd: None,
            listdir=fake_listdir,
            rmdir=fake_rmdir,
            unlink=fake_unlink,
            chmod=fake_chmod,
            fchmod=fake_fchmod,
            geteuid=lambda: 1000,
        )
        if deep_unlock:
            ns_kw["O_PATH"] = 0x200000
        fake_os = SimpleNamespace(**ns_kw)
        p_pin = process_runner.PinnedDir(parent, p_id, fd=100)  # type: ignore[arg-type]
        c_pin = process_runner.PinnedDir(child, c_id, fd=200)  # type: ignore[arg-type]
        with monkeypatch.context() as mp:
            mp.setattr(process_runner, "os", fake_os)
            mp.setattr(process_runner, "sleep", lambda _s: None)
            ok = process_runner.remove_owned_tree(
                parent,  # type: ignore[arg-type]
                child,  # type: ignore[arg-type]
                parent_identity=p_id,
                expected_identity=c_id,
                pin=c_pin,
                parent_pin=p_pin,
                attempts=3,
                max_unlock_passes=max_unlocks,
                on_tampering=lambda: events.append("tampering"),
            )
            if need_opath:
                assert chmod_calls == []
        return ok, events

    ok, ev = run_scenario("inode_reuse")
    assert not ok and "tampering" in ev
    ok, ev = run_scenario("ebusy_retry")
    assert ok and "rmdir:1:pin_closed=False" in ev and "rmdir:2:pin_closed=False" in ev
    ok, ev = run_scenario("post_rmdir_tamper")
    assert not ok and "tampering" in ev
    ok, ev = run_scenario("no_opath")
    assert not ok and "tampering" not in ev
    ok, ev = run_scenario("parent_renamed")
    assert not ok and "tampering" not in ev
    ok, ev = run_scenario("opath_deep", max_unlocks=4)
    assert ok and "tampering" not in ev
    ok, ev = run_scenario("unlock_exhaust", max_unlocks=1)
    assert not ok and "tampering" not in ev

    # 3. Synthetic POSIX create_private_dir and pin_existing_dir coverage across OSes
    created_dirs: dict[str, int] = {}

    def px_stat_obj(ino: int, mode: int = stat.S_IFDIR | 0o700, uid: int = 1000) -> Any:
        return SimpleNamespace(st_dev=1, st_ino=ino, st_mode=mode, st_nlink=2, st_uid=uid)

    fake_px_os = SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        O_DIRECTORY=0,
        O_NOFOLLOW=0,
        O_CLOEXEC=0,
        fspath=str,
        lstat=lambda p: px_stat_obj(10 if p == "/fake/parent" else 20),
        open=lambda p, _fl, dir_fd=None: 100 if dir_fd is None and p == "/fake/parent" else 200,
        fstat=lambda fd: px_stat_obj(10 if fd == 100 else 20),
        stat=lambda _n, dir_fd=None, follow_symlinks=True: px_stat_obj(20),
        mkdir=lambda name, _m, dir_fd=None: (
            (_ for _ in ()).throw(FileExistsError(name))
            if name in created_dirs
            else created_dirs.setdefault(name, 20)
        ),
        listdir=lambda _fd: [],
        close=lambda _fd: None,
        geteuid=lambda: 1000,
    )
    with monkeypatch.context() as mp:
        mp.setattr(process_runner, "os", fake_px_os)
        p_new = process_runner.create_private_dir(
            PurePosixPath("/fake/parent"),  # type: ignore[arg-type]
            "priv",
            random_suffix=False,
        )
        assert p_new.identity == (1, 20) and p_new.fd == 200
        p_new.close()
        with pytest.raises(FileExistsError):
            process_runner.create_private_dir(
                PurePosixPath("/fake/parent"),  # type: ignore[arg-type]
                "priv",
                random_suffix=False,
            )
        p_ex = process_runner.pin_existing_dir(PurePosixPath("/fake/parent/priv"))  # type: ignore[arg-type]
        assert p_ex.identity == (1, 20)
        p_ex.close()


def test_run_child_posix_and_run_execution_fail_closed_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify POSIX group-empty check, post-Popen errors, unknown retention, and error isolation."""
    # 1. Leader exited (poll=0) but descendant stays alive in pgid -> cleanup="unknown"
    killed: list[int] = []

    class _FakeProc:
        def __init__(self, *, comm_exc: BaseException | None = None) -> None:
            self.pid = 4321
            self.returncode: int | None = 0 if comm_exc is None else None
            self._comm_exc = comm_exc

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            if self._comm_exc is not None:
                raise self._comm_exc
            return ("ok", "")

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            if self.returncode is None:
                raise subprocess.TimeoutExpired([], timeout or 0.01)
            return self.returncode

        def kill(self) -> None:
            killed.append(self.pid)

    with monkeypatch.context() as mp:
        mp.setattr(process_runner, "_POSIX_CLEANUP_TIMEOUT", 0.01)
        mp.setattr(process_runner.subprocess, "Popen", lambda *_a, **_k: _FakeProc())
        mp.setattr(process_runner, "_kill_tree", lambda p: killed.append(p.pid))
        mp.setattr(process_runner, "os", SimpleNamespace(killpg=lambda _g, _s: None))
        out = process_runner._run_child_posix(("echo", "hi"), tmp_path, {}, 2)
        assert out.cleanup == "unknown"

    # 2. Post-Popen OSError MUST NEVER return "not_started"
    with monkeypatch.context() as mp:
        mp.setattr(process_runner, "_POSIX_CLEANUP_TIMEOUT", 0.01)
        mp.setattr(
            process_runner.subprocess,
            "Popen",
            lambda *_a, **_k: _FakeProc(comm_exc=OSError("pipe broken")),
        )
        mp.setattr(process_runner, "_kill_tree", lambda p: killed.append(p.pid))
        mp.setattr(process_runner, "os", SimpleNamespace(killpg=lambda _g, _s: None))
        out2 = process_runner._run_child_posix(("echo", "hi"), tmp_path, {}, 2)
        assert out2.exec_error and out2.cleanup == "unknown"

    # 3. run_execution preserves tdir when cleanup=="unknown" or _run_child raises RuntimeError
    root = tmp_path / "temp_root"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("TMPDIR", str(root))
    with monkeypatch.context() as mp:
        mp.setattr(
            process_runner,
            "_run_child",
            lambda *_a, **_k: process_runner._ChildOutcome(0, False, False, "", "", "unknown"),
        )
        res = _run(check((sys.executable, "-c", "pass")), tmp_path, run_dir=tmp_path / "logs/u1")
        assert res.reason_code == "RUNNER_CLEANUP_UNCONFIRMED"
        left = [p for p in root.iterdir() if p.name.startswith("aiflow-check-")]
        assert len(left) == 1
        left[0].rmdir()

    with monkeypatch.context() as mp:
        mp.setattr(
            process_runner,
            "_run_child",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        with pytest.raises(RuntimeError, match="boom"):
            _run(check((sys.executable, "-c", "pass")), tmp_path, run_dir=tmp_path / "logs/u2")
        left2 = [p for p in root.iterdir() if p.name.startswith("aiflow-check-")]
        assert len(left2) == 1
        left2[0].rmdir()

    # 4. Cleanup RuntimeError / RecursionError NEVER masks child ProcessResult
    for exc in (RuntimeError("cleanup boom"), RecursionError("deep")):
        with monkeypatch.context() as mp:
            mp.setattr(
                process_runner,
                "remove_owned_tree",
                lambda *_a, e=exc, **_k: (_ for _ in ()).throw(e),
            )
            res = _run(
                check((sys.executable, "-c", "print('still-ok')")),
                tmp_path,
                run_dir=tmp_path / f"logs/iso-{type(exc).__name__}",
            )
            assert res.conclusion == "passed" and res.returncode == 0
    for stale in list(root.iterdir()):
        if stale.name.startswith("aiflow-check-"):
            stale.rmdir()


def test_windows_synthetic_create_pin_and_remove_tree_cross_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise Windows create_private_dir, pin_existing_dir, and remove_owned_tree on all OSes."""
    real_dir = tmp_path / "win_syn"
    real_dir.mkdir(mode=0o700)
    child = real_dir / "target"
    sub = child / "sub"
    sub.mkdir(parents=True)
    f1 = sub / "f.txt"
    f1.write_text("hi", encoding="utf-8")
    p_st, c_st, s_st, f_st = (
        os.lstat(real_dir),
        os.lstat(child),
        os.lstat(sub),
        os.lstat(f1),
    )
    p_id = (int(p_st.st_dev), int(p_st.st_ino))
    c_id = (int(c_st.st_dev), int(c_st.st_ino))
    s_id = (int(s_st.st_dev), int(s_st.st_ino))
    f_id = (int(f_st.st_dev), int(f_st.st_ino))
    # Map handle -> (path_str, identity, attrs, links)
    handles: dict[int, tuple[str, tuple[int, int], int, int]] = {}
    next_h = [100]
    deleted: set[str] = set()
    state: dict[str, Any] = {
        "last_err": 0,
        "fail_del_mismatch": False,
        "fail_del_open": False,
        "fail_del_dispose": False,
        "recreate_on_del_open": False,
        "post_tamper": False,
        "create_exists": False,
        "sub_share_once": True,
        "clear_ro_calls": 0,
    }

    def _norm(lp: str) -> str:
        return process_runner._strip_win_prefix(lp).replace("/", "\\").lower()

    path_meta = {
        _norm(str(real_dir)): (p_id, process_runner._WIN_ATTR_DIRECTORY, 1),
        _norm(str(child)): (c_id, process_runner._WIN_ATTR_DIRECTORY, 1),
        _norm(str(sub)): (
            s_id,
            process_runner._WIN_ATTR_DIRECTORY | process_runner._WIN_ATTR_READONLY,
            1,
        ),
        _norm(str(f1)): (f_id, process_runner._WIN_ATTR_READONLY, 1),
    }

    class _SynWinApi:
        def last_error(self) -> int:
            return int(state["last_err"])

        def wstring_at(self, _p: int) -> str:
            return "S-1-5-21-1000"

        def LocalFree(self, _p: Any) -> int:
            return 0

        def CloseHandle(self, h: int) -> int:
            handles.pop(h, None)
            return 1

        def CreateDirectoryW(self, lp: str, _sa: Any) -> int:
            if state["create_exists"]:
                state["last_err"] = process_runner._WIN_ALREADY_EXISTS
                return 0
            p = Path(process_runner._strip_win_prefix(lp))
            p.mkdir()
            st = os.lstat(p)
            path_meta[_norm(lp)] = (
                (int(st.st_dev), int(st.st_ino)),
                process_runner._WIN_ATTR_DIRECTORY,
                1,
            )
            return 1

        def CreateFileW(self, lp: str, access: int, *_rest: Any) -> int:
            k = _norm(lp)
            if k in deleted or k not in path_meta:
                state["last_err"] = 2
                return c.c_void_p(-1).value
            if (
                k == _norm(str(sub))
                and access == process_runner._WIN_PIN_ACCESS
                and state["sub_share_once"]
            ):
                state["sub_share_once"] = False
                state["last_err"] = 32
                return c.c_void_p(-1).value
            if (
                state["fail_del_open"]
                and access == process_runner._WIN_DELETE_ACCESS
                and k == _norm(str(child))
            ):
                state["last_err"] = 32
                return c.c_void_p(-1).value
            h = next_h[0]
            next_h[0] += 1
            ident, attrs, links = path_meta[k]
            if (
                state["recreate_on_del_open"]
                and access == process_runner._WIN_DELETE_ACCESS
                and k == _norm(str(child))
            ):
                (child / "sneaky.txt").write_text("x", encoding="utf-8")
            if (
                state["fail_del_mismatch"]
                and access == process_runner._WIN_DELETE_ACCESS
                and k == _norm(str(child))
            ):
                ident = (999, 999)
            handles[h] = (lp, ident, attrs, links)
            return h

        def GetFileInformationByHandle(self, h: int, buf_p: Any) -> int:
            if h not in handles:
                return 0
            _lp, ident, attrs, links = handles[h]
            bhfi: Any = buf_p._obj
            bhfi.attrs = attrs
            bhfi.vol_sn = ident[0] & 0xFFFFFFFF
            bhfi.idx_hi = (ident[1] >> 32) & 0xFFFFFFFF
            bhfi.idx_lo = ident[1] & 0xFFFFFFFF
            bhfi.links = links
            return 1

        def GetFileInformationByHandleEx(self, h: int, _cls: int, buf_p: Any, _sz: int) -> int:
            if h not in handles:
                return 0
            _lp, ident, _attrs, _links = handles[h]
            fid: Any = buf_p._obj
            fid.vol_sn = ident[0]
            raw = ident[1].to_bytes(16, "little")
            for i, b in enumerate(raw):
                fid.file_id[i] = b
            return 1

        def SetFileInformationByHandle(self, h: int, cls: int, buf_p: Any, _sz: int) -> int:
            if h not in handles:
                return 0
            lp, ident, attrs, links = handles[h]
            if cls == process_runner._WIN_FILE_BASIC_INFO:
                state["clear_ro_calls"] += 1
                handles[h] = (lp, ident, int(buf_p._obj.attrs), links)
                return 1
            if cls == process_runner._WIN_FILE_DISPOSITION_INFO:
                if state["fail_del_dispose"] and _norm(lp) == _norm(str(child)):
                    state["last_err"] = 5
                    return 0
                p = Path(process_runner._strip_win_prefix(lp))
                if p.is_symlink() or p.is_file():
                    p.unlink()
                elif p.is_dir():
                    p.rmdir()
                deleted.add(_norm(lp))
                if state["post_tamper"] and _norm(lp) == _norm(str(child)):
                    p.mkdir()
                return 1
            return 0

        def ConvertStringSecurityDescriptorToSecurityDescriptorW(
            self, _sddl: str, _rev: int, sd_p: Any, _sz: Any
        ) -> int:
            sd_p._obj.value = 123
            return 1

    syn_api = _SynWinApi()
    real_is_nt = os.name == "nt"
    with monkeypatch.context() as mp:
        mp.setattr(process_runner, "_win_fs_api", lambda: syn_api)
        mp.setattr(process_runner, "_win_current_user_sid", lambda: "S-1-5-21-1000")
        mp.setattr(process_runner, "_verify_win_private_dacl", lambda *_a: True)
        mp.setattr(process_runner, "sleep", lambda _s: None)
        mp.setattr(process_runner, "os", _OsProxy(name="nt"))
        if not real_is_nt:
            mp.setattr(process_runner, "_win_long_path", lambda p: os.path.abspath(os.fspath(p)))
            mp.setattr(process_runner, "win_long_path", lambda p: os.path.abspath(os.fspath(p)))

        # 1. create_private_dir (fixed & random) and pin_existing_dir
        new_pin = process_runner.create_private_dir(real_dir, "priv-", random_suffix=True)
        assert new_pin.path.parent == real_dir and new_pin.handle is not None
        new_pin.close()
        new_pin.path.rmdir()
        state["create_exists"] = True
        with pytest.raises(FileExistsError):
            process_runner.create_private_dir(real_dir, "dup", random_suffix=False)
        state["create_exists"] = False

        ex_pin = process_runner.pin_existing_dir(real_dir)
        assert ex_pin.identity == p_id

        # 2. remove_owned_tree with transient sub-dir sharing violation -> retry -> full delete!
        ok = process_runner.remove_owned_tree(
            real_dir,
            child,
            parent_identity=p_id,
            expected_identity=c_id,
            pin=None,
            parent_pin=ex_pin,
            attempts=3,
        )
        assert ok and not child.exists()
        # Already absent returns True when pin=None
        assert process_runner.remove_owned_tree(
            real_dir,
            child,
            parent_identity=p_id,
            expected_identity=c_id,
            pin=None,
            parent_pin=ex_pin,
        )

        # 3. del_h handoff identity mismatch triggers on_tampering & stops immediately
        child.mkdir()
        st2 = os.lstat(child)
        c2_id = (int(st2.st_dev), int(st2.st_ino))
        deleted.discard(_norm(str(child)))
        path_meta[_norm(str(child))] = (c2_id, process_runner._WIN_ATTR_DIRECTORY, 1)
        state["fail_del_mismatch"] = True
        tamp: list[bool] = []
        c2_pin = process_runner.pin_existing_dir(child)
        assert not process_runner.remove_owned_tree(
            real_dir,
            child,
            parent_identity=p_id,
            expected_identity=c2_id,
            pin=c2_pin,
            parent_pin=ex_pin,
            on_tampering=lambda: tamp.append(True),
        )
        assert tamp == [True] and child.is_dir()

        # 4. Post-delete reappearance triggers on_tampering & returns False
        state["fail_del_mismatch"] = False
        state["post_tamper"] = True
        tamp.clear()
        c3_pin = process_runner.pin_existing_dir(child)
        assert not process_runner.remove_owned_tree(
            real_dir,
            child,
            parent_identity=p_id,
            expected_identity=c2_id,
            pin=c3_pin,
            parent_pin=ex_pin,
            on_tampering=lambda: tamp.append(True),
        )
        assert tamp == [True] and child.is_dir()
        state["post_tamper"] = False

        # 5. Cross-OS coverage of Windows branches skipped on Linux:
        #    reparse entry delete, readonly multi-hardlink abort, require_empty, del_h failures.
        def _refresh_child() -> tuple[int, int]:
            if not child.exists():
                child.mkdir()
            st_c = os.lstat(child)
            cid_now = (int(st_c.st_dev), int(st_c.st_ino))
            deleted.discard(_norm(str(child)))
            path_meta[_norm(str(child))] = (cid_now, process_runner._WIN_ATTR_DIRECTORY, 1)
            return cid_now

        # 5a. require_empty=True rejects non-empty dir
        cid_now = _refresh_child()
        f_ne = child / "ne.txt"
        f_ne.write_text("x", encoding="utf-8")
        st_ne = os.lstat(f_ne)
        path_meta[_norm(str(f_ne))] = ((int(st_ne.st_dev), int(st_ne.st_ino)), 0, 1)
        ne_pin = process_runner.pin_existing_dir(child)
        assert not process_runner.remove_owned_tree(
            real_dir,
            child,
            parent_identity=p_id,
            expected_identity=cid_now,
            pin=ne_pin,
            parent_pin=ex_pin,
            require_empty=True,
        )
        ne_pin.close()
        assert f_ne.exists()
        f_ne.unlink()

        # 5b. Readonly multi-hardlink file (links=2) aborts without clearing readonly bit
        f_hl = child / "hl.txt"
        f_hl.write_text("hl", encoding="utf-8")
        st_hl = os.lstat(f_hl)
        path_meta[_norm(str(f_hl))] = (
            (int(st_hl.st_dev), int(st_hl.st_ino)),
            process_runner._WIN_ATTR_READONLY,
            2,
        )
        ro_before = state["clear_ro_calls"]
        hl_pin = process_runner.pin_existing_dir(child)
        assert not process_runner.remove_owned_tree(
            real_dir,
            child,
            parent_identity=p_id,
            expected_identity=cid_now,
            pin=hl_pin,
            parent_pin=ex_pin,
        )
        hl_pin.close()
        assert state["clear_ro_calls"] == ro_before and f_hl.exists()
        f_hl.unlink()

        # 5c. Reparse entry deleted directly via _win_delete_object(kind="reparse")
        rp = child / "rp_entry"
        rp.write_text("rp", encoding="utf-8")
        st_rp = os.lstat(rp)
        path_meta[_norm(str(rp))] = (
            (int(st_rp.st_dev), int(st_rp.st_ino)),
            process_runner._WIN_ATTR_REPARSE_POINT,
            1,
        )
        orig_is_rp = process_runner._is_reparse_or_link
        with monkeypatch.context() as mp_rp:
            mp_rp.setattr(
                process_runner,
                "_is_reparse_or_link",
                lambda st_obj: (
                    True
                    if (int(st_obj.st_dev), int(st_obj.st_ino))
                    == (int(st_rp.st_dev), int(st_rp.st_ino))
                    else orig_is_rp(st_obj)
                ),
            )
            rp_pin = process_runner.pin_existing_dir(child)
            assert process_runner.remove_owned_tree(
                real_dir,
                child,
                parent_identity=p_id,
                expected_identity=cid_now,
                pin=rp_pin,
                parent_pin=ex_pin,
            )
            assert not child.exists()

        # 5d. del_h CreateFileW sharing error -> immediate stop without retry
        cid_now = _refresh_child()
        state["fail_del_open"] = True
        d1_pin = process_runner.pin_existing_dir(child)
        assert not process_runner.remove_owned_tree(
            real_dir,
            child,
            parent_identity=p_id,
            expected_identity=cid_now,
            pin=d1_pin,
            parent_pin=ex_pin,
            attempts=3,
        )
        state["fail_del_open"] = False
        assert d1_pin.is_closed and child.is_dir()

        # 5e. del_h observes newly created entry in scandir -> abort without dispose
        state["recreate_on_del_open"] = True
        d2_pin = process_runner.pin_existing_dir(child)
        assert not process_runner.remove_owned_tree(
            real_dir,
            child,
            parent_identity=p_id,
            expected_identity=cid_now,
            pin=d2_pin,
            parent_pin=ex_pin,
        )
        state["recreate_on_del_open"] = False
        assert (child / "sneaky.txt").exists()
        (child / "sneaky.txt").unlink()

        # 5f. del_h FileDispositionInfo fails (OSError) -> returns False & closes handle
        state["fail_del_dispose"] = True
        d3_pin = process_runner.pin_existing_dir(child)
        assert not process_runner.remove_owned_tree(
            real_dir,
            child,
            parent_identity=p_id,
            expected_identity=cid_now,
            pin=d3_pin,
            parent_pin=ex_pin,
        )
        state["fail_del_dispose"] = False
        assert child.is_dir()

        # 5g. Final clean delete with require_empty=True succeeds and leaves zero leaked handles
        d4_pin = process_runner.pin_existing_dir(child)
        assert process_runner.remove_owned_tree(
            real_dir,
            child,
            parent_identity=p_id,
            expected_identity=cid_now,
            pin=d4_pin,
            parent_pin=ex_pin,
            require_empty=True,
        )
        assert not child.exists()
        ex_pin.close()
        assert handles == {}


def test_remove_owned_tree_invalid_inputs_and_posix_extra_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover invalid identity tuples, closed pins, no-pin POSIX flow, and require_empty."""
    assert not process_runner.remove_owned_tree(
        tmp_path,
        tmp_path / "x",
        parent_identity=(1,),
        expected_identity=(1, 2),  # type: ignore[arg-type]
    )
    assert not process_runner.remove_owned_tree(
        tmp_path, tmp_path / "a" / "b", parent_identity=(1, 1), expected_identity=(1, 2)
    )
    assert (
        process_runner.verify_owned_child_dir(
            tmp_path,
            tmp_path / "x",
            parent_identity=(1,),
            expected_identity=(1, 2),  # type: ignore[arg-type]
        )
        is None
    )
    assert not process_runner.verify_owned_child_absent(
        tmp_path,
        tmp_path / "x",
        parent_identity=(1,),  # type: ignore[arg-type]
    )

    # Synthetic POSIX: no-pin absent, no-pin require_empty non-empty, no-pin O_PATH root unlock
    parent = PurePosixPath("/p")
    child = parent / "c"
    root_mode = [0o000]
    entries_c = [["item"]]

    def mk_st(ino: int, m: int = stat.S_IFDIR | 0o700) -> Any:
        return SimpleNamespace(st_dev=1, st_ino=ino, st_mode=m, st_nlink=2, st_uid=1000)

    fake_os = SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        O_DIRECTORY=0,
        O_NOFOLLOW=0,
        O_CLOEXEC=0,
        O_PATH=0x200000,
        fspath=str,
        path=SimpleNamespace(
            split=lambda p: p.rsplit("/", 1) if "/" in p else ("", p), normcase=lambda p: p
        ),
        lstat=lambda p: mk_st(10) if p == "/p" else (_ for _ in ()).throw(FileNotFoundError(p)),
        fstat=lambda fd: mk_st(10) if fd == 10 else mk_st(20, stat.S_IFDIR | root_mode[0]),
        stat=lambda n, dir_fd=None, follow_symlinks=True: (
            mk_st(20, stat.S_IFDIR | root_mode[0])
            if (dir_fd == 10 and n == "c") or n == "/proc/self/fd/21"
            else (_ for _ in ()).throw(FileNotFoundError(n))
        ),
        open=lambda p, fl, dir_fd=None: (
            10
            if dir_fd is None
            else (
                21
                if (fl & 0x200000)
                else (
                    (_ for _ in ()).throw(PermissionError("locked"))
                    if root_mode[0] == 0o000
                    else 20
                )
            )
        ),
        close=lambda _fd: None,
        listdir=lambda _fd: list(entries_c[0]),
        chmod=lambda p, m: root_mode.__setitem__(0, m) if p == "/proc/self/fd/21" else None,
        fchmod=lambda _fd, _m: None,
        rmdir=lambda *_a, **_k: None,
        unlink=lambda *_a, **_k: None,
        geteuid=lambda: 1000,
    )
    with monkeypatch.context() as mp:
        mp.setattr(process_runner, "os", fake_os)
        mp.setattr(process_runner, "sleep", lambda _s: None)
        # require_empty=True with non-empty dir after O_PATH unlock -> False
        assert not process_runner.remove_owned_tree(
            parent,  # type: ignore[arg-type]
            child,  # type: ignore[arg-type]
            parent_identity=(1, 10),
            expected_identity=(1, 20),
            pin=None,
            parent_pin=None,
            require_empty=True,
        )
        assert root_mode[0] == 0o700
        # Closed parent_pin -> False
        closed_p = process_runner.PinnedDir(parent, (1, 10), fd=10)  # type: ignore[arg-type]
        closed_p.close()
        assert closed_p.fd == -1 and closed_p.handle is None
        assert not process_runner.remove_owned_tree(
            parent,  # type: ignore[arg-type]
            child,  # type: ignore[arg-type]
            parent_identity=(1, 10),
            expected_identity=(1, 20),
            parent_pin=closed_p,
        )


def test_cross_platform_edge_branches_for_high_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover remaining POSIX/Windows error, retry, timeout, and verification edge branches."""
    # 1. Lexical direct-child edge inputs & POSIX _win_long_path/_canon_path
    assert process_runner._is_direct_child_lexical(Path("/a"), Path("/a/")) is None
    assert process_runner._is_direct_child_lexical(Path("/a"), Path("/a/..")) is None
    assert process_runner._is_direct_child_lexical(Path("/a"), Path("/a/b/../c")) is None
    assert process_runner._is_direct_child_lexical(Path("/a"), Path("/a")) is None
    with monkeypatch.context() as mp:
        mp.setattr(
            process_runner,
            "os",
            SimpleNamespace(name="posix", fspath=os.fspath, path=os.path),
        )
        assert process_runner._win_long_path(tmp_path) == os.path.abspath(str(tmp_path))
        assert process_runner._canon_path(tmp_path) == str(tmp_path.resolve(strict=True))

    # 2. _confirm_posix_group_empty & _run_child_posix: Popen OSError, timeout, ProcessLookupError
    with monkeypatch.context() as mp:
        mp.setattr(process_runner, "os", SimpleNamespace())
        assert (
            process_runner._confirm_posix_group_empty(
                SimpleNamespace(poll=lambda: 0), 1, timeout=0.01
            )
            is False
        )  # type: ignore[arg-type]

    class _OkProc:
        def __init__(self, *, mode: str = "ok") -> None:
            self.pid = 888
            self.returncode: int | None = 0 if mode == "ok" else -9
            self._mode = mode
            self._calls = 0

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            self._calls += 1
            if self._mode == "timeout" and self._calls == 1:
                raise subprocess.TimeoutExpired(["x"], timeout or 1)
            return ("out", "err")

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            pass

    with monkeypatch.context() as mp:
        mp.setattr(process_runner, "_POSIX_CLEANUP_TIMEOUT", 0.02)
        mp.setattr(
            process_runner.subprocess,
            "Popen",
            lambda *_a, **_k: (_ for _ in ()).throw(OSError("enoent")),
        )
        out_ns = process_runner._run_child_posix(("missing",), tmp_path, {}, 2)
        assert out_ns.cleanup == "not_started" and out_ns.exec_error

        mp.setattr(process_runner.subprocess, "Popen", lambda *_a, **_k: _OkProc(mode="timeout"))
        mp.setattr(process_runner, "_kill_tree", lambda _p: None)
        k_calls = [0]

        def fake_killpg(_g: int, _s: int) -> None:
            k_calls[0] += 1
            if k_calls[0] == 1:
                raise PermissionError("still dying")
            raise ProcessLookupError("gone")

        mp.setattr(process_runner, "os", SimpleNamespace(killpg=fake_killpg))
        out_to = process_runner._run_child_posix(("slow",), tmp_path, {}, 1)
        assert out_to.timed_out and out_to.cleanup == "confirmed"

        # Non-EPERM OSError in killpg -> False
        mp.setattr(
            process_runner,
            "os",
            SimpleNamespace(killpg=lambda _g, _s: (_ for _ in ()).throw(OSError("einval"))),
        )
        assert process_runner._confirm_posix_group_empty(_OkProc(), 888, timeout=0.01) is False  # type: ignore[arg-type]

    # 3. verify_owned_child_dir / verify_owned_child_absent / _pin_matches OSError branches
    with monkeypatch.context() as mp:
        mp.setattr(
            process_runner,
            "os",
            _OsProxy(lstat=lambda *_a: (_ for _ in ()).throw(OSError("io"))),
        )
        assert (
            process_runner.verify_owned_child_dir(
                tmp_path, tmp_path / "x", parent_identity=(1, 1), expected_identity=(1, 2)
            )
            is None
        )
        assert not process_runner.verify_owned_child_absent(
            tmp_path, tmp_path / "x", parent_identity=(1, 1)
        )
        assert not process_runner._win_lstat_matches_dir(str(tmp_path), (1, 1))
        assert not process_runner._verify_parent_path_matches_fd(str(tmp_path), 1, (1, 1))

    # 4. Synthetic POSIX no-pin flow (absent, untrusted parent, fchmod unlock, retries exhausted)
    parent = PurePosixPath("/px")
    child = parent / "c"

    def run_px_edge(case: str) -> bool:
        rmdir_n = [0]
        p_mode = [0o500 if case == "parent_unlock" else (0o777 if case == "untrusted" else 0o700)]
        c_exists = [case != "absent"]
        c_mode = [0o700]

        def mk_st(ino: int, m: int, nlink: int = 2, uid: int = 1000) -> Any:
            return SimpleNamespace(st_dev=1, st_ino=ino, st_mode=m, st_nlink=nlink, st_uid=uid)

        def f_stat(name: str, *, dir_fd: int | None = None, follow_symlinks: bool = True) -> Any:
            if dir_fd == 10 and name == "c":
                if not c_exists[0]:
                    raise FileNotFoundError(name)
                if case == "bad_cst":
                    return mk_st(99, stat.S_IFREG | 0o600)
                return mk_st(20, stat.S_IFDIR | c_mode[0])
            if dir_fd == 20 and name == "f":
                return mk_st(30, stat.S_IFREG | 0o600)
            raise FileNotFoundError(name)

        def f_rmdir(name: str, *, dir_fd: int = -1) -> None:
            rmdir_n[0] += 1
            if case == "parent_unlock" and p_mode[0] == 0o500:
                raise PermissionError("ro parent")
            if case == "busy_exhaust":
                raise OSError(errno.EBUSY, "busy")
            if case == "rmdir_fatal":
                raise OSError(errno.EIO, "io")
            c_exists[0] = False

        def f_unlink(name: str, *, dir_fd: int = -1) -> None:
            if case == "unlink_fail":
                raise OSError(errno.EIO, "io")
            if case == "unlink_perm":
                raise PermissionError("no perm")

        fake_os = SimpleNamespace(
            name="posix",
            O_RDONLY=0,
            O_DIRECTORY=0,
            O_NOFOLLOW=0,
            O_CLOEXEC=0,
            fspath=str,
            path=SimpleNamespace(
                split=lambda p: p.rsplit("/", 1) if "/" in p else ("", p), normcase=lambda p: p
            ),
            lstat=lambda _p: mk_st(10, stat.S_IFDIR | p_mode[0]),
            fstat=lambda fd: (
                mk_st(10, stat.S_IFDIR | p_mode[0])
                if fd == 10
                else mk_st(20, stat.S_IFDIR | c_mode[0])
            ),
            stat=f_stat,
            open=lambda p, _fl, dir_fd=None: (
                (_ for _ in ()).throw(OSError(errno.EBUSY, "busy"))
                if (case == "open_busy" and dir_fd == 10)
                else (10 if dir_fd is None else 20)
            ),
            close=lambda _fd: None,
            listdir=lambda _fd: ["f"] if case in {"unlink_fail", "unlink_perm"} else [],
            rmdir=f_rmdir,
            unlink=f_unlink,
            fchmod=lambda fd, m: p_mode.__setitem__(0, m) if fd == 10 else c_mode.__setitem__(0, m),
            geteuid=lambda: 1000,
        )
        with monkeypatch.context() as mp:
            mp.setattr(process_runner, "os", fake_os)
            mp.setattr(process_runner, "sleep", lambda _s: None)
            return process_runner.remove_owned_tree(
                parent,  # type: ignore[arg-type]
                child,  # type: ignore[arg-type]
                parent_identity=(1, 10),
                expected_identity=(1, 20),
                pin=None,
                parent_pin=None,
                attempts=2,
            )

    assert run_px_edge("absent") is True
    assert run_px_edge("parent_unlock") is True
    for fail_case in (
        "untrusted",
        "bad_cst",
        "busy_exhaust",
        "rmdir_fatal",
        "unlink_fail",
        "unlink_perm",
        "open_busy",
    ):
        assert run_px_edge(fail_case) is False, fail_case

    # 5. Synthetic Windows error branches: _win_delete_object (2/32/5) and RuntimeError guard
    err_box = [2]

    class _EdgeWinApi:
        def last_error(self) -> int:
            return err_box[0]

        def CreateFileW(self, *_a: Any) -> int:
            return c.c_void_p(-1).value

        def CloseHandle(self, _h: int) -> int:
            return 1

    edge_api = _EdgeWinApi()
    assert process_runner._win_delete_object(edge_api, "x", kind="file") == ("ok", False)
    err_box[0] = 32
    assert process_runner._win_delete_object(edge_api, "x", kind="file") == ("retry", False)
    err_box[0] = 5
    assert process_runner._win_delete_object(edge_api, "x", kind="file") == ("abort", False)

    # remove_owned_tree catches unexpected RuntimeError cleanly
    with monkeypatch.context() as mp:
        mp.setattr(
            process_runner,
            "_is_direct_child_lexical",
            lambda *_a: (_ for _ in ()).throw(RuntimeError("unexpected")),
        )
        assert not process_runner.remove_owned_tree(
            tmp_path, tmp_path / "x", parent_identity=(1, 1), expected_identity=(1, 2)
        )

    # create_private_dir / pin_existing_dir post-open check failure closes handle/fd cleanly
    closed_fds: list[int] = []
    bad_px = SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        O_DIRECTORY=0,
        O_NOFOLLOW=0,
        O_CLOEXEC=0,
        fspath=str,
        lstat=lambda _p: SimpleNamespace(
            st_dev=1, st_ino=10, st_mode=stat.S_IFDIR | 0o700, st_nlink=2, st_uid=1000
        ),
        open=lambda _p, _fl, dir_fd=None: 10 if dir_fd is None else 20,
        fstat=lambda fd: SimpleNamespace(
            st_dev=1,
            st_ino=10 if fd == 10 else 20,
            st_mode=stat.S_IFDIR | (0o700 if fd == 10 else 0o777),
            st_nlink=2,
            st_uid=1000,
        ),
        stat=lambda *_a, **_k: SimpleNamespace(
            st_dev=1, st_ino=20, st_mode=stat.S_IFDIR | 0o777, st_nlink=2, st_uid=1000
        ),
        mkdir=lambda *_a, **_k: None,
        listdir=lambda _fd: [],
        close=lambda fd: closed_fds.append(fd),
        geteuid=lambda: 1000,
    )
    with monkeypatch.context() as mp:
        mp.setattr(process_runner, "os", bad_px)
        with pytest.raises(OSError):
            process_runner.create_private_dir(PurePosixPath("/p"), "c")  # type: ignore[arg-type]
        assert 20 in closed_fds and 10 in closed_fds
        closed_fds.clear()
        bad_px.lstat = lambda _p: SimpleNamespace(
            st_dev=1, st_ino=99, st_mode=stat.S_IFDIR | 0o700, st_nlink=2, st_uid=1000
        )
        with pytest.raises(OSError):
            process_runner.pin_existing_dir(PurePosixPath("/p/bad"))  # type: ignore[arg-type]
        assert 10 in closed_fds

    # 6. _posix_unlock_dir_by_opath & _posix_fchmod_unlock error/no-op branches
    with monkeypatch.context() as mp:
        mp.setattr(
            process_runner,
            "os",
            SimpleNamespace(
                O_PATH=1,
                O_DIRECTORY=0,
                O_NOFOLLOW=0,
                O_CLOEXEC=0,
                open=lambda *_a, **_k: (_ for _ in ()).throw(OSError("open fail")),
                close=lambda _fd: None,
            ),
        )
        assert process_runner._posix_unlock_dir_by_opath(1, "d", (1, 2)) is False
        mp.setattr(
            process_runner,
            "os",
            SimpleNamespace(
                O_PATH=1,
                O_DIRECTORY=0,
                O_NOFOLLOW=0,
                O_CLOEXEC=0,
                open=lambda *_a, **_k: 9,
                stat=lambda _p: SimpleNamespace(st_dev=1, st_ino=2, st_mode=stat.S_IFDIR | 0o700),
                chmod=lambda *_a: (_ for _ in ()).throw(OSError("chmod")),
                close=lambda _fd: None,
            ),
        )
        assert process_runner._posix_unlock_dir_by_opath(1, "d", (1, 2)) is False
        mp.setattr(
            process_runner,
            "os",
            SimpleNamespace(
                O_PATH=1,
                O_DIRECTORY=0,
                O_NOFOLLOW=0,
                O_CLOEXEC=0,
                open=lambda *_a, **_k: 9,
                stat=lambda _p: SimpleNamespace(st_dev=1, st_ino=99, st_mode=stat.S_IFDIR | 0o000),
                close=lambda _fd: None,
            ),
        )
        assert process_runner._posix_unlock_dir_by_opath(1, "d", (1, 2)) is False
        mp.setattr(process_runner, "os", SimpleNamespace())
        assert process_runner._posix_fchmod_unlock(1) is False
        mp.setattr(
            process_runner,
            "os",
            SimpleNamespace(
                fchmod=lambda *_a: (_ for _ in ()).throw(OSError("e")),
                fstat=lambda _fd: SimpleNamespace(st_mode=stat.S_IFDIR | 0o500),
            ),
        )
        assert process_runner._posix_fchmod_unlock(1) is False

    # 7. POSIX pin+entry-absent tampering & Windows no-parent-pin + closed-pin + retry-exhaust
    tamp_px: list[bool] = []
    px_abs = SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        O_DIRECTORY=0,
        O_NOFOLLOW=0,
        O_CLOEXEC=0,
        fspath=str,
        path=SimpleNamespace(
            split=lambda p: p.rsplit("/", 1) if "/" in p else ("", p), normcase=lambda p: p
        ),
        lstat=lambda _p: SimpleNamespace(
            st_dev=1, st_ino=10, st_mode=stat.S_IFDIR | 0o700, st_nlink=2, st_uid=1000
        ),
        fstat=lambda fd: SimpleNamespace(
            st_dev=1,
            st_ino=10 if fd == 10 else 20,
            st_mode=stat.S_IFDIR | 0o700,
            st_nlink=2,
            st_uid=1000,
        ),
        stat=lambda *_a, **_k: (_ for _ in ()).throw(FileNotFoundError("gone")),
        open=lambda *_a, **_k: 10,
        close=lambda _fd: None,
        geteuid=lambda: 1000,
    )
    with monkeypatch.context() as mp:
        mp.setattr(process_runner, "os", px_abs)
        live_pin = process_runner.PinnedDir(PurePosixPath("/p/c"), (1, 20), fd=20)  # type: ignore[arg-type]
        assert not process_runner.remove_owned_tree(
            PurePosixPath("/p"),  # type: ignore[arg-type]
            PurePosixPath("/p/c"),  # type: ignore[arg-type]
            parent_identity=(1, 10),
            expected_identity=(1, 20),
            pin=live_pin,
            on_tampering=lambda: tamp_px.append(True),
        )
        assert tamp_px == [True]
        live_pin._closed = True
        assert not process_runner.remove_owned_tree(
            PurePosixPath("/p"),  # type: ignore[arg-type]
            PurePosixPath("/p/c"),  # type: ignore[arg-type]
            parent_identity=(1, 10),
            expected_identity=(1, 20),
            pin=live_pin,
        )

    # Synthetic Windows: no-parent-pin, closed pin, transient retry exhaustion, create error 5
    real_p = tmp_path / "wp_nop"
    real_p.mkdir(mode=0o700)
    real_c = real_p / "wc"
    real_c.mkdir()
    pst_w, cst_w = os.lstat(real_p), os.lstat(real_c)
    pid_w = (int(pst_w.st_dev), int(pst_w.st_ino))
    cid_w = (int(cst_w.st_dev), int(cst_w.st_ino))
    win_err = [32]
    win_handles: dict[int, tuple[int, int]] = {}
    win_next = [500]

    class _WinEdge2:
        def last_error(self) -> int:
            return win_err[0]

        def LocalFree(self, _p: Any) -> int:
            return 0

        def CloseHandle(self, h: int) -> int:
            win_handles.pop(h, None)
            return 1

        def ConvertStringSecurityDescriptorToSecurityDescriptorW(
            self, _s: str, _r: int, sd_p: Any, _sz: Any
        ) -> int:
            sd_p._obj.value = 11
            return 1

        def CreateDirectoryW(self, _lp: str, _sa: Any) -> int:
            return 0

        def CreateFileW(self, lp: str, _acc: int, *_rest: Any) -> int:
            if lp.lower().endswith("wp_nop"):
                h = win_next[0]
                win_next[0] += 1
                win_handles[h] = pid_w
                return h
            return c.c_void_p(-1).value

        def GetFileInformationByHandle(self, h: int, buf_p: Any) -> int:
            ident = win_handles.get(h)
            if ident is None:
                return 0
            b: Any = buf_p._obj
            b.attrs = process_runner._WIN_ATTR_DIRECTORY
            b.vol_sn = ident[0] & 0xFFFFFFFF
            b.idx_hi = (ident[1] >> 32) & 0xFFFFFFFF
            b.idx_lo = ident[1] & 0xFFFFFFFF
            b.links = 1
            return 1

        def GetFileInformationByHandleEx(self, h: int, _cls: int, buf_p: Any, _sz: int) -> int:
            ident = win_handles.get(h)
            if ident is None:
                return 0
            fid: Any = buf_p._obj
            fid.vol_sn = ident[0]
            for i, bv in enumerate(ident[1].to_bytes(16, "little")):
                fid.file_id[i] = bv
            return 1

    real_is_nt = os.name == "nt"
    with monkeypatch.context() as mp:
        mp.setattr(process_runner, "_win_fs_api", lambda: _WinEdge2())
        mp.setattr(process_runner, "_win_current_user_sid", lambda: "S-1-5-21-1000")
        mp.setattr(process_runner, "sleep", lambda _s: None)
        mp.setattr(process_runner, "os", _OsProxy(name="nt"))
        if not real_is_nt:
            mp.setattr(process_runner, "_win_long_path", lambda p: os.path.abspath(os.fspath(p)))
            mp.setattr(process_runner, "win_long_path", lambda p: os.path.abspath(os.fspath(p)))
        # CreateDirectoryW non-183 error -> OSError; 183 random exhaustion -> FileExistsError
        win_err[0] = 5
        with pytest.raises(OSError):
            process_runner.create_private_dir(real_p, "err5", random_suffix=False)
        win_err[0] = process_runner._WIN_ALREADY_EXISTS
        with pytest.raises(FileExistsError):
            process_runner.create_private_dir(real_p, "dup-", random_suffix=True)
        # No-parent-pin + transient error 32 exhausts attempts cleanly
        win_err[0] = 32
        assert not process_runner.remove_owned_tree(
            real_p, real_c, parent_identity=pid_w, expected_identity=cid_w, attempts=2
        )
        # Closed parent_pin -> False; closed pin -> False; mismatched pin -> on_tampering
        cp = process_runner.PinnedDir(real_p, pid_w, handle=1)
        cp._closed = True
        assert not process_runner.remove_owned_tree(
            real_p, real_c, parent_identity=pid_w, expected_identity=cid_w, parent_pin=cp
        )
        cc = process_runner.PinnedDir(real_c, cid_w, handle=2)
        cc._closed = True
        assert not process_runner.remove_owned_tree(
            real_p, real_c, parent_identity=pid_w, expected_identity=cid_w, pin=cc
        )
        tamp_w: list[bool] = []
        bad_pin = process_runner.PinnedDir(real_c, cid_w, handle=999)
        win_handles[999] = (9, 9)
        assert not process_runner.remove_owned_tree(
            real_p,
            real_c,
            parent_identity=pid_w,
            expected_identity=cid_w,
            pin=bad_pin,
            on_tampering=lambda: tamp_w.append(True),
        )
        assert tamp_w == [True]

        # Windows unlock_passes exhaustion & post-open DACL failure handle cleanup
        mp.setattr(
            process_runner,
            "_win_clear_children_iter",
            lambda *_a, **_k: ("retry", True),
        )
        ok_pin = process_runner.PinnedDir(real_c, cid_w, handle=888)
        win_handles[888] = cid_w
        assert not process_runner.remove_owned_tree(
            real_p,
            real_c,
            parent_identity=pid_w,
            expected_identity=cid_w,
            pin=ok_pin,
            max_unlock_passes=1,
        )
        mp.setattr(process_runner, "_verify_win_private_dacl", lambda *_a: False)
        closed_h: list[int] = []

        class _WinCloseTrack(_WinEdge2):
            def CreateDirectoryW(self, lp: str, _sa: Any) -> int:
                Path(process_runner._strip_win_prefix(lp)).mkdir()
                return 1

            def CreateFileW(self, lp: str, _acc: int, *_rest: Any) -> int:
                h = win_next[0]
                win_next[0] += 1
                win_handles[h] = (1, 1)
                return h

            def CloseHandle(self, h: int) -> int:
                closed_h.append(h)
                return super().CloseHandle(h)

        mp.setattr(process_runner, "_win_fs_api", lambda: _WinCloseTrack())
        with pytest.raises(OSError):
            process_runner.create_private_dir(real_p, "bad_dacl")
        assert len(closed_h) >= 1
        closed_h.clear()
        with pytest.raises(OSError):
            process_runner.pin_existing_dir(real_p / "bad_dacl")
        assert len(closed_h) >= 1
        (real_p / "bad_dacl").rmdir()

    # 8. _pin_matches OSError, verify_owned_child_dir/absent OSError on child lstat,
    #    and _posix_clear_children_iter error branches
    with monkeypatch.context() as mp:
        mp.setattr(
            process_runner, "_win_handle_identity", lambda _h: (_ for _ in ()).throw(OSError("h"))
        )
        mp.setattr(process_runner, "os", _OsProxy(name="nt"))
        assert not process_runner._pin_matches(
            process_runner.PinnedDir(tmp_path, (1, 1), handle=5), (1, 1)
        )
    parent_e = tmp_path / "p_err"
    parent_e.mkdir(mode=0o700)
    pe_st = os.lstat(parent_e)
    pe_id = (int(pe_st.st_dev), int(pe_st.st_ino))
    orig_lstat = os.lstat
    with monkeypatch.context() as mp:
        mp.setattr(
            process_runner,
            "os",
            _OsProxy(
                lstat=lambda p: (
                    (_ for _ in ()).throw(PermissionError("no"))
                    if str(p).endswith("boom")
                    else orig_lstat(p)
                )
            ),
        )
        assert (
            process_runner.verify_owned_child_dir(
                parent_e, parent_e / "boom", parent_identity=pe_id, expected_identity=(1, 1)
            )
            is None
        )
        assert not process_runner.verify_owned_child_absent(
            parent_e, parent_e / "boom", parent_identity=pe_id
        )
    # _posix_clear_children_iter: listdir PermissionError / EBUSY, stat EBUSY, sub open EBUSY
    for err_obj, exp_st in (
        (PermissionError("p"), ("abort", False)),
        (OSError(errno.EBUSY, "b"), ("retry", False)),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(
                process_runner,
                "os",
                SimpleNamespace(
                    O_RDONLY=0,
                    fstat=lambda _fd: SimpleNamespace(st_mode=stat.S_IFDIR | 0o700),
                    fchmod=lambda *_a: None,
                    listdir=lambda _fd, e=err_obj: (_ for _ in ()).throw(e),
                ),
            )
            assert process_runner._posix_clear_children_iter(1, require_empty=False) == exp_st
    with monkeypatch.context() as mp:
        mp.setattr(
            process_runner,
            "os",
            SimpleNamespace(
                O_RDONLY=0,
                fstat=lambda _fd: SimpleNamespace(st_mode=stat.S_IFDIR | 0o700),
                fchmod=lambda *_a: None,
                listdir=lambda fd: (
                    ["sub"] if fd == 1 else (_ for _ in ()).throw(PermissionError("s"))
                ),
                stat=lambda *_a, **_k: SimpleNamespace(
                    st_dev=1, st_ino=2, st_mode=stat.S_IFDIR | 0o700
                ),
                open=lambda *_a, **_k: 2,
                close=lambda _fd: None,
            ),
        )
        assert process_runner._posix_clear_children_iter(1, require_empty=False) == ("abort", False)
