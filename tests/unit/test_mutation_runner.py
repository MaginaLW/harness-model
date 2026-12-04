"""Unit tests for targeted-mutation AST operators, runner safety, reporter, and process."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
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

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SUBJECT = "a" * 40
_DIGEST = "b" * 64
_FIXED_DETECTOR = (
    sys.platform == "win32" and sys.version_info[:2] == (3, 11) and pytest.__version__ == "9.1.1"
)


@pytest.fixture(scope="module")
def manifest() -> MutationManifest:
    return load_mutation_manifest(REPOSITORY_ROOT)


def _failure_code(action: Any) -> str:
    with pytest.raises(runner.MutationRunError) as caught:
        action()
    return caught.value.code


def _new_auth(
    root: Path, *, write_receipt: bool = True, write_action: bool = True
) -> tuple[Path, Path, str]:
    dig = "1" * 64
    tdir = root / ".ai/tasks/TASK-0014"
    tdir.mkdir(parents=True, exist_ok=True)
    rec, act = tdir / f"action-use-{dig}.md", tdir / "action-v2-targeted-mutation-1111.json"
    if write_receipt:
        rec.write_text("# receipt\n", encoding="utf-8")
    if write_action:
        act.write_text("{}\n", encoding="utf-8")
    return rec, act, dig


def _issue_auth(root: Path, subject: str = SUBJECT) -> Any:
    rec, act, dig = _new_auth(root)
    return runner._issue_runner_authorization(
        root,
        "TASK-0014",
        subject,
        action_sha256=dig,
        receipt_path=rec,
        action_path=act,
        decision_unit_id="DU-001",
        spec_sha256="2" * 64,
        policy_sha256="3" * 64,
        base_commit="4" * 40,
        classification_input_sha256="5" * 64,
    )


def _authorized_run(root: Path, subject: str) -> runner.MutationRun:
    auth = _issue_auth(root, subject)
    old = runner._validate_authoritative_runner_launch
    runner._validate_authoritative_runner_launch = lambda _auth: None
    try:
        return runner.run_targeted_mutations(root, subject, authorization=auth)
    finally:
        runner._validate_authoritative_runner_launch = old


def _target_function(tree: ast.Module, symbol: str) -> ast.FunctionDef:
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
        "imports": {"target_sha256": SUBJECT[0] * 64, "reference_ok": True},
        "complete": True,
    }


def _clean_lifecycle(report: bytes, code: int) -> process.ProcessLifecycle:
    return process.ProcessLifecycle(
        created_suspended=True,
        assigned=True,
        initial_membership=True,
        resumed=True,
        job_empty=True,
        stdout_eof=True,
        stderr_eof=True,
        closed=True,
        terminate_requested=False,
        returncode=code,
        report_sha256=hashlib.sha256(report).hexdigest(),
    )


@pytest.fixture
def completed_job_receipt() -> dict[str, object]:
    lc = _clean_lifecycle(b"synthetic", 0)
    r: dict[str, object] = {
        f.name: getattr(lc, f.name)
        for f in fields(lc)
        if f.name not in {"returncode", "report_sha256"}
    }
    r.update(process_id=1, creation_time_filetime=1)
    return r


def _run_reporter(
    tmp_path: Path, arguments: list[str], *, stdin_bytes: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    import coverage

    script = Path(reporter.__file__).resolve()
    command = [sys.executable, "-I", "-B"]
    active = coverage.Coverage.current()
    data_file = tmp_path / ".coverage-reporter"
    if active is not None:
        command.extend(
            [
                "-m",
                "coverage",
                "run",
                f"--rcfile={os.devnull}",
                f"--data-file={data_file}",
                f"--include={script}",
            ]
        )
        if active.get_option("run:branch"):
            command.append("--branch")
    res = subprocess.run(
        [*command, str(script), *arguments],
        cwd=REPOSITORY_ROOT,
        env=runner.detector_environment(REPOSITORY_ROOT, tmp_path),
        stdin=subprocess.DEVNULL if stdin_bytes is None else None,
        input=stdin_bytes,
        capture_output=True,
        check=False,
        timeout=40,
    )
    if active is not None:
        measured = coverage.CoverageData(basename=str(data_file))
        measured.read()
        assert {Path(name) for name in measured.measured_files()} == {script}, res.stderr
        active.get_data().update(measured)
    return res


@pytest.mark.parametrize("bad_auth", [None, "forged", "reuse"])
def test_runner_authorization_requires_one_shot_recorder_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_auth: str | None
) -> None:
    monkeypatch.setattr(
        runner,
        "load_mutation_manifest",
        lambda _r: (_ for _ in ()).throw(AssertionError("early reject")),
    )
    auth: Any = (
        None
        if bad_auth is None
        else (
            _issue_auth(tmp_path)
            if bad_auth == "reuse"
            else SimpleNamespace(authority=object(), token=object())
        )
    )
    if bad_auth == "reuse":
        with runner._RUNNER_AUTHORIZATION_LOCK:
            runner._RUNNER_AUTHORIZATIONS.remove(auth.token)
    with pytest.raises(ContractError) as caught:
        runner.run_targeted_mutations(tmp_path, SUBJECT, authorization=auth)
    assert caught.value.code == "MUTATION_ACTION_REQUIRED"


def test_runner_authorization_forwards_all_bound_facts_to_authority_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aiflow.mutation_evidence as evidence

    rec, act, dig = _new_auth(tmp_path)
    st = rec.stat()
    auth = runner._issue_runner_authorization(
        tmp_path,
        "TASK-0014",
        SUBJECT,
        action_sha256=dig,
        receipt_path=rec,
        action_path=act,
        decision_unit_id="DU-001",
        spec_sha256="2" * 64,
        policy_sha256="3" * 64,
        base_commit="4" * 40,
        classification_input_sha256="5" * 64,
    )
    seen: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(
        evidence,
        "_authorize_targeted_mutation_runner_launch",
        lambda *a, **kw: seen.append((a, kw)),
    )
    monkeypatch.setattr(
        runner,
        "load_mutation_manifest",
        lambda _r: (_ for _ in ()).throw(ContractError("stop", code="MUTATION_WORKSPACE_INVALID")),
    )
    with pytest.raises(ContractError) as caught:
        runner.run_targeted_mutations(tmp_path, SUBJECT, authorization=auth)
    assert caught.value.code == "MUTATION_WORKSPACE_INVALID"
    assert seen == [
        (
            (tmp_path.resolve(), "TASK-0014", SUBJECT),
            dict(
                action_sha256=dig,
                receipt_path=rec,
                action_path=act,
                decision_unit_id="DU-001",
                spec_sha256="2" * 64,
                policy_sha256="3" * 64,
                base_commit="4" * 40,
                classification_input_sha256="5" * 64,
                receipt_device=st.st_dev,
                receipt_inode=st.st_ino,
            ),
        )
    ]


@pytest.mark.parametrize(
    "fault", ["replaced", "pending", "deleted", "missing_issuer_receipt", "bad_issuer_task"]
)
def test_runner_authorization_rejects_receipt_and_issuer_tampering(
    tmp_path: Path, fault: str
) -> None:
    if fault in {"missing_issuer_receipt", "bad_issuer_task"}:
        rec, act, dig = _new_auth(tmp_path, write_receipt=fault != "missing_issuer_receipt")
        with pytest.raises(ContractError) as caught:
            runner._issue_runner_authorization(
                tmp_path,
                "TASK-OTHER" if fault == "bad_issuer_task" else "TASK-0014",
                SUBJECT,
                action_sha256=dig,
                receipt_path=rec,
                action_path=act,
                decision_unit_id="DU-001",
                spec_sha256="2" * 64,
                policy_sha256="3" * 64,
                base_commit="4" * 40,
                classification_input_sha256="5" * 64,
            )
    else:
        auth = _issue_auth(tmp_path)
        if fault == "replaced":
            auth.receipt_path.unlink()
            auth.receipt_path.write_text("# forged\n", encoding="utf-8")
        elif fault == "pending":
            (auth.receipt_path.parent / "approval_pending.json").write_text(
                "{}\n", encoding="utf-8"
            )
        else:
            auth.receipt_path.unlink()
        with pytest.raises(ContractError) as caught:
            runner.run_targeted_mutations(tmp_path, SUBJECT, authorization=auth)
    assert caught.value.code == "MUTATION_ACTION_REQUIRED"


def test_runner_issuer_has_only_the_recorder_as_a_production_caller() -> None:
    callers = {
        p.name
        for p in (REPOSITORY_ROOT / "src/aiflow").glob("*.py")
        if "_issue_runner_authorization" in p.read_text(encoding="utf-8")
    }
    assert callers == {"mutation_evidence.py", "mutation_runner.py"}


@pytest.mark.parametrize("index", range(5))
def test_each_closed_operator_changes_only_its_exact_function(
    tmp_path: Path, manifest: MutationManifest, index: int
) -> None:
    decl = manifest.mutations[index]
    orig = (REPOSITORY_ROOT / decl.target).read_bytes()
    path = tmp_path / Path(decl.target).name
    path.write_bytes(orig)
    runner._apply_mutation(decl, path)
    mut = path.read_bytes()
    assert mut != orig
    o_tree, m_tree = ast.parse(orig.decode("utf-8")), ast.parse(mut.decode("utf-8"))
    assert runner._outside_target_dump(o_tree, decl.target_symbol) == runner._outside_target_dump(
        m_tree, decl.target_symbol
    )
    fn = _target_function(m_tree, decl.target_symbol)
    if index == 0:
        assigns = [
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.Assign)
            and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id == "extras"
        ]
        assert len(assigns) == 1 and "targeted_mutation" not in ast.literal_eval(assigns[0].value)
    elif index in {1, 2, 4}:
        assert any(
            isinstance(n, ast.If) and isinstance(n.test, ast.Constant) and n.test.value is False
            for n in ast.walk(fn)
        )
    else:
        assigns = [
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.Assign)
            and any(ast.unparse(t) == "result['v2_mutation_killed']" for t in n.targets)
        ]
        assert (
            len(assigns) == 1
            and isinstance(assigns[0].value, ast.Constant)
            and assigns[0].value.value is True
        )


@pytest.mark.parametrize(
    "fault",
    ["crossed", "missing_sym", "duplicate_fn", "ambiguous_gate", "bad_syntax", "write_fail"],
)
def test_operator_preconditions_and_failures(
    tmp_path: Path, manifest: MutationManifest, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    decl = manifest.mutations[3 if fault == "ambiguous_gate" else 0]
    src = (REPOSITORY_ROOT / decl.target).read_text(encoding="utf-8")
    path = tmp_path / Path(decl.target).name
    exp_code = "MUTATION_OPERATOR_PRECONDITION_FAILED"
    if fault == "crossed":
        path.write_text(src, encoding="utf-8")
        decl = replace(decl, target="src/aiflow/gate.py")
        exp_code = "MUTATION_OPERATOR_UNSUPPORTED"
    elif fault == "missing_sym":
        path.write_text(f"def {decl.target_symbol}():\n    return None\n", encoding="utf-8")
    elif fault == "duplicate_fn":
        fn = _target_function(ast.parse(src), decl.target_symbol)
        path.write_text(f"{ast.unparse(fn)}\n{ast.unparse(fn)}\n", encoding="utf-8")
    elif fault == "ambiguous_gate":
        anchor = '        result["v2_mutation_killed"] = mutation_facts.passed'
        assert src.count(anchor) == 1
        path.write_text(src.replace(anchor, f"{anchor}\n{anchor}"), encoding="utf-8")
    elif fault == "bad_syntax":
        path.write_text("not valid python (", encoding="utf-8")
    else:
        path.write_text(src, encoding="utf-8")
        orig_w = Path.write_bytes
        monkeypatch.setattr(
            Path,
            "write_bytes",
            lambda s, *a, **kw: (
                (_ for _ in ()).throw(OSError("blocked")) if s == path else orig_w(s, *a, **kw)
            ),
        )
        exp_code = "MUTATION_PATCH_WRITE_FAILED"
    assert _failure_code(lambda: runner._apply_mutation(decl, path)) == exp_code


def test_public_results_and_ast_guard_helpers() -> None:
    probe = runner.MutationProbe("MUT-V2-001", 0, 1, False, 7, None)
    res = runner.MutationRun("phase-02-critical", SUBJECT, (probe,), True, None)
    assert tuple(f.name for f in fields(probe)) == (
        "mutation_id",
        "baseline_exit_code",
        "mutant_exit_code",
        "timed_out",
        "duration_ms",
        "reason_code",
        "baseline_report",
        "mutant_report",
        "baseline_target_sha256",
        "mutant_target_sha256",
        "baseline_lifecycle",
        "mutant_lifecycle",
    )
    assert tuple(f.name for f in fields(res)) == (
        "manifest_id",
        "subject_commit",
        "probes",
        "main_tree_unchanged",
        "reason_code",
    )
    with pytest.raises(FrozenInstanceError):
        probe.reason_code = "changed"  # type: ignore[misc]
    assert "scratch" not in repr(res).lower()
    fn = _target_function(
        ast.parse("def target():\n    if True:\n        pass\n    if True:\n        pass\n"),
        "target",
    )
    assert runner._replace_guard(fn, lambda _n: True) is False
    assert (
        runner._raises_contract_code(
            ast.If(test=ast.Constant(True), body=[ast.Pass()], orelse=[]), "CODE"
        )
        is False
    )
    assert (
        runner._raises_contract_code(
            ast.If(
                test=ast.Constant(True),
                body=[ast.Raise(exc=ast.Call(func=ast.Name(id="Other"), args=[], keywords=[]))],
                orelse=[],
            ),
            "CODE",
        )
        is False
    )


@pytest.mark.parametrize("name", ["", "../outside", "nested/name", "nested\\name"])
def test_validated_child_rejects_bad_and_accepts_direct_child(tmp_path: Path, name: str) -> None:
    root = tmp_path.resolve()
    assert (
        _failure_code(lambda: runner._validated_child(root, name))
        == "MUTATION_WORKTREE_PATH_ESCAPE"
    )
    assert runner._validated_child(root, "MUT-V2-001").parent == root


@pytest.mark.parametrize("mode", ["mkdtemp_oserror", "outside_root"])
def test_workspace_root_normalizes_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    stemp = tmp_path / "system-temp"
    stemp.mkdir()
    monkeypatch.setattr(runner.tempfile, "gettempdir", lambda: str(stemp))
    if mode == "mkdtemp_oserror":
        monkeypatch.setattr(
            runner.tempfile, "mkdtemp", lambda **_kw: (_ for _ in ()).throw(OSError("fail"))
        )
    else:
        out = tmp_path / "outside"
        out.mkdir()
        monkeypatch.setattr(runner.tempfile, "mkdtemp", lambda **_kw: str(out))
    assert _failure_code(runner._create_workspace_root) == "MUTATION_WORKSPACE_INVALID"


def test_git_wrapper_and_subject_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    calls: list[tuple[list[str], dict[str, object]]] = []
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda args, **kw: (
            calls.append((args, kw)) or subprocess.CompletedProcess(args, 0, b"ok", b"")
        ),
    )
    assert runner._git(tmp_path, hooks, "rev-parse", "HEAD").stdout == b"ok"
    assert (
        calls[0][0] == ["git", "-c", f"core.hooksPath={hooks}", "rev-parse", "HEAD"]
        and calls[0][1]["shell"] is False
        and calls[0][1]["timeout"] == 15
    )
    (hooks / "unexpected").write_text("x", encoding="utf-8")
    with pytest.raises(ContractError) as caught:
        runner._git(tmp_path, hooks, "status")
    assert caught.value.code == "MUTATION_WORKSPACE_INVALID"


@pytest.mark.parametrize(
    "fault", [None, "short", "oserror", "mismatch", "nonancestor", "invalid_head"]
)
def test_subject_validation_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    head, calls = "b" * 40, []

    def fake_git(
        _r: Path, _h: Path, *args: str, check: bool = True
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append((args, check))
        if fault == "oserror":
            raise OSError("git missing")
        if args[:2] == ("rev-parse", "--verify"):
            out = ("c" * 40 if fault == "mismatch" else SUBJECT).encode() + b"\n"
            return subprocess.CompletedProcess(list(args), 0, out, b"")
        if args == ("rev-parse", "HEAD"):
            out = (b"not-a-commit" if fault == "invalid_head" else head.encode()) + b"\n"
            return subprocess.CompletedProcess(list(args), 0, out, b"")
        exp_head = "not-a-commit" if fault == "invalid_head" else head
        assert args == ("merge-base", "--is-ancestor", SUBJECT, exp_head) and check is False
        return subprocess.CompletedProcess(list(args), 1 if fault == "nonancestor" else 0, b"", b"")

    monkeypatch.setattr(runner, "_git", fake_git)
    if fault is None:
        runner._validate_subject(tmp_path, hooks, SUBJECT)
        assert calls == [
            (("rev-parse", "--verify", f"{SUBJECT}^{{commit}}"), True),
            (("rev-parse", "HEAD"), True),
            (("merge-base", "--is-ancestor", SUBJECT, head), False),
        ]
    else:
        with pytest.raises(ContractError) as caught:
            runner._validate_subject(tmp_path, hooks, "short" if fault == "short" else SUBJECT)
        assert caught.value.code == "MUTATION_SUBJECT_INVALID"


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing_material",
        "duplicate_tree_path",
        "missing_row",
        "duplicate_row",
        "out_of_order",
        "extra_row",
        "incomplete_row",
        "unrelated_filter",
        "wrong_attribute",
        "reserved_driver",
    ],
)
def test_checkout_filter_checks_the_whole_tree_in_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str | None
) -> None:
    mat, unrel = b"src/aiflow/policy.py", b"docs/file\nwith newline"
    tree, m_row, u_row = (
        b"\0".join((mat, unrel, b"")),
        b"\0".join((mat, b"filter", b"unset", b"")),
        b"\0".join((unrel, b"filter", b"unspecified", b"")),
    )
    rows = m_row + u_row
    tree_map = {"missing_material": unrel + b"\0", "duplicate_tree_path": tree + unrel + b"\0"}
    rows_map = {
        "missing_row": m_row,
        "duplicate_row": m_row * 2,
        "out_of_order": u_row + m_row,
        "extra_row": rows + u_row,
        "incomplete_row": rows[:-1],
        "unrelated_filter": m_row + u_row.replace(b"unspecified", b"lfs"),
        "wrong_attribute": rows.replace(b"filter", b"other"),
    }
    tree, rows = tree_map.get(fault or "", tree), rows_map.get(fault or "", rows)

    def git(
        root: Path, hooks: Path, *args: str, check: bool = True, input_bytes: bytes | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        assert root == tmp_path and hooks == tmp_path / "hooks"
        if args[0] == "ls-tree":
            return subprocess.CompletedProcess(args, 0, tree, b"")
        if args[0] == "check-attr":
            assert input_bytes == tree
            return subprocess.CompletedProcess(args, 0, rows, b"")
        assert args[:3] == ("config", "--name-only", "--get-regexp") and not check
        return subprocess.CompletedProcess(
            args,
            0 if fault == "reserved_driver" else 1,
            b"filter.unspecified.process\n" if fault == "reserved_driver" else b"",
            b"",
        )

    monkeypatch.setattr(runner, "_git", git)
    if fault is None:
        runner.assert_no_checkout_filters(tmp_path, tmp_path / "hooks", SUBJECT, (mat.decode(),))
    else:
        with pytest.raises(ContractError) as caught:
            runner.assert_no_checkout_filters(
                tmp_path, tmp_path / "hooks", SUBJECT, (mat.decode(),)
            )
        assert caught.value.code == "MUTATION_WORKSPACE_INVALID"


def test_controlled_checks_and_main_tree_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    paths = ("src/aiflow/policy.py", "tests/unit/test_policy.py")
    monkeypatch.setattr(
        runner, "_git", lambda _r, _h, *a, **_kw: subprocess.CompletedProcess(list(a), 0, b"", b"")
    )
    runner._assert_controlled_paths_at_subject(tmp_path, hooks, SUBJECT, paths)
    monkeypatch.setattr(
        runner,
        "_git",
        lambda _r, _h, *a, **_kw: subprocess.CompletedProcess(
            list(a), 0, b" M src/aiflow/policy.py\n" if a[0] == "status" else b"", b""
        ),
    )
    with pytest.raises(ContractError) as c1:
        runner._assert_controlled_paths_at_subject(tmp_path, hooks, SUBJECT, paths)
    assert c1.value.code == "MUTATION_SUBJECT_DRIFT"
    monkeypatch.setattr(
        runner, "_git", lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired([], 1))
    )
    for fn, code in (
        (
            lambda: runner._assert_controlled_paths_at_subject(tmp_path, hooks, SUBJECT, paths),
            "MUTATION_SUBJECT_INVALID",
        ),
        (
            lambda: runner.assert_no_checkout_filters(tmp_path, hooks, SUBJECT, paths),
            "MUTATION_WORKSPACE_INVALID",
        ),
    ):
        with pytest.raises(ContractError) as caught:
            fn()
        assert caught.value.code == code
    cfile = tmp_path / "controlled.py"
    cfile.write_bytes(b"before")
    monkeypatch.setattr(
        runner,
        "_git",
        lambda _r, _h, *a, **_kw: subprocess.CompletedProcess(
            list(a), 0, b"registry" if a[:2] == ("worktree", "list") else b"status", b""
        ),
    )
    snap = runner._snapshot_main_tree(tmp_path, hooks, ("controlled.py",))
    assert runner._main_tree_unchanged(tmp_path, hooks, snap) is True
    cfile.write_bytes(b"after")
    assert runner._main_tree_unchanged(tmp_path, hooks, snap) is False
    cfile.unlink()
    with pytest.raises(ContractError) as c2:
        runner._snapshot_main_tree(tmp_path, hooks, ("controlled.py",))
    assert c2.value.code == "MUTATION_SUBJECT_INVALID"
    monkeypatch.setattr(
        runner,
        "_snapshot_main_tree",
        lambda *_a: (_ for _ in ()).throw(ContractError("fail", code="MUTATION_SUBJECT_INVALID")),
    )
    assert runner._main_tree_unchanged(tmp_path, hooks, snap) is False


def test_minimal_environment_and_windows_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = tmp_path / "git-bin" / ("git.exe" if os.name == "nt" else "git")
    git.parent.mkdir()
    git.write_bytes(b"")
    monkeypatch.setattr(runner.shutil, "which", lambda _n: str(git))
    monkeypatch.setenv("SECRET_TOKEN", "must-not-pass")
    monkeypatch.setenv("HTTPS_PROXY", "must-not-pass")
    env = runner.detector_environment(tmp_path / "worktree", tmp_path / "scratch")
    exp = {
        "PATH",
        "TMP",
        "TEMP",
        "PYTHONPATH",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONNOUSERSITE",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    } | ({"SystemRoot"} if os.name == "nt" else set())
    assert set(env) == exp and "SECRET_TOKEN" not in env and "HTTPS_PROXY" not in env
    assert env["PYTHONPATH"] == str(tmp_path / "worktree" / "src")
    assert str(git.resolve().parent) in env["PATH"].split(os.pathsep) and str(
        Path(sys.executable).resolve().parent
    ) in env["PATH"].split(os.pathsep)
    monkeypatch.setattr(runner.shutil, "which", lambda _n: None)
    assert (
        _failure_code(lambda: runner.detector_environment(tmp_path, tmp_path))
        == "MUTATION_DETECTOR_EXECUTION_FAILED"
    )
    if os.name == "nt":
        monkeypatch.setattr(runner.shutil, "which", lambda _n: str(tmp_path / "git.exe"))
        monkeypatch.delenv("SystemRoot", raising=False)
        assert _failure_code(runner._windows_system_root) == "MUTATION_DETECTOR_EXECUTION_FAILED"
        monkeypatch.setenv("SystemRoot", str(tmp_path / "missing"))
        assert _failure_code(runner._windows_system_root) == "MUTATION_DETECTOR_EXECUTION_FAILED"


@pytest.mark.parametrize(
    ("exit_code", "reason"),
    [
        (0, None),
        (1, None),
        (2, "MUTATION_DETECTOR_INFRA_FAILURE"),
        (-9, "MUTATION_DETECTOR_INFRA_FAILURE"),
    ],
)
def test_detector_uses_exact_argv_and_normalizes_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int, reason: str | None
) -> None:
    captured: dict[str, Any] = {}
    rep = protocol.encode_report(_synthetic_report("MUT-V2-001"))

    def exec_proc(args: list[str], **kw: object) -> process.ProcessOutcome:
        captured["args"] = args
        captured.update(kw)
        return process.ProcessOutcome(
            exit_code, rep, None, False, 4, _clean_lifecycle(rep, exit_code)
        )

    monkeypatch.setattr(runner, "detector_environment", lambda *_a: {"PATH": "fixed"})
    monkeypatch.setattr(runner, "run_bounded_process", exec_proc)
    wt = tmp_path / "worktree"
    res = runner._run_detector(wt, tmp_path / "scratch", "MUT-V2-001", "a" * 64)
    assert res[0] == exit_code and res[1] is False and res[3] == reason
    assert captured["args"] == [
        sys.executable,
        "-I",
        "-B",
        str(wt / "src/aiflow/mutation_reporter.py"),
        "MUT-V2-001",
        str(wt),
        "a" * 64,
    ]
    if reason is None:
        assert res[4:] == (rep, _clean_lifecycle(rep, exit_code))
    assert (
        captured["cwd"] == wt
        and captured["timeout_seconds"] == runner._TIMEOUT_SECONDS
        and captured["max_output_bytes"] == 16384
    )


@pytest.mark.parametrize(
    ("case", "expected", "timed_out"),
    [
        (("reason", "timeout", False), "MUTATION_DETECTOR_TIMEOUT", True),
        (("reason", "overflow", False), "MUTATION_DETECTOR_REPORT_INVALID", False),
        (("reason", "read_error", False), "MUTATION_DETECTOR_REPORT_INVALID", False),
        (("reason", "report_incomplete", False), "MUTATION_DETECTOR_REPORT_INVALID", False),
        (("reason", "processes_remaining", False), "MUTATION_DETECTOR_PROCESSES_REMAIN", False),
        (("reason", "launch_error", False), "MUTATION_DETECTOR_EXECUTION_FAILED", False),
        (("reason", "timeout", True), "MUTATION_PROCESS_CLEANUP_UNKNOWN", True),
        (("reason", "pytest_early_stop", False), "MUTATION_DETECTOR_EARLY_STOP", False),
        (("report", None), "MUTATION_DETECTOR_INFRA_FAILURE", False),
        (("report", b"bad"), "MUTATION_DETECTOR_REPORT_INVALID", False),
        (("env_err",), "MUTATION_DETECTOR_EXECUTION_FAILED", False),
        (("proc_exc",), "MUTATION_PROCESS_CLEANUP_UNKNOWN", False),
        (("lc", "missing"), "MUTATION_PROCESS_CLEANUP_UNKNOWN", False),
        (("lc", "wrong_exit"), "MUTATION_PROCESS_CLEANUP_UNKNOWN", False),
        (("lc", "wrong_report"), "MUTATION_PROCESS_CLEANUP_UNKNOWN", False),
    ],
)
def test_detector_normalizes_failures_and_receipt_mismatches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[Any, ...],
    expected: str,
    timed_out: bool,
) -> None:
    if case[0] == "env_err":
        monkeypatch.setattr(
            runner,
            "detector_environment",
            lambda *_a: (_ for _ in ()).throw(
                runner.MutationRunError("MUTATION_WORKSPACE_INVALID")
            ),
        )
    else:
        monkeypatch.setattr(runner, "detector_environment", lambda *_a: {})
        if case[0] == "proc_exc":
            monkeypatch.setattr(
                runner,
                "run_bounded_process",
                lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
            )
        elif case[0] == "reason":
            monkeypatch.setattr(
                runner,
                "run_bounded_process",
                lambda *_a, **_kw: process.ProcessOutcome(None, None, case[1], case[2], 3),
            )
        elif case[0] == "report":
            rep = case[1]
            monkeypatch.setattr(
                runner,
                "run_bounded_process",
                lambda *_a, **_kw: process.ProcessOutcome(
                    0, rep, None, False, 1, _clean_lifecycle(rep, 0) if rep else None
                ),
            )
        else:
            raw = protocol.encode_report(_synthetic_report("MUT-V2-001"))
            lc = _clean_lifecycle(raw, 0)
            if case[1] == "wrong_exit":
                lc = replace(lc, returncode=1)
            elif case[1] == "wrong_report":
                lc = replace(lc, report_sha256="0" * 64)
            monkeypatch.setattr(
                runner,
                "run_bounded_process",
                lambda *_a, **_kw: process.ProcessOutcome(
                    0, raw, None, False, 1, None if case[1] == "missing" else lc
                ),
            )
    res = runner._run_detector(tmp_path, tmp_path, "MUT-V2-001", "a" * 64)
    assert res[1] is timed_out and res[3] == expected and res[4] is None and res[5] is None


def test_worktree_create_cleanup_and_readonly_containment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks, wt = tmp_path / "hooks", tmp_path / "MUT-V2-001"
    hooks.mkdir()
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        runner, "assert_no_checkout_filters", lambda p, h, s, ps: calls.append(("verify",))
    )
    monkeypatch.setattr(
        runner,
        "_git",
        lambda _r, _h, *a, **_kw: (
            calls.append(a) or subprocess.CompletedProcess(list(a), 0, b"", b"")
        ),
    )
    runner._create_detached_worktree(tmp_path, hooks, wt, SUBJECT)
    assert calls[0][:4] == ("worktree", "add", "--detach", "--no-checkout") and calls[1:] == [
        ("verify",),
        ("checkout", "--detach", SUBJECT),
    ]
    calls.clear()
    monkeypatch.setattr(
        runner,
        "assert_no_checkout_filters",
        lambda *_a: (_ for _ in ()).throw(ContractError("f", code="MUTATION_WORKSPACE_INVALID")),
    )
    with pytest.raises(ContractError) as c_filt:
        runner._create_detached_worktree(tmp_path, hooks, wt, SUBJECT)
    assert c_filt.value.code == "MUTATION_WORKSPACE_INVALID" and [c[0] for c in calls] == [
        "worktree"
    ]
    monkeypatch.setattr(
        runner, "_git", lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired([], 1))
    )
    assert (
        _failure_code(lambda: runner._create_detached_worktree(tmp_path, hooks, wt, SUBJECT))
        == "MUTATION_WORKTREE_CREATE_FAILED"
    )
    out = tmp_path.parent / "outside"
    assert (
        runner._remove_worktree_with_retry(tmp_path, hooks, tmp_path, out) is False
        and runner._remove_tree_with_retry(tmp_path, out) is False
    )


@pytest.mark.parametrize("kind", ["git_retry", "tree_retry", "readonly_inside", "readonly_outside"])
def test_cleanup_retry_and_readonly_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(runner, "monotonic", lambda: 0.0)
    if kind == "git_retry":
        root, hooks, wt = tmp_path / "root", tmp_path / "hooks", tmp_path / "root/MUT-V2-001"
        wt.mkdir(parents=True)
        hooks.mkdir()
        attempts: list[object] = []
        monkeypatch.setattr(
            runner,
            "_git",
            lambda *a, **_kw: attempts.append(a) or (_ for _ in ()).throw(OSError("fail")),
        )
        assert (
            runner._remove_worktree_with_retry(tmp_path, hooks, root, wt) is False
            and len(attempts) == 3
        )
        return
    child = tmp_path / "child"
    child.mkdir()
    if kind == "tree_retry":
        seen: list[Path] = []
        monkeypatch.setattr(
            runner.shutil,
            "rmtree",
            lambda p, *, onerror: seen.append(p) or (_ for _ in ()).throw(OSError("lock")),
        )
        assert (
            runner._remove_tree_with_retry(tmp_path, child) is False
            and seen == [child.resolve()] * 3
        )
        return
    target = (child / "object") if kind == "readonly_inside" else (tmp_path / "outside")
    target.write_bytes(b"git object")
    target.chmod(stat.S_IREAD)
    retried: list[Path] = []

    def rmtree(p: Path, *, onerror: Any) -> None:
        try:
            raise PermissionError("ro")
        except PermissionError:

            def rm(fp: str) -> None:
                retried.append(Path(fp))
                assert Path(fp).stat().st_mode & stat.S_IWRITE
                Path(fp).unlink()

            onerror(
                rm if kind == "readonly_inside" else (lambda fp: retried.append(Path(fp))),
                str(target),
                sys.exc_info(),
            )
        if kind == "readonly_inside":
            p.rmdir()

    monkeypatch.setattr(runner.shutil, "rmtree", rmtree)
    assert runner._remove_tree_with_retry(tmp_path, child) is (kind == "readonly_inside")
    assert retried == ([target.resolve()] if kind == "readonly_inside" else [])
    if kind == "readonly_outside":
        assert target.read_bytes() == b"git object"


def _mock_orchestrator(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    manifest: MutationManifest,
    detector_results: Iterator[tuple[int | None, bool, int, str | None]],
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
    attempts: list[Path] = []
    mats = {p: b"synthetic" for p in runner._controlled_paths(manifest)}
    snap = runner._MainSnapshot(b"status", b"worktrees", ())
    for attr, fn in (
        ("load_mutation_manifest", lambda _r: manifest),
        ("_create_workspace_root", lambda: ws),
        ("_validate_subject", lambda *_a: None),
        ("_assert_controlled_paths_at_subject", lambda *_a: None),
        ("assert_no_checkout_filters", lambda *_a: None),
        ("subject_materials", lambda *_a: mats),
        ("checkout_matches_materials", lambda *_a: True),
        ("material_file_matches", lambda *_a: True),
        ("loaded_engine_matches", lambda *_a: True),
        ("_digest", lambda *_a: "a" * 64),
        ("mutation_bytes", lambda *_a: b"synthetic mutation"),
        ("_snapshot_main_tree", lambda *_a: snap),
        ("_main_tree_unchanged", lambda *_a: unchanged),
        ("_remove_worktree_with_retry", lambda *_a: cleanup_ok),
        ("_remove_tree_with_retry", lambda *_a: True),
    ):
        monkeypatch.setattr(runner, attr, fn)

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
                t = next(i for i in facts["cases"] if i["case"] == case)
                t.update(call="failed", failure={"exception": exc, "anchor": anc, "semantic": sem})
            rep = protocol.encode_report(facts)
        return (
            ec,
            to,
            dur,
            rsn,
            rep,
            _clean_lifecycle(rep, ec) if rep is not None and ec is not None else None,
        )

    monkeypatch.setattr(runner, "_create_detached_worktree", create)
    monkeypatch.setattr(runner, "_run_detector", detector)
    monkeypatch.setattr(
        runner,
        "_apply_mutation",
        lambda *_a: (
            (_ for _ in ()).throw(runner.MutationRunError(apply_failure)) if apply_failure else None
        ),
    )
    return attempts


def test_orchestrator_returns_five_ordered_success_facts_without_persistence(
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
    assert all(
        p.baseline_exit_code == 0
        and p.mutant_exit_code == 1
        and p.duration_ms == 5
        and p.reason_code is None
        and p.baseline_lifecycle == _clean_lifecycle(p.baseline_report, 0)
        and p.mutant_lifecycle == _clean_lifecycle(p.mutant_report, 1)
        for p in res.probes
        if p.baseline_report and p.mutant_report
    )
    assert res.main_tree_unchanged is True and res.reason_code is None


@pytest.mark.parametrize(
    "drift", ["material_file_matches", "loaded_engine_matches", "create_root_err"]
)
def test_orchestrator_preflight_rejections_before_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: MutationManifest, drift: str
) -> None:
    attempts = _mock_orchestrator(monkeypatch, tmp_path, manifest, iter(()))
    if drift == "create_root_err":
        monkeypatch.setattr(
            runner,
            "_create_workspace_root",
            lambda: (_ for _ in ()).throw(runner.MutationRunError("MUTATION_WORKSPACE_INVALID")),
        )
        exp = "MUTATION_WORKSPACE_INVALID"
    else:
        monkeypatch.setattr(runner, drift, lambda *_a: False)
        exp = "MUTATION_SUBJECT_DRIFT"
    with pytest.raises(ContractError) as caught:
        _authorized_run(tmp_path, SUBJECT)
    assert caught.value.code == exp and attempts == []


@pytest.mark.parametrize(
    "case",
    [
        "baseline_fail",
        "baseline_to",
        "mutant_to",
        "apply_fail",
        "create_fail",
        "cleanup_fail",
        "body_contract_err",
        "cleanup_contract_err",
        "main_changed",
        "cleanup_unknown_b",
        "cleanup_unknown_m",
        "missing_rep_b",
        "missing_rep_m",
        "mutant_setup_fail",
        "isolated_drift",
        "isolated_oserror",
        "scratch_oserror",
    ],
)
def test_orchestrator_stops_and_normalizes_faults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: MutationManifest, case: str
) -> None:
    det_seq = {
        "baseline_fail": [(1, False, 3, None)],
        "baseline_to": [(None, True, 3, "MUTATION_DETECTOR_TIMEOUT")],
        "mutant_to": [(0, False, 2, None), (None, True, 4, "MUTATION_DETECTOR_TIMEOUT")],
        "apply_fail": [(0, False, 4, None)],
        "cleanup_unknown_b": [(None, False, 1, "MUTATION_PROCESS_CLEANUP_UNKNOWN")],
        "cleanup_unknown_m": [
            (0, False, 1, None),
            (None, False, 1, "MUTATION_PROCESS_CLEANUP_UNKNOWN"),
        ],
    }.get(case, [(0, False, 1, None), (1, False, 1, None)])
    attempts = _mock_orchestrator(
        monkeypatch,
        tmp_path,
        manifest,
        iter(det_seq),
        apply_failure="MUTATION_OPERATOR_PRECONDITION_FAILED" if case == "apply_fail" else None,
        create_failure_at=1 if case == "create_fail" else None,
        cleanup_ok=case not in {"cleanup_fail", "main_changed"},
        unchanged=case != "main_changed",
    )
    removed: list[Path] = []
    if case in {"cleanup_unknown_b", "cleanup_unknown_m"}:
        monkeypatch.setattr(
            runner, "_remove_worktree_with_retry", lambda _r, _h, _w, p: removed.append(p) is None
        )
        monkeypatch.setattr(
            runner, "_remove_tree_with_retry", lambda _p, p: removed.append(p) is None
        )
    elif case in {"missing_rep_b", "missing_rep_m"}:
        rep = protocol.encode_report(_synthetic_report("MUT-V2-001"))
        facts = iter(
            [(0, False, 1, None, rep, _clean_lifecycle(rep, 0)), (1, False, 1, None, None, None)]
            if case == "missing_rep_m"
            else [(0, False, 1, None, None, None)]
        )
        monkeypatch.setattr(runner, "_run_detector", lambda *_a: next(facts))
    elif case == "mutant_setup_fail":
        base, mut = _synthetic_report("MUT-V2-001"), _synthetic_report("MUT-V2-001")
        mut["cases"][0]["setup"], mut["cases"][0]["call"] = "failed", "skipped"
        facts = iter(
            (c, False, 1, None, raw, _clean_lifecycle(raw, c))
            for c, raw in enumerate((protocol.encode_report(base), protocol.encode_report(mut)))
        )
        monkeypatch.setattr(runner, "_run_detector", lambda *_a: next(facts))
    elif case == "body_contract_err":
        monkeypatch.setattr(
            runner,
            "_create_detached_worktree",
            lambda *_a: (_ for _ in ()).throw(
                ContractError("h", code="MUTATION_WORKSPACE_INVALID")
            ),
        )
    elif case == "cleanup_contract_err":
        monkeypatch.setattr(
            runner,
            "_remove_worktree_with_retry",
            lambda *_a: (_ for _ in ()).throw(
                ContractError("h", code="MUTATION_WORKSPACE_INVALID")
            ),
        )
    elif case in {"isolated_drift", "isolated_oserror"}:
        calls = 0

        def load_man(_r: Path) -> MutationManifest:
            nonlocal calls
            calls += 1
            if calls == 1:
                return manifest
            if case == "isolated_oserror":
                raise OSError("unreadable")
            return replace(manifest, manifest_id="drifted")

        monkeypatch.setattr(runner, "load_mutation_manifest", load_man)
    elif case == "scratch_oserror":
        orig_mkdir = Path.mkdir
        monkeypatch.setattr(
            runner, "_remove_tree_with_retry", lambda _p, p: removed.append(p) is None or True
        )
        monkeypatch.setattr(
            Path,
            "mkdir",
            lambda s, *a, **kw: (
                (_ for _ in ()).throw(OSError("no"))
                if s.name.endswith("-tmp")
                else orig_mkdir(s, *a, **kw)
            ),
        )
    res = _authorized_run(tmp_path, SUBJECT)
    exp = {
        "baseline_fail": "MUTATION_BASELINE_FAILED",
        "baseline_to": "MUTATION_DETECTOR_TIMEOUT",
        "mutant_to": "MUTATION_DETECTOR_TIMEOUT",
        "apply_fail": "MUTATION_OPERATOR_PRECONDITION_FAILED",
        "create_fail": "MUTATION_WORKTREE_CREATE_FAILED",
        "cleanup_fail": "MUTATION_WORKTREE_CLEANUP_FAILED",
        "body_contract_err": "MUTATION_WORKSPACE_INVALID",
        "cleanup_contract_err": "MUTATION_WORKTREE_CLEANUP_FAILED",
        "main_changed": "MUTATION_MAIN_TREE_CHANGED",
        "cleanup_unknown_b": "MUTATION_PROCESS_CLEANUP_UNKNOWN",
        "cleanup_unknown_m": "MUTATION_PROCESS_CLEANUP_UNKNOWN",
        "missing_rep_b": "MUTATION_DETECTOR_REPORT_INVALID",
        "missing_rep_m": "MUTATION_DETECTOR_REPORT_INVALID",
        "mutant_setup_fail": "MUTATION_DETECTOR_REPORT_INVALID",
        "isolated_drift": "MUTATION_SUBJECT_DRIFT",
        "isolated_oserror": "MUTATION_SUBJECT_DRIFT",
        "scratch_oserror": "MUTATION_WORKSPACE_INVALID",
    }[case]
    assert res.reason_code == exp and all(
        p.reason_code == "MUTATION_NOT_EXECUTED" for p in res.probes[1:]
    )
    if case in {"cleanup_unknown_b", "cleanup_unknown_m"}:
        assert len(attempts) == 1 and attempts[0].exists() and removed == []
    if case == "scratch_oserror":
        assert len(removed) == 1 and removed[0].name.startswith("aiflow-mutation-unit-")


@pytest.mark.parametrize(
    ("failure", "cleanup_ok", "expected"),
    [
        (ContractError("s", code="MUTATION_SUBJECT_INVALID"), True, "MUTATION_SUBJECT_INVALID"),
        (OSError("h"), True, "MUTATION_WORKSPACE_INVALID"),
        (
            ContractError("s", code="MUTATION_SUBJECT_INVALID"),
            False,
            "MUTATION_WORKTREE_CLEANUP_FAILED",
        ),
    ],
)
def test_preflight_errors_clean_workspace_and_override_on_cleanup_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest: MutationManifest,
    failure: Exception,
    cleanup_ok: bool,
    expected: str,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    cleaned: list[Path] = []
    monkeypatch.setattr(runner, "load_mutation_manifest", lambda _r: manifest)
    monkeypatch.setattr(runner, "_create_workspace_root", lambda: ws)
    monkeypatch.setattr(runner, "_validate_subject", lambda *_a: (_ for _ in ()).throw(failure))
    monkeypatch.setattr(
        runner, "_remove_tree_with_retry", lambda _p, p: (cleaned.append(p) is None) and cleanup_ok
    )
    with pytest.raises(ContractError) as caught:
        _authorized_run(tmp_path, SUBJECT)
    assert caught.value.code == expected and cleaned == [ws]


@pytest.mark.parametrize(
    ("mutation_id", "case_name", "exc", "anchor", "semantic"),
    [
        ("MUT-V2-001", "only", "policy_error", "policy_valid", "policy_check_reference_invalid"),
        ("MUT-V2-002", "same_actor", "assertion_error", "actor_unexpected", "actor_sentinel"),
        ("MUT-V2-003", "only", "assertion_error", "approval_assert", "none"),
        ("MUT-V2-004", "only", "assertion_error", "gate_assert", "none"),
        ("MUT-V2-005", "only", "pytest_failed", "snapshot_raises", "missing_contract_error"),
    ],
)
def test_report_classifies_only_the_reviewed_call(
    mutation_id: str, case_name: str, exc: str, anchor: str, semantic: str
) -> None:
    rep = _synthetic_report(mutation_id)
    assert (
        protocol.classify_report(
            rep, mutation_id=mutation_id, target_sha256="a" * 64, exit_code=0, baseline=True
        )
        == "passed"
    )
    assert (
        protocol.classify_report(
            rep, mutation_id=mutation_id, target_sha256="a" * 64, exit_code=0, baseline=False
        )
        == "survived"
    )
    next(c for c in rep["cases"] if c["case"] == case_name).update(
        call="failed", failure={"exception": exc, "anchor": anchor, "semantic": semantic}
    )
    assert (
        protocol.classify_report(
            rep, mutation_id=mutation_id, target_sha256="a" * 64, exit_code=1, baseline=False
        )
        == "killed"
    )
    assert (
        protocol.classify_report(
            rep, mutation_id=mutation_id, target_sha256="a" * 64, exit_code=0, baseline=False
        )
        == "unverified"
    )
    assert (
        protocol.classify_report(
            rep, mutation_id=mutation_id, target_sha256="a" * 64, exit_code=1, baseline=True
        )
        == "unverified"
    )


@pytest.mark.parametrize(
    "fault",
    [
        "setup",
        "teardown",
        "wrong_call",
        "skip",
        "xfail",
        "xpass",
        "reference",
        "duplicate_case",
        "extra_case",
        "version",
        "target",
        "platform",
        "unknown_field",
    ],
)
def test_protocol_rejects_unverified_or_drifted_synthetic_reports(fault: str) -> None:
    rep = _synthetic_report("MUT-V2-002")
    if fault in {"duplicate_case", "extra_case", "version", "target", "platform", "unknown_field"}:
        if fault == "duplicate_case":
            rep["cases"][1]["case"] = "blank"
        elif fault == "extra_case":
            rep["cases"].append(dict(rep["cases"][0]))
        elif fault == "version":
            rep["pytest"] = "8.0.0"
        elif fault == "target":
            rep["imports"]["target_sha256"] = _DIGEST
        elif fault == "platform":
            rep["platform"] = "linux"
        else:
            rep["private_path"] = "discard"
        with pytest.raises(ValueError):
            protocol.parse_report(protocol.encode_report(rep), "MUT-V2-002", "a" * 64)
        return
    t = rep["cases"][1]
    t.update(
        call="failed",
        failure={
            "exception": "assertion_error",
            "anchor": "actor_unexpected",
            "semantic": "actor_sentinel",
        },
    )
    if fault == "setup":
        t.update(setup="failed", call="notrun", failure=None)
    elif fault == "teardown":
        t["teardown"] = "failed"
    elif fault == "wrong_call":
        t["failure"]["semantic"] = "unknown"
    elif fault == "reference":
        rep["imports"]["reference_ok"] = False
    else:
        rep["cases"][0]["call"] = {"skip": "skipped", "xfail": "xfailed", "xpass": "xpassed"}[fault]
    assert (
        protocol.classify_report(
            rep, mutation_id="MUT-V2-002", target_sha256="a" * 64, exit_code=1, baseline=False
        )
        == "unverified"
    )


def test_protocol_rejects_duplicate_json_keys_trailing_bytes_and_overflow() -> None:
    data = protocol.encode_report(_synthetic_report("MUT-V2-001"))
    dup = data.replace(b'"complete":true', b'"complete":true,"complete":true')
    for bad in (dup, data + b" ", b"x" * (protocol.MAX_REPORT_BYTES + 1)):
        with pytest.raises(ValueError):
            protocol.parse_report(bad, "MUT-V2-001", "a" * 64)


@pytest.mark.parametrize(
    ("mutation_id", "line", "error", "expected"),
    [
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
            "MUT-V2-003",
            148,
            AssertionError("private"),
            ("assertion_error", "approval_assert", "none"),
        ),
        ("MUT-V2-004", 169, AssertionError("private"), ("assertion_error", "gate_assert", "none")),
        (
            "MUT-V2-005",
            164,
            pytest.fail.Exception("DID NOT RAISE ContractError"),
            ("pytest_failed", "snapshot_raises", "missing_contract_error"),
        ),
    ],
)
def test_reporter_synthetic_failure_tokens_are_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation_id: str,
    line: int,
    error: BaseException,
    expected: tuple[str, str, str],
) -> None:
    det = tmp_path / "test_detector.py"
    det.write_text("synthetic", encoding="utf-8")
    entry = SimpleNamespace(path=det, lineno=line - 1)
    trace = [entry]
    if mutation_id == "MUT-V2-005":
        trace.extend(
            SimpleNamespace(
                path=tmp_path / "pi.py",
                lineno=0,
                frame=SimpleNamespace(code=SimpleNamespace(raw=c)),
            )
            for c in (
                type(pytest.raises(ContractError)).__exit__.__code__,
                type(pytest.fail).__call__.__code__,
            )
        )
    call = SimpleNamespace(excinfo=SimpleNamespace(value=error, traceback=trace))
    monkeypatch.setattr(reporter, "_PYTEST", pytest)
    fail = reporter._failure(mutation_id, None, call, det)
    assert (
        fail["exception"],
        fail["anchor"],
        fail["semantic"],
    ) == expected and "private" not in json.dumps(fail)
    entry.lineno += -1 if mutation_id == "MUT-V2-002" else 1
    assert reporter._failure(mutation_id, None, call, det)["anchor"] == "unknown"


def test_reporter_inner_frame_real_raises_and_file_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    det, inner = tmp_path / "test_detector.py", tmp_path / "production.py"
    det.write_bytes(b"# d\nassert True\n")
    inner.write_text("synthetic", encoding="utf-8")
    for mid, ln in (("MUT-V2-003", 148), ("MUT-V2-004", 169)):
        c = SimpleNamespace(
            excinfo=SimpleNamespace(
                value=AssertionError("u"),
                traceback=[
                    SimpleNamespace(path=det, lineno=ln - 1),
                    SimpleNamespace(path=inner, lineno=18),
                ],
            )
        )
        assert reporter._failure(mid, None, c, det) == {
            "exception": "unknown",
            "anchor": "unknown",
            "semantic": "unknown",
        }
    with pytest.raises(pytest.fail.Exception) as missing:
        with pytest.raises(ContractError):
            pass
    c5 = SimpleNamespace(
        excinfo=SimpleNamespace(
            value=missing.value,
            traceback=[SimpleNamespace(path=det, lineno=163), *list(missing.traceback)[-2:]],
        )
    )
    monkeypatch.setattr(reporter, "_PYTEST", pytest)
    assert reporter._failure("MUT-V2-005", None, c5, det) == {
        "exception": "pytest_failed",
        "anchor": "snapshot_raises",
        "semantic": "missing_contract_error",
    }
    exp_dig = hashlib.sha256(b"# d\nassert True\n").hexdigest()
    det.write_bytes(b"# d\r\nassert True\r\n")
    assert reporter._test_digest(det) == exp_dig
    det.write_bytes(b"# d\rassert True\r\n")
    with pytest.raises(ValueError, match="invalid detector line ending"):
        reporter._test_digest(det)
    (tmp_path / "tests").mkdir()
    tfile = tmp_path / "tests/test_detector.py"
    tfile.touch()
    assert reporter._safe_file(tmp_path, "tests/test_detector.py") == tfile
    with pytest.raises(ValueError, match="invalid controlled file"):
        reporter._safe_file(tmp_path, "tests")
    with pytest.raises(ValueError, match="invalid controlled directory"):
        reporter._safe_file(tmp_path, "tests/test_detector.py/child.py")


@pytest.mark.parametrize("mutation_id", tuple(protocol.CASES))
def test_reporter_checks_target_and_direct_import_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation_id: str
) -> None:
    contract = list(reporter._CONTRACTS[mutation_id])
    det, tgt = tmp_path / contract[0], tmp_path / contract[3]
    pkg_p, err_p = tmp_path / "src/aiflow/__init__.py", tmp_path / "src/aiflow/errors.py"
    for p in (det, tgt, pkg_p, err_p):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# synthetic\n", encoding="utf-8")
    contract[1] = reporter._test_digest(det)
    contracts = {**reporter._CONTRACTS, mutation_id: tuple(contract)}
    monkeypatch.setattr(reporter, "_CONTRACTS", contracts)
    pkg, errs, mod, d_mod = (
        ModuleType("aiflow"),
        ModuleType("aiflow.errors"),
        ModuleType(contract[4]),
        ModuleType("test_detector"),
    )
    pkg.__file__, errs.__file__, mod.__file__, d_mod.__file__ = (
        str(pkg_p),
        str(err_p),
        str(tgt),
        str(det),
    )
    errs.PolicyError, errs.ContractError = (
        type("PolicyError", (Exception,), {}),
        type("ContractError", (Exception,), {}),
    )
    exec(compile(f"def {contract[5]}():\n    pass\n", str(tgt), "exec"), mod.__dict__)
    fn = getattr(mod, contract[5])
    exec(compile(f"def {contract[2]}():\n    pass\n", str(det), "exec"), d_mod.__dict__)
    mods = {"aiflow": pkg, "aiflow.errors": errs, contract[4]: mod}
    if mutation_id == "MUT-V2-002":
        svc, hlp, sup = (
            ModuleType("aiflow.verification_service"),
            ModuleType("test_begin_close_commands"),
            ModuleType("tests._support"),
        )
        sp, hp, sup_p = (
            tmp_path / "src/aiflow/verification_service.py",
            tmp_path / "tests/integration/test_begin_close_commands.py",
            tmp_path / "tests/_support.py",
        )
        sp.write_text("# s\n", encoding="utf-8")
        hp.write_text("# s\n", encoding="utf-8")
        sup_p.write_text("# s\n", encoding="utf-8")
        svc.__file__, hlp.__file__, sup.__file__ = str(sp), str(hp), str(sup_p)
        svc.validate_verifier_actor = fn
        for n in ("create_repository", "start", "make_ready", "commit_all"):
            exec(compile(f"def {n}():\n    pass\n", str(hp), "exec"), hlp.__dict__)
            setattr(d_mod, n, getattr(hlp, n))
        exec(compile("def run_git():\n    pass\n", str(sup_p), "exec"), sup.__dict__)
        d_mod.run_git = sup.run_git
        mods[svc.__name__], mods[hlp.__name__], mods[sup.__name__] = svc, hlp, sup
        d_mod.verification_service, d_mod.ContractError = svc, errs.ContractError
    elif mutation_id in {"MUT-V2-003", "MUT-V2-004"}:
        setattr(d_mod, contract[4].rsplit(".", 1)[1], mod)
    else:
        setattr(d_mod, contract[5], fn)
        setattr(
            d_mod,
            "PolicyError" if mutation_id == "MUT-V2-001" else "ContractError",
            errs.PolicyError if mutation_id == "MUT-V2-001" else errs.ContractError,
        )
    monkeypatch.setattr(reporter, "sys", SimpleNamespace(modules=mods))
    ini, cf_p = tmp_path / "pyproject.toml", tmp_path / "tests/conftest.py"
    ini.write_text("# s\n", encoding="utf-8")
    cf_p.write_text("# s\n", encoding="utf-8")
    cf = ModuleType("conftest")
    cf.__file__ = str(cf_p)
    plugins = {cf}
    item = SimpleNamespace(
        module=d_mod,
        obj=getattr(d_mod, contract[2]),
        config=SimpleNamespace(
            rootpath=tmp_path,
            inipath=ini,
            pluginmanager=SimpleNamespace(get_plugins=lambda: plugins),
        ),
    )
    dig = hashlib.sha256(tgt.read_bytes()).hexdigest()
    assert reporter._reference_ok(mutation_id, tmp_path, dig, item)
    with monkeypatch.context() as patch:
        patch.setattr(pkg, "__file__", None)
        assert not reporter._reference_ok(mutation_id, tmp_path, dig, item)
    item.obj = lambda: None
    assert not reporter._reference_ok(mutation_id, tmp_path, dig, item)
    item.obj = getattr(d_mod, contract[2])
    plugins.clear()
    assert not reporter._reference_ok(mutation_id, tmp_path, dig, item)
    plugins.add(cf)
    item.config.inipath = tmp_path / "other.toml"
    assert not reporter._reference_ok(mutation_id, tmp_path, dig, item)
    item.config.inipath = ini
    pkg.__file__ = str(det)
    assert not reporter._reference_ok(mutation_id, tmp_path, dig, item)
    pkg.__file__ = str(pkg_p)
    assert not reporter._reference_ok(mutation_id, tmp_path, "0" * 64, item)
    if mutation_id == "MUT-V2-002":
        d_mod.create_repository = lambda: None
        assert not reporter._reference_ok(mutation_id, tmp_path, dig, item)
        d_mod.create_repository = hlp.create_repository
        svc.validate_verifier_actor = lambda: None
    elif mutation_id in {"MUT-V2-003", "MUT-V2-004"}:
        setattr(d_mod, contract[4].rsplit(".", 1)[1], object())
    else:
        setattr(d_mod, contract[5], lambda: None)
    assert not reporter._reference_ok(mutation_id, tmp_path, dig, item)


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "stderr",
        "stdout_overflow",
        "stderr_overflow",
        "execution_error",
        "timed_out",
        "cleanup_unknown",
        "no_receipt",
        "early_stop",
        "early_stop_with_output",
        "early_stop_without_cleanup",
        "incomplete_report",
        "job_empty",
        "stdout_eof",
        "stderr_eof",
        "closed",
        "created_suspended",
        "assigned",
        "initial_membership",
        "resumed",
        "terminate_requested",
    ],
)
def test_process_adapter_requires_complete_child_and_channel_observations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str | None,
    completed_job_receipt: dict[str, object],
) -> None:
    from aiflow.process_runner import NodeProcessResult

    data = protocol.encode_report(_synthetic_report("MUT-V2-001"))
    lc, receipt = _clean_lifecycle(data, 1), completed_job_receipt
    res = NodeProcessResult(1, False, data, b"", False, False, "confirmed", False, receipt)
    if fault in receipt:
        receipt[fault] = not receipt[fault]
    elif fault == "stderr":
        res = replace(res, stderr=b"unexpected")
    elif fault in {"stdout_overflow", "stderr_overflow", "execution_error", "timed_out"}:
        res = replace(res, **{fault: True})
    elif fault == "cleanup_unknown":
        res = replace(res, cleanup="unknown")
    elif fault == "no_receipt":
        res = replace(res, receipt=None)
    elif fault in {"early_stop", "early_stop_with_output", "early_stop_without_cleanup"}:
        res = replace(
            res,
            returncode=protocol.EARLY_STOP_EXIT_CODE,
            stdout=b"unexpected" if fault == "early_stop_with_output" else b"",
            receipt=None if fault == "early_stop_without_cleanup" else receipt,
        )
    elif fault == "incomplete_report":
        res = replace(res, returncode=2, stdout=b"")
    cmds: list[tuple[str, ...]] = []
    monkeypatch.setattr(process, "run_node_process", lambda argv, **_kw: cmds.append(argv) or res)
    out = process.run_bounded_process(
        [sys.executable, "synthetic.py"],
        cwd=tmp_path,
        env={"PATH": "fixed"},
        timeout_seconds=60,
        max_output_bytes=16384,
    )
    assert cmds == [(sys.executable, "synthetic.py")]
    if fault is None:
        assert (
            out.reason is None
            and not out.cleanup_unknown
            and out.report == data
            and out.lifecycle == lc
        )
    else:
        assert out.reason is not None and out.report is None and out.lifecycle is None
        if fault in {"cleanup_unknown", "early_stop_without_cleanup"}:
            assert out.cleanup_unknown
        if fault == "early_stop":
            assert out.reason == "pytest_early_stop" and not out.cleanup_unknown
        if fault in {"early_stop_with_output", "incomplete_report"}:
            assert out.reason == "report_incomplete" and not out.cleanup_unknown


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "duplicate_collection",
        "missing_collection",
        "missing_sessionfinish",
        "duplicate_sessionfinish",
        "missing_call",
        "missing_teardown",
        "call_before_setup",
        "teardown_before_call",
        "failed_setup",
        "skipped_setup",
        "xfailed_setup",
        "duplicate_setup",
        "unknown_node",
        "unknown_phase",
        "mismatched_report_node",
        "mismatched_call_phase",
    ],
)
def test_report_requires_one_complete_pytest_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    monkeypatch.setattr(reporter, "_PYTEST", pytest)
    monkeypatch.setattr(reporter, "_reference_ok", lambda *_a: True)
    inst = reporter._Reporter("MUT-V2-001", tmp_path, "a" * 64)
    item = SimpleNamespace(nodeid=next(iter(inst.nodes)))
    session = SimpleNamespace(items=[item])
    stopped_setup = fault in {"failed_setup", "skipped_setup", "xfailed_setup"}

    def session_report() -> dict[str, Any]:
        for _ in range(int(fault != "missing_collection") + int(fault == "duplicate_collection")):
            inst.pytest_collection_finish(session)
        phases = ["setup", "call", "teardown"]
        if fault == "missing_call" or stopped_setup:
            phases.remove("call")
        elif fault == "missing_teardown":
            phases.remove("teardown")
        elif fault == "call_before_setup":
            phases = ["call", "setup", "teardown"]
        elif fault == "teardown_before_call":
            phases = ["setup", "teardown", "call"]
        elif fault == "duplicate_setup":
            phases.insert(1, "setup")
        elif fault == "unknown_phase":
            phases[1] = "unknown"
        if fault == "unknown_node":
            item.nodeid = "uncollected"
        for ph in phases:
            hook = inst.pytest_runtest_makereport(
                item,
                SimpleNamespace(
                    excinfo=None, when="setup" if fault == "mismatched_call_phase" else ph
                ),
            )
            next(hook)
            ev = SimpleNamespace(
                nodeid="other" if fault == "mismatched_report_node" else item.nodeid,
                outcome="passed",
                when=ph,
            )
            if ph == "setup" and stopped_setup:
                ev.outcome = "failed" if fault == "failed_setup" else "skipped"
                if fault == "xfailed_setup":
                    ev.wasxfail, ev.skipped = "expected", True
            with pytest.raises(StopIteration):
                hook.send(SimpleNamespace(get_result=lambda r=ev: r))
        if fault != "missing_sessionfinish":
            inst.pytest_sessionfinish(session, 1 if fault == "failed_setup" else 0)
        if fault == "duplicate_sessionfinish":
            inst.pytest_sessionfinish(session, 0)
        return inst.report()

    if fault is not None:
        with pytest.raises((ValueError, pytest.exit.Exception)):
            session_report()
        assert inst.stopped_before_call() is stopped_setup
        return
    rep = session_report()
    assert (
        not inst.stopped_before_call()
        and protocol.classify_report(
            rep, mutation_id="MUT-V2-001", target_sha256="a" * 64, exit_code=0, baseline=True
        )
        == "passed"
    )


def test_reporter_rejects_partial_actor_detector_collection(
    tmp_path: Path, manifest: MutationManifest, monkeypatch: pytest.MonkeyPatch
) -> None:
    det = next(m for m in manifest.mutations if m.mutation_id == "MUT-V2-002")
    sess = SimpleNamespace(
        items=[SimpleNamespace(nodeid=f"{det.expected_detector}[ -VERIFIER_ACTOR_REQUIRED]")]
    )
    monkeypatch.setattr(reporter, "_PYTEST", pytest)
    inst = reporter._Reporter(det.mutation_id, tmp_path, "a" * 64)
    with pytest.raises(pytest.exit.Exception, match="invalid detector collection") as stopped:
        inst.pytest_collection_finish(sess)
    assert stopped.value.returncode == 2
    inst.pytest_sessionfinish(sess, stopped.value.returncode)
    with pytest.raises(ValueError, match="invalid detector run"):
        inst.report()


@pytest.mark.parametrize(
    "fault",
    [
        "unexpected_stdin",
        "unknown_detector",
        pytest.param(
            "missing_files", marks=pytest.mark.skipif(not _FIXED_DETECTOR, reason="fixed-runtime")
        ),
        pytest.param(
            "wrong_digest", marks=pytest.mark.skipif(not _FIXED_DETECTOR, reason="fixed-runtime")
        ),
    ],
)
def test_reporter_rejects_invalid_inputs_without_emitting_report(
    tmp_path: Path, manifest: MutationManifest, fault: str
) -> None:
    decl = manifest.mutations[0]
    dig = hashlib.sha256((REPOSITORY_ROOT / decl.target).read_bytes()).hexdigest()
    args = [
        "unknown" if fault == "unknown_detector" else decl.mutation_id,
        str(tmp_path if fault == "missing_files" else REPOSITORY_ROOT),
        "0" * 64 if fault == "wrong_digest" else dig,
    ]
    res = _run_reporter(
        tmp_path, args, stdin_bytes=b"unexpected" if fault == "unexpected_stdin" else None
    )
    assert (res.returncode, res.stdout, res.stderr) == (2, b"", b"")


@pytest.mark.skipif(not _FIXED_DETECTOR, reason="fixed native detector environment")
@pytest.mark.parametrize("index", range(5))
def test_reporter_records_each_node_of_the_unmodified_detector(
    tmp_path: Path, manifest: MutationManifest, index: int
) -> None:
    decl = manifest.mutations[index]
    dig = hashlib.sha256((REPOSITORY_ROOT / decl.target).read_bytes()).hexdigest()
    res = _run_reporter(tmp_path, [decl.mutation_id, str(REPOSITORY_ROOT), dig])
    assert res.returncode == 0 and res.stderr == b""
    rep = protocol.parse_report(res.stdout, decl.mutation_id, dig)
    assert [c["case"] for c in rep["cases"]] == (
        ["blank", "same_actor"] if index == 1 else ["only"]
    )
    assert (
        protocol.classify_report(
            rep,
            mutation_id=decl.mutation_id,
            target_sha256=dig,
            exit_code=res.returncode,
            baseline=True,
        )
        == "passed"
    )


@pytest.mark.parametrize("size", [0, 16 * 1024 + 1, True])
def test_process_adapter_rejects_invalid_report_budget_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    monkeypatch.setattr(
        process, "run_node_process", lambda *_a, **_kw: pytest.fail("unexpected child")
    )
    out = process.run_bounded_process(
        [sys.executable], cwd=tmp_path, env={}, timeout_seconds=60, max_output_bytes=size
    )
    assert out.reason == "invalid_input" and out.lifecycle is None and out.report is None


@pytest.mark.parametrize("platform,arch", [("linux", "linux-x86_64"), ("win32", "win32")])
def test_process_preflight_rejects_unsupported_platform_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, arch: str
) -> None:
    monkeypatch.setattr(process, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(process.sysconfig, "get_platform", lambda: arch)
    monkeypatch.setattr(
        process, "run_node_process", lambda *_a, **_kw: pytest.fail("unexpected child")
    )
    with pytest.raises(ContractError) as caught:
        process.preflight_mutation_runtime(tmp_path, {})
    assert caught.value.code == "MUTATION_EVIDENCE_INPUT_MISMATCH"


@pytest.mark.parametrize(
    "fault", [None, "assigned", "stdout_eof", "stderr_eof", "wrong_version", "not_started"]
)
def test_process_preflight_requires_version_from_the_completed_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    completed_job_receipt: dict[str, object],
    fault: str | None,
) -> None:
    from aiflow.process_runner import NodeProcessResult

    monkeypatch.setattr(
        process, "sys", SimpleNamespace(platform="win32", executable=sys.executable)
    )
    monkeypatch.setattr(process.sysconfig, "get_platform", lambda: "win-amd64")
    ver = b"3.11 9.1.1" if fault != "wrong_version" else b"3.11 9.1.0"
    if fault in completed_job_receipt:
        completed_job_receipt[fault] = False
    res = NodeProcessResult(
        0, False, ver, b"", False, False, "confirmed", False, completed_job_receipt
    )
    if fault == "not_started":
        res = replace(
            res,
            returncode=None,
            stdout=b"",
            cleanup="not_started",
            execution_error=True,
            receipt=None,
        )

    def fake_run(argv: tuple[str, ...], **kw: Any) -> NodeProcessResult:
        assert (
            argv[:4] == (sys.executable, "-I", "-B", "-c")
            and len(argv) == 5
            and kw["cwd"] == tmp_path
            and kw["environment"] == {"PATH": "fixed"}
            and kw["timeout_seconds"] == 10
            and kw["max_output_bytes"] == 64
        )
        return res

    monkeypatch.setattr(process, "run_node_process", fake_run)
    if fault is None:
        process.preflight_mutation_runtime(tmp_path, {"PATH": "fixed"})
    else:
        with pytest.raises(ContractError) as caught:
            process.preflight_mutation_runtime(tmp_path, {"PATH": "fixed"})
        assert caught.value.code == "MUTATION_EVIDENCE_INPUT_MISMATCH"
