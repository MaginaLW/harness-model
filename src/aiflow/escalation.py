"""Pure escalation and resolution preparation for governed task routing."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, Mapping, Sequence

from aiflow import decision_units, errors, policy, routing, storage, task_service

Route = Literal["AUTO", "ASK", "REVIEW", "BLOCK"]
ESCALATION_REASON_CODES = frozenset(
    "scope_expanded repeated_verification_failures new_dependencies new_permissions "
    "network_required credentials_required directional_discovery verification_unavailable "
    "backup_invalid task_description_changed policy_changed spec_changed".split()
)
SAME_ROUTE_INVALIDATION_CODES = frozenset({"policy_changed", "spec_changed"})
_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_ESCALATION_EVENTS = frozenset(
    {"task_escalated", "verification_escalated", "task_blocked", "verification_blocked"}
)
_ESCALATE_STATES = frozenset(
    "WAITING_FOR_ASK WAITING_FOR_SPEC_REVIEW READY_TO_IMPLEMENT IMPLEMENTING "
    "VERIFYING VERIFIED FAILED WAITING_FOR_FINAL_REVIEW APPROVED_FOR_MERGE".split()
)


@dataclass(frozen=True)
class EscalationPreparation:
    """The target state and immutable escalation facts for one event payload."""

    target_state: str
    payload: Mapping[str, object]


def _need(cond: bool, message: str, code: str) -> None:
    if not cond:
        raise errors.ContractError(message, code=code)


def _nonempty(value: str, code: str) -> str:
    norm = value.strip()
    _need(bool(norm), "Escalation input is required", code)
    return norm


def prepare_escalation(
    *,
    current_route: Route,
    target_route: Route,
    reason_code: str,
    impact: str,
    next_step: str,
    existing_work_disposition: str = "preserve_and_reassess",
) -> EscalationPreparation:
    """Validate a non-decreasing route change and produce its stable event payload."""
    ok = (
        current_route in routing.ROUTE_ORDER
        and target_route in routing.ROUTE_ORDER
        and target_route != "AUTO"
    )
    _need(ok, "Escalation route is invalid", "ESCALATION_ROUTE_INVALID")
    _need(reason_code in ESCALATION_REASON_CODES, "Reason invalid", "ESCALATION_REASON_INVALID")
    cur_i, tgt_i = routing.ROUTE_ORDER.index(current_route), routing.ROUTE_ORDER.index(target_route)
    _need(tgt_i >= cur_i, "Escalation cannot lower route", "ESCALATION_ROUTE_DOWNGRADE")
    _need(
        tgt_i != cur_i or reason_code in SAME_ROUTE_INVALIDATION_CODES,
        "Same-route invalid",
        "ESCALATION_SAME_ROUTE_INVALID",
    )
    pl = {
        "old_route": current_route,
        "new_route": target_route,
        "reason_code": reason_code,
        "trigger_signal": reason_code,
        "impact": _nonempty(impact, "ESCALATION_IMPACT_REQUIRED"),
        "next_step": _nonempty(next_step, "ESCALATION_NEXT_STEP_REQUIRED"),
        "existing_work_disposition": _nonempty(
            existing_work_disposition, "ESCALATION_WORK_DISPOSITION_REQUIRED"
        ),
    }
    return EscalationPreparation(
        "BLOCKED" if target_route == "BLOCK" else "ESCALATED", MappingProxyType(pl)
    )


def prepare_resolution(
    *,
    reason: str,
    evidence_refs: Sequence[str],
    previous_classification_input_sha256: str,
    previous_policy_sha256: str,
    manual_authorization: bool = False,
    authorized_by: str | None = None,
    authorized_classification_input_sha256: str | None = None,
    authorized_policy_sha256: str | None = None,
) -> Mapping[str, object]:
    """Build a version-bound resolution payload consumable by classification recovery."""
    refs = sorted({_nonempty(i, "RESOLUTION_EVIDENCE_REQUIRED") for i in evidence_refs})
    _need(bool(refs), "Resolution evidence is required", "RESOLUTION_EVIDENCE_REQUIRED")
    p_in, p_pol = previous_classification_input_sha256, previous_policy_sha256
    _need(
        bool(_HASH_PATTERN.fullmatch(p_in) and _HASH_PATTERN.fullmatch(p_pol)),
        "Invalid version",
        "RESOLUTION_VERSION_INVALID",
    )
    pl: dict[str, object] = {
        "reason": _nonempty(reason, "RESOLUTION_REASON_REQUIRED"),
        "evidence_refs": refs,
        "previous_classification_input_sha256": p_in,
        "previous_policy_sha256": p_pol,
    }
    if manual_authorization:
        a_in, a_pol = authorized_classification_input_sha256, authorized_policy_sha256
        _need(
            authorized_by is not None and a_in is not None and a_pol is not None,
            "Incomplete auth",
            "RESOLUTION_AUTHORIZATION_REQUIRED",
        )
        assert authorized_by is not None and a_in is not None and a_pol is not None
        _need(
            bool(_HASH_PATTERN.fullmatch(a_in) and _HASH_PATTERN.fullmatch(a_pol)),
            "Invalid auth",
            "RESOLUTION_AUTHORIZATION_REQUIRED",
        )
        pl.update(
            {
                "manual_authorization": True,
                "authorized_by": _nonempty(authorized_by, "RESOLUTION_AUTHORIZATION_REQUIRED"),
                "authorized_classification_input_sha256": a_in,
                "authorized_policy_sha256": a_pol,
            }
        )
    return MappingProxyType(pl)


def _classification(root: Path, tid: str) -> dict[str, Any]:
    val = storage.read_task_dict(
        root,
        tid,
        "classification.json",
        contract_name="classification",
        code="ESCALATION_CLASSIFICATION_INVALID",
    )
    _need(
        val.get("effective_route") in routing.ROUTE_ORDER,
        "Invalid cls",
        "ESCALATION_CLASSIFICATION_INVALID",
    )
    return val


def escalate_task(
    repository_root: Path,
    task_id: str,
    *,
    target_route: Route,
    reason_code: str,
    impact: str,
    next_step: str,
    actor: str,
    existing_work_disposition: str = "preserve_and_reassess",
) -> task_service.TransitionResult:
    """Persist one structured escalation without changing Policy classifications."""
    root, tid = repository_root, task_id
    _need(bool(actor.strip()), "Escalation actor is required", "ESCALATION_ACTOR_REQUIRED")
    rec = task_service.load_task_record(root, tid)
    cls = _classification(root, tid)
    prep = prepare_escalation(
        current_route=cls["effective_route"],
        target_route=target_route,
        reason_code=reason_code,
        impact=impact,
        next_step=next_step,
        existing_work_disposition=existing_work_disposition,
    )
    entries = cls.get("classifications")
    keys = ("decision_unit_id", "route", "verification_level", "rule_id")
    summary = (
        [{k: e.get(k) for k in keys} for e in entries if isinstance(e, Mapping)]
        if isinstance(entries, list)
        else []
    )
    payload = {
        **prep.payload,
        "required_conditions": [reason_code],
        "previous_classification_input_sha256": cls.get("classification_input_sha256"),
        "previous_policy_sha256": cls.get("policy_sha256"),
        "previous_spec_sha256": rec.task.get("frozen_spec_sha256"),
        "subject_commit": rec.task.get("subject_commit"),
        "classification_summary": summary,
    }
    st, last = rec.task.get("current_state"), rec.events[-1]
    same = (
        st == prep.target_state
        and last.get("event_type") in _ESCALATION_EVENTS
        and last.get("actor") == actor.strip()
        and last.get("payload") == payload
    )
    if same:
        return task_service.TransitionResult(task=rec.task, event=dict(last))
    _need(st in _ESCALATE_STATES, "Task cannot escalate from state", "ESCALATION_STATE_INVALID")
    ver, blk = st == "VERIFYING", prep.target_state == "BLOCKED"
    ev_type = ("verification_" if ver else "task_") + ("blocked" if blk else "escalated")
    pre = {"blocking_condition_recorded"} if blk else {"escalation_recorded"}
    return task_service.transition_task_record(
        root,
        tid,
        target_state=prep.target_state,
        event_type=ev_type,
        actor=actor,
        payload=payload,
        satisfied_preconditions=pre,
    )


def record_resolution(
    repository_root: Path,
    task_id: str,
    *,
    condition: str,
    evidence_refs: Sequence[str],
    actor: str,
    reason: str,
    authorize_downgrade: bool = False,
) -> task_service.TransitionResult:
    """Record one evidence-backed resolution condition for later reclassification."""
    root, tid = repository_root, task_id
    _need(bool(actor.strip()), "Resolution actor is required", "RESOLUTION_ACTOR_REQUIRED")
    rec = task_service.load_task_record(root, tid)
    _need(
        rec.task.get("current_state") in {"BLOCKED", "ESCALATED"},
        "Not awaiting resolution",
        "RESOLUTION_STATE_INVALID",
    )
    cls = _classification(root, tid)
    ev_types = _ESCALATION_EVENTS | {"classification_blocked"}
    esc = next((e for e in reversed(rec.events) if e.get("event_type") in ev_types), None)
    _need(esc is not None, "No escalation to resolve", "RESOLUTION_ESCALATION_MISSING")
    assert esc is not None
    esc_pl = esc.get("payload")
    _need(
        isinstance(esc_pl, Mapping), "Invalid escalation payload", "RESOLUTION_ESCALATION_INVALID"
    )
    assert isinstance(esc_pl, Mapping)
    req = esc_pl.get("required_conditions")
    _need(
        not (isinstance(req, list) and req and condition not in req),
        "Unexpected condition",
        "RESOLUTION_CONDITION_INVALID",
    )
    refs = sorted({_nonempty(r, "RESOLUTION_EVIDENCE_REQUIRED") for r in evidence_refs})
    evidence: list[dict[str, str]] = []
    for ref in refs:
        try:
            content = storage.resolve_task_path(root, tid, ref).read_bytes()
        except OSError as error:
            raise errors.ContractError(
                "Unreadable evidence", code="RESOLUTION_EVIDENCE_INVALID"
            ) from error
        evidence.append(
            {"ref": ref.replace("\\", "/"), "sha256": hashlib.sha256(content).hexdigest()}
        )
    bundle = policy.load_policy_bundle(root)
    ant_in = decision_units.classification_input_digest(
        rec.task, decision_units.parse_decision_units(rec.task)
    )
    pin, ppol = (
        esc_pl.get("previous_classification_input_sha256"),
        esc_pl.get("previous_policy_sha256"),
    )
    payload = dict(
        prepare_resolution(
            reason=reason,
            evidence_refs=refs,
            previous_classification_input_sha256=str(
                pin if isinstance(pin, str) else cls.get("classification_input_sha256")
            ),
            previous_policy_sha256=str(ppol if isinstance(ppol, str) else cls.get("policy_sha256")),
            manual_authorization=authorize_downgrade,
            authorized_by=actor if authorize_downgrade else None,
            authorized_classification_input_sha256=ant_in if authorize_downgrade else None,
            authorized_policy_sha256=bundle.sha256 if authorize_downgrade else None,
        )
    )
    payload.update(
        {
            "condition": _nonempty(condition, "RESOLUTION_CONDITION_REQUIRED"),
            "evidence": evidence,
            "required_conditions": list(req) if isinstance(req, list) else [condition],
            "escalation_event_sequence": esc.get("sequence"),
            "previous_spec_sha256": esc_pl.get("previous_spec_sha256"),
            "subject_commit": esc_pl.get("subject_commit"),
        }
    )
    last = rec.events[-1]
    if last.get("event_type") == "resolution_recorded" and last.get("payload") == payload:
        return task_service.TransitionResult(task=rec.task, event=dict(last))
    return task_service.record_task_event(
        root, tid, event_type="resolution_recorded", actor=actor, payload=payload
    )
