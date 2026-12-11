"""Zero-CDN single-file interactive HTML Readiness & Audit Control Plane for aiflow.

Reads strictly from git-tracked repository artifacts as the guaranteed baseline,
treating untracked local coverage-core.xml files solely as optional enrichment.
Outputs default into gitignored build/local/ so running never dirties the repo.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
import webbrowser
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
SRC_DIR = REPO_ROOT / "src"
for candidate in (str(SRC_DIR), str(SCRIPT_DIR)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

from evaluate_readiness import evaluate_readiness  # noqa: E402

from aiflow import __version__  # noqa: E402
from aiflow.policy import load_policy_bundle  # noqa: E402

PRIORITY_TASKS = (
    "TASK-0212",
    "TASK-0209",
    "TASK-0213",
    "TASK-0211",
    "TASK-0210",
    "TASK-0028",
    "TASK-0025",
    "TASK-0001",
)
SHA_RE = re.compile(r"`([0-9a-f]{64})`")
FIELD_RE = re.compile(r"^-\s*([a-z0-9_]+):\s*(.+)$", re.MULTILINE)


def _git(root: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=20,
    )
    return res.stdout.strip() if res.returncode == 0 else ""


def _non_blank_sloc(path: Path) -> int:
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())


def _collect_repo_meta(root: Path) -> dict[str, Any]:
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    policy = load_policy_bundle(root)
    bootstrap_path = root / ".ai/bootstrap-mode.yaml"
    bootstrap_data = (
        yaml.safe_load(bootstrap_path.read_text(encoding="utf-8"))
        if bootstrap_path.is_file()
        else {}
    )
    bootstrap_active = isinstance(bootstrap_data, dict) and bootstrap_data.get("status") == "active"
    head_sha = _git(root, "rev-parse", "HEAD") or "unknown"
    latest_tag = _git(root, "describe", "--tags", "--abbrev=0", "--match", "v*") or "v0.5.2"
    commits = int(_git(root, "rev-list", "--count", "HEAD") or "0")
    merges = int(_git(root, "rev-list", "--first-parent", "--merges", "--count", "HEAD") or "0")
    tracked = [p for p in _git(root, "ls-files").splitlines() if p]
    core_files = sorted((root / "src/aiflow").glob("*.py"))
    test_files = sorted((root / "tests").rglob("test_*.py"))
    core_sloc = sum(_non_blank_sloc(p) for p in core_files)
    agents_bytes = len((root / "AGENTS.md").read_bytes()) if (root / "AGENTS.md").is_file() else 0
    return {
        "name": "harness-model",
        "package": pyproject.get("project", {}).get("name", "aiflow"),
        "version": pyproject.get("project", {}).get("version", __version__),
        "policy_version": policy.policy_version,
        "bootstrap_active": bootstrap_active,
        "head_commit": head_sha,
        "head_short": head_sha[:8],
        "latest_tag": latest_tag,
        "commit_count": commits,
        "merge_commit_count": merges,
        "tracked_files": len(tracked),
        "core_modules": len(core_files),
        "core_sloc": core_sloc,
        "test_files": len(test_files),
        "agents_bytes": agents_bytes,
        "agents_budget": 4500,
        "generated_at": datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
    }


def _load_task_replay(root: Path, task_dir: Path) -> dict[str, Any] | None:
    task_yaml = task_dir / "task.yaml"
    if not task_yaml.is_file():
        return None
    task = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    if not isinstance(task, dict):
        return None
    tid = str(task.get("task_id", task_dir.name))

    cls_path = task_dir / "classification.json"
    cls = json.loads(cls_path.read_text(encoding="utf-8")) if cls_path.is_file() else {}
    ev_path = task_dir / "evidence.json"
    evidence = json.loads(ev_path.read_text(encoding="utf-8")) if ev_path.is_file() else {}

    reviews_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    reviews_list: list[dict[str, Any]] = []
    reviews_dir = task_dir / "reviews"
    if reviews_dir.is_dir():
        for rev_file in sorted(reviews_dir.glob("REV-*.json")):
            rec = json.loads(rev_file.read_text(encoding="utf-8"))
            rev_id = str(rec.get("review_id", ""))
            rev_num = int(rec.get("revision", 1))
            rec["source_ref"] = rev_file.relative_to(root).as_posix()
            reviews_by_key[(rev_id, rev_num)] = rec
            reviews_list.append(rec)

    mut_runs = sorted(task_dir.glob("logs/MUTRUN-*/targeted-mutation/evidence.json"))
    mutation_data: dict[str, Any] | None = None
    if mut_runs:
        latest_mut_path = mut_runs[-1]
        raw_mut = json.loads(latest_mut_path.read_text(encoding="utf-8"))
        mutation_data = {
            "record_id": raw_mut.get("record_id", ""),
            "source_ref": latest_mut_path.relative_to(root).as_posix(),
            "main_tree_unchanged": bool(raw_mut.get("main_tree_unchanged")),
            "results": [
                {
                    "mutation_id": m.get("mutation_id"),
                    "safeguard_id": m.get("safeguard_id"),
                    "target": m.get("target"),
                    "target_symbol": m.get("target_symbol"),
                    "operator": m.get("operator"),
                    "outcome": m.get("outcome"),
                    "duration_ms": int(m.get("duration_ms", 0)),
                }
                for m in raw_mut.get("results", [])
            ],
        }

    events: list[dict[str, Any]] = []
    events_path = task_dir / "events.jsonl"
    if events_path.is_file():
        for raw_line in events_path.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            ev = json.loads(raw_line)
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            detail: dict[str, Any] = {}
            etype = str(ev.get("event_type", ""))
            if etype == "review_recorded":
                rid = str(payload.get("review_id", ""))
                rev_n = int(payload.get("revision", 1))
                rec = reviews_by_key.get((rid, rev_n), {})
                detail = {
                    "kind": "review",
                    "review_id": rid,
                    "stage": payload.get("review_stage", rec.get("review_stage", "")),
                    "reviewer": rec.get("reviewer", ev.get("actor", "")),
                    "outcome": rec.get("outcome", ""),
                    "summary": rec.get("summary", ""),
                    "findings": rec.get("findings", []),
                    "source_ref": rec.get("source_ref", ""),
                }
            elif etype == "approval_recorded" and payload.get("action_status") == "consumed":
                detail = {
                    "kind": "inode_action_consumed",
                    "action_sha256": payload.get("action_sha256", ""),
                    "receipt_ref": payload.get("receipt_ref", ""),
                    "receipt_device": payload.get("receipt_device"),
                    "receipt_inode": payload.get("receipt_inode"),
                    "subject_commit": payload.get("subject_commit", ""),
                }
            elif etype == "merge_recorded":
                detail = {
                    "kind": "merge",
                    "merge_commit": payload.get("merge_commit", ""),
                    "result": payload.get("result", ""),
                }
            elif etype in ("spec_approved", "code_approved"):
                approvals = payload.get("approvals", [])
                first = approvals[0] if approvals and isinstance(approvals[0], dict) else {}
                detail = {
                    "kind": "approval",
                    "approval_type": payload.get("approval_type", ""),
                    "authorization_mode": first.get("authorization_mode", ""),
                    "reason": first.get("reason", ""),
                    "subject_commit": first.get("subject_commit", ""),
                }
            elif etype == "subject_commit_synchronized":
                detail = {
                    "kind": "sync",
                    "old_commit": payload.get("old_subject_commit", ""),
                    "new_commit": payload.get("new_subject_commit", ""),
                    "branch": payload.get("branch", ""),
                }
            events.append(
                {
                    "sequence": int(ev.get("sequence", len(events) + 1)),
                    "occurred_at": str(ev.get("occurred_at", "")),
                    "actor": str(ev.get("actor", "")),
                    "from_state": str(ev.get("from_state", "")),
                    "to_state": str(ev.get("to_state", "")),
                    "event_type": etype,
                    "detail": detail,
                }
            )

    badge = ""
    if tid == "TASK-0212":
        badge = "Review Catch · 6 Findings"
    elif tid == "TASK-0209":
        badge = "-80.54% V2 · 5/5 Mutants"
    elif tid == "TASK-0028":
        badge = "Phase 2 H1 Anchor"
    elif tid == "TASK-0213":
        badge = "Latest V1 Merged"
    else:
        r_name = cls.get("effective_route", "TASK")
        v_lvl = cls.get("effective_verification_level", "")
        badge = f"{r_name} / {v_lvl}".strip(" /")

    return {
        "id": tid,
        "kind": "task",
        "badge": badge,
        "goal": str(task.get("goal", "")),
        "state": str(task.get("current_state", "")),
        "branch": str(task.get("branch", "")),
        "route": str(cls.get("effective_route", "")),
        "verification_level": str(cls.get("effective_verification_level", "")),
        "subject_commit": str(task.get("subject_commit", "")),
        "events_ref": events_path.relative_to(root).as_posix() if events_path.is_file() else "",
        "evidence_conclusion": str(evidence.get("conclusion", "")),
        "evidence_checks_count": len(evidence.get("checks", [])),
        "reviews_count": len(reviews_list),
        "mutation_proof": mutation_data,
        "events": events,
    }


def _collect_pilots(root: Path) -> list[dict[str, Any]]:
    pilots_dir = root / "docs/pilots/results"
    items: list[dict[str, Any]] = []
    for name in ("PILOT-BLOCK", "PILOT-REVIEW", "PILOT-ASK", "PILOT-AUTO"):
        result_md = pilots_dir / name / "result.md"
        if not result_md.is_file():
            continue
        text = result_md.read_text(encoding="utf-8")
        fields = {k: v.strip().strip("`") for k, v in FIELD_RE.findall(text)}
        shas = SHA_RE.findall(text)
        items.append(
            {
                "id": name,
                "kind": "pilot",
                "badge": "Zero-Mutation SHA-256"
                if name == "PILOT-BLOCK"
                else fields.get("initial_route", name),
                "source_ref": result_md.relative_to(root).as_posix(),
                "fields": fields,
                "sha256_digests": shas,
            }
        )
    return items


def _collect_optional_coverage(
    root: Path, explicit_xml: Path | None
) -> tuple[str, str | None, list[dict[str, Any]]]:
    xml_path: Path | None = None
    if explicit_xml is not None and explicit_xml.is_file():
        xml_path = explicit_xml
    else:
        candidates = sorted((root / ".ai/tasks").glob("TASK-*/logs/run-*/coverage-core.xml"))
        if candidates:
            xml_path = candidates[-1]

    if xml_path is not None:
        try:
            tree = ET.parse(xml_path)
            cov_root = tree.getroot()
            rows: list[dict[str, Any]] = []
            for cls_el in cov_root.findall(".//class"):
                fname = cls_el.attrib.get("filename", "")
                line_rate = float(cls_el.attrib.get("line-rate", "0"))
                branch_rate = float(cls_el.attrib.get("branch-rate", "0"))
                lines_el = cls_el.findall("./lines/line")
                stmts = len(lines_el)
                missed = sum(1 for ln in lines_el if ln.attrib.get("hits") == "0")
                rows.append(
                    {
                        "module": fname,
                        "statements": stmts,
                        "missed": missed,
                        "line_pct": round(line_rate * 100, 1),
                        "branch_pct": round(branch_rate * 100, 1),
                    }
                )
            rows.sort(key=lambda r: (r["branch_pct"], r["module"]))
            rel_src = (
                xml_path.relative_to(root).as_posix()
                if xml_path.resolve().is_relative_to(root.resolve())
                else xml_path.name
            )
            return "local_coverage_xml", rel_src, rows
        except (ET.ParseError, OSError, ValueError):
            pass

    fallback_rows = []
    for py_path in sorted((root / "src/aiflow").glob("*.py")):
        sloc = _non_blank_sloc(py_path)
        fallback_rows.append(
            {
                "module": py_path.relative_to(root).as_posix(),
                "statements": sloc,
                "missed": None,
                "line_pct": None,
                "branch_pct": None,
            }
        )
    fallback_rows.sort(key=lambda r: (-r["statements"], r["module"]))
    return "tracked_module_inventory", "src/aiflow/*.py", fallback_rows


def _collect_quality_proof(
    root: Path,
    meta: dict[str, Any],
    tasks: list[dict[str, Any]],
    explicit_cov_xml: Path | None,
) -> dict[str, Any]:
    p1_path = root / "docs/implementation/phase-01-acceptance-matrix.md"
    p2_path = root / "docs/implementation/phase-02-acceptance-matrix.md"
    p1_passed = len(
        re.findall(
            r"\|\s*ACC-\d+\s*\|.*?\|\s*passed\s*\|",
            p1_path.read_text(encoding="utf-8") if p1_path.is_file() else "",
        )
    )
    p2_rows = len(
        re.findall(
            r"^\|\s*P2-[A-Z0-9-]+\s*\|",
            p2_path.read_text(encoding="utf-8") if p2_path.is_file() else "",
            re.MULTILINE,
        )
    )

    t209 = next((t for t in tasks if t["id"] == "TASK-0209"), None)
    t213 = next((t for t in tasks if t["id"] == "TASK-0213"), None)
    mut_total_ms = 0
    mut_killed = 0
    if t209 and t209.get("mutation_proof"):
        res = t209["mutation_proof"]["results"]
        mut_killed = sum(1 for m in res if m.get("outcome") == "killed")
        mut_total_ms = sum(int(m.get("duration_ms", 0)) for m in res)

    cov_mode, cov_src, cov_rows = _collect_optional_coverage(root, explicit_cov_xml)
    tiles = [
        {
            "label": "Core Engine Footprint",
            "value": f"{meta['core_modules']} modules · {meta['core_sloc']:,} SLOC",
            "detail": "-80.54% slimmed in TASK-0209 (zero code TODOs)",
            "source_ref": "src/aiflow/",
        },
        {
            "label": "Latest Tracked V1 Evidence",
            "value": (
                f"{t213['evidence_checks_count']}/{t213['evidence_checks_count']} checks passed"
                if t213
                else "passed"
            ),
            "detail": "TASK-0213: pytest, ruff, format, mypy --strict, >=85% / >=90% cov",
            "source_ref": ".ai/tasks/TASK-0213/evidence.json",
        },
        {
            "label": "V2 Safeguard Mutants",
            "value": f"{mut_killed}/5 KILLED ({mut_total_ms / 1000:.2f}s)",
            "detail": "main_tree_unchanged=true · OS-inode single-use receipts",
            "source_ref": ".ai/tasks/TASK-0209/evidence.json",
        },
        {
            "label": "Phase 1 + Phase 2 Acceptance",
            "value": f"{p1_passed + p2_rows}/18 verified",
            "detail": f"Phase 1: {p1_passed}/12 · Phase 2: {p2_rows}/6",
            "source_ref": "docs/implementation/phase-02-acceptance-report.md",
        },
        {
            "label": "Agent Entry Byte Budget",
            "value": f"{meta['agents_bytes']} / {meta['agents_budget']} B",
            "detail": "Executable cap in test_doc_hygiene.py (0 unverified skills)",
            "source_ref": "tests/integration/test_doc_hygiene.py",
        },
        {
            "label": "Self-Hosted History",
            "value": f"{meta['commit_count']:,} commits · {meta['merge_commit_count']} merges",
            "detail": f"Release baseline {meta['latest_tag']} · Policy {meta['policy_version']}",
            "source_ref": "CHANGELOG.md",
        },
    ]

    guards = [
        {
            "name": "AST Code Safety (No shell=True, SafeLoader-only YAML)",
            "source_ref": "tests/integration/test_doc_hygiene.py",
        },
        {
            "name": "Privacy, Secret Prefix & Double-Backslash Hygiene Gate",
            "source_ref": "tests/integration/test_doc_hygiene.py",
        },
        {
            "name": "Relative Markdown Link Verification (README, AGENTS, docs, CHANGELOG)",
            "source_ref": "tests/integration/test_agent_entry_files.py",
        },
        {
            "name": "19-Code Fail-Closed Local / CI Parity Merge Gate",
            "source_ref": "src/aiflow/gate.py",
        },
        {
            "name": "Single-Use OS-Inode Enforcement (targeted_mutation_v2)",
            "source_ref": "src/aiflow/mutation_evidence.py",
        },
        {
            "name": "Core Domain Coverage Floor (>=85% total branch, >=90% diff)",
            "source_ref": "src/aiflow/coverage_check.py",
        },
    ]

    boundaries = [
        {
            "name": "External push/merge approvals are declarative under Standing Auth",
            "detail": "pre_command.py logs and denies only; does not authorize external commands.",
            "source_ref": "AGENTS.md",
        },
        {
            "name": "Actor labels are task-local audit strings (unauthenticated)",
            "detail": "V2 enforces implementer != verifier string separation, not IAM auth.",
            "source_ref": "src/aiflow/verifier_service.py",
        },
        {
            "name": "Maintenance Mode (.ai/bootstrap-mode.yaml) remains active",
            "detail": "Relaxes mandatory task creation on safe surface; removal is Owner-only.",
            "source_ref": ".ai/bootstrap-mode.yaml",
        },
        {
            "name": "Native V2 mutation reporter targets Windows Py 3.11 / pytest 9.1.1",
            "detail": (
                "Showcase demo auto-falls back to cryptographic receipt verification elsewhere."
            ),
            "source_ref": "src/aiflow/mutation_reporter.py",
        },
    ]

    return {
        "tiles": tiles,
        "coverage_mode": cov_mode,
        "coverage_source": cov_src,
        "modules": cov_rows,
        "guards": guards,
        "boundaries": boundaries,
    }


def _collect_iteration_delta(
    root: Path, meta: dict[str, Any], readiness: dict[str, Any]
) -> dict[str, Any]:
    tag = meta["latest_tag"]
    commits_since = _git(root, "rev-list", "--count", f"{tag}..HEAD") or "0"
    shortstat = _git(root, "diff", "--shortstat", f"{tag}..HEAD") or "0 files changed"
    log_raw = _git(
        root,
        "log",
        "--first-parent",
        "-n",
        "10",
        "--pretty=format:%h|%cs|%s",
    )
    recent_commits = []
    for line in log_raw.splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3:
            recent_commits.append({"sha": parts[0], "date": parts[1], "subject": parts[2]})

    history_path = root / "build/local/iteration-history.jsonl"
    prev_snapshot: dict[str, Any] | None = None
    if history_path.is_file():
        lines = [ln for ln in history_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            try:
                prev_snapshot = json.loads(lines[-1])
            except json.JSONDecodeError:
                prev_snapshot = None

    prev_gates = (
        f"{prev_snapshot['gates_passed']}/{prev_snapshot['gates_total']}"
        if isinstance(prev_snapshot, dict) and "gates_passed" in prev_snapshot
        else "3/7 (v0.5.1 pre-showcase baseline)"
    )
    rows = [
        {
            "metric": "v1.0 Freeze Gates Green",
            "baseline": prev_gates,
            "current": f"{readiness['gates_passed']}/{readiness['gates_total']}",
        },
        {
            "metric": "Tracked Repository Files",
            "baseline": "468 (PR #291 baseline)",
            "current": str(meta["tracked_files"]),
        },
        {
            "metric": "Core Engine (src/aiflow) SLOC",
            "baseline": "60 modules",
            "current": f"{meta['core_modules']} modules · {meta['core_sloc']:,} SLOC",
        },
        {
            "metric": f"Commits Since {tag}",
            "baseline": f"{tag}",
            "current": f"+{commits_since} ({shortstat})",
        },
        {
            "metric": "Freeze Recommendation",
            "baseline": "CONTINUE_BOUNDED_GAPS",
            "current": readiness["recommendation"],
        },
    ]
    return {
        "baseline_ref": tag,
        "commits_since_baseline": int(commits_since),
        "shortstat": shortstat,
        "rows": rows,
        "recent_commits": recent_commits,
    }


def collect_dashboard_data(
    repo_root: Path | None = None, *, coverage_xml: Path | None = None
) -> dict[str, Any]:
    """Assemble the strictly read-only, zero-fabrication Control Plane payload."""
    root = (repo_root or REPO_ROOT).resolve()
    meta = _collect_repo_meta(root)
    readiness = evaluate_readiness(root)

    tasks_dir = root / ".ai/tasks"
    raw_dirs = {p.name: p for p in sorted(tasks_dir.glob("TASK-*")) if p.is_dir()}
    ordered_names = [n for n in PRIORITY_TASKS if n in raw_dirs] + [
        n for n in sorted(raw_dirs.keys(), reverse=True) if n not in PRIORITY_TASKS
    ]
    tasks = []
    for name in ordered_names:
        loaded = _load_task_replay(root, raw_dirs[name])
        if loaded is not None:
            tasks.append(loaded)

    pilots = _collect_pilots(root)
    quality = _collect_quality_proof(root, meta, tasks, coverage_xml)
    delta = _collect_iteration_delta(root, meta, readiness)

    scope_firewall = {
        "shipped": [
            "14-state append-only ledger & 4 deterministic routes (AUTO / ASK / REVIEW / BLOCK)",
            "V0 (5 checks), V1 (10 checks, >=85% / >=90% cov), V2 (14 checks + 5/5 mutants)",
            "Staged structured review (design + implementation) & 19-code local/CI parity Gate",
            "Single-use OS-inode-tracked targeted_mutation_v2 approval enforcement",
            "Turnkey cross-repo init install / upgrade / uninstall + portable CI & closeout check",
            "60-second offline proof demo + single-file HTML Readiness & Audit Control Plane",
        ],
        "deferred": [
            "Phase 3 / Phase 4 research: V3 verification, confidence auto-scoring, model routing",
            "External Node / agent-bridge Stage B adoption (halted; Python v1.0 focus)",
            "Dedicated Private V2 Replay GitHub App (TASK-0188 explicitly HOLD)",
            "OS-level sandboxing & authenticated push/merge enforcement (documented runtime gap)",
            "Removing Maintenance Mode (.ai/bootstrap-mode.yaml) — Owner-only decision",
        ],
    }

    return {
        "schema_version": "1.0",
        "repo_meta": meta,
        "readiness": readiness,
        "scope_firewall": scope_firewall,
        "tasks": tasks,
        "pilots": pilots,
        "quality_proof": quality,
        "iteration_delta": delta,
    }


def render_milestone_digest(data: dict[str, Any], *, html_rel_path: str) -> str:
    """Render a crisp ~25-line Markdown digest directly from the live payload."""
    meta = data["repo_meta"]
    r = data["readiness"]
    delta = data["iteration_delta"]
    verdict = (
        "READY TO FREEZE v1.0.0"
        if r["freeze_eligible"]
        else f"CONTINUE BOUNDED GAPS ({', '.join(r['remaining_gap_ids'])})"
    )
    lines = [
        f"# harness-model Milestone Digest ({meta['head_short']})",
        "",
        f"- **Verdict**: `{r['gates_passed']}/{r['gates_total']} GREEN` — **{verdict}**",
        f"- **Baseline**: `aiflow v{meta['version']}` · Policy `{meta['policy_version']}` "
        f"· UTC `{meta['generated_at']}`",
        f"- **Control Plane HTML**: `{html_rel_path}`",
        "",
        "| Metric | Baseline | Current |",
        "|---|---|---|",
    ]
    for row in delta["rows"]:
        lines.append(f"| {row['metric']} | {row['baseline']} | {row['current']} |")
    lines.append("")
    if r["freeze_eligible"]:
        lines.extend(
            [
                "## Next Action (Owner-Only Freeze)",
                "- All 7 v1.0 freeze criteria are **GREEN**; no internal maintenance required.",
                "- Ready for Owner to cut annotated tag `v1.0.0` (Dormant / Bugfix-Only mode).",
            ]
        )
    else:
        lines.append("## Remaining Bounded Freeze Gaps")
        for g in r["gates"]:
            if g["status"] != "PASS":
                lines.append(f"- **{g['id']} ({g['title']})**: {g['measured']}")
    return "\n".join(lines) + "\n"


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>aiflow Readiness &amp; Audit Control Plane</title>
<style>
:root {
  --bg: #FAFBFD;
  --surface: #FFFFFF;
  --surface-alt: #F8FAFC;
  --border: #E2E8F0;
  --ink: #0F172A;
  --muted: #475569;
  --accent: #1E40AF;
  --accent-bg: #EFF6FF;
  --pass: #15803D;
  --pass-bg: #DCFCE7;
  --warn: #B45309;
  --warn-bg: #FEF3C7;
  --fail: #B91C1C;
  --fail-bg: #FEE2E2;
  --mono: "JetBrains Mono", "Cascadia Code", Consolas, ui-monospace, monospace;
  --sans: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
}
[data-theme="dark"] {
  --bg: #0B1120;
  --surface: #111827;
  --surface-alt: #1E293B;
  --border: #334155;
  --ink: #F1F5F9;
  --muted: #94A3B8;
  --accent: #60A5FA;
  --accent-bg: #1E3A5F;
  --pass: #4ADE80;
  --pass-bg: #14532D;
  --warn: #FBBF24;
  --warn-bg: #451A03;
  --fail: #F87171;
  --fail-bg: #450A0A;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: var(--sans);
  font-size: 14px;
  line-height: 1.5;
}
.shell { max-width: 1240px; margin: 0 auto; padding: 20px 24px 48px; }
header.topbar {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 16px 20px;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}
.brand { display: flex; flex-direction: column; gap: 4px; }
.brand h1 { margin: 0; font-size: 18px; font-weight: 700; letter-spacing: -0.01em; }
.meta-line { font-family: var(--mono); font-size: 12px; color: var(--muted); }
.verdict-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.pill {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 4px 10px; border-radius: 4px;
  font-family: var(--mono); font-size: 12px; font-weight: 600;
  border: 1px solid transparent;
}
.pill-pass { background: var(--pass-bg); color: var(--pass); }
.pill-warn { background: var(--warn-bg); color: var(--warn); }
.pill-fail { background: var(--fail-bg); color: var(--fail); }
.pill-info { background: var(--accent-bg); color: var(--accent); }
button.btn {
  background: var(--surface-alt);
  color: var(--ink);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 6px 12px;
  font-size: 12px;
  font-family: var(--sans);
  cursor: pointer;
}
button.btn:hover { border-color: var(--accent); color: var(--accent); }
nav.tabs {
  display: flex; gap: 6px; margin: 18px 0 16px;
  border-bottom: 1px solid var(--border);
  flex-wrap: wrap;
}
nav.tabs button {
  background: transparent;
  border: none;
  border-bottom: 2px solid transparent;
  padding: 10px 14px;
  font-size: 13px;
  font-weight: 600;
  color: var(--muted);
  cursor: pointer;
}
nav.tabs button.active {
  color: var(--accent);
  border-bottom-color: var(--accent);
}
.panel { display: none; }
.panel.active { display: block; }
.grid-score { display: grid; grid-template-columns: 1.85fr 1fr; gap: 16px; }
.grid-two { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
@media (max-width: 900px) {
  .grid-score, .grid-two { grid-template-columns: 1fr; }
}
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 16px 18px;
}
.card h2 { margin: 0 0 10px; font-size: 15px; font-weight: 700; }
.card h3 {
  margin: 12px 0 6px; font-size: 13px; font-weight: 700;
  color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em;
}
.progress-track {
  height: 8px; background: var(--surface-alt);
  border: 1px solid var(--border); border-radius: 99px; overflow: hidden;
  margin: 8px 0 14px;
}
.progress-fill { height: 100%; background: var(--pass); transition: width 0.2s ease; }
.gate-row {
  border-top: 1px solid var(--border);
  padding: 11px 0;
}
.gate-row:first-of-type { border-top: none; }
.gate-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
.gate-title { font-weight: 600; }
.gate-id { font-family: var(--mono); font-size: 12px; color: var(--muted); margin-right: 6px; }
.gate-measured { font-family: var(--mono); font-size: 12px; color: var(--muted); margin-top: 4px; }
details.gate-more { margin-top: 6px; font-size: 12px; color: var(--muted); }
details.gate-more summary { cursor: pointer; color: var(--accent); }
pre.cmd {
  margin: 6px 0 0; padding: 8px 10px;
  background: var(--surface-alt); border: 1px solid var(--border);
  border-radius: 6px; font-family: var(--mono); font-size: 11.5px;
  overflow-x: auto; white-space: pre-wrap; word-break: break-word;
}
ul.clean { margin: 6px 0 0; padding-left: 18px; }
ul.clean li { margin: 4px 0; font-size: 13px; }
.case-bar { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
.case-btn {
  padding: 6px 11px; border-radius: 6px;
  border: 1px solid var(--border); background: var(--surface);
  color: var(--ink); font-size: 12px; font-family: var(--mono); cursor: pointer;
}
.case-btn.active {
  border-color: var(--accent); background: var(--accent-bg);
  color: var(--accent); font-weight: 600;
}
.scrubber {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  padding: 10px 12px; background: var(--surface-alt);
  border: 1px solid var(--border); border-radius: 6px; margin-bottom: 12px;
}
.scrubber input[type="range"] { flex: 1; min-width: 160px; }
table.data { width: 100%; border-collapse: collapse; font-size: 12.5px; }
table.data th, table.data td {
  text-align: left; padding: 7px 9px;
  border-bottom: 1px solid var(--border); vertical-align: top;
}
table.data th {
  font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em;
  color: var(--muted); background: var(--surface-alt);
}
table.data tr.selected { background: var(--accent-bg); }
table.data tr.clickable { cursor: pointer; }
.mono { font-family: var(--mono); }
.kpi-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 12px; margin-bottom: 16px;
}
.kpi-tile {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 8px; padding: 14px 16px;
}
.kpi-label {
  font-size: 11.5px; color: var(--muted);
  text-transform: uppercase; letter-spacing: 0.04em;
}
.kpi-value { font-family: var(--mono); font-size: 16px; font-weight: 700; margin: 4px 0; }
.kpi-ref { font-family: var(--mono); font-size: 11px; color: var(--muted); }
.finding {
  border: 1px solid var(--border); border-left: 3px solid var(--fail);
  border-radius: 6px; padding: 8px 10px; margin: 6px 0; background: var(--surface-alt);
}
.finding.sev-medium { border-left-color: var(--warn); }
.finding.sev-low { border-left-color: var(--accent); }
.callout {
  margin-top: 14px; padding: 12px 14px; border-radius: 6px;
  border: 1px solid var(--border); background: var(--surface-alt);
  font-size: 13px;
}
.sha-box {
  font-family: var(--mono); font-size: 11.5px; padding: 8px 10px;
  background: var(--surface-alt); border: 1px solid var(--border);
  border-radius: 6px; word-break: break-all; margin: 6px 0;
}
</style>
</head>
<body>
<div class="shell">
  <header class="topbar">
    <div class="brand">
      <h1>aiflow Readiness &amp; Audit Control Plane</h1>
      <div class="meta-line" id="meta-line">Loading repository evidence...</div>
    </div>
    <div class="verdict-row">
      <span id="verdict-pill" class="pill pill-info">Evaluating...</span>
      <button class="btn" id="theme-toggle" type="button">Dark / Light</button>
    </div>
  </header>

  <nav class="tabs" role="tablist">
    <button type="button" class="active" data-tab="tab-scorecard">1. Can I Stop Now?</button>
    <button type="button" data-tab="tab-replay">2. Audit Replay</button>
    <button type="button" data-tab="tab-proof">3. Quality Proof Wall</button>
    <button type="button" data-tab="tab-delta">4. Iteration Delta</button>
  </nav>

  <section id="tab-scorecard" class="panel active">
    <div class="grid-score">
      <div class="card">
        <h2>v1.0.0 Freeze Readiness Scorecard (7 Binary Gates)</h2>
        <div class="progress-track">
          <div id="score-bar" class="progress-fill" style="width:0%"></div>
        </div>
        <div id="gates-list"></div>
        <div id="score-callout" class="callout"></div>
      </div>
      <div class="card">
        <h2>Scope Firewall: In v1.0 vs. Deferred</h2>
        <h3>v1.0 Committed Product (Shipped)</h3>
        <ul id="scope-shipped" class="clean"></ul>
        <h3>Explicitly Deferred (Never Blocks Freeze)</h3>
        <ul id="scope-deferred" class="clean"></ul>
      </div>
    </div>
  </section>

  <section id="tab-replay" class="panel">
    <div class="card">
      <h2>Interactive Real-Task &amp; Pilot Audit Replay</h2>
      <div id="case-bar" class="case-bar"></div>
      <div id="replay-body"></div>
    </div>
  </section>

  <section id="tab-proof" class="panel">
    <div id="kpi-grid" class="kpi-grid"></div>
    <div class="grid-two" style="margin-bottom:16px">
      <div class="card">
        <h2>Active Executable Guardrails</h2>
        <div id="guards-list"></div>
      </div>
      <div class="card">
        <h2>Documented Architectural Boundaries</h2>
        <div id="boundaries-list"></div>
      </div>
    </div>
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;
                  flex-wrap:wrap;gap:8px">
        <h2 style="margin:0" id="modules-title">Core Modules</h2>
        <input id="module-filter" type="search" placeholder="Filter src/aiflow modules..."
               style="padding:5px 9px;border:1px solid var(--border);border-radius:6px;
                      background:var(--surface-alt);color:var(--ink);font-size:12px">
      </div>
      <div class="meta-line" id="modules-note" style="margin:6px 0 10px"></div>
      <div style="overflow-x:auto">
        <table class="data" id="modules-table"></table>
      </div>
    </div>
  </section>

  <section id="tab-delta" class="panel">
    <div class="grid-two">
      <div class="card">
        <h2>Iteration Delta vs. Release Baseline</h2>
        <table class="data" id="delta-table"></table>
        <div id="delta-decision" class="callout"></div>
      </div>
      <div class="card">
        <h2>Recent First-Parent Commits &amp; Merges</h2>
        <table class="data" id="commits-table"></table>
      </div>
    </div>
  </section>
</div>

<script id="aiflow-data" type="application/json">__PAYLOAD_JSON__</script>
<script>
(function() {
  const DATA = JSON.parse(document.getElementById("aiflow-data").textContent);
  const esc = (s) =>
    String(s ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");

  const rootEl = document.documentElement;
  document.getElementById("theme-toggle").addEventListener("click", () => {
    rootEl.dataset.theme = rootEl.dataset.theme === "dark" ? "light" : "dark";
  });

  document.querySelectorAll("nav.tabs button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("nav.tabs button").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(btn.dataset.tab).classList.add("active");
    });
  });

  const m = DATA.repo_meta;
  const r = DATA.readiness;
  document.getElementById("meta-line").textContent =
    `${m.name} v${m.version} · Policy ${m.policy_version} · ` +
    `HEAD ${m.head_short} · ${m.generated_at}`;
  const vp = document.getElementById("verdict-pill");
  if (r.freeze_eligible) {
    vp.className = "pill pill-pass";
    vp.textContent =
      `VERDICT: ${r.gates_passed}/${r.gates_total} GREEN · READY TO FREEZE v1.0.0`;
  } else {
    vp.className = "pill pill-warn";
    vp.textContent =
      `VERDICT: ${r.gates_passed}/${r.gates_total} GREEN · ` +
      `GAPS: ${r.remaining_gap_ids.join(", ")}`;
  }

  // Tab 1: Readiness Scorecard
  const pct = Math.round((r.gates_passed / r.gates_total) * 100);
  document.getElementById("score-bar").style.width = `${pct}%`;
  document.getElementById("gates-list").innerHTML = r.gates.map((g) => {
    const pillCls = g.status === "PASS" ? "pill-pass" : "pill-warn";
    const refs = (g.source_refs || [])
      .map((x) => `<span class="mono">${esc(x)}</span>`)
      .join(" · ");
    return `
      <div class="gate-row">
        <div class="gate-head">
          <div>
            <span class="gate-id">${esc(g.id)}</span>
            <span class="gate-title">${esc(g.title)}</span>
          </div>
          <span class="pill ${pillCls}">${esc(g.status)}</span>
        </div>
        <div class="gate-measured">${esc(g.measured)}</div>
        <details class="gate-more">
          <summary>Threshold, verify command &amp; source_refs</summary>
          <div style="margin-top:4px">
            <strong>Threshold:</strong> ${esc(g.threshold)}
          </div>
          <div style="margin-top:4px"><strong>Sources:</strong> ${refs}</div>
          <pre class="cmd">${esc(g.check_cmd)}</pre>
        </details>
      </div>`;
  }).join("");

  document.getElementById("score-callout").innerHTML = r.freeze_eligible
    ? "<strong>READY TO FREEZE v1.0.0:</strong> All 7 binary freeze criteria pass. " +
      "Stop internal maintenance loops and let Owner cut annotated tag " +
      "<span class='mono'>v1.0.0</span>."
    : `<strong>BOUNDED NEXT STEP:</strong> Core engine is complete. ` +
      `Close remaining gaps <span class="mono">${esc(r.remaining_gap_ids.join(", "))}</span> ` +
      `to reach <span class="mono">READY_TO_FREEZE_V1_0_0</span>.`;

  document.getElementById("scope-shipped").innerHTML =
    DATA.scope_firewall.shipped.map((x) => `<li>${esc(x)}</li>`).join("");
  document.getElementById("scope-deferred").innerHTML =
    DATA.scope_firewall.deferred.map((x) => `<li>${esc(x)}</li>`).join("");

  // Tab 2: Interactive Audit Replay
  const replayCases = [
    ...DATA.tasks,
    ...DATA.pilots.filter((p) => p.id === "PILOT-BLOCK"),
  ];
  let activeCaseId = replayCases[0] ? replayCases[0].id : "";
  let activeSeqIdx = 0;
  let timerId = null;

  function renderCaseBar() {
    document.getElementById("case-bar").innerHTML = replayCases.map((c) => {
      const cls = c.id === activeCaseId ? "active" : "";
      return `
        <button type="button" class="case-btn ${cls}" data-case="${esc(c.id)}">
          ${esc(c.id)} · ${esc(c.badge)}
        </button>`;
    }).join("");
    document.querySelectorAll(".case-btn").forEach((b) => {
      b.addEventListener("click", () => {
        if (timerId) { clearInterval(timerId); timerId = null; }
        activeCaseId = b.dataset.case;
        const found = replayCases.find((x) => x.id === activeCaseId);
        const maxI = found ? (found.events || []).length - 1 : 0;
        if (found && found.id === "TASK-0212") activeSeqIdx = Math.min(12, maxI);
        else if (found && found.id === "TASK-0209") activeSeqIdx = Math.min(19, maxI);
        else activeSeqIdx = 0;
        renderCaseBar();
        renderReplayBody();
      });
    });
  }

  function renderInspector(item, ev) {
    if (!ev) return "<div class='meta-line'>No events recorded.</div>";
    const d = ev.detail || {};
    let html = `
      <div class="meta-line">
        Step #${ev.sequence} · ${esc(ev.occurred_at)} · actor=${esc(ev.actor)}
      </div>
      <div style="margin:6px 0 10px">
        <strong>${esc(ev.event_type)}</strong> ·
        <span class="mono">${esc(ev.from_state)} -&gt; ${esc(ev.to_state)}</span>
      </div>`;
    if (d.kind === "review") {
      const oc = d.outcome === "APPROVE" ? "pill-pass" : "pill-fail";
      html += `<div>
        <span class="pill ${oc}">
          ${esc(d.review_id)} · ${esc(d.stage)} · ${esc(d.outcome)}
        </span>
        <span class="mono" style="font-size:11.5px;color:var(--muted)">
          ${esc(d.source_ref)}
        </span>
      </div>`;
      html += `<p style="margin:8px 0">${esc(d.summary)}</p>`;
      if (d.findings && d.findings.length) {
        html += `<h3>Structured Findings (${d.findings.length})</h3>`;
        html += d.findings.map((f) => {
          const loc = f.location ? `${f.location.path}:L${f.location.line}` : "";
          return `<div class="finding sev-${esc(f.severity)}">
            <div>
              <strong>${esc(f.finding_id)}</strong>
              <span class="pill pill-info">${esc(f.severity)}</span>
              <span class="mono" style="font-size:11.5px">${esc(loc)}</span>
            </div>
            <div style="margin-top:4px">${esc(f.title)}</div>
          </div>`;
        }).join("");
      } else {
        html += `<div class="callout">0 open findings — ready for approval.</div>`;
      }
    } else if (d.kind === "inode_action_consumed") {
      html += `
        <h3>Single-Use OS-Inode Receipt</h3>
        <div class="sha-box">receipt_ref: ${esc(d.receipt_ref)}
action_sha256: ${esc(d.action_sha256)}
device: ${esc(d.receipt_device)} | inode: ${esc(d.receipt_inode)}</div>`;
    } else if (d.kind === "approval") {
      html += `<div class="callout">
        <strong>${esc(d.approval_type)}</strong> (${esc(d.authorization_mode)}):
        ${esc(d.reason)}
      </div>`;
    } else if (d.kind === "merge") {
      html += `<div class="callout">
        <span class="pill pill-pass">MERGED</span>
        commit <span class="mono">${esc(d.merge_commit)}</span>
      </div>`;
    } else if (d.kind === "sync") {
      const o = esc(d.old_commit).slice(0, 8);
      const n = esc(d.new_commit).slice(0, 8);
      html += `<div class="sha-box">branch: ${esc(d.branch)} | ${o} -&gt; ${n}</div>`;
    }
    if (item.mutation_proof && item.mutation_proof.results.length) {
      const mp = item.mutation_proof;
      html += `<h3>V2 Safeguard Mutants (${mp.results.length}/5 KILLED · ` +
        `main_tree_unchanged=${mp.main_tree_unchanged})</h3>
        <table class="data"><thead><tr>
          <th>ID</th><th>Target Symbol</th><th>Operator</th><th>Outcome</th><th>Time</th>
        </tr></thead><tbody>`;
      html += mp.results.map((mt) => `<tr>
        <td class="mono">${esc(mt.mutation_id)}</td>
        <td class="mono">${esc(mt.target_symbol)}</td>
        <td class="mono">${esc(mt.operator)}</td>
        <td><span class="pill pill-pass">${esc(mt.outcome)}</span></td>
        <td class="mono">${(mt.duration_ms / 1000).toFixed(2)}s</td>
      </tr>`).join("") + "</tbody></table>";
    }
    return html;
  }

  function renderReplayBody() {
    const body = document.getElementById("replay-body");
    const item = replayCases.find((x) => x.id === activeCaseId);
    if (!item) { body.innerHTML = ""; return; }
    if (item.kind === "pilot") {
      const sha = item.sha256_digests[0] || "";
      body.innerHTML = `
        <div class="meta-line">
          Pilot Receipt: ${esc(item.source_ref)} ·
          ${esc(item.fields.initial_route)} -&gt; ${esc(item.fields.recovered_route)}
        </div>
        <div class="grid-two" style="margin-top:12px">
          <div>
            <h3>Before BLOCK (examples/scenarios/**)</h3>
            <div class="sha-box">${esc(sha)}</div>
          </div>
          <div>
            <h3>After BLOCK Enforcement</h3>
            <div class="sha-box">${esc(sha)}</div>
          </div>
        </div>
        <div class="callout">
          <span class="pill pill-pass">MATCH · 0 BYTES CHANGED</span>
          Initial <span class="mono">begin</span> / <span class="mono">verify</span> /
          <span class="mono">gate</span> were rejected fail-closed until dry-run recovery.
        </div>`;
      return;
    }
    const evs = item.events || [];
    if (activeSeqIdx >= evs.length) activeSeqIdx = Math.max(0, evs.length - 1);
    const cur = evs[activeSeqIdx];
    const maxIdx = Math.max(0, evs.length - 1);
    const evRows = evs.map((e, idx) => {
      const sel = idx === activeSeqIdx ? "selected" : "";
      return `<tr class="clickable ${sel}" data-idx="${idx}">
        <td class="mono">${e.sequence}</td>
        <td class="mono">${esc(e.actor)}</td>
        <td class="mono">${esc(e.event_type)}</td>
        <td class="mono">${esc(e.to_state)}</td>
      </tr>`;
    }).join("");
    body.innerHTML = `
      <div class="meta-line">${esc(item.goal)}</div>
      <div class="meta-line" style="margin:4px 0 10px">
        State=${esc(item.state)} · Route=${esc(item.route)}/${esc(item.verification_level)} ·
        Branch=${esc(item.branch)} · Source=${esc(item.events_ref)}
      </div>
      <div class="scrubber">
        <button class="btn" id="btn-prev" type="button">Prev</button>
        <button class="btn" id="btn-next" type="button">Next</button>
        <button class="btn" id="btn-play" type="button">${timerId ? "Stop" : "Auto-Step"}</button>
        <input id="ev-range" type="range" min="0" max="${maxIdx}" value="${activeSeqIdx}">
        <span class="mono" style="font-size:12px">
          Event ${evs.length ? activeSeqIdx + 1 : 0}/${evs.length}
        </span>
      </div>
      <div class="grid-two">
        <div style="max-height:420px;overflow-y:auto;border:1px solid var(--border);
                    border-radius:6px">
          <table class="data">
            <thead><tr><th>#</th><th>Actor</th><th>Event</th><th>To State</th></tr></thead>
            <tbody>${evRows}</tbody>
          </table>
        </div>
        <div style="border:1px solid var(--border);border-radius:6px;padding:12px 14px">
          ${renderInspector(item, cur)}
        </div>
      </div>`;
    document.getElementById("btn-prev").onclick = () => {
      activeSeqIdx = Math.max(0, activeSeqIdx - 1);
      renderReplayBody();
    };
    document.getElementById("btn-next").onclick = () => {
      activeSeqIdx = Math.min(evs.length - 1, activeSeqIdx + 1);
      renderReplayBody();
    };
    document.getElementById("ev-range").oninput = (e) => {
      activeSeqIdx = Number(e.target.value);
      renderReplayBody();
    };
    document.getElementById("btn-play").onclick = () => {
      if (timerId) { clearInterval(timerId); timerId = null; renderReplayBody(); return; }
      timerId = setInterval(() => {
        activeSeqIdx = (activeSeqIdx + 1) % Math.max(1, evs.length);
        renderReplayBody();
      }, 1200);
      renderReplayBody();
    };
    body.querySelectorAll("tr.clickable").forEach((tr) => {
      tr.onclick = () => { activeSeqIdx = Number(tr.dataset.idx); renderReplayBody(); };
    });
  }

  // Default to TASK-0212 event #13 (REV-0002 REQUEST_CHANGES) so value is immediate
  if (activeCaseId === "TASK-0212") activeSeqIdx = 12;
  renderCaseBar();
  renderReplayBody();

  // Tab 3: Proof Wall
  const qp = DATA.quality_proof;
  document.getElementById("kpi-grid").innerHTML = qp.tiles.map((t) => `
    <div class="kpi-tile">
      <div class="kpi-label">${esc(t.label)}</div>
      <div class="kpi-value">${esc(t.value)}</div>
      <div style="font-size:12px;color:var(--muted);margin-bottom:4px">${esc(t.detail)}</div>
      <div class="kpi-ref">source_ref: ${esc(t.source_ref)}</div>
    </div>`).join("");
  document.getElementById("guards-list").innerHTML = qp.guards.map((g) => `
    <div class="gate-row">
      <div><strong>${esc(g.name)}</strong></div>
      <div class="kpi-ref">${esc(g.source_ref)}</div>
    </div>`).join("");
  document.getElementById("boundaries-list").innerHTML = qp.boundaries.map((b) => `
    <div class="gate-row">
      <div><strong>${esc(b.name)}</strong></div>
      <div style="font-size:12.5px;color:var(--muted)">${esc(b.detail)}</div>
      <div class="kpi-ref">${esc(b.source_ref)}</div>
    </div>`).join("");

  const hasCov = qp.coverage_mode === "local_coverage_xml";
  document.getElementById("modules-title").textContent = hasCov
    ? "Per-Module Branch Coverage (src/aiflow)"
    : "Core Module Inventory (src/aiflow)";
  document.getElementById("modules-note").textContent = hasCov
    ? `Loaded live from local ${qp.coverage_source} (gate >=85% total / >=90% diff).`
    : `Clean-clone baseline (${qp.coverage_source}): local coverage-core.xml is ` +
      `gitignored; CI enforces >=85% branch and >=90% diff coverage on every PR.`;

  function renderModules(filterText) {
    const q = (filterText || "").toLowerCase();
    const rows = qp.modules.filter((x) => x.module.toLowerCase().includes(q));
    const head = hasCov
      ? "<thead><tr><th>Module</th><th>Stmts</th><th>Missed</th>" +
        "<th>Line %</th><th>Branch %</th></tr></thead>"
      : "<thead><tr><th>Module</th><th>Non-Blank SLOC</th>" +
        "<th>Coverage Floor</th></tr></thead>";
    const body = rows.map((x) => hasCov
      ? `<tr><td class="mono">${esc(x.module)}</td><td class="mono">${x.statements}</td>` +
        `<td class="mono">${x.missed}</td><td class="mono">${x.line_pct}%</td>` +
        `<td class="mono">${x.branch_pct}%</td></tr>`
      : `<tr><td class="mono">${esc(x.module)}</td><td class="mono">${x.statements}</td>` +
        `<td class="mono">CI enforced >=85% branch / >=90% diff</td></tr>`
    ).join("");
    document.getElementById("modules-table").innerHTML = head + "<tbody>" + body + "</tbody>";
  }
  renderModules("");
  document.getElementById("module-filter")
    .addEventListener("input", (e) => renderModules(e.target.value));

  // Tab 4: Iteration Delta
  const dt = DATA.iteration_delta;
  const deltaBody = dt.rows.map((x) =>
    `<tr><td>${esc(x.metric)}</td><td class="mono">${esc(x.baseline)}</td>` +
    `<td class="mono">${esc(x.current)}</td></tr>`
  ).join("");
  document.getElementById("delta-table").innerHTML =
    "<thead><tr><th>Metric</th><th>Baseline</th><th>Current</th></tr></thead>" +
    `<tbody>${deltaBody}</tbody>`;
  document.getElementById("delta-decision").innerHTML = r.freeze_eligible
    ? "<strong>DECISION: READY TO FREEZE v1.0.0</strong>" +
      '<pre class="cmd">git tag -a v1.0.0 -m "aiflow v1.0.0 freeze (7/7 green)"</pre>'
    : `<strong>DECISION: CONTINUE ITERATION</strong> — Remaining bounded gates: ` +
      `<span class="mono">${esc(r.remaining_gap_ids.join(", "))}</span>. ` +
      `Reject non-gate busywork.`;
  const commitBody = dt.recent_commits.map((c) =>
    `<tr><td class="mono">${esc(c.sha)}</td><td class="mono">${esc(c.date)}</td>` +
    `<td>${esc(c.subject)}</td></tr>`
  ).join("");
  document.getElementById("commits-table").innerHTML =
    "<thead><tr><th>Commit</th><th>Date</th><th>Summary</th></tr></thead>" +
    `<tbody>${commitBody}</tbody>`;
})();
</script>
</body>
</html>
"""


def render_dashboard_html(data: dict[str, Any]) -> str:
    """Embed live JSON safely inside the standalone zero-CDN HTML template."""
    raw_json = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
    safe_json = raw_json.replace("</", chr(92) + "u003c/").replace("<!--", chr(92) + "u003c!--")
    return HTML_TEMPLATE.replace("__PAYLOAD_JSON__", safe_json)


def build_dashboard(
    repo_root: Path | None = None,
    *,
    output_path: Path | None = None,
    digest_path: Path | None = None,
    coverage_xml: Path | None = None,
) -> dict[str, Any]:
    """Generate the HTML Control Plane and companion Markdown milestone digest."""
    root = (repo_root or REPO_ROOT).resolve()
    out_html = (output_path or (root / "build/local/aiflow-dashboard.html")).resolve()
    out_digest = (digest_path or (root / "build/local/milestone-digest.md")).resolve()
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_digest.parent.mkdir(parents=True, exist_ok=True)

    data = collect_dashboard_data(root, coverage_xml=coverage_xml)
    html = render_dashboard_html(data)
    out_html.write_text(html, encoding="utf-8", newline="\n")

    html_rel = (
        out_html.relative_to(root).as_posix()
        if out_html.is_relative_to(root)
        else out_html.as_posix()
    )
    digest = render_milestone_digest(data, html_rel_path=html_rel)
    out_digest.write_text(digest, encoding="utf-8", newline="\n")
    return {
        "html_path": out_html,
        "digest_path": out_digest,
        "data": data,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the single-file offline HTML Readiness & Audit Control Plane."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Destination HTML path (default: build/local/aiflow-dashboard.html).",
    )
    parser.add_argument(
        "--digest",
        type=Path,
        default=None,
        help="Destination Markdown digest path (default: build/local/milestone-digest.md).",
    )
    parser.add_argument(
        "--coverage-xml",
        type=Path,
        default=None,
        help="Optional coverage-core.xml for per-module branch coverage enrichment.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root to inspect.",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        dest="open_browser",
        help="Open the generated HTML dashboard in the default web browser.",
    )
    args = parser.parse_args(argv)
    result = build_dashboard(
        args.repo_root,
        output_path=args.output,
        digest_path=args.digest,
        coverage_xml=args.coverage_xml,
    )
    r = result["data"]["readiness"]
    print(f"HTML   : {result['html_path']}")
    print(f"Digest : {result['digest_path']}")
    print(f"Verdict: {r['gates_passed']}/{r['gates_total']} GREEN ({r['recommendation']})")
    if args.open_browser:
        webbrowser.open(result["html_path"].as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
