"""Structured REVIEW context and immutable record validation tests."""

from __future__ import annotations

import hashlib
import json
import subprocess
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from aiflow import review_service
from aiflow.contracts import validate_contract
from aiflow.errors import ContractError
from aiflow.review_service import (
    _committed_diff_summary,
    _stage,
    review_is_approvable,
    validate_review_context,
    validate_review_record,
)
from tests._support import run_git

HASH, COMMIT = "a" * 64, "b" * 40


def context(stage: str = "design") -> dict[str, Any]:
    val: dict[str, Any] = {
        "schema_version": "1.0",
        "review_stage": stage,
        "task_id": "TASK-0001",
        "decision_unit_ids": ["DU-001"],
        "repository_id": "b85e5a53-4935-4436-bdbc-c26a241bfae8",
        "branch": "main",
        "base_commit": COMMIT,
        "spec_sha256": HASH,
        "policy_sha256": HASH,
        "classification_input_sha256": HASH,
        "content": {"goal": "review one bounded change"},
    }
    if stage == "implementation":
        val["subject_commit"], val["evidence_sha256"] = COMMIT, HASH
    val["context_sha256"] = hashlib.sha256(
        json.dumps(val, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return val


def record(stage: str = "design", *, outcome: str = "APPROVE") -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "review_id": "REV-0001",
        "revision": 1,
        "task_id": "TASK-0001",
        "review_stage": stage,
        "reviewer": "reviewer",
        "recorded_at": "2026-08-22T12:00:00Z",
        "context_sha256": context(stage)["context_sha256"],
        "outcome": outcome,
        "summary": "bounded review conclusion",
        "findings": [],
    }


def _finding(fid: str, sev: str, *, resolved: bool = False) -> dict[str, Any]:
    val: dict[str, Any] = {
        "finding_id": fid,
        "severity": sev,
        "title": "f",
        "location": {"path": "src/aiflow/review.py", "line": 1},
        "evidence_refs": ["ctx"],
        "status": "resolved" if resolved else "open",
    }
    if resolved:
        val["resolution"] = {
            "reason": "verified fixed",
            "actor": "resolver",
            "resolved_at": "2026-08-22T12:01:00Z",
        }
    return val


def test_context_hash_stages_and_v2_snapshot() -> None:
    first, second = context(), context()
    validate_review_context(first)
    assert first["context_sha256"] == second["context_sha256"]
    tampered = deepcopy(first)
    tampered["content"]["goal"] = "different"
    with pytest.raises(ContractError) as err:
        validate_review_context(tampered)
    assert err.value.code == "REVIEW_CONTEXT_HASH_INVALID"

    with pytest.raises(ContractError) as serr:
        _stage("final")
    assert serr.value.code == "REVIEW_STAGE_INVALID"

    design = context()
    design["subject_commit"], design["context_sha256"] = COMMIT, "c" * 64
    assert any(
        "contract constraint failed" in e for e in validate_contract("review-context", design)
    )

    impl = context("implementation")
    impl.pop("evidence_sha256")
    impl["context_sha256"] = "c" * 64
    assert any(
        "required property is missing" in e for e in validate_contract("review-context", impl)
    )

    impl2 = context("implementation")
    impl2["schema_version"] = "2.0"
    impl2.pop("evidence_sha256")
    impl2["verification_snapshot_sha256"] = HASH
    stable = {k: v for k, v in impl2.items() if k != "context_sha256"}
    impl2["context_sha256"] = hashlib.sha256(
        json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    validate_review_context(impl2)
    impl2["evidence_sha256"] = HASH
    assert any(
        "contract constraint failed" in e for e in validate_contract("review-context", impl2)
    )


def test_committed_diff_summary_numstat_and_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repository"
    repo.mkdir()
    run_git(repo, "init", "-b", "main")
    run_git(repo, "config", "user.email", "test@example.com")
    run_git(repo, "config", "user.name", "Test User")
    (repo / "alpha.txt").write_text("one\ntwo\n", encoding="utf-8")
    run_git(repo, "add", "alpha.txt")
    run_git(repo, "commit", "-m", "base")
    base = run_git(repo, "rev-parse", "HEAD")
    (repo / "alpha.txt").write_text("one\nthree\n", encoding="utf-8")
    (repo / "beta.txt").write_text("new\n", encoding="utf-8")
    run_git(repo, "add", "alpha.txt", "beta.txt")
    run_git(repo, "commit", "-m", "subject")
    subj = run_git(repo, "rev-parse", "HEAD")
    assert _committed_diff_summary(repo, base, subj) == {
        "changed_paths": ["alpha.txt", "beta.txt"],
        "files": [
            {"path": "alpha.txt", "additions": 1, "deletions": 1, "binary": False},
            {"path": "beta.txt", "additions": 1, "deletions": 0, "binary": False},
        ],
        "totals": {"files": 2, "additions": 2, "deletions": 1},
    }

    for exc, code in [
        (subprocess.TimeoutExpired(["git"], 10), "REVIEW_DIFF_TIMEOUT"),
        (OSError("unavail"), "REVIEW_DIFF_FAILED"),
    ]:
        monkeypatch.setattr(
            review_service.subprocess, "run", lambda *_a, _e=exc, **_k: (_ for _ in ()).throw(_e)
        )
        with pytest.raises(ContractError) as err:
            _committed_diff_summary(tmp_path, COMMIT, COMMIT)
        assert err.value.code == code

    for proc, code in [
        (subprocess.CompletedProcess(["git"], 1, b"", b"failed"), "REVIEW_DIFF_FAILED"),
        (subprocess.CompletedProcess(["git"], 0, b"\xff", b""), "REVIEW_DIFF_INVALID"),
        (subprocess.CompletedProcess(["git"], 0, b"malformed\n", b""), "REVIEW_DIFF_INVALID"),
        (subprocess.CompletedProcess(["git"], 0, b"x\t1\tbad.txt\n", b""), "REVIEW_DIFF_INVALID"),
    ]:
        monkeypatch.setattr(review_service.subprocess, "run", lambda *_a, _p=proc, **_k: _p)
        with pytest.raises(ContractError) as err:
            _committed_diff_summary(tmp_path, COMMIT, COMMIT)
        assert err.value.code == code

    monkeypatch.setattr(
        review_service.subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess(["git"], 0, b"-\t-\tasset.bin\n", b""),
    )
    assert _committed_diff_summary(tmp_path, COMMIT, COMMIT)["files"] == [
        {"path": "asset.bin", "additions": None, "deletions": None, "binary": True}
    ]


def test_record_findings_bindings_actor_and_outcomes(tmp_path: Path) -> None:
    cur = context()
    dup = record()
    dup["findings"] = [_finding("RF-001", "low"), _finding("RF-001", "medium")]
    with pytest.raises(ContractError) as e1:
        validate_review_record(dup, cur)
    assert e1.value.code == "REVIEW_FINDING_DUPLICATE"

    blk = record()
    blk["findings"] = [_finding("RF-001", "high")]
    with pytest.raises(ContractError) as e2:
        validate_review_record(blk, cur)
    assert e2.value.code == "REVIEW_FINDING_UNRESOLVED" and not review_is_approvable(blk)

    cur_i = context("implementation")
    rev = record("implementation", outcome="APPROVE_WITH_CONDITIONS")
    rev["findings"] = [_finding("RF-001", "critical", resolved=True)]
    validate_review_record(rev, cur_i)
    assert review_is_approvable(rev)

    rev["context_sha256"] = "c" * 64
    with pytest.raises(ContractError) as e3:
        validate_review_record(rev, cur_i)
    assert e3.value.code == "REVIEW_CONTEXT_MISMATCH"

    wt = record("implementation")
    wt["task_id"] = "TASK-0002"
    with pytest.raises(ContractError) as e4:
        validate_review_record(wt, cur_i)
    assert e4.value.code == "REVIEW_CONTEXT_MISMATCH"

    review_service._validate_findings({"findings": None})
    with pytest.raises(ContractError) as e5:
        review_service.record_review(tmp_path, "TASK-0001", input_path={}, actor=" ")
    assert e5.value.code == "REVIEW_ACTOR_INVALID"

    rc = record(outcome="REQUEST_CHANGES")
    validate_review_record(rc, cur)
    assert not review_is_approvable(rc)
