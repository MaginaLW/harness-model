"""Controlled process runner tests using short local Python commands only."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace

import pytest

from aiflow import process_runner
from aiflow.errors import ContractError
from aiflow.process_runner import run_execution
from aiflow.verification import VerificationCheck, VerificationExecution

_NT_R, _NT_D = r"C:\Work\Repo", r"C:\Work\Repo\logs\run"
_PX_R, _PX_D = "/srv/Work/repo", "/srv/Work/repo/logs/run"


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
    assert res.returncode == 0 and res.cleanup == "confirmed"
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


def test_runner_rejects_run_dir_cwd_and_coverage_escapes(tmp_path: Path) -> None:
    item = check((sys.executable, "-c", "print('ok')"))
    with pytest.raises(ContractError):
        _run(item, tmp_path, run_dir=tmp_path / "outside")
    with pytest.raises(ContractError):
        _run(item, tmp_path, repo=tmp_path)
    cov = check(
        (sys.executable, "-c", "print('ok')"),
        environment={"COVERAGE_FILE": str(tmp_path / "outside.coverage")},
    )
    with pytest.raises(ContractError):
        _run(cov, tmp_path)


@pytest.mark.parametrize(
    "patch",
    [
        {"environment": {}},
        {"timeout_seconds": 3},
        {"check_ids": ("check", "check")},
        {"check_ids": ("unknown",)},
    ],
)
def test_runner_rejects_replaced_execution_data(tmp_path: Path, patch: dict[str, object]) -> None:
    item = check(
        (sys.executable, "-c", "print('ok')"),
        environment={"COVERAGE_FILE": str(tmp_path / "logs/coverage")},
    )
    with pytest.raises(ContractError) as error:
        _run(item, tmp_path, exc=replace(execution(item), **patch))  # type: ignore[arg-type]
    assert error.value.code == "RUNNER_EXECUTION_INVALID"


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


def test_runner_minimal_env_and_path_hiding_without_changing_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = tmp_path / "logs/run"
    item = replace(
        check(
            (
                sys.executable,
                "-c",
                "print('ordinary-check')",
                f"--root={repo / 'config.toml'}",
                f"--cov-report=xml:{run_dir / 'coverage.xml'}",
                "--run-dir",
                str(run_dir),
                "--token=top-secret",
            ),
            environment={"COVERAGE_FILE": str(run_dir / ".coverage")},
        ),
        cwd=repo,
    )
    received: dict[str, object] = {}

    class OKProc:
        returncode = 0

        def communicate(self, *, timeout: int) -> tuple[str, str]:
            assert timeout == item.timeout_seconds
            return "ordinary-check\n", ""

    monkeypatch.setattr(
        process_runner.subprocess,
        "Popen",
        lambda argv, **kw: received.update(kw, argv=argv) or OKProc(),
    )
    res = _run(item, tmp_path, run_dir=run_dir, repo=repo, sensitive=["top-secret"])
    env = received["env"]
    assert (
        isinstance(env, dict) and received["argv"] == list(item.argv) and received["shell"] is False
    )
    assert set(env) <= {
        "PATH",
        "SystemRoot",
        "ProgramData",
        "COVERAGE_FILE",
        "TEMP",
        "TMP",
        "TMPDIR",
    }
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
    run_dir.mkdir()
    temp_root.mkdir()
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
    env = process_runner._environment(check((sys.executable, "-c", "pass")), run_dir, temp_root)
    for k in ("SystemRoot", "ProgramData"):
        assert (env[k] == expected[k]) if k in expected else (k not in env)


@pytest.mark.parametrize("selected", ["TMPDIR", "TEMP", "TMP", "default"])
def test_runner_gives_each_child_a_private_temp_in_selected_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected: str
) -> None:
    roots = {k: tmp_path / k.lower() for k in ("TMPDIR", "TEMP", "TMP", "default")}
    for r in roots.values():
        r.mkdir()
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
            and priv.is_dir()
            and created.is_file()
        )
        observed.append(priv)
    assert observed[0] != observed[1] and dict(os.environ) == before


def test_runner_rejects_private_temp_creation_failure_without_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "selected-temp"
    root.mkdir()
    marker = root / "existing.txt"
    marker.write_bytes(b"preserved owned material")
    ident = root.stat()
    monkeypatch.setenv("TMPDIR", str(root))
    before, failure, attempts = (
        dict(os.environ),
        OSError("synthetic temporary storage unavailable"),
        [],
    )

    def unavailable(*, prefix: str, dir: Path) -> str:
        assert prefix == "aiflow-check-"
        attempts.append(Path(dir))
        raise failure

    monkeypatch.setattr(process_runner.tempfile, "mkdtemp", unavailable)
    monkeypatch.setattr(
        process_runner.subprocess, "Popen", lambda *_a, **_k: pytest.fail("reached launch")
    )
    with pytest.raises(ContractError) as caught:
        _run(check((sys.executable, "-c", "print('must not execute')")), tmp_path)
    assert caught.value.code == "RUNNER_TEMP_ROOT_INVALID" and caught.value.__cause__ is failure
    assert attempts == [root] and dict(os.environ) == before and list(root.iterdir()) == [marker]
    assert (root.stat().st_dev, root.stat().st_ino) == (
        ident.st_dev,
        ident.st_ino,
    ) and marker.read_bytes() == b"preserved owned material"


@pytest.mark.parametrize("key", ["TEMP", "TMP", "TMPDIR", "PYTHONPATH"])
def test_runner_never_accepts_temp_or_injection_from_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setattr(
        process_runner.subprocess, "Popen", lambda *_a, **_k: pytest.fail("reached process")
    )
    with pytest.raises(ContractError, match="environment"):
        _run(check((sys.executable, "-c", "pass"), environment={key: str(tmp_path)}), tmp_path)


@pytest.mark.parametrize("kind", ["relative", "missing", "file", "link", "linked-parent"])
@pytest.mark.parametrize("selected", ["TMPDIR", "TEMP", "TMP"])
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
        (process_runner.subprocess, "Popen"),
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
        ("posix", "--root='/srv/Work/repo',", "--root='${REPO_ROOT}',"),
        ("posix", '--root="/srv/Work/repo",', '--root="${REPO_ROOT}",'),
        ("posix", "/srv/Work/repo,next", "${REPO_ROOT},next"),
        ("posix", "/srv/Work/repo;next", "${REPO_ROOT};next"),
        ("posix", "/srv/Work/repo:next", "${REPO_ROOT}:next"),
        ("posix", "x/srv/Work/repo", "x/srv/Work/repo"),
        ("posix", "1/srv/Work/repo", "1/srv/Work/repo"),
        ("posix", "--root=/srv/Work/repo+other/config", "--root=/srv/Work/repo+other/config"),
        ("posix", "--root=/srv/Work/repo~other/config", "--root=/srv/Work/repo~other/config"),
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
