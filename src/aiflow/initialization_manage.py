"""One-step repository initialization, safe upgrade, and staged uninstall orchestration.

This module composes the reviewed, non-overwriting initialization primitives
without modifying .ai/init-state.json contracts or relaxing link/overwrite guards.
"""

from __future__ import annotations

import os
import re
import stat
import tempfile
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, NoReturn

from aiflow.coverage_check import validate_source_domain
from aiflow.errors import AiflowError
from aiflow.initialization import (
    COMPLETE,
    COMPLETE_KEYS,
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
    build_complete_bytes,
    build_initialization_payloads,
    build_policy_review,
    canonical_json_bytes,
    init_error,
    load_initialization_materials,
    parse_state_document,
    preview_initialization,
    read_bounded_file,
    read_initialization_json,
    render_python_policy,
    scan_ai_tree,
    scandir_entries,
    sha256_hex,
    validate_plain_path,
    validate_reviewer_label,
    validate_supported_profile,
)
from aiflow.initialization_git import resolve_initialization_root
from aiflow.resource_bundle import RESOURCE_KINDS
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
    {Path(p).name.casefold() for p in (STATE, REVIEW, COMPLETE, PENDING)}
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

_error = init_error
_sha256 = sha256_hex


def _fail(reason: str, detail: str | None = None, /, **details: Any) -> NoReturn:
    raise init_error(reason, detail, details=details or None)


def _block(reasons: list[dict[str, Any]], code: str, message: str, paths: list[str]) -> None:
    reasons.append({"code": code, "message": message, "paths": paths})


def _canonical_json(value: object) -> bytes:
    return canonical_json_bytes(value, max_bytes=None)


def _scandir_names(directory: Path, limit: int = 10_000) -> list[Path]:
    return scandir_entries(directory, limit, with_detail=True)


def _find_case_entry(parent: Path, exact_name: str) -> Path | None:
    matches = [e for e in _scandir_names(parent) if e.name.casefold() == exact_name.casefold()]
    if not matches:
        return None
    if len(matches) != 1 or matches[0].name != exact_name:
        _fail(
            "INSTALLATION_CASE_CONFLICT",
            f"case-conflicting entry for '{exact_name}'",
            expected=exact_name,
            found=sorted(e.name for e in matches),
        )
    return matches[0]


def _check_scan_limit(count: int, label: str, limit: int | None = None) -> None:
    effective = MAX_PURGE_ENTRIES if limit is None else limit
    if count > effective:
        _fail("INVENTORY_TOO_LARGE", f"{label} exceeded {effective} entries", limit=effective)


def _is_ignored_scan_dir(name: str) -> bool:
    return name in _IGNORED_SCAN_DIRS or name.startswith(".") or name.endswith(".egg-info")


def _directory_has_python_files(directory: Path) -> bool:
    validate_plain_path(directory, directory=True)
    stack, scanned = [directory], 0
    while stack:
        for entry in _scandir_names(stack.pop()):
            scanned += 1
            _check_scan_limit(scanned, "source directory scan")
            info = validate_plain_path(entry)
            if stat.S_ISDIR(info.st_mode):
                if not _is_ignored_scan_dir(entry.name):
                    stack.append(entry)
            elif entry.suffix == ".py":
                return True
    return False


def _existing_python_dir(root: Path, relative: str) -> tuple[str, tuple[int, int]] | None:
    try:
        validated = validate_source_domain(relative)
    except ValueError:
        return None
    current, actual_parts = root, []
    for part in validated.split("/"):
        validate_plain_path(current, directory=True)
        entries = _scandir_names(current)
        exact = [e for e in entries if e.name == part]
        if exact:
            matched = exact[0]
        else:
            folded = [e for e in entries if e.name.casefold() == part.casefold()]
            if len(folded) != 1:
                return None
            matched = folded[0]
        current = matched
        actual_parts.append(matched.name)
    info = validate_plain_path(current)
    if not stat.S_ISDIR(info.st_mode) or not _directory_has_python_files(current):
        return None
    return "/".join(actual_parts), (info.st_dev, info.st_ino)


def _resolve_item_to_source_dir(root: Path, item: str) -> str | None:
    cleaned = item.strip()
    if "/" in cleaned or "\\" in cleaned:
        found = _existing_python_dir(root, cleaned)
        return None if found is None else found[0]
    normalized = _PACKAGE_NORMALIZE.sub("_", cleaned).lower()
    if not normalized:
        return None
    probes = [f"src/{normalized}", f"lib/{normalized}", normalized]
    if cleaned and cleaned != normalized:
        probes.append(cleaned)
    candidates: list[str] = []
    seen: set[tuple[int, int]] = set()
    for rel in probes:
        found = _existing_python_dir(root, rel)
        if found is not None and found[1] not in seen:
            seen.add(found[1])
            candidates.append(found[0])
    if len(candidates) > 1:
        _fail(
            "PYTHON_LAYOUT_AMBIGUOUS",
            f"multiple dirs match '{item}'",
            item=item,
            candidates=candidates,
        )
    return candidates[0] if candidates else None


def _ambiguous(message: str, **details: Any) -> AiflowError:
    return _error(
        "PYTHON_LAYOUT_AMBIGUOUS", f"{message}; pass --cov-target and --source", details=details
    )


def _finalize_layout(cov_target: str, sources: list[str], source_kind: str) -> dict[str, Any]:
    try:
        return {
            "cov_target": validate_coverage_target(cov_target),
            "sources": [validate_source_domain(src) for src in sources],
            "detection_source": source_kind,
        }
    except ValueError as error:
        raise _ambiguous(
            f"invalid detected Python layout ({cov_target!r})",
            cov_target=cov_target,
            sources=sources,
        ) from error


def _read_pyproject(root: Path) -> dict[str, Any]:
    try:
        parsed = tomllib.loads(read_bounded_file(root / "pyproject.toml", MAX_JSON_BYTES).decode())
    except AiflowError as error:
        if error.code != "INITIALIZATION_PATH_UNAVAILABLE":
            raise
        raise _error(
            "TARGET_PROFILE_UNSUPPORTED",
            "missing pyproject.toml",
            details={"reason": "pyproject_missing"},
        ) from error
    except (ValueError, UnicodeError) as error:
        raise _error(
            "TARGET_PROFILE_UNSUPPORTED",
            "invalid pyproject.toml",
            details={"reason": "pyproject_invalid"},
        ) from error
    if not isinstance(parsed, dict):
        _fail(
            "TARGET_PROFILE_UNSUPPORTED",
            "pyproject.toml must be a table",
            reason="pyproject_invalid",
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
            _fail("PYTHON_SOURCE_INVALID", f"missing Python directory '{rel}'", source=rel)
    return unique


def _coverage_config_layout(root: Path, pyproject: Mapping[str, Any]) -> dict[str, Any] | None:
    tool = pyproject.get("tool")
    cov = tool.get("coverage") if isinstance(tool, Mapping) else None
    run = cov.get("run") if isinstance(cov, Mapping) else None
    cov_sources = run.get("source") if isinstance(run, Mapping) else None
    if not isinstance(cov_sources, list) or not cov_sources:
        return None
    if not all(isinstance(i, str) and i.strip() for i in cov_sources):
        raise _ambiguous(
            "invalid [tool.coverage.run].source entries", reason="coverage_config_invalid"
        )
    mapped_dirs: list[str] = []
    for entry in cov_sources:
        resolved_dir = _resolve_item_to_source_dir(root, entry)
        if resolved_dir is None:
            raise _ambiguous(f"unmapped [tool.coverage.run].source entry '{entry}'", entry=entry)
        if resolved_dir not in mapped_dirs:
            mapped_dirs.append(resolved_dir)
    if len(cov_sources) > 1 or len(mapped_dirs) > 1:
        raise _ambiguous(
            "[tool.coverage.run].source defines multiple targets", candidates=mapped_dirs
        )
    try:
        cov_cand = validate_coverage_target(cov_sources[0].strip())
    except ValueError:
        cov_cand = mapped_dirs[0]
    return _finalize_layout(cov_cand, mapped_dirs, "coverage_config")


def detect_python_layout(
    root: Path, *, cov_target: str | None = None, sources: Sequence[str] | None = None
) -> dict[str, Any]:
    """Resolve Python coverage target and source directories for an external repository."""
    validate_plain_path(root, directory=True)
    explicit_sources = list(sources) if sources else []
    validated_cov: str | None = None
    if cov_target is not None:
        try:
            validated_cov = validate_coverage_target(cov_target)
        except ValueError as error:
            raise _error(
                "PYTHON_COV_TARGET_INVALID",
                f"invalid --cov-target '{cov_target}'",
                details={"cov_target": cov_target},
            ) from error
    if explicit_sources:
        resolved = _validate_explicit_sources(root, explicit_sources)
        if validated_cov is not None:
            return {
                "cov_target": validated_cov,
                "sources": resolved,
                "detection_source": "explicit",
            }
        if len(resolved) != 1:
            raise _ambiguous("multiple --source directories require --cov-target", sources=resolved)
        return _finalize_layout(resolved[0], resolved, "explicit_sources")
    if validated_cov is not None:
        mapped = _resolve_item_to_source_dir(root, validated_cov)
        if mapped is None:
            raise _ambiguous(
                f"cannot resolve --cov-target '{validated_cov}'", cov_target=validated_cov
            )
        return {
            "cov_target": validated_cov,
            "sources": [mapped],
            "detection_source": "explicit_cov_target",
        }

    pyproject = _read_pyproject(root)
    project_table = pyproject.get("project")
    if project_table is not None and not isinstance(project_table, Mapping):
        _fail(
            "TARGET_PROFILE_UNSUPPORTED",
            "[project] must be a TOML table",
            reason="pyproject_invalid",
        )
    cov_layout = _coverage_config_layout(root, pyproject)
    if cov_layout is not None:
        return cov_layout
    project_name = project_table.get("name") if isinstance(project_table, Mapping) else None
    if isinstance(project_name, str) and project_name.strip():
        by_name = _resolve_item_to_source_dir(root, project_name)
        if by_name is not None:
            return _finalize_layout(by_name, [by_name], "project_name")

    src_dir, candidates = root / "src", []
    if os.path.lexists(src_dir) and stat.S_ISDIR(validate_plain_path(src_dir).st_mode):
        candidates = [
            f"src/{entry.name}"
            for entry in sorted(_scandir_names(src_dir), key=lambda p: p.name)
            if not _is_ignored_scan_dir(entry.name)
            and stat.S_ISDIR(validate_plain_path(entry).st_mode)
            and _directory_has_python_files(entry)
        ]
    if len(candidates) == 1:
        return _finalize_layout(candidates[0], candidates, "src_single_package")
    raise _ambiguous("could not uniquely detect Python layout", candidates=candidates)


def render_managed_agents_block() -> str:
    """Return the canonical managed AGENTS.md block with embedded content SHA-256."""
    digest = _sha256(MANAGED_AGENTS_BODY.encode("utf-8"))
    return (
        f"<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256={digest} -->\n"
        f"{MANAGED_AGENTS_BODY}{AGENTS_END_MARKER}\n"
    )


def render_managed_ci_workflow() -> bytes:
    """Return the canonical external Python CI workflow with embedded content SHA-256."""
    body_bytes = EXTERNAL_PYTHON_CI_BODY.encode("utf-8")
    header = (
        "# Managed by aiflow init install "
        f"(template: external-python-ci-v1, sha256: {_sha256(body_bytes)})\n"
    )
    return header.encode("utf-8") + body_bytes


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
    had_trailing = normalized.endswith("\n")
    lines = normalized.split("\n")[:-1] if had_trailing else normalized.split("\n")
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
    body_lines = lines[begin_idx + 1 : end_idx]
    body_text = ("\n".join(body_lines) + "\n") if body_lines else ""
    status = "unmodified" if _sha256(body_text.encode("utf-8")) == match.group(1) else "modified"
    before, after = lines[:begin_idx], lines[end_idx + 1 :]
    while before and before[-1] == "" and not after:
        before.pop()
    while after and after[0] == "" and not before:
        after.pop(0)
    if before and after and before[-1] == "" and after[0] == "":
        after.pop(0)
    suffix = newline if had_trailing else ""
    remaining = [*before, *after]
    remaining_bytes = (
        (newline.join(remaining) + suffix).encode("utf-8")
        if any(line.strip() for line in remaining)
        else None
    )
    new_block = render_managed_agents_block().rstrip("\n").split("\n")
    upgraded = (
        newline.join([*lines[:begin_idx], *new_block, *lines[end_idx + 1 :]]) + suffix
    ).encode("utf-8")
    return {
        "status": status,
        "path": AGENTS_FILENAME,
        "raw": raw,
        "remaining_bytes": remaining_bytes,
        "upgraded_bytes": upgraded,
    }


def _inspect_ci_file(root: Path) -> dict[str, Any]:
    current = root
    for name, is_dir in (
        (".github", True),
        ("workflows", True),
        ("ai-flow-python-gate.yml", False),
    ):
        entry = _find_case_entry(current, name)
        if entry is None:
            return {"status": "absent", "path": CI_WORKFLOW_RELATIVE_PATH}
        validate_plain_path(entry, directory=is_dir)
        current = entry
    raw = read_bounded_file(current, MAX_JSON_BYTES)
    try:
        normalized = raw.decode("utf-8").replace("\r\n", "\n")
    except UnicodeError:
        return {"status": "unmanaged", "path": CI_WORKFLOW_RELATIVE_PATH}
    first_line, sep, body = normalized.partition("\n")
    if not first_line.startswith(CI_HEADER_PREFIX):
        return {"status": "unmanaged", "path": CI_WORKFLOW_RELATIVE_PATH}
    match = CI_HEADER_PATTERN.fullmatch(first_line)
    if match is None or not sep:
        return {"status": "corrupted", "path": CI_WORKFLOW_RELATIVE_PATH}
    return {
        "status": "unmodified" if _sha256(body.encode("utf-8")) == match.group(1) else "modified",
        "path": CI_WORKFLOW_RELATIVE_PATH,
        "raw": raw,
        "normalized_bytes": normalized.encode("utf-8"),
    }


def _repo_path(root: Path, relative: str, verb: str) -> Path:
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise _error("PATH_TYPE", f"refusing to {verb} path outside repository: '{relative}'")
    return path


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
            f"refusing to overwrite '{path.name}'",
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


@contextmanager
def _staged_policy_dir(
    root: Path,
    profile: str,
    *,
    bundle_root: Path | None,
    policy_directory: Path | None,
    cov_target: str | None,
    sources: Sequence[str] | None,
) -> Iterator[tuple[dict[str, Any] | None, Path | None]]:
    with ExitStack() as stack:
        if profile == PROFILE and policy_directory is None:
            python_layout = detect_python_layout(root, cov_target=cov_target, sources=sources)
            temp_root = Path(
                stack.enter_context(tempfile.TemporaryDirectory(prefix="aiflow-init-"))
            )
            if temp_root.resolve().is_relative_to(root.resolve()):
                _fail(
                    "TEMP_DIR_INSIDE_TARGET",
                    "temp dir inside target repo; set TMPDIR outside",
                    reason="temp_dir_inside_target",
                )
            rendered_dir = temp_root / "policy"
            render_python_policy(
                rendered_dir,
                cov_target=python_layout["cov_target"],
                sources=python_layout["sources"],
                bundle_root=bundle_root,
            )
            yield python_layout, rendered_dir
        else:
            yield None, policy_directory


def _apply_managed_agents(root: Path, precheck: Mapping[str, Any]) -> dict[str, str]:
    block, target_path = render_managed_agents_block(), root / AGENTS_FILENAME
    if precheck["status"] == "absent":
        _write_new_exclusive(target_path, block.encode("utf-8"))
        return {"path": AGENTS_FILENAME, "action": "created"}
    if read_bounded_file(target_path, MAX_JSON_BYTES) != precheck["raw"]:
        _fail("READ_CHANGED", "AGENTS.md changed during initialization", path=AGENTS_FILENAME)
    newline, current_text = precheck["newline"], precheck["text"]
    sep = (
        ""
        if (not current_text or current_text.endswith(newline + newline))
        else (newline if current_text.endswith(newline) else newline + newline)
    )
    _atomic_replace_file(
        target_path, (current_text + sep + block.replace("\n", newline)).encode("utf-8")
    )
    return {"path": AGENTS_FILENAME, "action": "appended"}


def _apply_managed_ci(root: Path) -> dict[str, str]:
    current = root
    for part, label in ((".github", ".github"), ("workflows", ".github/workflows")):
        current = current / part
        if not os.path.lexists(current):
            try:
                os.mkdir(current)
            except OSError as error:
                raise _error("WRITE_FAILED", f"failed to create '{label}'") from error
        validate_plain_path(current, directory=True)
    _write_new_exclusive(current / "ai-flow-python-gate.yml", render_managed_ci_workflow())
    return {"path": CI_WORKFLOW_RELATIVE_PATH, "action": "created"}


def _review_attestation(reviewer: str) -> dict[str, Any]:
    return {"reviewer": reviewer, "self_generated": True, "independent_approval": False}


def _require_managed_ai_markers(ai_dir: Path) -> None:
    if not any(
        e.name.casefold() in _MANAGED_INIT_MARKERS for e in _scandir_names(ai_dir, limit=1024)
    ):
        _fail(
            "UNMANAGED_INSTALLATION",
            ".ai/ has no aiflow init metadata markers; refusing",
            path=".ai",
            reason="unmanaged_ai_directory",
        )


def _marker_corruption_reasons(
    agents_info: Mapping[str, Any], ci_info: Mapping[str, Any]
) -> list[dict[str, Any]]:
    reasons: list[dict[str, Any]] = []
    if agents_info["status"] == "corrupted":
        _block(
            reasons,
            "agents_markers_corrupted",
            "AGENTS.md has corrupted AI Flow markers",
            [AGENTS_FILENAME],
        )
    if ci_info["status"] == "corrupted":
        _block(
            reasons,
            "ci_header_corrupted",
            f"{CI_WORKFLOW_RELATIVE_PATH} has corrupted header",
            [CI_WORKFLOW_RELATIVE_PATH],
        )
    return reasons


def _scan_managed_ai(
    root: Path, *, enforce_case: bool
) -> tuple[Path | None, set[str], dict[str, Path], list[tuple[str, Path]], list[str]]:
    ai_dir = _find_case_entry(root, ".ai")
    if ai_dir is None:
        return None, set(), {}, [], []
    validate_plain_path(ai_dir, directory=True)
    _require_managed_ai_markers(ai_dir)
    found = scan_ai_tree(
        root,
        allow_history=True,
        enforce_case=enforce_case,
        include_runtime_dirs=not enforce_case,
        max_entries=MAX_PURGE_ENTRIES,
        max_dir_entries=1024,
        plain_validator=validate_plain_path,
    )
    dirs = {r for r in found if r in DIRECTORIES}
    files = {r: p for r, p in found.items() if r in MANAGED_AI_FILES}
    history = [
        (r, p)
        for r, p in sorted(found.items())
        if r.startswith(".ai/")
        and Path(r).parent == Path(".ai")
        and Path(r).name in RUNTIME_DIRECTORIES
        and (enforce_case or p.is_dir())
    ]
    history_names = {r for r, _ in history}
    unknown = [
        r
        for r in found
        if r not in DIRECTORIES and r not in MANAGED_AI_FILES and r not in history_names
    ]
    return ai_dir, dirs, files, history, unknown


def _validate_manage_options(
    reviewer: str,
    profile: str | None,
    policy_directory: Path | None,
    cov_target: str | None,
    sources: Sequence[str] | None,
    *,
    require_profile: bool,
    with_ci: bool = False,
) -> tuple[str, bool]:
    validated_reviewer = validate_reviewer_label(reviewer, detail="invalid reviewer label")
    if require_profile or profile is not None:
        validate_supported_profile(profile)
    has_py_overrides = cov_target is not None or bool(sources)
    if with_ci and profile != PROFILE:
        _fail("CI_PROFILE_UNSUPPORTED", f"--with-ci requires profile '{PROFILE}'", profile=profile)
    if has_py_overrides and (
        policy_directory is not None or (profile is not None and profile != PROFILE)
    ):
        _fail(
            "OPTIONS_CONFLICT",
            "--cov-target/--source cannot combine with --policy-candidate-root "
            "or non-Python profile",
            **(
                {"profile": profile}
                if profile is not None
                else {"reason": "conflicting_policy_options"}
            ),
        )
    if profile in NODE_PROFILES and policy_directory is None:
        _fail(
            "NODE_POLICY_REQUIRED", "Node profiles require --policy-candidate-root", profile=profile
        )
    return validated_reviewer, has_py_overrides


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
    validated_reviewer, _ = _validate_manage_options(
        reviewer,
        profile,
        policy_directory,
        cov_target,
        sources,
        require_profile=True,
        with_ci=with_ci,
    )
    root = resolve_initialization_root(Path(target))
    managed_extras_plan: list[dict[str, str]] = []
    agents_state: dict[str, Any] | None = None
    if with_agents:
        agents_state = _inspect_agents_file(root)
        if agents_state["status"] not in {"absent", "unmanaged"}:
            _fail(
                "MANAGED_FILE_CONFLICT",
                "AGENTS.md already has an AI Flow managed block",
                path=AGENTS_FILENAME,
                status=agents_state["status"],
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
            _fail(
                "MANAGED_FILE_CONFLICT",
                f"{CI_WORKFLOW_RELATIVE_PATH} already exists",
                path=CI_WORKFLOW_RELATIVE_PATH,
                status=ci_state["status"],
            )
        managed_extras_plan.append({"path": CI_WORKFLOW_RELATIVE_PATH, "action": "create"})

    with _staged_policy_dir(
        root,
        profile,
        bundle_root=bundle_root,
        policy_directory=policy_directory,
        cov_target=cov_target,
        sources=sources,
    ) as (python_layout, effective_policy_dir):
        preview = preview_initialization(
            root, bundle_root=bundle_root, policy_directory=effective_policy_dir, profile=profile
        )
        attestation = _review_attestation(validated_reviewer)
        planned_ai_files = [
            e["path"] for e in preview["objects"] if e["type"] == "file" and e["path"] != PENDING
        ]
        result = {
            "schema_version": "1.0",
            "kind": "aiflow-init-install",
            "dry_run": dry_run,
            "repository_id": preview["repository_id"],
            "profile": preview["profile"],
            "policy_version": preview["policy"]["policy_version"],
            "python_layout": python_layout,
            "review_attestation": attestation,
        }
        if dry_run:
            return {
                **result,
                "phase": "dry_run",
                "planned_ai_files": planned_ai_files,
                "managed_extras": managed_extras_plan,
            }
        applied = apply_initialization(
            root,
            preview,
            build_policy_review(preview, validated_reviewer),
            bundle_root=bundle_root,
            policy_directory=effective_policy_dir,
        )

    applied_extras: list[dict[str, str]] = []
    if with_agents and agents_state is not None:
        applied_extras.append(_apply_managed_agents(root, agents_state))
    if with_ci:
        applied_extras.append(_apply_managed_ci(root))
    return {
        **result,
        "phase": applied["phase"],
        "installed_ai_files": planned_ai_files,
        "managed_extras": applied_extras,
    }


def _parse_init_state_for_uninstall(root: Path) -> tuple[dict[str, str] | None, str | None]:
    """Return (expected_sha256_map, repository_id) or (None, id_or_none) if missing/corrupt."""
    state_path = root / STATE
    if not os.path.lexists(state_path):
        return None, None
    try:
        raw_state = read_bounded_file(state_path, MAX_JSON_BYTES)
        state = read_initialization_json(state_path)
        repo_id, resource_rows, _ = parse_state_document(state, require_current_versions=False)
    except AiflowError as error:
        if error.code in {"INITIALIZATION_PATH_LINK", "INITIALIZATION_PATH_TYPE"}:
            raise
        return None, None
    if raw_state != _canonical_json(state) or set(resource_rows) != set(RESOURCE_KINDS):
        return None, repo_id
    id_sha = _sha256((repo_id + "\n").encode("utf-8"))
    resource_hashes = {k: str(r["sha256"]) for k, r in resource_rows.items()}
    expected_hashes: dict[str, str] = {
        STATE: _sha256(raw_state),
        REVIEW: state["policy_review_sha256"],
        IDENTITY: id_sha,
        PENDING: id_sha,
        **{f".ai/{k}": h for k, h in resource_hashes.items()},
    }
    expected_hashes[COMPLETE] = _sha256(
        build_complete_bytes(
            repo_id,
            state["preview_sha256"],
            expected_hashes[STATE],
            expected_hashes[REVIEW],
            resource_hashes,
        )
    )
    return expected_hashes, repo_id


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
    path = _repo_path(root, relative, "delete")
    validate_plain_path(path, directory=False)
    try:
        os.unlink(path)
    except OSError as error:
        raise _error("DELETE_FAILED", f"failed to remove file '{relative}'") from error


def _safe_rmdir_if_empty(root: Path, relative: str) -> bool:
    path = root / relative
    if not os.path.lexists(path):
        return False
    _repo_path(root, relative, "remove directory")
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
    return [*first, *sorted(p for p in files if p not in first and p not in last), *last]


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
        _fail(
            "OPTIONS_CONFLICT",
            "--keep-history and --purge-history conflict",
            reason="conflicting_history_flags",
        )
    root = resolve_initialization_root(Path(target))
    ai_dir, _, managed_files, history_entries, unknown_objects = _scan_managed_ai(
        root, enforce_case=False
    )
    managed_unmod, managed_mod, history_dirs, history_files, history_dirs_bottom_up = (
        [],
        [],
        [],
        [],
        [],
    )
    repository_id: str | None = None
    corrupted_init_state = False

    if ai_dir is not None:
        expected_hashes, repository_id = _parse_init_state_for_uninstall(root)
        corrupted_init_state = expected_hashes is None
        history_counter = [0]
        for rel, entry in history_entries:
            history_dirs.append(rel)
            hf, hd = _scan_history_directory(root, entry, counter=history_counter)
            history_files.extend(hf)
            history_dirs_bottom_up.extend(hd)
        for rel, entry in sorted(managed_files.items()):
            if (
                expected_hashes is not None
                and rel in expected_hashes
                and _sha256(read_bounded_file(entry, 4 * 1024 * 1024)) == expected_hashes[rel]
            ):
                managed_unmod.append(rel)
            else:
                managed_mod.append(rel)

    agents_info, ci_info = _inspect_agents_file(root), _inspect_ci_file(root)
    managed_statuses = {"unmodified", "modified", "corrupted"}
    if (
        ai_dir is None
        and agents_info["status"] not in managed_statuses
        and ci_info["status"] not in managed_statuses
    ):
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

    blocked_reasons = _marker_corruption_reasons(agents_info, ci_info)
    has_history = bool(history_dirs)
    if has_history and not keep_history and not purge_history:
        _block(
            blocked_reasons,
            "history_present",
            "history exists; pass --keep-history or --purge-history",
            sorted(history_dirs),
        )
    all_modified = sorted(
        [
            *managed_mod,
            *([AGENTS_FILENAME] if agents_info["status"] == "modified" else []),
            *([CI_WORKFLOW_RELATIVE_PATH] if ci_info["status"] == "modified" else []),
        ]
    )
    if (all_modified or corrupted_init_state) and not force:
        _block(
            blocked_reasons,
            "modified_managed_files",
            "managed files modified or invalid; pass --force",
            all_modified or [STATE],
        )
    unknown_sorted = sorted(unknown_objects)
    if unknown_sorted and not force and not keep_history:
        _block(
            blocked_reasons,
            "unknown_ai_objects",
            "unknown entries inside .ai/; pass --keep-history or --force",
            unknown_sorted,
        )

    ai_files_to_remove = _ai_removal_order([*managed_unmod, *(managed_mod if force else [])])
    extra_files_to_remove: list[str] = []
    files_to_update: list[str] = []
    preserved = [
        *unknown_sorted,
        *(sorted(history_dirs) if has_history and not purge_history else []),
    ]
    will_update_agents = agents_info["status"] == "unmodified" or (
        agents_info["status"] == "modified" and force
    )
    if will_update_agents:
        (
            extra_files_to_remove if agents_info["remaining_bytes"] is None else files_to_update
        ).append(AGENTS_FILENAME)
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
        _fail(
            "UNINSTALL_BLOCKED",
            "; ".join(item["message"] for item in blocked_reasons),
            blocked_reasons=blocked_reasons,
            has_history=has_history,
            preserved=preserved_sorted,
        )

    removed_files, updated_files, removed_directories = [], [], []
    for rel in ai_files_to_remove:
        if rel != STATE:
            _safe_unlink(root, rel)
            removed_files.append(rel)
    if purge_history and has_history:
        for rel in history_files:
            _safe_unlink(root, rel)
            removed_files.append(rel)
        for rel in history_dirs_bottom_up:
            if _safe_rmdir_if_empty(root, rel):
                removed_directories.append(rel)
    if STATE in ai_files_to_remove:
        _safe_unlink(root, STATE)
        removed_files.append(STATE)
    for rel in (".ai/schemas", ".ai/policy", ".ai/templates", ".ai"):
        if _safe_rmdir_if_empty(root, rel):
            removed_directories.append(rel)
    if will_update_agents:
        agents_path = root / AGENTS_FILENAME
        if read_bounded_file(agents_path, MAX_JSON_BYTES) != agents_info["raw"]:
            _fail("READ_CHANGED", "AGENTS.md changed during uninstall", path=AGENTS_FILENAME)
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
    return {
        "schema_version": "1.0",
        "kind": "aiflow-init-uninstall",
        "status": "uninstalled_history_preserved"
        if (has_history and keep_history)
        else "uninstalled",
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


def _read_upgrade_json(path: Path, label: str) -> tuple[bytes, dict[str, Any]]:
    raw = read_bounded_file(path, MAX_JSON_BYTES)
    try:
        return raw, read_initialization_json(path)
    except AiflowError as error:
        if error.code in {"INITIALIZATION_PATH_LINK", "INITIALIZATION_PATH_TYPE"}:
            raise
        raise _error(
            "INSTALLATION_STATE_INVALID",
            f"invalid JSON in '{label}'",
            details={"path": label, "reason": "invalid_json"},
        ) from error


def _parse_installed_state_for_upgrade(
    root: Path,
) -> tuple[dict[str, Any], dict[str, tuple[int, str]], dict[str, bytes], list[str]]:
    """Strictly parse installed metadata for upgrade without requiring current CLI_VERSION."""
    raw_state, state = _read_upgrade_json(root / STATE, STATE)
    try:
        repository_id, resource_rows, _ = parse_state_document(
            state, require_current_versions=False
        )
    except AiflowError as error:
        if error.code in {
            "INITIALIZATION_PATH_LINK",
            "INITIALIZATION_PATH_TYPE",
            "INITIALIZATION_BUNDLE_TOO_LARGE",
        }:
            raise
        raise _error(
            "INSTALLATION_STATE_INVALID",
            "invalid init-state.json",
            details={"path": STATE, "reason": "state_schema_invalid"},
        ) from error

    recorded_resources = {
        f".ai/{k}": (int(r["size"]), str(r["sha256"])) for k, r in resource_rows.items()
    }
    if read_bounded_file(root / IDENTITY, 64) != (repository_id + "\n").encode("utf-8"):
        _fail(
            "IDENTITY_INVALID", "repository-id mismatch", path=IDENTITY, reason="identity_mismatch"
        )
    raw_complete, complete = _read_upgrade_json(root / COMPLETE, COMPLETE)
    if (
        set(complete) != COMPLETE_KEYS
        or complete["schema_version"] != "1.0"
        or complete["kind"] != "aiflow-init-complete"
        or complete["repository_id"] != repository_id
        or any(
            not isinstance(complete[k], str) or _HEX64.fullmatch(complete[k]) is None
            for k in ("preview_sha256", "state_sha256", "policy_review_sha256", "resources_sha256")
        )
    ):
        _fail(
            "INSTALLATION_STATE_INVALID",
            "invalid init-complete.json",
            path=COMPLETE,
            reason="complete_schema_invalid",
        )
    raw_review = read_bounded_file(root / REVIEW, MAX_JSON_BYTES)
    actual_state_sha, actual_review_sha = _sha256(raw_state), _sha256(raw_review)
    expected_resources_sha = _sha256(
        _canonical_json({k: r["sha256"] for k, r in resource_rows.items()})
    )
    modified_meta = [
        rel
        for rel, changed in (
            (
                STATE,
                raw_state != _canonical_json(state) or complete["state_sha256"] != actual_state_sha,
            ),
            (
                REVIEW,
                actual_review_sha != state["policy_review_sha256"]
                or actual_review_sha != complete["policy_review_sha256"],
            ),
            (
                COMPLETE,
                raw_complete != _canonical_json(complete)
                or complete["resources_sha256"] != expected_resources_sha
                or complete["preview_sha256"] != state["preview_sha256"],
            ),
        )
        if changed
    ]
    return (
        state,
        recorded_resources,
        {STATE: raw_state, REVIEW: raw_review, COMPLETE: raw_complete},
        modified_meta,
    )


def _safe_replace_verified(
    root: Path, relative: str, expected_before: bytes, new_bytes: bytes, *, max_bytes: int
) -> None:
    path = _repo_path(root, relative, "write")
    if read_bounded_file(path, max_bytes) != expected_before:
        _fail("READ_CHANGED", f"'{relative}' changed during upgrade", path=relative)
    _atomic_replace_file(path, new_bytes)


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
    validated_reviewer, has_python_overrides = _validate_manage_options(
        reviewer, profile, policy_directory, cov_target, sources, require_profile=False
    )
    root = resolve_initialization_root(Path(target))
    ai_dir, managed_dirs_found, managed_files_on_disk, history_entries, unknown_objects = (
        _scan_managed_ai(root, enforce_case=True)
    )
    if ai_dir is None:
        _fail(
            "NOT_INSTALLED",
            "missing .ai/; run 'aiflow init install' first",
            path=".ai",
            reason="not_installed",
        )
    history_directories = [rel for rel, _ in history_entries]
    if PENDING in managed_files_on_disk:
        _fail(
            "INSTALLATION_INCOMPLETE",
            "pending identity marker exists",
            path=PENDING,
            reason="pending_identity",
        )
    missing_core = [
        *sorted(set(DIRECTORIES) - managed_dirs_found),
        *sorted(p for p in (STATE, REVIEW, COMPLETE, IDENTITY) if p not in managed_files_on_disk),
    ]
    if missing_core:
        _fail(
            "INSTALLATION_INCOMPLETE",
            "missing required paths: " + ", ".join(missing_core),
            missing_paths=missing_core,
        )
    state, recorded_resources, current_meta_bytes, modified_meta = (
        _parse_installed_state_for_upgrade(root)
    )
    missing_recorded = sorted(rel for rel in recorded_resources if rel not in managed_files_on_disk)
    if missing_recorded:
        _fail(
            "INSTALLATION_INCOMPLETE",
            "missing resource files: " + ", ".join(missing_recorded),
            missing_paths=missing_recorded,
        )

    repository_id, installed_profile = str(state["repository_id"]), str(state["profile"])
    target_profile = installed_profile if profile is None else profile
    if (installed_profile in NODE_PROFILES) != (target_profile in NODE_PROFILES):
        _fail(
            "PROFILE_MISMATCH",
            f"incompatible profile switch '{installed_profile}' -> '{target_profile}'",
            installed_profile=installed_profile,
            target_profile=target_profile,
        )
    if has_python_overrides and target_profile != PROFILE:
        _fail(
            "OPTIONS_CONFLICT",
            "--cov-target/--source require Python profile",
            profile=target_profile,
        )
    if target_profile in NODE_PROFILES and policy_directory is None:
        _fail(
            "NODE_POLICY_REQUIRED",
            "Node profiles require --policy-candidate-root",
            profile=target_profile,
        )

    installed_disk_bytes: dict[str, bytes] = {}
    modified_managed_files: list[str] = [*modified_meta]
    for rel, (_, recorded_sha) in sorted(recorded_resources.items()):
        disk_bytes = read_bounded_file(managed_files_on_disk[rel], 4 * 1024 * 1024)
        installed_disk_bytes[rel] = disk_bytes
        if _sha256(disk_bytes) != recorded_sha:
            modified_managed_files.append(rel)

    agents_info, ci_info = _inspect_agents_file(root), _inspect_ci_file(root)
    with _staged_policy_dir(
        root,
        target_profile,
        bundle_root=bundle_root,
        policy_directory=policy_directory,
        cov_target=cov_target,
        sources=sources,
    ) as (python_layout, effective_policy_dir):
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
    colliding_unknown: list[str] = []
    for rel in sorted(".ai/" + name for name in target_resources):
        if rel in recorded_resources:
            (
                unchanged_files
                if installed_disk_bytes[rel] == target_payloads[rel]
                else updated_ai_resources
            ).append(rel)
        elif rel in managed_files_on_disk:
            colliding_unknown.append(rel)
        else:
            added_files.append(rel)

    updated_files = [*updated_ai_resources]
    preserved = [
        IDENTITY,
        *sorted(history_directories),
        *sorted(unknown_objects),
        *colliding_unknown,
    ]
    if agents_info["status"] == "unmodified":
        (
            unchanged_files
            if agents_info["upgraded_bytes"] == agents_info["raw"]
            else updated_files
        ).append(AGENTS_FILENAME)
    elif agents_info["status"] == "modified":
        modified_managed_files.append(AGENTS_FILENAME)
        updated_files.append(AGENTS_FILENAME)
    elif agents_info["status"] in {"unmanaged", "corrupted"}:
        preserved.append(AGENTS_FILENAME)

    target_ci_bytes = render_managed_ci_workflow()
    if ci_info["status"] in {"unmodified", "modified"}:
        if target_profile != PROFILE:
            preserved.append(CI_WORKFLOW_RELATIVE_PATH)
        elif ci_info["status"] == "unmodified":
            (
                unchanged_files if ci_info["normalized_bytes"] == target_ci_bytes else updated_files
            ).append(CI_WORKFLOW_RELATIVE_PATH)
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
            (
                updated_files
                if current_meta_bytes[meta_rel] != target_payloads[meta_rel]
                else unchanged_files
            ).append(meta_rel)
    else:
        unchanged_files.extend([COMPLETE, REVIEW, STATE])

    all_modified = sorted(dict.fromkeys(modified_managed_files))
    updated_sorted = sorted(dict.fromkeys(updated_files))
    added_sorted = sorted(dict.fromkeys(added_files))
    unchanged_sorted = sorted(dict.fromkeys(unchanged_files))
    preserved_sorted = sorted(dict.fromkeys(preserved))
    blocked_reasons = _marker_corruption_reasons(agents_info, ci_info)
    if colliding_unknown:
        _block(
            blocked_reasons,
            "unknown_target_conflict",
            "unknown files occupy target paths",
            sorted(colliding_unknown),
        )
    if all_modified and not force:
        _block(
            blocked_reasons,
            "modified_managed_files",
            "managed files modified; pass --force",
            all_modified,
        )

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
        "review_attestation": _review_attestation(validated_reviewer),
    }
    if blocked_reasons:
        if dry_run:
            return {**base_result, "status": "blocked"}
        _fail(
            "UPGRADE_BLOCKED",
            "; ".join(item["message"] for item in blocked_reasons),
            status="blocked",
            blocked_reasons=blocked_reasons,
            modified_managed_files=all_modified,
            preserved=preserved_sorted,
        )
    if not updated_sorted and not added_sorted:
        return {**base_result, "status": "up_to_date"}
    if dry_run:
        return {**base_result, "status": "ready"}

    updated_set = set(updated_sorted)
    for rel in added_sorted:
        _write_new_exclusive(_repo_path(root, rel, "write"), target_payloads[rel])
    replacements: list[tuple[str, bytes, bytes, int]] = [
        (rel, installed_disk_bytes[rel], target_payloads[rel], 4 * 1024 * 1024)
        for rel in sorted(updated_ai_resources)
    ]
    if metadata_needs_update:
        replacements.extend(
            (r, current_meta_bytes[r], target_payloads[r], MAX_JSON_BYTES)
            for r in (REVIEW, STATE, COMPLETE)
            if r in updated_set
        )
    if AGENTS_FILENAME in updated_set:
        replacements.append(
            (AGENTS_FILENAME, agents_info["raw"], agents_info["upgraded_bytes"], MAX_JSON_BYTES)
        )
    if CI_WORKFLOW_RELATIVE_PATH in updated_set:
        replacements.append(
            (CI_WORKFLOW_RELATIVE_PATH, ci_info["raw"], target_ci_bytes, MAX_JSON_BYTES)
        )
    for rel, old_bytes, new_bytes, max_b in replacements:
        _safe_replace_verified(root, rel, old_bytes, new_bytes, max_bytes=max_b)
    if read_bounded_file(root / IDENTITY, 64) != (repository_id + "\n").encode("utf-8"):
        _fail("IDENTITY_INVALID", "'.ai/repository-id' changed during upgrade", path=IDENTITY)
    return {**base_result, "status": "upgraded"}
