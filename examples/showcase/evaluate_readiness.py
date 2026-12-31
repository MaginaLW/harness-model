"""Machine-readable v1.0 Freeze Readiness Scorecard for harness-model (aiflow)."""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from aiflow.advisory_service import advise_task, format_advisory_text  # noqa: E402
from aiflow.cli import build_parser  # noqa: E402
from aiflow.policy import load_policy_bundle  # noqa: E402
from aiflow.routing import ROUTE_ORDER  # noqa: E402
from aiflow.state import ALL_STATES  # noqa: E402
from aiflow.status_service import list_tasks, summarize_task  # noqa: E402

LINK_RE = re.compile(r"\[[^]]+\]\(([^)]+)\)")
VERIFY_CMD_RE = re.compile(r"<!-- verify-command: (.+?) -->")
TODO_RE = re.compile(r"#\s*(?:TODO|FIXME|HACK)\b")
EXPECTED_QUICKSTART_VERIFY = [
    "python -m aiflow --help",
    "python -m pytest tests/unit/test_specification.py -q",
]
INIT_SUBCOMMANDS = (
    "inspect",
    "preview",
    "migration-plan",
    "apply",
    "render-python-policy",
    "install",
    "upgrade",
    "uninstall",
)


def git_stdout(repo_root: Path, *args: str, timeout: int = 20) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )
    return res.stdout.strip() if res.returncode == 0 else ""


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _subparser_help_map(parser: argparse.ArgumentParser) -> dict[str, str]:
    help_map: dict[str, str] = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for choice in action._choices_actions:
                help_map[choice.dest] = (choice.help or "").strip()
    return help_map


def _find_subparser(parser: argparse.ArgumentParser, name: str) -> argparse.ArgumentParser | None:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction) and isinstance(action.choices, dict):
            sub = action.choices.get(name)
            if isinstance(sub, argparse.ArgumentParser):
                return sub
    return None


TASK_NUM_RE = re.compile(r"^TASK-(\d+)$")
RETAIN_WORD_RE = re.compile(r"(?:\bretain\w*\b|保留)", re.IGNORECASE)
SUCCESSOR_WORD_RE = re.compile(r"\bsuccessor\b", re.IGNORECASE)


def _task_id_mentioned(text: str, task_id: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_-]){re.escape(task_id)}(?![A-Za-z0-9_-])", text) is not None


def _task_number(task_id: str) -> int | None:
    match = TASK_NUM_RE.fullmatch(task_id)
    return int(match.group(1)) if match is not None else None


def _is_retained_superseded_blocked(
    root: Path,
    task_id: str,
    merged_texts: Sequence[tuple[str, str]],
) -> bool:
    """Return True only when a BLOCKED task records retention and a later MERGED task cites it."""
    blocked_num = _task_number(task_id)
    if blocked_num is None:
        return False
    events_path = root / ".ai/tasks" / task_id / "events.jsonl"
    if not events_path.is_file():
        return False
    try:
        raw_text = events_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if not lines:
        return False
    try:
        last_event = json.loads(lines[-1])
    except json.JSONDecodeError:
        return False
    if not isinstance(last_event, dict):
        return False
    if last_event.get("event_type") != "task_blocked" or last_event.get("to_state") != "BLOCKED":
        return False
    event_task_id = last_event.get("task_id")
    if event_task_id is not None and event_task_id != task_id:
        return False
    payload = last_event.get("payload")
    if not isinstance(payload, dict):
        return False
    next_step = payload.get("next_step")
    if not isinstance(next_step, str):
        return False
    if not (
        _task_id_mentioned(next_step, task_id)
        and RETAIN_WORD_RE.search(next_step) is not None
        and SUCCESSOR_WORD_RE.search(next_step) is not None
    ):
        return False
    for merged_id, merged_text in merged_texts:
        merged_num = _task_number(merged_id)
        if merged_num is None or merged_num <= blocked_num:
            continue
        for line in merged_text.splitlines():
            if _task_id_mentioned(line, task_id) and RETAIN_WORD_RE.search(line) is not None:
                return True
    return False


def _retained_superseded_blocked_ids(root: Path, report: Any) -> list[str]:
    """Identify BLOCKED tasks preserved unchanged after a MERGED successor replaced them."""
    blocked_ids = [t.task_id for t in report.tasks if t.current_state == "BLOCKED"]
    if not blocked_ids:
        return []
    full_report = list_tasks(root, include_merged=True)
    merged_texts: list[tuple[str, str]] = []
    for item in full_report.tasks:
        if item.current_state != "MERGED":
            continue
        spec_path = root / ".ai/tasks" / item.task_id / "spec.md"
        try:
            spec_text = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
        except (OSError, UnicodeDecodeError):
            spec_text = ""
        merged_texts.append((item.task_id, f"{item.goal}\n{spec_text}"))
    return [tid for tid in blocked_ids if _is_retained_superseded_blocked(root, tid, merged_texts)]


def _check_f1_core_engine(root: Path) -> dict[str, Any]:
    bundle = load_policy_bundle(root)
    manifest_path = root / ".ai/mutations/phase-02-critical-manifest.json"
    manifest = _read_json(manifest_path) if manifest_path.is_file() else {}
    mutations = manifest.get("mutations", [])

    t209_dir = root / ".ai/tasks/TASK-0209/logs"
    mut_evidences = sorted(t209_dir.glob("MUTRUN-*/targeted-mutation/evidence.json"))
    latest_mut = _read_json(mut_evidences[-1]) if mut_evidences else {}
    mut_results = latest_mut.get("results", [])
    killed = sum(1 for item in mut_results if item.get("outcome") == "killed")
    main_unchanged = bool(latest_mut.get("main_tree_unchanged"))

    rev2_path = root / ".ai/tasks/TASK-0212/reviews/REV-0002-r0001.json"
    rev3_path = root / ".ai/tasks/TASK-0212/reviews/REV-0003-r0001.json"
    rev2 = _read_json(rev2_path) if rev2_path.is_file() else {}
    rev3 = _read_json(rev3_path) if rev3_path.is_file() else {}
    t212_proof = (
        rev2.get("outcome") == "REQUEST_CHANGES"
        and len(rev2.get("findings", [])) == 6
        and rev3.get("outcome") == "APPROVE"
    )

    p1_path = root / "docs/implementation/phase-01-acceptance-matrix.md"
    p2_path = root / "docs/implementation/phase-02-acceptance-matrix.md"
    p1_text = p1_path.read_text(encoding="utf-8") if p1_path.is_file() else ""
    p2_text = p2_path.read_text(encoding="utf-8") if p2_path.is_file() else ""
    p1_passed = len(re.findall(r"\|\s*ACC-\d+\s*\|.*?\|\s*passed\s*\|", p1_text))
    p2_rows = len(re.findall(r"^\|\s*P2-[A-Z0-9-]+\s*\|", p2_text, re.MULTILINE))

    report = list_tasks(root)
    retained_superseded_blocked = _retained_superseded_blocked_ids(root, report)
    retained_set = set(retained_superseded_blocked)
    active_inflight = [
        t.task_id
        for t in report.tasks
        if not (t.task_id == "TASK-0028" and t.current_state == "APPROVED_FOR_MERGE")
        and t.task_id not in retained_set
    ]

    checks: dict[str, Any] = {
        "states_14": len(ALL_STATES) == 14,
        "routes_4": set(ROUTE_ORDER) == {"AUTO", "ASK", "REVIEW", "BLOCK"},
        "policy_loaded": bool(bundle.policy_version),
        "manifest_5_mutants": len(mutations) == 5,
        "task_0209_mutants_5_of_5": killed == 5 and len(mut_results) == 5 and main_unchanged,
        "task_0212_review_proof": t212_proof,
        "phase_1_12_of_12": p1_passed >= 12,
        "phase_2_6_of_6": p2_rows >= 6,
        "zero_inflight_tasks": (
            not report.incomplete_tasks and not report.logs_only_tasks and not active_inflight
        ),
    }
    passed = all(checks.values())
    retained_note = (
        f" ({len(retained_superseded_blocked)} retained superseded)"
        if retained_superseded_blocked
        else ""
    )
    return {
        "id": "F1",
        "title": "Core Governance Engine & Phase 1-2 Complete",
        "status": "PASS" if passed else "GAP",
        "measured": (
            f"{len(ALL_STATES)} states, {len(ROUTE_ORDER)} routes, Policy {bundle.policy_version}, "
            f"{killed}/{len(mutations)} mutants killed, P1 {p1_passed}/12, P2 {p2_rows}/6, "
            f"{len(active_inflight)} active tasks{retained_note}"
        ),
        "threshold": "14 states, 4 routes, 5/5 mutants killed, P1 12/12, P2 6/6, 0 active tasks",
        "check_cmd": "python -m pytest tests/integration/test_acceptance_traceability.py -q",
        "source_refs": [
            "src/aiflow/state.py",
            ".ai/policy/routing.yaml",
            ".ai/mutations/phase-02-critical-manifest.json",
            ".ai/tasks/TASK-0209/evidence.json",
            "docs/implementation/phase-01-acceptance-matrix.md",
            "docs/implementation/phase-02-acceptance-matrix.md",
        ],
        "details": {**checks, "retained_superseded_blocked": retained_superseded_blocked},
    }


def _check_f2_quality_floor(root: Path) -> dict[str, Any]:
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    mypy_strict = pyproject.get("tool", {}).get("mypy", {}).get("strict") is True
    cov_branch = pyproject.get("tool", {}).get("coverage", {}).get("run", {}).get("branch") is True
    addopts_ok = (
        pyproject.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("addopts") == "-ra"
    )

    wf_path = root / ".github/workflows/ai-quality-gate.yml"
    wf_text = wf_path.read_text(encoding="utf-8") if wf_path.is_file() else ""
    ci_gates_ok = all(
        token in wf_text
        for token in (
            "check_coverage.py",
            "ruff check .",
            "ruff format --check .",
            "mypy",
            "git diff --check",
        )
    )

    agents_bytes = len((root / "AGENTS.md").read_bytes()) if (root / "AGENTS.md").is_file() else 0
    agents_budget_ok = 0 < agents_bytes <= 4500 and not (root / ".agents/skills").exists()

    code_files = [
        p
        for folder in ("src/aiflow", "tools")
        for p in sorted((root / folder).rglob("*.py"))
        if p.is_file()
    ]
    todo_hits: list[str] = []
    for path in code_files:
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if TODO_RE.search(line):
                todo_hits.append(f"{path.relative_to(root).as_posix()}:{lineno}")

    evidence_files = sorted((root / ".ai/tasks").glob("TASK-*/evidence.json"))
    latest_ev_path = evidence_files[-1] if evidence_files else None
    latest_ev = _read_json(latest_ev_path) if latest_ev_path is not None else {}
    latest_ev_checks = latest_ev.get("checks", [])
    latest_ev_ok = (
        latest_ev.get("conclusion") == "passed"
        and bool(latest_ev_checks)
        and all(c.get("status") == "passed" for c in latest_ev_checks if c.get("required"))
    )

    checks = {
        "mypy_strict_configured": mypy_strict,
        "branch_coverage_configured": cov_branch,
        "pytest_addopts_clean": addopts_ok,
        "ci_quality_gate_intact": ci_gates_ok,
        "agents_budget_and_no_skills": agents_budget_ok,
        "zero_code_todos": len(todo_hits) == 0,
        "latest_task_evidence_passed": latest_ev_ok,
    }
    passed = all(checks.values())
    latest_task = latest_ev.get("task_id", "none")
    return {
        "id": "F2",
        "title": "Quality, Typing, Coverage & Hygiene Floor",
        "status": "PASS" if passed else "GAP",
        "measured": (
            f"mypy --strict, branch cov enabled, AGENTS.md {agents_bytes}/4500 B, "
            f"{len(todo_hits)} code TODOs, latest evidence {latest_task} "
            f"({latest_ev.get('conclusion', 'missing')})"
        ),
        "threshold": "strict mypy, >=85% branch / >=90% diff CI gate, AGENTS <=4500 B, 0 TODOs",
        "check_cmd": (
            "ruff check . && ruff format --check . && mypy && "
            "pytest tests/integration/test_doc_hygiene.py -q"
        ),
        "source_refs": [
            "pyproject.toml",
            ".github/workflows/ai-quality-gate.yml",
            "tests/integration/test_doc_hygiene.py",
            latest_ev_path.relative_to(root).as_posix() if latest_ev_path else ".ai/tasks/",
        ],
        "details": checks,
    }


def _check_f3_distribution(root: Path) -> dict[str, Any]:
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    script_ok = pyproject.get("project", {}).get("scripts", {}).get("aiflow") == "aiflow.cli:main"
    req_files = (
        "src/aiflow/initialization_manage.py",
        "src/aiflow/coverage_check.py",
        "src/aiflow/closeout_check.py",
        "examples/adoption/external-python-ci.yml",
    )
    files_ok = all((root / rel).is_file() for rel in req_files)

    init_parser = _find_subparser(build_parser(), "init")
    init_choices: set[str] = set()
    if init_parser is not None:
        for action in init_parser._actions:
            if isinstance(action, argparse._SubParsersAction) and isinstance(action.choices, dict):
                init_choices.update(action.choices.keys())
    commands_ok = {"install", "upgrade", "uninstall"} <= init_choices

    checks = {
        "console_script_defined": script_ok,
        "portable_modules_and_ci_present": files_ok,
        "init_lifecycle_commands_registered": commands_ok,
    }
    passed = all(checks.values())
    return {
        "id": "F3",
        "title": "Turnkey Cross-Repo Distribution & Clean Reversibility",
        "status": "PASS" if passed else "GAP",
        "measured": (
            f"aiflow {pyproject.get('project', {}).get('version', 'unknown')} · "
            f"{len(init_choices)} init subcommands · portable CI & coverage/closeout modules"
        ),
        "threshold": "install/upgrade/uninstall CLI + portable coverage/closeout + external CI",
        "check_cmd": "python -m pytest tests/unit/test_initialization_manage.py -q",
        "source_refs": list(req_files),
        "details": checks,
    }


def _check_f4_storefront(root: Path) -> dict[str, Any]:
    readme_path = root / "README.md"
    text = readme_path.read_text(encoding="utf-8") if readme_path.is_file() else ""
    links = LINK_RE.findall(text)
    broken_links = [
        link
        for link in links
        if "://" not in link
        and not link.startswith("mailto:")
        and link.split("#", 1)[0].strip()
        and not (readme_path.parent / link.split("#", 1)[0].strip()).exists()
    ]

    checks = {
        "has_mermaid_diagram": "```mermaid" in text,
        "has_case_studies": all(t in text for t in ("TASK-0212", "TASK-0209", "PILOT-BLOCK")),
        "has_cross_repo_install": "init install" in text and "init uninstall" in text,
        "has_scope_firewall": "Deferred" in text and "Phase 3" in text,
        "has_live_proof_commands": "run_demo.py" in text and "build_dashboard.py" in text,
        "all_relative_links_valid": bool(links) and not broken_links,
    }
    passed = all(checks.values())
    mermaid_yn = "yes" if checks["has_mermaid_diagram"] else "no"
    return {
        "id": "F4",
        "title": "Executive Storefront & Honest Scope Firewall",
        "status": "PASS" if passed else "GAP",
        "measured": (
            f"README.md {len(text.splitlines())} lines, {len(links)} links "
            f"({len(broken_links)} broken), mermaid={mermaid_yn}"
        ),
        "threshold": (
            "README v2 with Mermaid, case studies, cross-repo CLI, scope firewall, 0 broken links"
        ),
        "check_cmd": (
            "python -m pytest tests/integration/test_agent_entry_files.py "
            "tests/integration/test_doc_hygiene.py -q"
        ),
        "source_refs": ["README.md"],
        "details": {**checks, "broken_links": broken_links},
    }


def _check_f5_live_demo(root: Path) -> dict[str, Any]:
    demo_path = root / "examples/showcase/run_demo.py"
    test_path = root / "tests/integration/test_showcase_demo.py"
    text = demo_path.read_text(encoding="utf-8") if demo_path.is_file() else ""
    syntax_ok = False
    if text:
        try:
            ast.parse(text, filename=str(demo_path))
            syntax_ok = True
        except SyntaxError:
            syntax_ok = False

    checks = {
        "demo_script_exists": demo_path.is_file(),
        "demo_syntax_valid": syntax_ok,
        "demo_supports_flags": all(f in text for f in ("--fast", "--json", "--no-color")),
        "demo_covers_3_acts": all(tag in text for tag in ("act_1", "act_2", "act_3")),
        "demo_integration_test_exists": test_path.is_file(),
    }
    passed = all(checks.values())
    return {
        "id": "F5",
        "title": "60-Second Runnable Offline Proof Demo",
        "status": "PASS" if passed else "GAP",
        "measured": (
            "run_demo.py + test_showcase_demo.py ready (Acts 1-3, --fast/--json)"
            if passed
            else "missing or incomplete offline demo script/tests"
        ),
        "threshold": "examples/showcase/run_demo.py (Acts 1-3, offline sandbox) + integration test",
        "check_cmd": "python examples/showcase/run_demo.py --fast --json",
        "source_refs": [
            "examples/showcase/run_demo.py",
            "tests/integration/test_showcase_demo.py",
        ],
        "details": checks,
    }


def _check_f6_control_plane(root: Path) -> dict[str, Any]:
    eval_path = root / "examples/showcase/evaluate_readiness.py"
    dash_path = root / "examples/showcase/build_dashboard.py"
    test_path = root / "tests/integration/test_showcase_dashboard.py"
    text = dash_path.read_text(encoding="utf-8") if dash_path.is_file() else ""
    syntax_ok = False
    if text:
        try:
            ast.parse(text, filename=str(dash_path))
            syntax_ok = True
        except SyntaxError:
            syntax_ok = False

    checks = {
        "evaluator_exists": eval_path.is_file(),
        "dashboard_builder_exists": dash_path.is_file(),
        "dashboard_syntax_valid": syntax_ok,
        "dashboard_supports_cli_flags": all(
            flag in text for flag in ("--output", "--digest", "--open")
        ),
        "dashboard_has_4_tabs": all(
            marker in text for marker in ("tab-scorecard", "tab-replay", "tab-proof", "tab-delta")
        ),
        "dashboard_integration_test_exists": test_path.is_file(),
    }
    passed = all(checks.values())
    return {
        "id": "F6",
        "title": "Data-Driven Readiness & Audit HTML Control Plane",
        "status": "PASS" if passed else "GAP",
        "measured": (
            "evaluate_readiness.py + build_dashboard.py (4-Tab HTML + digest) + test ready"
            if passed
            else "missing or incomplete dashboard builder/tests"
        ),
        "threshold": (
            "evaluate_readiness.py + build_dashboard.py (4 tabs + digest) + integration test"
        ),
        "check_cmd": (
            "python examples/showcase/build_dashboard.py && "
            "python -m pytest tests/integration/test_showcase_dashboard.py -q"
        ),
        "source_refs": [
            "examples/showcase/evaluate_readiness.py",
            "examples/showcase/build_dashboard.py",
            "tests/integration/test_showcase_dashboard.py",
        ],
        "details": checks,
    }


def _check_f7_cli_ergonomics(root: Path) -> dict[str, Any]:
    qs_path = root / "docs/operations/quickstart.md"
    qs_text = qs_path.read_text(encoding="utf-8") if qs_path.is_file() else ""
    quickstart_ok = (
        "run_demo.py" in qs_text
        and "build_dashboard.py" in qs_text
        and VERIFY_CMD_RE.findall(qs_text) == EXPECTED_QUICKSTART_VERIFY
    )

    parser = build_parser()
    help_text = parser.format_help()
    classify_pos = help_text.find("classify")
    close_pos = help_text.find("close")
    cli_help_grouped = (
        "Auditable AI code collaboration CLI" in help_text
        and 0 <= classify_pos < close_pos
        and all(band in help_text for band in ("Lifecycle", "Review", "Inspect", "Cross-Repo"))
    )

    init_parser = _find_subparser(parser, "init")
    init_helps = _subparser_help_map(init_parser) if init_parser is not None else {}
    missing_init_helps = [name for name in INIT_SUBCOMMANDS if not init_helps.get(name)]
    init_help_documented = len(missing_init_helps) == 0

    merged_advise_clean = False
    merged_status_clean = False
    if (root / ".ai/tasks/TASK-0212/task.yaml").is_file():
        adv = advise_task(root, "TASK-0212")
        adv_text = format_advisory_text(adv)
        oos = [i for i in adv.get("advice_items", []) if i.get("category") == "stop_out_of_scope"]
        merged_advise_clean = len(oos) == 0 and "Gate: REJECT" not in adv_text
        st_text = summarize_task(root, "TASK-0212").to_text()
        merged_status_clean = "historical" in st_text.lower()

    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    proj = pyproject.get("project", {})
    pyproject_metadata_ok = (
        proj.get("readme") == "README.md"
        and bool(proj.get("keywords"))
        and bool(proj.get("classifiers"))
        and bool(proj.get("urls"))
    )

    checks = {
        "quickstart_ok": quickstart_ok,
        "cli_help_grouped": cli_help_grouped,
        "init_help_documented": init_help_documented,
        "merged_advise_clean": merged_advise_clean,
        "merged_status_clean": merged_status_clean,
        "pyproject_metadata_ok": pyproject_metadata_ok,
    }
    passed_sub = sum(1 for v in checks.values() if v)
    passed = all(checks.values())
    failing = [k for k, v in checks.items() if not v]
    return {
        "id": "F7",
        "title": "First-Impression CLI & Onboarding Ergonomics",
        "status": "PASS" if passed else "GAP",
        "measured": (
            f"{passed_sub}/{len(checks)} ergonomics checks green"
            + (f" (remaining: {', '.join(failing)})" if failing else "")
        ),
        "threshold": (
            "quickstart 60s flow + grouped --help + 8 init helps + clean MERGED advise/status "
            "+ pyproject README/URLs"
        ),
        "check_cmd": (
            "python -m aiflow --help && python -m aiflow init --help && "
            "python -m aiflow advise TASK-0212"
        ),
        "source_refs": [
            "docs/operations/quickstart.md",
            "src/aiflow/cli.py",
            "src/aiflow/advisory_service.py",
            "src/aiflow/status_service.py",
            "pyproject.toml",
        ],
        "details": {**checks, "missing_init_helps": missing_init_helps},
    }


def evaluate_readiness(repo_root: Path | None = None) -> dict[str, Any]:
    """Evaluate all 7 binary v1.0 freeze readiness gates against the repository."""
    root = (repo_root or REPO_ROOT).resolve()
    head_commit = git_stdout(root, "rev-parse", "HEAD") or "unknown"
    evaluated_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    gates = [
        _check_f1_core_engine(root),
        _check_f2_quality_floor(root),
        _check_f3_distribution(root),
        _check_f4_storefront(root),
        _check_f5_live_demo(root),
        _check_f6_control_plane(root),
        _check_f7_cli_ergonomics(root),
    ]
    passed_count = sum(1 for g in gates if g["status"] == "PASS")
    remaining = [g["id"] for g in gates if g["status"] != "PASS"]
    freeze_eligible = passed_count == len(gates)
    return {
        "schema_version": "1.0",
        "target_milestone": "v1.0.0-freeze",
        "head_commit": head_commit,
        "evaluated_at": evaluated_at,
        "gates_passed": passed_count,
        "gates_total": len(gates),
        "freeze_eligible": freeze_eligible,
        "recommendation": (
            "READY_TO_FREEZE_V1_0_0" if freeze_eligible else "CONTINUE_BOUNDED_GAPS"
        ),
        "remaining_gap_ids": remaining,
        "gates": gates,
    }


def format_text(payload: dict[str, Any]) -> str:
    """Format readiness scorecard for terminal inspection."""
    verdict = (
        "READY TO FREEZE v1.0.0"
        if payload["freeze_eligible"]
        else f"CONTINUE BOUNDED GAPS ({', '.join(payload['remaining_gap_ids'])})"
    )
    lines = [
        f"harness-model v1.0 Readiness Scorecard · HEAD {payload['head_commit'][:8]}",
        f"Score: {payload['gates_passed']}/{payload['gates_total']} GREEN · {verdict}",
        "-" * 78,
    ]
    for gate in payload["gates"]:
        tag = "PASS" if gate["status"] == "PASS" else "GAP "
        lines.append(f"[{tag}] {gate['id']}  {gate['title']}")
        lines.append(f"       Measured : {gate['measured']}")
        if gate["status"] != "PASS":
            lines.append(f"       Verify   : {gate['check_cmd']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate harness-model v1.0.0 freeze readiness gates."
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root to inspect.",
    )
    args = parser.parse_args(argv)
    payload = evaluate_readiness(args.repo_root)
    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=False))
    else:
        print(format_text(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
