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
from typing import Callable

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


def _contract(message: str, code: str) -> ContractError:
    return ContractError(message, code=code)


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
    receipt, action = Path(os.path.abspath(receipt_path)), Path(os.path.abspath(action_path))
    try:
        rel, act_rel = receipt.relative_to(root), action.relative_to(root)
        st = receipt.stat(follow_symlinks=False)
    except (OSError, ValueError) as error:
        raise _contract("Runner authorization invalid", "MUTATION_ACTION_REQUIRED") from error
    bad = (
        _COMMIT.fullmatch(subject_commit) is None
        or len(rel.parts) != 4
        or rel.parts[:2] != (".ai", "tasks")
        or rel.parts[2] != task_id
        or re.fullmatch(r"TASK-[0-9]{4,}", task_id) is None
        or rel.name != f"action-use-{action_sha256}.md"
        or _ACTION_RECEIPT_NAME.fullmatch(rel.name) is None
        or len(act_rel.parts) != 4
        or act_rel.parts[:3] != rel.parts[:3]
        or re.fullmatch(r"action-v2-targeted-mutation-.+\.json", act_rel.name) is None
        or not stat.S_ISREG(st.st_mode)
    )
    if bad:
        raise _contract("Runner authorization invalid", "MUTATION_ACTION_REQUIRED")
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
        receipt,
        action,
        decision_unit_id,
        spec_sha256,
        policy_sha256,
        base_commit,
        classification_input_sha256,
        st.st_dev,
        st.st_ino,
    )


def _validate_authoritative_runner_launch(auth: _MutationRunnerAuthorization) -> None:
    """Replay current approval/ledger facts and atomically claim the sole launch."""
    from aiflow.mutation_evidence import _authorize_targeted_mutation_runner_launch

    _authorize_targeted_mutation_runner_launch(
        auth.repository_root,
        auth.task_id,
        auth.subject_commit,
        action_sha256=auth.action_sha256,
        receipt_path=auth.receipt_path,
        action_path=auth.action_path,
        decision_unit_id=auth.decision_unit_id,
        spec_sha256=auth.spec_sha256,
        policy_sha256=auth.policy_sha256,
        base_commit=auth.base_commit,
        classification_input_sha256=auth.classification_input_sha256,
        receipt_device=auth.receipt_device,
        receipt_inode=auth.receipt_inode,
    )


def _consume_runner_authorization(
    root: Path, subject_commit: str, authorization: _MutationRunnerAuthorization | None
) -> None:
    if not (
        isinstance(authorization, _MutationRunnerAuthorization)
        and authorization.authority is _RUNNER_AUTHORITY
    ):
        raise _contract("Runner requires authorization", "MUTATION_ACTION_REQUIRED")
    with _RUNNER_AUTHORIZATION_LOCK:
        if authorization.token not in _RUNNER_AUTHORIZATIONS:
            raise _contract("Runner authorization already used", "MUTATION_ACTION_REQUIRED")
        _RUNNER_AUTHORIZATIONS.remove(authorization.token)
    try:
        st = authorization.receipt_path.stat(follow_symlinks=False)
    except OSError as error:
        raise _contract("Runner authorization changed", "MUTATION_ACTION_REQUIRED") from error
    pending = authorization.receipt_path.parent / "approval_pending.json"
    if (
        authorization.repository_root != root
        or authorization.subject_commit != subject_commit
        or pending.exists()
        or pending.is_symlink()
        or not stat.S_ISREG(st.st_mode)
        or (st.st_dev, st.st_ino) != (authorization.receipt_device, authorization.receipt_inode)
    ):
        raise _contract("Runner authorization changed", "MUTATION_ACTION_REQUIRED")
    _validate_authoritative_runner_launch(authorization)


def _within(candidate: Path, parent: Path, *, direct: bool = False) -> bool:
    try:
        rel = candidate.relative_to(parent)
    except ValueError:
        return False
    return bool(rel.parts) and (not direct or len(rel.parts) == 1)


def _git(
    root: Path, hooks: Path, *arguments: str, check: bool = True, input_bytes: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Run a fixed Git command with hooks disabled and no shell."""
    if not hooks.is_dir() or any(hooks.iterdir()):
        raise _contract("Mutation hooks directory invalid", "MUTATION_WORKSPACE_INVALID")
    return subprocess.run(
        ["git", "-c", f"core.hooksPath={hooks}", *arguments],
        cwd=root,
        env=git_environment(),
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
        shell=False,
        timeout=15,
    )


def _validate_subject(root: Path, hooks: Path, subject_commit: str) -> None:
    if not _COMMIT.fullmatch(subject_commit):
        raise _contract("Mutation subject must be full SHA", "MUTATION_SUBJECT_INVALID")
    try:
        res = _git(
            root, hooks, "rev-parse", "--verify", f"{subject_commit}^{{commit}}"
        ).stdout.strip()
        head = _git(root, hooks, "rev-parse", "HEAD").stdout.strip()
        anc = _git(
            root,
            hooks,
            "merge-base",
            "--is-ancestor",
            subject_commit,
            head.decode("ascii"),
            check=False,
        )
    except (OSError, UnicodeDecodeError, subprocess.SubprocessError) as error:
        raise _contract("Mutation subject unreadable", "MUTATION_SUBJECT_INVALID") from error
    if (
        res.decode("ascii", "replace") != subject_commit
        or _COMMIT.fullmatch(head.decode("ascii", "replace")) is None
        or anc.returncode != 0
    ):
        raise _contract("Mutation subject not ancestor of HEAD", "MUTATION_SUBJECT_INVALID")


def _controlled_paths(manifest: MutationManifest) -> tuple[str, ...]:
    paths = {CANONICAL_MANIFEST_PATH.as_posix(), ".ai/schemas/mutation-manifest.schema.json"}
    for decl in manifest.mutations:
        paths.update((decl.target, decl.expected_detector.partition("::")[0]))
    return tuple(sorted(paths))


def _assert_controlled_paths_at_subject(
    root: Path, hooks: Path, subject: str, paths: tuple[str, ...]
) -> None:
    try:
        changed = _git(
            root, hooks, "status", "--porcelain=v1", "--untracked-files=all", "--", *paths
        ).stdout
        diff_rc = _git(
            root, hooks, "diff", "--quiet", subject, "--", *paths, check=False
        ).returncode
    except (OSError, subprocess.SubprocessError) as error:
        raise _contract("Controlled paths check failed", "MUTATION_SUBJECT_INVALID") from error
    if changed or diff_rc != 0:
        raise _contract("Controlled paths drift from subject", "MUTATION_SUBJECT_DRIFT")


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
            or any(p.encode("utf-8") not in names for p in paths)
        ):
            raise ValueError
        fields = _git(
            root,
            hooks,
            "check-attr",
            f"--source={subject}",
            "-z",
            "--stdin",
            "filter",
            input_bytes=tree,
        ).stdout.split(b"\0")
        if fields.pop() or len(fields) != 3 * len(tracked):
            raise ValueError
        for idx, pb in enumerate(tracked):
            name, attr, val = fields[3 * idx : 3 * idx + 3]
            if name != pb or attr != b"filter" or val not in (b"unspecified", b"unset"):
                raise ValueError
        states = "|".join(sorted({v.decode("ascii") for v in fields[2::3]}))
        drv = _git(
            root,
            hooks,
            "config",
            "--name-only",
            "--get-regexp",
            rf"^filter\.({states})\.(clean|smudge|process|required)$",
            check=False,
        )
        if drv.returncode != 1 or drv.stdout or drv.stderr:
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise _contract("Checkout filters invalid", "MUTATION_WORKSPACE_INVALID") from error


def _digest(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def _snapshot_main_tree(root: Path, hooks: Path, paths: tuple[str, ...]) -> _MainSnapshot:
    try:
        return _MainSnapshot(
            _git(root, hooks, "status", "--porcelain=v1", "--untracked-files=all").stdout,
            _git(root, hooks, "worktree", "list", "--porcelain").stdout,
            tuple((p, _digest(root / p)) for p in paths),
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise _contract("Main worktree snapshot failed", "MUTATION_SUBJECT_INVALID") from error


def _main_tree_unchanged(root: Path, hooks: Path, snapshot: _MainSnapshot) -> bool:
    try:
        return _snapshot_main_tree(root, hooks, tuple(p for p, _ in snapshot.digests)) == snapshot
    except (ContractError, OSError):
        return False


def _create_workspace_root() -> Path:
    sys_temp = Path(tempfile.gettempdir()).resolve()
    try:
        root = Path(tempfile.mkdtemp(prefix="aiflow-mutation-", dir=sys_temp)).resolve()
    except OSError as error:
        raise MutationRunError("MUTATION_WORKSPACE_INVALID") from error
    if not _within(root, sys_temp, direct=True) or not root.name.startswith("aiflow-mutation-"):
        raise MutationRunError("MUTATION_WORKSPACE_INVALID")
    return root


def _validated_child(root: Path, name: str) -> Path:
    if not name or name in {".", ".."} or "/" in name or "\\" in name or Path(name).name != name:
        raise MutationRunError("MUTATION_WORKTREE_PATH_ESCAPE")
    cand = (root / name).resolve()
    if not _within(cand, root, direct=True):
        raise MutationRunError("MUTATION_WORKTREE_PATH_ESCAPE")
    return cand


def _create_detached_worktree(repository_root: Path, hooks: Path, path: Path, subject: str) -> None:
    try:
        _git(
            repository_root,
            hooks,
            "worktree",
            "add",
            "--detach",
            "--no-checkout",
            str(path),
            subject,
        )
        assert_no_checkout_filters(path, hooks, subject, ())
        _git(path, hooks, "checkout", "--detach", subject)
    except (OSError, subprocess.SubprocessError) as error:
        raise MutationRunError("MUTATION_WORKTREE_CREATE_FAILED") from error


def _retry_remove_child(parent: Path, path: Path, action: Callable[[Path, Path], bool]) -> bool:
    try:
        resolved_parent = parent.resolve()
    except OSError:
        return False
    deadline = monotonic() + 1
    for _ in range(3):
        try:
            cand = path.resolve()
        except OSError:
            return False
        if not _within(cand, resolved_parent, direct=True):
            return False
        try:
            return action(resolved_parent, cand)
        except (OSError, subprocess.SubprocessError):
            if monotonic() >= deadline:
                break
    return False


def _remove_worktree_with_retry(
    repository_root: Path, hooks: Path, root: Path, worktree: Path
) -> bool:
    def remove(parent: Path, cand: Path) -> bool:
        _git(repository_root, hooks, "worktree", "remove", "--force", str(cand))
        return _remove_tree_with_retry(parent, cand)

    return _retry_remove_child(root, worktree, remove)


def _remove_tree_with_retry(parent: Path, path: Path) -> bool:
    """Delete only a resolved direct child, with a bounded Windows-safe retry."""

    def remove(_parent: Path, cand: Path) -> bool:
        if cand.exists():
            shutil.rmtree(
                cand, onerror=lambda fn, fp, err: _clear_readonly_and_retry(cand, fn, fp, err)
            )
        return not cand.exists()

    return _retry_remove_child(parent, path, remove)


def _clear_readonly_and_retry(
    root: Path,
    function: Callable[[str], object],
    failed_path: str,
    error: tuple[type[BaseException], BaseException, TracebackType],
) -> None:
    """Retry one Windows read-only removal without escaping the validated root."""
    failure = error[1]
    if not isinstance(failure, PermissionError):
        raise failure
    try:
        cand = Path(failed_path).resolve()
    except OSError:
        raise failure
    if cand != root and not _within(cand, root):
        raise failure
    os.chmod(cand, cand.stat().st_mode | stat.S_IWRITE)
    function(failed_path)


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


def mutation_bytes(declaration: MutationDeclaration, original: bytes) -> bytes:
    """Derive the fixed transformation without executing or writing target code."""
    if _OPERATOR_BINDINGS.get(declaration.operator) != (
        declaration.target,
        declaration.target_symbol,
    ):
        raise MutationRunError("MUTATION_OPERATOR_UNSUPPORTED")
    try:
        tree = ast.parse(original.decode("utf-8", "strict"), filename=declaration.target)
    except (UnicodeDecodeError, SyntaxError) as error:
        raise MutationRunError("MUTATION_OPERATOR_PRECONDITION_FAILED") from error
    fns = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == declaration.target_symbol
    ]
    if len(fns) != 1:
        raise MutationRunError("MUTATION_OPERATOR_PRECONDITION_FAILED")
    outside_before, fn = _outside_target_dump(tree, declaration.target_symbol), fns[0]
    key, changed = (declaration.operator, declaration.target_symbol), False
    if key == ("drop_targeted_mutation_required_check", "_validate_cross_file"):
        exp = ("acceptance", "integration", "targeted_mutation", "independent_verifier")
        assigns = [
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.Assign)
            and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id == "extras"
            and isinstance(n.value, ast.Tuple)
            and len(n.value.elts) == 4
            and tuple(
                i.value
                for i in n.value.elts
                if isinstance(i, ast.Constant) and isinstance(i.value, str)
            )
            == exp
        ]
        if len(assigns) == 1 and isinstance(assigns[0].value, ast.Tuple):
            assigns[0].value.elts = [
                i
                for i in assigns[0].value.elts
                if not (isinstance(i, ast.Constant) and i.value == "targeted_mutation")
            ]
            changed = True
    elif key in _GUARD_SPECS:
        expr, code = _GUARD_SPECS[key]
        changed = _replace_guard(
            fn,
            lambda n: (
                ast.unparse(n.test) == expr
                and (
                    _returns_literal_false(n)
                    if code is None
                    else (
                        (
                            code != "VERIFIER_ACTOR_NOT_INDEPENDENT"
                            or isinstance(n.test, ast.Compare)
                        )
                        and _raises_contract_code(n, code)
                    )
                )
            ),
        )
    elif key == ("accept_non_killed_mutation", "_v2_gate_facts"):
        assigns = [
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.Assign)
            and ast.unparse(n.value) == "mutation_facts.passed"
            and any(ast.unparse(t) == "result['v2_mutation_killed']" for t in n.targets)
        ]
        if len(assigns) == 1:
            assigns[0].value = ast.Constant(value=True)
            changed = True
    else:
        raise MutationRunError("MUTATION_OPERATOR_UNSUPPORTED")
    if (
        not changed
        or _outside_target_dump(ast.fix_missing_locations(tree), declaration.target_symbol)
        != outside_before
    ):
        raise MutationRunError("MUTATION_OPERATOR_PRECONDITION_FAILED")
    try:
        source = ast.unparse(tree)
        compile(source, declaration.target, "exec")
    except (SyntaxError, ValueError, TypeError) as error:
        raise MutationRunError("MUTATION_OPERATOR_PRECONDITION_FAILED") from error
    return (source + "\n").encode("utf-8")


def _apply_mutation(declaration: MutationDeclaration, path: Path) -> None:
    """Write the deterministic transformation to the isolated worktree only."""
    try:
        path.write_bytes(mutation_bytes(declaration, path.read_bytes()))
    except OSError as error:
        raise MutationRunError("MUTATION_PATCH_WRITE_FAILED") from error


def detector_environment(worktree: Path, scratch: Path) -> dict[str, str]:
    git = shutil.which("git")
    gp = Path(git).resolve() if git is not None else None
    if gp is None or not gp.is_file() or gp.name.lower() not in {"git", "git.exe"}:
        raise MutationRunError("MUTATION_DETECTOR_EXECUTION_FAILED")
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
    if not value:
        raise MutationRunError("MUTATION_DETECTOR_EXECUTION_FAILED")
    try:
        root = Path(value).resolve()
    except OSError as error:
        raise MutationRunError("MUTATION_DETECTOR_EXECUTION_FAILED") from error
    if not root.is_absolute() or not root.is_dir() or not (root / "System32").is_dir():
        raise MutationRunError("MUTATION_DETECTOR_EXECUTION_FAILED")
    return root


def _run_detector(
    worktree: Path, scratch: Path, mutation_id: str, target_sha256: str
) -> tuple[int | None, bool, int, str | None, bytes | None, ProcessLifecycle | None]:
    """Run the controlled reporter with a bounded pipe and verified process cleanup."""
    argv = [
        sys.executable,
        "-I",
        "-B",
        str(worktree / "src/aiflow/mutation_reporter.py"),
        mutation_id,
        str(worktree),
        target_sha256,
    ]
    try:
        r = run_bounded_process(
            argv,
            cwd=worktree,
            env=detector_environment(worktree, scratch),
            timeout_seconds=_TIMEOUT_SECONDS,
            max_output_bytes=16384,
        )
    except MutationRunError:
        return None, False, 0, "MUTATION_DETECTOR_EXECUTION_FAILED", None, None
    except BaseException:
        return None, False, 0, "MUTATION_PROCESS_CLEANUP_UNKNOWN", None, None
    if r.cleanup_unknown:
        return (
            r.returncode,
            r.reason == "timeout",
            r.duration_ms,
            "MUTATION_PROCESS_CLEANUP_UNKNOWN",
            None,
            None,
        )
    if r.reason is not None:
        return (
            r.returncode,
            r.reason == "timeout",
            r.duration_ms,
            _REASON_MAP.get(r.reason, "MUTATION_DETECTOR_EXECUTION_FAILED"),
            None,
            None,
        )
    if r.returncode not in {0, 1} or r.report is None:
        return r.returncode, False, r.duration_ms, "MUTATION_DETECTOR_INFRA_FAILURE", None, None
    if r.lifecycle is None or not r.lifecycle.matches_observation(r.report, r.returncode):
        return r.returncode, False, r.duration_ms, "MUTATION_PROCESS_CLEANUP_UNKNOWN", None, None
    try:
        parse_report(r.report, mutation_id, target_sha256)
    except (ValueError, TypeError):
        return r.returncode, False, r.duration_ms, "MUTATION_DETECTOR_REPORT_INVALID", None, None
    return r.returncode, False, r.duration_ms, None, r.report, r.lifecycle


def _not_executed(declarations: tuple[MutationDeclaration, ...]) -> list[MutationProbe]:
    return [
        MutationProbe(i.mutation_id, None, None, False, 0, "MUTATION_NOT_EXECUTED")
        for i in declarations
    ]


def _cleanup_workspace_root(workspace: Path | None) -> bool:
    if workspace is None:
        return True
    try:
        return _remove_tree_with_retry(Path(tempfile.gettempdir()).resolve(), workspace)
    except OSError:
        return False


def _run_phase(
    worktree: Path,
    scratch: Path,
    mutation_id: str,
    target_sha256: str,
    materials: dict[str, bytes],
    *,
    baseline: bool,
) -> tuple[int | None, bool, int, str | None, bytes | None, ProcessLifecycle | None]:
    code, to, dur, reason, rep, lc = _run_detector(worktree, scratch, mutation_id, target_sha256)
    if reason is None and (rep is None or code is None):
        reason = "MUTATION_DETECTOR_REPORT_INVALID"
    if reason is None and rep is not None and code is not None:
        out = classify_report(
            parse_report(rep, mutation_id, target_sha256),
            mutation_id=mutation_id,
            target_sha256=target_sha256,
            exit_code=code,
            baseline=baseline,
        )
        if baseline and out != "passed":
            reason = "MUTATION_BASELINE_FAILED"
        elif not baseline and out not in {"killed", "survived"}:
            reason = "MUTATION_DETECTOR_REPORT_INVALID"
    if reason is None and not checkout_matches_materials(worktree, materials):
        reason = "MUTATION_SUBJECT_DRIFT"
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
    base_rc, dur, cleanup_unknown, cleanup_failed = None, 0, False, False
    result: tuple[MutationProbe, str | None, bool]
    try:
        wt, scratch = (
            _validated_child(ws, decl.mutation_id),
            _validated_child(ws, f"{decl.mutation_id}-tmp"),
        )
        try:
            scratch.mkdir()
        except OSError as error:
            raise MutationRunError("MUTATION_WORKSPACE_INVALID") from error
        _create_detached_worktree(root, hooks, wt, sub)
        if not checkout_matches_materials(wt, mats):
            raise MutationRunError("MUTATION_SUBJECT_DRIFT")
        try:
            if load_mutation_manifest(wt) != manifest:
                raise MutationRunError("MUTATION_SUBJECT_DRIFT")
        except (ContractError, OSError, UnicodeError) as error:
            raise MutationRunError("MUTATION_SUBJECT_DRIFT") from error
        b_sha = _digest(wt / decl.target)
        base_rc, to, dur, reason, b_rep, b_lc = _run_phase(
            wt, scratch, decl.mutation_id, b_sha, mats, baseline=True
        )
        if reason is not None:
            cleanup_unknown = reason == "MUTATION_PROCESS_CLEANUP_UNKNOWN"
            probe = MutationProbe(
                decl.mutation_id, base_rc, None, to, dur, reason, b_rep, None, b_sha, None, b_lc
            )
            result = (probe, reason, cleanup_unknown)
        else:
            _apply_mutation(decl, wt / decl.target)
            m_sha = _digest(wt / decl.target)
            m_mats = {**mats, decl.target: mutation_bytes(decl, mats[decl.target])}
            if not checkout_matches_materials(wt, m_mats):
                raise MutationRunError("MUTATION_SUBJECT_DRIFT")
            mut_rc, to, m_dur, reason, m_rep, m_lc = _run_phase(
                wt, scratch, decl.mutation_id, m_sha, m_mats, baseline=False
            )
            cleanup_unknown = reason == "MUTATION_PROCESS_CLEANUP_UNKNOWN"
            probe = MutationProbe(
                decl.mutation_id,
                base_rc,
                mut_rc,
                to,
                dur + m_dur,
                reason,
                b_rep,
                m_rep,
                b_sha,
                m_sha,
                b_lc,
                m_lc,
            )
            result = (probe, reason, cleanup_unknown)
    except (
        MutationRunError,
        ContractError,
        OSError,
        ValueError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        code = error.code if isinstance(error, MutationRunError) else "MUTATION_WORKSPACE_INVALID"
        result = (
            MutationProbe(decl.mutation_id, base_rc, None, False, dur, code),
            code,
            cleanup_unknown,
        )
    finally:
        try:
            if (
                not cleanup_unknown
                and wt is not None
                and wt.exists()
                and not _remove_worktree_with_retry(root, hooks, ws, wt)
            ):
                cleanup_failed = True
            if (
                not cleanup_unknown
                and scratch is not None
                and scratch.exists()
                and not _remove_tree_with_retry(ws, scratch)
            ):
                cleanup_failed = True
        except (ContractError, OSError, subprocess.SubprocessError):
            cleanup_failed = True
    return (*result, cleanup_failed)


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
            raise MutationRunError("MUTATION_WORKSPACE_INVALID")
        _validate_subject(root, hooks, subject_commit)
        declared = _controlled_paths(manifest)
        mats = subject_materials(root, subject_commit)
        paths = tuple(sorted(mats))
        if not loaded_engine_matches(root, mats) or not set(declared).issubset(mats):
            raise MutationRunError("MUTATION_SUBJECT_DRIFT")
        assert_no_checkout_filters(root, hooks, subject_commit, paths)
        _assert_controlled_paths_at_subject(root, hooks, subject_commit, paths)
        if not all(material_file_matches(root, p, mats[p]) for p in paths):
            raise MutationRunError("MUTATION_SUBJECT_DRIFT")
        snapshot = _snapshot_main_tree(root, hooks, paths)
    except (MutationRunError, ContractError, OSError) as error:
        if not _cleanup_workspace_root(ws):
            raise _contract(
                "Preflight cleanup failed", "MUTATION_WORKTREE_CLEANUP_FAILED"
            ) from error
        if isinstance(error, ContractError):
            raise
        raise _contract(
            "Workspace invalid",
            error.code if isinstance(error, MutationRunError) else "MUTATION_WORKSPACE_INVALID",
        ) from error
    assert ws is not None and hooks is not None
    probes = _not_executed(manifest.mutations)
    cleanup_failed, cleanup_unknown, run_reason, unchanged = False, False, None, False
    try:
        for idx, decl in enumerate(manifest.mutations):
            probe, reason, c_unk, c_fail = _run_one_mutation(
                root, hooks, ws, subject_commit, manifest, mats, decl
            )
            probes[idx] = probe
            cleanup_unknown, cleanup_failed = cleanup_unknown or c_unk, cleanup_failed or c_fail
            if reason is not None:
                run_reason = reason
                break
            if cleanup_failed:
                break
    finally:
        try:
            unchanged = _main_tree_unchanged(root, hooks, snapshot)
        except (ContractError, OSError, subprocess.SubprocessError):
            unchanged = False
        if not cleanup_unknown and not _cleanup_workspace_root(ws):
            cleanup_failed = True
    if cleanup_unknown:
        run_reason = "MUTATION_PROCESS_CLEANUP_UNKNOWN"
    elif not unchanged:
        run_reason = "MUTATION_MAIN_TREE_CHANGED"
    elif cleanup_failed:
        run_reason = "MUTATION_WORKTREE_CLEANUP_FAILED"
    return MutationRun(manifest.manifest_id, subject_commit, tuple(probes), unchanged, run_reason)
