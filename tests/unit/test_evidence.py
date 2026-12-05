"""Evidence assembly decision-table and persistence tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiflow import evidence as module
from aiflow.errors import ContractError, StorageError
from aiflow.evidence import (
    EvidenceFacts,
    build_evidence,
    decide_evidence_conclusion,
    finalize_v2_evidence,
    prepare_v2_pre_evidence,
    save_evidence,
    validate_v2_snapshot,
    verification_snapshot_sha256,
)
from aiflow.process_runner import ProcessResult
from aiflow.verification import VerificationCheck


def facts(**changes: object) -> EvidenceFacts:
    return EvidenceFacts(
        **{
            "task_id": "TASK-0001",
            "decision_unit_ids": ("DU-001",),
            "repository_id": "123e4567-e89b-42d3-a456-426614174000",
            "branch": "main",
            "base_commit": "a" * 40,
            "subject_commit": "b" * 40,
            "spec_sha256": "c" * 64,
            "policy_sha256": "d" * 64,
            "classification_input_sha256": "e" * 64,
            "verification_level": "V1",
            "mode": "local",
            "run_id": Path.cwd().name,
            "run_dir": Path.cwd(),
            "generated_at": "2026-08-21T00:00:00Z",
            "reproduce_command": ("python", "-m", "aiflow", "verify", "TASK-0001"),
            **changes,
        }  # type: ignore[arg-type]
    )


def check(*, required: bool = True) -> VerificationCheck:
    return VerificationCheck(
        "pytest", "V1", ("python", "-m", "pytest"), {}, Path.cwd(), 10, required, "pytest"
    )


def result(*, conclusion: str = "passed", timed_out: bool = False) -> ProcessResult:
    return ProcessResult(
        "EXEC-001",
        "pytest",
        "python -m pytest",
        "start",
        "finish",
        12,
        0,
        timed_out,
        "AGENTS.md",
        "AGENTS.md",
        conclusion,
        "RUNNER_TIMEOUT" if timed_out else None,
    )


def v2_evidence() -> dict[str, object]:
    val = json.loads(
        (Path(__file__).parents[1] / "fixtures/contracts/valid/evidence-v2.json").read_text("utf-8")
    )
    assert isinstance(val, dict)
    return val


@pytest.mark.parametrize(
    ("checks", "provisional", "version_complete", "expected"),
    [
        ([{"required": True, "status": "passed"}], False, True, "passed"),
        ([{"required": True, "status": "failed"}], False, True, "failed"),
        ([{"required": False, "status": "failed"}], False, True, "failed"),
        ([{"required": True, "status": "unverified"}], False, True, "failed"),
        ([{"required": True, "status": "passed"}], True, True, "provisional"),
        ([], False, True, "failed"),
        ([{"required": True, "status": "passed"}], False, False, "failed"),
    ],
)
def test_conclusion_decision_table(
    checks: list[dict[str, object]], provisional: bool, version_complete: bool, expected: str
) -> None:
    assert (
        decide_evidence_conclusion(
            checks, provisional=provisional, version_complete=version_complete
        )
        == expected
    )


def test_build_evidence_failure_modes_and_ci_governance() -> None:
    optional = build_evidence(
        facts(),
        [check(required=False)],
        [result(conclusion="failed")],
        tool_versions={"pytest": "pytest 9"},
    )
    assert optional["conclusion"] == "failed" and optional["checks"][0]["status"] == "unverified"  # type: ignore[index]
    assert optional["unverified_scenarios"] == ["check:pytest:VERIFICATION_FAILED"]

    assert (
        build_evidence(
            facts(),
            [check()],
            [result(conclusion="failed", timed_out=True)],
            tool_versions={"pytest": "pytest 9"},
        )["conclusion"]
        == "failed"
    )
    missing = build_evidence(facts(), [check()], [], tool_versions={})
    assert missing["checks"][0]["status"] == "unverified" and missing["conclusion"] == "failed"  # type: ignore[index]

    escaped = result()
    object.__setattr__(escaped, "stdout_log_ref", "../outside.log")
    with pytest.raises(ContractError) as caught:
        build_evidence(facts(), [check()], [escaped], tool_versions={"pytest": "pytest 9"})
    assert caught.value.code == "EVIDENCE_LOG_REF_INVALID"

    ci = build_evidence(
        facts(mode="ci", attestation_head="f" * 40, attestation_governance_only=True),
        [check()],
        [result()],
        tool_versions={"pytest": "pytest 9"},
    )
    assert ci["attestation_governance_only"] is True
    with pytest.raises(ContractError):
        build_evidence(
            facts(mode="ci", attestation_head="f" * 40, attestation_governance_only=False),
            [check()],
            [result()],
            tool_versions={"pytest": "pytest 9"},
        )


def test_v2_snapshot_is_stable_across_implementation_review_finalization() -> None:
    pre = prepare_v2_pre_evidence(v2_evidence())
    assert pre["phase"] == "pre_implementation_review"
    validate_v2_snapshot(pre)
    final = finalize_v2_evidence(pre, {"review_id": "REV-0002", "context_sha256": "f" * 64})
    assert (
        final["phase"] == "final"
        and final["verification_snapshot_sha256"] == pre["verification_snapshot_sha256"]
    )
    validate_v2_snapshot(final)


def test_v2_snapshot_rejects_mutation_of_bound_verification_facts() -> None:
    pre = prepare_v2_pre_evidence(v2_evidence())
    checks = pre["checks"]
    assert isinstance(checks, list) and isinstance(checks[0], dict)
    checks[0]["status"] = "failed"
    with pytest.raises(ContractError) as caught:
        validate_v2_snapshot(pre)
    assert caught.value.code == "EVIDENCE_SNAPSHOT_STALE"

    tamper = prepare_v2_pre_evidence(v2_evidence())
    assert isinstance(tamper["targeted_mutation"], dict)
    tamper["targeted_mutation"]["mutation_evidence_sha256"] = "1" * 64
    with pytest.raises(ContractError) as caught:
        validate_v2_snapshot(tamper)
    assert caught.value.code == "EVIDENCE_SNAPSHOT_STALE"


@pytest.mark.parametrize(
    ("action", "code"),
    [
        ("legacy_hash", "EVIDENCE_SNAPSHOT_INVALID"),
        ("missing_refs", "EVIDENCE_SNAPSHOT_INVALID"),
        ("legacy_pre", "EVIDENCE_V2_PHASE_INVALID"),
        ("wrong_phase", "EVIDENCE_V2_PHASE_INVALID"),
        ("failed_conclusion", "EVIDENCE_V2_NOT_PASSED"),
        ("bad_review_ref", "EVIDENCE_REVIEW_REF_INVALID"),
    ],
)
def test_v2_helpers_reject_invalid_inputs(action: str, code: str) -> None:
    ev = v2_evidence()
    ref = {"review_id": "REV-0002", "context_sha256": "f" * 64}
    with pytest.raises(ContractError) as caught:
        if action == "legacy_hash":
            verification_snapshot_sha256({**ev, "schema_version": "1.0"})
        elif action == "missing_refs":
            verification_snapshot_sha256({**ev, "review_refs": []})
        elif action == "legacy_pre":
            prepare_v2_pre_evidence({**ev, "schema_version": "1.0"})
        elif action == "wrong_phase":
            finalize_v2_evidence({**prepare_v2_pre_evidence(ev), "phase": "final"}, ref)
        elif action == "failed_conclusion":
            finalize_v2_evidence({**prepare_v2_pre_evidence(ev), "conclusion": "failed"}, ref)
        else:
            finalize_v2_evidence(prepare_v2_pre_evidence(ev), {"review_id": "REV-0002"})
    assert caught.value.code == code


def test_failure_evidence_is_atomically_saved_and_write_error_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = build_evidence(
        facts(), [check()], [result(conclusion="failed")], tool_versions={"pytest": "pytest 9"}
    )
    target = tmp_path / "evidence.json"
    save_evidence(target, evidence)
    assert '"conclusion": "failed"' in target.read_text(encoding="utf-8")
    monkeypatch.setattr(
        module,
        "atomic_write_json",
        lambda *_a: (_ for _ in ()).throw(StorageError("no", code="STORAGE_WRITE_FAILED")),
    )
    with pytest.raises(StorageError):
        save_evidence(target, evidence)
