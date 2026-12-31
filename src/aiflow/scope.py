"""Read-only scope guards and AUTO preflight facts."""

from __future__ import annotations

import fnmatch
import os
import re
import stat
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from typing import Sequence

from aiflow.errors import ContractError, StorageError
from aiflow.storage import is_reparse_or_symlink, validate_task_id

_GIT_ENV_OVERRIDES = {
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_NO_LAZY_FETCH": "1",
}
_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")

DEFAULT_CACHE_PATTERNS = frozenset(
    {
        ".pytest_cache/**",
        ".mypy_cache/**",
        ".ruff_cache/**",
        "**/__pycache__/**",
        "**/*.pyc",
        ".coverage",
    }
)
_PREFLIGHT_PRIORITY = {
    "AUTO_FORBIDDEN_ACTION": 10,
    "AUTO_SCOPE_EXCEEDED": 20,
    "AUTO_ROUTE_REQUIRED": 30,
    "AUTO_SPEC_NOT_FROZEN": 40,
    "AUTO_APPROVAL_REQUIRED": 50,
    "AUTO_VERIFICATION_INCOMPLETE": 60,
}


@dataclass(frozen=True)
class ScopeAssessment:
    """A deterministic split of changed paths by scope and explicit cache exclusions."""

    allowed: tuple[str, ...]
    out_of_scope: tuple[str, ...]
    ignored: tuple[str, ...]
    unsafe_paths: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.out_of_scope


@dataclass(frozen=True)
class ChangedPaths:
    """Normalized paths observed in committed and worktree change sources."""

    paths: tuple[str, ...]


@dataclass(frozen=True)
class VerificationChangedPaths:
    """All independently governed path sets used by verification."""

    committed: tuple[str, ...]
    attestation: tuple[str, ...]
    worktree: tuple[str, ...]


@dataclass(frozen=True)
class AutoPreflightFacts:
    """Facts a caller collects before allowing an AUTO command to proceed."""

    unfinished_routes: tuple[str, ...]
    specification_frozen: bool
    required_approvals_present: bool
    forbidden_actions_present: bool
    scope: ScopeAssessment
    verification_complete: bool


@dataclass(frozen=True)
class AutoPreflightResult:
    """Safety-sorted AUTO gate result."""

    passed: bool
    failure_codes: tuple[str, ...]


def normalize_repository_path(path: str) -> str:
    """Return one relative POSIX path or reject traversal and absolute inputs."""
    if not isinstance(path, str) or not path.strip():
        raise ContractError("Repository path is invalid", code="SCOPE_PATH_INVALID")
    raw = path.replace("\\", "/")
    if raw.startswith("/") or PureWindowsPath(path).is_absolute():
        raise ContractError("Repository path must be relative", code="SCOPE_PATH_ABSOLUTE")
    parts = raw.split("/")
    if any(p in {"", ".", ".."} for p in parts):
        raise ContractError("Repository path is invalid", code="SCOPE_PATH_INVALID")
    return "/".join(parts)


def forbidden_action_present(
    forbidden_actions: Sequence[object], planned_actions: Sequence[object]
) -> bool:
    """Compare action names using the single normalized AUTO-preflight semantics."""
    forbidden = {
        a.strip().casefold() for a in forbidden_actions if isinstance(a, str) and a.strip()
    }
    return any(a.strip().casefold() in forbidden for a in planned_actions if isinstance(a, str))


def _validate_commit_sha(commit: str) -> str:
    if not isinstance(commit, str) or _COMMIT_SHA_RE.fullmatch(commit) is None:
        raise StorageError("Invalid Git commit", code="SCOPE_GIT_INVALID_COMMIT")
    return commit


def _validate_governance_segment(segment: str, *, code: str) -> str:
    bad = (
        not isinstance(segment, str)
        or segment in {"", ".", ".."}
        or "/" in segment
        or "\\" in segment
        or "\0" in segment
        or any(ord(c) < 32 or ord(c) == 127 for c in segment)
        or _DRIVE_PREFIX_RE.match(segment) is not None
        or (os.name == "nt" and ":" in segment)
    )
    if bad:
        raise ContractError("Governance path segment is invalid", code=code)
    return segment


def validate_no_symlink_components(
    path: Path,
    *,
    code: str = "SCOPE_PATH_ESCAPE",
    allow_missing_leaf: bool = False,
    stop_at: Path | None = None,
    require_single_link: bool = False,
) -> None:
    """Reject symlink/reparse components lexically before resolving; optional single-link check."""
    try:
        if stop_at is not None:
            rel = path.relative_to(stop_at)
            cur = stop_at
            chain = [cur := cur / part for part in rel.parts]
        else:
            chain = [p for p in reversed(path.parents) if p != p.parent] + [path]
        for cur in chain:
            is_leaf = cur == path
            try:
                info = os.lstat(cur)
            except FileNotFoundError:
                if allow_missing_leaf:
                    return
                raise ContractError("Path is missing", code=code)
            if is_reparse_or_symlink(info):
                raise ContractError("Path contains a symlink or reparse point", code=code)
            if not is_leaf and not stat.S_ISDIR(info.st_mode):
                raise ContractError("Path parent is not a directory", code=code)
            if (
                is_leaf
                and require_single_link
                and stat.S_ISREG(info.st_mode)
                and info.st_nlink != 1
            ):
                raise ContractError("Regular file must have a single link", code=code)
    except (OSError, RuntimeError, ValueError) as error:
        raise ContractError("Path validation failed", code=code) from error


def validate_task_governance_directory(repository_root: Path, task_id: str) -> None:
    """Validate .ai, .ai/tasks, and .ai/tasks/<task_id> lexically without directory nlink checks."""
    try:
        validate_task_id(task_id)
        root = repository_root.resolve()
        for cur in (root / ".ai", root / ".ai" / "tasks", root / ".ai" / "tasks" / task_id):
            try:
                info = os.lstat(cur)
            except FileNotFoundError:
                return
            if is_reparse_or_symlink(info) or not stat.S_ISDIR(info.st_mode):
                raise ContractError("Task governance directory is unsafe", code="SCOPE_PATH_ESCAPE")
    except (OSError, RuntimeError, ValueError) as error:
        raise ContractError(
            "Task governance directory is unsafe", code="SCOPE_PATH_ESCAPE"
        ) from error


def validate_task_governance_path(
    repository_root: Path,
    task_id: str,
    *relative_parts: str,
    allow_missing: bool = True,
    expect_dir: bool = False,
    require_single_link: bool = False,
    code: str = "SCOPE_PATH_ESCAPE",
) -> Path:
    """Validate a task governance path lexically before resolving it within the task directory."""
    try:
        validate_task_governance_directory(repository_root, task_id)
    except ContractError as error:
        if error.code == code:
            raise
        raise ContractError(error.message, code=code) from error
    if not relative_parts:
        raise ContractError("Governance relative path is required", code=code)
    parts = tuple(_validate_governance_segment(seg, code=code) for seg in relative_parts)
    try:
        root = repository_root.resolve()
        task_dir = root / ".ai" / "tasks" / task_id
        target = task_dir.joinpath(*parts)
        try:
            os.lstat(task_dir)
        except FileNotFoundError:
            if not allow_missing:
                raise ContractError("Task directory is missing", code=code)
            resolved = target.resolve()
            resolved.relative_to(task_dir.resolve())
            return resolved
        cur = task_dir
        for part in parts[:-1]:
            cur = cur / part
            try:
                info = os.lstat(cur)
            except FileNotFoundError:
                if allow_missing:
                    resolved = target.resolve()
                    resolved.relative_to(task_dir.resolve())
                    return resolved
                raise ContractError("Governance parent directory is missing", code=code)
            if is_reparse_or_symlink(info) or not stat.S_ISDIR(info.st_mode):
                raise ContractError("Governance parent directory is unsafe", code=code)
        try:
            leaf = os.lstat(target)
        except FileNotFoundError:
            if not allow_missing:
                raise ContractError("Governance path is missing", code=code)
        else:
            if is_reparse_or_symlink(leaf):
                raise ContractError("Governance path is a symlink", code=code)
            if expect_dir:
                if not stat.S_ISDIR(leaf.st_mode):
                    raise ContractError("Governance path is not a directory", code=code)
            else:
                if not stat.S_ISREG(leaf.st_mode):
                    raise ContractError("Governance path is not a regular file", code=code)
                if require_single_link and leaf.st_nlink != 1:
                    raise ContractError("Governance file must have a single link", code=code)
        resolved = target.resolve()
        resolved.relative_to(task_dir.resolve())
        return resolved
    except (OSError, RuntimeError, ValueError) as error:
        raise ContractError("Governance path validation failed", code=code) from error


def resolve_repository_path(repository_root: Path, path: str) -> Path:
    """Resolve a relative path and reject any symlink or reparse component."""
    norm = normalize_repository_path(path)
    try:
        root = repository_root.resolve()
        cur = root
        for part in norm.split("/"):
            cur = cur / part
            try:
                info = os.lstat(cur)
            except FileNotFoundError:
                break
            if is_reparse_or_symlink(info):
                raise ContractError(
                    "Repository path escapes through a symlink", code="SCOPE_PATH_ESCAPE"
                )
        cand = (root / norm).resolve()
        cand.relative_to(root)
        return cand
    except (OSError, RuntimeError, ValueError) as error:
        raise ContractError(
            "Repository path escapes through a symlink", code="SCOPE_PATH_ESCAPE"
        ) from error


def _matches_parts(pattern: tuple[str, ...], path: tuple[str, ...]) -> bool:
    if not pattern:
        return not path
    head, *tail = pattern
    rem = tuple(tail)
    if head == "**":
        return any(_matches_parts(rem, path[i:]) for i in range(len(path) + 1))
    return bool(path) and fnmatch.fnmatchcase(path[0], head) and _matches_parts(rem, path[1:])


def matches_scope(path: str, pattern: str) -> bool:
    """Match explicit POSIX glob segments; '*' never crosses a directory boundary."""
    return _matches_parts(
        tuple(normalize_repository_path(pattern).split("/")),
        tuple(normalize_repository_path(path).split("/")),
    )


def is_task_governance_path(path: str, task_id: str) -> bool:
    """Permit only the current task's governance records as a system exception."""
    return matches_scope(path, f".ai/tasks/{task_id}/**")


def assess_scope(
    paths: Sequence[str],
    allowed_scope: Sequence[str],
    *,
    task_id: str,
    repository_root: Path | None = None,
    cache_patterns: Sequence[str] = tuple(DEFAULT_CACHE_PATTERNS),
) -> ScopeAssessment:
    """Classify paths against allowed scope, current-task governance, and known caches."""
    allowed: set[str] = set()
    oos: set[str] = set()
    ignored: set[str] = set()
    unsafe: set[str] = set()
    norm_pats = tuple(normalize_repository_path(p) for p in allowed_scope)
    if not norm_pats:
        raise ContractError("Allowed scope is required", code="SCOPE_ALLOWED_EMPTY")
    norm_caches = tuple(normalize_repository_path(p) for p in cache_patterns)
    for raw in paths:
        try:
            path = normalize_repository_path(raw)
            if repository_root is not None:
                resolve_repository_path(repository_root, path)
        except ContractError as error:
            bad = str(raw).replace("\\", "/")
            oos.add(bad)
            if error.code == "SCOPE_PATH_ESCAPE":
                unsafe.add(bad)
            continue
        if any(matches_scope(path, p) for p in norm_caches):
            ignored.add(path)
        elif is_task_governance_path(path, task_id) or any(
            matches_scope(path, p) for p in norm_pats
        ):
            allowed.add(path)
        else:
            oos.add(path)
    return ScopeAssessment(
        tuple(sorted(allowed)), tuple(sorted(oos)), tuple(sorted(ignored)), tuple(sorted(unsafe))
    )


def assess_auto_scope(
    paths: Sequence[str],
    task_scope: Sequence[str],
    unit_scopes: Sequence[Sequence[str]],
    *,
    task_id: str,
    repository_root: Path | None = None,
    cache_patterns: Sequence[str] = tuple(DEFAULT_CACHE_PATTERNS),
) -> ScopeAssessment:
    """Require every business path to match task scope and at least one AUTO unit scope."""
    task = assess_scope(
        paths,
        task_scope,
        task_id=task_id,
        repository_root=repository_root,
        cache_patterns=cache_patterns,
    )
    unit = assess_scope(
        paths,
        tuple(p for ps in unit_scopes for p in ps),
        task_id=task_id,
        repository_root=repository_root,
        cache_patterns=cache_patterns,
    )
    return ScopeAssessment(
        allowed=tuple(sorted(set(task.allowed) & set(unit.allowed))),
        out_of_scope=tuple(sorted(set(task.out_of_scope) | set(unit.out_of_scope))),
        ignored=tuple(sorted(set(task.ignored) | set(unit.ignored))),
        unsafe_paths=tuple(sorted(set(task.unsafe_paths) | set(unit.unsafe_paths))),
    )


def _run_git(root: Path, arguments: Sequence[str]) -> bytes:
    try:
        res = subprocess.run(
            ["git", *arguments],
            cwd=root,
            capture_output=True,
            check=False,
            timeout=10,
            env={**os.environ, **_GIT_ENV_OVERRIDES},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise StorageError(
            "Could not collect Git scope changes", code="SCOPE_GIT_UNAVAILABLE"
        ) from error
    if res.returncode != 0:
        raise StorageError("Could not collect Git scope changes", code="SCOPE_GIT_UNAVAILABLE")
    return res.stdout


def _norm_git_path(raw: str) -> str:
    if not raw or "\\" in raw:
        raise StorageError("Git scope output is invalid", code="SCOPE_GIT_OUTPUT_INVALID")
    try:
        return normalize_repository_path(raw)
    except ContractError as error:
        raise StorageError(
            "Git scope output is invalid", code="SCOPE_GIT_OUTPUT_INVALID"
        ) from error


def _parse_nul_entries(output: bytes, *, is_status: bool) -> set[str]:
    if not output:
        return set()
    if not output.endswith(b"\x00"):
        raise StorageError("Git scope output is invalid", code="SCOPE_GIT_OUTPUT_INVALID")
    try:
        recs = output[:-1].decode("utf-8").split("\0")
    except UnicodeDecodeError as error:
        raise StorageError(
            "Git scope output is invalid", code="SCOPE_GIT_OUTPUT_INVALID"
        ) from error
    paths: set[str] = set()
    i = 0
    while i < len(recs):
        rec = recs[i]
        i += 1
        if not rec:
            raise StorageError("Git scope output is invalid", code="SCOPE_GIT_OUTPUT_INVALID")
        if is_status:
            if len(rec) < 4 or rec[2] != " ":
                raise StorageError("Git scope output is invalid", code="SCOPE_GIT_OUTPUT_INVALID")
            has_second = "R" in rec[:2] or "C" in rec[:2]
            paths.add(_norm_git_path(rec[3:]))
        else:
            if rec[0] not in "ACDMRTUXB" or i >= len(recs) or not recs[i]:
                raise StorageError("Git scope output is invalid", code="SCOPE_GIT_OUTPUT_INVALID")
            has_second = rec[0] in {"R", "C"}
            paths.add(_norm_git_path(recs[i]))
            i += 1
        if has_second:
            if i >= len(recs) or not recs[i]:
                raise StorageError("Git scope output is invalid", code="SCOPE_GIT_OUTPUT_INVALID")
            paths.add(_norm_git_path(recs[i]))
            i += 1
    return paths


def _status_paths(output: bytes) -> set[str]:
    return _parse_nul_entries(output, is_status=True)


def changed_task_paths(repository_root: Path) -> set[str]:
    """Read changed task paths in the worktree and on the current branch."""
    task_dir = ".ai/tasks"
    paths = _status_paths(
        _run_git(
            repository_root,
            (
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--ignore-submodules=none",
                "--",
                task_dir,
            ),
        )
    )
    main_refs = ("refs/remotes/origin/main", "refs/heads/main")
    found = _run_git(
        repository_root, ("for-each-ref", "--format=%(refname)", *main_refs)
    ).splitlines()
    for ref in main_refs:
        if ref.encode("ascii") in found:
            paths.update(
                _parse_nul_entries(
                    _run_git(
                        repository_root,
                        (
                            "diff",
                            "--name-status",
                            "-z",
                            "--ignore-submodules=none",
                            f"{ref}...HEAD",
                            "--",
                            task_dir,
                        ),
                    ),
                    is_status=False,
                )
            )
            break
    return paths


def collect_changed_paths(
    repository_root: Path,
    *,
    base_commit: str,
    subject_commit: str,
    head_commit: str | None = None,
    worktree_paths: Sequence[str] | None = None,
) -> ChangedPaths:
    """Collect committed, attestation, tracked, untracked, deleted, and renamed paths."""
    chg = collect_verification_changed_paths(
        repository_root,
        base_commit=base_commit,
        subject_commit=subject_commit,
        head_commit=head_commit,
        worktree_paths=worktree_paths,
    )
    return ChangedPaths(
        tuple(sorted(set(chg.committed) | set(chg.attestation) | set(chg.worktree)))
    )


def _commit_paths(root: Path, start: str, end: str) -> tuple[str, ...]:
    diff_flags = (
        "diff",
        "--name-status",
        "-z",
        "--find-renames",
        "--find-copies",
        "--ignore-submodules=none",
    )
    raw = _run_git(root, (*diff_flags, start, end, "--"))
    return tuple(sorted(_parse_nul_entries(raw, is_status=False)))


_COMMIT_PATHS: ContextVar[Callable[[Path, str, str], tuple[str, ...]]] = ContextVar(
    "commit_paths", default=_commit_paths
)


@contextmanager
def reuse_advisory_commit_paths() -> Iterator[None]:
    """Share only successful base-to-subject and subject-to-HEAD diffs in one advisory."""
    read = lru_cache(maxsize=2)(_commit_paths)
    token = _COMMIT_PATHS.set(read)
    try:
        yield
    finally:
        _COMMIT_PATHS.reset(token)
        read.cache_clear()


def collect_verification_changed_paths(
    repository_root: Path,
    *,
    base_commit: str,
    subject_commit: str,
    head_commit: str | None = None,
    worktree_paths: Sequence[str] | None = None,
) -> VerificationChangedPaths:
    """Collect range, attestation, and worktree paths without collapsing their meanings."""
    _validate_commit_sha(base_commit)
    _validate_commit_sha(subject_commit)
    if head_commit is not None:
        _validate_commit_sha(head_commit)
    root = repository_root.resolve()
    read = _COMMIT_PATHS.get()
    committed = read(root, base_commit, subject_commit)
    attestation: tuple[str, ...] = ()
    if head_commit is not None and head_commit != subject_commit:
        attestation = read(root, subject_commit, head_commit)
    worktree = (
        {normalize_repository_path(i) for i in worktree_paths}
        if worktree_paths is not None
        else _status_paths(
            _run_git(
                root,
                (
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "--untracked-files=all",
                    "--ignore-submodules=none",
                ),
            )
        )
    )
    return VerificationChangedPaths(committed, attestation, tuple(sorted(worktree)))


def assess_governance_only_scope(
    paths: Sequence[str], *, task_id: str, repository_root: Path | None = None
) -> ScopeAssessment:
    """Require every path to be a record owned by the active task, without cache exceptions."""
    return assess_scope(
        paths,
        (f".ai/tasks/{task_id}/**",),
        task_id=task_id,
        repository_root=repository_root,
        cache_patterns=(),
    )


def evaluate_auto_preflight(facts: AutoPreflightFacts) -> AutoPreflightResult:
    """Reject AUTO work unless every routing, spec, scope, permission, and V check passes."""
    failures = [
        code
        for cond, code in (
            (facts.forbidden_actions_present, "AUTO_FORBIDDEN_ACTION"),
            (not facts.scope.passed, "AUTO_SCOPE_EXCEEDED"),
            (
                not facts.unfinished_routes or any(r != "AUTO" for r in facts.unfinished_routes),
                "AUTO_ROUTE_REQUIRED",
            ),
            (not facts.specification_frozen, "AUTO_SPEC_NOT_FROZEN"),
            (facts.required_approvals_present, "AUTO_APPROVAL_REQUIRED"),
            (not facts.verification_complete, "AUTO_VERIFICATION_INCOMPLETE"),
        )
        if cond
    ]
    ordered = tuple(sorted(set(failures), key=lambda c: (_PREFLIGHT_PRIORITY[c], c)))
    return AutoPreflightResult(passed=not ordered, failure_codes=ordered)
