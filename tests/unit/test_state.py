"""Table-driven state transition, replay, and recovery tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import pytest
import yaml

from aiflow import task_service
from aiflow.errors import StateTransitionError, StorageError
from aiflow.git_context import VerificationGitAssessment
from aiflow.scope import ScopeAssessment
from aiflow.state import (
    ALL_STATES,
    NON_STATE_EVENTS,
    TRANSITIONS,
    assert_task_matches_events,
    create_record_event,
    create_transition_event,
    replay_events,
)
from aiflow.storage import atomic_write_text, atomic_write_yaml
from aiflow.task_service import (
    evaluate_and_sync_verification_subject,
    load_task_record,
    transition_task_record,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TRANSITION_FIXTURE = PROJECT_ROOT / "tests" / "fixtures" / "state" / "transitions.json"
OCCURRED_AT = "2026-08-20T14:00:00Z"


def fixture() -> dict[str, Any]:
    val = json.loads(TRANSITION_FIXTURE.read_text(encoding="utf-8"))
    assert isinstance(val, dict)
    return val


def minimal_task(state: str = "NEW") -> dict[str, object]:
    return {"task_id": "TASK-0001", "current_state": state}


def initial_event() -> dict[str, Any]:
    return create_record_event(
        minimal_task(),
        event_type="task_created",
        actor="aiflow",
        payload={},
        sequence=1,
        occurred_at=OCCURRED_AT,
    )


def classified_events() -> list[dict[str, Any]]:
    return [
        initial_event(),
        create_transition_event(
            minimal_task(),
            target_state="CLASSIFIED",
            event_type="classification_recorded",
            actor="tester",
            payload={},
            sequence=2,
            satisfied_preconditions={"classification_available"},
            occurred_at=OCCURRED_AT,
        ),
    ]


def persistent_task(repository: Path) -> dict[str, Any]:
    task = json.loads(
        (PROJECT_ROOT / "tests/fixtures/contracts/valid/task.json").read_text(encoding="utf-8")
    )
    task["current_state"], task["task_id"], task["subject_commit"] = "NEW", "TASK-0001", "1" * 40
    task["decision_units"][0]["task_id"] = "TASK-0001"
    d = repository / ".ai" / "tasks" / "TASK-0001"
    d.mkdir(parents=True)
    atomic_write_yaml(d / "task.yaml", task)
    atomic_write_text(d / "events.jsonl", json.dumps(initial_event(), sort_keys=True) + "\n")
    return task


def sync_assessment(mode: Literal["provisional", "final"] = "final") -> VerificationGitAssessment:
    scope = ScopeAssessment((), (), ())
    return VerificationGitAssessment(
        mode=mode,
        gate_eligible=mode == "final",
        reason_codes=() if mode == "final" else ("VERIFY_PROVISIONAL_NOT_GATE",),
        subject_commit="2" * 40,
        attestation_head="2" * 40,
        committed_scope=scope,
        attestation_scope=scope,
        worktree_scope=scope,
        subject_sync_event={
            "event_type": "subject_commit_synchronized",
            "old_subject_commit": "1" * 40,
            "new_subject_commit": "2" * 40,
            "base_commit": "1" * 40,
            "observed_head": "2" * 40,
            "repository_id": "123e4567-e89b-42d3-a456-426614174000",
            "branch": "main",
            "mode": mode,
        },
    )


def test_transition_table_and_non_state_events() -> None:
    fx = fixture()
    expected = {
        (i["from"], i["to"]): (i["event_type"], frozenset(i["preconditions"]))
        for i in fx["transitions"]
    }
    assert {e: (r.event_type, r.preconditions) for e, r in TRANSITIONS.items()} == expected
    assert NON_STATE_EVENTS == frozenset(fx["non_state_events"]) | {
        "subject_commit_synchronized",
        "review_recorded",
        "review_finding_resolved",
        "observation_recorded",
        "observation_refused",
        "risk_facts_recorded",
    }

    with pytest.raises(StateTransitionError) as caught:
        create_transition_event(
            minimal_task("WAITING_FOR_ASK"),
            target_state="READY_TO_IMPLEMENT",
            event_type="ask_answered",
            actor="t",
            payload={},
            sequence=2,
            satisfied_preconditions={"answer_recorded"},
            occurred_at=OCCURRED_AT,
        )
    assert caught.value.code == "STATE_PRECONDITION_MISSING" and caught.value.details[
        "missing"
    ] == ["spec_frozen"]

    with pytest.raises(StateTransitionError):
        create_transition_event(
            minimal_task(),
            target_state="NEW",
            event_type="spec_frozen",
            actor="t",
            payload={},
            sequence=2,
            satisfied_preconditions=set(),
            occurred_at=OCCURRED_AT,
        )
    assert (
        create_record_event(
            minimal_task(),
            event_type="spec_frozen",
            actor="t",
            payload={},
            sequence=2,
            occurred_at=OCCURRED_AT,
        )["from_state"]
        == "NEW"
    )
    with pytest.raises(StateTransitionError) as caught2:
        create_record_event(
            minimal_task(),
            event_type="invented_self_loop",
            actor="t",
            payload={},
            sequence=2,
            occurred_at=OCCURRED_AT,
        )
    assert caught2.value.code == "STATE_EVENT_NOT_ALLOWED"


@pytest.mark.parametrize("transition", fixture()["transitions"])
def test_every_allowed_edge_creates_a_valid_event(transition: dict[str, Any]) -> None:
    ev = create_transition_event(
        minimal_task(transition["from"]),
        target_state=transition["to"],
        event_type=transition["event_type"],
        actor="tester",
        payload={"reason": "fixture"},
        sequence=2,
        satisfied_preconditions=set(transition["preconditions"]),
        occurred_at=OCCURRED_AT,
    )
    assert (ev["from_state"], ev["to_state"], ev["event_type"]) == (
        transition["from"],
        transition["to"],
        transition["event_type"],
    )


@pytest.mark.parametrize("state", sorted(ALL_STATES))
def test_every_state_rejects_an_illegal_target(state: str) -> None:
    allowed = {t for s, t in TRANSITIONS if s == state}
    illegal = next(c for c in sorted(ALL_STATES) if c != state and c not in allowed)
    with pytest.raises(StateTransitionError) as caught:
        create_transition_event(
            minimal_task(state),
            target_state=illegal,
            event_type="invented_transition",
            actor="t",
            payload={},
            sequence=2,
            satisfied_preconditions=set(),
            occurred_at=OCCURRED_AT,
        )
    assert caught.value.code == "STATE_TRANSITION_NOT_ALLOWED"


@pytest.mark.parametrize("event_type", ["observation_recorded", "observation_refused"])
def test_observation_audit_events_are_non_state_only(event_type: str) -> None:
    ev = create_record_event(
        minimal_task("IMPLEMENTING"),
        event_type=event_type,
        actor="t",
        payload={"observation_sha256": "a" * 64, "decision_sha256": "b" * 64},
        sequence=2,
        occurred_at=OCCURRED_AT,
    )
    assert ev["from_state"] == ev["to_state"] == "IMPLEMENTING"
    with pytest.raises(StateTransitionError) as caught:
        create_transition_event(
            minimal_task("IMPLEMENTING"),
            target_state="ESCALATED",
            event_type=event_type,
            actor="t",
            payload={},
            sequence=2,
            satisfied_preconditions={"escalation_recorded"},
            occurred_at=OCCURRED_AT,
        )
    assert caught.value.code == "STATE_TRANSITION_NOT_ALLOWED"


def test_replay_validation_and_ordering() -> None:
    events = classified_events()
    assert replay_events(events, task_id="TASK-0001") == "CLASSIFIED"
    assert_task_matches_events(minimal_task("CLASSIFIED"), events)
    with pytest.raises(StateTransitionError) as mm:
        assert_task_matches_events(minimal_task("NEW"), events)
    assert mm.value.code == "STATE_MATERIALIZATION_MISMATCH"

    for seqs in ((1, 3), (1, 1)):
        ev = classified_events()
        ev[0]["sequence"], ev[1]["sequence"] = seqs
        with pytest.raises(StateTransitionError) as sq:
            replay_events(ev, task_id="TASK-0001")
        assert sq.value.code == "STATE_EVENT_SEQUENCE_INVALID"

    ev2 = classified_events()
    ev2[1]["from_state"] = "FAILED"
    with pytest.raises(StateTransitionError) as ch:
        replay_events(ev2, task_id="TASK-0001")
    assert ch.value.code == "STATE_EVENT_CHAIN_INVALID"

    first = initial_event()
    first["sequence"] = 2
    later = dict(first)
    later.pop("actor")
    with pytest.raises(StateTransitionError) as ord_err:
        replay_events([first, later])
    assert ord_err.value.code == "STATE_EVENT_SEQUENCE_INVALID"


def test_transition_persists_event_and_materialized_state(tmp_path: Path) -> None:
    persistent_task(tmp_path)
    res = transition_task_record(
        tmp_path,
        "TASK-0001",
        target_state="CLASSIFIED",
        event_type="classification_recorded",
        actor="tester",
        payload={},
        satisfied_preconditions={"classification_available"},
    )
    loaded = load_task_record(tmp_path, "TASK-0001")
    assert (
        res.task["current_state"],
        res.event["sequence"],
        loaded.task["current_state"],
        len(loaded.events),
    ) == ("CLASSIFIED", 2, "CLASSIFIED", 2)


def test_tamper_and_replace_interruption_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t1 = tmp_path / "tamper"
    task = persistent_task(t1)
    task["current_state"] = "CLASSIFIED"
    atomic_write_yaml(t1 / ".ai/tasks/TASK-0001/task.yaml", task)
    with pytest.raises(StateTransitionError) as caught:
        load_task_record(t1, "TASK-0001")
    assert caught.value.code == "STATE_MATERIALIZATION_MISMATCH"

    t2 = tmp_path / "recover"
    persistent_task(t2)
    orig = task_service._replace_materialized_task
    monkeypatch.setattr(
        task_service,
        "_replace_materialized_task",
        lambda *_a: (_ for _ in ()).throw(OSError("sim")),
    )
    with pytest.raises(StorageError) as sc:
        transition_task_record(
            t2,
            "TASK-0001",
            target_state="CLASSIFIED",
            event_type="classification_recorded",
            actor="tester",
            payload={},
            satisfied_preconditions={"classification_available"},
        )
    assert sc.value.code == "STATE_MATERIALIZATION_FAILED"
    assert (
        yaml.safe_load((t2 / ".ai/tasks/TASK-0001/task.yaml").read_text(encoding="utf-8"))[
            "current_state"
        ]
        == "NEW"
    )
    assert (
        len((t2 / ".ai/tasks/TASK-0001/events.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    )

    monkeypatch.setattr(task_service, "_replace_materialized_task", orig)
    rec = load_task_record(t2, "TASK-0001")
    assert rec.task["current_state"] == "CLASSIFIED" and len(rec.events) == 3
    assert (
        rec.events[-1]["event_type"],
        rec.events[-1]["from_state"],
        rec.events[-1]["to_state"],
    ) == ("state_recovered", "CLASSIFIED", "CLASSIFIED")


def test_subject_sync_atomicity_idempotency_and_provisional_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t1 = tmp_path / "atom"
    persistent_task(t1)
    monkeypatch.setattr(
        task_service, "evaluate_verification_git_context", lambda *_a, **_kw: sync_assessment()
    )
    first = evaluate_and_sync_verification_subject(t1, "TASK-0001", mode="final", actor="verifier")
    rec = load_task_record(t1, "TASK-0001")
    assert first.subject_commit == rec.task["subject_commit"] == "2" * 40 and len(rec.events) == 2
    assert (rec.events[-1]["event_type"], rec.events[-1]["payload"]["observed_head"]) == (
        "subject_commit_synchronized",
        "2" * 40,
    )
    evaluate_and_sync_verification_subject(t1, "TASK-0001", mode="final", actor="verifier")
    assert len(load_task_record(t1, "TASK-0001").events) == 2

    t2 = tmp_path / "prov"
    persistent_task(t2)
    monkeypatch.setattr(
        task_service,
        "evaluate_verification_git_context",
        lambda *_a, **_kw: sync_assessment("provisional"),
    )
    evaluate_and_sync_verification_subject(t2, "TASK-0001", mode="provisional", actor="verifier")
    assert len(load_task_record(t2, "TASK-0001").events) == 1
    monkeypatch.setattr(
        task_service, "evaluate_verification_git_context", lambda *_a, **_kw: sync_assessment()
    )
    orig = task_service._replace_materialized_task
    monkeypatch.setattr(
        task_service,
        "_replace_materialized_task",
        lambda *_a: (_ for _ in ()).throw(OSError("replace")),
    )
    with pytest.raises(StorageError) as sc:
        evaluate_and_sync_verification_subject(t2, "TASK-0001", mode="final", actor="verifier")
    assert sc.value.code == "STATE_MATERIALIZATION_FAILED"
    monkeypatch.setattr(task_service, "_replace_materialized_task", orig)
    evaluate_and_sync_verification_subject(t2, "TASK-0001", mode="final", actor="verifier")
    r2 = load_task_record(t2, "TASK-0001")
    assert r2.task["subject_commit"] == "2" * 40 and len(r2.events) == 2


@pytest.mark.parametrize(("field", "value"), [("goal", "tampered"), ("subject_commit", "3" * 40)])
def test_subject_sync_recovery_rejects_unbound_staged_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    persistent_task(tmp_path)
    monkeypatch.setattr(
        task_service, "evaluate_verification_git_context", lambda *_a, **_kw: sync_assessment()
    )
    orig = task_service._replace_materialized_task
    monkeypatch.setattr(
        task_service,
        "_replace_materialized_task",
        lambda *_a: (_ for _ in ()).throw(OSError("replace")),
    )
    with pytest.raises(StorageError):
        evaluate_and_sync_verification_subject(
            tmp_path, "TASK-0001", mode="final", actor="verifier"
        )
    sp = tmp_path / ".ai/tasks/TASK-0001/task.yaml.next"
    staged = yaml.safe_load(sp.read_text(encoding="utf-8"))
    staged[field] = value
    atomic_write_yaml(sp, staged)
    monkeypatch.setattr(task_service, "_replace_materialized_task", orig)
    with pytest.raises(StateTransitionError) as caught:
        load_task_record(tmp_path, "TASK-0001")
    assert caught.value.code == "STATE_MATERIALIZATION_MISMATCH"
