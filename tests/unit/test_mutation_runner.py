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
from aiflow.errors import ContractError, PolicyError
from aiflow.mutation_manifest import MutationManifest, load_mutation_manifest

ROOT = Path(__file__).resolve().parents[2]
SUBJECT, _DIGEST = "a" * 40, "b" * 64
_FIXED_DETECTOR = (
    sys.platform == "win32" and sys.version_info[:2] == (3, 11) and pytest.__version__ == "9.1.1"
)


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
    root = tmp_path.resolve()
    for name in ("", "../outside"):
        _err(
            lambda n=name: runner._validated_child(root, n),
            "MUTATION_WORKTREE_PATH_ESCAPE",
            runner.MutationRunError,
        )
    assert runner._validated_child(root, "MUT-V2-001").parent == root
    stemp = tmp_path / "system-temp"
    stemp.mkdir()
    monkeypatch.setattr(runner.tempfile, "gettempdir", lambda: str(stemp))
    for mk in (lambda **_kw: str(tmp_path / "outside"), _raise(OSError("fail"))):
        monkeypatch.setattr(runner.tempfile, "mkdtemp", mk)
        _err(runner._create_workspace_root, "MUTATION_WORKSPACE_INVALID", runner.MutationRunError)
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
                mp.setattr(
                    runner.subprocess,
                    "run",
                    lambda args, **kw: calls.append(args) or _cp(args, 0, b"ok"),
                )
                assert runner._git(tmp_path, hooks, "rev-parse", "HEAD").stdout == b"ok"
                assert calls[0][:3] == ["git", "-c", f"core.hooksPath={hooks}"]
                (hooks / "unexpected").write_text("x", encoding="utf-8")
                _err(lambda: runner._git(tmp_path, hooks, "status"), "MUTATION_WORKSPACE_INVALID")
                (hooks / "unexpected").unlink()
                calls.clear()

            def fake_git(
                _r: Path, _h: Path, *args: str, check: bool = True, f: str | None = fault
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
    monkeypatch.setattr(runner, "monotonic", lambda: 0.0)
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
    wt2, attempts = tmp_path / "MUT-V2-002", []
    wt2.mkdir()
    monkeypatch.setattr(runner, "_git", lambda *a, **_kw: attempts.append(a) or _raise(OSError())())
    assert (
        not runner._remove_worktree_with_retry(tmp_path, hooks, tmp_path, wt2)
        and len(attempts) == 3
    )
    child = tmp_path / "child"
    child.mkdir()
    seen: list[Path] = []
    with monkeypatch.context() as mp:
        mp.setattr(
            runner.shutil, "rmtree", lambda p, *, onerror: seen.append(p) or _raise(OSError())()
        )
        assert not runner._remove_tree_with_retry(tmp_path, child) and seen == [child.resolve()] * 3
    target, retried = child / "object", []
    target.write_bytes(b"git object")
    target.chmod(stat.S_IREAD)

    def rmtree(p: Path, *, onerror: Any) -> None:
        onerror(
            lambda fp: (retried.append(Path(fp)), Path(fp).unlink())[0],
            str(target),
            (PermissionError, PermissionError("ro"), None),
        )
        p.rmdir()

    monkeypatch.setattr(runner.shutil, "rmtree", rmtree)
    assert runner._remove_tree_with_retry(tmp_path, child) and retried == [target.resolve()]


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
) -> list[Path]:
    ws = (
        tmp_path / f"aiflow-mutation-unit-{sum(1 for _ in tmp_path.glob('aiflow-mutation-unit-*'))}"
    )
    ws.mkdir()
    attempts, mats = [], {p: b"s" for p in runner._controlled_paths(manifest)}
    snap = runner._MainSnapshot(b"s", b"w", ())
    for attr, val in {
        "load_mutation_manifest": lambda _r: manifest,
        "_create_workspace_root": lambda: ws,
        "_validate_subject": lambda *_a: None,
        "_assert_controlled_paths_at_subject": lambda *_a: None,
        "assert_no_checkout_filters": lambda *_a: None,
        "subject_materials": lambda *_a: mats,
        "checkout_matches_materials": lambda *_a: True,
        "material_file_matches": lambda *_a: True,
        "loaded_engine_matches": lambda *_a: True,
        "_digest": lambda *_a: "a" * 64,
        "mutation_bytes": lambda *_a: b"m",
        "_snapshot_main_tree": lambda *_a: snap,
        "_main_tree_unchanged": lambda *_a: unchanged,
        "_remove_worktree_with_retry": lambda *_a: cleanup_ok,
        "_remove_tree_with_retry": lambda *_a: True,
    }.items():
        monkeypatch.setattr(runner, attr, val)

    def create(_r: Path, _h: Path, path: Path, _s: str) -> None:
        attempts.append(path)
        if create_failure_at is not None and len(attempts) == create_failure_at:
            raise runner.MutationRunError("MUTATION_WORKTREE_CREATE_FAILED")
        path.mkdir()

    def detector(_r: Path, _s: Path, mid: str, _d: str) -> tuple:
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
    return attempts


def test_orchestrator_success_and_preflight_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: MutationManifest
) -> None:
    attempts = _mock_orchestrator(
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
        att = _mock_orchestrator(monkeypatch, tmp_path, manifest, iter(()))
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
        }.get(case, [(0, False, 1, None), (1, False, 1, None)])
        with monkeypatch.context() as mp:
            attempts = _mock_orchestrator(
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
            removed: list[Path] = []
            if case == "cleanup_unknown_b":
                mp.setattr(
                    runner,
                    "_remove_worktree_with_retry",
                    lambda _r, _h, _w, p: removed.append(p) is None,
                )
                mp.setattr(
                    runner, "_remove_tree_with_retry", lambda _p, p: removed.append(p) is None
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
                orig_mkdir = Path.mkdir
                mp.setattr(runner, "_remove_tree_with_retry", lambda _p, p: True)
                mp.setattr(
                    Path,
                    "mkdir",
                    lambda s, *a, **kw: (
                        _raise(OSError("no"))()
                        if s.name.endswith("-tmp")
                        else orig_mkdir(s, *a, **kw)
                    ),
                )
            res = _authorized_run(sub, SUBJECT)
            assert res.reason_code == exp and all(
                p.reason_code == "MUTATION_NOT_EXECUTED" for p in res.probes[1:]
            )
            if case == "cleanup_unknown_b":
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
    for idx, (failure, cleanup_ok, expected) in enumerate(cases):
        ws, cleaned = tmp_path / f"aiflow-mutation-unit-preflight-{idx}", []
        ws.mkdir()
        monkeypatch.setattr(
            runner, "load_mutation_manifest", lambda _r: load_mutation_manifest(ROOT)
        )
        monkeypatch.setattr(runner, "_create_workspace_root", lambda w=ws: w)
        monkeypatch.setattr(runner, "_validate_subject", _raise(failure))
        monkeypatch.setattr(
            runner,
            "_remove_tree_with_retry",
            lambda w, s, c=cleaned, ok=cleanup_ok: c.append((w, s)) is None and ok,
        )
        _err(lambda: _authorized_run(tmp_path, SUBJECT), expected)
        assert cleaned == [(Path(runner.tempfile.gettempdir()), ws)]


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
