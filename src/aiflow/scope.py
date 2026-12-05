"""Read-only scope guards and AUTO preflight facts."""

from __future__ import annotations

import fnmatch
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Sequence

from aiflow.errors import ContractError, StorageError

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


def resolve_repository_path(repository_root: Path, path: str) -> Path:
    """Resolve a relative path and reject a symlink that escapes the repository."""
    norm, root = normalize_repository_path(path), repository_root.resolve()
    cand = (root / norm).resolve()
    try:
        cand.relative_to(root)
    except ValueError as error:
        raise ContractError(
            "Repository path escapes through a symlink", code="SCOPE_PATH_ESCAPE"
        ) from error
    return cand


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
    norm_pats = tuple(normalize_repository_path(p) for p in allowed_scope)
    if not norm_pats:
        raise ContractError("Allowed scope is required", code="SCOPE_ALLOWED_EMPTY")
    norm_caches = tuple(normalize_repository_path(p) for p in cache_patterns)
    for raw in paths:
        try:
            path = normalize_repository_path(raw)
            if repository_root is not None:
                c = repository_root / path
                if c.exists() or c.is_symlink():
                    resolve_repository_path(repository_root, path)
        except ContractError:
            oos.add(str(raw).replace("\\", "/"))
            continue
        if any(matches_scope(path, p) for p in norm_caches):
            ignored.add(path)
        elif is_task_governance_path(path, task_id) or any(
            matches_scope(path, p) for p in norm_pats
        ):
            allowed.add(path)
        else:
            oos.add(path)
    return ScopeAssessment(tuple(sorted(allowed)), tuple(sorted(oos)), tuple(sorted(ignored)))


def assess_auto_scope(
    paths: Sequence[str],
    task_scope: Sequence[str],
    unit_scopes: Sequence[Sequence[str]],
    *,
    task_id: str,
    repository_root: Path | None = None,
) -> ScopeAssessment:
    """Require every business path to match task scope and at least one AUTO unit scope."""
    task = assess_scope(paths, task_scope, task_id=task_id, repository_root=repository_root)
    unit = assess_scope(
        paths,
        tuple(p for ps in unit_scopes for p in ps),
        task_id=task_id,
        repository_root=repository_root,
    )
    return ScopeAssessment(
        allowed=tuple(sorted(set(task.allowed) & set(unit.allowed))),
        out_of_scope=tuple(sorted(set(task.out_of_scope) | set(unit.out_of_scope))),
        ignored=tuple(sorted(set(task.ignored) | set(unit.ignored))),
    )


def _run_git(root: Path, arguments: Sequence[str]) -> bytes:
    try:
        res = subprocess.run(
            ["git", *arguments],
            cwd=root,
            capture_output=True,
            check=False,
            timeout=10,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise StorageError(
            "Could not collect Git scope changes", code="SCOPE_GIT_UNAVAILABLE"
        ) from error
    if res.returncode != 0:
        raise StorageError("Could not collect Git scope changes", code="SCOPE_GIT_UNAVAILABLE")
    return res.stdout


def _parse_nul_entries(output: bytes, *, is_status: bool) -> set[str]:
    try:
        recs = output.decode("utf-8").split("\0")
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
            continue
        if is_status:
            if len(rec) < 4 or rec[2] != " ":
                raise StorageError("Git scope output is invalid", code="SCOPE_GIT_OUTPUT_INVALID")
            has_second = "R" in rec[:2] or "C" in rec[:2]
            paths.add(normalize_repository_path(rec[3:]))
        else:
            if rec[0] not in "ACDMRTUXB" or i >= len(recs) or not recs[i]:
                raise StorageError("Git scope output is invalid", code="SCOPE_GIT_OUTPUT_INVALID")
            has_second = rec[0] in {"R", "C"}
            paths.add(normalize_repository_path(recs[i]))
            i += 1
        if has_second:
            if i >= len(recs) or not recs[i]:
                raise StorageError("Git scope output is invalid", code="SCOPE_GIT_OUTPUT_INVALID")
            paths.add(normalize_repository_path(recs[i]))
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
            ("status", "--porcelain=v1", "-z", "--untracked-files=all", "--", task_dir),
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
                        ("diff", "--name-status", "-z", f"{ref}...HEAD", "--", task_dir),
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


def collect_verification_changed_paths(
    repository_root: Path,
    *,
    base_commit: str,
    subject_commit: str,
    head_commit: str | None = None,
    worktree_paths: Sequence[str] | None = None,
) -> VerificationChangedPaths:
    """Collect range, attestation, and worktree paths without collapsing their meanings."""
    root = repository_root.resolve()
    diff_flags = ("diff", "--name-status", "-z", "--find-renames", "--find-copies")
    committed = _parse_nul_entries(
        _run_git(root, (*diff_flags, base_commit, subject_commit)), is_status=False
    )
    attestation: set[str] = set()
    if head_commit is not None and head_commit != subject_commit:
        attestation = _parse_nul_entries(
            _run_git(root, (*diff_flags, subject_commit, head_commit)), is_status=False
        )
    worktree = (
        {normalize_repository_path(i) for i in worktree_paths}
        if worktree_paths is not None
        else _status_paths(
            _run_git(root, ("status", "--porcelain=v1", "-z", "--untracked-files=all"))
        )
    )
    return VerificationChangedPaths(
        tuple(sorted(committed)), tuple(sorted(attestation)), tuple(sorted(worktree))
    )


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
