"""Cross-platform integration tests for examples/showcase/run_demo.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tests._support import run_git

ROOT = Path(__file__).resolve().parents[2]
DEMO_SCRIPT = ROOT / "examples/showcase/run_demo.py"


def test_showcase_demo_fast_json_passes_offline_without_mutating_host() -> None:
    status_before = run_git(ROOT, "status", "--porcelain")
    env = {**os.environ, "PYTHONUTF8": "1"}
    res = subprocess.run(
        [sys.executable, str(DEMO_SCRIPT), "--fast", "--json"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=90,
    )
    assert res.returncode == 0, (res.stdout, res.stderr)
    payload = json.loads(res.stdout)

    assert payload["schema_version"] == "1.0"
    assert payload["mode"] == "fast"
    assert payload["host_repo_untouched"] is True
    assert payload["acts_passed"] == 3
    assert payload["acts_total"] == 3

    act1, act2, act3 = payload["acts"]
    assert act1["passed"] is True
    assert act1["initial_route"] == "BLOCK"
    assert act1["zero_bytes_mutated"] is True
    assert act1["sha256_before"] == act1["sha256_after"]
    assert act1["recovered_route"] == "AUTO"

    assert act2["passed"] is True
    assert act2["rev2_outcome"] == "REQUEST_CHANGES"
    assert act2["rev2_high_findings"] == 2
    assert "GATE_EVIDENCE_STALE" in act2["stale_gate_codes"]
    assert act2["final_gate_passed"] is True
    assert act2["final_gate_codes"] == []

    assert act3["passed"] is True
    assert act3["single_use_inode"]["first_consumption_ok"] is True
    assert act3["single_use_inode"]["replay_denied_code"] == "ACTION_APPROVAL_USED"
    mut = act3["mutation_proof"]
    assert mut["mode"] == "verified_receipt_replay"
    assert mut["killed_count"] == 5
    assert mut["total_count"] == 5
    assert mut["main_tree_unchanged"] is True
    mut2 = next(m for m in mut["mutants"] if m["mutation_id"] == "MUT-V2-002")
    assert mut2["target_symbol"] == "validate_verifier_actor"

    assert run_git(ROOT, "status", "--porcelain") == status_before


def test_showcase_demo_fast_text_output_renders_cleanly() -> None:
    env = {**os.environ, "PYTHONUTF8": "1"}
    res = subprocess.run(
        [sys.executable, str(DEMO_SCRIPT), "--fast", "--no-color"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=90,
    )
    assert res.returncode == 0, (res.stdout, res.stderr)
    assert "[ACT 1/3]" in res.stdout
    assert "[ACT 2/3]" in res.stdout
    assert "[ACT 3/3]" in res.stdout
    assert "ACTION_APPROVAL_USED" in res.stdout
    assert "validate_verifier_actor" in res.stdout
    assert "3/3 acts verified" in res.stdout
