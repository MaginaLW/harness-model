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
from tests.integration.test_begin_close_commands import create_repository, make_ready, start

HASH = "a" * 64


@pytest.mark.parametrize("reason_code", sorted(ESCALATION_REASON_CODES))
def test_every_structured_reason_code_can_raise_auto_to_review(reason_code: str) -> None:
    res = prepare_escalation(
        current_route="AUTO",
        target_route="REVIEW",
        reason_code=reason_code,
        impact="risk changed",
        next_step="reclassify",
    )
    assert res.target_state == "ESCALATED" and (
        res.payload["old_route"],
        res.payload["new_route"],
        res.payload["trigger_signal"],
    ) == ("AUTO", "REVIEW", reason_code)


@pytest.mark.parametrize(("cur", "tgt"), [("AUTO", "ASK"), ("AUTO", "REVIEW"), ("ASK", "REVIEW")])
def test_non_block_and_version_invalidations(cur: str, tgt: str) -> None:
    assert (
        prepare_escalation(
            current_route=cur,
            target_route=tgt,
            reason_code="scope_expanded",
            impact="s",
            next_step="r",
        ).target_state
        == "ESCALATED"
    )  # type: ignore[arg-type]
    for rc in ("policy_changed", "spec_changed"):
        assert (
            prepare_escalation(
                current_route="REVIEW",
                target_route="REVIEW",
                reason_code=rc,
                impact="b",
                next_step="r",
            ).target_state
            == "ESCALATED"
        )


def test_block_target_resolution_and_validation_errors(capsys: pytest.CaptureFixture[str]) -> None:
    blk = prepare_escalation(
        current_route="REVIEW",
        target_route="BLOCK",
        reason_code="credentials_required",
        impact="unavail",
        next_step="approve",
        existing_work_disposition="preserve_for_review",
    )
    assert (
        blk.target_state == "BLOCKED"
        and blk.payload["existing_work_disposition"] == "preserve_for_review"
    )

    for cur, tgt, rc, code in [
        ("REVIEW", "ASK", "scope_expanded", "ESCALATION_ROUTE_DOWNGRADE"),
        ("REVIEW", "REVIEW", "scope_expanded", "ESCALATION_SAME_ROUTE_INVALID"),
        ("ASK", "AUTO", "scope_expanded", "ESCALATION_ROUTE_INVALID"),
    ]:
        with pytest.raises(ContractError) as err:
            prepare_escalation(
                current_route=cur, target_route=tgt, reason_code=rc, impact="i", next_step="n"
            )  # type: ignore[arg-type]
        assert err.value.code == code

    for imp, nxt, code in [
        ("", "next", "ESCALATION_IMPACT_REQUIRED"),
        ("impact", " ", "ESCALATION_NEXT_STEP_REQUIRED"),
    ]:
        with pytest.raises(ContractError) as err:
            prepare_escalation(
                current_route="AUTO",
                target_route="ASK",
                reason_code="directional_discovery",
                impact=imp,
                next_step=nxt,
            )
        assert err.value.code == code

    pay = prepare_resolution(
        reason="restored",
        evidence_refs=["evidence-002", "evidence-001"],
        previous_classification_input_sha256=HASH,
        previous_policy_sha256=HASH,
    )
    assert (
        pay["evidence_refs"] == ["evidence-001", "evidence-002"]
        and pay["previous_policy_sha256"] == HASH
    )
    with pytest.raises(ContractError) as derr:
        prepare_resolution(
            reason="resolved",
            evidence_refs=["evidence-001"],
            previous_classification_input_sha256=HASH,
            previous_policy_sha256=HASH,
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
    repo = create_repository(tmp_path / "repository")
    start(repo, monkeypatch)
    make_ready(repo, route=cur)
    args = [
        "escalate",
        "TASK-0001",
        "--to",
        tgt,
        "--reason-code",
        "scope_expanded",
        "--impact",
        "more files",
        "--next-step",
        "reclassify",
        "--actor",
        "agent",
    ]
    assert main(args) == 0
    first = load_task_record(repo, "TASK-0001")
    assert first.task["current_state"] == exp_state and (
        first.events[-1]["payload"]["old_route"],
        first.events[-1]["payload"]["new_route"],
    ) == (cur, tgt)
    assert main(args) == 0 and len(load_task_record(repo, "TASK-0001").events) == len(first.events)

    if cur == "REVIEW":
        r2 = create_repository(tmp_path / "same")
        start(r2, monkeypatch)
        make_ready(r2, route="REVIEW")
        base = [
            "escalate",
            "TASK-0001",
            "--impact",
            "binding",
            "--next-step",
            "reclassify",
            "--actor",
            "agent",
        ]
        assert main([*base, "--to", "ASK", "--reason-code", "scope_expanded"]) == 1
        assert main([*base, "--to", "REVIEW", "--reason-code", "scope_expanded"]) == 1
        assert main([*base, "--to", "REVIEW", "--reason-code", "policy_changed"]) == 0
        assert load_task_record(r2, "TASK-0001").task["current_state"] == "ESCALATED"


def test_block_resolution_evidence_and_transition_failure_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "cli")
    start(repo, monkeypatch)
    task = load_task_record(repo, "TASK-0001").task
    task["decision_units"][0].update(impact_categories=[], controlled_actions=[])
    atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), task)
    make_ready(repo, route="REVIEW")
    assert (
        main(
            [
                "escalate",
                "TASK-0001",
                "--to",
                "BLOCK",
                "--reason-code",
                "credentials_required",
                "--impact",
                "unavail",
                "--next-step",
                "ev",
                "--actor",
                "agent",
            ]
        )
        == 0
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
    resolve_task_path(repo, "TASK-0001", "resolution.md").write_text("resolved\n", encoding="utf-8")
    assert (
        main(
            [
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
        )
        == 0
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    evs = [e["event_type"] for e in load_task_record(repo, "TASK-0001").events]
    assert "block_resolved" in evs and "resolution_recorded" in evs

    r2 = create_repository(tmp_path / "rec")
    start(r2, monkeypatch)
    t2 = load_task_record(r2, "TASK-0001").task
    t2["decision_units"][0].update(impact_categories=[], controlled_actions=[])
    atomic_write_yaml(resolve_task_path(r2, "TASK-0001", "task.yaml"), t2)
    make_ready(r2, route="REVIEW")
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
    monkeypatch.setattr(
        classification_service,
        "transition_task_record",
        lambda *_a, **_k: (_ for _ in ()).throw(
            StorageError("sim", code="STATE_EVENT_APPEND_FAILED")
        ),
    )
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
