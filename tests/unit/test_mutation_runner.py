"""Unit tests for targeted-mutation AST operators, runner safety, reporter, and process."""

from __future__ import annotations

import ast
import hashlib
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import FrozenInstanceError, fields, replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

import aiflow.mutation_process as process
import aiflow.mutation_protocol as protocol
import aiflow.mutation_reporter as reporter
import aiflow.mutation_runner as runner
import aiflow.process_runner as process_runner
from aiflow.errors import ContractError, PolicyError
from aiflow.mutation_manifest import MutationManifest, load_mutation_manifest

ROOT = Path(__file__).resolve().parents[2]
SUBJECT, _DIGEST = "a" * 40, "b" * 64
_FIXED_DETECTOR = (
    sys.platform == "win32" and sys.version_info[:2] == (3, 11) and pytest.__version__ == "9.1.1"
)


class _OsProxy:
    """Module-level os proxy so cross-platform tests never mutate global os.name."""

    def __init__(self, **overrides: Any) -> None:
        self._overrides = overrides

    def __getattr__(self, name: str) -> Any:
        if name in self._overrides:
            return self._overrides[name]
        return getattr(os, name)


@pytest.fixture(scope="module")
def manifest() -> MutationManifest:
    return load_mutation_manifest(ROOT)


def _err(action: Callable[[], Any], code: str, exc: type[BaseException] = ContractError) -> None:
    with pytest.raises(exc) as caught:
        action()
    assert getattr(caught.value, "code") == code


def _raise(exc: BaseException) -> Callable[..., Any]:
    def fn(*_a: Any, **_kw: Any) -> Any:
        raise exc

    return fn


def _cp(
    args: Any, rc: int = 0, out: bytes = b"", err: bytes = b""
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(list(args), rc, out, err)


def _auth_setup(root: Path, *, write_receipt: bool = True) -> dict[str, Any]:
    dig, tdir = "1" * 64, root / ".ai/tasks/TASK-0014"
    tdir.mkdir(parents=True, exist_ok=True)
    rec, act = tdir / f"action-use-{dig}.md", tdir / "action-v2-targeted-mutation-1111.json"
    if write_receipt:
        rec.write_text("# receipt\n", encoding="utf-8")
    act.write_text("{}\n", encoding="utf-8")
    return dict(
        action_sha256=dig,
        receipt_path=rec,
        action_path=act,
        decision_unit_id="DU-001",
        spec_sha256="2" * 64,
        policy_sha256="3" * 64,
        base_commit="4" * 40,
        classification_input_sha256="5" * 64,
    )


def _issue_auth(root: Path, subject: str = SUBJECT) -> Any:
    return runner._issue_runner_authorization(root, "TASK-0014", subject, **_auth_setup(root))


def _authorized_run(root: Path, subject: str) -> runner.MutationRun:
    auth, old = _issue_auth(root, subject), runner._validate_authoritative_runner_launch
    runner._validate_authoritative_runner_launch = lambda _auth: None
    try:
        return runner.run_targeted_mutations(root, subject, authorization=auth)
    finally:
        runner._validate_authoritative_runner_launch = old


def _target_fn(tree: ast.Module, symbol: str) -> ast.FunctionDef:
    matches = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == symbol]
    assert len(matches) == 1
    return matches[0]


def _synthetic_report(mutation_id: str) -> dict[str, Any]:
    return {
        "protocol": "1.0",
        "mutation_id": mutation_id,
        "python": "3.11",
        "pytest": "9.1.1",
        "platform": "windows",
        "cases": [
            {"case": c, "setup": "passed", "call": "passed", "teardown": "passed", "failure": None}
            for c in protocol.CASES[mutation_id]
        ],
        "imports": {"target_sha256": "a" * 64, "reference_ok": True},
        "complete": True,
    }


def _clean_lc(rep: bytes, ec: int) -> process.ProcessLifecycle:
    return process.ProcessLifecycle(
        True, True, True, True, True, True, True, True, False, ec, hashlib.sha256(rep).hexdigest()
    )


@pytest.fixture
def completed_job_receipt() -> dict[str, object]:
    lc = _clean_lc(b"synthetic", 0)
    return {
        f.name: getattr(lc, f.name)
        for f in fields(lc)
        if f.name not in {"returncode", "report_sha256"}
    } | {"process_id": 1, "creation_time_filetime": 1}


def _run_reporter(
    tmp_path: Path, args: list[str], stdin_bytes: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    import coverage

    script = Path(reporter.__file__).resolve()
    cmd = [sys.executable, "-I", "-B"]
    active, df = coverage.Coverage.current(), tmp_path / ".coverage-reporter"
    if active is not None:
        cmd += [
            "-m",
            "coverage",
            "run",
            f"--rcfile={os.devnull}",
            f"--data-file={df}",
            f"--include={script}",
        ]
        if active.get_option("run:branch"):
            cmd.append("--branch")
    res = subprocess.run(
        [*cmd, str(script), *args],
        cwd=ROOT,
        env=runner.detector_environment(ROOT, tmp_path),
        stdin=subprocess.DEVNULL if stdin_bytes is None else None,
        input=stdin_bytes,
        capture_output=True,
        check=False,
        timeout=40,
    )
    if active is not None:
        m = coverage.CoverageData(basename=str(df))
        m.read()
        assert {Path(n) for n in m.measured_files()} == {script}, res.stderr
        active.get_data().update(m)
    return res


def test_runner_authorization_and_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    froot = tmp_path / "f"
    callers = {
        p.name
        for p in (ROOT / "src/aiflow").glob("*.py")
        if "_issue_runner_authorization" in p.read_text("utf-8")
    }
    assert callers == {"mutation_evidence.py", "mutation_runner.py"}
    kw = _auth_setup(froot)
    st = kw["receipt_path"].stat()
    auth = runner._issue_runner_authorization(froot, "TASK-0014", SUBJECT, **kw)
    seen: list[Any] = []
    import aiflow.mutation_evidence as evidence

    with monkeypatch.context() as mp:
        mp.setattr(
            evidence,
            "_authorize_targeted_mutation_runner_launch",
            lambda *a, **k: seen.append((a, k)),
        )
        mp.setattr(
            runner,
            "load_mutation_manifest",
            _raise(ContractError("s", code="MUTATION_WORKSPACE_INVALID")),
        )
        _err(
            lambda: runner.run_targeted_mutations(froot, SUBJECT, authorization=auth),
            "MUTATION_WORKSPACE_INVALID",
        )
    exp_seen = (
        (froot.resolve(), "TASK-0014", SUBJECT),
        {**kw, "receipt_device": st.st_dev, "receipt_inode": st.st_ino},
    )
    assert seen == [exp_seen]
    for wr, tid in ((False, "TASK-0014"), (True, "TASK-OTHER")):
        sub = tmp_path / f"i-{tid}"
        kw2 = _auth_setup(sub, write_receipt=wr)
        _err(
            lambda s=sub, t=tid, k=kw2: runner._issue_runner_authorization(s, t, SUBJECT, **k),
            "MUTATION_ACTION_REQUIRED",
        )
    monkeypatch.setattr(runner, "load_mutation_manifest", _raise(AssertionError("early reject")))
    for case in ("none", "reuse", "replaced", "pending", "deleted"):
        sub = tmp_path / case
        a2: Any = None if case == "none" else _issue_auth(sub)
        if case == "reuse":
            with runner._RUNNER_AUTHORIZATION_LOCK:
                runner._RUNNER_AUTHORIZATIONS.remove(a2.token)
        elif case == "replaced":
            a2.receipt_path.replace(a2.receipt_path.with_suffix(".original"))
            a2.receipt_path.write_text("# forged\n", encoding="utf-8")
        elif case == "pending":
            (a2.receipt_path.parent / "approval_pending.json").write_text("{}\n", encoding="utf-8")
        elif case == "deleted":
            a2.receipt_path.unlink()
        _err(
            lambda s=sub, au=a2: runner.run_targeted_mutations(s, SUBJECT, authorization=au),
            "MUTATION_ACTION_REQUIRED",
        )


def test_each_closed_operator_changes_only_its_exact_function(
    tmp_path: Path, manifest: MutationManifest
) -> None:
    for index, decl in enumerate(manifest.mutations):
        orig = (ROOT / decl.target).read_bytes()
        path = tmp_path / f"{index}-{Path(decl.target).name}"
        path.write_bytes(orig)
        runner._apply_mutation(decl, path)
        mut = path.read_bytes()
        assert mut != orig
        o_tree, m_tree = ast.parse(orig.decode("utf-8")), ast.parse(mut.decode("utf-8"))
        assert runner._outside_target_dump(o_tree, decl.target_symbol) == (
            runner._outside_target_dump(m_tree, decl.target_symbol)
        )
        fn = _target_fn(m_tree, decl.target_symbol)
        if index == 0:
            assert any(
                isinstance(n, ast.Assign)
                and any(getattr(t, "id", None) == "extras" for t in n.targets)
                and "targeted_mutation" not in ast.literal_eval(n.value)
                for n in ast.walk(fn)
            )
        elif index in {1, 2, 4}:
            assert any(
                isinstance(n, ast.If) and isinstance(n.test, ast.Constant) and n.test.value is False
                for n in ast.walk(fn)
            )
        else:
            assert any(
                isinstance(n, ast.Assign)
                and any(ast.unparse(t) == "result['v2_mutation_killed']" for t in n.targets)
                and getattr(n.value, "value", None) is True
                for n in ast.walk(fn)
            )


def test_operator_preconditions_and_ast_guards(
    tmp_path: Path, manifest: MutationManifest, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = runner.MutationProbe("MUT-V2-001", 0, 1, False, 7, None)
    assert "scratch" not in repr(runner.MutationRun("p", SUBJECT, (probe,), True, None)).lower()
    with pytest.raises(FrozenInstanceError):
        probe.reason_code = "changed"  # type: ignore[misc]
    fn = _target_fn(
        ast.parse("def target():\n    if True:\n        pass\n    if True:\n        pass\n"),
        "target",
    )
    assert not runner._replace_guard(fn, lambda _n: True) and not runner._raises_contract_code(
        ast.If(test=ast.Constant(True), body=[ast.Pass()], orelse=[]), "CODE"
    )
    for fault in "crossed missing_sym ambiguous_gate bad_syntax write_fail".split():
        decl = manifest.mutations[3 if fault == "ambiguous_gate" else 0]
        src, path = (ROOT / decl.target).read_text("utf-8"), tmp_path / f"{fault}.py"
        exp = "MUTATION_OPERATOR_PRECONDITION_FAILED"
        if fault == "crossed":
            path.write_text(src, "utf-8")
            decl, exp = replace(decl, target="src/aiflow/gate.py"), "MUTATION_OPERATOR_UNSUPPORTED"
        elif fault == "missing_sym":
            path.write_text(f"def {decl.target_symbol}():\n    return None\n", "utf-8")
        elif fault == "ambiguous_gate":
            anchor = '        result["v2_mutation_killed"] = mutation_facts.passed'
            path.write_text(src.replace(anchor, f"{anchor}\n{anchor}"), "utf-8")
        elif fault == "bad_syntax":
            path.write_text("not valid python (", "utf-8")
        else:
            path.write_text(src, "utf-8")
            orig_w = Path.write_bytes
            monkeypatch.setattr(
                Path,
                "write_bytes",
                lambda s, *a, p=path, ow=orig_w, **kw: (
                    _raise(OSError("b"))() if s == p else ow(s, *a, **kw)
                ),
            )
            exp = "MUTATION_PATCH_WRITE_FAILED"
        _err(lambda d=decl, p=path: runner._apply_mutation(d, p), exp, runner.MutationRunError)


def test_validated_child_workspace_root_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path
    for name in ("", "../outside", "a/b", "a\\b"):
        _err(
            lambda n=name: runner._validated_child(root, n),
            "MUTATION_WORKTREE_PATH_ESCAPE",
            runner.MutationRunError,
        )
    assert runner._validated_child(root, "MUT-V2-001") == root / "MUT-V2-001"
    stemp = tmp_path / "system-temp"
    stemp.mkdir()
    monkeypatch.setattr(runner.tempfile, "gettempdir", lambda: str(stemp))
    out_pin = process_runner.PinnedDir(tmp_path / "outside", (1, 1))
    for mk in (lambda *_a, **_kw: out_pin, _raise(OSError("fail"))):
        monkeypatch.setattr(runner, "create_private_dir", mk)
        _err(runner._create_workspace_root, "MUTATION_WORKSPACE_INVALID", runner.MutationRunError)
    monkeypatch.undo()
    monkeypatch.setattr(runner.tempfile, "gettempdir", lambda: str(stemp))
    created_ws = runner._create_workspace_root()
    assert created_ws.parent == stemp and created_ws.name.startswith("aiflow-mutation-")
    created_ws.rmdir()
    git = tmp_path / "git-bin" / ("git.exe" if os.name == "nt" else "git")
    git.parent.mkdir()
    git.write_bytes(b"")
    monkeypatch.setattr(runner.shutil, "which", lambda _n: str(git))
    monkeypatch.setenv("SECRET_TOKEN", "must-not-pass")
    env = runner.detector_environment(tmp_path / "worktree", tmp_path / "scratch")
    assert "SECRET_TOKEN" not in env and env["PYTHONPATH"] == str(tmp_path / "worktree/src")
    monkeypatch.setattr(runner.shutil, "which", lambda _n: None)
    _err(
        lambda: runner.detector_environment(tmp_path, tmp_path),
        "MUTATION_DETECTOR_EXECUTION_FAILED",
        runner.MutationRunError,
    )
    if os.name == "nt":
        monkeypatch.delenv("SystemRoot", raising=False)
        _err(
            runner._windows_system_root,
            "MUTATION_DETECTOR_EXECUTION_FAILED",
            runner.MutationRunError,
        )


def test_git_wrapper_and_subject_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks, head = tmp_path / "hooks", "b" * 40
    hooks.mkdir()
    for fault in (None, "short", "oserror", "mismatch", "nonancestor"):
        calls: list[Any] = []
        with monkeypatch.context() as mp:
            if fault is None:
                spawned: list[bool] = []

                class _FakePopen:
                    def __init__(self, args: list[str], **_kw: Any) -> None:
                        calls.append(args)
                        self.returncode = 0

                    def communicate(
                        self, input: bytes | None = None, timeout: float | None = None
                    ) -> tuple[bytes, bytes]:
                        return (b"ok", b"")

                    def kill(self) -> None:
                        pass

                mp.setattr(runner.subprocess, "Popen", _FakePopen)
                res = runner._git(
                    tmp_path, hooks, "rev-parse", "HEAD", on_spawn=lambda: spawned.append(True)
                )
                assert res.stdout == b"ok" and spawned == [True]
                assert calls[0][:3] == ["git", "-c", f"core.hooksPath={hooks}"]
                # Preflight failure MUST abort BEFORE Popen and MUST NOT call on_spawn.
                spawned.clear()
                (hooks / "unexpected").write_text("x", encoding="utf-8")
                _err(
                    lambda: runner._git(
                        tmp_path, hooks, "status", on_spawn=lambda: spawned.append(True)
                    ),
                    "MUTATION_WORKSPACE_INVALID",
                )
                assert spawned == []
                (hooks / "unexpected").unlink()
                # Popen OSError MUST NOT call on_spawn.
                mp.setattr(runner.subprocess, "Popen", _raise(OSError("no git")))
                with pytest.raises(OSError):
                    runner._git(tmp_path, hooks, "status", on_spawn=lambda: spawned.append(True))
                assert spawned == []
                calls.clear()

            def fake_git(
                _r: Path,
                _h: Path,
                *args: str,
                check: bool = True,
                f: str | None = fault,
                **_kw: Any,
            ) -> subprocess.CompletedProcess[bytes]:
                calls.append(args)
                if f == "oserror":
                    raise OSError("git missing")
                if args[:2] == ("rev-parse", "--verify"):
                    out = ("c" * 40 if f == "mismatch" else SUBJECT).encode() + b"\n"
                    return _cp(args, 0, out)
                if args == ("rev-parse", "HEAD"):
                    return _cp(args, 0, head.encode() + b"\n")
                return _cp(args, 1 if f == "nonancestor" else 0)

            mp.setattr(runner, "_git", fake_git)
            if fault is None:
                runner._validate_subject(tmp_path, hooks, SUBJECT)
                assert len(calls) == 3
            else:
                _err(
                    lambda f=fault: runner._validate_subject(
                        tmp_path, hooks, "short" if f == "short" else SUBJECT
                    ),
                    "MUTATION_SUBJECT_INVALID",
                )


def test_checkout_filter_checks_the_whole_tree_in_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mat, unrel = b"src/aiflow/policy.py", b"docs/file\nwith newline"
    m_row, u_row = (
        b"\0".join((mat, b"filter", b"unset", b"")),
        b"\0".join((unrel, b"filter", b"unspecified", b"")),
    )
    for fault in (None, "missing_material", "out_of_order", "unrelated_filter", "reserved_driver"):
        tree = unrel + b"\0" if fault == "missing_material" else b"\0".join((mat, unrel, b""))
        rows = {
            "out_of_order": u_row + m_row,
            "unrelated_filter": m_row + u_row.replace(b"unspecified", b"lfs"),
        }.get(fault or "", m_row + u_row)

        def git(_r, _h, *a, check=True, input_bytes=None, f=fault, tr=tree, rw=rows):
            if a[0] == "ls-tree":
                return _cp(a, 0, tr)
            if a[0] == "check-attr":
                return _cp(a, 0, rw)
            return _cp(
                a,
                0 if f == "reserved_driver" else 1,
                b"filter.x.process\n" if f == "reserved_driver" else b"",
            )

        with monkeypatch.context() as mp:
            mp.setattr(runner, "_git", git)
            if fault is None:
                runner.assert_no_checkout_filters(
                    tmp_path, tmp_path / "hooks", SUBJECT, (mat.decode(),)
                )
            else:
                _err(
                    lambda: runner.assert_no_checkout_filters(
                        tmp_path, tmp_path / "hooks", SUBJECT, (mat.decode(),)
                    ),
                    "MUTATION_WORKSPACE_INVALID",
                )


def test_controlled_checks_and_main_tree_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks, paths = tmp_path / "hooks", ("src/aiflow/policy.py", "tests/unit/test_policy.py")
    hooks.mkdir()
    monkeypatch.setattr(runner, "_git", lambda _r, _h, *a, **_kw: _cp(a))
    runner._assert_controlled_paths_at_subject(tmp_path, hooks, SUBJECT, paths)
    monkeypatch.setattr(
        runner,
        "_git",
        lambda _r, _h, *a, **_kw: _cp(
            a, 0, b" M src/aiflow/policy.py\n" if a[0] == "status" else b""
        ),
    )
    _err(
        lambda: runner._assert_controlled_paths_at_subject(tmp_path, hooks, SUBJECT, paths),
        "MUTATION_SUBJECT_DRIFT",
    )
    monkeypatch.setattr(runner, "_git", _raise(subprocess.TimeoutExpired([], 1)))
    _err(
        lambda: runner._assert_controlled_paths_at_subject(tmp_path, hooks, SUBJECT, paths),
        "MUTATION_SUBJECT_INVALID",
    )
    _err(
        lambda: runner.assert_no_checkout_filters(tmp_path, hooks, SUBJECT, paths),
        "MUTATION_WORKSPACE_INVALID",
    )
    cfile = tmp_path / "controlled.py"
    cfile.write_bytes(b"before")
    monkeypatch.setattr(
        runner,
        "_git",
        lambda _r, _h, *a, **_kw: _cp(
            a, 0, b"registry" if a[:2] == ("worktree", "list") else b"status"
        ),
    )
    snap = runner._snapshot_main_tree(tmp_path, hooks, ("controlled.py",))
    assert runner._main_tree_unchanged(tmp_path, hooks, snap)
    cfile.write_bytes(b"after")
    assert not runner._main_tree_unchanged(tmp_path, hooks, snap)
    monkeypatch.setattr(
        runner,
        "_snapshot_main_tree",
        _raise(ContractError("fail", code="MUTATION_SUBJECT_INVALID")),
    )
    assert not runner._main_tree_unchanged(tmp_path, hooks, snap)


def test_detector_argv_exits_and_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rep = protocol.encode_report(_synthetic_report("MUT-V2-001"))
    cases: tuple[tuple[tuple[Any, ...], str | None, bool], ...] = (
        (("ok", 0), None, False),
        (("ok", 2), "MUTATION_DETECTOR_INFRA_FAILURE", False),
        (("reason", "timeout", False), "MUTATION_DETECTOR_TIMEOUT", True),
        (("reason", "overflow", False), "MUTATION_DETECTOR_REPORT_INVALID", False),
        (("reason", "timeout", True), "MUTATION_PROCESS_CLEANUP_UNKNOWN", True),
        (("reason", "pytest_early_stop", False), "MUTATION_DETECTOR_EARLY_STOP", False),
        (("report", b"bad"), "MUTATION_DETECTOR_REPORT_INVALID", False),
        (("env_err",), "MUTATION_DETECTOR_EXECUTION_FAILED", False),
        (("proc_exc",), "MUTATION_PROCESS_CLEANUP_UNKNOWN", False),
        (("lc", "missing"), "MUTATION_PROCESS_CLEANUP_UNKNOWN", False),
    )
    for case, expected, timed_out in cases:
        with monkeypatch.context() as mp:
            if case[0] == "env_err":
                mp.setattr(
                    runner,
                    "detector_environment",
                    _raise(runner.MutationRunError("MUTATION_WORKSPACE_INVALID")),
                )
            else:
                mp.setattr(runner, "detector_environment", lambda *_a: {})
                if case[0] == "ok":
                    captured: dict[str, Any] = {}
                    mp.setattr(
                        runner,
                        "run_bounded_process",
                        lambda args, c=case, **kw: (
                            captured.update(args=args)
                            or process.ProcessOutcome(
                                c[1], rep, None, False, 4, _clean_lc(rep, c[1])
                            )
                        ),
                    )
                    res = runner._run_detector(
                        tmp_path / "wt", tmp_path / "sc", "MUT-V2-001", "a" * 64
                    )
                    assert res[0] == case[1] and res[3] == expected
                    assert captured["args"][:4] == [
                        sys.executable,
                        "-I",
                        "-B",
                        str(tmp_path / "wt/src/aiflow/mutation_reporter.py"),
                    ]
                    continue
                outcome = {
                    "reason": lambda c=case: process.ProcessOutcome(None, None, c[1], c[2], 3),
                    "report": lambda c=case: process.ProcessOutcome(
                        0, c[1], None, False, 1, _clean_lc(c[1], 0)
                    ),
                    "lc": lambda: process.ProcessOutcome(0, rep, None, False, 1, None),
                }
                mp.setattr(
                    runner,
                    "run_bounded_process",
                    _raise(RuntimeError("boom"))
                    if case[0] == "proc_exc"
                    else (lambda *_a, c=case, o=outcome, **_kw: o[c[0]]()),
                )
            res = runner._run_detector(tmp_path, tmp_path, "MUT-V2-001", "a" * 64)
            assert res[1] is timed_out and res[3] == expected and res[4] is None and res[5] is None


def test_worktree_create_cleanup_retry_and_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    wt, calls = tmp_path / "MUT-V2-001", []
    with monkeypatch.context() as mp:
        mp.setattr(runner, "assert_no_checkout_filters", lambda *_a: calls.append(("v",)))
        mp.setattr(runner, "_git", lambda _r, _h, *a, **_kw: calls.append(a) or _cp(a))
        runner._create_detached_worktree(tmp_path, hooks, wt, SUBJECT)
        assert calls[0][:4] == ("worktree", "add", "--detach", "--no-checkout")
        mp.setattr(runner, "_git", _raise(subprocess.TimeoutExpired([], 1)))
        _err(
            lambda: runner._create_detached_worktree(tmp_path, hooks, wt, SUBJECT),
            "MUTATION_WORKTREE_CREATE_FAILED",
            runner.MutationRunError,
        )
    assert not runner._remove_tree_with_retry(tmp_path, tmp_path.parent / "outside")
    child = tmp_path / "child"
    child.mkdir()
    target = child / "object"
    target.write_bytes(b"git object")
    target.chmod(stat.S_IREAD)
    assert runner._remove_tree_with_retry(tmp_path, child) and not child.exists()


def _mock_orchestrator(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    manifest: MutationManifest,
    detector_results: Any,
    *,
    apply_failure: str | None = None,
    create_failure_at: int | None = None,
    cleanup_ok: bool = True,
    unchanged: bool = True,
) -> tuple[list[Path], list[Path]]:
    if os.name != "nt":
        os.chmod(tmp_path, 0o700)
    ws = (
        tmp_path / f"aiflow-mutation-unit-{sum(1 for _ in tmp_path.glob('aiflow-mutation-unit-*'))}"
    )
    ws.mkdir(mode=0o700)
    attempts: list[Path] = []
    removed: list[Path] = []
    mats = {p: b"s" for p in runner._controlled_paths(manifest)}
    snap = runner._MainSnapshot(b"s", b"w", ())

    def make_ws() -> tuple[process_runner.PinnedDir, process_runner.PinnedDir]:
        return process_runner.pin_existing_dir(ws), process_runner.pin_existing_dir(tmp_path)

    def create(
        _r: Path,
        _h: Path,
        path: Path,
        _s: str,
        *,
        ws_pin: Any = None,
        wt_pin: Any = None,
        pre_worktrees: Any = None,
        on_add_spawn: Any = None,
    ) -> tuple[Any, str | None, str | None, bool, bool, bool]:
        attempts.append(path)
        if on_add_spawn is not None:
            on_add_spawn()
        if create_failure_at is not None and len(attempts) == create_failure_at:
            raise runner.MutationRunError("MUTATION_WORKTREE_CREATE_FAILED")
        admin_dir = tmp_path / f"admin-{len(attempts)}"
        admin_dir.mkdir(mode=0o700, exist_ok=True)
        (admin_dir / "gitdir").write_text(str(path / ".git"), encoding="utf-8")
        (path / ".git").write_text(f"gitdir: {admin_dir}\n", encoding="utf-8")
        admin_pin = process_runner.pin_existing_dir(admin_dir)
        wt_c = process_runner._canon_path(path, strict=True)
        wt_git_c = process_runner._canon_path(path / ".git", strict=True)
        return admin_pin, wt_c, wt_git_c, False, False, False

    def fake_cleanup_wt(
        _r: Path, _h: Any, _ws: Any, wt: Path, wt_pin: Any, admin_pin: Any, *_rest: Any
    ) -> tuple[bool, bool, bool, Any]:
        removed.append(wt)
        if cleanup_ok:
            process_runner.remove_owned_tree(
                _ws.path,
                wt,
                parent_identity=_ws.identity,
                expected_identity=wt_pin.identity,
                pin=wt_pin,
                parent_pin=_ws,
            )
            return False, False, False, None
        return True, True, False, None

    real_remove_tree = runner.remove_owned_tree

    def tracked_remove_tree(parent: Path, path: Path, **kw: Any) -> bool:
        removed.append(path)
        return real_remove_tree(parent, path, **kw)

    for attr, val in {
        "load_mutation_manifest": lambda _r: manifest,
        "_create_pinned_workspace_root": make_ws,
        "_validate_subject": lambda *_a: None,
        "_assert_controlled_paths_at_subject": lambda *_a: None,
        "assert_no_checkout_filters": lambda *_a: None,
        "subject_materials": lambda *_a: mats,
        "checkout_matches_materials": lambda *_a: True,
        "material_file_matches": lambda *_a: True,
        "loaded_engine_matches": lambda *_a: True,
        "_digest": lambda *_a: "a" * 64,
        "mutation_bytes": lambda *_a: b"m",
        "_parse_worktree_list": lambda *_a: [],
        "_snapshot_main_tree": lambda *_a: snap,
        "_main_tree_unchanged": lambda *_a, **_k: unchanged,
        "_cleanup_owned_worktree": fake_cleanup_wt,
        "remove_owned_tree": tracked_remove_tree,
    }.items():
        monkeypatch.setattr(runner, attr, val)

    def detector(_r: Path, _s: Path, mid: str, _d: str) -> tuple[Any, ...]:
        ec, to, dur, rsn = next(detector_results)
        rep = None
        if rsn is None and ec in {0, 1}:
            facts = _synthetic_report(mid)
            if ec == 1:
                case, exc, anc, sem = protocol.SIGNATURES[mid]
                next(i for i in facts["cases"] if i["case"] == case).update(
                    call="failed", failure={"exception": exc, "anchor": anc, "semantic": sem}
                )
            rep = protocol.encode_report(facts)
        return (
            ec,
            to,
            dur,
            rsn,
            rep,
            _clean_lc(rep, ec) if rep is not None and ec is not None else None,
        )

    monkeypatch.setattr(runner, "_create_detached_worktree", create)
    monkeypatch.setattr(runner, "_run_detector", detector)
    monkeypatch.setattr(
        runner,
        "_apply_mutation",
        _raise(runner.MutationRunError(apply_failure)) if apply_failure else (lambda *_a: None),
    )
    return attempts, removed


def test_orchestrator_success_and_preflight_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: MutationManifest
) -> None:
    attempts, _ = _mock_orchestrator(
        monkeypatch,
        tmp_path,
        manifest,
        iter(v for _ in range(5) for v in ((0, False, 2, None), (1, False, 3, None))),
    )
    res = _authorized_run(tmp_path, SUBJECT)
    assert len(attempts) == 5 and tuple(p.mutation_id for p in res.probes) == tuple(
        m.mutation_id for m in manifest.mutations
    )
    assert (
        all(
            p.baseline_exit_code == 0 and p.mutant_exit_code == 1 and p.duration_ms == 5
            for p in res.probes
        )
        and res.reason_code is None
    )
    for drift in ("material_file_matches", "loaded_engine_matches"):
        monkeypatch.undo()
        att, _ = _mock_orchestrator(monkeypatch, tmp_path, manifest, iter(()))
        monkeypatch.setattr(runner, drift, lambda *_a: False)
        _err(lambda: _authorized_run(tmp_path, SUBJECT), "MUTATION_SUBJECT_DRIFT")
        assert att == []


def test_orchestrator_stops_and_normalizes_faults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: MutationManifest
) -> None:
    cases = (
        ("baseline_fail", "MUTATION_BASELINE_FAILED"),
        ("apply_fail", "MUTATION_OPERATOR_PRECONDITION_FAILED"),
        ("create_fail", "MUTATION_WORKTREE_CREATE_FAILED"),
        ("cleanup_fail", "MUTATION_WORKTREE_CLEANUP_FAILED"),
        ("main_changed", "MUTATION_MAIN_TREE_CHANGED"),
        ("cleanup_unknown_b", "MUTATION_PROCESS_CLEANUP_UNKNOWN"),
        ("cleanup_unknown_m", "MUTATION_PROCESS_CLEANUP_UNKNOWN"),
        ("isolated_drift", "MUTATION_SUBJECT_DRIFT"),
        ("scratch_oserror", "MUTATION_WORKSPACE_INVALID"),
    )
    for case, exp in cases:
        sub = tmp_path / case
        sub.mkdir()
        det_seq = {
            "baseline_fail": [(1, False, 3, None)],
            "apply_fail": [(0, False, 4, None)],
            "cleanup_unknown_b": [(None, False, 1, "MUTATION_PROCESS_CLEANUP_UNKNOWN")],
            "cleanup_unknown_m": [
                (0, False, 1, None),
                (None, False, 1, "MUTATION_PROCESS_CLEANUP_UNKNOWN"),
            ],
        }.get(case, [(0, False, 1, None), (1, False, 1, None)])
        with monkeypatch.context() as mp:
            attempts, removed = _mock_orchestrator(
                mp,
                sub,
                manifest,
                iter(det_seq),
                apply_failure="MUTATION_OPERATOR_PRECONDITION_FAILED"
                if case == "apply_fail"
                else None,
                create_failure_at=1 if case == "create_fail" else None,
                cleanup_ok=case not in {"cleanup_fail", "main_changed"},
                unchanged=case != "main_changed",
            )
            if case == "isolated_drift":
                seen_load: list[int] = []
                mp.setattr(
                    runner,
                    "load_mutation_manifest",
                    lambda _r: (
                        seen_load.append(1),
                        manifest
                        if len(seen_load) == 1
                        else replace(manifest, manifest_id="drifted"),
                    )[1],
                )
            elif case == "scratch_oserror":
                orig_create = runner.create_private_dir
                mp.setattr(
                    runner,
                    "create_private_dir",
                    lambda p, name, **kw: (
                        _raise(OSError("no"))()
                        if name.endswith("-tmp")
                        else orig_create(p, name, **kw)
                    ),
                )
            res = _authorized_run(sub, SUBJECT)
            assert res.reason_code == exp and all(
                p.reason_code == "MUTATION_NOT_EXECUTED" for p in res.probes[1:]
            )
            if case in {"cleanup_unknown_b", "cleanup_unknown_m"}:
                assert len(attempts) == 1 and attempts[0].exists() and removed == []


def test_preflight_errors_clean_workspace_and_override_on_cleanup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases = (
        (OSError("h"), True, "MUTATION_WORKSPACE_INVALID"),
        (
            ContractError("s", code="MUTATION_SUBJECT_INVALID"),
            False,
            "MUTATION_WORKTREE_CLEANUP_FAILED",
        ),
    )
    if os.name != "nt":
        os.chmod(tmp_path, 0o700)
    for idx, (failure, cleanup_ok, expected) in enumerate(cases):
        ws = tmp_path / f"aiflow-mutation-unit-preflight-{idx}"
        ws.mkdir(mode=0o700)
        cleaned: list[tuple[Path, Path]] = []

        def make_ws(w: Path = ws) -> tuple[process_runner.PinnedDir, process_runner.PinnedDir]:
            return process_runner.pin_existing_dir(w), process_runner.pin_existing_dir(tmp_path)

        monkeypatch.setattr(
            runner, "load_mutation_manifest", lambda _r: load_mutation_manifest(ROOT)
        )
        monkeypatch.setattr(runner, "_create_pinned_workspace_root", make_ws)
        monkeypatch.setattr(runner, "_validate_subject", _raise(failure))
        monkeypatch.setattr(
            runner,
            "_cleanup_workspace_root",
            lambda w, h=None, p=None, c=cleaned, ok=cleanup_ok: (
                c.append((p.path, w.path)) is None and ok
            ),
        )
        _err(lambda: _authorized_run(tmp_path, SUBJECT), expected)
        assert cleaned == [(tmp_path, ws)]

    # Existing hooks entry during preflight preserves existing dir and ws without deleting either.
    ws_pre = tmp_path / "aiflow-mutation-unit-hooks-exists"
    ws_pre.mkdir(mode=0o700)
    existing_hooks = ws_pre / "hooks"
    existing_hooks.mkdir()
    marker = existing_hooks / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    monkeypatch.setattr(
        runner,
        "_create_pinned_workspace_root",
        lambda: (
            process_runner.pin_existing_dir(ws_pre),
            process_runner.pin_existing_dir(tmp_path),
        ),
    )
    monkeypatch.setattr(runner, "_cleanup_workspace_root", lambda *_a: pytest.fail("must preserve"))
    _err(lambda: _authorized_run(tmp_path, SUBJECT), "MUTATION_WORKSPACE_INVALID")
    assert marker.read_text("utf-8") == "keep"


def test_protocol_classification_and_rejection_contracts() -> None:
    case_name, exc, anchor, semantic = protocol.SIGNATURES["MUT-V2-002"]
    rep = _synthetic_report("MUT-V2-002")

    def cls_rep(r: dict[str, Any], ec: int, base: bool = False) -> str:
        return protocol.classify_report(
            r, mutation_id="MUT-V2-002", target_sha256="a" * 64, exit_code=ec, baseline=base
        )

    for ec, base, exp in ((0, True, "passed"), (0, False, "survived")):
        assert cls_rep(rep, ec, base) == exp
    next(c for c in rep["cases"] if c["case"] == case_name).update(
        call="failed", failure={"exception": exc, "anchor": anchor, "semantic": semantic}
    )
    for ec, exp in ((1, "killed"), (0, "unverified")):
        assert cls_rep(rep, ec) == exp
    for fault in ("setup", "teardown", "reference", "duplicate_case", "target"):
        bad = _synthetic_report("MUT-V2-002")
        if fault in {"duplicate_case", "target"}:
            if fault == "duplicate_case":
                bad["cases"][1]["case"] = "blank"
            else:
                bad["imports"]["target_sha256"] = _DIGEST
            with pytest.raises(ValueError):
                protocol.parse_report(protocol.encode_report(bad), "MUT-V2-002", "a" * 64)
            continue
        t = bad["cases"][1]
        t.update(
            call="failed",
            failure={"exception": "assertion_error", "anchor": anchor, "semantic": semantic},
        )
        if fault == "setup":
            t.update(setup="failed", call="notrun", failure=None)
        elif fault == "teardown":
            t["teardown"] = "failed"
        else:
            bad["imports"]["reference_ok"] = False
        assert cls_rep(bad, 1) == "unverified"
    with pytest.raises(ValueError):
        protocol.parse_report(
            protocol.encode_report(_synthetic_report("MUT-V2-001")) + b" ", "MUT-V2-001", "a" * 64
        )


def test_reporter_failure_tokens_and_file_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    det = tmp_path / "test_detector.py"
    det.write_bytes(b"# d\nassert True\n")
    monkeypatch.setattr(reporter, "_PYTEST", pytest)
    for mid, ln, err, exp in (
        (
            "MUT-V2-001",
            206,
            PolicyError("safe", code="POLICY_CHECK_REFERENCE_INVALID"),
            ("policy_error", "policy_valid", "policy_check_reference_invalid"),
        ),
        (
            "MUT-V2-002",
            1004,
            AssertionError("V2 rejection must happen before plan parsing or runner start"),
            ("assertion_error", "actor_unexpected", "actor_sentinel"),
        ),
        (
            "MUT-V2-005",
            164,
            pytest.fail.Exception("DID NOT RAISE ContractError"),
            ("pytest_failed", "snapshot_raises", "missing_contract_error"),
        ),
    ):
        entry = SimpleNamespace(path=det, lineno=ln - 1)
        codes = (
            type(pytest.raises(ContractError)).__exit__.__code__,
            type(pytest.fail).__call__.__code__,
        )
        trace = [entry] + (
            [
                SimpleNamespace(
                    path=tmp_path / "pi.py",
                    lineno=0,
                    frame=SimpleNamespace(code=SimpleNamespace(raw=c)),
                )
                for c in codes
            ]
            if mid == "MUT-V2-005"
            else []
        )
        exc = SimpleNamespace(value=err, traceback=trace)
        fail = reporter._failure(mid, None, SimpleNamespace(excinfo=exc), det)
        assert (fail["exception"], fail["anchor"], fail["semantic"]) == exp
        entry.lineno += -1 if mid == "MUT-V2-002" else 1
        assert (
            reporter._failure(mid, None, SimpleNamespace(excinfo=exc), det)["anchor"] == "unknown"
        )
    (tmp_path / "tests").mkdir()
    tfile = tmp_path / "tests/test_detector.py"
    tfile.touch()
    assert reporter._safe_file(tmp_path, "tests/test_detector.py") == tfile
    with pytest.raises(ValueError, match="invalid controlled file"):
        reporter._safe_file(tmp_path, "tests")


@pytest.mark.parametrize("mutation_id", ("MUT-V2-001", "MUT-V2-002"))
def test_reporter_checks_target_and_direct_import_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation_id: str
) -> None:
    def make_mod(name: str, rel: str, code: str = "") -> ModuleType:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# s\n", "utf-8")
        m = ModuleType(name)
        m.__file__ = str(p)
        if code:
            exec(compile(code, str(p), "exec"), m.__dict__)
        return m

    c = list(reporter._CONTRACTS[mutation_id])
    pkg, errs = (
        make_mod("aiflow", "src/aiflow/__init__.py"),
        make_mod("aiflow.errors", "src/aiflow/errors.py"),
    )
    errs.PolicyError = type("PolicyError", (Exception,), {})
    errs.ContractError = type("ContractError", (Exception,), {})
    mod = make_mod(c[4], c[3], f"def {c[5]}():\n    pass\n")
    d_mod = make_mod("test_detector", c[0], f"def {c[2]}():\n    pass\n")
    det, tgt = Path(d_mod.__file__), Path(mod.__file__)  # type: ignore[arg-type]
    c[1] = reporter._test_digest(det)
    monkeypatch.setattr(reporter, "_CONTRACTS", {**reporter._CONTRACTS, mutation_id: tuple(c)})
    mods = {"aiflow": pkg, "aiflow.errors": errs, c[4]: mod}
    if mutation_id == "MUT-V2-002":
        helpers = ("create_repository", "start", "make_ready", "commit_all")
        svc = make_mod("aiflow.verification_service", "src/aiflow/verification_service.py")
        hlp = make_mod(
            "test_begin_close_commands",
            "tests/integration/test_begin_close_commands.py",
            "".join(f"def {n}():\n    pass\n" for n in helpers),
        )
        sup = make_mod("tests._support", "tests/_support.py", "def run_git():\n    pass\n")
        svc.validate_verifier_actor = getattr(mod, c[5])
        for n in helpers:
            setattr(d_mod, n, getattr(hlp, n))
        d_mod.run_git, d_mod.verification_service, d_mod.ContractError = (
            sup.run_git,
            svc,
            errs.ContractError,
        )
        mods.update({svc.__name__: svc, hlp.__name__: hlp, sup.__name__: sup})
    else:
        setattr(d_mod, c[5], getattr(mod, c[5]))
        d_mod.PolicyError = errs.PolicyError
    monkeypatch.setattr(reporter, "sys", SimpleNamespace(modules=mods))
    cf, ini = make_mod("conftest", "tests/conftest.py"), tmp_path / "pyproject.toml"
    ini.write_text("# s\n", "utf-8")
    cfg = SimpleNamespace(
        rootpath=tmp_path, inipath=ini, pluginmanager=SimpleNamespace(get_plugins=lambda: {cf})
    )
    item = SimpleNamespace(module=d_mod, obj=getattr(d_mod, c[2]), config=cfg)
    dig = hashlib.sha256(tgt.read_bytes()).hexdigest()
    assert reporter._reference_ok(mutation_id, tmp_path, dig, item)
    setattr(pkg, "__file__", None)
    assert not reporter._reference_ok(mutation_id, tmp_path, dig, item)


def test_process_adapter_requires_complete_child_and_channel_observations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, completed_job_receipt: dict[str, object]
) -> None:
    from aiflow.process_runner import NodeProcessResult

    data = protocol.encode_report(_synthetic_report("MUT-V2-001"))
    lc = _clean_lc(data, 1)
    faults = [
        None,
        *"stderr timed_out cleanup_unknown no_receipt incomplete_report early_stop".split(),
        "created_suspended",
    ]
    for fault in faults:
        receipt = dict(completed_job_receipt)
        res = NodeProcessResult(1, False, data, b"", False, False, "confirmed", False, receipt)
        patches = {
            "stderr": dict(stderr=b"unexpected"),
            "timed_out": dict(timed_out=True),
            "cleanup_unknown": dict(cleanup="unknown"),
            "no_receipt": dict(receipt=None),
            "incomplete_report": dict(returncode=2, stdout=b""),
            "early_stop": dict(returncode=protocol.EARLY_STOP_EXIT_CODE, stdout=b""),
        }
        if fault in receipt:
            receipt[fault] = not receipt[fault]
        elif fault in patches:
            res = replace(res, **patches[fault])
        with monkeypatch.context() as mp:
            mp.setattr(process, "run_node_process", lambda *_a, r=res, **_kw: r)
            out = process.run_bounded_process(
                [sys.executable, "synthetic.py"],
                cwd=tmp_path,
                env={},
                timeout_seconds=60,
                max_output_bytes=16384,
            )
            if fault is None:
                assert out.reason is None and out.report == data and out.lifecycle == lc
            else:
                assert out.reason is not None and out.report is None


def test_report_requires_one_complete_pytest_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reporter, "_PYTEST", pytest)
    monkeypatch.setattr(reporter, "_reference_ok", lambda *_a: True)
    faults = [
        None,
        *"missing_collection missing_sessionfinish missing_call failed_setup unknown_node".split(),
    ]
    for fault in faults:
        inst = reporter._Reporter("MUT-V2-001", tmp_path, "a" * 64)
        item, stopped_setup = (
            SimpleNamespace(nodeid=next(iter(inst.nodes))),
            fault == "failed_setup",
        )
        session = SimpleNamespace(items=[item])

        def session_report() -> dict[str, Any]:
            if fault != "missing_collection":
                inst.pytest_collection_finish(session)
            phases = (
                ["setup", "teardown"]
                if (fault == "missing_call" or stopped_setup)
                else ["setup", "call", "teardown"]
            )
            if fault == "unknown_node":
                item.nodeid = "uncollected"
            for ph in phases:
                hook = inst.pytest_runtest_makereport(item, SimpleNamespace(excinfo=None, when=ph))
                next(hook)
                ev = SimpleNamespace(
                    nodeid=item.nodeid,
                    outcome="failed" if (ph == "setup" and stopped_setup) else "passed",
                    when=ph,
                )
                with pytest.raises(StopIteration):
                    hook.send(SimpleNamespace(get_result=lambda r=ev: r))
            if fault != "missing_sessionfinish":
                inst.pytest_sessionfinish(session, 1 if stopped_setup else 0)
            return inst.report()

        if fault is not None:
            with pytest.raises((ValueError, pytest.exit.Exception)):
                session_report()
            assert inst.stopped_before_call() is stopped_setup
        else:
            assert (
                protocol.classify_report(
                    session_report(),
                    mutation_id="MUT-V2-001",
                    target_sha256="a" * 64,
                    exit_code=0,
                    baseline=True,
                )
                == "passed"
            )


def test_reporter_cli_partial_collection_and_unmodified_detectors(
    tmp_path: Path, manifest: MutationManifest, monkeypatch: pytest.MonkeyPatch
) -> None:
    det = next(m for m in manifest.mutations if m.mutation_id == "MUT-V2-002")
    sess = SimpleNamespace(
        items=[SimpleNamespace(nodeid=f"{det.expected_detector}[ -VERIFIER_ACTOR_REQUIRED]")]
    )
    monkeypatch.setattr(reporter, "_PYTEST", pytest)
    with pytest.raises(pytest.exit.Exception, match="invalid detector collection"):
        reporter._Reporter(det.mutation_id, tmp_path, "a" * 64).pytest_collection_finish(sess)
    decl = manifest.mutations[0]
    dig = hashlib.sha256((ROOT / decl.target).read_bytes()).hexdigest()
    for args, stdin_b in (
        (["unknown", str(ROOT), dig], None),
        ([decl.mutation_id, str(ROOT), dig], b"unexpected"),
    ):
        res = _run_reporter(tmp_path, args, stdin_bytes=stdin_b)
        assert (res.returncode, res.stdout, res.stderr) == (2, b"", b"")


@pytest.mark.skipif(not _FIXED_DETECTOR, reason="fixed native detector environment")
@pytest.mark.parametrize("index", range(5))
def test_reporter_records_each_node_of_the_unmodified_detector(
    tmp_path: Path, manifest: MutationManifest, index: int
) -> None:
    decl = manifest.mutations[index]
    dig = hashlib.sha256((ROOT / decl.target).read_bytes()).hexdigest()
    res = _run_reporter(tmp_path, [decl.mutation_id, str(ROOT), dig])
    rep = protocol.parse_report(res.stdout, decl.mutation_id, dig)
    assert res.returncode == 0 and res.stderr == b""
    assert [c["case"] for c in rep["cases"]] == (
        ["blank", "same_actor"] if index == 1 else ["only"]
    )
    assert (
        protocol.classify_report(
            rep, mutation_id=decl.mutation_id, target_sha256=dig, exit_code=0, baseline=True
        )
        == "passed"
    )


def test_process_preflight_and_budget_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, completed_job_receipt: dict[str, object]
) -> None:
    from aiflow.process_runner import NodeProcessResult

    monkeypatch.setattr(process, "run_node_process", _raise(AssertionError("unexpected child")))
    assert (
        process.run_bounded_process(
            [sys.executable], cwd=tmp_path, env={}, timeout_seconds=60, max_output_bytes=0
        ).reason
        == "invalid_input"
    )
    with monkeypatch.context() as mp:
        mp.setattr(process, "sys", SimpleNamespace(platform="linux"))
        mp.setattr(process.sysconfig, "get_platform", lambda: "linux-x86_64")
        _err(
            lambda: process.preflight_mutation_runtime(tmp_path, {}),
            "MUTATION_EVIDENCE_INPUT_MISMATCH",
        )
    monkeypatch.setattr(
        process, "sys", SimpleNamespace(platform="win32", executable=sys.executable)
    )
    monkeypatch.setattr(process.sysconfig, "get_platform", lambda: "win-amd64")
    base = NodeProcessResult(
        0, False, b"3.11 9.1.1", b"", False, False, "confirmed", False, completed_job_receipt
    )
    for fault in (None, "wrong_version", "not_started"):
        res = base
        if fault == "wrong_version":
            res = replace(base, stdout=b"3.11 9.1.0")
        elif fault == "not_started":
            res = replace(
                base,
                returncode=None,
                stdout=b"",
                cleanup="not_started",
                execution_error=True,
                receipt=None,
            )
        monkeypatch.setattr(process, "run_node_process", lambda *_a, r=res, **_kw: r)
        if fault is None:
            process.preflight_mutation_runtime(tmp_path, {"PATH": "fixed"})
        else:
            _err(
                lambda: process.preflight_mutation_runtime(tmp_path, {"PATH": "fixed"}),
                "MUTATION_EVIDENCE_INPUT_MISMATCH",
            )


def _init_mini_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    cf = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, creationflags=cf)
    subprocess.run(
        ["git", "config", "user.email", "t@e.st"], cwd=repo, check=True, creationflags=cf
    )
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True, creationflags=cf)
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True, creationflags=cf)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True, creationflags=cf)
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True, creationflags=cf
    ).strip()


def test_live_worktree_owned_lifecycle_freeze_unregister_and_cleanup(tmp_path: Path) -> None:
    """Live Git: pre-create wt, own registration, admin_pin, clear tree, freeze ws, unregister."""
    repo = tmp_path / "repo"
    sha = _init_mini_git_repo(repo)
    ws_parent = tmp_path / "ws_parent"
    ws_parent.mkdir(mode=0o700)
    with (
        process_runner.pin_existing_dir(ws_parent) as parent_pin,
        process_runner.create_private_dir(
            ws_parent, "aiflow-mutation-", random_suffix=True, allow_write_dac=True
        ) as ws_pin,
        process_runner.create_private_dir(ws_pin.path, "hooks", random_suffix=False) as hooks_pin,
    ):
        pre = {r.path_canon for r in runner._parse_worktree_list(repo, hooks_pin.path)}
        wt_path = runner._validated_child(ws_pin.path, "MUT-V2-001")
        with process_runner.create_private_dir(ws_pin.path, wt_path.name) as wt_pin:
            spawned: list[bool] = []
            admin_pin, wt_c, wt_git_c, tampered, failed, revoked = runner._create_detached_worktree(
                repo,
                hooks_pin.path,
                wt_path,
                sha,
                ws_pin=ws_pin,
                wt_pin=wt_pin,
                pre_worktrees=pre,
                on_add_spawn=lambda: spawned.append(True),
            )
            assert spawned == [True] and not tampered and not failed and not revoked
            assert admin_pin is not None and wt_c is not None and wt_git_c is not None
            try:
                ro = wt_path / "ro.txt"
                ro.write_text("ro", encoding="utf-8")
                ro.chmod(stat.S_IREAD)
                cf, pw, tm, ret = runner._cleanup_owned_worktree(
                    repo, hooks_pin, ws_pin, wt_path, wt_pin, admin_pin, wt_c, wt_git_c
                )
                assert (cf, pw, tm, ret) == (False, False, False, None)
                assert not wt_path.exists()
                assert not runner._worktree_is_registered(repo, hooks_pin.path, wt_c)
            finally:
                admin_pin.close()
        assert runner._cleanup_workspace_root(ws_pin, hooks_pin, parent_pin)
        assert not ws_pin.path.exists()


def test_worktree_cleanup_safety_edges_and_snapshot_tampering_latches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: MutationManifest
) -> None:
    """Cover REV-0006/0007/0008/0009 safety edges: owned_registration=False non-empty,
    Case 3 unexpected disappearance/link tamper, admin inode reuse, CAP_DAC_OVERRIDE,
    post-rmdir tampering, post-freeze-fail wt recreation, gitdir rewrite during snapshot,
    disappearing replacement, and baseline worktree drift."""
    repo = tmp_path / "repo"
    sha = _init_mini_git_repo(repo)
    ws_parent = tmp_path / "ws_parent"
    ws_parent.mkdir(mode=0o700)

    # 1. owned_registration == False: non-empty wt preserved via require_empty=True
    with (
        process_runner.pin_existing_dir(ws_parent),
        process_runner.create_private_dir(
            ws_parent, "ws-unowned-", random_suffix=True, allow_write_dac=True
        ) as ws_pin,
        process_runner.create_private_dir(ws_pin.path, "hooks") as hooks_pin,
    ):
        decl = manifest.mutations[0]
        mats = {p: b"s" for p in runner._controlled_paths(manifest)}
        git_removes: list[Any] = []

        def fake_create_fail(_r: Path, _h: Path, wt: Path, *_a: Any, **_k: Any) -> Any:
            (wt / ".git").write_text("gitdir: /other/admin\n", encoding="utf-8")
            raise runner.MutationRunError("MUTATION_WORKTREE_CREATE_FAILED")

        with monkeypatch.context() as mp:
            mp.setattr(runner, "_create_detached_worktree", fake_create_fail)
            mp.setattr(runner, "_parse_worktree_list", lambda *_a: [])
            mp.setattr(runner, "_git", lambda *a, **k: git_removes.append(a) or _cp(a))
            probe, rsn, c_unk, c_fail, p_ws, tampered, ret = runner._run_one_mutation(
                repo, hooks_pin, ws_pin, sha, manifest, mats, decl
            )
            assert rsn == "MUTATION_WORKTREE_CREATE_FAILED" and not c_unk
            assert c_fail and p_ws and ret is None and git_removes == []
            assert (ws_pin.path / decl.mutation_id / ".git").is_file()

        # Pre-existing wt dir rejected without deleting existing contents
        decl2 = manifest.mutations[1]
        pre_wt = ws_pin.path / decl2.mutation_id
        pre_wt.mkdir()
        (pre_wt / "keep.txt").write_text("keep", encoding="utf-8")
        with monkeypatch.context() as mp:
            mp.setattr(runner, "_parse_worktree_list", lambda *_a: [])
            probe2, rsn2, _, c_fail2, p_ws2, _, ret2 = runner._run_one_mutation(
                repo, hooks_pin, ws_pin, sha, manifest, mats, decl2
            )
            assert rsn2 == "MUTATION_WORKTREE_CREATE_FAILED" and c_fail2 and p_ws2 and ret2 is None
            assert (pre_wt / "keep.txt").read_text("utf-8") == "keep"

    # 2. Case 3: unexpected wt disappearance or tampered .git link -> no remove_owned_tree, no Git!
    with (
        process_runner.create_private_dir(
            ws_parent, "ws-case3-", random_suffix=True, allow_write_dac=True
        ) as ws_pin,
        process_runner.create_private_dir(ws_pin.path, "hooks") as hooks_pin,
    ):
        pre = {r.path_canon for r in runner._parse_worktree_list(repo, hooks_pin.path)}
        wt_path = runner._validated_child(ws_pin.path, "MUT-C3")
        with process_runner.create_private_dir(ws_pin.path, wt_path.name) as wt_pin:
            admin_pin, wt_c, wt_git_c, _, failed, _ = runner._create_detached_worktree(
                repo, hooks_pin.path, wt_path, sha, ws_pin=ws_pin, wt_pin=wt_pin, pre_worktrees=pre
            )
            assert not failed and admin_pin is not None and wt_c and wt_git_c
            try:
                # Tamper wt/.git so wt_pin is still valid but bidirectional link fails!
                (wt_path / ".git").unlink()
                (wt_path / ".git").write_text("gitdir: /tampered/admin\n", encoding="utf-8")
                with monkeypatch.context() as mp:
                    mp.setattr(
                        runner, "remove_owned_tree", lambda *_a, **_k: pytest.fail("no rmtree")
                    )
                    mp.setattr(runner, "_git", lambda *_a, **_k: pytest.fail("no git unregister"))
                    cf, pw, tm, ret = runner._cleanup_owned_worktree(
                        repo, hooks_pin, ws_pin, wt_path, wt_pin, admin_pin, wt_c, wt_git_c
                    )
                    assert cf and pw and not tm and ret is not None and not ret.expect_absent

                # Unexpected wt disappearance (verify_owned_child_dir -> None) -> Case 3, no Git!
                with monkeypatch.context() as mp:
                    mp.setattr(runner, "verify_owned_child_dir", lambda *_a, **_k: None)
                    mp.setattr(
                        runner, "remove_owned_tree", lambda *_a, **_k: pytest.fail("no rmtree")
                    )
                    mp.setattr(runner, "_git", lambda *_a, **_k: pytest.fail("no git unregister"))
                    cf2, pw2, tm2, ret2 = runner._cleanup_owned_worktree(
                        repo, hooks_pin, ws_pin, wt_path, wt_pin, admin_pin, wt_c, wt_git_c
                    )
                    assert cf2 and pw2 and not tm2 and ret2 is not None and not ret2.expect_absent
            finally:
                admin_pin.close()
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt_path)],
            cwd=repo,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    # 3. POSIX CAP_DAC_OVERRIDE & euid==0 & unreadable /proc/self/status -> freeze fails closed!
    with monkeypatch.context() as mp:
        mp.setattr(runner, "os", SimpleNamespace(name="posix", geteuid=lambda: 0))
        assert runner._posix_can_enforce_readonly_dir() is False
        mp.setattr(runner, "os", SimpleNamespace(name="posix", geteuid=lambda: 1000))
        mp.setattr(runner, "sys", SimpleNamespace(platform="linux"))
        mp.setattr(
            runner.Path, "read_text", lambda *_a, **_k: "Name:\tpy\nCapEff:\t0000000000000002\n"
        )
        assert runner._posix_can_enforce_readonly_dir() is False
        mp.setattr(
            runner.Path, "read_text", lambda *_a, **_k: "Name:\tpy\nCapEff:\t0000000000000000\n"
        )
        assert runner._posix_can_enforce_readonly_dir() is True
        mp.setattr(runner.Path, "read_text", _raise(OSError("no proc")))
        assert runner._posix_can_enforce_readonly_dir() is False

    # 4. POSIX admin same-path same-inode replacement (st_nlink == 0 on admin_pin.fd) -> False!
    fake_admin = process_runner.PinnedDir(Path("/fake/admin"), (1, 55), fd=77)
    with monkeypatch.context() as mp:
        mp.setattr(
            runner,
            "os",
            SimpleNamespace(
                name="posix",
                fspath=str,
                fstat=lambda _fd: SimpleNamespace(
                    st_dev=1, st_ino=55, st_mode=stat.S_IFDIR | 0o700, st_nlink=0
                ),
                lstat=lambda _p: SimpleNamespace(
                    st_dev=1, st_ino=55, st_mode=stat.S_IFDIR | 0o700, st_nlink=2
                ),
            ),
        )
        assert runner._verify_owned_worktree_admin(fake_admin, "/fake/wt/.git") is False

    # 5. Orchestrator end-to-end latching tests (REV-0007/0008/0009):
    #    (a) on_tampering fired during remove_owned_tree (even if new wt vanishes before return)
    #    (b) entry recreated in frozen check with unchanged admin & gitdir
    #    (c) freeze fails -> expect_absent=True -> empty wt recreated before final snapshot
    #    (d) freeze fails -> expect_absent=True -> ONLY gitdir rewritten during _snapshot_main_tree
    #    (e) observed admin replacement disappears before final snapshot (list matches baseline!)
    #    (f) baseline worktree HEAD drift with cleanup fail vs clean retained deduction
    for scenario in (
        "post_rmdir_on_tampering",
        "frozen_entry_reappeared",
        "freeze_fail_recreated_before_snapshot",
        "freeze_fail_gitdir_rewritten_during_snapshot",
        "admin_replaced_then_disappeared",
        "baseline_wt_head_changed",
        "clean_retained_deduction",
    ):
        sub = tmp_path / f"sc-{scenario}"
        sub.mkdir(mode=0o700)
        ws = sub / "aiflow-mutation-sc"
        ws.mkdir(mode=0o700)
        adm = sub / "admin-sc"
        adm.mkdir(mode=0o700)
        wt_path = ws / manifest.mutations[0].mutation_id
        wt_git_c = process_runner._canon_path(
            Path(process_runner._canon_path(ws, strict=True)) / wt_path.name / ".git", strict=False
        )
        wt_c = process_runner._canon_path(
            Path(process_runner._canon_path(ws, strict=True)) / wt_path.name, strict=False
        )
        (adm / "gitdir").write_text(wt_git_c, encoding="utf-8")
        base_wt_raw = f"worktree {sub}\nHEAD {SUBJECT}\nbranch refs/heads/main\n".encode()
        retained_wt_raw = base_wt_raw + f"\nworktree {wt_path}\nHEAD {SUBJECT}\ndetached\n".encode()
        drifted_wt_raw = (
            f"worktree {sub}\nHEAD {'b' * 40}\nbranch refs/heads/main\n\n"
            f"worktree {wt_path}\nHEAD {SUBJECT}\ndetached\n"
        ).encode()
        mats = {p: b"s" for p in runner._controlled_paths(manifest)}
        snap_calls = [0]

        def make_snap(_r: Path, _h: Path, _paths: Any, sc: str = scenario) -> runner._MainSnapshot:
            snap_calls[0] += 1
            if snap_calls[0] == 1:
                return runner._MainSnapshot(b"", base_wt_raw, ())
            if sc == "freeze_fail_gitdir_rewritten_during_snapshot":
                # Simulate gitdir rewrite AFTER worktree list sampling, during digest phase!
                (adm / "gitdir").write_text(str(sub / "other/.git"), encoding="utf-8")
                return runner._MainSnapshot(b"", retained_wt_raw, ())
            if sc == "admin_replaced_then_disappeared":
                # Replaced registration disappeared before final snapshot -> matches baseline!
                return runner._MainSnapshot(b"", base_wt_raw, ())
            if sc == "baseline_wt_head_changed":
                return runner._MainSnapshot(b"", drifted_wt_raw, ())
            return runner._MainSnapshot(b"", retained_wt_raw, ())

        with monkeypatch.context() as mp:
            adm_pin = process_runner.pin_existing_dir(adm)
            mp.setattr(runner, "load_mutation_manifest", lambda _r: manifest)
            mp.setattr(
                runner,
                "_create_pinned_workspace_root",
                lambda w=ws, s=sub: (
                    process_runner.pin_existing_dir(w),
                    process_runner.pin_existing_dir(s),
                ),
            )
            mp.setattr(runner, "_validate_subject", lambda *_a: None)
            mp.setattr(runner, "_assert_controlled_paths_at_subject", lambda *_a: None)
            mp.setattr(runner, "assert_no_checkout_filters", lambda *_a: None)
            mp.setattr(runner, "subject_materials", lambda *_a: mats)
            mp.setattr(runner, "checkout_matches_materials", lambda *_a: True)
            mp.setattr(runner, "material_file_matches", lambda *_a: True)
            mp.setattr(runner, "loaded_engine_matches", lambda *_a: True)
            mp.setattr(runner, "_digest", lambda *_a: "a" * 64)
            mp.setattr(runner, "mutation_bytes", lambda *_a: b"m")
            mp.setattr(runner, "_parse_worktree_list", lambda *_a: [])
            mp.setattr(runner, "_snapshot_main_tree", make_snap)
            mp.setattr(
                runner,
                "_run_phase",
                lambda *_a, baseline=True, **_k: (
                    0 if baseline else 1,
                    False,
                    1,
                    None,
                    b"r",
                    None,
                ),
            )
            mp.setattr(runner, "_apply_mutation", lambda *_a: None)

            def fake_create(
                _r: Path, _h: Path, p: Path, _s: str, **_k: Any
            ) -> tuple[Any, str, str, bool, bool, bool]:
                (p / ".git").write_text(f"gitdir: {adm}\n", encoding="utf-8")
                return adm_pin, wt_c, wt_git_c, False, False, False

            mp.setattr(runner, "_create_detached_worktree", fake_create)

            if scenario == "post_rmdir_on_tampering":
                real_rm = runner.remove_owned_tree

                def tamper_rm(
                    parent: Path, path: Path, *, on_tampering: Any = None, **kw: Any
                ) -> bool:
                    if path == wt_path:
                        real_rm(parent, path, **kw)
                        if on_tampering is not None:
                            on_tampering()  # observed new wt that vanished before return!
                        return False
                    return real_rm(parent, path, **kw)

                mp.setattr(runner, "remove_owned_tree", tamper_rm)
            elif scenario == "frozen_entry_reappeared":
                orig_freeze = runner._freeze_ws_for_unregister

                def recreate_on_freeze(ws_p: Any) -> bool:
                    wt_path.mkdir()  # recreate empty wt while admin & gitdir stay UNCHANGED!
                    return orig_freeze(ws_p)

                mp.setattr(runner, "_freeze_ws_for_unregister", recreate_on_freeze)
            elif scenario == "freeze_fail_recreated_before_snapshot":
                mp.setattr(runner, "_freeze_ws_for_unregister", lambda _w: False)
                orig_snap = make_snap

                def recreate_before_snap(*a: Any) -> runner._MainSnapshot:
                    if snap_calls[0] >= 1 and not wt_path.exists():
                        wt_path.mkdir()  # recreated in writable ws after freeze-fail check!
                    return orig_snap(*a)

                mp.setattr(runner, "_snapshot_main_tree", recreate_before_snap)
            elif scenario in {
                "freeze_fail_gitdir_rewritten_during_snapshot",
                "baseline_wt_head_changed",
                "clean_retained_deduction",
            }:
                mp.setattr(runner, "_freeze_ws_for_unregister", lambda _w: False)
            elif scenario == "admin_replaced_then_disappeared":
                orig_verify = runner._verify_owned_worktree_admin
                calls_adm = [0]

                def fail_admin_once(pin: Any, exp: str) -> bool:
                    calls_adm[0] += 1
                    if calls_adm[0] >= 2:
                        return False
                    return orig_verify(pin, exp)

                mp.setattr(runner, "_verify_owned_worktree_admin", fail_admin_once)
                mp.setattr(runner, "_freeze_ws_for_unregister", lambda _w: False)

            res = _authorized_run(sub, SUBJECT)
            if scenario == "clean_retained_deduction":
                assert (
                    res.main_tree_unchanged is True
                    and res.reason_code == "MUTATION_WORKTREE_CLEANUP_FAILED"
                )
            else:
                assert (
                    res.main_tree_unchanged is False
                    and res.reason_code == "MUTATION_MAIN_TREE_CHANGED"
                ), (scenario, res.main_tree_unchanged, res.reason_code)
            adm_pin.close()


def test_mutation_runner_extra_branches_git_freeze_and_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _git timeout/CalledProcessError, POSIX freeze/unfreeze & dir_fd read,
    _establish_owned_worktree_registration rejections, and failed unregister branches."""
    hooks = tmp_path / "hooks"
    hooks.mkdir()

    # 1. _git timeout kills process & re-raises; non-zero exit raises CalledProcessError.
    killed: list[bool] = []

    class _TimeoutPopen:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            self.returncode = 1

        def communicate(
            self, input: bytes | None = None, timeout: float | None = None
        ) -> tuple[bytes, bytes]:
            if timeout is not None:
                raise subprocess.TimeoutExpired(["git"], timeout)
            return (b"", b"killed")

        def kill(self) -> None:
            killed.append(True)

    with monkeypatch.context() as mp:
        mp.setattr(runner.subprocess, "Popen", _TimeoutPopen)
        with pytest.raises(subprocess.TimeoutExpired):
            runner._git(tmp_path, hooks, "status")
        assert killed == [True]

    class _FailPopen:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            self.returncode = 2

        def communicate(self, **_k: Any) -> tuple[bytes, bytes]:
            return (b"", b"err")

    with monkeypatch.context() as mp:
        mp.setattr(runner.subprocess, "Popen", _FailPopen)
        with pytest.raises(subprocess.CalledProcessError):
            runner._git(tmp_path, hooks, "status")
        assert runner._git(tmp_path, hooks, "status", check=False).returncode == 2
        # Missing hooks dir -> MUTATION_WORKSPACE_INVALID
        _err(
            lambda: runner._git(tmp_path, tmp_path / "no-hooks", "status"),
            "MUTATION_WORKSPACE_INVALID",
        )

    # 2. POSIX _read_single_link_regular_text(dir_fd=...) and freeze/unfreeze ws
    mode_box = [0o700]
    fake_px = SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        O_NOFOLLOW=0,
        O_CLOEXEC=0,
        fspath=str,
        open=lambda _n, _f, dir_fd=None: 55,
        fstat=lambda fd: SimpleNamespace(
            st_dev=1,
            st_ino=55,
            st_mode=(stat.S_IFREG | 0o600) if fd == 55 else (stat.S_IFDIR | mode_box[0]),
            st_nlink=1 if fd == 55 else 2,
        ),
        lstat=lambda _p: SimpleNamespace(
            st_dev=1, st_ino=55, st_mode=stat.S_IFDIR | 0o700, st_nlink=2
        ),
        read=lambda _fd, _n: b"/ws/wt/.git\n",
        close=lambda _fd: None,
        fchmod=lambda _fd, m: mode_box.__setitem__(0, m),
        geteuid=lambda: 1000,
    )
    with monkeypatch.context() as mp:
        mp.setattr(runner, "os", fake_px)
        mp.setattr(runner, "_posix_can_enforce_readonly_dir", lambda: True)
        mp.setattr(runner, "_canon_path", lambda p, strict=True: str(p).replace("\\", "/"))
        assert (
            runner._read_single_link_regular_text(Path("/a/gitdir"), dir_fd=10, name="gitdir")
            == "/ws/wt/.git\n"
        )
        adm_p = process_runner.PinnedDir(Path("/a"), (1, 55), fd=10)
        assert runner._verify_owned_worktree_admin(adm_p, "/ws/wt/.git") is True
        ws_p = process_runner.PinnedDir(Path("/ws"), (1, 55), fd=10)
        assert runner._freeze_ws_for_unregister(ws_p) is True and mode_box[0] == 0o500
        runner._unfreeze_ws(ws_p)
        assert mode_box[0] == 0o700
        ws_p._closed = True
        assert runner._freeze_ws_for_unregister(ws_p) is False
        runner._unfreeze_ws(ws_p)

    # 3. _parse_gitdir_target edge cases & Windows freeze without allow_write_dac
    assert runner._parse_gitdir_target(None, tmp_path, require_prefix=True) is None
    assert runner._parse_gitdir_target("notgitdir", tmp_path, require_prefix=True) is None
    assert runner._parse_gitdir_target("gitdir:   ", tmp_path, require_prefix=True) is None
    assert (
        runner._parse_gitdir_target("rel/admin", tmp_path, require_prefix=False)
        == tmp_path / "rel/admin"
    )
    assert runner._verify_wt_git_link(tmp_path / "missing.git", tmp_path) is False
    no_dac_pin = process_runner.PinnedDir(tmp_path, (1, 1), handle=123, allow_write_dac=False)
    dac_pin = process_runner.PinnedDir(tmp_path, (1, 1), handle=124, allow_write_dac=True)
    with monkeypatch.context() as mp:
        mp.setattr(runner, "os", _OsProxy(name="nt"))
        assert runner._freeze_ws_for_unregister(no_dac_pin) is False
        applied_sddl: list[tuple[int, str]] = []
        mp.setattr(runner, "_win_current_user_sid", lambda: "S-1-5-21-1000")
        mp.setattr(runner, "_win_set_protected_dacl", lambda h, s: applied_sddl.append((h, s)))
        assert runner._freeze_ws_for_unregister(dac_pin) is True
        assert applied_sddl and "D:P(D;;0x00000006;;;S-1-5-21-1000)" in applied_sddl[0][1]
        assert "0x001600A9" in applied_sddl[0][1]
        runner._unfreeze_ws(dac_pin)
        assert len(applied_sddl) == 2 and applied_sddl[1][1] == runner._win_private_dacl_sddl(
            "S-1-5-21-1000"
        )
        mp.setattr(runner, "_win_set_protected_dacl", _raise(OSError("dacl fail")))
        assert runner._freeze_ws_for_unregister(dac_pin) is False

    # 3b. Cross-OS NT _cleanup_owned_worktree closes admin_pin immediately before git remove
    nt_ws = tmp_path / "nt_ws_clean"
    nt_ws.mkdir(mode=0o700)
    nt_wt = nt_ws / "MUT-NT"
    nt_wt.mkdir(mode=0o700)
    nt_adm = tmp_path / "nt_adm"
    nt_adm.mkdir(mode=0o700)
    nt_wt_c = process_runner._canon_path(nt_wt, strict=True)
    nt_git_c = process_runner._canon_path(
        Path(process_runner._canon_path(nt_ws, strict=True)) / nt_wt.name / ".git", strict=False
    )
    (nt_adm / "gitdir").write_text(nt_git_c, encoding="utf-8")
    (nt_wt / ".git").write_text(f"gitdir: {nt_adm}\n", encoding="utf-8")
    with (
        process_runner.pin_existing_dir(nt_ws) as nt_ws_p,
        process_runner.pin_existing_dir(hooks) as nt_h_p,
        process_runner.pin_existing_dir(nt_wt) as nt_wt_p,
        process_runner.pin_existing_dir(nt_adm) as nt_adm_p,
    ):
        closed_before_git: list[bool] = []
        with monkeypatch.context() as mp:
            mp.setattr(runner, "os", _OsProxy(name="nt"))
            mp.setattr(
                runner, "verify_owned_child_dir", lambda *_a, **_k: ("dir", nt_wt_p.identity)
            )
            mp.setattr(runner, "_verify_owned_worktree_admin", lambda *_a: True)
            mp.setattr(runner, "_verify_wt_git_link", lambda *_a: True)
            mp.setattr(runner, "remove_owned_tree", lambda *_a, **_k: True)
            mp.setattr(runner, "_freeze_ws_for_unregister", lambda *_a: True)
            mp.setattr(runner, "_unfreeze_ws", lambda *_a: None)
            mp.setattr(runner, "verify_owned_child_absent", lambda *_a, **_k: True)
            mp.setattr(runner, "_worktree_is_registered", lambda *_a: False)

            def check_closed_git(_r: Path, _h: Path, *a: str, **_k: Any) -> Any:
                closed_before_git.append(nt_adm_p.is_closed)
                return _cp(a)

            mp.setattr(runner, "_git", check_closed_git)
            cf_nt, pw_nt, tm_nt, ret_nt = runner._cleanup_owned_worktree(
                tmp_path, nt_h_p, nt_ws_p, nt_wt, nt_wt_p, nt_adm_p, nt_wt_c, nt_git_c
            )
            assert (cf_nt, pw_nt, tm_nt, ret_nt) == (False, False, False, None)
            assert closed_before_git == [True]

    # 4. _cleanup_owned_worktree when git worktree remove --force fails
    repo = tmp_path / "repo_fail_rm"
    sha = _init_mini_git_repo(repo)
    ws_parent = tmp_path / "ws_fail_rm"
    ws_parent.mkdir(mode=0o700)
    with (
        process_runner.create_private_dir(
            ws_parent, "ws-", random_suffix=True, allow_write_dac=True
        ) as ws_pin,
        process_runner.create_private_dir(ws_pin.path, "hooks") as hooks_pin,
    ):
        pre = {r.path_canon for r in runner._parse_worktree_list(repo, hooks_pin.path)}
        wt_path = runner._validated_child(ws_pin.path, "MUT-RMFAIL")
        with process_runner.create_private_dir(ws_pin.path, wt_path.name) as wt_pin:
            admin_pin, wt_c, wt_git_c, _, failed, _ = runner._create_detached_worktree(
                repo, hooks_pin.path, wt_path, sha, ws_pin=ws_pin, wt_pin=wt_pin, pre_worktrees=pre
            )
            assert not failed and admin_pin is not None and wt_c and wt_git_c
            try:
                with monkeypatch.context() as mp:
                    mp.setattr(runner, "_git", _raise(subprocess.CalledProcessError(1, ["git"])))
                    cf, pw, tm, ret = runner._cleanup_owned_worktree(
                        repo, hooks_pin, ws_pin, wt_path, wt_pin, admin_pin, wt_c, wt_git_c
                    )
                    assert cf and pw and ret is None
            finally:
                admin_pin.close()
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt_path)],
            cwd=repo,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        # Also test _cleanup_workspace_root(None) -> True and hooks non-empty -> False
        assert runner._cleanup_workspace_root(None) is True
        (hooks_pin.path / "leftover").write_text("x", encoding="utf-8")
        assert runner._cleanup_workspace_root(ws_pin, hooks_pin) is False
        (hooks_pin.path / "leftover").unlink()
        assert runner._cleanup_workspace_root(ws_pin, hooks_pin) is True

    # 5. _read_single_link_regular_text rejections (multi-link, >64KiB, non-regular)
    reg = tmp_path / "big.txt"
    reg.write_bytes(b"x" * 70000)
    assert runner._read_single_link_regular_text(reg) is None
    hl1, hl2 = tmp_path / "hl1.txt", tmp_path / "hl2.txt"
    hl1.write_text("hi", encoding="utf-8")
    os.link(hl1, hl2)
    assert runner._read_single_link_regular_text(hl1) is None

    # 6. _posix_can_enforce_readonly_dir non-linux, malformed CapEff, missing CapEff
    with monkeypatch.context() as mp:
        mp.setattr(runner, "os", SimpleNamespace(name="posix", geteuid=lambda: 1000))
        mp.setattr(runner, "sys", SimpleNamespace(platform="darwin"))
        assert runner._posix_can_enforce_readonly_dir() is True
        mp.setattr(runner, "sys", SimpleNamespace(platform="linux"))
        mp.setattr(runner.Path, "read_text", lambda *_a, **_k: "CapEff:\tNOTHEX\n")
        assert runner._posix_can_enforce_readonly_dir() is False
        mp.setattr(runner.Path, "read_text", lambda *_a, **_k: "Name:\tpython\n")
        assert runner._posix_can_enforce_readonly_dir() is False

    # 7. _establish_owned_worktree_registration rejections & post-checkout tamper
    ws2 = tmp_path / "ws_est"
    ws2.mkdir(mode=0o700)
    wt2 = ws2 / "MUT-EST"
    wt2.mkdir(mode=0o700)
    (wt2 / ".git").write_text("gitdir: ../outside\n", encoding="utf-8")
    (wt2 / "extra.txt").write_text("extra", encoding="utf-8")
    with (
        process_runner.pin_existing_dir(ws2) as ws2_pin,
        process_runner.pin_existing_dir(wt2) as wt2_pin,
    ):
        wt2_c = process_runner._canon_path(wt2, strict=True)
        # Already in pre_worktrees -> None
        with monkeypatch.context() as mp:
            mp.setattr(
                runner,
                "_parse_worktree_list",
                lambda *_a: [runner._WorktreeRecord(b"", wt2_c, SUBJECT)],
            )
            assert (
                runner._establish_owned_worktree_registration(
                    tmp_path, hooks, ws2_pin, wt2, wt2_pin, SUBJECT, {wt2_c}
                )
                is None
            )
            # Extra file besides .git -> None
            assert (
                runner._establish_owned_worktree_registration(
                    tmp_path, hooks, ws2_pin, wt2, wt2_pin, SUBJECT, set()
                )
                is None
            )
            # Admin outside repo worktrees root -> None
            (wt2 / "extra.txt").unlink()
            outside = tmp_path / "outside_admin"
            outside.mkdir()
            (wt2 / ".git").write_text(f"gitdir: {outside}\n", encoding="utf-8")
            mp.setattr(runner, "_resolve_repo_worktrees_root", lambda *_a: tmp_path / "repo_wt")
            assert (
                runner._establish_owned_worktree_registration(
                    tmp_path, hooks, ws2_pin, wt2, wt2_pin, SUBJECT, set()
                )
                is None
            )
            # Post-add ownership None in _create_detached_worktree -> MutationRunError
            mp.setattr(runner, "_git", lambda _r, _h, *a, **_k: _cp(a))
            mp.setattr(runner, "_establish_owned_worktree_registration", lambda *_a: None)
            _err(
                lambda: runner._create_detached_worktree(
                    tmp_path,
                    hooks,
                    wt2,
                    SUBJECT,
                    ws_pin=ws2_pin,
                    wt_pin=wt2_pin,
                    pre_worktrees=set(),
                ),
                "MUTATION_WORKTREE_CREATE_FAILED",
                runner.MutationRunError,
            )
            # Post-checkout admin tampering returns (admin_pin, ..., tampered=True, failed=True)
            adm_dir = tmp_path / "adm_co"
            adm_dir.mkdir()
            adm_p = process_runner.pin_existing_dir(adm_dir)
            try:
                mp.setattr(
                    runner,
                    "_establish_owned_worktree_registration",
                    lambda *_a: (adm_p, wt2_c, wt2_c + "/.git"),
                )
                mp.setattr(runner, "assert_no_checkout_filters", lambda *_a: None)
                mp.setattr(runner, "_verify_owned_worktree_admin", lambda *_a: False)
                ap, wc, wgc, tm, fl, rev = runner._create_detached_worktree(
                    tmp_path,
                    hooks,
                    wt2,
                    SUBJECT,
                    ws_pin=ws2_pin,
                    wt_pin=wt2_pin,
                    pre_worktrees=set(),
                )
                assert ap is adm_p and tm is True and fl is True and rev is True
                # Checkout error after admin_pin returns (..., failed=True, revoked=False)
                mp.setattr(
                    runner,
                    "assert_no_checkout_filters",
                    _raise(ContractError("x", code="MUTATION_WORKSPACE_INVALID")),
                )
                ap2, _, _, _, fl2, rev2 = runner._create_detached_worktree(
                    tmp_path,
                    hooks,
                    wt2,
                    SUBJECT,
                    ws_pin=ws2_pin,
                    wt_pin=wt2_pin,
                    pre_worktrees=set(),
                )
                assert ap2 is adm_p and fl2 is True and rev2 is False
            finally:
                adm_p.close()

    # 8. _cleanup_owned_worktree: benign remove_owned_tree False -> retained(expect_absent=False);
    #    Case 3 admin_ok=False -> tampered=True; freeze fail + wt reappeared -> tampered=True
    ws3 = tmp_path / "ws_c3"
    ws3.mkdir(mode=0o700)
    wt3 = ws3 / "MUT-C3B"
    wt3.mkdir(mode=0o700)
    adm3 = tmp_path / "adm3"
    adm3.mkdir(mode=0o700)
    wt3_git_c = process_runner._canon_path(
        Path(process_runner._canon_path(ws3, strict=True)) / wt3.name / ".git", strict=False
    )
    wt3_c = process_runner._canon_path(wt3, strict=True)
    (adm3 / "gitdir").write_text(wt3_git_c, encoding="utf-8")
    (wt3 / ".git").write_text(f"gitdir: {adm3}\n", encoding="utf-8")
    with (
        process_runner.pin_existing_dir(ws3) as ws3_pin,
        process_runner.pin_existing_dir(hooks) as h3_pin,
        process_runner.pin_existing_dir(wt3) as wt3_pin,
        process_runner.pin_existing_dir(adm3) as adm3_pin,
    ):
        with monkeypatch.context() as mp:
            mp.setattr(runner, "remove_owned_tree", lambda *_a, **_k: False)
            cf, pw, tm, ret = runner._cleanup_owned_worktree(
                tmp_path, h3_pin, ws3_pin, wt3, wt3_pin, adm3_pin, wt3_c, wt3_git_c
            )
            assert cf and pw and not tm and ret is not None and not ret.expect_absent
        with monkeypatch.context() as mp:
            mp.setattr(runner, "_verify_owned_worktree_admin", lambda *_a: False)
            cf, pw, tm, ret = runner._cleanup_owned_worktree(
                tmp_path, h3_pin, ws3_pin, wt3, wt3_pin, adm3_pin, wt3_c, wt3_git_c
            )
            assert cf and pw and tm and ret is None
        with monkeypatch.context() as mp:
            mp.setattr(runner, "remove_owned_tree", lambda *_a, **_k: True)
            mp.setattr(runner, "_freeze_ws_for_unregister", lambda _w: False)
            mp.setattr(runner, "verify_owned_child_absent", lambda *_a, **_k: False)
            cf, pw, tm, ret = runner._cleanup_owned_worktree(
                tmp_path, h3_pin, ws3_pin, wt3, wt3_pin, adm3_pin, wt3_c, wt3_git_c
            )
            assert cf and pw and tm and ret is None

    # 9. _run_one_mutation & run_targeted_mutations remaining error branches
    manifest = load_mutation_manifest(ROOT)
    mats = {p: b"s" for p in runner._controlled_paths(manifest)}
    decl = manifest.mutations[0]
    ws4 = tmp_path / "ws_extra"
    ws4.mkdir(mode=0o700)
    h4 = ws4 / "hooks"
    h4.mkdir(mode=0o700)
    with (
        process_runner.pin_existing_dir(ws4) as ws4_pin,
        process_runner.pin_existing_dir(h4) as h4_pin,
    ):
        cand_c = process_runner._canon_path(
            Path(process_runner._canon_path(ws4, strict=True)) / decl.mutation_id, strict=False
        )
        # wt already in pre_worktrees -> MUTATION_WORKSPACE_INVALID & preserve_ws
        with monkeypatch.context() as mp:
            mp.setattr(
                runner,
                "_parse_worktree_list",
                lambda *_a: [runner._WorktreeRecord(b"", cand_c, SUBJECT)],
            )
            _, rsn, _, _, p_ws, _, _ = runner._run_one_mutation(
                tmp_path, h4_pin, ws4_pin, SUBJECT, manifest, mats, decl
            )
            assert rsn == "MUTATION_WORKSPACE_INVALID" and p_ws
        # scratch FileExistsError -> MUTATION_WORKSPACE_INVALID & preserve_ws
        pre_sc = ws4 / f"{decl.mutation_id}-tmp"
        pre_sc.mkdir()
        with monkeypatch.context() as mp:
            mp.setattr(runner, "_parse_worktree_list", lambda *_a: [])
            _, rsn, _, _, p_ws, _, _ = runner._run_one_mutation(
                tmp_path, h4_pin, ws4_pin, SUBJECT, manifest, mats, decl
            )
            assert rsn == "MUTATION_WORKSPACE_INVALID" and p_ws
        pre_sc.rmdir()
        # wt create_private_dir OSError & scratch remove_owned_tree False
        with monkeypatch.context() as mp:
            mp.setattr(runner, "_parse_worktree_list", lambda *_a: [])
            orig_cp = runner.create_private_dir
            mp.setattr(
                runner,
                "create_private_dir",
                lambda p, n, **k: (
                    _raise(OSError("wt fail"))() if n == decl.mutation_id else orig_cp(p, n, **k)
                ),
            )
            mp.setattr(runner, "remove_owned_tree", lambda *_a, **_k: False)
            _, rsn, _, c_fail, p_ws, _, _ = runner._run_one_mutation(
                tmp_path, h4_pin, ws4_pin, SUBJECT, manifest, mats, decl
            )
            assert rsn == "MUTATION_WORKTREE_CREATE_FAILED" and c_fail and p_ws
            if pre_sc.exists():
                pre_sc.rmdir()
    # 9b. RF-003: Post-checkout check failure monotonically revokes Branch 3 cleanup/unregister
    #     even if transient tampering reverts before finally.
    for post_co_mode in ("transient_link_tamper", "transient_admin_tamper"):
        ws_rev = tmp_path / f"ws_rev_{post_co_mode}"
        ws_rev.mkdir(mode=0o700)
        h_rev = ws_rev / "hooks"
        h_rev.mkdir(mode=0o700)
        adm_rev = tmp_path / f"adm_rev_{post_co_mode}"
        adm_rev.mkdir(mode=0o700)
        wt_rev_path = ws_rev / decl.mutation_id
        wt_rev_c = process_runner._canon_path(
            Path(process_runner._canon_path(ws_rev, strict=True)) / decl.mutation_id, strict=False
        )
        wt_rev_git_c = process_runner._canon_path(
            Path(process_runner._canon_path(ws_rev, strict=True)) / decl.mutation_id / ".git",
            strict=False,
        )
        (adm_rev / "gitdir").write_text(wt_rev_git_c, encoding="utf-8")
        with (
            process_runner.pin_existing_dir(ws_rev) as ws_rev_p,
            process_runner.pin_existing_dir(h_rev) as h_rev_p,
        ):
            adm_rev_p = process_runner.pin_existing_dir(adm_rev)
            cleanup_called: list[bool] = []
            try:
                with monkeypatch.context() as mp:
                    mp.setattr(runner, "_parse_worktree_list", lambda *_a: [])
                    mp.setattr(
                        runner,
                        "_cleanup_owned_worktree",
                        lambda *_a: cleanup_called.append(True) or (False, False, False, None),
                    )
                    is_adm_tamper = post_co_mode == "transient_admin_tamper"

                    def fake_rev_create(
                        _r: Path, _h: Path, p: Path, _s: str, **_k: Any
                    ) -> tuple[Any, str, str, bool, bool, bool]:
                        (p / ".git").write_text(f"gitdir: {adm_rev}\n", encoding="utf-8")
                        # Simulate transient tamper already reverted by the time finally runs!
                        return adm_rev_p, wt_rev_c, wt_rev_git_c, is_adm_tamper, True, True

                    mp.setattr(runner, "_create_detached_worktree", fake_rev_create)
                    _, rsn_r, c_unk_r, c_fail_r, p_ws_r, tm_r, ret_r = runner._run_one_mutation(
                        tmp_path, h_rev_p, ws_rev_p, SUBJECT, manifest, mats, decl
                    )
                    assert rsn_r == "MUTATION_WORKTREE_CREATE_FAILED" and not c_unk_r
                    assert cleanup_called == [] and c_fail_r and p_ws_r
                    assert (wt_rev_path / ".git").is_file()
                    if is_adm_tamper:
                        assert tm_r is True and ret_r is None and adm_rev_p.is_closed
                    else:
                        assert (
                            tm_r is False
                            and ret_r is not None
                            and ret_r.admin_pin is adm_rev_p
                            and not ret_r.expect_absent
                            and not adm_rev_p.is_closed
                        )
            finally:
                adm_rev_p.close()

    # 9c. RF-004: Unexpected exception during run_targeted_mutations preflight closes all pins.
    ws_leak_parent = tmp_path / "ws_leak_parent"
    ws_leak_parent.mkdir(mode=0o700)
    ws_leak = ws_leak_parent / "aiflow-mutation-leak"
    ws_leak.mkdir(mode=0o700)
    opened_pins: list[process_runner.PinnedDir] = []
    orig_create_priv = runner.create_private_dir

    def track_create_priv(parent: Path, name: str, **kw: Any) -> process_runner.PinnedDir:
        pin = orig_create_priv(parent, name, **kw)
        opened_pins.append(pin)
        return pin

    with monkeypatch.context() as mp:
        ws_l_pin = process_runner.pin_existing_dir(ws_leak)
        par_l_pin = process_runner.pin_existing_dir(ws_leak_parent)
        opened_pins.extend([ws_l_pin, par_l_pin])
        mp.setattr(runner, "load_mutation_manifest", lambda _r: manifest)
        mp.setattr(runner, "_create_pinned_workspace_root", lambda: (ws_l_pin, par_l_pin))
        mp.setattr(runner, "create_private_dir", track_create_priv)
        mp.setattr(runner, "_validate_subject", _raise(RuntimeError("unexpected preflight crash")))
        with pytest.raises(RuntimeError, match="unexpected preflight crash"):
            _authorized_run(tmp_path, SUBJECT)
        assert len(opened_pins) == 3 and all(p.is_closed for p in opened_pins)

    # Final _main_tree_unchanged raising ContractError -> MUTATION_MAIN_TREE_CHANGED;
    # final _cleanup_workspace_root returning False -> MUTATION_WORKTREE_CLEANUP_FAILED.
    for mode in ("snap_exc", "ws_clean_false"):
        sub = tmp_path / f"fin-{mode}"
        sub.mkdir(mode=0o700)
        with monkeypatch.context() as mp:
            _mock_orchestrator(
                mp,
                sub,
                manifest,
                iter(v for _ in range(5) for v in ((0, False, 1, None), (1, False, 1, None))),
            )
            if mode == "snap_exc":
                mp.setattr(
                    runner,
                    "_main_tree_unchanged",
                    _raise(ContractError("snap", code="MUTATION_SUBJECT_INVALID")),
                )
            else:
                mp.setattr(runner, "_cleanup_workspace_root", lambda *_a: False)
            res = _authorized_run(sub, SUBJECT)
            expected_code = (
                "MUTATION_MAIN_TREE_CHANGED"
                if mode == "snap_exc"
                else "MUTATION_WORKTREE_CLEANUP_FAILED"
            )
            assert res.reason_code == expected_code
