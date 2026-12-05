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
AT = "2026-08-20T14:00:00Z"


def _fx() -> dict[str, Any]:
    return dict(
        json.loads(
            (PROJECT_ROOT / "tests/fixtures/state/transitions.json").read_text(encoding="utf-8")
        )
    )


def _task(state: str = "NEW") -> dict[str, object]:
    return {"task_id": "TASK-0001", "current_state": state}


def _tr(
    st: str,
    to: str,
    ev: str,
    pre: set[str] | None = None,
    *,
    seq: int = 2,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return create_transition_event(
        _task(st),
        target_state=to,
        event_type=ev,
        actor="tester",
        payload=payload or {},
        sequence=seq,
        satisfied_preconditions=pre or set(),
        occurred_at=AT,
    )


def _rec(
    st: str, ev: str, *, seq: int = 1, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    return create_record_event(
        _task(st),
        event_type=ev,
        actor="aiflow",
        payload=payload or {},
        sequence=seq,
        occurred_at=AT,
    )


def _classified() -> list[dict[str, Any]]:
    return [
        _rec("NEW", "task_created"),
        _tr("NEW", "CLASSIFIED", "classification_recorded", {"classification_available"}),
    ]


def _persist(repo: Path) -> dict[str, Any]:
    task = json.loads(
        (PROJECT_ROOT / "tests/fixtures/contracts/valid/task.json").read_text(encoding="utf-8")
    )
    task.update(current_state="NEW", task_id="TASK-0001", subject_commit="1" * 40)
    task["decision_units"][0]["task_id"] = "TASK-0001"
    d = repo / ".ai/tasks/TASK-0001"
    d.mkdir(parents=True)
    atomic_write_yaml(d / "task.yaml", task)
    atomic_write_text(
        d / "events.jsonl", json.dumps(_rec("NEW", "task_created"), sort_keys=True) + "\n"
    )
    return task


def _sync(mode: Literal["provisional", "final"] = "final") -> VerificationGitAssessment:
    sc = ScopeAssessment((), (), ())
    return VerificationGitAssessment(
        mode=mode,
        gate_eligible=mode == "final",
        reason_codes=() if mode == "final" else ("VERIFY_PROVISIONAL_NOT_GATE",),
        subject_commit="2" * 40,
        attestation_head="2" * 40,
        committed_scope=sc,
        attestation_scope=sc,
        worktree_scope=sc,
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


def test_transition_table_edges_and_illegal_targets() -> None:
    fx = _fx()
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

    for t in fx["transitions"]:
        ev = _tr(
            t["from"],
            t["to"],
            t["event_type"],
            set(t["preconditions"]),
            payload={"reason": "fixture"},
        )
        assert (ev["from_state"], ev["to_state"], ev["event_type"]) == (
            t["from"],
            t["to"],
            t["event_type"],
        )

    for st in sorted(ALL_STATES):
        allowed = {t for s, t in TRANSITIONS if s == st}
        illegal = next(c for c in sorted(ALL_STATES) if c != st and c not in allowed)
        with pytest.raises(StateTransitionError) as caught:
            _tr(st, illegal, "invented_transition")
        assert caught.value.code == "STATE_TRANSITION_NOT_ALLOWED"

    with pytest.raises(StateTransitionError) as c_pre:
        _tr("WAITING_FOR_ASK", "READY_TO_IMPLEMENT", "ask_answered", {"answer_recorded"})
    assert c_pre.value.code == "STATE_PRECONDITION_MISSING" and c_pre.value.details["missing"] == [
        "spec_frozen"
    ]
    with pytest.raises(StateTransitionError) as c_ev:
        _rec("NEW", "invented_self_loop", seq=2)
    assert c_ev.value.code == "STATE_EVENT_NOT_ALLOWED"
    for et in ("observation_recorded", "observation_refused"):
        assert (
            _rec(
                "IMPLEMENTING",
                et,
                seq=2,
                payload={"observation_sha256": "a" * 64, "decision_sha256": "b" * 64},
            )["from_state"]
            == "IMPLEMENTING"
        )
        with pytest.raises(StateTransitionError):
            _tr("IMPLEMENTING", "ESCALATED", et, {"escalation_recorded"})


def test_replay_validation_and_ordering() -> None:
    events = _classified()
    assert replay_events(events, task_id="TASK-0001") == "CLASSIFIED"
    assert_task_matches_events(_task("CLASSIFIED"), events)
    with pytest.raises(StateTransitionError) as mm:
        assert_task_matches_events(_task("NEW"), events)
    assert mm.value.code == "STATE_MATERIALIZATION_MISMATCH"
    for seqs in ((1, 3), (1, 1)):
        ev = _classified()
        ev[0]["sequence"], ev[1]["sequence"] = seqs
        with pytest.raises(StateTransitionError) as sq:
            replay_events(ev, task_id="TASK-0001")
        assert sq.value.code == "STATE_EVENT_SEQUENCE_INVALID"
    ev2 = _classified()
    ev2[1]["from_state"] = "FAILED"
    with pytest.raises(StateTransitionError) as ch:
        replay_events(ev2, task_id="TASK-0001")
    assert ch.value.code == "STATE_EVENT_CHAIN_INVALID"


def test_transition_persists_event_and_materialized_state(tmp_path: Path) -> None:
    _persist(tmp_path)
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


def test_tamper_recovery_and_subject_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    t1 = tmp_path / "tamper"
    task = _persist(t1)
    task["current_state"] = "CLASSIFIED"
    atomic_write_yaml(t1 / ".ai/tasks/TASK-0001/task.yaml", task)
    with pytest.raises(StateTransitionError) as caught:
        load_task_record(t1, "TASK-0001")
    assert caught.value.code == "STATE_MATERIALIZATION_MISMATCH"

    t2 = tmp_path / "recover"
    _persist(t2)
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
    monkeypatch.setattr(task_service, "_replace_materialized_task", orig)
    rec = load_task_record(t2, "TASK-0001")
    assert (
        rec.task["current_state"] == "CLASSIFIED"
        and rec.events[-1]["event_type"] == "state_recovered"
    )

    ta = tmp_path / "atom"
    _persist(ta)
    monkeypatch.setattr(
        task_service, "evaluate_verification_git_context", lambda *_a, **_kw: _sync()
    )
    first = evaluate_and_sync_verification_subject(ta, "TASK-0001", mode="final", actor="verifier")
    assert first.subject_commit == "2" * 40 and len(load_task_record(ta, "TASK-0001").events) == 2
    evaluate_and_sync_verification_subject(ta, "TASK-0001", mode="final", actor="verifier")
    assert len(load_task_record(ta, "TASK-0001").events) == 2

    tp = tmp_path / "prov"
    _persist(tp)
    monkeypatch.setattr(
        task_service, "evaluate_verification_git_context", lambda *_a, **_kw: _sync("provisional")
    )
    evaluate_and_sync_verification_subject(tp, "TASK-0001", mode="provisional", actor="verifier")
    assert len(load_task_record(tp, "TASK-0001").events) == 1
    monkeypatch.setattr(
        task_service, "evaluate_verification_git_context", lambda *_a, **_kw: _sync()
    )
    monkeypatch.setattr(
        task_service, "_replace_materialized_task", lambda *_a: (_ for _ in ()).throw(OSError("r"))
    )
    with pytest.raises(StorageError):
        evaluate_and_sync_verification_subject(tp, "TASK-0001", mode="final", actor="verifier")
    monkeypatch.setattr(task_service, "_replace_materialized_task", orig)
    evaluate_and_sync_verification_subject(tp, "TASK-0001", mode="final", actor="verifier")
    assert load_task_record(tp, "TASK-0001").task["subject_commit"] == "2" * 40

    for field, val in [("goal", "tampered"), ("subject_commit", "3" * 40)]:
        tb = tmp_path / f"bad_{field}"
        _persist(tb)
        monkeypatch.setattr(
            task_service,
            "_replace_materialized_task",
            lambda *_a: (_ for _ in ()).throw(OSError("r")),
        )
        with pytest.raises(StorageError):
            evaluate_and_sync_verification_subject(tb, "TASK-0001", mode="final", actor="verifier")
        sp = tb / ".ai/tasks/TASK-0001/task.yaml.next"
        staged = yaml.safe_load(sp.read_text(encoding="utf-8"))
        staged[field] = val
        atomic_write_yaml(sp, staged)
        monkeypatch.setattr(task_service, "_replace_materialized_task", orig)
        with pytest.raises(StateTransitionError) as c_bad:
            load_task_record(tb, "TASK-0001")
        assert c_bad.value.code == "STATE_MATERIALIZATION_MISMATCH"
