"""Cross-platform integration tests for evaluate_readiness.py and build_dashboard.py."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EVAL_SCRIPT = ROOT / "examples/showcase/evaluate_readiness.py"
DASH_SCRIPT = ROOT / "examples/showcase/build_dashboard.py"
DATA_SCRIPT_RE = re.compile(
    r'<script id="aiflow-data" type="application/json">(.*?)</script>',
    re.DOTALL,
)


def test_evaluate_readiness_json_contract_and_gates() -> None:
    res = subprocess.run(
        [sys.executable, str(EVAL_SCRIPT), "--format", "json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, (res.stdout, res.stderr)
    payload = json.loads(res.stdout)

    assert payload["schema_version"] == "1.0"
    assert payload["target_milestone"] == "v1.0.0-freeze"
    assert isinstance(payload["head_commit"], str) and len(payload["head_commit"]) >= 7
    assert payload["gates_total"] == 7
    assert isinstance(payload["gates_passed"], int)
    assert isinstance(payload["freeze_eligible"], bool)
    assert payload["freeze_eligible"] == (payload["gates_passed"] == 7)
    assert payload["recommendation"] in {"READY_TO_FREEZE_V1_0_0", "CONTINUE_BOUNDED_GAPS"}
    assert [g["id"] for g in payload["gates"]] == ["F1", "F2", "F3", "F4", "F5", "F6", "F7"]

    by_id = {g["id"]: g for g in payload["gates"]}
    for required_green in ("F3", "F4", "F5", "F6", "F7"):
        assert by_id[required_green]["status"] == "PASS", by_id[required_green]
    f1_details = by_id["F1"]["details"]
    for static_key in (
        "states_14",
        "routes_4",
        "policy_loaded",
        "manifest_5_mutants",
        "task_0209_mutants_5_of_5",
        "task_0212_review_proof",
        "phase_1_12_of_12",
        "phase_2_6_of_6",
    ):
        assert f1_details[static_key] is True, f1_details
    expected_f1_status = "PASS" if f1_details["zero_inflight_tasks"] else "GAP"
    assert by_id["F1"]["status"] == expected_f1_status, by_id["F1"]

    f2_details = by_id["F2"]["details"]
    for static_key in (
        "mypy_strict_configured",
        "branch_coverage_configured",
        "pytest_addopts_clean",
        "ci_quality_gate_intact",
        "agents_budget_and_no_skills",
        "zero_code_todos",
    ):
        assert f2_details[static_key] is True, f2_details
    if f1_details["zero_inflight_tasks"]:
        assert by_id["F2"]["status"] == "PASS", by_id["F2"]
    else:
        expected_f2_status = "PASS" if f2_details["latest_task_evidence_passed"] else "GAP"
        assert by_id["F2"]["status"] == expected_f2_status, by_id["F2"]


def test_build_dashboard_generates_offline_html_and_digest(tmp_path: Path) -> None:
    out_html = tmp_path / "dashboard.html"
    out_digest = tmp_path / "milestone-digest.md"

    res = subprocess.run(
        [
            sys.executable,
            str(DASH_SCRIPT),
            "--output",
            str(out_html),
            "--digest",
            str(out_digest),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, (res.stdout, res.stderr)
    assert out_html.is_file()
    assert out_digest.is_file()

    html = out_html.read_text(encoding="utf-8")
    assert "http://" not in html and "https://" not in html
    for tab_id in ("tab-scorecard", "tab-replay", "tab-proof", "tab-delta"):
        assert tab_id in html

    match = DATA_SCRIPT_RE.search(html)
    assert match is not None
    embedded = json.loads(match.group(1))
    assert embedded["readiness"]["gates_total"] == 7

    tasks_by_id = {t["id"]: t for t in embedded["tasks"]}
    assert "TASK-0212" in tasks_by_id
    assert "TASK-0209" in tasks_by_id
    rev2_ev = next(
        e for e in tasks_by_id["TASK-0212"]["events"] if e["detail"].get("review_id") == "REV-0002"
    )
    assert len(rev2_ev["detail"]["findings"]) == 6

    mut_results = tasks_by_id["TASK-0209"]["mutation_proof"]["results"]
    assert len(mut_results) == 5
    assert all(m["outcome"] == "killed" for m in mut_results)

    pilots_by_id = {p["id"]: p for p in embedded["pilots"]}
    assert "PILOT-BLOCK" in pilots_by_id
    assert (
        "2bb167e09f0a07ad1ab32eb659c07cfe0c6179329b88df1ba8299c2bc3fbfca5"
        in pilots_by_id["PILOT-BLOCK"]["sha256_digests"]
    )

    digest = out_digest.read_text(encoding="utf-8")
    assert "harness-model Milestone Digest" in digest
    assert "/7 GREEN" in digest
    assert len(digest.splitlines()) <= 35


def test_retained_superseded_blocked_detection_is_fail_closed(tmp_path: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("evaluate_readiness_mod", EVAL_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    payload = mod.evaluate_readiness(ROOT)
    by_id = {g["id"]: g for g in payload["gates"]}
    retained = by_id["F1"]["details"]["retained_superseded_blocked"]
    assert "TASK-0246" in retained and "TASK-0248" in retained
    assert by_id["F1"]["details"]["zero_inflight_tasks"] is True
    assert payload["gates_passed"] == 7
    assert payload["freeze_eligible"] is True
    assert payload["recommendation"] == "READY_TO_FREEZE_V1_0_0"

    def _write_events(task_id: str, events: list[dict[str, object]]) -> None:
        task_dir = tmp_path / ".ai/tasks" / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "events.jsonl").write_text(
            "\n".join(json.dumps(ev) for ev in events) + "\n",
            encoding="utf-8",
        )

    retained_event = {
        "event_type": "task_blocked",
        "to_state": "BLOCKED",
        "payload": {
            "next_step": "Retain TASK-9001 unchanged after blocking in a successor REVIEW task."
        },
    }
    _write_events("TASK-9001", [retained_event])
    assert mod._is_retained_superseded_blocked(tmp_path, "TASK-9001", []) is False
    assert (
        mod._is_retained_superseded_blocked(
            tmp_path,
            "TASK-9001",
            [("TASK-9002", "Unrelated merged task without citation")],
        )
        is False
    )
    assert (
        mod._is_retained_superseded_blocked(
            tmp_path,
            "TASK-9001",
            [("TASK-9002", "Retain blocked TASK-9001 unchanged and deliver fix.")],
        )
        is True
    )

    non_retained_event = {
        "event_type": "task_blocked",
        "to_state": "BLOCKED",
        "payload": {"next_step": "Wait for human resolution of TASK-9003."},
    }
    _write_events("TASK-9003", [non_retained_event])
    assert (
        mod._is_retained_superseded_blocked(
            tmp_path,
            "TASK-9003",
            [("TASK-9004", "Retain blocked TASK-9003 unchanged.")],
        )
        is False
    )
    assert (
        mod._is_retained_superseded_blocked(
            tmp_path,
            "TASK-9001",
            [("TASK-9001", "Retain blocked TASK-9001 unchanged.")],
        )
        is False
    )
