"""Deterministic AI Flow task state transitions and event replay."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

from aiflow.contracts import (
    ContractValidationError,
    contract_validation_batch,
    require_valid_contract,
)
from aiflow.errors import StateTransitionError

ALL_STATES = frozenset(
    "NEW CLASSIFIED WAITING_FOR_ASK WAITING_FOR_SPEC_REVIEW READY_TO_IMPLEMENT "
    "BLOCKED IMPLEMENTING VERIFYING VERIFIED FAILED ESCALATED "
    "WAITING_FOR_FINAL_REVIEW APPROVED_FOR_MERGE MERGED".split()
)


@dataclass(frozen=True)
class TransitionRule:
    """One allowed edge and the prerequisite categories checked before it."""

    event_type: str
    preconditions: frozenset[str]


_EDGE_TABLE = """
NEW>CLASSIFIED:classification_recorded=classification_available
CLASSIFIED>WAITING_FOR_ASK:ask_required=classification_route_selected
CLASSIFIED>WAITING_FOR_SPEC_REVIEW:spec_review_required=classification_route_selected
CLASSIFIED>READY_TO_IMPLEMENT:implementation_ready=classification_route_selected
CLASSIFIED>BLOCKED:classification_blocked=blocking_condition_recorded
WAITING_FOR_ASK>READY_TO_IMPLEMENT,WAITING_FOR_SPEC_REVIEW:ask_answered=answer_recorded,spec_frozen
WAITING_FOR_SPEC_REVIEW>READY_TO_IMPLEMENT:spec_approved=spec_frozen,spec_approval_valid
READY_TO_IMPLEMENT>IMPLEMENTING:implementation_started=readiness_satisfied
FAILED>IMPLEMENTING:implementation_retried=retry_reason_recorded
IMPLEMENTING>VERIFYING:verification_started=implementation_complete
VERIFYING>VERIFIED:verification_passed=verification_passed
VERIFYING>FAILED:verification_failed=verification_failed
VERIFYING>IMPLEMENTING:verification_checked=provisional_complete
VERIFYING>ESCALATED:verification_escalated=escalation_recorded
VERIFYING>BLOCKED:verification_blocked=blocking_condition_recorded
VERIFIED>APPROVED_FOR_MERGE:merge_approved_automatically=final_review_not_required
VERIFIED>WAITING_FOR_FINAL_REVIEW:final_review_required=final_review_required
WAITING_FOR_FINAL_REVIEW>APPROVED_FOR_MERGE:code_approved=code_approval_valid
APPROVED_FOR_MERGE>MERGED:merge_recorded=merge_commit_verified
VERIFIED,WAITING_FOR_FINAL_REVIEW,APPROVED_FOR_MERGE>VERIFYING:verification_restarted=reverification_requested
WAITING_FOR_ASK,WAITING_FOR_SPEC_REVIEW,READY_TO_IMPLEMENT,FAILED,IMPLEMENTING,VERIFIED,WAITING_FOR_FINAL_REVIEW,APPROVED_FOR_MERGE>ESCALATED:task_escalated=escalation_recorded
WAITING_FOR_ASK,WAITING_FOR_SPEC_REVIEW,READY_TO_IMPLEMENT,FAILED,IMPLEMENTING,VERIFIED,WAITING_FOR_FINAL_REVIEW,APPROVED_FOR_MERGE>BLOCKED:task_blocked=blocking_condition_recorded
ESCALATED>CLASSIFIED:escalation_resolved=resolution_recorded
BLOCKED>CLASSIFIED:block_resolved=resolution_recorded
""".strip()


def _build_transitions() -> Mapping[tuple[str, str], TransitionRule]:
    table: dict[tuple[str, str], TransitionRule] = {}
    for row in _EDGE_TABLE.splitlines():
        edge, rest = row.split(":")
        srcs, dsts = edge.split(">")
        evt, pre = rest.split("=")
        rule = TransitionRule(evt, frozenset(pre.split(",")))
        for s in srcs.split(","):
            for d in dsts.split(","):
                table[(s, d)] = rule
    return MappingProxyType(table)


TRANSITIONS: Mapping[tuple[str, str], TransitionRule] = _build_transitions()
NON_STATE_EVENTS = frozenset(
    "task_created spec_frozen ask_answer_recorded approval_recorded evidence_generated "
    "subject_commit_synchronized state_recovered resolution_recorded review_recorded "
    "review_finding_resolved observation_recorded observation_refused risk_facts_recorded".split()
)


def utc_timestamp() -> str:
    """Return the shared UTC timestamp used by task records and process results."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _req(cond: bool, msg: str, code: str, **details: Any) -> None:
    if not cond:
        raise StateTransitionError(msg, code=code, details=details)


def _task_fields(task: Mapping[str, object]) -> tuple[str, str]:
    tid, st = task.get("task_id"), task.get("current_state")
    ok = isinstance(tid, str) and isinstance(st, str) and st in ALL_STATES
    _req(ok, "Task identity or state is invalid", "STATE_TASK_INVALID")
    return str(tid), str(st)


def _mk_ev(
    tid: str,
    seq: int,
    src: str,
    dst: str,
    et: str,
    actor: str,
    pl: Mapping[str, object],
    ts: str | None,
) -> dict[str, Any]:
    _req(seq >= 1 and bool(actor.strip()), "Invalid sequence or actor", "STATE_EVENT_INVALID")
    ev = {
        "schema_version": "1.0",
        "task_id": tid,
        "sequence": seq,
        "from_state": src,
        "to_state": dst,
        "event_type": et,
        "actor": actor.strip(),
        "occurred_at": ts or utc_timestamp(),
        "payload": dict(pl),
    }
    require_valid_contract("event", ev)
    return ev


def create_transition_event(
    task: Mapping[str, object],
    *,
    target_state: str,
    event_type: str,
    actor: str,
    payload: Mapping[str, object],
    sequence: int,
    satisfied_preconditions: Set[str],
    occurred_at: str | None = None,
) -> dict[str, Any]:
    """Create an event for one allowed state-changing edge."""
    tid, st = _task_fields(task)
    rule = TRANSITIONS.get((st, target_state))
    ok = target_state != st and rule is not None and rule.event_type == event_type
    _req(ok, "Transition not allowed", "STATE_TRANSITION_NOT_ALLOWED")
    assert rule is not None
    miss = sorted(rule.preconditions - set(satisfied_preconditions))
    _req(not miss, "Missing prerequisites", "STATE_PRECONDITION_MISSING", missing=miss)
    return _mk_ev(tid, sequence, st, target_state, event_type, actor, payload, occurred_at)


def create_record_event(
    task: Mapping[str, object],
    *,
    event_type: str,
    actor: str,
    payload: Mapping[str, object],
    sequence: int,
    occurred_at: str | None = None,
) -> dict[str, Any]:
    """Create a closed, explicitly non-state event."""
    tid, st = _task_fields(task)
    ok = event_type in NON_STATE_EVENTS
    _req(ok, "Non-state event not allowed", "STATE_EVENT_NOT_ALLOWED")
    return _mk_ev(tid, sequence, st, st, event_type, actor, payload, occurred_at)


def replay_events(events: Sequence[Mapping[str, object]], *, task_id: str | None = None) -> str:
    """Validate and replay an append-only event sequence to its terminal state."""
    with contract_validation_batch("event", len(events)) as validate:
        return _replay(events, task_id, validate)


def _replay(
    events: Sequence[Mapping[str, object]], tid: str | None, validate: Callable[[object], list[str]]
) -> str:
    _req(bool(events), "Event log is empty", "STATE_EVENT_SEQUENCE_INVALID")
    prev, exp_tid = None, tid
    for seq, ev in enumerate(events, start=1):
        if errs := validate(ev):
            raise ContractValidationError("event", errs)
        ev_tid = ev.get("task_id")
        if exp_tid is None and isinstance(ev_tid, str):
            exp_tid = ev_tid
        _req(ev_tid == exp_tid, "Task mismatch", "STATE_EVENT_TASK_MISMATCH")
        _req(ev.get("sequence") == seq, "Bad sequence", "STATE_EVENT_SEQUENCE_INVALID")
        src, dst, et = ev.get("from_state"), ev.get("to_state"), ev.get("event_type")
        _req(seq > 1 or et == "task_created", "First must create", "STATE_EVENT_SEQUENCE_INVALID")
        _req(prev is None or src == prev, "Chain mismatch", "STATE_EVENT_CHAIN_INVALID")
        ok = isinstance(src, str) and isinstance(dst, str) and isinstance(et, str)
        _req(ok, "Invalid state fields", "STATE_EVENT_INVALID")
        if src == dst:
            _req(et in NON_STATE_EVENTS, "Unknown self-loop", "STATE_EVENT_NOT_ALLOWED")
        else:
            rule = TRANSITIONS.get((str(src), str(dst)))
            _req(
                rule is not None and rule.event_type == et,
                "Bad transition",
                "STATE_TRANSITION_NOT_ALLOWED",
            )
        prev = str(dst)
    _req(prev is not None, "No terminal state", "STATE_EVENT_SEQUENCE_INVALID")
    return str(prev)


def assert_task_matches_events(
    task: Mapping[str, object], events: Sequence[Mapping[str, object]]
) -> None:
    """Reject a materialized task whose state differs from replay."""
    tid, cur = _task_fields(task)
    _req(
        cur == replay_events(events, task_id=tid),
        "Task mismatches replay",
        "STATE_MATERIALIZATION_MISMATCH",
    )
