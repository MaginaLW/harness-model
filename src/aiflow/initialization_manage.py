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

from aiflow import initialization as _i
from aiflow.coverage_check import validate_source_domain
from aiflow.errors import AiflowError
from aiflow.initialization import apply_initialization, validate_plain_path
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
    {Path(p).name.casefold() for p in (_i.STATE, _i.REVIEW, _i.COMPLETE, _i.PENDING)}
)
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_PKG_NORM = re.compile(r"[-_.]+")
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

EXTERNAL_PYTHON_CI_BODY = r"""name: ai-flow-python-gate

# Trust prerequisites (enforce independently in repository or organization settings):
# 1. Protect .github/workflows/** (e.g., Rulesets, CODEOWNERS, or required maintainer review)
#    so pull requests cannot modify this workflow definition before merge.
# 2. Configure vars.AIFLOW_WHEEL_PATH to a trusted package spec, https:// wheel URL, or
#    external absolute .whl/.tar.gz path outside the PR checkout (unset falls back to "aiflow").
# 3. Optionally configure vars.AIFLOW_PYTHON_VERSION to a final Python >=3.11 version
#    (e.g., "3.12"; unset defaults to "3.11"). Both [project.optional-dependencies].dev and
#    PEP 735 [dependency-groups].dev are detected automatically in ai-flow-verify.

on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]

permissions:
  contents: read

jobs:
  ai-flow-preflight:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    outputs:
      task_id: ${{ steps.task.outputs.task_id }}
      task_state: ${{ steps.task.outputs.task_state }}
      aiflow_spec: ${{ steps.verifier.outputs.spec }}
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
          ref: ${{ github.event.pull_request.head.sha }}

      - uses: actions/setup-python@v7
        with:
          python-version: ${{ vars.AIFLOW_PYTHON_VERSION || '3.11' }}

      - name: Install trusted aiflow verifier
        id: verifier
        env:
          AIFLOW_PYTHON_VERSION: ${{ vars.AIFLOW_PYTHON_VERSION }}
          AIFLOW_WHEEL_PATH: ${{ vars.AIFLOW_WHEEL_PATH }}
          WORKSPACE_ROOT: ${{ github.workspace }}
        shell: bash
        run: |
          set -euo pipefail
          python -I -c 'import os, re, sys
          raw = os.environ.get("AIFLOW_PYTHON_VERSION", "")
          if raw:
              if any(ch.isspace() for ch in raw) or not re.fullmatch(
                  r"3\.(?:1[1-9]|[2-9][0-9])(?:\.(?:0|[1-9][0-9]*))?", raw
              ):
                  raise SystemExit("AIFLOW_PYTHON_VERSION must be a Python >=3.11 version")
              parts = tuple(int(p) for p in raw.split("."))
              if sys.version_info[:len(parts)] != parts:
                  raise SystemExit("Running Python does not match AIFLOW_PYTHON_VERSION")
          if sys.version_info < (3, 11) or sys.version_info.releaselevel != "final":
              raise SystemExit("A final Python >=3.11 interpreter is required")'
          spec=$(python -I -c 'import os, re
          from pathlib import Path
          raw = os.environ.get("AIFLOW_WHEEL_PATH", "")
          if not raw:
              print("aiflow")
              raise SystemExit(0)
          if any(ch.isspace() for ch in raw) or raw.startswith("-") or "file:" in raw.lower():
              raise SystemExit(
                  "AIFLOW_WHEEL_PATH must be a trusted spec, https URL, or external archive"
              )
          if raw.startswith("https://"):
              print(raw)
              raise SystemExit(0)
          pkg_re = re.compile(
              r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._,-]+\])?"
              r"([=<>!~]=?[A-Za-z0-9._*+-]+(,[=<>!~]=?[A-Za-z0-9._*+-]+)*)?$"
          )
          if pkg_re.fullmatch(raw) and not raw.endswith((".whl", ".tar.gz", ".zip")):
              print(raw)
              raise SystemExit(0)
          cand = Path(raw)
          if not cand.is_absolute():
              raise SystemExit("AIFLOW_WHEEL_PATH local path must be absolute and external")
          resolved = cand.resolve(strict=True)
          ws = Path(os.environ["WORKSPACE_ROOT"]).resolve()
          bad_local = (
              not resolved.is_file()
              or not resolved.name.endswith((".whl", ".tar.gz"))
              or resolved.is_relative_to(ws)
          )
          if bad_local:
              raise SystemExit("AIFLOW_WHEEL_PATH must point to an external .whl or .tar.gz")
          print(str(resolved))')
          venv_dir="$RUNNER_TEMP/aiflow-venv"
          python -I -m venv "$venv_dir"
          (
            cd "$RUNNER_TEMP"
            "$venv_dir/bin/python" -I -m pip install --upgrade pip
            "$venv_dir/bin/python" -I -m pip install -- "$spec"
          )
          echo "spec=$spec" >> "$GITHUB_OUTPUT"
          echo "python=$venv_dir/bin/python" >> "$GITHUB_OUTPUT"

      - name: Resolve task and attach PR head branch
        id: task
        env:
          AI_FLOW_TASK_ID: ${{ vars.AI_FLOW_TASK_ID }}
          AIFLOW_PYTHON: ${{ steps.verifier.outputs.python }}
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
          merge_bases=$(git merge-base --all "$BASE_SHA" "$HEAD_SHA")
          test "$(printf '%s\n' "$merge_bases" | grep -Ec '^[0-9a-f]{40}$')" -eq 1
          test "$(printf '%s\n' "$merge_bases" | wc -l)" -eq 1
          fork_sha="$merge_bases"
          task_id=$(git diff --no-renames --ignore-submodules=none \
            --name-only -z "$fork_sha" "$HEAD_SHA" -- .ai/tasks/ \
            | "$AIFLOW_PYTHON" -I -c 'import os, re, sys
          pat = re.compile(r"^TASK-[0-9]{4,}$")
          found_set = set()
          for p in sys.stdin.buffer.read().decode("utf-8").split(chr(0)):
              if not p:
                  continue
              if chr(92) in p:
                  raise SystemExit("Ambiguous backslash in Git path")
              parts = p.split("/")
              bad_part = (
                  len(parts) < 3
                  or parts[0] != ".ai"
                  or parts[1] != "tasks"
                  or not pat.fullmatch(parts[2])
              )
              if bad_part:
                  raise SystemExit("Unexpected path under .ai/tasks/")
              found_set.add(parts[2])
          found = sorted(found_set)
          explicit = os.environ.get("AI_FLOW_TASK_ID", "").strip()
          if explicit:
              if not pat.fullmatch(explicit):
                  raise SystemExit("AI_FLOW_TASK_ID is invalid")
              if found and set(found) != {explicit}:
                  raise SystemExit("AI_FLOW_TASK_ID conflicts with changed task directories")
              print(explicit)
          elif len(found) == 1:
              print(found[0])
          else:
              raise SystemExit("PR must identify exactly one task directory")')
          task_state=$("$AIFLOW_PYTHON" -I -m aiflow status "$task_id" --format json \
            | "$AIFLOW_PYTHON" -I -c \
              'import json, sys; print(json.load(sys.stdin)["current_state"])')
          echo "task_id=$task_id" >> "$GITHUB_OUTPUT"
          echo "task_state=$task_state" >> "$GITHUB_OUTPUT"

      - name: Validate task artifacts
        env:
          AIFLOW_PYTHON: ${{ steps.verifier.outputs.python }}
          TASK_ID: ${{ steps.task.outputs.task_id }}
        shell: bash
        run: |
          set -euo pipefail
          "$AIFLOW_PYTHON" -I -m aiflow validate "$TASK_ID"

      - name: Verify post-merge task closeout
        if: steps.task.outputs.task_state == 'MERGED'
        env:
          AIFLOW_PYTHON: ${{ steps.verifier.outputs.python }}
          BASE_SHA: ${{ github.event.pull_request.base.sha }}
          HEAD_SHA: ${{ github.event.pull_request.head.sha }}
          TASK_ID: ${{ steps.task.outputs.task_id }}
        shell: bash
        run: |
          set -euo pipefail
          "$AIFLOW_PYTHON" -I -m aiflow.closeout_check \
            --base "$BASE_SHA" \
            --head "$HEAD_SHA" \
            --task "$TASK_ID" \
            --reject-other-paths

      - name: Verify PR implementation range
        if: steps.task.outputs.task_state != 'MERGED'
        env:
          AIFLOW_PYTHON: ${{ steps.verifier.outputs.python }}
          BASE_SHA: ${{ github.event.pull_request.base.sha }}
          HEAD_SHA: ${{ github.event.pull_request.head.sha }}
          TASK_ID: ${{ steps.task.outputs.task_id }}
        shell: bash
        run: |
          set -euo pipefail
          "$AIFLOW_PYTHON" -I -m aiflow.closeout_check \
            --implementation-range \
            --base "$BASE_SHA" \
            --head "$HEAD_SHA" \
            --task "$TASK_ID"

  ai-flow-verify:
    needs: ai-flow-preflight
    if: needs.ai-flow-preflight.outputs.task_state != 'MERGED'
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
          ref: ${{ github.event.pull_request.head.sha }}

      - uses: actions/setup-python@v7
        with:
          python-version: ${{ vars.AIFLOW_PYTHON_VERSION || '3.11' }}

      - name: Attach PR head branch
        env:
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

      - name: Install target repository dependencies
        env:
          AIFLOW_INSTALL_SPEC: ${{ needs.ai-flow-preflight.outputs.aiflow_spec }}
          AIFLOW_PYTHON_VERSION: ${{ vars.AIFLOW_PYTHON_VERSION }}
        shell: bash
        run: |
          set -euo pipefail
          python -I -c 'import os, re, sys
          raw = os.environ.get("AIFLOW_PYTHON_VERSION", "")
          if raw:
              if any(ch.isspace() for ch in raw) or not re.fullmatch(
                  r"3\.(?:1[1-9]|[2-9][0-9])(?:\.(?:0|[1-9][0-9]*))?", raw
              ):
                  raise SystemExit("AIFLOW_PYTHON_VERSION must be a Python >=3.11 version")
              parts = tuple(int(p) for p in raw.split("."))
              if sys.version_info[:len(parts)] != parts:
                  raise SystemExit("Running Python does not match AIFLOW_PYTHON_VERSION")
          if sys.version_info < (3, 11) or sys.version_info.releaselevel != "final":
              raise SystemExit("A final Python >=3.11 interpreter is required")'
          python -m pip install --upgrade pip
          install_mode=$(python -I -c 'import os, re, stat, tomllib
          p = "pyproject.toml"
          try:
              st = os.lstat(p)
              reparse = getattr(st, "st_file_attributes", 0) & getattr(
                  stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
              )
              if not stat.S_ISREG(st.st_mode) or reparse:
                  raise SystemExit("pyproject.toml must be a regular file")
              flags = (
                  os.O_RDONLY
                  | getattr(os, "O_NOFOLLOW", 0)
                  | getattr(os, "O_BINARY", 0)
              )
              fd = os.open(p, flags)
              try:
                  if not stat.S_ISREG(os.fstat(fd).st_mode):
                      raise SystemExit("pyproject.toml must be a regular file")
              except BaseException:
                  os.close(fd)
                  raise
              with os.fdopen(fd, "rb") as fh:
                  raw_bytes = fh.read()
              data = tomllib.loads(raw_bytes.decode("utf-8"))
          except (OSError, UnicodeError, tomllib.TOMLDecodeError) as err:
              raise SystemExit(f"Unable to read pyproject.toml: {err}") from err
          if not isinstance(data, dict):
              raise SystemExit("pyproject.toml must decode to a TOML table")
          def find_dev(table, section):
              if table is None:
                  return False
              if not isinstance(table, dict):
                  raise SystemExit(f"[{section}] must be a TOML table")
              hits = [k for k in table if re.sub(r"[-_.]+", "-", k).lower() == "dev"]
              if len(hits) > 1:
                  raise SystemExit(f"Duplicate normalized dev entry in [{section}]")
              if not hits:
                  return False
              if not isinstance(table[hits[0]], list):
                  raise SystemExit(f"[{section}].{hits[0]} must be a list")
              return True
          proj = data.get("project")
          if proj is not None and not isinstance(proj, dict):
              raise SystemExit("[project] must be a TOML table")
          has_extra = find_dev(
              proj.get("optional-dependencies") if isinstance(proj, dict) else None,
              "project.optional-dependencies",
          )
          has_group = find_dev(data.get("dependency-groups"), "dependency-groups")
          if has_extra and has_group:
              print("both")
          elif has_group:
              print("group")
          elif has_extra:
              print("extra")
          else:
              print("none")')
          case "$install_mode" in
            both)
              python -m pip install -e ".[dev]" --group dev
              ;;
            group)
              python -m pip install -e . --group dev
              ;;
            extra)
              python -m pip install -e ".[dev]"
              ;;
            none)
              python -m pip install -e .
              ;;
            *)
              echo "Unexpected install mode: $install_mode" >&2
              exit 1
              ;;
          esac
          (
            cd "$RUNNER_TEMP"
            python -m pip install -- "$AIFLOW_INSTALL_SPEC"
          )

      - name: Run portable CI verification
        env:
          TASK_ID: ${{ needs.ai-flow-preflight.outputs.task_id }}
          TMPDIR: ${{ runner.temp }}
        shell: bash
        run: |
          set -euo pipefail
          mkdir -p "$RUNNER_TEMP/aiflow"
          python -I -m aiflow verify "$TASK_ID" \
            --ci \
            --ci-run-dir "$RUNNER_TEMP/aiflow" \
            --output "$RUNNER_TEMP/aiflow/evidence.json"

      - name: Upload CI verification evidence
        uses: actions/upload-artifact@v4
        with:
          name: aiflow-ci-evidence
          path: ${{ runner.temp }}/aiflow/evidence.json
          if-no-files-found: error
          retention-days: 1

  ai-flow-gate:
    needs:
      - ai-flow-preflight
      - ai-flow-verify
    if: always()
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - name: Enforce upstream job verdicts
        env:
          PREFLIGHT_RESULT: ${{ needs.ai-flow-preflight.result }}
          VERIFY_RESULT: ${{ needs.ai-flow-verify.result }}
          TASK_STATE: ${{ needs.ai-flow-preflight.outputs.task_state }}
        shell: bash
        run: |
          set -euo pipefail
          test "$PREFLIGHT_RESULT" = "success"
          test -n "$TASK_STATE"
          if [ "$TASK_STATE" = "MERGED" ]; then
            test "$VERIFY_RESULT" = "skipped"
          else
            test "$VERIFY_RESULT" = "success"
          fi

      - uses: actions/checkout@v7
        if: needs.ai-flow-preflight.outputs.task_state != 'MERGED'
        with:
          fetch-depth: 0
          ref: ${{ github.event.pull_request.head.sha }}

      - uses: actions/setup-python@v7
        if: needs.ai-flow-preflight.outputs.task_state != 'MERGED'
        with:
          python-version: ${{ vars.AIFLOW_PYTHON_VERSION || '3.11' }}

      - name: Attach PR head branch
        if: needs.ai-flow-preflight.outputs.task_state != 'MERGED'
        env:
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

      - name: Install trusted aiflow verifier
        id: verifier
        if: needs.ai-flow-preflight.outputs.task_state != 'MERGED'
        env:
          AIFLOW_PYTHON_VERSION: ${{ vars.AIFLOW_PYTHON_VERSION }}
          AIFLOW_WHEEL_PATH: ${{ vars.AIFLOW_WHEEL_PATH }}
          WORKSPACE_ROOT: ${{ github.workspace }}
        shell: bash
        run: |
          set -euo pipefail
          python -I -c 'import os, re, sys
          raw = os.environ.get("AIFLOW_PYTHON_VERSION", "")
          if raw:
              if any(ch.isspace() for ch in raw) or not re.fullmatch(
                  r"3\.(?:1[1-9]|[2-9][0-9])(?:\.(?:0|[1-9][0-9]*))?", raw
              ):
                  raise SystemExit("AIFLOW_PYTHON_VERSION must be a Python >=3.11 version")
              parts = tuple(int(p) for p in raw.split("."))
              if sys.version_info[:len(parts)] != parts:
                  raise SystemExit("Running Python does not match AIFLOW_PYTHON_VERSION")
          if sys.version_info < (3, 11) or sys.version_info.releaselevel != "final":
              raise SystemExit("A final Python >=3.11 interpreter is required")'
          spec=$(python -I -c 'import os, re
          from pathlib import Path
          raw = os.environ.get("AIFLOW_WHEEL_PATH", "")
          if not raw:
              print("aiflow")
              raise SystemExit(0)
          if any(ch.isspace() for ch in raw) or raw.startswith("-") or "file:" in raw.lower():
              raise SystemExit(
                  "AIFLOW_WHEEL_PATH must be a trusted spec, https URL, or external archive"
              )
          if raw.startswith("https://"):
              print(raw)
              raise SystemExit(0)
          pkg_re = re.compile(
              r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._,-]+\])?"
              r"([=<>!~]=?[A-Za-z0-9._*+-]+(,[=<>!~]=?[A-Za-z0-9._*+-]+)*)?$"
          )
          if pkg_re.fullmatch(raw) and not raw.endswith((".whl", ".tar.gz", ".zip")):
              print(raw)
              raise SystemExit(0)
          cand = Path(raw)
          if not cand.is_absolute():
              raise SystemExit("AIFLOW_WHEEL_PATH local path must be absolute and external")
          resolved = cand.resolve(strict=True)
          ws = Path(os.environ["WORKSPACE_ROOT"]).resolve()
          bad_local = (
              not resolved.is_file()
              or not resolved.name.endswith((".whl", ".tar.gz"))
              or resolved.is_relative_to(ws)
          )
          if bad_local:
              raise SystemExit("AIFLOW_WHEEL_PATH must point to an external .whl or .tar.gz")
          print(str(resolved))')
          venv_dir="$RUNNER_TEMP/aiflow-venv"
          python -I -m venv "$venv_dir"
          (
            cd "$RUNNER_TEMP"
            "$venv_dir/bin/python" -I -m pip install --upgrade pip
            "$venv_dir/bin/python" -I -m pip install -- "$spec"
          )
          echo "spec=$spec" >> "$GITHUB_OUTPUT"
          echo "python=$venv_dir/bin/python" >> "$GITHUB_OUTPUT"

      - name: Download CI verification evidence
        if: needs.ai-flow-preflight.outputs.task_state != 'MERGED'
        uses: actions/download-artifact@v4
        with:
          name: aiflow-ci-evidence
          path: ${{ runner.temp }}/aiflow-artifact

      - name: Evaluate AI Flow merge gate
        if: needs.ai-flow-preflight.outputs.task_state != 'MERGED'
        env:
          AIFLOW_PYTHON: ${{ steps.verifier.outputs.python }}
          TASK_ID: ${{ needs.ai-flow-preflight.outputs.task_id }}
        shell: bash
        run: |
          set -euo pipefail
          ev="$RUNNER_TEMP/aiflow-artifact/evidence.json"
          test -f "$ev"
          test ! -L "$ev"
          "$AIFLOW_PYTHON" -I -m aiflow.closeout_check \
            --verify-evidence \
            --task "$TASK_ID" \
            --evidence "$ev"
          "$AIFLOW_PYTHON" -I -m aiflow gate "$TASK_ID" \
            --evidence "$ev" \
            --format json
"""


def _fail(reason: str, detail: str | None = None, /, **details: Any) -> NoReturn:
    raise _i.init_error(reason, detail, details=details or None)


def _cjson(v: object) -> bytes:
    return _i.canonical_json_bytes(v, max_bytes=None)


def _sha(b: bytes) -> str:
    return _i.sha256_hex(b)


_MAX_RES = 4 * 1024 * 1024
_AG, _CI, _rbf = AGENTS_FILENAME, CI_WORKFLOW_RELATIVE_PATH, _i.read_bounded_file


def _attestation(reviewer: str) -> dict[str, Any]:
    return {"reviewer": reviewer, "self_generated": True, "independent_approval": False}


def _un_res(status: str, dry_run: bool, **kw: Any) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "kind": "aiflow-init-uninstall",
        "status": status,
        "dry_run": dry_run,
        "has_history": False,
        "purged_history": False,
        "preserved": [],
        "blocked_reasons": [],
        **kw,
    }


def _ls(d: Path, limit: int = 10_000) -> list[Path]:
    return _i.scandir_entries(d, limit, with_detail=True)


def _uniq(items: Sequence[str]) -> list[str]:
    return sorted(dict.fromkeys(items))


def _block(reasons: list[dict[str, Any]], code: str, msg: str, paths: list[str]) -> None:
    reasons.append({"code": code, "message": msg, "paths": paths})


def _find_case_entry(parent: Path, exact: str) -> Path | None:
    hits = [e for e in _ls(parent) if e.name.casefold() == exact.casefold()]
    if not hits:
        return None
    if len(hits) != 1 or hits[0].name != exact:
        _fail(
            "INSTALLATION_CASE_CONFLICT",
            f"case-conflicting entry for '{exact}'",
            expected=exact,
            found=sorted(e.name for e in hits),
        )
    return hits[0]


def _check_scan_limit(count: int, label: str) -> None:
    if count > MAX_PURGE_ENTRIES:
        _fail(
            "INVENTORY_TOO_LARGE",
            f"{label} exceeded {MAX_PURGE_ENTRIES} entries",
            limit=MAX_PURGE_ENTRIES,
        )


def _is_ignored_dir(name: str) -> bool:
    return name in _IGNORED_SCAN_DIRS or name.startswith(".") or name.endswith(".egg-info")


def _has_py_files(directory: Path) -> bool:
    validate_plain_path(directory, directory=True)
    stack, scanned = [directory], 0
    while stack:
        for e in _ls(stack.pop()):
            scanned += 1
            _check_scan_limit(scanned, "source directory scan")
            info = validate_plain_path(e)
            if stat.S_ISDIR(info.st_mode):
                if not _is_ignored_dir(e.name):
                    stack.append(e)
            elif e.suffix == ".py":
                return True
    return False


def _existing_py_dir(root: Path, rel: str) -> tuple[str, tuple[int, int]] | None:
    try:
        val = validate_source_domain(rel)
    except ValueError:
        return None
    cur, parts = root, []
    for part in val.split("/"):
        validate_plain_path(cur, directory=True)
        entries = _ls(cur)
        exact = [e for e in entries if e.name == part]
        folded = [e for e in entries if e.name.casefold() == part.casefold()]
        hit = exact[0] if exact else (folded[0] if len(folded) == 1 else None)
        if hit is None:
            return None
        cur = hit
        parts.append(hit.name)
    info = validate_plain_path(cur)
    if not stat.S_ISDIR(info.st_mode) or not _has_py_files(cur):
        return None
    return "/".join(parts), (info.st_dev, info.st_ino)


def _resolve_item_dir(root: Path, item: str) -> str | None:
    cleaned = item.strip()
    if "/" in cleaned or "\\" in cleaned:
        found = _existing_py_dir(root, cleaned)
        return None if found is None else found[0]
    norm = _PKG_NORM.sub("_", cleaned).lower()
    if not norm:
        return None
    probes = [f"src/{norm}", f"lib/{norm}", norm] + (
        [cleaned] if cleaned and cleaned != norm else []
    )
    cands, seen = [], set()
    for rel in probes:
        found = _existing_py_dir(root, rel)
        if found is not None and found[1] not in seen:
            seen.add(found[1])
            cands.append(found[0])
    if len(cands) > 1:
        _fail(
            "PYTHON_LAYOUT_AMBIGUOUS", f"multiple dirs match '{item}'", item=item, candidates=cands
        )
    return cands[0] if cands else None


def _ambiguous(msg: str, **details: Any) -> AiflowError:
    return _i.init_error(
        "PYTHON_LAYOUT_AMBIGUOUS", f"{msg}; pass --cov-target and --source", details=details
    )


def _finalize_layout(cov: str, srcs: list[str], kind: str) -> dict[str, Any]:
    try:
        return {
            "cov_target": validate_coverage_target(cov),
            "sources": [validate_source_domain(s) for s in srcs],
            "detection_source": kind,
        }
    except ValueError as err:
        raise _ambiguous(
            f"invalid detected Python layout ({cov!r})", cov_target=cov, sources=srcs
        ) from err


def _read_pyproject(root: Path) -> dict[str, Any]:
    try:
        parsed = tomllib.loads(
            _i.read_bounded_file(root / "pyproject.toml", _i.MAX_JSON_BYTES).decode()
        )
    except AiflowError as err:
        if err.code != "INITIALIZATION_PATH_UNAVAILABLE":
            raise
        raise _i.init_error(
            "TARGET_PROFILE_UNSUPPORTED",
            "missing pyproject.toml",
            details={"reason": "pyproject_missing"},
        ) from err
    except (ValueError, UnicodeError) as err:
        raise _i.init_error(
            "TARGET_PROFILE_UNSUPPORTED",
            "invalid pyproject.toml",
            details={"reason": "pyproject_invalid"},
        ) from err
    if not isinstance(parsed, dict):
        _fail(
            "TARGET_PROFILE_UNSUPPORTED",
            "pyproject.toml must be a table",
            reason="pyproject_invalid",
        )
    return parsed


def _coverage_config_layout(root: Path, pp: Mapping[str, Any]) -> dict[str, Any] | None:
    tool = pp.get("tool")
    cov = tool.get("coverage") if isinstance(tool, Mapping) else None
    run = cov.get("run") if isinstance(cov, Mapping) else None
    srcs = run.get("source") if isinstance(run, Mapping) else None
    if not isinstance(srcs, list) or not srcs:
        return None
    if not all(isinstance(i, str) and i.strip() for i in srcs):
        raise _ambiguous(
            "invalid [tool.coverage.run].source entries", reason="coverage_config_invalid"
        )
    mapped: list[str] = []
    for entry in srcs:
        if (rd := _resolve_item_dir(root, entry)) is None:
            raise _ambiguous(f"unmapped [tool.coverage.run].source entry '{entry}'", entry=entry)
        if rd not in mapped:
            mapped.append(rd)
    if len(srcs) > 1 or len(mapped) > 1:
        raise _ambiguous("[tool.coverage.run].source defines multiple targets", candidates=mapped)
    try:
        cand = validate_coverage_target(srcs[0].strip())
    except ValueError:
        cand = mapped[0]
    return _finalize_layout(cand, mapped, "coverage_config")


def detect_python_layout(
    root: Path, *, cov_target: str | None = None, sources: Sequence[str] | None = None
) -> dict[str, Any]:
    """Resolve Python coverage target and source directories for an external repository."""
    validate_plain_path(root, directory=True)
    exp_srcs = list(sources) if sources else []
    val_cov = (
        _i.normalize_cov_target(cov_target, with_detail=True) if cov_target is not None else None
    )
    if exp_srcs:
        res = _i.normalize_source_domains(exp_srcs, with_detail=True)
        for rel in res:
            if _existing_py_dir(root, rel) is None:
                _fail("PYTHON_SOURCE_INVALID", f"missing Python directory '{rel}'", source=rel)
        if val_cov is not None:
            return {"cov_target": val_cov, "sources": res, "detection_source": "explicit"}
        if len(res) != 1:
            raise _ambiguous("multiple --source directories require --cov-target", sources=res)
        return _finalize_layout(res[0], res, "explicit_sources")
    if val_cov is not None:
        if (mapped := _resolve_item_dir(root, val_cov)) is None:
            raise _ambiguous(f"cannot resolve --cov-target '{val_cov}'", cov_target=val_cov)
        return {
            "cov_target": val_cov,
            "sources": [mapped],
            "detection_source": "explicit_cov_target",
        }
    pp = _read_pyproject(root)
    pt = pp.get("project")
    if pt is not None and not isinstance(pt, Mapping):
        _fail(
            "TARGET_PROFILE_UNSUPPORTED",
            "[project] must be a TOML table",
            reason="pyproject_invalid",
        )
    if (cl := _coverage_config_layout(root, pp)) is not None:
        return cl
    pname = pt.get("name") if isinstance(pt, Mapping) else None
    if isinstance(pname, str) and pname.strip():
        if (bn := _resolve_item_dir(root, pname)) is not None:
            return _finalize_layout(bn, [bn], "project_name")
    sdir, cands = root / "src", []
    if os.path.lexists(sdir) and stat.S_ISDIR(validate_plain_path(sdir).st_mode):
        cands = [
            f"src/{e.name}"
            for e in sorted(_ls(sdir), key=lambda p: p.name)
            if not _is_ignored_dir(e.name)
            and stat.S_ISDIR(validate_plain_path(e).st_mode)
            and _has_py_files(e)
        ]
    if len(cands) == 1:
        return _finalize_layout(cands[0], cands, "src_single_package")
    raise _ambiguous("could not uniquely detect Python layout", candidates=cands)


def render_managed_agents_block() -> str:
    """Return the canonical managed AGENTS.md block with embedded content SHA-256."""
    dig = _sha(MANAGED_AGENTS_BODY.encode("utf-8"))
    return (
        f"<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256={dig} -->\n"
        f"{MANAGED_AGENTS_BODY}{AGENTS_END_MARKER}\n"
    )


def render_managed_ci_workflow() -> bytes:
    """Return the canonical external Python CI workflow with embedded content SHA-256."""
    body = EXTERNAL_PYTHON_CI_BODY.encode("utf-8")
    hdr = (
        "# Managed by aiflow init install "
        f"(template: external-python-ci-v1, sha256: {_sha(body)})\n"
    )
    return hdr.encode("utf-8") + body


def _inspect_agents_file(root: Path) -> dict[str, Any]:
    existing = _find_case_entry(root, AGENTS_FILENAME)
    if existing is None:
        return {"status": "absent", "path": AGENTS_FILENAME}
    validate_plain_path(existing, directory=False)
    raw = _i.read_bounded_file(existing, _i.MAX_JSON_BYTES)
    try:
        text = raw.decode()
    except UnicodeError as err:
        raise _i.init_error(
            "MANAGED_FILE_INVALID",
            "AGENTS.md is not valid UTF-8",
            details={"path": AGENTS_FILENAME},
        ) from err
    nl = "\r\n" if "\r\n" in text else "\n"
    norm = text.replace("\r\n", "\n")
    trail = norm.endswith("\n")
    lines = norm.split("\n")[:-1] if trail else norm.split("\n")
    begins = [i for i, ln in enumerate(lines) if ln.startswith(AGENTS_BEGIN_PREFIX)]
    ends = [i for i, ln in enumerate(lines) if ln == AGENTS_END_MARKER]
    if not begins and not ends:
        return {
            "status": "unmanaged",
            "path": AGENTS_FILENAME,
            "raw": raw,
            "text": text,
            "newline": nl,
        }
    if len(begins) != 1 or len(ends) != 1 or begins[0] >= ends[0]:
        return {"status": "corrupted", "path": AGENTS_FILENAME}
    bi, ei = begins[0], ends[0]
    m = AGENTS_BEGIN_PATTERN.fullmatch(lines[bi])
    if m is None:
        return {"status": "corrupted", "path": AGENTS_FILENAME}
    blines = lines[bi + 1 : ei]
    btxt = ("\n".join(blines) + "\n") if blines else ""
    status = "unmodified" if _sha(btxt.encode()) == m.group(1) else "modified"
    before, after = lines[:bi], lines[ei + 1 :]
    while before and before[-1] == "" and not after:
        before.pop()
    while after and after[0] == "" and not before:
        after.pop(0)
    if before and after and before[-1] == "" and after[0] == "":
        after.pop(0)
    sfx, rem = nl if trail else "", [*before, *after]
    rem_b = (nl.join(rem) + sfx).encode() if any(ln.strip() for ln in rem) else None
    new_blk = render_managed_agents_block().rstrip("\n").split("\n")
    upg = (nl.join([*lines[:bi], *new_blk, *lines[ei + 1 :]]) + sfx).encode()
    return {
        "status": status,
        "path": AGENTS_FILENAME,
        "raw": raw,
        "remaining_bytes": rem_b,
        "upgraded_bytes": upg,
    }


def _inspect_ci_file(root: Path) -> dict[str, Any]:
    cur = root
    for name, is_dir in (
        (".github", True),
        ("workflows", True),
        ("ai-flow-python-gate.yml", False),
    ):
        if (entry := _find_case_entry(cur, name)) is None:
            return {"status": "absent", "path": CI_WORKFLOW_RELATIVE_PATH}
        validate_plain_path(entry, directory=is_dir)
        cur = entry
    raw = _i.read_bounded_file(cur, _i.MAX_JSON_BYTES)
    try:
        norm = raw.decode().replace("\r\n", "\n")
    except UnicodeError:
        return {"status": "unmanaged", "path": CI_WORKFLOW_RELATIVE_PATH}
    first, sep, body = norm.partition("\n")
    if not first.startswith(CI_HEADER_PREFIX):
        return {"status": "unmanaged", "path": CI_WORKFLOW_RELATIVE_PATH}
    m = CI_HEADER_PATTERN.fullmatch(first)
    if m is None or not sep:
        return {"status": "corrupted", "path": CI_WORKFLOW_RELATIVE_PATH}
    st = "unmodified" if _sha(body.encode()) == m.group(1) else "modified"
    return {
        "status": st,
        "path": CI_WORKFLOW_RELATIVE_PATH,
        "raw": raw,
        "normalized_bytes": norm.encode(),
    }


def _repo_path(root: Path, rel: str, verb: str) -> Path:
    p = root / rel
    if not p.resolve().is_relative_to(root.resolve()):
        raise _i.init_error("PATH_TYPE", f"refusing to {verb} path outside repository: '{rel}'")
    return p


def _write_new_exclusive(path: Path, data: bytes) -> None:
    validate_plain_path(path.parent, directory=True)
    try:
        with open(path, "xb") as s:
            s.write(data)
            s.flush()
            os.fsync(s.fileno())
    except FileExistsError as err:
        raise _i.init_error(
            "MANAGED_FILE_CONFLICT",
            f"refusing to overwrite '{path.name}'",
            details={"path": path.name},
        ) from err
    except OSError as err:
        raise _i.init_error("WRITE_FAILED", f"failed to write '{path.name}'") from err


def _atomic_replace_file(path: Path, data: bytes) -> None:
    validate_plain_path(path, directory=False)
    fd, tmp_name = tempfile.mkstemp(prefix=".aiflow-tmp-", dir=path.parent)
    tmp_p = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as s:
            s.write(data)
            s.flush()
            os.fsync(s.fileno())
        validate_plain_path(path, directory=False)
        os.replace(tmp_p, path)
    except Exception as err:
        if os.path.lexists(tmp_p):
            try:
                os.unlink(tmp_p)
            except OSError:
                pass
        if isinstance(err, AiflowError):
            raise
        raise _i.init_error("WRITE_FAILED", f"failed to update '{path.name}'") from err


@contextmanager
def _staged_policy_dir(
    root: Path,
    profile: str,
    bundle_root: Path | None,
    policy_directory: Path | None,
    cov_target: str | None,
    sources: Sequence[str] | None,
) -> Iterator[tuple[dict[str, Any] | None, Path | None]]:
    with ExitStack() as stack:
        if profile == _i.PROFILE and policy_directory is None:
            layout = detect_python_layout(root, cov_target=cov_target, sources=sources)
            troot = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="aiflow-init-")))
            if troot.resolve().is_relative_to(root.resolve()):
                _fail(
                    "TEMP_DIR_INSIDE_TARGET",
                    "temp dir inside target repo; set TMPDIR outside",
                    reason="temp_dir_inside_target",
                )
            rdir = troot / "policy"
            _i.render_python_policy(
                rdir,
                cov_target=layout["cov_target"],
                sources=layout["sources"],
                bundle_root=bundle_root,
            )
            yield layout, rdir
        else:
            yield None, policy_directory


def _apply_managed_agents(root: Path, pre: Mapping[str, Any]) -> dict[str, str]:
    blk, tgt = render_managed_agents_block(), root / AGENTS_FILENAME
    if pre["status"] == "absent":
        _write_new_exclusive(tgt, blk.encode("utf-8"))
        return {"path": AGENTS_FILENAME, "action": "created"}
    if _i.read_bounded_file(tgt, _i.MAX_JSON_BYTES) != pre["raw"]:
        _fail("READ_CHANGED", "AGENTS.md changed during initialization", path=AGENTS_FILENAME)
    nl, cur = pre["newline"], pre["text"]
    sep = "" if (not cur or cur.endswith(nl + nl)) else (nl if cur.endswith(nl) else nl + nl)
    _atomic_replace_file(tgt, (cur + sep + blk.replace("\n", nl)).encode("utf-8"))
    return {"path": AGENTS_FILENAME, "action": "appended"}


def _apply_managed_ci(root: Path) -> dict[str, str]:
    cur = root
    for part, label in ((".github", ".github"), ("workflows", ".github/workflows")):
        cur = cur / part
        if not os.path.lexists(cur):
            try:
                os.mkdir(cur)
            except OSError as err:
                raise _i.init_error("WRITE_FAILED", f"failed to create '{label}'") from err
        validate_plain_path(cur, directory=True)
    _write_new_exclusive(cur / "ai-flow-python-gate.yml", render_managed_ci_workflow())
    return {"path": CI_WORKFLOW_RELATIVE_PATH, "action": "created"}


def _marker_corruption_reasons(
    ag: Mapping[str, Any], ci: Mapping[str, Any]
) -> list[dict[str, Any]]:
    reasons: list[dict[str, Any]] = []
    if ag["status"] == "corrupted":
        _block(
            reasons,
            "agents_markers_corrupted",
            "AGENTS.md has corrupted AI Flow markers",
            [AGENTS_FILENAME],
        )
    if ci["status"] == "corrupted":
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
    if not any(e.name.casefold() in _MANAGED_INIT_MARKERS for e in _ls(ai_dir, limit=1024)):
        _fail(
            "UNMANAGED_INSTALLATION",
            ".ai/ has no aiflow init metadata markers; refusing",
            path=".ai",
            reason="unmanaged_ai_directory",
        )
    found = _i.scan_ai_tree(
        root,
        allow_history=True,
        enforce_case=enforce_case,
        include_runtime_dirs=not enforce_case,
        max_entries=MAX_PURGE_ENTRIES,
        max_dir_entries=1024,
        plain_validator=validate_plain_path,
    )
    dirs = {r for r in found if r in _i.DIRECTORIES}
    files = {r: p for r, p in found.items() if r in _i.MANAGED_AI_FILES}
    hist = [
        (r, p)
        for r, p in sorted(found.items())
        if r.startswith(".ai/")
        and Path(r).parent == Path(".ai")
        and Path(r).name in _i.RUNTIME_DIRECTORIES
        and (enforce_case or p.is_dir())
    ]
    hnames = {r for r, _ in hist}
    unk = [
        r
        for r in found
        if r not in _i.DIRECTORIES and r not in _i.MANAGED_AI_FILES and r not in hnames
    ]
    return ai_dir, dirs, files, hist, unk


def _validate_manage_options(
    reviewer: str,
    profile: str | None,
    pdir: Path | None,
    cov: str | None,
    srcs: Sequence[str] | None,
    *,
    require_profile: bool,
    with_ci: bool = False,
) -> tuple[str, bool]:
    val_rev = _i.validate_reviewer_label(reviewer, detail="invalid reviewer label")
    if require_profile or profile is not None:
        _i.validate_supported_profile(profile)
    has_py = cov is not None or bool(srcs)
    if with_ci and profile != _i.PROFILE:
        _fail(
            "CI_PROFILE_UNSUPPORTED", f"--with-ci requires profile '{_i.PROFILE}'", profile=profile
        )
    if has_py and (pdir is not None or (profile is not None and profile != _i.PROFILE)):
        kw = (
            {"profile": profile}
            if profile is not None
            else {"reason": "conflicting_policy_options"}
        )
        _fail(
            "OPTIONS_CONFLICT",
            "--cov-target/--source cannot combine with --policy-candidate-root "
            "or non-Python profile",
            **kw,
        )
    if profile in _i.NODE_PROFILES and pdir is None:
        _fail(
            "NODE_POLICY_REQUIRED", "Node profiles require --policy-candidate-root", profile=profile
        )
    return val_rev, has_py


def install_initialization(
    target: Path,
    *,
    profile: str = _i.PROFILE,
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
    val_rev, _ = _validate_manage_options(
        reviewer,
        profile,
        policy_directory,
        cov_target,
        sources,
        require_profile=True,
        with_ci=with_ci,
    )
    root = resolve_initialization_root(Path(target))
    extras_plan: list[dict[str, str]] = []
    agents_st: dict[str, Any] | None = None
    if with_agents:
        agents_st = _inspect_agents_file(root)
        st_a = agents_st["status"]
        if st_a not in {"absent", "unmanaged"}:
            _fail(
                "MANAGED_FILE_CONFLICT",
                "AGENTS.md already has an AI Flow managed block",
                path=_AG,
                status=st_a,
            )
        extras_plan.append({"path": _AG, "action": "create" if st_a == "absent" else "append"})
    if with_ci:
        ci_st = _inspect_ci_file(root)
        if ci_st["status"] != "absent":
            _fail(
                "MANAGED_FILE_CONFLICT", f"{_CI} already exists", path=_CI, status=ci_st["status"]
            )
        extras_plan.append({"path": _CI, "action": "create"})

    with _staged_policy_dir(root, profile, bundle_root, policy_directory, cov_target, sources) as (
        py_layout,
        eff_pdir,
    ):
        prev = _i.preview_initialization(
            root, bundle_root=bundle_root, policy_directory=eff_pdir, profile=profile
        )
        planned = [
            e["path"] for e in prev["objects"] if e["type"] == "file" and e["path"] != _i.PENDING
        ]
        res = {
            "schema_version": "1.0",
            "kind": "aiflow-init-install",
            "dry_run": dry_run,
            "repository_id": prev["repository_id"],
            "profile": prev["profile"],
            "policy_version": prev["policy"]["policy_version"],
            "python_layout": py_layout,
            "review_attestation": _attestation(val_rev),
        }
        if dry_run:
            return {
                **res,
                "phase": "dry_run",
                "planned_ai_files": planned,
                "managed_extras": extras_plan,
            }
        rev_doc = _i.build_policy_review(prev, val_rev)
        applied = apply_initialization(
            root, prev, rev_doc, bundle_root=bundle_root, policy_directory=eff_pdir
        )

    applied_extras: list[dict[str, str]] = []
    if with_agents and agents_st is not None:
        applied_extras.append(_apply_managed_agents(root, agents_st))
    if with_ci:
        applied_extras.append(_apply_managed_ci(root))
    return {
        **res,
        "phase": applied["phase"],
        "installed_ai_files": planned,
        "managed_extras": applied_extras,
    }


def _read_state_for_manage(
    root: Path,
) -> tuple[bytes, dict[str, Any], str, dict[str, dict[str, Any]]]:
    sp = root / _i.STATE
    raw = _i.read_bounded_file(sp, _i.MAX_JSON_BYTES)
    st = _i.read_initialization_json(sp)
    rid, rows, _ = _i.parse_state_document(st, require_current_versions=False)
    return raw, st, rid, rows


def _parse_init_state_for_uninstall(root: Path) -> tuple[dict[str, str] | None, str | None]:
    if not os.path.lexists(root / _i.STATE):
        return None, None
    try:
        raw_st, st, rid, rows = _read_state_for_manage(root)
    except AiflowError as err:
        if err.code in {"INITIALIZATION_PATH_LINK", "INITIALIZATION_PATH_TYPE"}:
            raise
        return None, None
    if raw_st != _cjson(st) or set(rows) != set(RESOURCE_KINDS):
        return None, rid
    id_sha = _sha((rid + "\n").encode("utf-8"))
    rh = {k: str(r["sha256"]) for k, r in rows.items()}
    exp: dict[str, str] = {
        _i.STATE: _sha(raw_st),
        _i.REVIEW: st["policy_review_sha256"],
        _i.IDENTITY: id_sha,
        _i.PENDING: id_sha,
        **{f".ai/{k}": h for k, h in rh.items()},
    }
    exp[_i.COMPLETE] = _sha(
        _i.build_complete_bytes(rid, st["preview_sha256"], exp[_i.STATE], exp[_i.REVIEW], rh)
    )
    return exp, rid


def _scan_history_directory(
    root: Path, hdir: Path, *, counter: list[int]
) -> tuple[list[str], list[str]]:
    validate_plain_path(hdir, directory=True)
    files: list[str] = []
    dirs: list[str] = []
    stack: list[tuple[Path, bool]] = [(hdir, False)]
    while stack:
        cur, visited = stack.pop()
        if visited:
            dirs.append(cur.relative_to(root).as_posix())
            continue
        counter[0] += 1
        _check_scan_limit(counter[0], "history directory scan")
        stack.append((cur, True))
        for e in sorted(_ls(cur, limit=MAX_PURGE_ENTRIES), key=lambda p: p.name):
            if stat.S_ISDIR(validate_plain_path(e).st_mode):
                stack.append((e, False))
            else:
                counter[0] += 1
                _check_scan_limit(counter[0], "history directory scan")
                files.append(e.relative_to(root).as_posix())
    return files, dirs


def _safe_unlink(root: Path, rel: str) -> None:
    p = _repo_path(root, rel, "delete")
    validate_plain_path(p, directory=False)
    try:
        os.unlink(p)
    except OSError as err:
        raise _i.init_error("DELETE_FAILED", f"failed to remove file '{rel}'") from err


def _safe_rmdir_if_empty(root: Path, rel: str) -> bool:
    p = root / rel
    if not os.path.lexists(p):
        return False
    _repo_path(root, rel, "remove directory")
    validate_plain_path(p, directory=True)
    try:
        with os.scandir(p) as entries:
            if next(entries, None) is not None:
                return False
        os.rmdir(p)
    except OSError as err:
        raise _i.init_error("DELETE_FAILED", f"failed to remove directory '{rel}'") from err
    return True


def _rmdir_all(root: Path, rels: Sequence[str], out: list[str]) -> None:
    for rel in rels:
        if _safe_rmdir_if_empty(root, rel):
            out.append(rel)


def _ai_removal_order(files: Sequence[str]) -> list[str]:
    first = [p for p in (_i.IDENTITY, _i.PENDING, _i.COMPLETE) if p in files]
    last = [_i.STATE] if _i.STATE in files else []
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
    ai_dir, _, mfiles, hist_entries, unk = _scan_managed_ai(root, enforce_case=False)
    unmod: list[str] = []
    mod: list[str] = []
    hdirs: list[str] = []
    hfiles: list[str] = []
    hdirs_bu: list[str] = []
    rid: str | None = None
    corrupt_st = False

    if ai_dir is not None:
        exp_hashes, rid = _parse_init_state_for_uninstall(root)
        corrupt_st = exp_hashes is None
        cnt = [0]
        for rel, entry in hist_entries:
            hdirs.append(rel)
            hf, hd = _scan_history_directory(root, entry, counter=cnt)
            hfiles.extend(hf)
            hdirs_bu.extend(hd)
        for rel, entry in sorted(mfiles.items()):
            ok = (
                exp_hashes is not None
                and rel in exp_hashes
                and _sha(_i.read_bounded_file(entry, _MAX_RES)) == exp_hashes[rel]
            )
            (unmod if ok else mod).append(rel)

    ag, ci = _inspect_agents_file(root), _inspect_ci_file(root)
    ag_s, ci_s = ag["status"], ci["status"]
    if (
        ai_dir is None
        and ag_s not in {"unmodified", "modified", "corrupted"}
        and ci_s not in {"unmodified", "modified", "corrupted"}
    ):
        return _un_res(
            "absent", dry_run, removed_files=[], updated_files=[], removed_directories=[]
        )

    reasons = _marker_corruption_reasons(ag, ci)
    has_hist = bool(hdirs)
    if has_hist and not keep_history and not purge_history:
        _block(
            reasons,
            "history_present",
            "history exists; pass --keep-history or --purge-history",
            sorted(hdirs),
        )
    all_mod = sorted(
        [
            *mod,
            *([AGENTS_FILENAME] if ag_s == "modified" else []),
            *([CI_WORKFLOW_RELATIVE_PATH] if ci_s == "modified" else []),
        ]
    )
    if (all_mod or corrupt_st) and not force:
        _block(
            reasons,
            "modified_managed_files",
            "managed files modified or invalid; pass --force",
            all_mod or [_i.STATE],
        )
    unk_s = sorted(unk)
    if unk_s and not force and not keep_history:
        _block(
            reasons,
            "unknown_ai_objects",
            "unknown entries inside .ai/; pass --keep-history or --force",
            unk_s,
        )

    ai_rm = _ai_removal_order([*unmod, *(mod if force else [])])
    ext_rm: list[str] = []
    to_upd: list[str] = []
    pres = [*unk_s, *(sorted(hdirs) if has_hist and not purge_history else [])]
    upd_ag = ag_s == "unmodified" or (ag_s == "modified" and force)
    if upd_ag:
        (ext_rm if ag["remaining_bytes"] is None else to_upd).append(AGENTS_FILENAME)
    elif ag_s == "unmanaged":
        pres.append(AGENTS_FILENAME)
    rm_ci = ci_s == "unmodified" or (ci_s == "modified" and force)
    if rm_ci:
        ext_rm.append(CI_WORKFLOW_RELATIVE_PATH)
    elif ci_s == "unmanaged":
        pres.append(CI_WORKFLOW_RELATIVE_PATH)

    pres_s = _uniq(pres)
    if dry_run:
        w_rm = [*ai_rm, *(hfiles if purge_history else []), *ext_rm]
        ph = purge_history and has_hist and not reasons
        return _un_res(
            "blocked" if reasons else "ready",
            True,
            repository_id=rid,
            has_history=has_hist,
            purged_history=ph,
            would_remove_files=w_rm,
            would_update_files=to_upd,
            preserved=pres_s,
            blocked_reasons=reasons,
        )
    if reasons:
        msg_b = "; ".join(i["message"] for i in reasons)
        _fail(
            "UNINSTALL_BLOCKED",
            msg_b,
            blocked_reasons=reasons,
            has_history=has_hist,
            preserved=pres_s,
        )

    rm_files: list[str] = []
    upd_files: list[str] = []
    rm_dirs: list[str] = []
    for rel in ai_rm:
        if rel != _i.STATE:
            _safe_unlink(root, rel)
            rm_files.append(rel)
    if purge_history and has_hist:
        for rel in hfiles:
            _safe_unlink(root, rel)
            rm_files.append(rel)
        _rmdir_all(root, hdirs_bu, rm_dirs)
    if _i.STATE in ai_rm:
        _safe_unlink(root, _i.STATE)
        rm_files.append(_i.STATE)
    _rmdir_all(root, (".ai/schemas", ".ai/policy", ".ai/templates", ".ai"), rm_dirs)
    if upd_ag:
        ag_p = root / _AG
        if _rbf(ag_p, _i.MAX_JSON_BYTES) != ag["raw"]:
            _fail("READ_CHANGED", "AGENTS.md changed during uninstall", path=_AG)
        if ag["remaining_bytes"] is None:
            _safe_unlink(root, _AG)
            rm_files.append(_AG)
        else:
            _atomic_replace_file(ag_p, ag["remaining_bytes"])
            upd_files.append(_AG)
    if rm_ci:
        _safe_unlink(root, _CI)
        rm_files.append(_CI)
        _rmdir_all(root, (".github/workflows", ".github"), rm_dirs)
    st_out = "uninstalled_history_preserved" if (has_hist and keep_history) else "uninstalled"
    return _un_res(
        st_out,
        False,
        repository_id=rid,
        has_history=has_hist,
        purged_history=purge_history and has_hist,
        removed_files=rm_files,
        updated_files=upd_files,
        removed_directories=rm_dirs,
        preserved=pres_s,
    )


def _parse_installed_state_for_upgrade(
    root: Path,
) -> tuple[dict[str, Any], dict[str, tuple[int, str]], dict[str, bytes], list[str]]:
    raw_st = _rbf(root / _i.STATE, _i.MAX_JSON_BYTES)
    try:
        _, st, rid, rows = _read_state_for_manage(root)
    except AiflowError as err:
        if err.code in {
            "INITIALIZATION_PATH_LINK",
            "INITIALIZATION_PATH_TYPE",
            "INITIALIZATION_BUNDLE_TOO_LARGE",
        }:
            raise
        raise _i.init_error(
            "INSTALLATION_STATE_INVALID",
            "invalid init-state.json",
            details={"path": _i.STATE, "reason": "state_schema_invalid"},
        ) from err

    rec_res = {f".ai/{k}": (int(r["size"]), str(r["sha256"])) for k, r in rows.items()}
    if _rbf(root / _i.IDENTITY, 64) != (rid + "\n").encode():
        _fail(
            "IDENTITY_INVALID",
            "repository-id mismatch",
            path=_i.IDENTITY,
            reason="identity_mismatch",
        )
    cp = root / _i.COMPLETE
    raw_comp = _rbf(cp, _i.MAX_JSON_BYTES)
    try:
        comp = _i.read_initialization_json(cp)
    except AiflowError as err:
        if err.code in {"INITIALIZATION_PATH_LINK", "INITIALIZATION_PATH_TYPE"}:
            raise
        raise _i.init_error(
            "INSTALLATION_STATE_INVALID",
            f"invalid JSON in '{_i.COMPLETE}'",
            details={"path": _i.COMPLETE, "reason": "invalid_json"},
        ) from err
    comp_hex = ("preview_sha256", "state_sha256", "policy_review_sha256", "resources_sha256")
    if (
        set(comp) != _i.COMPLETE_KEYS
        or comp["schema_version"] != "1.0"
        or comp["kind"] != "aiflow-init-complete"
        or comp["repository_id"] != rid
        or any(not isinstance(comp[k], str) or _HEX64.fullmatch(comp[k]) is None for k in comp_hex)
    ):
        _fail(
            "INSTALLATION_STATE_INVALID",
            "invalid init-complete.json",
            path=_i.COMPLETE,
            reason="complete_schema_invalid",
        )
    raw_rev = _rbf(root / _i.REVIEW, _i.MAX_JSON_BYTES)
    st_sha, rev_sha = _sha(raw_st), _sha(raw_rev)
    exp_res_sha = _sha(_cjson({k: r["sha256"] for k, r in rows.items()}))
    mod_meta = [
        rel
        for rel, chg in (
            (_i.STATE, raw_st != _cjson(st) or comp["state_sha256"] != st_sha),
            (
                _i.REVIEW,
                rev_sha != st["policy_review_sha256"] or rev_sha != comp["policy_review_sha256"],
            ),
            (
                _i.COMPLETE,
                raw_comp != _cjson(comp)
                or comp["resources_sha256"] != exp_res_sha
                or comp["preview_sha256"] != st["preview_sha256"],
            ),
        )
        if chg
    ]
    return st, rec_res, {_i.STATE: raw_st, _i.REVIEW: raw_rev, _i.COMPLETE: raw_comp}, mod_meta


def _safe_replace_verified(
    root: Path, rel: str, expected_before: bytes, new_bytes: bytes, *, max_bytes: int
) -> None:
    p = _repo_path(root, rel, "write")
    if _rbf(p, max_bytes) != expected_before:
        _fail("READ_CHANGED", f"'{rel}' changed during upgrade", path=rel)
    _atomic_replace_file(p, new_bytes)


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
    val_rev, has_py = _validate_manage_options(
        reviewer, profile, policy_directory, cov_target, sources, require_profile=False
    )
    root = resolve_initialization_root(Path(target))
    ai_dir, dirs_found, files_disk, hist_entries, unk = _scan_managed_ai(root, enforce_case=True)
    if ai_dir is None:
        _fail(
            "NOT_INSTALLED",
            "missing .ai/; run 'aiflow init install' first",
            path=".ai",
            reason="not_installed",
        )
    hdirs = [rel for rel, _ in hist_entries]
    if _i.PENDING in files_disk:
        _fail(
            "INSTALLATION_INCOMPLETE",
            "pending identity marker exists",
            path=_i.PENDING,
            reason="pending_identity",
        )
    missing_core = [
        *sorted(set(_i.DIRECTORIES) - dirs_found),
        *sorted(p for p in (_i.STATE, _i.REVIEW, _i.COMPLETE, _i.IDENTITY) if p not in files_disk),
    ]
    if missing_core:
        _fail(
            "INSTALLATION_INCOMPLETE",
            "missing required paths: " + ", ".join(missing_core),
            missing_paths=missing_core,
        )
    st, rec_res, cur_meta, mod_meta = _parse_installed_state_for_upgrade(root)
    missing_rec = sorted(rel for rel in rec_res if rel not in files_disk)
    if missing_rec:
        _fail(
            "INSTALLATION_INCOMPLETE",
            "missing resource files: " + ", ".join(missing_rec),
            missing_paths=missing_rec,
        )

    rid, inst_prof = str(st["repository_id"]), str(st["profile"])
    tgt_prof = inst_prof if profile is None else profile
    if (inst_prof in _i.NODE_PROFILES) != (tgt_prof in _i.NODE_PROFILES):
        _fail(
            "PROFILE_MISMATCH",
            f"incompatible profile switch '{inst_prof}' -> '{tgt_prof}'",
            installed_profile=inst_prof,
            target_profile=tgt_prof,
        )
    if has_py and tgt_prof != _i.PROFILE:
        _fail("OPTIONS_CONFLICT", "--cov-target/--source require Python profile", profile=tgt_prof)
    if tgt_prof in _i.NODE_PROFILES and policy_directory is None:
        _fail(
            "NODE_POLICY_REQUIRED",
            "Node profiles require --policy-candidate-root",
            profile=tgt_prof,
        )

    disk_bytes: dict[str, bytes] = {}
    mod_files: list[str] = [*mod_meta]
    for rel, (_, rec_sha) in sorted(rec_res.items()):
        db = _rbf(files_disk[rel], _MAX_RES)
        disk_bytes[rel] = db
        if _sha(db) != rec_sha:
            mod_files.append(rel)

    ag, ci = _inspect_agents_file(root), _inspect_ci_file(root)
    with _staged_policy_dir(root, tgt_prof, bundle_root, policy_directory, cov_target, sources) as (
        py_layout,
        eff_pdir,
    ):
        tgt_bnd, tgt_pol, tgt_res = _i.load_initialization_materials(
            root, bundle_root=bundle_root, policy_directory=eff_pdir, profile=tgt_prof
        )
    tgt_prop, tgt_pay = _i.build_initialization_payloads(
        repository_id=rid,
        profile=tgt_prof,
        bundle=tgt_bnd,
        policy=tgt_pol,
        resources=tgt_res,
        reviewer=val_rev,
    )

    added: list[str] = []
    upd_res: list[str] = []
    unchg: list[str] = []
    colliding: list[str] = []
    for rel in sorted(".ai/" + n for n in tgt_res):
        if rel in rec_res:
            (unchg if disk_bytes[rel] == tgt_pay[rel] else upd_res).append(rel)
        elif rel in files_disk:
            colliding.append(rel)
        else:
            added.append(rel)

    upd, pres = [*upd_res], [_i.IDENTITY, *sorted(hdirs), *sorted(unk), *colliding]

    def ext(
        nm: str, info: Mapping[str, Any], new_b: bytes, old_b: bytes | None, allow: bool = True
    ) -> None:
        st_x = info["status"]
        if st_x in {"unmodified", "modified"} and not allow:
            pres.append(nm)
        elif st_x == "unmodified":
            (unchg if old_b == new_b else upd).append(nm)
        elif st_x == "modified":
            mod_files.append(nm)
            upd.append(nm)
        elif st_x in {"unmanaged", "corrupted"}:
            pres.append(nm)

    ext(_AG, ag, ag.get("upgraded_bytes") or b"", ag.get("raw"))
    tgt_ci = render_managed_ci_workflow()
    ext(_CI, ci, tgt_ci, ci.get("normalized_bytes"), tgt_prof == _i.PROFILE)

    meta_chg = (
        bool(added or upd_res or mod_meta)
        or inst_prof != tgt_prof
        or st["bundle"] != tgt_bnd
        or st["policy"] != tgt_pol
        or st["objects"] != tgt_prop["objects"]
    )
    if meta_chg:
        for mr in (_i.REVIEW, _i.STATE, _i.COMPLETE):
            (upd if cur_meta[mr] != tgt_pay[mr] else unchg).append(mr)
    else:
        unchg.extend([_i.COMPLETE, _i.REVIEW, _i.STATE])

    all_mod, upd_s, add_s, unchg_s, pres_s = map(_uniq, (mod_files, upd, added, unchg, pres))
    reasons = _marker_corruption_reasons(ag, ci)
    if colliding:
        _block(
            reasons,
            "unknown_target_conflict",
            "unknown files occupy target paths",
            sorted(colliding),
        )
    if all_mod and not force:
        _block(reasons, "modified_managed_files", "managed files modified; pass --force", all_mod)

    base = {
        "schema_version": "1.0",
        "kind": "aiflow-init-upgrade",
        "dry_run": dry_run,
        "force": force,
        "repository_id": rid,
        "profile": tgt_prof,
        "previous_profile": inst_prof,
        "previous_bundle": dict(st["bundle"]),
        "target_bundle": tgt_bnd,
        "previous_policy_version": st["policy"]["policy_version"],
        "policy_version": tgt_pol["policy_version"],
        "python_layout": py_layout,
        "updated_files": upd_s,
        "added_files": add_s,
        "unchanged_files": unchg_s,
        "modified_managed_files": all_mod,
        "preserved": pres_s,
        "blocked_reasons": reasons,
        "self_generated": True,
        "independent_approval": False,
        "review_attestation": _attestation(val_rev),
    }
    if reasons:
        if dry_run:
            return {**base, "status": "blocked"}
        msg_u = "; ".join(i["message"] for i in reasons)
        _fail(
            "UPGRADE_BLOCKED",
            msg_u,
            status="blocked",
            blocked_reasons=reasons,
            modified_managed_files=all_mod,
            preserved=pres_s,
        )
    if not upd_s and not add_s:
        return {**base, "status": "up_to_date"}
    if dry_run:
        return {**base, "status": "ready"}

    upd_set = set(upd_s)
    for rel in add_s:
        _write_new_exclusive(_repo_path(root, rel, "write"), tgt_pay[rel])
    reps: list[tuple[str, bytes, bytes, int]] = [
        (r, disk_bytes[r], tgt_pay[r], _MAX_RES) for r in sorted(upd_res)
    ]
    if meta_chg:
        reps.extend(
            (r, cur_meta[r], tgt_pay[r], _i.MAX_JSON_BYTES)
            for r in (_i.REVIEW, _i.STATE, _i.COMPLETE)
            if r in upd_set
        )
    if _AG in upd_set:
        reps.append((_AG, ag["raw"], ag["upgraded_bytes"], _i.MAX_JSON_BYTES))
    if _CI in upd_set:
        reps.append((_CI, ci["raw"], tgt_ci, _i.MAX_JSON_BYTES))
    for rel, old_b, new_b, max_b in reps:
        _safe_replace_verified(root, rel, old_b, new_b, max_bytes=max_b)
    if _rbf(root / _i.IDENTITY, 64) != (rid + "\n").encode():
        _fail("IDENTITY_INVALID", "'.ai/repository-id' changed during upgrade", path=_i.IDENTITY)
    return {**base, "status": "upgraded"}
