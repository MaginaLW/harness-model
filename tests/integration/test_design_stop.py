"""Design-only tasks stop before approval, including retries and pending writes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiflow import approval, ask_service
from aiflow.advisory_service import advise_task, format_advisory_text
from aiflow.cli import main
from aiflow.errors import StateTransitionError, StorageError
from aiflow.gate import evaluate_gate
from aiflow.status_service import summarize_task
from aiflow.storage import atomic_write_json, resolve_task_path
from aiflow.task_service import begin_task, read_task_record_strict
from tests.e2e.scenario_support import (
    base_unit,
    complete_spec,
    create_test_repo,
    record_review_doc,
    snap_tree,
)

TID = "TASK-0001"
STOP = ["--stop-after", "design-review"]
FREEZE = ["freeze", TID, "--actor", "author"]
APPROVE = ["approve", TID, "--actor", "owner", "--reason", "reviewed", "--type"]


def _start(
    tmp_path: Path,
    mp: pytest.MonkeyPatch,
    *,
    legacy: bool = False,
    ask: bool = False,
    auto: bool = False,
) -> Path:
    repo = create_test_repo(tmp_path / "repo")
    mp.chdir(repo)
    extra = ["--forbid-action", "implementation"] if legacy else []
    assert main(["start", "--objective", "design", "--allow", "tracked.txt", *extra]) == 0
    unit = base_unit(
        impact_scope=["tracked.txt"],
        impact={"level": "low" if auto else "medium"},
        business_direction_count=2 if ask else 1,
    )
    resolve_task_path(repo, TID, "spec.md").write_text(complete_spec(unit), encoding="utf-8")
    keys = (
        "impact",
        "impact_categories",
        "controlled_actions",
        "scope",
        "verification",
        "change_characteristics",
        "protections",
        "business_direction_count",
    )
    facts = tmp_path / "facts.json"
    atomic_write_json(facts, {k: unit[k] for k in keys})
    assert (
        main(["facts", TID, "--decision-unit", "DU-001", "--input", str(facts), "--actor", "a"])
        == 0
    )
    assert main(["classify", TID, "--actor", "classifier"]) == 0
    return repo


def _fail_write(*args: Any, **kwargs: Any) -> None:
    raise StorageError("interrupted", code="STORAGE_WRITE_FAILED")


def test_review_and_refreeze_stop_without_approving_or_cleaning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _start(tmp_path, monkeypatch)
    assert main([*FREEZE, *STOP]) == 0
    record = read_task_record_strict(repo, TID)
    assert record.task["current_state"] == "WAITING_FOR_SPEC_REVIEW"
    assert record.events[-1]["payload"]["stop_after"] == "design-review"
    assert "implementation" not in record.task["forbidden_actions"]

    def conditions() -> list[str]:
        return [item["condition"] for item in advise_task(repo, TID)["advice_items"]]

    assert conditions() == ["design_review", "design_review_stop"]
    record_review_doc(repo, stage="design", outcome="REQUEST_CHANGES")
    assert advise_task(repo, TID)["advice_items"][0]["category"] == "repair_in_scope"
    sp = resolve_task_path(repo, TID, "spec.md")
    sp.write_text(sp.read_text(encoding="utf-8") + "\nRevision.\n", encoding="utf-8")
    assert main(FREEZE) == 0
    assert advise_task(repo, TID)["advice_items"][0]["category"] == "continue_mechanical"
    record_review_doc(repo, stage="design", review_id="REV-0002")
    other = repo / "unrelated.md"
    other.write_text("preserve", encoding="utf-8")
    before = snap_tree(repo / ".ai")
    status = summarize_task(repo, TID)
    assert (
        status.missing_conditions == ("spec_approval",)
        and "spec_approved" not in status.next_events
    )
    assert conditions() == ["worktree_dirty_out_of_scope", "design_review_stop"]
    capsys.readouterr()
    assert main(["advise", TID, "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["execution_allowed"] is False and report["ledger_effect"] == "none"
    assert main(["advise", TID]) == 0
    text = capsys.readouterr().out.rstrip()
    assert text == format_advisory_text(report)
    assert not any(
        s in text.lower() for s in ("aiflow approve", "aiflow begin", "revert", "clean.")
    )
    gate = evaluate_gate(repo, TID)
    assert not gate.passed and "GATE_DESIGN_REVIEW_STOP" in gate.reason_codes
    assert gate.recovery_argv == (("aiflow", "status", TID),)
    for kind in ("spec", "action", "code"):
        assert main([*APPROVE, kind, "--authorization-mode", "standing_delegation"]) == 1
        assert "Design review is the limit" in capsys.readouterr().err
    with pytest.raises(StateTransitionError, match="Design review") as blocked:
        begin_task(repo, TID, actor="worker", reason="retry")
    assert blocked.value.code == "TASK_DESIGN_REVIEW_STOP"
    assert snap_tree(repo / ".ai") == before and other.read_text(encoding="utf-8") == "preserve"


def test_auto_begin_stops_and_legacy_ban_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _start(tmp_path, monkeypatch, auto=True, legacy=True)
    assert main(FREEZE) == 0
    rec = read_task_record_strict(repo, TID)
    assert rec.task["current_state"] == "READY_TO_IMPLEMENT"
    assert rec.events[-1]["payload"]["stop_after"] == "design-review"
    assert "implementation_started" not in summarize_task(repo, TID).next_events
    before = snap_tree(repo / ".ai")
    assert main(["begin", TID, "--actor", "worker"]) == 1
    assert snap_tree(repo / ".ai") == before


@pytest.mark.parametrize(
    ("target", "reason", "condition"),
    [
        ("BLOCK", "scope_expanded", "block_resolution"),
        ("REVIEW", "spec_changed", "escalation_resolution"),
    ],
)
def test_block_preserves_cause_without_recommending_forbidden_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, reason: str, condition: str
) -> None:
    repo = _start(tmp_path, monkeypatch)
    assert main([*FREEZE, *STOP]) == 0
    cmd = [
        "escalate",
        TID,
        "--to",
        target,
        "--reason-code",
        reason,
        "--impact",
        "reassess design",
        "--next-step",
        "aiflow approve",
        "--actor",
        "author",
    ]
    assert main(cmd) == 0
    (repo / "unrelated.md").write_text("preserve", encoding="utf-8")
    before = snap_tree(repo / ".ai")
    report = advise_task(repo, TID)
    items = {item["condition"]: item for item in report["advice_items"]}
    assert "design_review_stop" in items and reason in items[condition]["reason"]
    assert "worktree_dirty_out_of_scope" in items
    text = format_advisory_text(report).lower()
    assert "revert" not in text and "aiflow approve" not in text
    assert snap_tree(repo / ".ai") == before


def test_interrupted_approval_cannot_bypass_later_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _start(tmp_path, monkeypatch)
    assert main(FREEZE) == 0
    record_review_doc(repo, stage="design")
    with monkeypatch.context() as mp:
        mp.setattr(approval, "_persist_event_and_task", _fail_write)
        assert main([*APPROVE, "spec"]) == 1
    assert resolve_task_path(repo, TID, "approval_pending.json").is_file()
    assert main([*FREEZE, *STOP]) == 0
    capsys.readouterr()
    before = snap_tree(repo / ".ai")
    assert main([*APPROVE, "spec"]) == 1
    assert "Design review is the limit" in capsys.readouterr().err
    assert snap_tree(repo / ".ai") == before


def test_ask_freeze_retains_stop_across_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _start(tmp_path, monkeypatch, ask=True)
    opts = tmp_path / "options.json"
    atomic_write_json(
        opts,
        {
            "schema_version": "1.0",
            "task_id": TID,
            "decision_unit_id": "DU-001",
            "generated_at": "2026-08-21T00:00:00Z",
            "options": [
                {
                    "option_id": f"OPT-0{i}",
                    "description": f"option {i}",
                    "benefit": "benefit",
                    "cost": "cost",
                    "risk": "risk",
                    "recommended": i == 1,
                }
                for i in (1, 2)
            ],
        },
    )
    cmd = [
        "answer",
        TID,
        "--options-file",
        str(opts),
        "--select",
        "OPT-01",
        "--actor",
        "owner",
        "--reason",
        "choice",
    ]
    with monkeypatch.context() as mp:
        mp.setattr(ask_service, "_persist_event_and_task", _fail_write)
        assert main([*cmd, *STOP]) == 1
    pending = resolve_task_path(repo, TID, "answer_pending.json")
    original = pending.read_bytes()
    changed = json.loads(original)
    changed["event"]["payload"]["stop_after"] = "unknown"
    atomic_write_json(pending, changed)
    snapshot = snap_tree(repo / ".ai")
    assert main(cmd) == 1 and snap_tree(repo / ".ai") == snapshot
    pending.write_bytes(original)
    assert main(cmd) == 0
    rec = read_task_record_strict(repo, TID)
    assert rec.events[-1]["payload"]["stop_after"] == "design-review"
    before = snap_tree(repo / ".ai")
    assert main([*APPROVE, "spec"]) == 1
    assert main(["begin", TID, "--actor", "worker"]) == 1
    assert snap_tree(repo / ".ai") == before
