"""One-step repository initialization, safe upgrade, and staged uninstall orchestration.

This module composes the reviewed, non-overwriting initialization primitives
without modifying .ai/init-state.json contracts or relaxing link/overwrite guards.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from uuid import UUID

from aiflow.coverage_check import validate_source_domain
from aiflow.errors import AiflowError
from aiflow.initialization import (
    COMPLETE,
    DIRECTORIES,
    IDENTITY,
    MANAGED_AI_FILES,
    MAX_JSON_BYTES,
    NODE_PROFILES,
    PENDING,
    PROFILE,
    REVIEW,
    RUNTIME_DIRECTORIES,
    STATE,
    apply_initialization,
    build_initialization_payloads,
    load_initialization_materials,
    preview_initialization,
    read_bounded_file,
    read_initialization_json,
    render_python_policy,
    validate_plain_path,
)
from aiflow.initialization_git import resolve_initialization_root
from aiflow.policy import POLICY_FILES
from aiflow.resource_bundle import MAX_BUNDLE_BYTES, MAX_RESOURCE_BYTES, RESOURCE_KINDS
from aiflow.verification import validate_coverage_target

DEFAULT_INSTALL_REVIEWER = "self-install"
DEFAULT_UPGRADE_REVIEWER = "self-upgrade"
AGENTS_FILENAME = "AGENTS.md"
AGENTS_BEGIN_PREFIX = "<!-- BEGIN AIFLOW:MANAGED-RULES "
AGENTS_BEGIN_PATTERN = re.compile(r"^<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=([0-9a-f]{64}) -->$")
AGENTS_END_MARKER = "<!-- END AIFLOW:MANAGED-RULES -->"
CI_WORKFLOW_RELATIVE_PATH = ".github/workflows/ai-flow-python-gate.yml"
CI_HEADER_PREFIX = "# Managed by aiflow init install ("
CI_HEADER_PATTERN = re.compile(
    r"^# Managed by aiflow init install "
    r"\(template: external-python-ci-v1, sha256: ([0-9a-f]{64})\)$"
)
MAX_PURGE_ENTRIES = 50_000
_MANAGED_INIT_MARKERS = frozenset(
    {
        Path(STATE).name.casefold(),
        Path(REVIEW).name.casefold(),
        Path(COMPLETE).name.casefold(),
        Path(PENDING).name.casefold(),
    }
)
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_PACKAGE_NORMALIZE = re.compile(r"[-_.]+")
_IGNORED_SCAN_DIRS = frozenset({"__pycache__", ".git"})

MANAGED_AGENTS_BODY = (
    "## AI Flow Governance\n\n"
    "- Inspect active governance tasks with `python -m aiflow list` and "
    "`python -m aiflow status <TASK-ID>` before changing governed files.\n"
    "- Keep edits scoped to the declared task specification, reuse existing "
    "code paths, and verify with `python -m aiflow verify <TASK-ID>` and "
    "`python -m aiflow gate <TASK-ID>`.\n"
    "- Never copy another repository's `.ai/repository-id`, task history, or "
    "maintenance flags; preserve existing task records and failure evidence.\n"
    "- Treat `aiflow` approvals, Gate outputs, and local hooks as governance "
    "records, not automatic authorization for push, merge, deploy, delete, "
    "credential export, or paid external actions.\n"
)

EXTERNAL_PYTHON_CI_BODY = """name: ai-flow-python-gate

on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]

permissions:
  contents: read

jobs:
  ai-flow-gate:
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
          ref: ${{ github.event.pull_request.head.sha }}

      - uses: actions/setup-python@v7
        with:
          python-version: "3.11"

      - name: Install target repository and aiflow dependencies
        run: |
          python -m pip install --upgrade pip
          python -m pip install -e ".[dev]"
          python -m pip install "${AIFLOW_WHEEL_PATH:-aiflow}"

      - name: Resolve task and attach PR head branch
        id: task
        env:
          AI_FLOW_TASK_ID: ${{ vars.AI_FLOW_TASK_ID }}
          BASE_SHA: ${{ github.event.pull_request.base.sha }}
          HEAD_SHA: ${{ github.event.pull_request.head.sha }}
          PR_HEAD_REF: ${{ github.head_ref }}
        shell: bash
        run: |
          set -euo pipefail
          test -n "$PR_HEAD_REF"
          git check-ref-format --branch "$PR_HEAD_REF"
          test "$(git rev-parse HEAD)" = "$HEAD_SHA"
          git switch --force-create "$PR_HEAD_REF" "$HEAD_SHA"
          test "$(git symbolic-ref --quiet --short HEAD)" = "$PR_HEAD_REF"
          test "$(git rev-parse HEAD)" = "$HEAD_SHA"
          task_id="$AI_FLOW_TASK_ID"
          if [ -z "$task_id" ]; then
            task_id=$(git diff --name-only "$BASE_SHA...$HEAD_SHA" -- .ai/tasks/ \\
              | awk -F/ 'NF>=3 && $3 ~ /^TASK-/ {print $3}' | sort -u)
          fi
          test "$(printf '%s\\n' "$task_id" | grep -c '^TASK-')" -eq 1
          task_state=$(python -m aiflow status "$task_id" --format json \\
            | python -c 'import json, sys; print(json.load(sys.stdin)["current_state"])')
          echo "task_id=$task_id" >> "$GITHUB_OUTPUT"
          echo "task_state=$task_state" >> "$GITHUB_OUTPUT"

      - name: Validate task artifacts
        env:
          TASK_ID: ${{ steps.task.outputs.task_id }}
        run: python -m aiflow validate "$TASK_ID"

      - name: Verify post-merge task closeout
        if: steps.task.outputs.task_state == 'MERGED'
        env:
          BASE_SHA: ${{ github.event.pull_request.base.sha }}
          HEAD_SHA: ${{ github.event.pull_request.head.sha }}
          TASK_ID: ${{ steps.task.outputs.task_id }}
        run: python -m aiflow.closeout_check --base "$BASE_SHA" --head "$HEAD_SHA" --task "$TASK_ID"

      - name: Run portable CI verification
        if: steps.task.outputs.task_state != 'MERGED'
        env:
          TASK_ID: ${{ steps.task.outputs.task_id }}
          TMPDIR: ${{ runner.temp }}
        run: |
          mkdir -p "$RUNNER_TEMP/aiflow"
          python -m aiflow verify "$TASK_ID" \\
            --ci \\
            --ci-run-dir "$RUNNER_TEMP/aiflow" \\
            --output "$RUNNER_TEMP/aiflow/evidence.json"

      - name: Evaluate AI Flow merge gate
        if: steps.task.outputs.task_state != 'MERGED'
        env:
          TASK_ID: ${{ steps.task.outputs.task_id }}
        run: |
          python -m aiflow gate "$TASK_ID" \\
            --evidence "$RUNNER_TEMP/aiflow/evidence.json" \\
            --format json
"""


def _error(
    reason: str,
    detail: str,
    *,
    details: Mapping[str, Any] | None = None,
) -> AiflowError:
    return AiflowError(
        f"Initialization rejected: {reason}: {detail}",
        code="INITIALIZATION_" + reason,
        details=details,
    )


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False
    ).encode("utf-8")


def _validate_reviewer(reviewer: str) -> str:
    if (
        not isinstance(reviewer, str)
        or not reviewer.strip()
        or len(reviewer.encode("utf-8")) > 128
        or any(ord(ch) < 32 for ch in reviewer)
        or any(ch in reviewer for ch in "\\:")
    ):
        raise _error(
            "POLICY_REVIEW_INVALID",
            "reviewer label must be non-empty, <= 128 UTF-8 bytes, "
            "and contain no control characters, '\\', or ':'",
            details={"reason": "invalid_reviewer"},
        )
    return reviewer


def _scandir_names(directory: Path, limit: int = 10_000) -> list[Path]:
    result: list[Path] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if len(result) >= limit:
                    raise _error(
                        "INVENTORY_TOO_LARGE",
                        f"directory scan exceeded {limit} entries",
                        details={"limit": limit},
                    )
                result.append(Path(entry.path))
    except OSError as error:
        raise _error("INVENTORY_UNAVAILABLE", "unable to list directory entries") from error
    return result


def _find_case_entry(parent: Path, exact_name: str) -> Path | None:
    matches = [
        entry for entry in _scandir_names(parent) if entry.name.casefold() == exact_name.casefold()
    ]
    if not matches:
        return None
    if len(matches) != 1 or matches[0].name != exact_name:
        raise _error(
            "INSTALLATION_CASE_CONFLICT",
            f"case-conflicting entry found for '{exact_name}'",
            details={"expected": exact_name, "found": sorted(entry.name for entry in matches)},
        )
    return matches[0]


def _check_scan_limit(count: int, label: str, limit: int | None = None) -> None:
    effective_limit = MAX_PURGE_ENTRIES if limit is None else limit
    if count > effective_limit:
        raise _error(
            "INVENTORY_TOO_LARGE",
            f"{label} exceeded {effective_limit} entries",
            details={"limit": effective_limit},
        )


def _directory_has_python_files(directory: Path) -> bool:
    validate_plain_path(directory, directory=True)
    stack = [directory]
    scanned = 0
    while stack:
        current = stack.pop()
        for entry in _scandir_names(current):
            scanned += 1
            _check_scan_limit(scanned, "source directory scan")
            info = validate_plain_path(entry)
            if stat.S_ISDIR(info.st_mode):
                if (
                    entry.name in _IGNORED_SCAN_DIRS
                    or entry.name.startswith(".")
                    or entry.name.endswith(".egg-info")
                ):
                    continue
                stack.append(entry)
            elif entry.suffix == ".py":
                return True
    return False


def _existing_python_dir_with_identity(
    root: Path, relative: str
) -> tuple[str, tuple[int, int]] | None:
    try:
        validated = validate_source_domain(relative)
    except ValueError:
        return None
    current = root
    actual_parts: list[str] = []
    for part in validated.split("/"):
        validate_plain_path(current, directory=True)
        entries = _scandir_names(current)
        exact = [entry for entry in entries if entry.name == part]
        if exact:
            matched = exact[0]
        else:
            folded = [entry for entry in entries if entry.name.casefold() == part.casefold()]
            if len(folded) != 1:
                return None
            matched = folded[0]
        current = matched
        actual_parts.append(matched.name)
    info = validate_plain_path(current)
    if not stat.S_ISDIR(info.st_mode):
        return None
    if not _directory_has_python_files(current):
        return None
    return "/".join(actual_parts), (info.st_dev, info.st_ino)


def _existing_python_dir(root: Path, relative: str) -> str | None:
    found = _existing_python_dir_with_identity(root, relative)
    return None if found is None else found[0]


def _resolve_item_to_source_dir(root: Path, item: str) -> str | None:
    cleaned = item.strip()
    if "/" in cleaned or "\\" in cleaned:
        return _existing_python_dir(root, cleaned)
    normalized = _PACKAGE_NORMALIZE.sub("_", cleaned).lower()
    if not normalized:
        return None
    probe_paths = [f"src/{normalized}", f"lib/{normalized}", normalized]
    if cleaned and cleaned != normalized:
        probe_paths.append(cleaned)
    candidates: list[str] = []
    seen_identities: set[tuple[int, int]] = set()
    for rel in probe_paths:
        found = _existing_python_dir_with_identity(root, rel)
        if found is None:
            continue
        actual_rel, identity = found
        if identity not in seen_identities:
            seen_identities.add(identity)
            candidates.append(actual_rel)
    if len(candidates) > 1:
        raise _error(
            "PYTHON_LAYOUT_AMBIGUOUS",
            f"multiple source directories match '{item}': {', '.join(candidates)}; "
            "pass explicit --cov-target and --source",
            details={"item": item, "candidates": candidates},
        )
    return candidates[0] if candidates else None


def _finalize_detected_layout(
    cov_target: str, sources: list[str], detection_source: str
) -> dict[str, Any]:
    try:
        validated_cov = validate_coverage_target(cov_target)
        validated_sources = [validate_source_domain(src) for src in sources]
    except ValueError as error:
        raise _error(
            "PYTHON_LAYOUT_AMBIGUOUS",
            f"detected Python layout ({cov_target!r} / {sources!r}) is not a valid "
            "portable coverage target; pass explicit --cov-target and --source",
            details={"cov_target": cov_target, "sources": sources},
        ) from error
    return {
        "cov_target": validated_cov,
        "sources": validated_sources,
        "detection_source": detection_source,
    }


def _read_pyproject(root: Path) -> dict[str, Any]:
    path = root / "pyproject.toml"
    try:
        raw = read_bounded_file(path, MAX_JSON_BYTES)
        parsed = tomllib.loads(raw.decode("utf-8"))
    except AiflowError as error:
        if error.code != "INITIALIZATION_PATH_UNAVAILABLE":
            raise
        raise _error(
            "TARGET_PROFILE_UNSUPPORTED",
            "native-python-v1 requires a root pyproject.toml with [project].name",
            details={"reason": "pyproject_missing"},
        ) from error
    except (ValueError, UnicodeError) as error:
        raise _error(
            "TARGET_PROFILE_UNSUPPORTED",
            "root pyproject.toml is not valid UTF-8 TOML",
            details={"reason": "pyproject_invalid"},
        ) from error
    if not isinstance(parsed, dict):
        raise _error(
            "TARGET_PROFILE_UNSUPPORTED",
            "root pyproject.toml must parse to a TOML table",
            details={"reason": "pyproject_invalid"},
        )
    return parsed


def _validate_explicit_sources(root: Path, sources: Sequence[str]) -> list[str]:
    unique: list[str] = []
    for source in sources:
        try:
            validated = validate_source_domain(source)
        except ValueError as error:
            raise _error(
                "PYTHON_SOURCE_INVALID",
                f"invalid --source '{source}': {error}",
                details={"source": source},
            ) from error
        if validated not in unique:
            unique.append(validated)
    for rel in unique:
        if _existing_python_dir(root, rel) is None:
            raise _error(
                "PYTHON_SOURCE_INVALID",
                f"--source '{rel}' does not exist as a plain directory containing .py files",
                details={"source": rel},
            )
    return unique


def detect_python_layout(
    root: Path,
    *,
    cov_target: str | None = None,
    sources: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Resolve Python coverage target and source directories for an external repository."""
    validate_plain_path(root, directory=True)
    explicit_sources = list(sources) if sources else []

    if cov_target is not None:
        try:
            validated_cov = validate_coverage_target(cov_target)
        except ValueError as error:
            raise _error(
                "PYTHON_COV_TARGET_INVALID",
                f"invalid --cov-target '{cov_target}': {error}",
                details={"cov_target": cov_target},
            ) from error
    else:
        validated_cov = None

    if validated_cov is not None and explicit_sources:
        resolved_sources = _validate_explicit_sources(root, explicit_sources)
        return {
            "cov_target": validated_cov,
            "sources": resolved_sources,
            "detection_source": "explicit",
        }

    if explicit_sources:
        resolved_sources = _validate_explicit_sources(root, explicit_sources)
        if len(resolved_sources) != 1:
            raise _error(
                "PYTHON_LAYOUT_AMBIGUOUS",
                f"multiple --source directories ({', '.join(resolved_sources)}) "
                "require an explicit --cov-target",
                details={"sources": resolved_sources},
            )
        try:
            inferred_cov = validate_coverage_target(resolved_sources[0])
        except ValueError as error:
            raise _error(
                "PYTHON_LAYOUT_AMBIGUOUS",
                f"cannot derive --cov-target from --source '{resolved_sources[0]}'; "
                "pass --cov-target explicitly",
                details={"sources": resolved_sources},
            ) from error
        return {
            "cov_target": inferred_cov,
            "sources": resolved_sources,
            "detection_source": "explicit_sources",
        }

    if validated_cov is not None:
        mapped = _resolve_item_to_source_dir(root, validated_cov)
        if mapped is None:
            raise _error(
                "PYTHON_LAYOUT_AMBIGUOUS",
                f"cannot resolve --cov-target '{validated_cov}' to a source directory "
                "containing .py files; pass --source explicitly",
                details={"cov_target": validated_cov},
            )
        return {
            "cov_target": validated_cov,
            "sources": [mapped],
            "detection_source": "explicit_cov_target",
        }

    pyproject = _read_pyproject(root)

    project_table = pyproject.get("project")
    if project_table is not None and not isinstance(project_table, Mapping):
        raise _error(
            "TARGET_PROFILE_UNSUPPORTED",
            "root pyproject.toml [project] entry must be a TOML table",
            details={"reason": "pyproject_invalid"},
        )

    coverage_sources: object = None
    tool_table = pyproject.get("tool")
    if isinstance(tool_table, Mapping):
        coverage_table = tool_table.get("coverage")
        if isinstance(coverage_table, Mapping):
            run_table = coverage_table.get("run")
            if isinstance(run_table, Mapping):
                coverage_sources = run_table.get("source")

    if isinstance(coverage_sources, list) and coverage_sources:
        if not all(isinstance(item, str) and item.strip() for item in coverage_sources):
            raise _error(
                "PYTHON_LAYOUT_AMBIGUOUS",
                "[tool.coverage.run].source contains non-string or empty entries; "
                "pass --cov-target and --source explicitly",
                details={"reason": "coverage_config_invalid"},
            )
        mapped_dirs: list[str] = []
        for entry in coverage_sources:
            resolved = _resolve_item_to_source_dir(root, entry)
            if resolved is None:
                raise _error(
                    "PYTHON_LAYOUT_AMBIGUOUS",
                    f"[tool.coverage.run].source entry '{entry}' could not be mapped "
                    "to a directory with .py files; pass --cov-target and --source explicitly",
                    details={"entry": entry},
                )
            if resolved not in mapped_dirs:
                mapped_dirs.append(resolved)
        if len(coverage_sources) > 1 or len(mapped_dirs) > 1:
            raise _error(
                "PYTHON_LAYOUT_AMBIGUOUS",
                f"[tool.coverage.run].source defines multiple targets "
                f"({', '.join(mapped_dirs)}); pass explicit --cov-target and --source",
                details={"candidates": mapped_dirs},
            )
        raw_entry = coverage_sources[0].strip()
        try:
            cov_candidate = validate_coverage_target(raw_entry)
        except ValueError:
            cov_candidate = mapped_dirs[0]
        return _finalize_detected_layout(cov_candidate, mapped_dirs, "coverage_config")

    project_name = project_table.get("name") if isinstance(project_table, Mapping) else None
    if isinstance(project_name, str) and project_name.strip():
        by_name = _resolve_item_to_source_dir(root, project_name)
        if by_name is not None:
            return _finalize_detected_layout(by_name, [by_name], "project_name")

    src_dir = root / "src"
    candidates: list[str] = []
    if os.path.lexists(src_dir):
        info = validate_plain_path(src_dir)
        if stat.S_ISDIR(info.st_mode):
            for entry in sorted(_scandir_names(src_dir), key=lambda p: p.name):
                if (
                    entry.name in _IGNORED_SCAN_DIRS
                    or entry.name.startswith(".")
                    or entry.name.endswith(".egg-info")
                ):
                    continue
                entry_info = validate_plain_path(entry)
                if stat.S_ISDIR(entry_info.st_mode) and _directory_has_python_files(entry):
                    candidates.append(f"src/{entry.name}")
    if len(candidates) == 1:
        return _finalize_detected_layout(candidates[0], candidates, "src_single_package")

    raise _error(
        "PYTHON_LAYOUT_AMBIGUOUS",
        "could not uniquely detect Python package layout"
        + (f" (candidates: {', '.join(candidates)})" if candidates else "")
        + "; pass --cov-target and --source explicitly",
        details={"candidates": candidates},
    )


def render_managed_agents_block() -> str:
    """Return the canonical managed AGENTS.md block with embedded content SHA-256."""
    digest = _sha256(MANAGED_AGENTS_BODY.encode("utf-8"))
    return (
        f"<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256={digest} -->\n"
        f"{MANAGED_AGENTS_BODY}"
        f"{AGENTS_END_MARKER}\n"
    )


def render_managed_ci_workflow() -> bytes:
    """Return the canonical external Python CI workflow with embedded content SHA-256."""
    body_bytes = EXTERNAL_PYTHON_CI_BODY.encode("utf-8")
    digest = _sha256(body_bytes)
    header = (
        f"# Managed by aiflow init install (template: external-python-ci-v1, sha256: {digest})\n"
    ).encode("utf-8")
    return header + body_bytes


def _inspect_agents_file(root: Path) -> dict[str, Any]:
    existing = _find_case_entry(root, AGENTS_FILENAME)
    if existing is None:
        return {"status": "absent", "path": AGENTS_FILENAME}
    validate_plain_path(existing, directory=False)
    raw = read_bounded_file(existing, MAX_JSON_BYTES)
    try:
        text = raw.decode("utf-8")
    except UnicodeError as error:
        raise _error(
            "MANAGED_FILE_INVALID",
            "AGENTS.md is not valid UTF-8",
            details={"path": AGENTS_FILENAME},
        ) from error
    newline = "\r\n" if "\r\n" in text else "\n"
    normalized = text.replace("\r\n", "\n")
    lines = normalized.split("\n")
    had_trailing_newline = normalized.endswith("\n")
    if had_trailing_newline:
        lines = lines[:-1]

    begins = [i for i, line in enumerate(lines) if line.startswith(AGENTS_BEGIN_PREFIX)]
    ends = [i for i, line in enumerate(lines) if line == AGENTS_END_MARKER]
    if not begins and not ends:
        return {
            "status": "unmanaged",
            "path": AGENTS_FILENAME,
            "raw": raw,
            "text": text,
            "newline": newline,
        }
    if len(begins) != 1 or len(ends) != 1 or begins[0] >= ends[0]:
        return {"status": "corrupted", "path": AGENTS_FILENAME}
    begin_idx, end_idx = begins[0], ends[0]
    match = AGENTS_BEGIN_PATTERN.fullmatch(lines[begin_idx])
    if match is None:
        return {"status": "corrupted", "path": AGENTS_FILENAME}
    expected_sha = match.group(1)
    body_lines = lines[begin_idx + 1 : end_idx]
    body_text = ("\n".join(body_lines) + "\n") if body_lines else ""
    actual_sha = _sha256(body_text.encode("utf-8"))
    status = "unmodified" if actual_sha == expected_sha else "modified"

    before = lines[:begin_idx]
    after = lines[end_idx + 1 :]
    while before and before[-1] == "" and not after:
        before.pop()
    while after and after[0] == "" and not before:
        after.pop(0)
    if before and after and before[-1] == "" and after[0] == "":
        after.pop(0)
    remaining_lines = [*before, *after]
    if not any(line.strip() for line in remaining_lines):
        remaining_bytes: bytes | None = None
    else:
        joined = newline.join(remaining_lines)
        if had_trailing_newline:
            joined += newline
        remaining_bytes = joined.encode("utf-8")

    new_block_lines = render_managed_agents_block().rstrip("\n").split("\n")
    upgraded_joined = newline.join([*lines[:begin_idx], *new_block_lines, *lines[end_idx + 1 :]])
    if had_trailing_newline:
        upgraded_joined += newline

    return {
        "status": status,
        "path": AGENTS_FILENAME,
        "raw": raw,
        "remaining_bytes": remaining_bytes,
        "upgraded_bytes": upgraded_joined.encode("utf-8"),
    }


def _inspect_ci_file(root: Path) -> dict[str, Any]:
    github_dir = _find_case_entry(root, ".github")
    if github_dir is None:
        return {"status": "absent", "path": CI_WORKFLOW_RELATIVE_PATH}
    validate_plain_path(github_dir, directory=True)
    workflows_dir = _find_case_entry(github_dir, "workflows")
    if workflows_dir is None:
        return {"status": "absent", "path": CI_WORKFLOW_RELATIVE_PATH}
    validate_plain_path(workflows_dir, directory=True)
    workflow_file = _find_case_entry(workflows_dir, "ai-flow-python-gate.yml")
    if workflow_file is None:
        return {"status": "absent", "path": CI_WORKFLOW_RELATIVE_PATH}
    validate_plain_path(workflow_file, directory=False)
    raw = read_bounded_file(workflow_file, MAX_JSON_BYTES)
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        return {"status": "unmanaged", "path": CI_WORKFLOW_RELATIVE_PATH}
    normalized = text.replace("\r\n", "\n")
    first_line, sep, body = normalized.partition("\n")
    if not first_line.startswith(CI_HEADER_PREFIX):
        return {"status": "unmanaged", "path": CI_WORKFLOW_RELATIVE_PATH}
    match = CI_HEADER_PATTERN.fullmatch(first_line)
    if match is None or not sep:
        return {"status": "corrupted", "path": CI_WORKFLOW_RELATIVE_PATH}
    expected_sha = match.group(1)
    actual_sha = _sha256(body.encode("utf-8"))
    return {
        "status": "unmodified" if actual_sha == expected_sha else "modified",
        "path": CI_WORKFLOW_RELATIVE_PATH,
        "raw": raw,
        "normalized_bytes": normalized.encode("utf-8"),
    }


def _write_new_exclusive(path: Path, data: bytes) -> None:
    validate_plain_path(path.parent, directory=True)
    try:
        with open(path, "xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as error:
        raise _error(
            "MANAGED_FILE_CONFLICT",
            f"refusing to overwrite existing file '{path.name}'",
            details={"path": path.name},
        ) from error
    except OSError as error:
        raise _error("WRITE_FAILED", f"failed to write '{path.name}'") from error


def _atomic_replace_file(path: Path, data: bytes) -> None:
    validate_plain_path(path, directory=False)
    fd, tmp_name = tempfile.mkstemp(prefix=".aiflow-tmp-", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        validate_plain_path(path, directory=False)
        os.replace(tmp_path, path)
    except Exception as error:
        if os.path.lexists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        if isinstance(error, AiflowError):
            raise
        raise _error("WRITE_FAILED", f"failed to update '{path.name}'") from error


def _stage_python_policy(
    stack: ExitStack,
    root: Path,
    *,
    bundle_root: Path | None,
    cov_target: str | None,
    sources: Sequence[str] | None,
) -> tuple[dict[str, Any], Path]:
    python_layout = detect_python_layout(root, cov_target=cov_target, sources=sources)
    temp_root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="aiflow-init-")))
    if temp_root.resolve().is_relative_to(root.resolve()):
        raise _error(
            "TEMP_DIR_INSIDE_TARGET",
            "temporary policy staging directory resolved inside the target "
            "repository; set TMPDIR outside the repository",
            details={"reason": "temp_dir_inside_target"},
        )
    rendered_dir = temp_root / "policy"
    render_python_policy(
        rendered_dir,
        cov_target=python_layout["cov_target"],
        sources=python_layout["sources"],
        bundle_root=bundle_root,
    )
    return python_layout, rendered_dir


def _apply_managed_agents(root: Path, precheck: Mapping[str, Any]) -> dict[str, str]:
    block = render_managed_agents_block()
    target_path = root / AGENTS_FILENAME
    if precheck["status"] == "absent":
        _write_new_exclusive(target_path, block.encode("utf-8"))
        return {"path": AGENTS_FILENAME, "action": "created"}
    if read_bounded_file(target_path, MAX_JSON_BYTES) != precheck["raw"]:
        raise _error(
            "READ_CHANGED",
            "AGENTS.md changed during initialization; refusing to overwrite concurrent edits",
            details={"path": AGENTS_FILENAME},
        )
    newline: str = precheck["newline"]
    current_text: str = precheck["text"]
    block_native = block.replace("\n", newline)
    if not current_text:
        updated = block_native
    elif current_text.endswith(newline + newline):
        updated = current_text + block_native
    elif current_text.endswith(newline):
        updated = current_text + newline + block_native
    else:
        updated = current_text + newline + newline + block_native
    _atomic_replace_file(target_path, updated.encode("utf-8"))
    return {"path": AGENTS_FILENAME, "action": "appended"}


def _apply_managed_ci(root: Path) -> dict[str, str]:
    github_dir = root / ".github"
    if not os.path.lexists(github_dir):
        try:
            os.mkdir(github_dir)
        except OSError as error:
            raise _error("WRITE_FAILED", "failed to create '.github'") from error
    validate_plain_path(github_dir, directory=True)
    workflows_dir = github_dir / "workflows"
    if not os.path.lexists(workflows_dir):
        try:
            os.mkdir(workflows_dir)
        except OSError as error:
            raise _error("WRITE_FAILED", "failed to create '.github/workflows'") from error
    validate_plain_path(workflows_dir, directory=True)
    _write_new_exclusive(workflows_dir / "ai-flow-python-gate.yml", render_managed_ci_workflow())
    return {"path": CI_WORKFLOW_RELATIVE_PATH, "action": "created"}


def install_initialization(
    target: Path,
    *,
    profile: str = PROFILE,
    bundle_root: Path | None = None,
    policy_directory: Path | None = None,
    cov_target: str | None = None,
    sources: Sequence[str] | None = None,
    reviewer: str = DEFAULT_INSTALL_REVIEWER,
    with_agents: bool = False,
    with_ci: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """One-step reviewed installation composing policy rendering, preview, and apply."""
    validated_reviewer = _validate_reviewer(reviewer)
    if profile not in (PROFILE, *NODE_PROFILES):
        supported = ", ".join((PROFILE, *NODE_PROFILES))
        raise _error(
            "PROFILE_UNSUPPORTED",
            f"unsupported profile {profile!r}; expected one of: {supported}",
            details={"supported_profiles": [PROFILE, *NODE_PROFILES]},
        )
    if with_ci and profile != PROFILE:
        raise _error(
            "CI_PROFILE_UNSUPPORTED",
            f"--with-ci is only supported for profile '{PROFILE}' "
            "(Node target CI is not yet accepted)",
            details={"profile": profile},
        )
    has_python_overrides = cov_target is not None or bool(sources)
    if has_python_overrides and (policy_directory is not None or profile != PROFILE):
        raise _error(
            "OPTIONS_CONFLICT",
            "--cov-target and --source cannot be combined with "
            "--policy-candidate-root or non-Python profiles",
            details={"profile": profile},
        )
    if profile in NODE_PROFILES and policy_directory is None:
        raise _error(
            "NODE_POLICY_REQUIRED",
            "Node profiles require explicit --policy-candidate-root "
            "with all 4 matching Policy files",
            details={"profile": profile},
        )

    root = resolve_initialization_root(Path(target))

    # Precheck optional extra files BEFORE touching .ai/ so conflicts never leave partial state.
    managed_extras_plan: list[dict[str, str]] = []
    agents_state: dict[str, Any] | None = None
    if with_agents:
        agents_state = _inspect_agents_file(root)
        if agents_state["status"] not in {"absent", "unmanaged"}:
            raise _error(
                "MANAGED_FILE_CONFLICT",
                "AGENTS.md already contains an AI Flow managed rules block or marker; "
                "remove or uninstall it first",
                details={"path": AGENTS_FILENAME, "status": agents_state["status"]},
            )
        managed_extras_plan.append(
            {
                "path": AGENTS_FILENAME,
                "action": "create" if agents_state["status"] == "absent" else "append",
            }
        )
    if with_ci:
        ci_state = _inspect_ci_file(root)
        if ci_state["status"] != "absent":
            raise _error(
                "MANAGED_FILE_CONFLICT",
                f"{CI_WORKFLOW_RELATIVE_PATH} already exists; "
                "refusing to overwrite existing workflow",
                details={"path": CI_WORKFLOW_RELATIVE_PATH, "status": ci_state["status"]},
            )
        managed_extras_plan.append({"path": CI_WORKFLOW_RELATIVE_PATH, "action": "create"})

    python_layout: dict[str, Any] | None = None
    with ExitStack() as stack:
        effective_policy_dir = policy_directory
        if profile == PROFILE and policy_directory is None:
            python_layout, effective_policy_dir = _stage_python_policy(
                stack,
                root,
                bundle_root=bundle_root,
                cov_target=cov_target,
                sources=sources,
            )

        preview = preview_initialization(
            root,
            bundle_root=bundle_root,
            policy_directory=effective_policy_dir,
            profile=profile,
        )
        review_attestation = {
            "reviewer": validated_reviewer,
            "self_generated": True,
            "independent_approval": False,
        }
        planned_ai_files = [
            entry["path"]
            for entry in preview["objects"]
            if entry["type"] == "file" and entry["path"] != PENDING
        ]
        if dry_run:
            return {
                "schema_version": "1.0",
                "kind": "aiflow-init-install",
                "dry_run": True,
                "phase": "dry_run",
                "repository_id": preview["repository_id"],
                "profile": preview["profile"],
                "policy_version": preview["policy"]["policy_version"],
                "python_layout": python_layout,
                "planned_ai_files": planned_ai_files,
                "managed_extras": managed_extras_plan,
                "review_attestation": review_attestation,
            }

        policy_review = {
            "schema_version": "1.0",
            "kind": "aiflow-policy-review",
            "preview_sha256": preview["preview_sha256"],
            "repository_id": preview["repository_id"],
            "profile": preview["profile"],
            "policy_version": preview["policy"]["policy_version"],
            "policies": [
                {"path": entry["path"], "sha256": entry["sha256"]}
                for entry in preview["policy"]["files"]
            ],
            "reviewer": validated_reviewer,
            "outcome": "APPROVE",
        }
        applied = apply_initialization(
            root,
            preview,
            policy_review,
            bundle_root=bundle_root,
            policy_directory=effective_policy_dir,
        )

    applied_extras: list[dict[str, str]] = []
    if with_agents and agents_state is not None:
        applied_extras.append(_apply_managed_agents(root, agents_state))
    if with_ci:
        applied_extras.append(_apply_managed_ci(root))

    return {
        "schema_version": "1.0",
        "kind": "aiflow-init-install",
        "dry_run": False,
        "phase": applied["phase"],
        "repository_id": applied["repository_id"],
        "profile": applied["profile"],
        "policy_version": preview["policy"]["policy_version"],
        "python_layout": python_layout,
        "installed_ai_files": planned_ai_files,
        "managed_extras": applied_extras,
        "review_attestation": review_attestation,
    }


def _parse_init_state_for_uninstall(root: Path) -> tuple[dict[str, str] | None, str | None]:
    """Return (expected_sha256_map, repository_id) or (None, id_or_none) if missing/corrupt."""
    state_path = root / STATE
    if not os.path.lexists(state_path):
        return None, None
    try:
        raw_state = read_bounded_file(state_path, MAX_JSON_BYTES)
        state = read_initialization_json(state_path)
    except AiflowError as error:
        if error.code in {"INITIALIZATION_PATH_LINK", "INITIALIZATION_PATH_TYPE"}:
            raise
        return None, None

    required_keys = {
        "schema_version",
        "kind",
        "repository_id",
        "profile",
        "preview_sha256",
        "bundle",
        "policy",
        "objects",
        "policy_review_sha256",
    }
    if (
        set(state) != required_keys
        or state["schema_version"] != "1.0"
        or state["kind"] != "aiflow-init-state"
        or not isinstance(state["repository_id"], str)
        or not isinstance(state["policy_review_sha256"], str)
        or _HEX64.fullmatch(state["policy_review_sha256"]) is None
        or not isinstance(state["objects"], list)
    ):
        return None, None
    try:
        parsed_uuid = UUID(state["repository_id"])
    except ValueError:
        return None, None
    if parsed_uuid.version != 4 or str(parsed_uuid) != state["repository_id"]:
        return None, None
    if raw_state != _canonical_json(state):
        return None, state["repository_id"]

    expected_hashes: dict[str, str] = {
        STATE: _sha256(raw_state),
        REVIEW: state["policy_review_sha256"],
    }
    id_sha = _sha256((state["repository_id"] + "\n").encode("utf-8"))
    expected_hashes[IDENTITY] = id_sha
    expected_hashes[PENDING] = id_sha

    resource_hashes: dict[str, str] = {}
    for row in state["objects"]:
        if not isinstance(row, Mapping):
            return None, state["repository_id"]
        rel = row.get("path")
        if not isinstance(rel, str) or rel not in (MANAGED_AI_FILES | set(DIRECTORIES)):
            return None, state["repository_id"]
        if rel.removeprefix(".ai/") in RESOURCE_KINDS:
            sha = row.get("sha256")
            if not isinstance(sha, str) or _HEX64.fullmatch(sha) is None:
                return None, state["repository_id"]
            expected_hashes[rel] = sha
            resource_hashes[rel.removeprefix(".ai/")] = sha

    if set(resource_hashes) != set(RESOURCE_KINDS):
        return None, state["repository_id"]

    expected_complete = _canonical_json(
        {
            "schema_version": "1.0",
            "kind": "aiflow-init-complete",
            "repository_id": state["repository_id"],
            "preview_sha256": state["preview_sha256"],
            "state_sha256": expected_hashes[STATE],
            "policy_review_sha256": expected_hashes[REVIEW],
            "resources_sha256": _sha256(_canonical_json(resource_hashes)),
        }
    )
    expected_hashes[COMPLETE] = _sha256(expected_complete)
    return expected_hashes, state["repository_id"]


def _scan_history_directory(
    root: Path, history_dir: Path, *, counter: list[int]
) -> tuple[list[str], list[str]]:
    """Read-only preflight scan returning bottom-up (files, dirs) inside a history directory."""
    validate_plain_path(history_dir, directory=True)
    files_to_remove: list[str] = []
    dirs_to_remove: list[str] = []
    stack: list[tuple[Path, bool]] = [(history_dir, False)]
    while stack:
        current, visited = stack.pop()
        if visited:
            dirs_to_remove.append(current.relative_to(root).as_posix())
            continue
        counter[0] += 1
        _check_scan_limit(counter[0], "history directory scan")
        stack.append((current, True))
        for entry in sorted(_scandir_names(current, limit=MAX_PURGE_ENTRIES), key=lambda p: p.name):
            info = validate_plain_path(entry)
            if stat.S_ISDIR(info.st_mode):
                stack.append((entry, False))
            else:
                counter[0] += 1
                _check_scan_limit(counter[0], "history directory scan")
                files_to_remove.append(entry.relative_to(root).as_posix())
    return files_to_remove, dirs_to_remove


def _safe_unlink(root: Path, relative: str) -> None:
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise _error("PATH_TYPE", f"refusing to delete path outside repository: '{relative}'")
    validate_plain_path(path, directory=False)
    try:
        os.unlink(path)
    except OSError as error:
        raise _error("DELETE_FAILED", f"failed to remove file '{relative}'") from error


def _safe_rmdir_if_empty(root: Path, relative: str) -> bool:
    path = root / relative
    if not os.path.lexists(path):
        return False
    if not path.resolve().is_relative_to(root.resolve()):
        raise _error("PATH_TYPE", f"refusing to remove directory outside repository: '{relative}'")
    validate_plain_path(path, directory=True)
    try:
        with os.scandir(path) as entries:
            if next(entries, None) is not None:
                return False
        os.rmdir(path)
    except OSError as error:
        raise _error("DELETE_FAILED", f"failed to remove directory '{relative}'") from error
    return True


def _ai_removal_order(files: Sequence[str]) -> list[str]:
    """Delete activation markers first, init-state.json last to keep partial failure retryable."""
    first = [path for path in (IDENTITY, PENDING, COMPLETE) if path in files]
    last = [STATE] if STATE in files else []
    middle = sorted(path for path in files if path not in first and path not in last)
    return [*first, *middle, *last]


def uninstall_initialization(
    target: Path,
    *,
    keep_history: bool = False,
    purge_history: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely uninstall managed AI Flow initialization files with staged history guards."""
    if keep_history and purge_history:
        raise _error(
            "OPTIONS_CONFLICT",
            "--keep-history and --purge-history are mutually exclusive",
            details={"reason": "conflicting_history_flags"},
        )

    root = resolve_initialization_root(Path(target))
    ai_dir = _find_case_entry(root, ".ai")

    managed_files_unmodified: list[str] = []
    managed_files_modified: list[str] = []
    unknown_objects: list[str] = []
    history_directories: list[str] = []
    history_files: list[str] = []
    history_dirs_bottom_up: list[str] = []
    repository_id: str | None = None
    corrupted_init_state = False

    if ai_dir is not None:
        validate_plain_path(ai_dir, directory=True)
        top_entries = _scandir_names(ai_dir, limit=1024)
        if not any(entry.name.casefold() in _MANAGED_INIT_MARKERS for entry in top_entries):
            raise _error(
                "UNMANAGED_INSTALLATION",
                ".ai/ has no aiflow init metadata markers (init-state.json/init-complete.json); "
                "refusing to modify an unmanaged installation",
                details={"path": ".ai", "reason": "unmanaged_ai_directory"},
            )

        expected_hashes, repository_id = _parse_init_state_for_uninstall(root)
        if expected_hashes is None:
            corrupted_init_state = True

        # Full read-only preflight over .ai/ and history trees before any deletion.
        ai_scan_queue: list[Path] = [ai_dir]
        total_ai_scanned = 0
        history_counter = [0]
        while ai_scan_queue:
            current_dir = ai_scan_queue.pop()
            for entry in sorted(_scandir_names(current_dir, limit=1024), key=lambda p: p.name):
                total_ai_scanned += 1
                _check_scan_limit(total_ai_scanned, ".ai/ scan")
                rel = entry.relative_to(root).as_posix()
                info = validate_plain_path(entry)
                if stat.S_ISDIR(info.st_mode):
                    if current_dir == ai_dir and entry.name in RUNTIME_DIRECTORIES:
                        history_directories.append(rel)
                        h_files, h_dirs = _scan_history_directory(
                            root, entry, counter=history_counter
                        )
                        history_files.extend(h_files)
                        history_dirs_bottom_up.extend(h_dirs)
                    elif rel in DIRECTORIES:
                        ai_scan_queue.append(entry)
                    else:
                        unknown_objects.append(rel)
                elif rel in MANAGED_AI_FILES:
                    if expected_hashes is None or rel not in expected_hashes:
                        managed_files_modified.append(rel)
                    else:
                        actual_sha = _sha256(read_bounded_file(entry, 4 * 1024 * 1024))
                        if actual_sha == expected_hashes[rel]:
                            managed_files_unmodified.append(rel)
                        else:
                            managed_files_modified.append(rel)
                else:
                    unknown_objects.append(rel)

    agents_info = _inspect_agents_file(root)
    ci_info = _inspect_ci_file(root)

    agents_managed = agents_info["status"] in {"unmodified", "modified", "corrupted"}
    ci_managed = ci_info["status"] in {"unmodified", "modified", "corrupted"}

    if ai_dir is None and not agents_managed and not ci_managed:
        return {
            "schema_version": "1.0",
            "kind": "aiflow-init-uninstall",
            "status": "absent",
            "dry_run": dry_run,
            "has_history": False,
            "purged_history": False,
            "removed_files": [],
            "updated_files": [],
            "removed_directories": [],
            "preserved": [],
            "blocked_reasons": [],
        }

    blocked_reasons: list[dict[str, Any]] = []
    if agents_info["status"] == "corrupted":
        blocked_reasons.append(
            {
                "code": "agents_markers_corrupted",
                "message": (
                    "AGENTS.md has malformed or mismatched AI Flow markers; resolve manually"
                ),
                "paths": [AGENTS_FILENAME],
            }
        )
    if ci_info["status"] == "corrupted":
        blocked_reasons.append(
            {
                "code": "ci_header_corrupted",
                "message": (
                    f"{CI_WORKFLOW_RELATIVE_PATH} has a corrupted aiflow managed header; "
                    "resolve manually"
                ),
                "paths": [CI_WORKFLOW_RELATIVE_PATH],
            }
        )

    has_history = bool(history_directories)
    if has_history and not keep_history and not purge_history:
        blocked_reasons.append(
            {
                "code": "history_present",
                "message": (
                    "task or mutation history exists; pass --keep-history to preserve history "
                    "or --purge-history to remove it"
                ),
                "paths": sorted(history_directories),
            }
        )

    all_modified = sorted(
        [
            *managed_files_modified,
            *([AGENTS_FILENAME] if agents_info["status"] == "modified" else []),
            *([CI_WORKFLOW_RELATIVE_PATH] if ci_info["status"] == "modified" else []),
        ]
    )
    if (all_modified or corrupted_init_state) and not force:
        blocked_reasons.append(
            {
                "code": "modified_managed_files",
                "message": (
                    "managed initialization files were modified or init-state.json is invalid; "
                    "pass --force to remove them"
                ),
                "paths": all_modified if all_modified else [STATE],
            }
        )

    unknown_sorted = sorted(unknown_objects)
    if unknown_sorted and not force and not keep_history:
        blocked_reasons.append(
            {
                "code": "unknown_ai_objects",
                "message": (
                    "unknown unmanaged entries exist inside .ai/; pass --keep-history or "
                    "--force to preserve them while uninstalling managed files"
                ),
                "paths": unknown_sorted,
            }
        )

    ai_files_to_remove = _ai_removal_order(
        [*managed_files_unmodified, *(managed_files_modified if force else [])]
    )
    extra_files_to_remove: list[str] = []
    files_to_update: list[str] = []
    preserved: list[str] = [*unknown_sorted]

    if has_history and not purge_history:
        preserved.extend(sorted(history_directories))
    if agents_info["status"] == "unmodified" or (agents_info["status"] == "modified" and force):
        if agents_info["remaining_bytes"] is None:
            extra_files_to_remove.append(AGENTS_FILENAME)
        else:
            files_to_update.append(AGENTS_FILENAME)
    elif agents_info["status"] == "unmanaged":
        preserved.append(AGENTS_FILENAME)

    will_remove_ci = ci_info["status"] == "unmodified" or (
        ci_info["status"] == "modified" and force
    )
    if will_remove_ci:
        extra_files_to_remove.append(CI_WORKFLOW_RELATIVE_PATH)
    elif ci_info["status"] == "unmanaged":
        preserved.append(CI_WORKFLOW_RELATIVE_PATH)

    planned_removals = [
        *ai_files_to_remove,
        *(history_files if purge_history else []),
        *extra_files_to_remove,
    ]
    preserved_sorted = sorted(dict.fromkeys(preserved))

    if dry_run:
        return {
            "schema_version": "1.0",
            "kind": "aiflow-init-uninstall",
            "status": "blocked" if blocked_reasons else "ready",
            "dry_run": True,
            "repository_id": repository_id,
            "has_history": has_history,
            "purged_history": purge_history and has_history and not blocked_reasons,
            "would_remove_files": planned_removals,
            "would_update_files": files_to_update,
            "preserved": preserved_sorted,
            "blocked_reasons": blocked_reasons,
        }

    if blocked_reasons:
        summary = "; ".join(item["message"] for item in blocked_reasons)
        raise _error(
            "UNINSTALL_BLOCKED",
            summary,
            details={
                "blocked_reasons": blocked_reasons,
                "has_history": has_history,
                "preserved": preserved_sorted,
            },
        )

    removed_files: list[str] = []
    updated_files: list[str] = []
    removed_directories: list[str] = []

    # 1-2. Remove activation markers and managed .ai/ files (keeping init-state.json for step 4).
    for rel in ai_files_to_remove:
        if rel == STATE:
            continue
        _safe_unlink(root, rel)
        removed_files.append(rel)

    # 3. Optionally purge history trees bottom-up using the preflight-verified list.
    if purge_history and has_history:
        for rel in history_files:
            _safe_unlink(root, rel)
            removed_files.append(rel)
        for rel in history_dirs_bottom_up:
            if _safe_rmdir_if_empty(root, rel):
                removed_directories.append(rel)

    # 4. Remove init-state.json LAST so any earlier I/O error leaves .ai/ visibly managed.
    if STATE in ai_files_to_remove:
        _safe_unlink(root, STATE)
        removed_files.append(STATE)

    # 5. Remove now-empty managed .ai/ directories bottom-up.
    for rel in (".ai/schemas", ".ai/policy", ".ai/templates", ".ai"):
        if _safe_rmdir_if_empty(root, rel):
            removed_directories.append(rel)

    # 6. Remove or cleanly strip managed AGENTS.md block and managed CI workflow.
    if agents_info["status"] == "unmodified" or (agents_info["status"] == "modified" and force):
        agents_path = root / AGENTS_FILENAME
        if read_bounded_file(agents_path, MAX_JSON_BYTES) != agents_info["raw"]:
            raise _error(
                "READ_CHANGED",
                "AGENTS.md changed during uninstall; refusing to overwrite concurrent edits",
                details={"path": AGENTS_FILENAME},
            )
        if agents_info["remaining_bytes"] is None:
            _safe_unlink(root, AGENTS_FILENAME)
            removed_files.append(AGENTS_FILENAME)
        else:
            _atomic_replace_file(agents_path, agents_info["remaining_bytes"])
            updated_files.append(AGENTS_FILENAME)

    if will_remove_ci:
        _safe_unlink(root, CI_WORKFLOW_RELATIVE_PATH)
        removed_files.append(CI_WORKFLOW_RELATIVE_PATH)
        for rel in (".github/workflows", ".github"):
            if _safe_rmdir_if_empty(root, rel):
                removed_directories.append(rel)

    final_status = (
        "uninstalled_history_preserved" if (has_history and keep_history) else "uninstalled"
    )
    return {
        "schema_version": "1.0",
        "kind": "aiflow-init-uninstall",
        "status": final_status,
        "dry_run": False,
        "repository_id": repository_id,
        "has_history": has_history,
        "purged_history": purge_history and has_history,
        "removed_files": removed_files,
        "updated_files": updated_files,
        "removed_directories": removed_directories,
        "preserved": preserved_sorted,
        "blocked_reasons": [],
    }


def _build_expected_ai_names_by_dir() -> dict[str, dict[str, str]]:
    mapping: dict[str, dict[str, str]] = {directory: {} for directory in DIRECTORIES}
    for subdir in ("policy", "schemas", "templates", *RUNTIME_DIRECTORIES):
        mapping[".ai"][subdir.casefold()] = subdir
    for rel in MANAGED_AI_FILES:
        parent = Path(rel).parent.as_posix()
        name = Path(rel).name
        mapping[parent][name.casefold()] = name
    return mapping


_EXPECTED_AI_NAMES_BY_DIR = _build_expected_ai_names_by_dir()


def _scan_ai_for_upgrade(
    root: Path, ai_dir: Path
) -> tuple[set[str], dict[str, Path], list[str], list[str]]:
    """Read-only preflight over .ai/ enforcing plain paths, case integrity, and scan limits."""
    managed_dirs_found: set[str] = {".ai"}
    managed_files_on_disk: dict[str, Path] = {}
    history_directories: list[str] = []
    unknown_objects: list[str] = []

    scan_queue: list[tuple[str, Path]] = [(".ai", ai_dir)]
    total_scanned = 0
    while scan_queue:
        dir_rel, current_dir = scan_queue.pop()
        expected_names = _EXPECTED_AI_NAMES_BY_DIR.get(dir_rel, {})
        seen_casefold: dict[str, str] = {}
        for entry in sorted(_scandir_names(current_dir, limit=1024), key=lambda p: p.name):
            total_scanned += 1
            _check_scan_limit(total_scanned, ".ai/ scan")
            folded = entry.name.casefold()
            if folded in seen_casefold:
                raise _error(
                    "INSTALLATION_CASE_CONFLICT",
                    f"case-conflicting entries found inside '{dir_rel}'",
                    details={
                        "directory": dir_rel,
                        "found": sorted([seen_casefold[folded], entry.name]),
                    },
                )
            seen_casefold[folded] = entry.name
            if folded in expected_names and entry.name != expected_names[folded]:
                raise _error(
                    "INSTALLATION_CASE_CONFLICT",
                    f"case-conflicting entry '{entry.name}' found for '{expected_names[folded]}'",
                    details={"expected": expected_names[folded], "found": [entry.name]},
                )

            info = validate_plain_path(entry)
            rel = entry.relative_to(root).as_posix()
            if stat.S_ISDIR(info.st_mode):
                if rel in MANAGED_AI_FILES:
                    raise _error(
                        "PATH_TYPE",
                        f"managed file path '{rel}' is a directory",
                        details={"path": rel},
                    )
                if dir_rel == ".ai" and entry.name in RUNTIME_DIRECTORIES:
                    history_directories.append(rel)
                elif rel in DIRECTORIES:
                    managed_dirs_found.add(rel)
                    scan_queue.append((rel, entry))
                else:
                    unknown_objects.append(rel)
            else:
                if rel in DIRECTORIES:
                    raise _error(
                        "PATH_TYPE",
                        f"managed directory path '{rel}' is not a directory",
                        details={"path": rel},
                    )
                if rel in MANAGED_AI_FILES:
                    managed_files_on_disk[rel] = entry
                else:
                    unknown_objects.append(rel)

    return managed_dirs_found, managed_files_on_disk, history_directories, unknown_objects


def _read_upgrade_json(path: Path, label: str) -> tuple[bytes, dict[str, Any]]:
    raw = read_bounded_file(path, MAX_JSON_BYTES)
    try:
        parsed = read_initialization_json(path)
    except AiflowError as error:
        if error.code in {"INITIALIZATION_PATH_LINK", "INITIALIZATION_PATH_TYPE"}:
            raise
        raise _error(
            "INSTALLATION_STATE_INVALID",
            f"'{label}' is not valid initialization JSON",
            details={"path": label, "reason": "invalid_json"},
        ) from error
    return raw, parsed


def _parse_installed_state_for_upgrade(
    root: Path,
) -> tuple[dict[str, Any], dict[str, tuple[int, str]], dict[str, bytes], list[str]]:
    """Strictly parse installed metadata for upgrade without requiring current CLI_VERSION."""
    raw_state, state = _read_upgrade_json(root / STATE, STATE)
    required_state_keys = {
        "schema_version",
        "kind",
        "repository_id",
        "profile",
        "preview_sha256",
        "bundle",
        "policy",
        "objects",
        "policy_review_sha256",
    }
    if (
        set(state) != required_state_keys
        or state["schema_version"] != "1.0"
        or state["kind"] != "aiflow-init-state"
        or state["profile"] not in (PROFILE, *NODE_PROFILES)
        or not isinstance(state["repository_id"], str)
        or not isinstance(state["preview_sha256"], str)
        or _HEX64.fullmatch(state["preview_sha256"]) is None
        or not isinstance(state["policy_review_sha256"], str)
        or _HEX64.fullmatch(state["policy_review_sha256"]) is None
        or not isinstance(state["bundle"], Mapping)
        or not isinstance(state["policy"], Mapping)
        or not isinstance(state["objects"], list)
    ):
        raise _error(
            "INSTALLATION_STATE_INVALID",
            "'.ai/init-state.json' has invalid schema or required fields",
            details={"path": STATE, "reason": "state_schema_invalid"},
        )

    try:
        parsed_uuid = UUID(state["repository_id"])
    except ValueError as error:
        raise _error(
            "INSTALLATION_STATE_INVALID",
            "'.ai/init-state.json' contains an invalid repository_id",
            details={"path": STATE, "reason": "invalid_repository_id"},
        ) from error
    if parsed_uuid.version != 4 or str(parsed_uuid) != state["repository_id"]:
        raise _error(
            "INSTALLATION_STATE_INVALID",
            "'.ai/init-state.json' repository_id must be a canonical UUIDv4",
            details={"path": STATE, "reason": "invalid_repository_id"},
        )
    repository_id: str = state["repository_id"]

    bundle = state["bundle"]
    if (
        set(bundle) != {"cli_version", "bundle_version", "manifest_sha256"}
        or not isinstance(bundle["cli_version"], str)
        or not bundle["cli_version"].strip()
        or not isinstance(bundle["bundle_version"], str)
        or not bundle["bundle_version"].strip()
        or not isinstance(bundle["manifest_sha256"], str)
        or _HEX64.fullmatch(bundle["manifest_sha256"]) is None
    ):
        raise _error(
            "INSTALLATION_STATE_INVALID",
            "'.ai/init-state.json' bundle metadata is invalid",
            details={"path": STATE, "reason": "bundle_metadata_invalid"},
        )

    policy = state["policy"]
    if (
        set(policy) != {"policy_version", "semantic_sha256", "files"}
        or not isinstance(policy["policy_version"], str)
        or not policy["policy_version"].strip()
        or not isinstance(policy["semantic_sha256"], str)
        or _HEX64.fullmatch(policy["semantic_sha256"]) is None
        or not isinstance(policy["files"], list)
    ):
        raise _error(
            "INSTALLATION_STATE_INVALID",
            "'.ai/init-state.json' policy metadata is invalid",
            details={"path": STATE, "reason": "policy_metadata_invalid"},
        )

    recorded_resources: dict[str, tuple[int, str]] = {}
    seen_paths: set[str] = set()
    allowed_paths = MANAGED_AI_FILES | set(DIRECTORIES)
    for row in state["objects"]:
        if not isinstance(row, Mapping):
            raise _error(
                "INSTALLATION_STATE_INVALID",
                "'.ai/init-state.json' objects entry must be an object",
                details={"path": STATE, "reason": "objects_invalid"},
            )
        rel = row.get("path")
        obj_type = row.get("type")
        if not isinstance(rel, str) or rel not in allowed_paths or rel in seen_paths:
            raise _error(
                "INSTALLATION_STATE_INVALID",
                "'.ai/init-state.json' contains duplicate or non-managed object path",
                details={"path": STATE, "reason": "objects_invalid"},
            )
        seen_paths.add(rel)
        if rel in DIRECTORIES:
            if obj_type != "directory":
                raise _error(
                    "INSTALLATION_STATE_INVALID",
                    f"directory entry '{rel}' has invalid type in init-state.json",
                    details={"path": STATE, "reason": "objects_invalid"},
                )
        elif rel.removeprefix(".ai/") in RESOURCE_KINDS:
            size = row.get("size")
            sha = row.get("sha256")
            if (
                set(row) != {"path", "type", "size", "sha256"}
                or obj_type != "file"
                or type(size) is not int
                or not 0 <= size <= MAX_RESOURCE_BYTES
                or not isinstance(sha, str)
                or _HEX64.fullmatch(sha) is None
            ):
                raise _error(
                    "INSTALLATION_STATE_INVALID",
                    f"resource entry '{rel}' is invalid in init-state.json",
                    details={"path": STATE, "reason": "objects_invalid"},
                )
            recorded_resources[rel] = (size, sha)
        elif obj_type != "file":
            raise _error(
                "INSTALLATION_STATE_INVALID",
                f"metadata entry '{rel}' has invalid type in init-state.json",
                details={"path": STATE, "reason": "objects_invalid"},
            )

    required_non_resource = set(DIRECTORIES) | {STATE, REVIEW, COMPLETE, IDENTITY}
    required_policy_paths = {".ai/policy/" + name for name in POLICY_FILES}
    if (
        not required_non_resource.issubset(seen_paths)
        or not required_policy_paths.issubset(recorded_resources)
        or sum(size for size, _ in recorded_resources.values()) > MAX_BUNDLE_BYTES
    ):
        raise _error(
            "INSTALLATION_STATE_INVALID",
            "'.ai/init-state.json' is missing required managed entries or exceeds bundle limit",
            details={"path": STATE, "reason": "objects_incomplete"},
        )

    expected_policy_files = [
        {
            "path": "policy/" + name,
            "size": recorded_resources[".ai/policy/" + name][0],
            "sha256": recorded_resources[".ai/policy/" + name][1],
        }
        for name in sorted(POLICY_FILES)
    ]
    if policy["files"] != expected_policy_files:
        raise _error(
            "INSTALLATION_STATE_INVALID",
            "'.ai/init-state.json' policy.files does not match recorded policy objects",
            details={"path": STATE, "reason": "policy_objects_mismatch"},
        )

    expected_identity = (repository_id + "\n").encode("utf-8")
    if read_bounded_file(root / IDENTITY, 64) != expected_identity:
        raise _error(
            "IDENTITY_INVALID",
            "'.ai/repository-id' does not match '.ai/init-state.json' repository_id",
            details={"path": IDENTITY, "reason": "identity_mismatch"},
        )

    raw_complete, complete = _read_upgrade_json(root / COMPLETE, COMPLETE)
    required_complete_keys = {
        "schema_version",
        "kind",
        "repository_id",
        "preview_sha256",
        "state_sha256",
        "policy_review_sha256",
        "resources_sha256",
    }
    if (
        set(complete) != required_complete_keys
        or complete["schema_version"] != "1.0"
        or complete["kind"] != "aiflow-init-complete"
        or complete["repository_id"] != repository_id
        or any(
            not isinstance(complete[key], str) or _HEX64.fullmatch(complete[key]) is None
            for key in (
                "preview_sha256",
                "state_sha256",
                "policy_review_sha256",
                "resources_sha256",
            )
        )
    ):
        raise _error(
            "INSTALLATION_STATE_INVALID",
            "'.ai/init-complete.json' has invalid schema or mismatched repository_id",
            details={"path": COMPLETE, "reason": "complete_schema_invalid"},
        )

    raw_review = read_bounded_file(root / REVIEW, MAX_JSON_BYTES)
    recorded_resource_hashes = {
        rel.removeprefix(".ai/"): sha for rel, (_, sha) in recorded_resources.items()
    }
    actual_state_sha = _sha256(raw_state)
    actual_review_sha = _sha256(raw_review)
    expected_resources_sha = _sha256(_canonical_json(recorded_resource_hashes))

    modified_meta: list[str] = []
    if raw_state != _canonical_json(state) or complete["state_sha256"] != actual_state_sha:
        modified_meta.append(STATE)
    if (
        actual_review_sha != state["policy_review_sha256"]
        or actual_review_sha != complete["policy_review_sha256"]
    ):
        modified_meta.append(REVIEW)
    if (
        raw_complete != _canonical_json(complete)
        or complete["resources_sha256"] != expected_resources_sha
        or complete["preview_sha256"] != state["preview_sha256"]
    ):
        modified_meta.append(COMPLETE)

    current_meta_bytes = {STATE: raw_state, REVIEW: raw_review, COMPLETE: raw_complete}
    return state, recorded_resources, current_meta_bytes, modified_meta


def _safe_replace_verified(
    root: Path, relative: str, expected_before: bytes, new_bytes: bytes, *, max_bytes: int
) -> None:
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise _error("PATH_TYPE", f"refusing to write path outside repository: '{relative}'")
    if read_bounded_file(path, max_bytes) != expected_before:
        raise _error(
            "READ_CHANGED",
            f"'{relative}' changed during upgrade; refusing to overwrite concurrent edits",
            details={"path": relative},
        )
    _atomic_replace_file(path, new_bytes)


def _safe_create_new(root: Path, relative: str, new_bytes: bytes) -> None:
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise _error("PATH_TYPE", f"refusing to write path outside repository: '{relative}'")
    _write_new_exclusive(path, new_bytes)


def upgrade_initialization(
    target: Path,
    *,
    profile: str | None = None,
    bundle_root: Path | None = None,
    policy_directory: Path | None = None,
    cov_target: str | None = None,
    sources: Sequence[str] | None = None,
    reviewer: str = DEFAULT_UPGRADE_REVIEWER,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Safely upgrade managed AI Flow initialization files while preserving UUID and history."""
    validated_reviewer = _validate_reviewer(reviewer)
    if profile is not None and profile not in (PROFILE, *NODE_PROFILES):
        supported = ", ".join((PROFILE, *NODE_PROFILES))
        raise _error(
            "PROFILE_UNSUPPORTED",
            f"unsupported profile {profile!r}; expected one of: {supported}",
            details={"supported_profiles": [PROFILE, *NODE_PROFILES]},
        )
    has_python_overrides = cov_target is not None or bool(sources)
    if has_python_overrides and policy_directory is not None:
        raise _error(
            "OPTIONS_CONFLICT",
            "--cov-target and --source cannot be combined with --policy-candidate-root",
            details={"reason": "conflicting_policy_options"},
        )

    root = resolve_initialization_root(Path(target))
    ai_dir = _find_case_entry(root, ".ai")
    if ai_dir is None:
        raise _error(
            "NOT_INSTALLED",
            "target repository does not have .ai/; run 'aiflow init install' first",
            details={"path": ".ai", "reason": "not_installed"},
        )
    validate_plain_path(ai_dir, directory=True)

    top_entries = _scandir_names(ai_dir, limit=1024)
    if not any(entry.name.casefold() in _MANAGED_INIT_MARKERS for entry in top_entries):
        raise _error(
            "UNMANAGED_INSTALLATION",
            ".ai/ has no aiflow init metadata markers (init-state.json/init-complete.json); "
            "refusing to upgrade an unmanaged installation",
            details={"path": ".ai", "reason": "unmanaged_ai_directory"},
        )

    managed_dirs_found, managed_files_on_disk, history_directories, unknown_objects = (
        _scan_ai_for_upgrade(root, ai_dir)
    )
    if PENDING in managed_files_on_disk:
        raise _error(
            "INSTALLATION_INCOMPLETE",
            "pending identity marker '.ai/.repository-id.pending' exists; "
            "resume or uninstall the partial installation before upgrading",
            details={"path": PENDING, "reason": "pending_identity"},
        )

    missing_dirs = sorted(set(DIRECTORIES) - managed_dirs_found)
    missing_core = sorted(
        path for path in (STATE, REVIEW, COMPLETE, IDENTITY) if path not in managed_files_on_disk
    )
    if missing_dirs or missing_core:
        raise _error(
            "INSTALLATION_INCOMPLETE",
            "installation is partial or missing required metadata files/directories: "
            + ", ".join([*missing_dirs, *missing_core]),
            details={"missing_paths": [*missing_dirs, *missing_core]},
        )

    state, recorded_resources, current_meta_bytes, modified_meta = (
        _parse_installed_state_for_upgrade(root)
    )
    missing_recorded = sorted(rel for rel in recorded_resources if rel not in managed_files_on_disk)
    if missing_recorded:
        raise _error(
            "INSTALLATION_INCOMPLETE",
            "installed managed resource files are missing: " + ", ".join(missing_recorded),
            details={"missing_paths": missing_recorded},
        )

    repository_id: str = state["repository_id"]
    installed_profile: str = state["profile"]
    target_profile = installed_profile if profile is None else profile
    if (installed_profile in NODE_PROFILES) != (target_profile in NODE_PROFILES):
        raise _error(
            "PROFILE_MISMATCH",
            f"cannot upgrade in-place across incompatible profiles "
            f"'{installed_profile}' -> '{target_profile}'",
            details={
                "installed_profile": installed_profile,
                "target_profile": target_profile,
            },
        )
    if has_python_overrides and target_profile != PROFILE:
        raise _error(
            "OPTIONS_CONFLICT",
            "--cov-target and --source cannot be combined with non-Python profiles",
            details={"profile": target_profile},
        )
    if target_profile in NODE_PROFILES and policy_directory is None:
        raise _error(
            "NODE_POLICY_REQUIRED",
            "Node profiles require explicit --policy-candidate-root "
            "with all 4 matching Policy files",
            details={"profile": target_profile},
        )

    installed_disk_bytes: dict[str, bytes] = {}
    modified_managed_files: list[str] = [*modified_meta]
    for rel, (_, recorded_sha) in sorted(recorded_resources.items()):
        disk_bytes = read_bounded_file(managed_files_on_disk[rel], 4 * 1024 * 1024)
        installed_disk_bytes[rel] = disk_bytes
        if _sha256(disk_bytes) != recorded_sha:
            modified_managed_files.append(rel)

    agents_info = _inspect_agents_file(root)
    ci_info = _inspect_ci_file(root)

    python_layout: dict[str, Any] | None = None
    with ExitStack() as stack:
        effective_policy_dir = policy_directory
        if target_profile == PROFILE and policy_directory is None:
            python_layout, effective_policy_dir = _stage_python_policy(
                stack,
                root,
                bundle_root=bundle_root,
                cov_target=cov_target,
                sources=sources,
            )
        target_bundle, target_policy, target_resources = load_initialization_materials(
            root,
            bundle_root=bundle_root,
            policy_directory=effective_policy_dir,
            profile=target_profile,
        )

    target_proposal, target_payloads = build_initialization_payloads(
        repository_id=repository_id,
        profile=target_profile,
        bundle=target_bundle,
        policy=target_policy,
        resources=target_resources,
        reviewer=validated_reviewer,
    )

    added_files: list[str] = []
    updated_ai_resources: list[str] = []
    unchanged_files: list[str] = []
    colliding_unknown_files: list[str] = []

    for rel in sorted(".ai/" + name for name in target_resources):
        target_bytes = target_payloads[rel]
        if rel in recorded_resources:
            if installed_disk_bytes[rel] == target_bytes:
                unchanged_files.append(rel)
            else:
                updated_ai_resources.append(rel)
        elif rel in managed_files_on_disk:
            colliding_unknown_files.append(rel)
        else:
            added_files.append(rel)

    updated_files: list[str] = [*updated_ai_resources]
    preserved: list[str] = [IDENTITY, *sorted(history_directories), *sorted(unknown_objects)]
    preserved.extend(colliding_unknown_files)

    if agents_info["status"] == "unmodified":
        if agents_info["upgraded_bytes"] == agents_info["raw"]:
            unchanged_files.append(AGENTS_FILENAME)
        else:
            updated_files.append(AGENTS_FILENAME)
    elif agents_info["status"] == "modified":
        modified_managed_files.append(AGENTS_FILENAME)
        updated_files.append(AGENTS_FILENAME)
    elif agents_info["status"] in {"unmanaged", "corrupted"}:
        preserved.append(AGENTS_FILENAME)

    target_ci_bytes = render_managed_ci_workflow()
    if ci_info["status"] == "unmodified":
        if target_profile != PROFILE:
            preserved.append(CI_WORKFLOW_RELATIVE_PATH)
        elif ci_info["normalized_bytes"] == target_ci_bytes:
            unchanged_files.append(CI_WORKFLOW_RELATIVE_PATH)
        else:
            updated_files.append(CI_WORKFLOW_RELATIVE_PATH)
    elif ci_info["status"] == "modified":
        if target_profile != PROFILE:
            preserved.append(CI_WORKFLOW_RELATIVE_PATH)
        else:
            modified_managed_files.append(CI_WORKFLOW_RELATIVE_PATH)
            updated_files.append(CI_WORKFLOW_RELATIVE_PATH)
    elif ci_info["status"] in {"unmanaged", "corrupted"}:
        preserved.append(CI_WORKFLOW_RELATIVE_PATH)

    metadata_needs_update = (
        bool(added_files)
        or bool(updated_ai_resources)
        or installed_profile != target_profile
        or state["bundle"] != target_bundle
        or state["policy"] != target_policy
        or state["objects"] != target_proposal["objects"]
        or bool(modified_meta)
    )
    if metadata_needs_update:
        for meta_rel in (REVIEW, STATE, COMPLETE):
            if current_meta_bytes[meta_rel] != target_payloads[meta_rel]:
                updated_files.append(meta_rel)
            else:
                unchanged_files.append(meta_rel)
    else:
        unchanged_files.extend([COMPLETE, REVIEW, STATE])

    all_modified = sorted(dict.fromkeys(modified_managed_files))
    updated_sorted = sorted(dict.fromkeys(updated_files))
    added_sorted = sorted(dict.fromkeys(added_files))
    unchanged_sorted = sorted(dict.fromkeys(unchanged_files))
    preserved_sorted = sorted(dict.fromkeys(preserved))

    blocked_reasons: list[dict[str, Any]] = []
    if agents_info["status"] == "corrupted":
        blocked_reasons.append(
            {
                "code": "agents_markers_corrupted",
                "message": (
                    "AGENTS.md has malformed or mismatched AI Flow markers; resolve manually"
                ),
                "paths": [AGENTS_FILENAME],
            }
        )
    if ci_info["status"] == "corrupted":
        blocked_reasons.append(
            {
                "code": "ci_header_corrupted",
                "message": (
                    f"{CI_WORKFLOW_RELATIVE_PATH} has a corrupted aiflow managed header; "
                    "resolve manually"
                ),
                "paths": [CI_WORKFLOW_RELATIVE_PATH],
            }
        )
    if colliding_unknown_files:
        blocked_reasons.append(
            {
                "code": "unknown_target_conflict",
                "message": (
                    "unknown unmanaged files already exist at new managed target paths; "
                    "move or remove them manually"
                ),
                "paths": sorted(colliding_unknown_files),
            }
        )
    if all_modified and not force:
        blocked_reasons.append(
            {
                "code": "modified_managed_files",
                "message": (
                    "managed initialization files were modified locally; "
                    "pass --force to overwrite managed files"
                ),
                "paths": all_modified,
            }
        )

    review_attestation = {
        "reviewer": validated_reviewer,
        "self_generated": True,
        "independent_approval": False,
    }
    base_result: dict[str, Any] = {
        "schema_version": "1.0",
        "kind": "aiflow-init-upgrade",
        "dry_run": dry_run,
        "force": force,
        "repository_id": repository_id,
        "profile": target_profile,
        "previous_profile": installed_profile,
        "previous_bundle": dict(state["bundle"]),
        "target_bundle": target_bundle,
        "previous_policy_version": state["policy"]["policy_version"],
        "policy_version": target_policy["policy_version"],
        "python_layout": python_layout,
        "updated_files": updated_sorted,
        "added_files": added_sorted,
        "unchanged_files": unchanged_sorted,
        "modified_managed_files": all_modified,
        "preserved": preserved_sorted,
        "blocked_reasons": blocked_reasons,
        "self_generated": True,
        "independent_approval": False,
        "review_attestation": review_attestation,
    }

    if blocked_reasons:
        if dry_run:
            return {**base_result, "status": "blocked"}
        summary = "; ".join(item["message"] for item in blocked_reasons)
        raise _error(
            "UPGRADE_BLOCKED",
            summary,
            details={
                "status": "blocked",
                "blocked_reasons": blocked_reasons,
                "modified_managed_files": all_modified,
                "preserved": preserved_sorted,
            },
        )

    if not updated_sorted and not added_sorted:
        return {**base_result, "status": "up_to_date"}

    if dry_run:
        return {**base_result, "status": "ready"}

    updated_set = set(updated_sorted)
    for rel in added_sorted:
        _safe_create_new(root, rel, target_payloads[rel])
    for rel in sorted(updated_ai_resources):
        _safe_replace_verified(
            root, rel, installed_disk_bytes[rel], target_payloads[rel], max_bytes=4 * 1024 * 1024
        )
    if metadata_needs_update:
        for meta_rel in (REVIEW, STATE, COMPLETE):
            if meta_rel in updated_set:
                _safe_replace_verified(
                    root,
                    meta_rel,
                    current_meta_bytes[meta_rel],
                    target_payloads[meta_rel],
                    max_bytes=MAX_JSON_BYTES,
                )
    if AGENTS_FILENAME in updated_set:
        _safe_replace_verified(
            root,
            AGENTS_FILENAME,
            agents_info["raw"],
            agents_info["upgraded_bytes"],
            max_bytes=MAX_JSON_BYTES,
        )
    if CI_WORKFLOW_RELATIVE_PATH in updated_set:
        _safe_replace_verified(
            root,
            CI_WORKFLOW_RELATIVE_PATH,
            ci_info["raw"],
            target_ci_bytes,
            max_bytes=MAX_JSON_BYTES,
        )

    if read_bounded_file(root / IDENTITY, 64) != (repository_id + "\n").encode("utf-8"):
        raise _error(
            "IDENTITY_INVALID",
            "'.ai/repository-id' changed unexpectedly during upgrade",
            details={"path": IDENTITY},
        )

    return {**base_result, "status": "upgraded"}
