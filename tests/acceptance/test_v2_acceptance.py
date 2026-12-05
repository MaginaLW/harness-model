"""Offline acceptance contract for the Chapter 11.1 V2 verification plan."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from aiflow.mutation_evidence import TargetedMutationFacts
from aiflow.policy import load_policy_bundle
from aiflow.review_service import ReviewAssessment
from aiflow.verification import (
    V1_CHECK_IDS,
    V2_EXTRA_CHECK_IDS,
    VerificationContext,
    parse_verification_plan,
)
from aiflow.verification_service import (
    _missing_mutation_projection,
    _upgrade_v2_pre_evidence,
    _v2_plans,
)

ROOT = Path(__file__).resolve().parents[2]


def _plan(tmp_path: Path, level: str = "V2"):
    return parse_verification_plan(
        load_policy_bundle(ROOT),
        VerificationContext(
            tmp_path, "TASK-ACCEPTANCE", "a" * 40, "b" * 40, sys.executable, "offline"
        ),
        level=level,
        tool_available=lambda _a: True,
    )


def test_v2_policy_scheduling_and_v1_isolation(tmp_path: Path) -> None:
    full = _plan(tmp_path, "V2")
    by_id = {c.check_id: c for c in full.checks}
    assert tuple(c.check_id for c in full.checks) == V1_CHECK_IDS + V2_EXTRA_CHECK_IDS
    assert by_id["acceptance"].argv == by_id["integration"].argv == by_id[
        "coverage_xml"
    ].argv and by_id["acceptance"].argv[1:4] == ("-m", "pytest", "--cov=aiflow")
    shared = [e for e in full.executions if "acceptance" in e.check_ids]
    assert len(shared) == 1 and "integration" in shared[0].check_ids

    exe, ev_chks = _v2_plans(full, ("acceptance",))
    assert tuple(c.check_id for c in exe.checks) == ("acceptance",)
    assert tuple(c.check_id for c in ev_chks) == (
        "acceptance",
        "integration",
        "targeted_mutation",
        "independent_verifier",
    )
    assert "targeted_mutation" not in {i for r in exe.executions for i in r.check_ids}

    v1 = _plan(tmp_path, "V1")
    assert tuple(c.check_id for c in v1.checks) == V1_CHECK_IDS and "targeted_mutation" not in {
        i for r in v1.executions for i in r.check_ids
    }


@pytest.mark.parametrize(
    ("outcome", "passed", "reason"),
    [
        ("killed", True, None),
        ("survived", False, "MUTATION_EVIDENCE_NOT_KILLED"),
        ("unverified", False, "MUTATION_EVIDENCE_NOT_KILLED"),
    ],
)
def test_v2_mutation_projection_cannot_hide_uncovered_results(
    outcome: str, passed: bool, reason: str | None
) -> None:
    ev = json.loads(
        (ROOT / "tests/fixtures/contracts/valid/evidence-v2.json").read_text(encoding="utf-8")
    )
    proj = ev["targeted_mutation"]
    for r in proj["results"]:
        r["outcome"] = outcome
    facts = TargetedMutationFacts(
        passed,
        reason,
        proj["evidence_ref"],
        proj["mutation_evidence_sha256"],
        proj["manifest_ref"],
        tuple(proj["results"]),
    )
    up = _upgrade_v2_pre_evidence(
        ev,
        mutation_projection=proj,
        mutation_facts=facts,
        verifier_actor="offline-verifier",
        verifier_context_sha256="d" * 64,
        design_review=ReviewAssessment({"context_sha256": "e" * 64}, {"review_id": "REV-0001"}),
    )
    chks = {c["check_id"]: c for c in up["checks"]}
    assert (
        chks["targeted_mutation"]["status"],
        chks["targeted_mutation"]["reason_code"],
        up["conclusion"],
    ) == ("passed" if passed else "failed", reason, "passed" if passed else "failed")


def test_missing_mutation_projection_is_manifest_complete() -> None:
    proj = _missing_mutation_projection("TASK-0001")
    assert proj["mutation_evidence_sha256"] == "0" * 64 and [
        i["mutation_id"] for i in proj["results"]
    ] == [f"MUT-V2-{i:03d}" for i in range(1, 6)]
    assert {i["outcome"] for i in proj["results"]} == {"unverified"}
