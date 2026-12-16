"""Bounded task-local persistence for deterministic observation decisions."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from aiflow.decision_units import parse_decision_units
from aiflow.errors import ContractError
from aiflow.escalation import escalate_task
from aiflow.freshness import current_classification_input_digest
from aiflow.git_context import collect_git_context, commits_are_ancestral
from aiflow.observation import (
    Observation,
    ObservationSource,
    parse_observation,
    serialize_observation,
)
from aiflow.observation_decision import (
    DecisionDisposition,
    DecisionRoute,
    ObservationDecision,
    VerificationLevel,
    decide_observation,
    observation_digest,
    parse_observation_decision,
    serialize_observation_decision,
)
from aiflow.policy import load_policy_bundle
from aiflow.storage import canonical_sha256, read_task_dict
from aiflow.task_service import load_task_record, read_task_record_strict, record_task_event

_OBS_STATES = frozenset(
    "WAITING_FOR_ASK WAITING_FOR_SPEC_REVIEW READY_TO_IMPLEMENT IMPLEMENTING VERIFYING "
    "VERIFIED FAILED WAITING_FOR_FINAL_REVIEW APPROVED_FOR_MERGE ESCALATED BLOCKED".split()
)


@dataclass(frozen=True)
class ObservationApplication:
    """One fail-closed observation application outcome."""

    decision: ObservationDecision
    audit_event: Mapping[str, object] | None
    escalation_event: Mapping[str, object] | None


def _need(cond: bool, code: str) -> None:
    if not cond:
        raise ContractError("Observation application is invalid", code=code)


def _decision_digest(decision: ObservationDecision) -> str:
    return canonical_sha256(serialize_observation_decision(decision))


def _classification(repository_root: Path, task_id: str) -> Mapping[str, object]:
    return read_task_dict(
        repository_root,
        task_id,
        "classification.json",
        contract_name="classification",
        code="OBSERVATION_CLASSIFICATION_INVALID",
        message="Observation application is invalid",
    )


def _current_facts(
    repository_root: Path, task_id: str, observation: Observation
) -> tuple[dict[str, object], Mapping[str, object], DecisionRoute, VerificationLevel]:
    _need(isinstance(observation, Observation), "OBSERVATION_INVALID")
    record = read_task_record_strict(repository_root, task_id)
    task = record.task
    _need(task.get("current_state") in _OBS_STATES, "OBSERVATION_STATE_INVALID")
    base, subj = task["base_commit"], task["subject_commit"] or task["base_commit"]
    bind_ok = (
        task.get("task_id") == task_id
        and observation.task_id == task_id
        and observation.base_commit == base
        and observation.subject_commit == subj
    )
    _need(bind_ok, "OBSERVATION_BINDING_STALE")
    ctx = collect_git_context(repository_root)
    git_ok = (
        ctx.repository_id == task.get("repository_id")
        and ctx.branch == task.get("branch")
        and ctx.head == subj
        and isinstance(base, str)
        and isinstance(subj, str)
        and commits_are_ancestral(
            repository_root, base_commit=base, subject_commit=subj, head_commit=ctx.head
        )
    )
    _need(git_ok, "OBSERVATION_GIT_BINDING_STALE")
    bundle = load_policy_bundle(repository_root)
    _need(observation.policy_sha256 == bundle.sha256, "OBSERVATION_POLICY_STALE")
    cls = _classification(repository_root, task_id)
    cur_in, synced = current_classification_input_digest(
        task, parse_decision_units(task), cls, record.events
    )
    cls_ok = (
        cls.get("task_id") == task_id
        and cls.get("base_commit") == base
        and (cls.get("subject_commit") == subj or synced)
        and cls.get("policy_sha256") == bundle.sha256
        and cls.get("classification_input_sha256") == cur_in
    )
    _need(cls_ok, "OBSERVATION_CLASSIFICATION_STALE")
    try:
        route, level = (
            DecisionRoute(str(cls["effective_route"])),
            VerificationLevel(str(cls["effective_verification_level"])),
        )
    except (KeyError, ValueError) as error:
        raise ContractError(
            "Observation application is invalid", code="OBSERVATION_CLASSIFICATION_INVALID"
        ) from error
    return task, cls, route, level


def evaluate_observation(
    repository_root: Path, task_id: str, observation: Observation
) -> ObservationDecision:
    """Validate current bindings and decide without writing task-local state."""
    _, _, route, level = _current_facts(repository_root, task_id, observation)
    return decide_observation(observation, route, level)


def _audit_payload(observation: Observation, decision: ObservationDecision) -> dict[str, object]:
    return {
        "observation": serialize_observation(observation),
        "observation_sha256": observation_digest(observation),
        "decision": serialize_observation_decision(decision),
        "decision_sha256": _decision_digest(decision),
    }


def _existing_audit(
    events: tuple[Mapping[str, object], ...],
    *,
    expected_type: str,
    expected_pl: Mapping[str, object],
) -> Mapping[str, object] | None:
    exp_sha, exp_obs = expected_pl["observation_sha256"], expected_pl["observation"]
    for ev in events:
        et, pl = ev.get("event_type"), ev.get("payload")
        if et not in {"observation_recorded", "observation_refused"}:
            _need(
                not (
                    isinstance(pl, Mapping)
                    and (
                        pl.get("observation_sha256") == exp_sha or pl.get("observation") == exp_obs
                    )
                ),
                "OBSERVATION_AUDIT_CONFLICT",
            )
            continue
        _need(isinstance(pl, Mapping), "OBSERVATION_AUDIT_CONFLICT")
        assert isinstance(pl, Mapping)
        try:
            p_obs, p_dec = (
                parse_observation(pl.get("observation")),
                parse_observation_decision(pl.get("decision")),
            )
        except ContractError as error:
            raise ContractError(
                "Observation application is invalid", code="OBSERVATION_AUDIT_CONFLICT"
            ) from error
        p_sha = observation_digest(p_obs)
        _need(
            pl.get("observation_sha256") == p_sha
            and p_dec.observation_sha256 == p_sha
            and pl.get("decision_sha256") == _decision_digest(p_dec),
            "OBSERVATION_AUDIT_CONFLICT",
        )
        if p_sha != exp_sha:
            continue
        _need(
            et == expected_type
            and pl == expected_pl
            and pl.get("decision_sha256") == expected_pl["decision_sha256"],
            "OBSERVATION_AUDIT_CONFLICT",
        )
        return ev
    return None


def apply_observation(
    repository_root: Path, task_id: str, observation: Observation, *, actor: str
) -> ObservationApplication:
    """Validate, decide, audit, and if necessary delegate a monotonic escalation."""
    _need(isinstance(observation, Observation), "OBSERVATION_INVALID")
    _need(observation.source is not ObservationSource.CI, "OBSERVATION_CI_PERSISTENCE_FORBIDDEN")
    _need(bool(actor.strip()), "OBSERVATION_ACTOR_INVALID")
    decision = evaluate_observation(repository_root, task_id, observation)
    payload = _audit_payload(observation, decision)
    record = load_task_record(repository_root, task_id)
    if decision.disposition in {DecisionDisposition.REFUSE, DecisionDisposition.RECORD}:
        ev_type = (
            "observation_refused"
            if decision.disposition is DecisionDisposition.REFUSE
            else "observation_recorded"
        )
        event = (
            _existing_audit(record.events, expected_type=ev_type, expected_pl=payload)
            or record_task_event(
                repository_root, task_id, event_type=ev_type, actor=actor, payload=payload
            ).event
        )
        return ObservationApplication(decision, event, None)
    _need(
        decision.disposition is DecisionDisposition.ESCALATE and decision.target_route is not None,
        "OBSERVATION_DECISION_INVALID",
    )
    assert decision.target_route is not None
    audit_ev = (
        _existing_audit(record.events, expected_type="observation_recorded", expected_pl=payload)
        or record_task_event(
            repository_root,
            task_id,
            event_type="observation_recorded",
            actor=actor,
            payload=payload,
        ).event
    )
    if load_task_record(repository_root, task_id).task.get("current_state") in {
        "ESCALATED",
        "BLOCKED",
    }:
        return ObservationApplication(decision, audit_ev, None)
    esc = escalate_task(
        repository_root,
        task_id,
        target_route=decision.target_route.value,
        reason_code=decision.reason_code.value,
        impact="observation:" + observation_digest(observation),
        next_step="recover:" + ",".join(c.value for c in decision.required_conditions),
        actor=actor,
        existing_work_disposition="preserve_and_reassess",
    )
    return ObservationApplication(decision, audit_ev, esc.event)
