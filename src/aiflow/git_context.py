"""Read-only Git context collection for AI Flow tasks."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from aiflow.errors import AiflowError, ContractError
from aiflow.scope import (
    ScopeAssessment,
    assess_governance_only_scope,
    assess_scope,
    collect_verification_changed_paths,
    validate_no_symlink_components,
    validate_task_governance_directory,
)
from aiflow.storage import TASK_ID_PATTERN

GIT_TIMEOUT_SECONDS = 10
HEAD_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_GIT_ENV_OVERRIDES = {
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_NO_LAZY_FETCH": "1",
}
_LS_FILES_TAGS = frozenset({"H", "h", "S", "s", "M", "m", "R", "r", "C", "c", "K", "k", "?"})
_CommitKind = Literal["commit", "missing", "wrong_type"]


@dataclass(frozen=True)
class GitContext:
    """Normalized identity and version facts for one checkout."""

    repository_id: str
    repository_path: str
    branch: str
    head: str
    worktree_dirty: bool
    dirty_paths: tuple[str, ...]
    worktree_scope_paths: tuple[str, ...] | None = None
    unverifiable_index_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerificationGitBinding:
    """Immutable task version facts that a verification run must preserve."""

    repository_id: str
    branch: str
    base_commit: str
    subject_commit: str


@dataclass(frozen=True)
class VerificationGitAssessment:
    """Replayable Git boundary decision for one provisional or final verification."""

    mode: Literal["provisional", "final"]
    gate_eligible: bool
    reason_codes: tuple[str, ...]
    subject_commit: str
    attestation_head: str
    committed_scope: ScopeAssessment
    attestation_scope: ScopeAssessment
    worktree_scope: ScopeAssessment
    subject_sync_event: dict[str, object] | None


def _need(cond: bool, msg: str, code: str, **details: object) -> None:
    if not cond:
        raise AiflowError(msg, code=code, details=details)


def _exec_git(
    cwd: Path, arguments: tuple[str, ...], *, failure_code: str, stdin: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *arguments],
            cwd=cwd,
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
            env={**os.environ, **_GIT_ENV_OVERRIDES},
            input=stdin,
        )
    except subprocess.TimeoutExpired as error:
        raise AiflowError(
            "Git command timed out",
            code="GIT_COMMAND_TIMEOUT",
            details={"command": arguments, "timeout_seconds": GIT_TIMEOUT_SECONDS},
        ) from error
    except OSError as error:
        raise AiflowError(
            "Could not run Git command", code=failure_code, details={"command": arguments}
        ) from error


def _run_git_bytes(
    cwd: Path, arguments: tuple[str, ...], *, failure_code: str, stdin: bytes | None = None
) -> bytes:
    res = _exec_git(cwd, arguments, failure_code=failure_code, stdin=stdin)
    _need(
        res.returncode == 0,
        "Git command did not complete successfully",
        failure_code,
        command=arguments,
        returncode=res.returncode,
    )
    return res.stdout


def _run_git(cwd: Path, arguments: tuple[str, ...], *, failure_code: str) -> str:
    try:
        return (
            _run_git_bytes(cwd, arguments, failure_code=failure_code).decode("utf-8").rstrip("\r\n")
        )
    except UnicodeDecodeError as error:
        raise AiflowError("Git output is not valid UTF-8", code="GIT_OUTPUT_INVALID") from error


def _read_repository_id(repository_root: Path) -> str:
    rid_path = repository_root / ".ai" / "repository-id"
    validate_no_symlink_components(
        rid_path,
        code="GIT_REPOSITORY_ID_INVALID",
        allow_missing_leaf=False,
        stop_at=repository_root,
        require_single_link=True,
    )
    try:
        info = os.lstat(rid_path)
        _need(
            stat.S_ISREG(info.st_mode),
            "Repository ID must be a regular file",
            "GIT_REPOSITORY_ID_INVALID",
        )
        lines = rid_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as error:
        raise AiflowError(
            "Repository ID is missing or unreadable", code="GIT_REPOSITORY_ID_INVALID"
        ) from error
    _need(
        len(lines) == 1 and lines[0] == lines[0].strip(),
        "Repository ID must be one canonical UUID line",
        "GIT_REPOSITORY_ID_INVALID",
    )
    try:
        parsed = uuid.UUID(lines[0])
    except ValueError as error:
        raise AiflowError(
            "Repository ID is not a valid UUID", code="GIT_REPOSITORY_ID_INVALID"
        ) from error
    _need(
        str(parsed) == lines[0] and parsed.version == 4,
        "Repository ID is not a canonical UUIDv4",
        "GIT_REPOSITORY_ID_INVALID",
    )
    return lines[0]


def _read_branch(repository_root: Path) -> str:
    res = _exec_git(
        repository_root,
        ("symbolic-ref", "--short", "-q", "HEAD"),
        failure_code="GIT_BRANCH_UNAVAILABLE",
    )
    if res.returncode == 1:
        return "DETACHED"
    _need(
        res.returncode == 0,
        "Could not inspect Git branch",
        "GIT_BRANCH_UNAVAILABLE",
        returncode=res.returncode,
    )
    try:
        branch = res.stdout.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError as error:
        raise AiflowError("Git branch is not valid UTF-8", code="GIT_OUTPUT_INVALID") from error
    _need(bool(branch), "Git branch is empty", "GIT_BRANCH_UNAVAILABLE")
    return branch


def _valid_branch(branch: str) -> bool:
    return (
        bool(branch)
        and not branch.endswith(".")
        and not any(ord(c) <= 32 or ord(c) == 127 or c in "~^:?*[\\" for c in branch)
        and ".." not in branch
        and "@{" not in branch
        and all(p and not p.startswith(".") and not p.endswith(".lock") for p in branch.split("/"))
    )


def _norm_status_path(path: str, *, allow_newline: bool = False) -> str:
    ok = (
        bool(path)
        and "\\" not in path
        and re.match(r"^[A-Za-z]:", path) is None
        and not (os.name == "nt" and ":" in path)
        and not any(
            (ord(c) < 32 or ord(c) == 127) and not (allow_newline and c == "\n") for c in path
        )
        and not any(p in {"", ".", ".."} for p in path.split("/"))
    )
    _need(ok, "Git status contained an invalid path", "GIT_STATUS_INVALID")
    return path


def _parse_status_with_scope_paths(
    status: str,
) -> tuple[str, str, tuple[str, ...], bool, tuple[str, ...]]:
    """Validate porcelain-v2 output, tracking dirty paths plus rename/copy sources for scope."""
    _need(status.endswith("\0"), "Git status records are incomplete", "GIT_STATUS_INVALID")
    records = iter(status[:-1].split("\0"))
    headers: dict[str, str] = {}
    paths: set[str] = set()
    scope_paths: set[str] = set()
    in_paths = False
    for rec in records:
        if rec.startswith("# "):
            name, sep, val = rec[2:].partition(" ")
            hdr_ok = (
                not in_paths
                and bool(sep)
                and name in {"branch.oid", "branch.head", "branch.upstream", "branch.ab"}
                and name not in headers
            )
            _need(hdr_ok, "Git status headers are invalid", "GIT_STATUS_INVALID")
            headers[name] = val
            continue
        in_paths, kind = True, rec[:1]
        if kind == "?" and rec.startswith("? "):
            path = rec[2:]
        elif kind in {"1", "2", "u"}:
            cnt = {"1": 8, "2": 9, "u": 10}[kind]
            f = rec.split(" ", maxsplit=cnt)
            _need(
                len(f) == cnt + 1 and f[0] == kind,
                "Git status entry is incomplete",
                "GIT_STATUS_INVALID",
            )
            xy, sub = f[1], f[2]
            xy_ok = (
                xy in {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
                if kind == "u"
                else all(c in (".MTADRC" if kind == "2" else ".MTAD") for c in xy)
            )
            _need(
                len(xy) == 2
                and xy != ".."
                and xy_ok
                and re.fullmatch(r"N\.\.\.|S[.C][.M][.U]", sub) is not None,
                "Git status flags are invalid",
                "GIT_STATUS_INVALID",
            )
            modes = f[3:7] if kind == "u" else f[3:6]
            hashes = f[7:10] if kind == "u" else f[6:8]
            _need(
                all(m in {"000000", "100644", "100755", "120000", "160000"} for m in modes),
                "Git status modes are invalid",
                "GIT_STATUS_INVALID",
            )
            _need(
                all(HEAD_PATTERN.fullmatch(h) is not None for h in hashes),
                "Git status object IDs are invalid",
                "GIT_STATUS_INVALID",
            )
            if kind == "2":
                score = f[8]
                _need(
                    re.fullmatch(r"[RC](?:100|[1-9]?[0-9])", score) is not None and score[0] in xy,
                    "Git status rename score is invalid",
                    "GIT_STATUS_INVALID",
                )
                scope_paths.add(_norm_status_path(next(records, "")))
            path = f[-1]
        else:
            raise AiflowError("Git status record is unknown", code="GIT_STATUS_INVALID")
        path = _norm_status_path(path)
        _need(path not in paths, "Git status path is duplicated", "GIT_STATUS_INVALID")
        paths.add(path)
        scope_paths.add(path)
    head = headers.get("branch.oid")
    _need(
        head is not None and head != "(initial)", "Git HEAD is unavailable", "GIT_HEAD_UNAVAILABLE"
    )
    assert head is not None
    _need(
        HEAD_PATTERN.fullmatch(head) is not None,
        "Git HEAD is not a 40-character commit",
        "GIT_HEAD_INVALID",
    )
    branch = headers.get("branch.head", "")
    _need(
        branch == "(detached)" or _valid_branch(branch),
        "Git branch is unavailable or invalid",
        "GIT_BRANCH_UNAVAILABLE",
    )
    up, ab = headers.get("branch.upstream"), headers.get("branch.ab")
    trk_ok = (up is None or _valid_branch(up)) and (
        ab is None or (up is not None and re.fullmatch(r"\+[0-9]+ -[0-9]+", ab) is not None)
    )
    _need(trk_ok, "Git status tracking headers are invalid", "GIT_STATUS_INVALID")
    return head, branch, tuple(sorted(paths)), up is not None, tuple(sorted(scope_paths))


def _parse_status(status: str) -> tuple[str, str, tuple[str, ...], bool]:
    """Validate the fixed porcelain-v2 protocol, including every changed path."""
    head, branch, paths, has_up, _ = _parse_status_with_scope_paths(status)
    return head, branch, paths, has_up


def _parse_tree_task_numbers(payload: bytes, *, hash_bytes: int, code: str) -> set[int]:
    nums: set[int] = set()
    idx, total = 0, len(payload)
    while idx < total:
        sp, nul = payload.find(b" ", idx), payload.find(b"\x00", idx)
        _need(sp != -1 and nul != -1 and idx < sp <= nul, "Git tree entry header is invalid", code)
        _need(payload[idx:sp].isdigit(), "Git tree entry mode is invalid", code)
        name_b, end = payload[sp + 1 : nul], nul + 1 + hash_bytes
        _need(bool(name_b) and end <= total, "Git tree entry object is invalid", code)
        try:
            name = name_b.decode("utf-8")
        except UnicodeDecodeError as error:
            raise AiflowError("Git tree entry name is not valid UTF-8", code=code) from error
        if (m := TASK_ID_PATTERN.fullmatch(name)) is not None:
            nums.add(int(m.group("number")))
        idx = end
    return nums


def _parse_cat_file_batch_tasks(output: bytes, *, expected_count: int, code: str) -> frozenset[int]:
    nums: set[int] = set()
    seen: set[str] = set()
    off, total, parsed = 0, len(output), 0
    while off < total:
        nl = output.find(b"\n", off)
        _need(nl != -1, "Git cat-file header is incomplete", code)
        try:
            hdr = output[off:nl].decode("utf-8")
        except UnicodeDecodeError as error:
            raise AiflowError("Git cat-file header is not valid UTF-8", code=code) from error
        off, parsed = nl + 1, parsed + 1
        if hdr.endswith(" missing"):
            continue
        parts = hdr.split(" ")
        _need(len(parts) == 3, "Git cat-file header is invalid", code)
        oid, otype, sz_s = parts
        meta_ok = (
            re.fullmatch(r"[0-9a-f]{40,64}", oid) is not None
            and len(oid) % 2 == 0
            and sz_s.isdigit()
        )
        _need(meta_ok, "Git cat-file object metadata is invalid", code)
        end = off + int(sz_s)
        _need(
            end < total and output[end : end + 1] == b"\n",
            "Git cat-file payload is truncated",
            code,
        )
        if otype == "tree" and oid not in seen:
            seen.add(oid)
            nums.update(
                _parse_tree_task_numbers(output[off:end], hash_bytes=len(oid) // 2, code=code)
            )
        off = end + 1
    _need(parsed == expected_count, "Git cat-file response count mismatch", code)
    return frozenset(nums)


def task_numbers_in_refs(repository_root: Path) -> frozenset[int]:
    """Return TASK numbers under ``.ai/tasks`` in every local and remote-tracking branch."""
    code = "GIT_TASK_REFS_UNAVAILABLE"
    try:
        refs = _run_git(
            repository_root,
            ("for-each-ref", "--format=%(objectname)", "refs/heads", "refs/remotes"),
            failure_code=code,
        )
    except AiflowError as error:
        if error.code == "GIT_COMMAND_TIMEOUT":
            raise AiflowError(
                "Could not inspect Git branch task refs before timeout", code=code
            ) from error
        raise
    commits = sorted(set(refs.split()))
    if not commits:
        return frozenset()
    _need(
        all(re.fullmatch(r"[0-9a-f]{40,64}", c) is not None for c in commits),
        "Git ref object ID is invalid",
        code,
    )
    batch_in = "".join(f"{c}^{{tree}}:.ai/tasks\n" for c in commits).encode("ascii")
    try:
        batch_out = _run_git_bytes(
            repository_root, ("cat-file", "--batch"), failure_code=code, stdin=batch_in
        )
    except AiflowError as error:
        if error.code == "GIT_COMMAND_TIMEOUT":
            raise AiflowError(
                "Could not inspect Git branch task trees before timeout", code=code
            ) from error
        raise
    return _parse_cat_file_batch_tasks(batch_out, expected_count=len(commits), code=code)


def resolve_repository_root(path: Path) -> Path:
    """Locate the enclosing Git worktree without crossing a nested Git boundary."""
    req_path = path.resolve()
    root_out = _run_git(
        req_path, ("rev-parse", "--show-toplevel"), failure_code="GIT_NOT_REPOSITORY"
    )
    _need(bool(root_out), "Git repository root is empty", "GIT_NOT_REPOSITORY")
    root_p = Path(root_out)
    _need(root_p.is_absolute(), "Git repository root is not absolute", "GIT_NOT_REPOSITORY")
    repo_root = root_p.resolve()
    _need(
        req_path.is_relative_to(repo_root),
        "Git repository root is not an ancestor of the directory",
        "GIT_ROOT_INVALID",
    )
    cur = req_path
    while cur != repo_root:
        _need(
            not ((cur / ".git").is_file() or (cur / ".git").is_dir()),
            "Git repository root crosses a nested Git boundary",
            "GIT_ROOT_INVALID",
        )
        cur = cur.parent
    return repo_root


def _parse_ls_files_hidden_flags(output: bytes) -> tuple[str, ...]:
    """Validate ``git ls-files -v -z`` output and return assume-unchanged/skip-worktree paths."""
    if not output:
        return ()
    try:
        decoded = output.decode("utf-8")
    except UnicodeDecodeError as error:
        raise AiflowError("Git output is not valid UTF-8", code="GIT_OUTPUT_INVALID") from error
    _need(decoded.endswith("\0"), "Git index records are incomplete", "GIT_STATUS_INVALID")
    text = decoded[:-1]
    hidden: set[str] = set()
    for rec in text.split("\0"):
        _need(
            len(rec) >= 3 and rec[1] == " " and rec[0] in _LS_FILES_TAGS,
            "Git index record is invalid",
            "GIT_STATUS_INVALID",
        )
        is_hidden = rec[0] == "S" or rec[0].islower()
        path = _norm_status_path(rec[2:], allow_newline=not is_hidden and os.name != "nt")
        if is_hidden:
            hidden.add(path)
    return tuple(sorted(hidden))


class AdvisoryGitError(AiflowError):
    """A second checkout observation cannot support the same advisory report."""


@dataclass
class _AdvisoryCheckout:
    first: tuple[GitContext, str, bytes] | None = None


_ADVISORY_CHECKOUT: ContextVar[_AdvisoryCheckout | None] = ContextVar(
    "advisory_checkout", default=None
)


@contextmanager
def guard_advisory_checkout() -> Iterator[None]:
    """Require status and Gate to independently observe the same checkout."""
    token = _ADVISORY_CHECKOUT.set(_AdvisoryCheckout())
    try:
        yield
    finally:
        _ADVISORY_CHECKOUT.reset(token)


def collect_git_context(path: Path) -> GitContext:
    """Collect normalized repository facts without reading business file contents."""
    check = _ADVISORY_CHECKOUT.get()
    try:
        current = _read_git_context(path)
    except AiflowError as error:
        if check is not None and check.first is not None:
            raise AdvisoryGitError(
                "Could not recheck Git state during advise", code="ADVISE_GIT_RECHECK_FAILED"
            ) from error
        raise
    if check is not None:
        # Normalized dirty paths alone hide changes such as staging an already dirty file.
        if check.first is None:
            check.first = current
        elif current != check.first:
            raise AdvisoryGitError(
                "Git state changed during advise. Retry the query.", code="ADVISE_GIT_DRIFT"
            )
    return current[0]


def _read_git_context(path: Path) -> tuple[GitContext, str, bytes]:
    root = resolve_repository_root(path)
    repo_id = _read_repository_id(root)
    try:
        status = _run_git(
            root,
            (
                "status",
                "--porcelain=v2",
                "--branch",
                "--no-show-stash",
                "-z",
                "--untracked-files=all",
                "--ignore-submodules=none",
            ),
            failure_code="GIT_STATUS_UNAVAILABLE",
        )
    except AiflowError:
        head = _run_git(root, ("rev-parse", "HEAD"), failure_code="GIT_HEAD_UNAVAILABLE")
        _need(
            HEAD_PATTERN.fullmatch(head) is not None,
            "Git HEAD is not a 40-character commit",
            "GIT_HEAD_INVALID",
        )
        _read_branch(root)
        raise
    head, s_branch, dirty, has_up, scope_paths = _parse_status_with_scope_paths(status)
    branch = _read_branch(root)
    expected = {s_branch, f"heads/{s_branch}", f"refs/heads/{s_branch}"}
    if s_branch == "(detached)":
        expected.add("DETACHED")
        _need(
            not (branch == "DETACHED" and has_up),
            "Detached HEAD cannot have an upstream",
            "GIT_STATUS_INVALID",
        )
    _need(branch in expected, "Git branch observations do not agree", "GIT_BRANCH_UNAVAILABLE")
    ls_out = _run_git_bytes(root, ("ls-files", "-v", "-z"), failure_code="GIT_STATUS_UNAVAILABLE")
    unverifiable = _parse_ls_files_hidden_flags(ls_out)
    all_dirty = tuple(sorted(set(dirty) | set(unverifiable)))
    all_scope = tuple(sorted(set(scope_paths) | set(unverifiable)))
    context = GitContext(
        repo_id,
        root.as_posix(),
        branch,
        head,
        bool(all_dirty),
        all_dirty,
        all_scope,
        unverifiable,
    )
    return context, status, ls_out


def _inspect_commits(repository_root: Path, shas: Sequence[str]) -> dict[str, _CommitKind]:
    unique = tuple(dict.fromkeys(shas))
    if not unique:
        return {}
    _need(
        all(HEAD_PATTERN.fullmatch(s) is not None for s in unique),
        "Git object ID is invalid",
        "GIT_ANCESTRY_FAILED",
    )
    batch_in = ("\n".join(unique) + "\n").encode("ascii")
    out = _run_git_bytes(
        repository_root,
        ("cat-file", "--batch-check=%(objecttype)"),
        failure_code="GIT_ANCESTRY_FAILED",
        stdin=batch_in,
    )
    _need(out.endswith(b"\n"), "Git cat-file output is incomplete", "GIT_ANCESTRY_FAILED")
    try:
        lines = out[:-1].decode("utf-8").split("\n")
    except UnicodeDecodeError as error:
        raise AiflowError(
            "Git cat-file output is not valid UTF-8", code="GIT_ANCESTRY_FAILED"
        ) from error
    _need(len(lines) == len(unique), "Git cat-file response count mismatch", "GIT_ANCESTRY_FAILED")
    kinds: dict[str, _CommitKind] = {}
    for sha, line in zip(unique, lines, strict=True):
        if line == "commit":
            kinds[sha] = "commit"
        elif line in {"tag", "tree", "blob"}:
            kinds[sha] = "wrong_type"
        elif line == f"{sha} missing":
            kinds[sha] = "missing"
        else:
            raise AiflowError("Git cat-file output is invalid", code="GIT_ANCESTRY_FAILED")
    return kinds


def _check_ancestor(repository_root: Path, ancestor: str, descendant: str) -> bool:
    res = _exec_git(
        repository_root,
        ("merge-base", "--is-ancestor", ancestor, descendant),
        failure_code="GIT_ANCESTRY_FAILED",
    )
    if res.returncode == 0:
        return True
    if res.returncode == 1:
        return False
    raise AiflowError(
        "Could not inspect Git commit ancestry",
        code="GIT_ANCESTRY_FAILED",
        details={"returncode": res.returncode},
    )


def commits_are_ancestral(
    repository_root: Path, *, base_commit: str, subject_commit: str, head_commit: str
) -> bool:
    """Require the fixed verification chain base -> subject -> observed HEAD."""
    shas = (base_commit, subject_commit, head_commit)
    if any(not isinstance(s, str) or HEAD_PATTERN.fullmatch(s) is None for s in shas):
        return False
    kinds = _inspect_commits(repository_root, shas)
    if any(kinds[s] != "commit" for s in shas):
        return False
    if base_commit != subject_commit and not _check_ancestor(
        repository_root, base_commit, subject_commit
    ):
        return False
    if subject_commit != head_commit and not _check_ancestor(
        repository_root, subject_commit, head_commit
    ):
        return False
    return True


def evaluate_verification_git_context(
    repository_root: Path,
    *,
    task_id: str,
    allowed_scope: tuple[str, ...],
    binding: VerificationGitBinding,
    mode: Literal["provisional", "final"],
) -> VerificationGitAssessment:
    """Assess a verification snapshot without mutating task state or Git history."""
    _need(mode in {"provisional", "final"}, "Verification mode is invalid", "VERIFY_MODE_INVALID")
    if (
        not isinstance(binding.base_commit, str)
        or HEAD_PATTERN.fullmatch(binding.base_commit) is None
        or not isinstance(binding.subject_commit, str)
        or HEAD_PATTERN.fullmatch(binding.subject_commit) is None
    ):
        raise ContractError(
            "Verification Git binding commit is invalid", code="VERIFY_BINDING_INVALID"
        )
    repo = resolve_repository_root(repository_root)
    validate_task_governance_directory(repo, task_id)
    ctx = collect_git_context(repo)
    repo = Path(ctx.repository_path)
    kinds = _inspect_commits(repo, (binding.base_commit, binding.subject_commit, ctx.head))
    base_kind, subj_kind, head_kind = (
        kinds[binding.base_commit],
        kinds[binding.subject_commit],
        kinds[ctx.head],
    )
    reasons: list[str] = []
    if ctx.repository_id != binding.repository_id:
        reasons.append("VERIFY_REPOSITORY_CHANGED")
    if ctx.branch != binding.branch:
        reasons.append("VERIFY_BRANCH_CHANGED")
    base_le_head = (
        base_kind == "commit"
        and head_kind == "commit"
        and (
            binding.base_commit == ctx.head or _check_ancestor(repo, binding.base_commit, ctx.head)
        )
    )
    if base_kind == "missing":
        reasons.append("VERIFY_BASE_MISSING")
    elif base_kind == "wrong_type":
        reasons.append("VERIFY_BASE_NOT_COMMIT")
    elif not base_le_head:
        reasons.append("VERIFY_BASE_UNREACHABLE")
    if binding.subject_commit == binding.base_commit:
        subj_le_head = base_le_head
        base_le_subj = base_kind == "commit"
    else:
        subj_le_head = (
            subj_kind == "commit"
            and head_kind == "commit"
            and (
                binding.subject_commit == ctx.head
                or _check_ancestor(repo, binding.subject_commit, ctx.head)
            )
        )
        base_le_subj = (
            base_kind == "commit"
            and subj_kind == "commit"
            and _check_ancestor(repo, binding.base_commit, binding.subject_commit)
        )
    if subj_kind == "missing":
        reasons.append("VERIFY_SUBJECT_MISSING")
    elif subj_kind == "wrong_type":
        reasons.append("VERIFY_SUBJECT_NOT_COMMIT")
    elif not subj_le_head or (
        base_kind == "commit" and binding.base_commit != binding.subject_commit and not base_le_subj
    ):
        reasons.append("VERIFY_SUBJECT_UNREACHABLE")
    ancestral = (
        base_kind == "commit"
        and subj_kind == "commit"
        and head_kind == "commit"
        and base_le_subj
        and subj_le_head
    )
    wt_paths = ctx.worktree_scope_paths if ctx.worktree_scope_paths is not None else ctx.dirty_paths
    if base_kind == "commit" and subj_kind == "commit":
        changes = collect_verification_changed_paths(
            repo,
            base_commit=binding.base_commit,
            subject_commit=binding.subject_commit,
            head_commit=ctx.head,
            worktree_paths=wt_paths,
        )
        comm_paths, att_paths, worktree_paths = (
            changes.committed,
            changes.attestation,
            changes.worktree,
        )
    else:
        comm_paths, att_paths, worktree_paths = (), (), wt_paths
    comm_sc = assess_scope(
        comm_paths, allowed_scope, task_id=task_id, repository_root=repo, cache_patterns=()
    )
    att_sc = assess_governance_only_scope(att_paths, task_id=task_id, repository_root=repo)
    wt_sc = assess_governance_only_scope(worktree_paths, task_id=task_id, repository_root=repo)
    subject, sync_cand = binding.subject_commit, False
    if mode == "final" and not att_sc.passed and ancestral:
        sync_cand = any(not p.startswith(".ai/tasks/") for p in att_sc.out_of_scope)
        if sync_cand:
            subject = ctx.head
            cand_chg = collect_verification_changed_paths(
                repo,
                base_commit=binding.base_commit,
                subject_commit=subject,
                head_commit=ctx.head,
                worktree_paths=wt_paths,
            )
            comm_sc = assess_scope(
                cand_chg.committed,
                allowed_scope,
                task_id=task_id,
                repository_root=repo,
                cache_patterns=(),
            )
    if ctx.unverifiable_index_paths:
        reasons.append("VERIFY_INDEX_UNVERIFIABLE")
    if comm_sc.unsafe_paths or att_sc.unsafe_paths or wt_sc.unsafe_paths:
        reasons.append("VERIFY_UNSAFE_PATH")
    if mode == "provisional":
        reasons.append("VERIFY_PROVISIONAL_NOT_GATE")
    else:
        if not comm_sc.passed or (not sync_cand and not att_sc.passed):
            reasons.append("VERIFY_SCOPE_EXCEEDED")
        if not wt_sc.passed:
            reasons.append("VERIFY_WORKTREE_DIRTY")
    ordered = tuple(sorted(set(reasons)))
    synced = mode == "final" and sync_cand and not ordered and subject == ctx.head
    ev: dict[str, object] | None = (
        {
            "event_type": "subject_commit_synchronized",
            "old_subject_commit": binding.subject_commit,
            "new_subject_commit": ctx.head,
            "base_commit": binding.base_commit,
            "repository_id": ctx.repository_id,
            "branch": ctx.branch,
            "observed_head": ctx.head,
            "mode": mode,
        }
        if synced
        else None
    )
    return VerificationGitAssessment(
        mode,
        mode == "final" and not ordered,
        ordered,
        subject,
        ctx.head,
        comm_sc,
        att_sc,
        wt_sc,
        ev,
    )
