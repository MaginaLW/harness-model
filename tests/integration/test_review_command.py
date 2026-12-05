"""Integration coverage for the Chapter 8 structured-review CLI surface."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_approve_command import _evidence, _prepare, review_package

from aiflow import review_service
from aiflow.cli import main
from aiflow.errors import StorageError
from aiflow.review_service import list_review_records, validate_review_artifacts
from aiflow.storage import atomic_write_json, resolve_task_path
from aiflow.task_service import load_task_record


def _context(repo: Path, stage: str, output: Path) -> dict[str, object]:
    assert main(["review", "context", "TASK-0001", "--stage", stage, "--output", str(output)]) == 0
    val = json.loads(output.read_text(encoding="utf-8"))
    assert isinstance(val, dict)
    return val


def _rec_input(
    path: Path,
    ctx: dict[str, object],
    *,
    stage: str,
    rid: str,
    outcome: str = "APPROVE",
    findings: list[dict[str, object]] | None = None,
) -> Path:
    atomic_write_json(
        path,
        {
            "schema_version": "1.0",
            "review_id": rid,
            "review_stage": stage,
            "recorded_at": "2026-08-22T01:00:00Z",
            "context_sha256": ctx["context_sha256"],
            "outcome": outcome,
            "summary": "structured review",
            "findings": findings or [],
        },
    )
    return path


def _record(
    ctx: dict[str, object],
    tmp_path: Path,
    *,
    stage: str,
    rid: str,
    outcome: str = "APPROVE",
    findings: list[dict[str, object]] | None = None,
) -> None:
    src = _rec_input(
        tmp_path / f"{rid}.json", ctx, stage=stage, rid=rid, outcome=outcome, findings=findings
    )
    assert main(["review", "record", "TASK-0001", "--input", str(src), "--actor", "reviewer"]) == 0


def test_review_context_replay_retry_and_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _prepare(tmp_path, monkeypatch, state="WAITING_FOR_SPEC_REVIEW")
    design = _context(repo, "design", tmp_path / "design-context.json")
    assert (
        design["review_stage"] == "design"
        and "subject_commit" not in design
        and "evidence_sha256" not in design
    )
    _record(design, tmp_path, stage="design", rid="REV-0001")
    before = load_task_record(repo, "TASK-0001")
    _record(design, tmp_path, stage="design", rid="REV-0001")
    assert load_task_record(repo, "TASK-0001").events == before.events
    validate_review_artifacts(repo, "TASK-0001")
    assert [v["review_id"] for v in list_review_records(repo, "TASK-0001")] == [
        "REV-0001"
    ] and list_review_records(repo, "TASK-0001", stage="implementation") == ()
    assert main(["review", "show", "TASK-0001", "--stage", "design", "--format", "json"]) == 0

    swapped = _rec_input(tmp_path / "swapped.json", design, stage="implementation", rid="REV-0002")
    assert (
        main(["review", "record", "TASK-0001", "--input", str(swapped), "--actor", "reviewer"]) == 1
    )
    wrong_h = _rec_input(tmp_path / "wrong.json", design, stage="design", rid="REV-0003")
    val = json.loads(wrong_h.read_text(encoding="utf-8"))
    val["context_sha256"] = "0" * 64
    atomic_write_json(wrong_h, val)
    assert (
        main(["review", "record", "TASK-0001", "--input", str(wrong_h), "--actor", "reviewer"]) == 1
    )

    finding: list[dict[str, object]] = [
        {
            "finding_id": "RF-001",
            "severity": "high",
            "title": "Incomplete",
            "location": {"path": "spec.md", "line": 1},
            "evidence_refs": ["spec.md:1"],
            "status": "open",
        }
    ]
    open_high = _rec_input(
        tmp_path / "open-high.json", design, stage="design", rid="REV-0004", findings=finding
    )
    assert (
        main(["review", "record", "TASK-0001", "--input", str(open_high), "--actor", "reviewer"])
        == 1
    )

    rec_src = _rec_input(tmp_path / "rec.json", design, stage="design", rid="REV-0009")
    orig = review_service.record_task_event
    monkeypatch.setattr(
        review_service,
        "record_task_event",
        lambda *_a, **_k: (_ for _ in ()).throw(StorageError("inj", code="STORAGE_WRITE_FAILED")),
    )
    argv = ["review", "record", "TASK-0001", "--input", str(rec_src), "--actor", "reviewer"]
    assert main(argv) == 1
    monkeypatch.setattr(review_service, "record_task_event", orig)
    assert main(argv) == 0
    assert [e["event_type"] for e in load_task_record(repo, "TASK-0001").events].count(
        "review_recorded"
    ) == 2

    _record(
        design,
        tmp_path,
        stage="design",
        rid="REV-0008",
        outcome="REQUEST_CHANGES",
        findings=finding,
    )
    assert (
        main(
            [
                "approve",
                "TASK-0001",
                "--type",
                "spec",
                "--actor",
                "reviewer",
                "--reason",
                "honor latest",
            ]
        )
        == 1
    )
    res_args = [
        "review",
        "resolve",
        "TASK-0001",
        "--review",
        "REV-0008",
        "--finding",
        "RF-001",
        "--reason",
        "added",
        "--actor",
        "reviewer",
    ]
    assert main(res_args) == 0 and main(res_args) == 0
    assert len(list(resolve_task_path(repo, "TASK-0001", "reviews").glob("REV-0008-r*.json"))) == 2


def test_implementation_context_rejects_stale_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _prepare(tmp_path, monkeypatch, state="WAITING_FOR_FINAL_REVIEW")
    atomic_write_json(resolve_task_path(repo, "TASK-0001", "evidence.json"), _evidence(repo))
    impl = _context(repo, "implementation", tmp_path / "implementation-context.json")
    assert (
        impl["review_stage"] == "implementation"
        and "subject_commit" in impl
        and "evidence_sha256" in impl
    )
    assert impl["content"]["diff_summary"] == {
        "changed_paths": [],
        "files": [],
        "totals": {"files": 0, "additions": 0, "deletions": 0},
    }  # type: ignore[index]
    assert impl["content"]["verification_summary"] == {
        "verification_level": "V1",
        "required_checks": [{"check_id": "pytest", "status": "passed"}],
        "unverified_scenarios": [],
        "reproduce_command": ["python", "-m", "pytest"],
    }  # type: ignore[index]
    _record(impl, tmp_path, stage="implementation", rid="REV-0006")
    ev = _evidence(repo)
    ev["generated_at"] = "2026-08-22T01:00:00Z"
    atomic_write_json(resolve_task_path(repo, "TASK-0001", "evidence.json"), ev)
    assert (
        _context(repo, "implementation", tmp_path / "refreshed.json")["context_sha256"]
        != impl["context_sha256"]
    )
    resolve_task_path(repo, "TASK-0001", "review-package.md").write_text(
        review_package(), encoding="utf-8"
    )
    assert (
        main(["review", "show", "TASK-0001", "--stage", "implementation", "--format", "json"]) == 0
    )
    assert (
        main(["approve", "TASK-0001", "--type", "code", "--actor", "reviewer", "--reason", "stale"])
        == 1
    )
