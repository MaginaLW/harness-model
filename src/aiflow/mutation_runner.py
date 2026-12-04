"""Execute the fixed Phase 02 mutations in disposable, isolated worktrees."""

from __future__ import annotations

import ast
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import monotonic
from types import TracebackType
from typing import Callable, TypeVar

from aiflow.errors import ContractError
from aiflow.mutation_manifest import (
    CANONICAL_MANIFEST_PATH,
    MutationDeclaration,
    MutationManifest,
    load_mutation_manifest,
)
from aiflow.mutation_materials import (
    checkout_matches_materials,
    git_environment,
    loaded_engine_matches,
    material_file_matches,
    sha256_bytes,
    subject_materials,
)
from aiflow.mutation_process import ProcessLifecycle, run_bounded_process
from aiflow.mutation_protocol import classify_report, parse_report

_T = TypeVar("_T")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_TIMEOUT_SECONDS = 60
_OPERATOR_BINDINGS = {
    "drop_targeted_mutation_required_check": ("src/aiflow/policy.py", "_validate_cross_file"),
    "allow_same_verifier_actor": ("src/aiflow/verifier_service.py", "validate_verifier_actor"),
    "allow_nonpassing_required_check": ("src/aiflow/approval.py", "_v2_evidence_current"),
    "accept_non_killed_mutation": ("src/aiflow/gate.py", "_v2_gate_facts"),
    "ignore_snapshot_mismatch": ("src/aiflow/evidence.py", "validate_v2_snapshot"),
}
_GUARD_SPECS: dict[tuple[str, str], tuple[str, str | None]] = {
    ("allow_same_verifier_actor", "validate_verifier_actor"): (
        "implementer == verifier",
        "VERIFIER_ACTOR_NOT_INDEPENDENT",
    ),
    ("allow_nonpassing_required_check", "_v2_evidence_current"): (
        "any((by_id[identifier].get('status') != 'passed' for identifier in expected))",
        None,
    ),
    ("ignore_snapshot_mismatch", "validate_v2_snapshot"): (
        "not isinstance(snapshot, str) or snapshot != verification_snapshot_sha256(evidence)",
        "EVIDENCE_SNAPSHOT_STALE",
    ),
}
_REASON_MAP = {
    "timeout": "MUTATION_DETECTOR_TIMEOUT",
    "overflow": "MUTATION_DETECTOR_REPORT_INVALID",
    "read_error": "MUTATION_DETECTOR_REPORT_INVALID",
    "report_incomplete": "MUTATION_DETECTOR_REPORT_INVALID",
    "pytest_early_stop": "MUTATION_DETECTOR_EARLY_STOP",
    "processes_remaining": "MUTATION_DETECTOR_PROCESSES_REMAIN",
}
_RUNNER_AUTHORITY = object()
_RUNNER_AUTHORIZATIONS: set[object] = set()
_RUNNER_AUTHORIZATION_LOCK = Lock()
_ACTION_RECEIPT_NAME = re.compile(r"^action-use-[0-9a-f]{64}\.md$")
_PhaseOut = tuple[int | None, bool, int, str | None, bytes | None, ProcessLifecycle | None]
_E_PRE, _E_DRIFT, _E_WS, _E_ACT, _E_SUB, _E_DET, _E_UNK = (
    "MUTATION_OPERATOR_PRECONDITION_FAILED",
    "MUTATION_SUBJECT_DRIFT",
    "MUTATION_WORKSPACE_INVALID",
    "MUTATION_ACTION_REQUIRED",
    "MUTATION_SUBJECT_INVALID",
    "MUTATION_DETECTOR_EXECUTION_FAILED",
    "MUTATION_PROCESS_CLEANUP_UNKNOWN",
)
_AUTH_KWARGS = (
    "action_sha256 receipt_path action_path decision_unit_id spec_sha256 policy_sha256 "
    "base_commit classification_input_sha256 receipt_device receipt_inode"
).split()


@dataclass(frozen=True)
class MutationProbe:
    mutation_id: str
    baseline_exit_code: int | None
    mutant_exit_code: int | None
    timed_out: bool
    duration_ms: int
    reason_code: str | None
    baseline_report: bytes | None = None
    mutant_report: bytes | None = None
    baseline_target_sha256: str | None = None
    mutant_target_sha256: str | None = None
    baseline_lifecycle: ProcessLifecycle | None = None
    mutant_lifecycle: ProcessLifecycle | None = None


@dataclass(frozen=True)
class MutationRun:
    manifest_id: str
    subject_commit: str
    probes: tuple[MutationProbe, ...]
    main_tree_unchanged: bool
    reason_code: str | None


@dataclass(frozen=True)
class _MutationRunnerAuthorization:
    authority: object
    token: object
    repository_root: Path
    task_id: str
    subject_commit: str
    action_sha256: str
    receipt_path: Path
    action_path: Path
    decision_unit_id: str
    spec_sha256: str
    policy_sha256: str
    base_commit: str
    classification_input_sha256: str
    receipt_device: int
    receipt_inode: int


@dataclass(frozen=True)
class _MainSnapshot:
    status: bytes
    worktrees: bytes
    digests: tuple[tuple[str, str], ...]


class MutationRunError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


_RunFailure = MutationRunError


def _contract(code: str, msg: str = "Mutation error") -> ContractError:
    return ContractError(msg, code=code)


def _issue_runner_authorization(
    repository_root: Path,
    task_id: str,
    subject_commit: str,
    *,
    action_sha256: str,
    receipt_path: Path,
    action_path: Path,
    decision_unit_id: str,
    spec_sha256: str,
    policy_sha256: str,
    base_commit: str,
    classification_input_sha256: str,
) -> _MutationRunnerAuthorization:
    """Issue one fully bound token; the runner independently replays its authority."""
    root = Path(repository_root).resolve()
    rec, act = Path(os.path.abspath(receipt_path)), Path(os.path.abspath(action_path))
    try:
        rel, act_rel = rec.relative_to(root), act.relative_to(root)
        st = rec.stat(follow_symlinks=False)
    except (OSError, ValueError) as err:
        raise _contract(_E_ACT, "Runner authorization invalid") from err
    bad = (
        not _COMMIT.fullmatch(subject_commit)
        or not re.fullmatch(r"TASK-[0-9]{4,}", task_id)
        or rel.parts[:3] != (".ai", "tasks", task_id)
        or len(rel.parts) != 4
        or rel.name != f"action-use-{action_sha256}.md"
        or not _ACTION_RECEIPT_NAME.fullmatch(rel.name)
        or act_rel.parts[:3] != rel.parts[:3]
        or len(act_rel.parts) != 4
        or not re.fullmatch(r"action-v2-targeted-mutation-.+\.json", act_rel.name)
        or not stat.S_ISREG(st.st_mode)
    )
    if bad:
        raise _contract(_E_ACT, "Runner authorization invalid")
    token = object()
    with _RUNNER_AUTHORIZATION_LOCK:
        _RUNNER_AUTHORIZATIONS.add(token)
    return _MutationRunnerAuthorization(
        _RUNNER_AUTHORITY,
        token,
        root,
        task_id,
        subject_commit,
        action_sha256,
        rec,
        act,
        decision_unit_id,
        spec_sha256,
        policy_sha256,
        base_commit,
        classification_input_sha256,
        st.st_dev,
        st.st_ino,
    )


def _validate_authoritative_runner_launch(a: _MutationRunnerAuthorization) -> None:
    """Replay current approval/ledger facts and atomically claim the sole launch."""
    from aiflow.mutation_evidence import _authorize_targeted_mutation_runner_launch

    kw = {k: getattr(a, k) for k in _AUTH_KWARGS}
    _authorize_targeted_mutation_runner_launch(a.repository_root, a.task_id, a.subject_commit, **kw)


def _consume_runner_authorization(
    root: Path, subject: str, auth: _MutationRunnerAuthorization | None
) -> None:
    if not (isinstance(auth, _MutationRunnerAuthorization) and auth.authority is _RUNNER_AUTHORITY):
        raise _contract(_E_ACT, "Runner requires authorization")
    with _RUNNER_AUTHORIZATION_LOCK:
        if auth.token not in _RUNNER_AUTHORIZATIONS:
            raise _contract(_E_ACT, "Runner authorization already used")
        _RUNNER_AUTHORIZATIONS.remove(auth.token)
    try:
        st = auth.receipt_path.stat(follow_symlinks=False)
    except OSError as err:
        raise _contract(_E_ACT, "Runner authorization changed") from err
    pending = auth.receipt_path.parent / "approval_pending.json"
    bad = (
        auth.repository_root != root
        or auth.subject_commit != subject
        or pending.exists()
        or pending.is_symlink()
        or not stat.S_ISREG(st.st_mode)
        or (st.st_dev, st.st_ino) != (auth.receipt_device, auth.receipt_inode)
    )
    if bad:
        raise _contract(_E_ACT, "Runner authorization changed")
    _validate_authoritative_runner_launch(auth)


def _within(cand: Path, parent: Path, *, direct: bool = False) -> bool:
    try:
        rel = cand.relative_to(parent)
    except ValueError:
        return False
    return bool(rel.parts) and (not direct or len(rel.parts) == 1)


def _git(
    root: Path, hooks: Path, *args: str, check: bool = True, input_bytes: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Run a fixed Git command with hooks disabled and no shell."""
    if not hooks.is_dir() or any(hooks.iterdir()):
        raise _contract(_E_WS)
    return subprocess.run(
        ["git", "-c", f"core.hooksPath={hooks}", *args],
        cwd=root,
        env=git_environment(),
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
        shell=False,
        timeout=15,
    )


def _validate_subject(root: Path, hooks: Path, subject: str) -> None:
    if not _COMMIT.fullmatch(subject):
        raise _contract(_E_SUB)
    try:
        res = _git(root, hooks, "rev-parse", "--verify", f"{subject}^{{commit}}").stdout.strip()
        head = _git(root, hooks, "rev-parse", "HEAD").stdout.strip().decode("ascii", "replace")
        anc = _git(root, hooks, "merge-base", "--is-ancestor", subject, head, check=False)
    except (OSError, UnicodeDecodeError, subprocess.SubprocessError) as err:
        raise _contract(_E_SUB) from err
    if res.decode("ascii", "replace") != subject or not _COMMIT.fullmatch(head) or anc.returncode:
        raise _contract(_E_SUB)


def _controlled_paths(manifest: MutationManifest) -> tuple[str, ...]:
    paths = {CANONICAL_MANIFEST_PATH.as_posix(), ".ai/schemas/mutation-manifest.schema.json"}
    for decl in manifest.mutations:
        paths.update((decl.target, decl.expected_detector.partition("::")[0]))
    return tuple(sorted(paths))


def _assert_controlled_paths_at_subject(
    root: Path, hooks: Path, sub: str, paths: tuple[str, ...]
) -> None:
    try:
        dirty = _git(root, hooks, "status", "--porcelain=v1", "--untracked-files=all", "--", *paths)
        diff = _git(root, hooks, "diff", "--quiet", sub, "--", *paths, check=False)
    except (OSError, subprocess.SubprocessError) as err:
        raise _contract(_E_SUB) from err
    if dirty.stdout or diff.returncode:
        raise _contract(_E_DRIFT)


def assert_no_checkout_filters(
    root: Path, hooks: Path, subject: str, paths: tuple[str, ...]
) -> None:
    """Check the exact tree Git will populate, including paths outside the evidence materials."""
    try:
        tree = _git(
            root, hooks, "ls-tree", "-r", "-z", "--name-only", "--full-tree", subject
        ).stdout
        if not tree.endswith(b"\0") or len(tree) > 8 * 1024 * 1024:
            raise ValueError
        tracked = tree[:-1].split(b"\0")
        names = set(tracked)
        if (
            b"" in names
            or len(names) != len(tracked)
            or any(p.encode() not in names for p in paths)
        ):
            raise ValueError
        chk = _git(
            root,
            hooks,
            "check-attr",
            f"--source={subject}",
            "-z",
            "--stdin",
            "filter",
            input_bytes=tree,
        )
        fields = chk.stdout.split(b"\0")
        if fields.pop() or len(fields) != 3 * len(tracked):
            raise ValueError
        for idx, pb in enumerate(tracked):
            name, attr, val = fields[3 * idx : 3 * idx + 3]
            if name != pb or attr != b"filter" or val not in (b"unspecified", b"unset"):
                raise ValueError
        states = "|".join(sorted({v.decode("ascii") for v in fields[2::3]}))
        pat = rf"^filter\.({states})\.(clean|smudge|process|required)$"
        drv = _git(root, hooks, "config", "--name-only", "--get-regexp", pat, check=False)
        if drv.returncode != 1 or drv.stdout or drv.stderr:
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        raise _contract(_E_WS) from err


def _digest(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def _snapshot_main_tree(root: Path, hooks: Path, paths: tuple[str, ...]) -> _MainSnapshot:
    try:
        st = _git(root, hooks, "status", "--porcelain=v1", "--untracked-files=all").stdout
        wt = _git(root, hooks, "worktree", "list", "--porcelain").stdout
        return _MainSnapshot(st, wt, tuple((p, _digest(root / p)) for p in paths))
    except (OSError, subprocess.SubprocessError) as err:
        raise _contract(_E_SUB) from err


def _main_tree_unchanged(root: Path, hooks: Path, snap: _MainSnapshot) -> bool:
    try:
        return _snapshot_main_tree(root, hooks, tuple(p for p, _ in snap.digests)) == snap
    except (ContractError, OSError):
        return False


def _create_workspace_root() -> Path:
    sys_temp = Path(tempfile.gettempdir()).resolve()
    try:
        root = Path(tempfile.mkdtemp(prefix="aiflow-mutation-", dir=sys_temp)).resolve()
    except OSError as err:
        raise MutationRunError(_E_WS) from err
    if not _within(root, sys_temp, direct=True) or not root.name.startswith("aiflow-mutation-"):
        raise MutationRunError(_E_WS)
    return root


def _validated_child(root: Path, name: str) -> Path:
    if not name or name in {".", ".."} or "/" in name or "\\" in name or Path(name).name != name:
        raise MutationRunError("MUTATION_WORKTREE_PATH_ESCAPE")
    cand = (root / name).resolve()
    if not _within(cand, root, direct=True):
        raise MutationRunError("MUTATION_WORKTREE_PATH_ESCAPE")
    return cand


def _create_detached_worktree(root: Path, hooks: Path, path: Path, subject: str) -> None:
    try:
        _git(root, hooks, "worktree", "add", "--detach", "--no-checkout", str(path), subject)
        assert_no_checkout_filters(path, hooks, subject, ())
        _git(path, hooks, "checkout", "--detach", subject)
    except (OSError, subprocess.SubprocessError) as err:
        raise MutationRunError("MUTATION_WORKTREE_CREATE_FAILED") from err


def _retry_remove_child(parent: Path, path: Path, action: Callable[[Path, Path], bool]) -> bool:
    try:
        r_parent = parent.resolve()
    except OSError:
        return False
    deadline = monotonic() + 1
    for _ in range(3):
        try:
            cand = path.resolve()
            if not _within(cand, r_parent, direct=True):
                return False
            return action(r_parent, cand)
        except (OSError, subprocess.SubprocessError):
            if monotonic() >= deadline:
                break
    return False


def _remove_worktree_with_retry(root: Path, hooks: Path, ws: Path, wt: Path) -> bool:
    def remove(parent: Path, cand: Path) -> bool:
        _git(root, hooks, "worktree", "remove", "--force", str(cand))
        return _remove_tree_with_retry(parent, cand)

    return _retry_remove_child(ws, wt, remove)


def _remove_tree_with_retry(parent: Path, path: Path) -> bool:
    """Delete only a resolved direct child, with a bounded Windows-safe retry."""

    def remove(_parent: Path, cand: Path) -> bool:
        if cand.exists():
            on_err = lambda fn, fp, err: _clear_readonly_and_retry(cand, fn, fp, err)  # noqa: E731
            shutil.rmtree(cand, onerror=on_err)
        return not cand.exists()

    return _retry_remove_child(parent, path, remove)


def _clear_readonly_and_retry(
    root: Path,
    fn: Callable[[str], object],
    failed_path: str,
    err: tuple[type[BaseException], BaseException, TracebackType],
) -> None:
    """Retry one Windows read-only removal without escaping the validated root."""
    failure = err[1]
    if not isinstance(failure, PermissionError):
        raise failure
    try:
        cand = Path(failed_path).resolve()
    except OSError:
        raise failure
    if cand != root and not _within(cand, root):
        raise failure
    os.chmod(cand, cand.stat().st_mode | stat.S_IWRITE)
    fn(failed_path)


def _replace_guard(function: ast.AST, predicate: Callable[[ast.If], bool]) -> bool:
    matches = [n for n in ast.walk(function) if isinstance(n, ast.If) and predicate(n)]
    if len(matches) != 1:
        return False
    matches[0].test = ast.Constant(value=False)
    return True


def _raises_contract_code(node: ast.If, code: str) -> bool:
    if len(node.body) != 1 or not isinstance(node.body[0], ast.Raise):
        return False
    exc = node.body[0].exc
    return (
        isinstance(exc, ast.Call)
        and isinstance(exc.func, ast.Name)
        and exc.func.id == "ContractError"
        and any(
            kw.arg == "code" and isinstance(kw.value, ast.Constant) and kw.value.value == code
            for kw in exc.keywords
        )
    )


def _returns_literal_false(node: ast.If) -> bool:
    return (
        len(node.body) == 1
        and isinstance(node.body[0], ast.Return)
        and isinstance(node.body[0].value, ast.Constant)
        and node.body[0].value.value is False
    )


def _outside_target_dump(tree: ast.Module, symbol: str) -> tuple[str, ...]:
    """Return a structural baseline for everything except the selected function."""
    return tuple(
        ast.dump(n, include_attributes=False)
        for n in tree.body
        if not isinstance(n, ast.FunctionDef) or n.name != symbol
    )


def _one(items: list[_T]) -> _T:
    if len(items) != 1:
        raise MutationRunError(_E_PRE)
    return items[0]


def _str_tuple(node: ast.expr) -> tuple[str, ...] | None:
    if not isinstance(node, ast.Tuple) or not all(
        isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts
    ):
        return None
    return tuple(str(e.value) for e in node.elts if isinstance(e, ast.Constant))


def mutation_bytes(declaration: MutationDeclaration, original: bytes) -> bytes:
    """Derive the fixed transformation without executing or writing target code."""
    if _OPERATOR_BINDINGS.get(declaration.operator) != (
        declaration.target,
        declaration.target_symbol,
    ):
        raise MutationRunError("MUTATION_OPERATOR_UNSUPPORTED")
    try:
        tree = ast.parse(original.decode("utf-8", "strict"), filename=declaration.target)
    except (UnicodeDecodeError, SyntaxError) as err:
        raise MutationRunError(_E_PRE) from err
    sym = declaration.target_symbol
    fn = _one([n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == sym])
    outside_before, key, changed = (
        _outside_target_dump(tree, sym),
        (declaration.operator, sym),
        False,
    )
    if key == ("drop_targeted_mutation_required_check", "_validate_cross_file"):
        exp = ("acceptance", "integration", "targeted_mutation", "independent_verifier")
        node_assign = _one(
            [
                n
                for n in ast.walk(fn)
                if isinstance(n, ast.Assign)
                and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
                and n.targets[0].id == "extras"
                and _str_tuple(n.value) == exp
            ]
        )
        assert isinstance(node_assign.value, ast.Tuple)
        node_assign.value.elts = [
            i
            for i in node_assign.value.elts
            if not (isinstance(i, ast.Constant) and i.value == "targeted_mutation")
        ]
        changed = True
    elif key in _GUARD_SPECS:
        expr, code = _GUARD_SPECS[key]

        def pred(n: ast.If) -> bool:
            if ast.unparse(n.test) != expr:
                return False
            if code is None:
                return _returns_literal_false(n)
            return (
                code != "VERIFIER_ACTOR_NOT_INDEPENDENT" or isinstance(n.test, ast.Compare)
            ) and _raises_contract_code(n, code)

        changed = _replace_guard(fn, pred)
    elif key == ("accept_non_killed_mutation", "_v2_gate_facts"):
        node_assign = _one(
            [
                n
                for n in ast.walk(fn)
                if isinstance(n, ast.Assign)
                and ast.unparse(n.value) == "mutation_facts.passed"
                and any(ast.unparse(t) == "result['v2_mutation_killed']" for t in n.targets)
            ]
        )
        node_assign.value, changed = ast.Constant(value=True), True
    if not changed or _outside_target_dump(ast.fix_missing_locations(tree), sym) != outside_before:
        raise MutationRunError(_E_PRE)
    try:
        source = ast.unparse(tree)
        compile(source, declaration.target, "exec")
    except (SyntaxError, ValueError, TypeError) as err:
        raise MutationRunError(_E_PRE) from err
    return (source + "\n").encode("utf-8")


def _apply_mutation(declaration: MutationDeclaration, path: Path) -> None:
    """Write the deterministic transformation to the isolated worktree only."""
    try:
        path.write_bytes(mutation_bytes(declaration, path.read_bytes()))
    except OSError as err:
        raise MutationRunError("MUTATION_PATCH_WRITE_FAILED") from err


def detector_environment(worktree: Path, scratch: Path) -> dict[str, str]:
    git = shutil.which("git")
    gp = Path(git).resolve() if git is not None else None
    if gp is None or not gp.is_file() or gp.name.lower() not in {"git", "git.exe"}:
        raise MutationRunError(_E_DET)
    parts = [str(Path(sys.executable).resolve().parent), str(gp.parent)]
    env = {
        "TMP": str(scratch),
        "TEMP": str(scratch),
        "PYTHONPATH": str(worktree / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    if os.name == "nt":
        sr = _windows_system_root()
        env["SystemRoot"] = str(sr)
        parts.append(str(Path(sr) / "System32"))
    env["PATH"] = os.pathsep.join(parts)
    return env


def _windows_system_root() -> Path:
    value = os.environ.get("SystemRoot")
    try:
        root = Path(value).resolve() if value else None
    except OSError as err:
        raise MutationRunError(_E_DET) from err
    if (
        root is None
        or not root.is_absolute()
        or not root.is_dir()
        or not (root / "System32").is_dir()
    ):
        raise MutationRunError(_E_DET)
    return root


def _run_detector(wt: Path, scratch: Path, mid: str, sha: str) -> _PhaseOut:
    """Run the controlled reporter with a bounded pipe and verified process cleanup."""

    def fail(code: str, rc: int | None = None, to: bool = False, dur: int = 0) -> _PhaseOut:
        return rc, to, dur, code, None, None

    argv = [
        sys.executable,
        "-I",
        "-B",
        str(wt / "src/aiflow/mutation_reporter.py"),
        mid,
        str(wt),
        sha,
    ]
    try:
        r = run_bounded_process(
            argv,
            cwd=wt,
            env=detector_environment(wt, scratch),
            timeout_seconds=_TIMEOUT_SECONDS,
            max_output_bytes=16384,
        )
    except MutationRunError:
        return fail(_E_DET)
    except BaseException:
        return fail(_E_UNK)
    if r.cleanup_unknown or r.reason is not None:
        code = _E_UNK if r.cleanup_unknown else _REASON_MAP.get(r.reason or "", _E_DET)
        return fail(code, r.returncode, r.reason == "timeout", r.duration_ms)
    if r.returncode not in {0, 1} or r.report is None:
        return fail("MUTATION_DETECTOR_INFRA_FAILURE", r.returncode, dur=r.duration_ms)
    if r.lifecycle is None or not r.lifecycle.matches_observation(r.report, r.returncode):
        return fail(_E_UNK, r.returncode, dur=r.duration_ms)
    try:
        parse_report(r.report, mid, sha)
    except (ValueError, TypeError):
        return fail("MUTATION_DETECTOR_REPORT_INVALID", r.returncode, dur=r.duration_ms)
    return r.returncode, False, r.duration_ms, None, r.report, r.lifecycle


def _not_executed(declarations: tuple[MutationDeclaration, ...]) -> list[MutationProbe]:
    return [
        MutationProbe(i.mutation_id, None, None, False, 0, "MUTATION_NOT_EXECUTED")
        for i in declarations
    ]


def _cleanup_workspace_root(ws: Path | None) -> bool:
    if ws is None:
        return True
    try:
        return _remove_tree_with_retry(Path(tempfile.gettempdir()).resolve(), ws)
    except OSError:
        return False


def _run_phase(
    wt: Path, scratch: Path, mid: str, sha: str, mats: dict[str, bytes], *, baseline: bool
) -> _PhaseOut:
    code, to, dur, reason, rep, lc = _run_detector(wt, scratch, mid, sha)
    if reason is None and (rep is None or code is None):
        reason = "MUTATION_DETECTOR_REPORT_INVALID"
    if reason is None and rep is not None and code is not None:
        parsed = parse_report(rep, mid, sha)
        out = classify_report(
            parsed, mutation_id=mid, target_sha256=sha, exit_code=code, baseline=baseline
        )
        if baseline and out != "passed":
            reason = "MUTATION_BASELINE_FAILED"
        elif not baseline and out not in {"killed", "survived"}:
            reason = "MUTATION_DETECTOR_REPORT_INVALID"
    if reason is None and not checkout_matches_materials(wt, mats):
        reason = _E_DRIFT
    return code, to, dur, reason, rep, lc


def _run_one_mutation(
    root: Path,
    hooks: Path,
    ws: Path,
    sub: str,
    manifest: MutationManifest,
    mats: dict[str, bytes],
    decl: MutationDeclaration,
) -> tuple[MutationProbe, str | None, bool, bool]:
    wt: Path | None = None
    scratch: Path | None = None
    base_rc = mut_rc = None
    to, dur, reason, c_unk, c_fail = False, 0, None, False, False
    b_rep = m_rep = b_sha = m_sha = b_lc = m_lc = None
    try:
        wt, scratch = (
            _validated_child(ws, decl.mutation_id),
            _validated_child(ws, f"{decl.mutation_id}-tmp"),
        )
        try:
            scratch.mkdir()
        except OSError as err:
            raise MutationRunError(_E_WS) from err
        _create_detached_worktree(root, hooks, wt, sub)
        try:
            if not checkout_matches_materials(wt, mats) or load_mutation_manifest(wt) != manifest:
                raise MutationRunError(_E_DRIFT)
        except (ContractError, OSError, UnicodeError) as err:
            raise MutationRunError(_E_DRIFT) from err
        b_sha = _digest(wt / decl.target)
        base_rc, to, dur, reason, b_rep, b_lc = _run_phase(
            wt, scratch, decl.mutation_id, b_sha, mats, baseline=True
        )
        if reason is None:
            _apply_mutation(decl, wt / decl.target)
            m_sha = _digest(wt / decl.target)
            m_mats = {**mats, decl.target: mutation_bytes(decl, mats[decl.target])}
            if not checkout_matches_materials(wt, m_mats):
                raise MutationRunError(_E_DRIFT)
            mut_rc, to, m_dur, reason, m_rep, m_lc = _run_phase(
                wt, scratch, decl.mutation_id, m_sha, m_mats, baseline=False
            )
            dur += m_dur
        c_unk = reason == _E_UNK
        probe = MutationProbe(
            decl.mutation_id,
            base_rc,
            mut_rc,
            to,
            dur,
            reason,
            b_rep,
            m_rep,
            b_sha,
            m_sha,
            b_lc,
            m_lc,
        )
    except (
        MutationRunError,
        ContractError,
        OSError,
        ValueError,
        TypeError,
        subprocess.SubprocessError,
    ) as err:
        reason = err.code if isinstance(err, MutationRunError) else _E_WS
        probe = MutationProbe(decl.mutation_id, base_rc, None, False, dur, reason)
    finally:
        if not c_unk:
            try:
                if wt and wt.exists() and not _remove_worktree_with_retry(root, hooks, ws, wt):
                    c_fail = True
                if scratch and scratch.exists() and not _remove_tree_with_retry(ws, scratch):
                    c_fail = True
            except (ContractError, OSError, subprocess.SubprocessError):
                c_fail = True
    return probe, reason, c_unk, c_fail


def run_targeted_mutations(
    repository_root: Path,
    subject_commit: str,
    *,
    authorization: _MutationRunnerAuthorization | None = None,
) -> MutationRun:
    """Run the five fixed mutations in serial disposable worktrees."""
    root = Path(repository_root).resolve()
    _consume_runner_authorization(root, subject_commit, authorization)
    manifest = load_mutation_manifest(root)
    ws: Path | None = None
    hooks: Path | None = None
    try:
        ws = _create_workspace_root()
        hooks = _validated_child(ws, "hooks")
        hooks.mkdir()
        if not hooks.is_dir() or any(hooks.iterdir()):
            raise MutationRunError(_E_WS)
        _validate_subject(root, hooks, subject_commit)
        declared, mats = _controlled_paths(manifest), subject_materials(root, subject_commit)
        paths = tuple(sorted(mats))
        if not loaded_engine_matches(root, mats) or not set(declared).issubset(mats):
            raise MutationRunError(_E_DRIFT)
        assert_no_checkout_filters(root, hooks, subject_commit, paths)
        _assert_controlled_paths_at_subject(root, hooks, subject_commit, paths)
        if not all(material_file_matches(root, p, mats[p]) for p in paths):
            raise MutationRunError(_E_DRIFT)
        snapshot = _snapshot_main_tree(root, hooks, paths)
    except (MutationRunError, ContractError, OSError) as err:
        if not _cleanup_workspace_root(ws):
            raise _contract("MUTATION_WORKTREE_CLEANUP_FAILED", "Preflight cleanup failed") from err
        if isinstance(err, ContractError):
            raise
        raise _contract(
            err.code if isinstance(err, MutationRunError) else _E_WS, "Workspace invalid"
        ) from err
    assert ws is not None and hooks is not None
    probes, cleanup_failed, cleanup_unknown, run_reason, unchanged = (
        _not_executed(manifest.mutations),
        False,
        False,
        None,
        False,
    )
    try:
        for idx, decl in enumerate(manifest.mutations):
            probe, reason, c_unk, c_fail = _run_one_mutation(
                root, hooks, ws, subject_commit, manifest, mats, decl
            )
            probes[idx] = probe
            cleanup_unknown, cleanup_failed = cleanup_unknown or c_unk, cleanup_failed or c_fail
            if reason is not None or cleanup_failed:
                run_reason = reason
                break
    finally:
        try:
            unchanged = _main_tree_unchanged(root, hooks, snapshot)
        except (ContractError, OSError, subprocess.SubprocessError):
            unchanged = False
        if not cleanup_unknown and not _cleanup_workspace_root(ws):
            cleanup_failed = True
    if cleanup_unknown:
        run_reason = _E_UNK
    elif not unchanged:
        run_reason = "MUTATION_MAIN_TREE_CHANGED"
    elif cleanup_failed:
        run_reason = "MUTATION_WORKTREE_CLEANUP_FAILED"
    return MutationRun(manifest.manifest_id, subject_commit, tuple(probes), unchanged, run_reason)
