"""Escalation core tests; command persistence is wired by the CLI layer."""

from __future__ import annotations

from pathlib import Path

import pytest

from aiflow.cli import main
from aiflow.errors import ContractError, StorageError
from aiflow.escalation import (
    ESCALATION_REASON_CODES,
    escalate_task,
    prepare_escalation,
    prepare_resolution,
    record_resolution,
)
from aiflow.storage import atomic_write_yaml, resolve_task_path
from aiflow.task_service import load_task_record
from tests.e2e.scenario_support import create_test_repo, make_ready_task, start_task_cli

H = "a" * 64


def _prep(cur: str, tgt: str, rc: str, imp: str = "i", nxt: str = "n", **kw: str):
    return prepare_escalation(
        current_route=cur,
        target_route=tgt,
        reason_code=rc,
        impact=imp,
        next_step=nxt,
        **kw,
    )  # type: ignore[arg-type]


def _cli(tgt: str, rc: str, imp: str = "more files", nxt: str = "reclassify") -> list[str]:
    return [
        "escalate",
        "TASK-0001",
        "--to",
        tgt,
        "--reason-code",
        rc,
        "--impact",
        imp,
        "--next-step",
        nxt,
        "--actor",
        "agent",
    ]


@pytest.mark.parametrize("reason_code", sorted(ESCALATION_REASON_CODES))
def test_every_structured_reason_code_can_raise_auto_to_review(reason_code: str) -> None:
    res = _prep("AUTO", "REVIEW", reason_code, "risk changed", "reclassify")
    assert res.target_state == "ESCALATED"
    p = res.payload
    assert (p["old_route"], p["new_route"], p["trigger_signal"]) == ("AUTO", "REVIEW", reason_code)


@pytest.mark.parametrize(("cur", "tgt"), [("AUTO", "ASK"), ("AUTO", "REVIEW"), ("ASK", "REVIEW")])
def test_non_block_and_version_invalidations(cur: str, tgt: str) -> None:
    assert _prep(cur, tgt, "scope_expanded", "s", "r").target_state == "ESCALATED"
    for rc in ("policy_changed", "spec_changed"):
        assert _prep("REVIEW", "REVIEW", rc, "b", "r").target_state == "ESCALATED"


def test_block_target_resolution_and_validation_errors(capsys: pytest.CaptureFixture[str]) -> None:
    blk = _prep(
        "REVIEW",
        "BLOCK",
        "credentials_required",
        "unavail",
        "approve",
        existing_work_disposition="preserve_for_review",
    )
    assert blk.target_state == "BLOCKED"
    assert blk.payload["existing_work_disposition"] == "preserve_for_review"
    bad = [
        ("REVIEW", "ASK", "scope_expanded", "i", "n", "ESCALATION_ROUTE_DOWNGRADE"),
        ("REVIEW", "REVIEW", "scope_expanded", "i", "n", "ESCALATION_SAME_ROUTE_INVALID"),
        ("ASK", "AUTO", "scope_expanded", "i", "n", "ESCALATION_ROUTE_INVALID"),
        ("AUTO", "ASK", "directional_discovery", "", "next", "ESCALATION_IMPACT_REQUIRED"),
        ("AUTO", "ASK", "directional_discovery", "impact", " ", "ESCALATION_NEXT_STEP_REQUIRED"),
    ]
    for cur, tgt, rc, imp, nxt, code in bad:
        with pytest.raises(ContractError) as err:
            _prep(cur, tgt, rc, imp, nxt)
        assert err.value.code == code
    pay = prepare_resolution(
        reason="restored",
        evidence_refs=["evidence-002", "evidence-001"],
        previous_classification_input_sha256=H,
        previous_policy_sha256=H,
    )
    assert pay["evidence_refs"] == ["evidence-001", "evidence-002"]
    assert pay["previous_policy_sha256"] == H
    with pytest.raises(ContractError) as derr:
        prepare_resolution(
            reason="resolved",
            evidence_refs=["evidence-001"],
            previous_classification_input_sha256=H,
            previous_policy_sha256=H,
            manual_authorization=True,
        )
    assert derr.value.code == "RESOLUTION_AUTHORIZATION_REQUIRED"
    for cmd in ("escalate", "resolve"):
        with pytest.raises(SystemExit) as caught:
            main([cmd, "--help"])
        assert caught.value.code == 0
    out = capsys.readouterr().out
    assert "--next-step" in out and "--evidence-ref" in out


@pytest.mark.parametrize(
    ("cur", "tgt", "exp_state"),
    [("AUTO", "ASK", "ESCALATED"), ("ASK", "REVIEW", "ESCALATED"), ("REVIEW", "BLOCK", "BLOCKED")],
)
def test_escalate_cli_persists_route_raise_and_same_route_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cur: str, tgt: str, exp_state: str
) -> None:
    repo = create_test_repo(tmp_path / "repository")
    start_task_cli(repo, monkeypatch)
    make_ready_task(repo, route=cur)
    args = _cli(tgt, "scope_expanded")
    assert main(args) == 0
    first = load_task_record(repo, "TASK-0001")
    p = first.events[-1]["payload"]
    assert first.task["current_state"] == exp_state and (p["old_route"], p["new_route"]) == (
        cur,
        tgt,
    )
    assert main(args) == 0 and len(load_task_record(repo, "TASK-0001").events) == len(first.events)
    if cur == "REVIEW":
        r2 = create_test_repo(tmp_path / "same")
        start_task_cli(r2, monkeypatch)
        make_ready_task(r2, route="REVIEW")
        assert main(_cli("ASK", "scope_expanded", "binding")) == 1
        assert main(_cli("REVIEW", "scope_expanded", "binding")) == 1
        assert main(_cli("REVIEW", "policy_changed", "binding")) == 0
        assert load_task_record(r2, "TASK-0001").task["current_state"] == "ESCALATED"


def test_block_resolution_evidence_and_transition_failure_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_test_repo(tmp_path / "cli")
    start_task_cli(repo, monkeypatch)
    task = load_task_record(repo, "TASK-0001").task
    task["decision_units"][0].update(impact_categories=[], controlled_actions=[])
    atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), task)
    make_ready_task(repo, route="REVIEW")
    assert main(_cli("BLOCK", "credentials_required", "unavail", "ev")) == 0
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
    resolve_task_path(repo, "TASK-0001", "resolution.md").write_text("resolved\n", encoding="utf-8")
    res = [
        "resolve",
        "TASK-0001",
        "--condition",
        "credentials_required",
        "--evidence-ref",
        "resolution.md",
        "--reason",
        "rm",
        "--actor",
        "rev",
        "--authorize-downgrade",
    ]
    assert main(res) == 0
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    evs = [e["event_type"] for e in load_task_record(repo, "TASK-0001").events]
    assert "block_resolved" in evs and "resolution_recorded" in evs

    r2 = create_test_repo(tmp_path / "rec")
    start_task_cli(r2, monkeypatch)
    t2 = load_task_record(r2, "TASK-0001").task
    t2["decision_units"][0].update(impact_categories=[], controlled_actions=[])
    atomic_write_yaml(resolve_task_path(r2, "TASK-0001", "task.yaml"), t2)
    make_ready_task(r2, route="REVIEW")
    escalate_task(
        r2,
        "TASK-0001",
        target_route="BLOCK",
        reason_code="credentials_required",
        impact="req",
        next_step="ev",
        actor="agent",
    )
    evp = resolve_task_path(r2, "TASK-0001", "resolution.md")
    evp.write_text("resolved\n", encoding="utf-8")
    record_resolution(
        r2,
        "TASK-0001",
        condition="credentials_required",
        evidence_refs=["resolution.md"],
        actor="rev",
        reason="resolved",
        authorize_downgrade=True,
    )
    from aiflow import classification_service

    orig = classification_service.transition_task_record

    def _boom(*_a: object, **_k: object) -> None:
        raise StorageError("sim", code="STATE_EVENT_APPEND_FAILED")

    monkeypatch.setattr(classification_service, "transition_task_record", _boom)
    assert main(["classify", "TASK-0001", "--actor", "c"]) == 1
    marker = resolve_task_path(r2, "TASK-0001", "classification_pending.json")
    assert marker.is_file() and load_task_record(r2, "TASK-0001").task["current_state"] == "BLOCKED"
    monkeypatch.setattr(classification_service, "transition_task_record", orig)
    evp.write_text("tampered\n", encoding="utf-8")
    assert main(["classify", "TASK-0001", "--actor", "c"]) == 1 and marker.is_file()
    evp.write_text("resolved\n", encoding="utf-8")
    assert main(["classify", "TASK-0001", "--actor", "c"]) == 0 and not marker.exists()
    assert any(
        e["event_type"] == "block_resolved" for e in load_task_record(r2, "TASK-0001").events
    )
