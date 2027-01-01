"""Execute the fixed Phase 02 mutations in disposable, isolated worktrees."""

from __future__ import annotations

import ast
import contextlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TypeVar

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
from aiflow.process_runner import (
    PinnedDir,
    canonical_path,
    create_private_dir,
    is_reparse_or_link,
    pin_existing_dir,
    remove_owned_tree,
    stat_identity,
    verify_owned_child_absent,
    verify_owned_child_dir,
    win_current_user_sid,
    win_handle_identity,
    win_long_path,
    win_private_dacl_sddl,
    win_set_protected_dacl,
)

_canon_path = canonical_path
_is_reparse_or_link = is_reparse_or_link
_stat_identity = stat_identity
_win_current_user_sid = win_current_user_sid
_win_handle_identity = win_handle_identity
_win_long_path = win_long_path
_win_private_dacl_sddl = win_private_dacl_sddl
_win_set_protected_dacl = win_set_protected_dacl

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


@dataclass(frozen=True)
class _WorktreeRecord:
    raw_block: bytes
    path_canon: str
    head: str | None


@dataclass(frozen=True)
class _RetainedWorktree:
    wt_canon: str
    wt_path: Path
    admin_pin: PinnedDir
    expected_wt_git_canon: str
    expect_absent: bool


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
    root: Path,
    hooks: Path,
    *args: str,
    check: bool = True,
    input_bytes: bytes | None = None,
    on_spawn: Callable[[], None] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run a fixed Git command with hooks disabled and no shell."""
    try:
        hst = os.lstat(_win_long_path(hooks))
    except OSError as err:
        raise _contract(_E_WS) from err
    if not stat.S_ISDIR(hst.st_mode) or _is_reparse_or_link(hst):
        raise _contract(_E_WS)
    with os.scandir(_win_long_path(hooks)) as it:
        if any(True for _ in it):
            raise _contract(_E_WS)
    cmd = ["git", "-c", f"core.hooksPath={hooks}", *args]
    proc = subprocess.Popen(
        cmd,
        cwd=root,
        env=git_environment(),
        stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if on_spawn is not None:
        on_spawn()
    try:
        stdout, stderr = proc.communicate(input=input_bytes, timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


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


def _parse_worktree_porcelain(raw: bytes) -> list[_WorktreeRecord]:
    records: list[_WorktreeRecord] = []
    block: list[bytes] = []

    def flush() -> None:
        if not block:
            return
        wt_path = ""
        head: str | None = None
        for line in block:
            if line.startswith(b"worktree "):
                wt_path = line[9:].decode("utf-8", "surrogateescape")
            elif line.startswith(b"HEAD "):
                head = line[5:].decode("ascii", "replace").strip()
        canon = _canon_path(wt_path, strict=False) if wt_path else ""
        records.append(_WorktreeRecord(b"\n".join(block), canon, head))
        block.clear()

    for line in raw.splitlines():
        if not line:
            flush()
        else:
            block.append(line)
    flush()
    return records


def _parse_worktree_list(root: Path, hooks: Path) -> list[_WorktreeRecord]:
    out = _git(root, hooks, "worktree", "list", "--porcelain").stdout
    return _parse_worktree_porcelain(out)


def _worktree_is_registered(root: Path, hooks: Path, wt_canon: str) -> bool:
    return any(rec.path_canon == wt_canon for rec in _parse_worktree_list(root, hooks))


def _main_tree_unchanged(
    root: Path,
    hooks: Path,
    snap: _MainSnapshot,
    *,
    retained_worktrees: Sequence[_RetainedWorktree] = (),
) -> bool:
    try:
        cur = _snapshot_main_tree(root, hooks, tuple(p for p, _ in snap.digests))
    except (ContractError, OSError):
        return False
    if cur.status != snap.status or cur.digests != snap.digests:
        return False
    if not retained_worktrees:
        return cur.worktrees == snap.worktrees
    base_blocks = _parse_worktree_porcelain(snap.worktrees)
    cur_blocks = _parse_worktree_porcelain(cur.worktrees)
    base_canons = {b.path_canon for b in base_blocks}
    deduct = {r.wt_canon for r in retained_worktrees if r.wt_canon not in base_canons}
    filtered = [b.raw_block for b in cur_blocks if b.path_canon not in deduct]
    return filtered == [b.raw_block for b in base_blocks]


def _create_pinned_workspace_root() -> tuple[PinnedDir, PinnedDir]:
    sys_temp = Path(tempfile.gettempdir())
    if not sys_temp.is_absolute():
        raise MutationRunError(_E_WS)
    parent_pin: PinnedDir | None = None
    ws_pin: PinnedDir | None = None
    try:
        parent_pin = pin_existing_dir(sys_temp)
        ws_pin = create_private_dir(
            sys_temp, "aiflow-mutation-", random_suffix=True, allow_write_dac=True
        )
        if not _within(ws_pin.path, sys_temp, direct=True) or not ws_pin.path.name.startswith(
            "aiflow-mutation-"
        ):
            raise MutationRunError(_E_WS)
        return ws_pin, parent_pin
    except (OSError, ValueError, MutationRunError) as err:
        if ws_pin is not None:
            ws_pin.close()
        if parent_pin is not None:
            parent_pin.close()
        if isinstance(err, MutationRunError):
            raise
        raise MutationRunError(_E_WS) from err


def _create_workspace_root() -> Path:
    ws_pin, parent_pin = _create_pinned_workspace_root()
    try:
        return ws_pin.path
    finally:
        ws_pin.close()
        parent_pin.close()


def _validated_child(root: Path, name: str) -> Path:
    if not name or name in {".", ".."} or "/" in name or "\\" in name or Path(name).name != name:
        raise MutationRunError("MUTATION_WORKTREE_PATH_ESCAPE")
    cand = root / name
    if not _within(cand, root, direct=True):
        raise MutationRunError("MUTATION_WORKTREE_PATH_ESCAPE")
    return cand


def _read_single_link_regular_text(
    path: Path, *, dir_fd: int | None = None, name: str | None = None
) -> str | None:
    try:
        if os.name != "nt" and dir_fd is not None and name is not None:
            o_nof = getattr(os, "O_NOFOLLOW", 0)
            o_clo = getattr(os, "O_CLOEXEC", 0)
            fd = os.open(name, os.O_RDONLY | o_nof | o_clo, dir_fd=dir_fd)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    return None
                raw = os.read(fd, 65537)
            finally:
                os.close(fd)
        else:
            lp = _win_long_path(path)
            lst = os.lstat(lp)
            if not stat.S_ISREG(lst.st_mode) or _is_reparse_or_link(lst) or lst.st_nlink != 1:
                return None
            with open(lp, "rb") as fh:
                fst = os.fstat(fh.fileno())
                if (
                    not stat.S_ISREG(fst.st_mode)
                    or fst.st_nlink != 1
                    or _stat_identity(fst) != _stat_identity(lst)
                ):
                    return None
                raw = fh.read(65537)
        if len(raw) > 65536:
            return None
        return raw.decode("utf-8", "strict")
    except (OSError, UnicodeError):
        return None


def _resolve_repo_worktrees_root(root: Path, hooks: Path) -> Path:
    common = _git(root, hooks, "rev-parse", "--git-common-dir").stdout.decode("utf-8", "strict")
    base = Path(common.strip())
    if not base.is_absolute():
        base = root / base
    return Path(_canon_path(base, strict=True)) / "worktrees"


def _parse_gitdir_target(text: str | None, base_dir: Path, *, require_prefix: bool) -> Path | None:
    if text is None:
        return None
    raw = text.strip()
    if require_prefix:
        if not raw.startswith("gitdir:"):
            return None
        raw = raw[7:].strip()
    if not raw:
        return None
    target = Path(raw)
    return target if target.is_absolute() else base_dir / target


def _verify_wt_git_link(wt_git_path: Path, admin_dir_path: Path) -> bool:
    target = _parse_gitdir_target(
        _read_single_link_regular_text(wt_git_path), wt_git_path.parent, require_prefix=True
    )
    if target is None:
        return False
    try:
        return _canon_path(target, strict=True) == _canon_path(admin_dir_path, strict=True)
    except (OSError, RuntimeError):
        return False


def _verify_owned_worktree_admin(admin_pin: PinnedDir | None, expected_wt_git_canon: str) -> bool:
    if admin_pin is None or admin_pin.is_closed:
        return False
    try:
        if os.name == "nt":
            lst = os.lstat(_win_long_path(admin_pin.path))
            ok = (
                admin_pin.handle is not None
                and _win_handle_identity(admin_pin.handle) == admin_pin.identity
                and stat.S_ISDIR(lst.st_mode)
                and not _is_reparse_or_link(lst)
                and _stat_identity(lst) == admin_pin.identity
            )
            gitdir_text = _read_single_link_regular_text(admin_pin.path / "gitdir") if ok else None
        else:
            fst = os.fstat(admin_pin.fd) if admin_pin.fd >= 0 else None
            lst_px = os.lstat(os.fspath(admin_pin.path)) if fst is not None else None
            ok = (
                fst is not None
                and lst_px is not None
                and stat.S_ISDIR(fst.st_mode)
                and fst.st_nlink > 0
                and _stat_identity(fst) == admin_pin.identity
                and stat.S_ISDIR(lst_px.st_mode)
                and not stat.S_ISLNK(lst_px.st_mode)
                and _stat_identity(lst_px) == admin_pin.identity
            )
            gitdir_text = (
                _read_single_link_regular_text(
                    admin_pin.path / "gitdir", dir_fd=admin_pin.fd, name="gitdir"
                )
                if ok
                else None
            )
        target = _parse_gitdir_target(gitdir_text, admin_pin.path, require_prefix=False)
        return target is not None and _canon_path(target, strict=False) == expected_wt_git_canon
    except (OSError, RuntimeError):
        return False


def _establish_owned_worktree_registration(
    root: Path,
    hooks: Path,
    ws_pin: PinnedDir,
    wt: Path,
    wt_pin: PinnedDir,
    subject: str,
    pre_worktrees: set[str],
) -> tuple[PinnedDir, str, str] | None:
    if (
        verify_owned_child_dir(
            ws_pin.path,
            wt,
            parent_identity=ws_pin.identity,
            expected_identity=wt_pin.identity,
            pin=wt_pin,
        )
        is None
    ):
        return None
    try:
        wt_canon = _canon_path(wt, strict=True)
        expected_wt_git_canon = _canon_path(
            Path(_canon_path(ws_pin.path, strict=True)) / wt.name / ".git", strict=False
        )
        matched = [r for r in _parse_worktree_list(root, hooks) if r.path_canon == wt_canon]
        with os.scandir(_win_long_path(wt)) as it:
            entries = [e.name for e in it]
        wt_git = wt / ".git"
        admin_path = _parse_gitdir_target(
            _read_single_link_regular_text(wt_git), wt, require_prefix=True
        )
        if (
            wt_canon in pre_worktrees
            or len(matched) != 1
            or matched[0].head != subject
            or entries != [".git"]
            or _canon_path(wt_git, strict=True) != expected_wt_git_canon
            or admin_path is None
        ):
            return None
        worktrees_root = _resolve_repo_worktrees_root(root, hooks)
        admin_canon = Path(_canon_path(admin_path, strict=True))
        if not _within(admin_canon, worktrees_root, direct=True):
            return None
        admin_pin = pin_existing_dir(admin_canon)
    except (OSError, RuntimeError, ContractError, subprocess.SubprocessError):
        return None
    if not _verify_wt_git_link(wt / ".git", admin_pin.path) or not _verify_owned_worktree_admin(
        admin_pin, expected_wt_git_canon
    ):
        admin_pin.close()
        return None
    return admin_pin, wt_canon, expected_wt_git_canon


def _posix_can_enforce_readonly_dir() -> bool:
    geteuid = getattr(os, "geteuid", None)
    if not callable(geteuid) or geteuid() == 0:
        return False
    if sys.platform.startswith("linux"):
        try:
            text = Path("/proc/self/status").read_text("utf-8")
        except OSError:
            return False
        for line in text.splitlines():
            if line.startswith("CapEff:"):
                try:
                    cap_eff = int(line.split(":", 1)[1].strip(), 16)
                except ValueError:
                    return False
                return (cap_eff & (1 << 1)) == 0
        return False
    return True


def _freeze_ws_for_unregister(ws_pin: PinnedDir) -> bool:
    if ws_pin.is_closed:
        return False
    try:
        if os.name == "nt":
            if ws_pin.handle is None or not ws_pin.allow_write_dac:
                return False
            sid = _win_current_user_sid()
            sddl = (
                f"D:P(D;;0x00000006;;;{sid})(D;;0x00000006;;;BA)"
                f"(A;;0x001600A9;;;{sid})(A;;GA;;;SY)(A;;0x001600A9;;;BA)"
            )
            _win_set_protected_dacl(ws_pin.handle, sddl)
            return True
        if ws_pin.fd < 0 or not _posix_can_enforce_readonly_dir():
            return False
        fchmod = getattr(os, "fchmod", None)
        if not callable(fchmod):
            return False
        fchmod(ws_pin.fd, 0o500)
        return (os.fstat(ws_pin.fd).st_mode & 0o777) == 0o500
    except OSError:
        return False


def _unfreeze_ws(ws_pin: PinnedDir) -> None:
    if ws_pin.is_closed:
        return
    with contextlib.suppress(OSError):
        if os.name == "nt":
            if ws_pin.handle is not None and ws_pin.allow_write_dac:
                _win_set_protected_dacl(
                    ws_pin.handle, _win_private_dacl_sddl(_win_current_user_sid())
                )
        elif ws_pin.fd >= 0:
            fchmod = getattr(os, "fchmod", None)
            if callable(fchmod):
                fchmod(ws_pin.fd, 0o700)


def _create_detached_worktree(
    root: Path,
    hooks: Path,
    path: Path,
    subject: str,
    *,
    ws_pin: PinnedDir | None = None,
    wt_pin: PinnedDir | None = None,
    pre_worktrees: set[str] | None = None,
    on_add_spawn: Callable[[], None] | None = None,
) -> tuple[PinnedDir | None, str | None, str | None, bool, bool, bool]:
    admin_pin: PinnedDir | None = None
    wt_canon: str | None = None
    expected_wt_git_canon: str | None = None
    tampered = False
    try:
        _git(
            root,
            hooks,
            "worktree",
            "add",
            "--detach",
            "--no-checkout",
            str(path),
            subject,
            on_spawn=on_add_spawn,
        )
        if ws_pin is not None and wt_pin is not None and pre_worktrees is not None:
            est = _establish_owned_worktree_registration(
                root, hooks, ws_pin, path, wt_pin, subject, pre_worktrees
            )
            if est is None:
                raise MutationRunError("MUTATION_WORKTREE_CREATE_FAILED")
            admin_pin, wt_canon, expected_wt_git_canon = est
        assert_no_checkout_filters(path, hooks, subject, ())
        _git(path, hooks, "checkout", "--detach", subject)
        if (
            ws_pin is not None
            and wt_pin is not None
            and admin_pin is not None
            and expected_wt_git_canon is not None
        ):
            wt_ok = (
                verify_owned_child_dir(
                    ws_pin.path,
                    path,
                    parent_identity=ws_pin.identity,
                    expected_identity=wt_pin.identity,
                    pin=wt_pin,
                )
                is not None
            )
            admin_ok = _verify_owned_worktree_admin(admin_pin, expected_wt_git_canon)
            link_ok = _verify_wt_git_link(path / ".git", admin_pin.path) if wt_ok else False
            if not admin_ok:
                tampered = True
            if not (wt_ok and admin_ok and link_ok):
                return admin_pin, wt_canon, expected_wt_git_canon, tampered, True, True
        return admin_pin, wt_canon, expected_wt_git_canon, tampered, False, False
    except (OSError, subprocess.SubprocessError, ContractError, MutationRunError) as err:
        if admin_pin is not None:
            return admin_pin, wt_canon, expected_wt_git_canon, tampered, True, False
        if isinstance(err, MutationRunError):
            raise
        raise MutationRunError("MUTATION_WORKTREE_CREATE_FAILED") from err


def _remove_tree_with_retry(
    parent: Path,
    path: Path,
    *,
    parent_pin: PinnedDir | None = None,
    pin: PinnedDir | None = None,
    require_empty: bool = False,
    on_tampering: Callable[[], None] | None = None,
) -> bool:
    """Delegate verified direct-child tree removal to process_runner.remove_owned_tree."""
    try:
        p_id = (
            parent_pin.identity
            if parent_pin is not None
            else _stat_identity(os.lstat(_win_long_path(parent)))
        )
        c_id = pin.identity if pin is not None else _stat_identity(os.lstat(_win_long_path(path)))
    except OSError:
        return False
    return remove_owned_tree(
        parent,
        path,
        parent_identity=p_id,
        expected_identity=c_id,
        pin=pin,
        parent_pin=parent_pin,
        require_empty=require_empty,
        on_tampering=on_tampering,
    )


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


def _cleanup_workspace_root(
    ws_pin: PinnedDir | None,
    hooks_pin: PinnedDir | None = None,
    parent_pin: PinnedDir | None = None,
) -> bool:
    if ws_pin is None:
        return True
    try:
        if hooks_pin is not None and not remove_owned_tree(
            ws_pin.path,
            hooks_pin.path,
            parent_identity=ws_pin.identity,
            expected_identity=hooks_pin.identity,
            pin=hooks_pin,
            parent_pin=ws_pin,
            require_empty=True,
        ):
            return False
        p_path = parent_pin.path if parent_pin is not None else ws_pin.path.parent
        p_id = (
            parent_pin.identity
            if parent_pin is not None
            else _stat_identity(os.lstat(_win_long_path(p_path)))
        )
        return remove_owned_tree(
            p_path,
            ws_pin.path,
            parent_identity=p_id,
            expected_identity=ws_pin.identity,
            pin=ws_pin,
            parent_pin=parent_pin,
            require_empty=True,
        )
    except OSError:
        return False


def _cleanup_owned_worktree(
    root: Path,
    hooks_pin: PinnedDir,
    ws_pin: PinnedDir,
    wt: Path,
    wt_pin: PinnedDir,
    admin_pin: PinnedDir,
    wt_canon: str,
    expected_wt_git_canon: str,
) -> tuple[bool, bool, bool, _RetainedWorktree | None]:
    """Execute Case 3 / Case 4 verified tree cleanup and frozen single-worktree unregister.

    Returns (cleanup_failed, preserve_ws, main_tree_tampered, retained_entry).
    """
    wt_ok = (
        verify_owned_child_dir(
            ws_pin.path,
            wt,
            parent_identity=ws_pin.identity,
            expected_identity=wt_pin.identity,
            pin=wt_pin,
        )
        is not None
    )
    admin_ok = _verify_owned_worktree_admin(admin_pin, expected_wt_git_canon)
    link_ok = _verify_wt_git_link(wt / ".git", admin_pin.path) if wt_ok else False
    if not (wt_ok and admin_ok and link_ok):
        if not admin_ok:
            return True, True, True, None
        return (
            True,
            True,
            False,
            _RetainedWorktree(wt_canon, wt, admin_pin, expected_wt_git_canon, expect_absent=False),
        )

    tampered = False

    def _on_tamper() -> None:
        nonlocal tampered
        tampered = True

    removed = remove_owned_tree(
        ws_pin.path,
        wt,
        parent_identity=ws_pin.identity,
        expected_identity=wt_pin.identity,
        pin=wt_pin,
        parent_pin=ws_pin,
        on_tampering=_on_tamper,
    )
    if not removed or tampered:
        if tampered or not _verify_owned_worktree_admin(admin_pin, expected_wt_git_canon):
            return True, True, True, None
        return (
            True,
            True,
            False,
            _RetainedWorktree(wt_canon, wt, admin_pin, expected_wt_git_canon, expect_absent=False),
        )

    frozen = _freeze_ws_for_unregister(ws_pin)
    try:
        absent_ok = verify_owned_child_absent(
            ws_pin.path, wt, parent_identity=ws_pin.identity, parent_pin=ws_pin
        )
        adm_ok = _verify_owned_worktree_admin(admin_pin, expected_wt_git_canon)
        if not frozen:
            if not absent_ok or not adm_ok:
                return True, True, True, None
            return (
                True,
                True,
                False,
                _RetainedWorktree(
                    wt_canon, wt, admin_pin, expected_wt_git_canon, expect_absent=True
                ),
            )
        if not absent_ok or not adm_ok:
            return True, True, True, None
        if os.name == "nt":
            admin_pin.close()
        try:
            _git(root, hooks_pin.path, "worktree", "remove", "--force", str(wt))
            unreg_ok = not _worktree_is_registered(root, hooks_pin.path, wt_canon)
        except (ContractError, OSError, subprocess.SubprocessError):
            unreg_ok = False
        post_absent = verify_owned_child_absent(
            ws_pin.path, wt, parent_identity=ws_pin.identity, parent_pin=ws_pin
        )
        if unreg_ok and post_absent:
            return False, False, False, None
        post_tampered = (not post_absent) or (
            os.name != "nt" and not _verify_owned_worktree_admin(admin_pin, expected_wt_git_canon)
        )
        return True, True, post_tampered, None
    finally:
        if frozen:
            _unfreeze_ws(ws_pin)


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
    hooks_pin: PinnedDir,
    ws_pin: PinnedDir,
    sub: str,
    manifest: MutationManifest,
    mats: dict[str, bytes],
    decl: MutationDeclaration,
) -> tuple[MutationProbe, str | None, bool, bool, bool, bool, _RetainedWorktree | None]:
    wt: Path | None = None
    scratch: Path | None = None
    wt_pin: PinnedDir | None = None
    scratch_pin: PinnedDir | None = None
    admin_pin: PinnedDir | None = None
    wt_canon: str | None = None
    expected_wt_git_canon: str | None = None
    owned_registration = False
    git_add_launched = False
    cleanup_revoked = False
    base_rc = mut_rc = None
    to, dur, reason, c_unk, c_fail, preserve_ws, tampered = (
        False,
        0,
        None,
        False,
        False,
        False,
        False,
    )
    b_rep = m_rep = b_sha = m_sha = b_lc = m_lc = None
    retained: _RetainedWorktree | None = None

    def _mark_add_launched() -> None:
        nonlocal git_add_launched
        git_add_launched = True

    try:
        wt, scratch = (
            _validated_child(ws_pin.path, decl.mutation_id),
            _validated_child(ws_pin.path, f"{decl.mutation_id}-tmp"),
        )
        pre_worktrees = {r.path_canon for r in _parse_worktree_list(root, hooks_pin.path)}
        cand_wt_canon = _canon_path(
            Path(_canon_path(ws_pin.path, strict=True)) / wt.name, strict=False
        )
        if cand_wt_canon in pre_worktrees:
            preserve_ws = True
            raise MutationRunError(_E_WS)
        try:
            scratch_pin = create_private_dir(ws_pin.path, scratch.name, random_suffix=False)
        except FileExistsError as err:
            preserve_ws = True
            raise MutationRunError(_E_WS) from err
        except OSError as err:
            raise MutationRunError(_E_WS) from err
        try:
            wt_pin = create_private_dir(ws_pin.path, wt.name, random_suffix=False)
        except FileExistsError as err:
            preserve_ws, c_fail = True, True
            raise MutationRunError("MUTATION_WORKTREE_CREATE_FAILED") from err
        except OSError as err:
            raise MutationRunError("MUTATION_WORKTREE_CREATE_FAILED") from err

        (
            admin_pin,
            wt_canon,
            expected_wt_git_canon,
            create_tampered,
            create_failed,
            create_revoked,
        ) = _create_detached_worktree(
            root,
            hooks_pin.path,
            wt,
            sub,
            ws_pin=ws_pin,
            wt_pin=wt_pin,
            pre_worktrees=pre_worktrees,
            on_add_spawn=_mark_add_launched,
        )
        if create_tampered:
            tampered = True
        if create_revoked:
            cleanup_revoked = True
        if admin_pin is not None and wt_canon is not None and expected_wt_git_canon is not None:
            owned_registration = True
        if create_failed or not owned_registration:
            raise MutationRunError("MUTATION_WORKTREE_CREATE_FAILED")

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
        try:
            if c_unk:
                preserve_ws = True
            else:
                try:
                    if scratch_pin is not None and not remove_owned_tree(
                        ws_pin.path,
                        scratch_pin.path,
                        parent_identity=ws_pin.identity,
                        expected_identity=scratch_pin.identity,
                        pin=scratch_pin,
                        parent_pin=ws_pin,
                    ):
                        c_fail, preserve_ws = True, True
                    if wt is not None and wt_pin is not None:
                        if not owned_registration:
                            wt_ok = (
                                verify_owned_child_dir(
                                    ws_pin.path,
                                    wt,
                                    parent_identity=ws_pin.identity,
                                    expected_identity=wt_pin.identity,
                                    pin=wt_pin,
                                )
                                is not None
                            )
                            reclaimed = wt_ok and remove_owned_tree(
                                ws_pin.path,
                                wt,
                                parent_identity=ws_pin.identity,
                                expected_identity=wt_pin.identity,
                                pin=wt_pin,
                                parent_pin=ws_pin,
                                require_empty=True,
                            )
                            if not reclaimed:
                                c_fail, preserve_ws = True, True
                        elif (
                            admin_pin is not None
                            and wt_canon is not None
                            and expected_wt_git_canon is not None
                        ):
                            if cleanup_revoked or tampered:
                                c_fail, preserve_ws = True, True
                                if tampered or not _verify_owned_worktree_admin(
                                    admin_pin, expected_wt_git_canon
                                ):
                                    tampered = True
                                    retained = None
                                else:
                                    retained = _RetainedWorktree(
                                        wt_canon,
                                        wt,
                                        admin_pin,
                                        expected_wt_git_canon,
                                        expect_absent=False,
                                    )
                            else:
                                wt_cf, wt_pw, wt_tm, retained = _cleanup_owned_worktree(
                                    root,
                                    hooks_pin,
                                    ws_pin,
                                    wt,
                                    wt_pin,
                                    admin_pin,
                                    wt_canon,
                                    expected_wt_git_canon,
                                )
                                c_fail = c_fail or wt_cf
                                preserve_ws = preserve_ws or wt_pw
                                tampered = tampered or wt_tm
                except (ContractError, OSError, subprocess.SubprocessError):
                    c_fail, preserve_ws = True, True
        finally:
            if wt_pin is not None:
                wt_pin.close()
            if scratch_pin is not None:
                scratch_pin.close()
            if admin_pin is not None and (retained is None or retained.admin_pin is not admin_pin):
                admin_pin.close()
    _ = git_add_launched
    return probe, reason, c_unk, c_fail, preserve_ws, tampered, retained


def _verify_retained_entries(ws_pin: PinnedDir, retained: Sequence[_RetainedWorktree]) -> bool:
    for rec in retained:
        if not _verify_owned_worktree_admin(rec.admin_pin, rec.expected_wt_git_canon):
            return False
        if rec.expect_absent and not verify_owned_child_absent(
            ws_pin.path,
            rec.wt_path,
            parent_identity=ws_pin.identity,
            parent_pin=ws_pin,
        ):
            return False
    return True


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
    ws_pin: PinnedDir | None = None
    parent_pin: PinnedDir | None = None
    hooks_pin: PinnedDir | None = None
    preserve_preflight_ws = False
    preflight_ok = False
    try:
        ws_pin, parent_pin = _create_pinned_workspace_root()
        hooks = _validated_child(ws_pin.path, "hooks")
        try:
            hooks_pin = create_private_dir(ws_pin.path, hooks.name, random_suffix=False)
        except FileExistsError as err:
            preserve_preflight_ws = True
            raise MutationRunError(_E_WS) from err
        except OSError as err:
            preserve_preflight_ws = True
            raise MutationRunError(_E_WS) from err
        _validate_subject(root, hooks_pin.path, subject_commit)
        declared, mats = _controlled_paths(manifest), subject_materials(root, subject_commit)
        paths = tuple(sorted(mats))
        if not loaded_engine_matches(root, mats) or not set(declared).issubset(mats):
            raise MutationRunError(_E_DRIFT)
        assert_no_checkout_filters(root, hooks_pin.path, subject_commit, paths)
        _assert_controlled_paths_at_subject(root, hooks_pin.path, subject_commit, paths)
        if not all(material_file_matches(root, p, mats[p]) for p in paths):
            raise MutationRunError(_E_DRIFT)
        snapshot = _snapshot_main_tree(root, hooks_pin.path, paths)
        preflight_ok = True
    except (MutationRunError, ContractError, OSError) as err:
        cleanup_ok = (
            True
            if preserve_preflight_ws
            else _cleanup_workspace_root(ws_pin, hooks_pin, parent_pin)
        )
        if preserve_preflight_ws or not cleanup_ok:
            if preserve_preflight_ws:
                raise _contract(_E_WS, "Workspace invalid") from err
            raise _contract("MUTATION_WORKTREE_CLEANUP_FAILED", "Preflight cleanup failed") from err
        if isinstance(err, ContractError):
            raise
        raise _contract(
            err.code if isinstance(err, MutationRunError) else _E_WS, "Workspace invalid"
        ) from err
    finally:
        if not preflight_ok:
            if hooks_pin is not None:
                hooks_pin.close()
            if ws_pin is not None:
                ws_pin.close()
            if parent_pin is not None:
                parent_pin.close()

    assert ws_pin is not None and hooks_pin is not None and parent_pin is not None
    probes, cleanup_failed, cleanup_unknown, preserve_ws, main_tree_tampered = (
        _not_executed(manifest.mutations),
        False,
        False,
        False,
        False,
    )
    run_reason: str | None = None
    unchanged = False
    retained_list: list[_RetainedWorktree] = []
    try:
        for idx, decl in enumerate(manifest.mutations):
            probe, reason, c_unk, c_fail, p_ws, m_tampered, retained_item = _run_one_mutation(
                root, hooks_pin, ws_pin, subject_commit, manifest, mats, decl
            )
            probes[idx] = probe
            cleanup_unknown = cleanup_unknown or c_unk
            cleanup_failed = cleanup_failed or c_fail
            preserve_ws = preserve_ws or p_ws
            main_tree_tampered = main_tree_tampered or m_tampered
            if retained_item is not None:
                retained_list.append(retained_item)
            if reason is not None or cleanup_failed or main_tree_tampered:
                run_reason = reason
                break
    finally:
        try:
            try:
                if retained_list and not cleanup_unknown and not main_tree_tampered:
                    if not _verify_retained_entries(ws_pin, retained_list):
                        main_tree_tampered = True
                deduct_entries: Sequence[_RetainedWorktree] = (
                    () if (cleanup_unknown or main_tree_tampered) else retained_list
                )
                snap_ok = _main_tree_unchanged(
                    root, hooks_pin.path, snapshot, retained_worktrees=deduct_entries
                )
                if retained_list and not cleanup_unknown and not main_tree_tampered:
                    if not _verify_retained_entries(ws_pin, retained_list):
                        main_tree_tampered = True
                unchanged = (not main_tree_tampered) and snap_ok
            except (ContractError, OSError, subprocess.SubprocessError):
                unchanged = False
            if (
                not cleanup_unknown
                and not preserve_ws
                and not _cleanup_workspace_root(ws_pin, hooks_pin, parent_pin)
            ):
                cleanup_failed = True
        finally:
            for item in retained_list:
                item.admin_pin.close()
            hooks_pin.close()
            ws_pin.close()
            parent_pin.close()

    if cleanup_unknown:
        run_reason = _E_UNK
    elif not unchanged:
        run_reason = "MUTATION_MAIN_TREE_CHANGED"
    elif cleanup_failed:
        run_reason = "MUTATION_WORKTREE_CLEANUP_FAILED"
    return MutationRun(manifest.manifest_id, subject_commit, tuple(probes), unchanged, run_reason)
