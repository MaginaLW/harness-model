"""Classification orchestration: facts in, durable routing evidence out."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from aiflow import (
    contracts,
    decision_units,
    errors,
    git_context,
    policy,
    routing,
    scope,
    state,
    storage,
)
from aiflow.task_service import TaskRecord, read_task_record_strict, transition_task_record
from aiflow.verification_level import verification_for_task

VERIFICATION_LEVEL_ORDER = ("V0", "V1", "V2")
atomic_write_json = storage.atomic_write_json


def _need(
    cond: bool, msg: str, code: str, cls: type[errors.AiflowError] = errors.ContractError
) -> None:
    if not cond:
        raise cls(msg, code=code)


def _doc_identity(doc: Mapping[str, object]) -> tuple[object, object, object, object]:
    return (
        doc.get("classification_input_sha256"),
        doc.get("policy_sha256"),
        doc.get("base_commit"),
        doc.get("subject_commit"),
    )


def _scope_allowed(impact: object, allowed: object) -> bool:
    if (
        not isinstance(impact, list)
        or not isinstance(allowed, list)
        or not all(isinstance(i, str) for i in impact + allowed)
    ):
        return False
    try:
        pats = [scope.normalize_repository_path(i) for i in allowed]
        return all(
            any(scope.matches_scope(scope.normalize_repository_path(p), pat) for pat in pats)
            for p in impact
        )
    except errors.ContractError:
        return False


def _require_baseline(root: Path, task: Mapping[str, object], *, recovery: bool = False) -> None:
    ctx = git_context.collect_git_context(root)
    base, subj = task.get("base_commit"), task.get("subject_commit")
    ok = (
        ctx.repository_id == task.get("repository_id")
        and ctx.branch == task.get("branch")
        and ctx.head == subj
        and isinstance(base, str)
        and isinstance(subj, str)
        and git_context.commits_are_ancestral(
            root, base_commit=base, subject_commit=subj, head_commit=ctx.head
        )
        and (recovery or ctx.head == base)
    )
    _need(ok, "Classification Git baseline does not match", "CLASSIFICATION_GIT_MISMATCH")


def _target(
    route: str, blocked: bool, entries: Sequence[Mapping[str, object]]
) -> tuple[str, str, set[str]]:
    if blocked or route == "BLOCK":
        return "BLOCKED", "classification_blocked", {"blocking_condition_recorded"}
    if any(routing.entry_requires_ask(e) for e in entries):
        return "WAITING_FOR_ASK", "ask_required", {"classification_route_selected"}
    if route == "REVIEW":
        return "WAITING_FOR_SPEC_REVIEW", "spec_review_required", {"classification_route_selected"}
    return "READY_TO_IMPLEMENT", "implementation_ready", {"classification_route_selected"}


def _require_explicit_risk_facts(units: Sequence[Mapping[str, object]]) -> None:
    """Require the two risk inputs before creating new classification evidence."""
    missing = [
        (u["decision_unit_id"] if isinstance(u.get("decision_unit_id"), str) else "<unknown>", flds)
        for u in units
        if (flds := tuple(f for f in ("impact_categories", "controlled_actions") if f not in u))
    ]
    if missing:
        summary = "; ".join(f"{uid}: {', '.join(flds)}" for uid, flds in missing)
        raise errors.ContractError(
            f"Classification requires explicit risk inputs ({summary})",
            code="CLASSIFICATION_RISK_INPUTS_REQUIRED",
        )


def _resolution_evidence_current(root: Path, tid: str, payload: Mapping[str, object]) -> bool:
    """Validate structured resolution evidence when present; retain legacy refs compatibility."""
    ev = payload.get("evidence")
    if ev is None:
        return True
    if not isinstance(ev, list) or not ev:
        return False
    for item in ev:
        if not isinstance(item, Mapping):
            return False
        ref, digest = item.get("ref"), item.get("sha256")
        if not isinstance(ref, str) or not isinstance(digest, str):
            return False
        try:
            raw = storage.resolve_task_path(root, tid, ref).read_bytes()
        except (OSError, errors.AiflowError):
            return False
        if hashlib.sha256(raw).hexdigest() != digest:
            return False
    return True


def _resume_classification(
    repository_root: Path, task_id: str, marker: Mapping[str, object]
) -> dict[str, Any]:
    """Resume a version-checked BLOCK/ESCALATED classification transaction."""
    root, tid, st_err = repository_root, task_id, errors.StateTransitionError
    cls = marker.get("classification")
    _need(
        isinstance(cls, dict),
        "Invalid cls recovery marker",
        "CLASSIFICATION_RECOVERY_INVALID",
        st_err,
    )
    assert isinstance(cls, dict)
    contracts.require_valid_contract("classification", cls)
    rec = read_task_record_strict(root, tid)
    _require_baseline(
        root, rec.task, recovery=marker.get("source_state") in {"BLOCKED", "ESCALATED"}
    )
    r_seq, r_pl = marker.get("resolution_event_sequence"), marker.get("resolution_payload")
    res_ok = (
        isinstance(r_seq, int)
        and 1 <= r_seq <= len(rec.events)
        and rec.events[r_seq - 1].get("event_type") == "resolution_recorded"
        and rec.events[r_seq - 1].get("payload") == r_pl
        and isinstance(r_pl, Mapping)
        and r_pl.get("previous_classification_input_sha256")
        == marker.get("previous_classification_input_sha256")
        and r_pl.get("previous_policy_sha256") == marker.get("previous_policy_sha256")
        and _resolution_evidence_current(root, tid, r_pl)
    )
    _need(res_ok, "Recovery resolution is stale", "CLASSIFICATION_RESOLUTION_REQUIRED", st_err)
    units = decision_units.parse_decision_units(rec.task)
    _require_explicit_risk_facts(units)
    bundle = policy.load_policy_bundle(root)
    ident = (
        decision_units.classification_input_digest(rec.task, units),
        bundle.sha256,
        rec.task.get("base_commit"),
        rec.task.get("subject_commit"),
    )
    _need(
        ident == _doc_identity(cls),
        "Classification recovery identity changed",
        "CLASSIFICATION_RECOVERY_IDENTITY_MISMATCH",
        st_err,
    )
    target = marker.get("target_state")
    if (
        rec.task.get("current_state") == target
        and rec.events
        and rec.events[-1].get("event_type") == marker.get("target_event_type")
    ):
        storage.resolve_task_path(root, tid, "classification_pending.json").unlink(missing_ok=True)
        return dict(cls)
    atomic_write_json(storage.resolve_task_path(root, tid, "classification.json"), cls)
    actor, ev = marker.get("actor"), marker.get("evidence")
    _need(
        isinstance(actor, str) and isinstance(ev, Mapping),
        "Invalid cls recovery marker",
        "CLASSIFICATION_RECOVERY_INVALID",
        st_err,
    )
    assert isinstance(actor, str) and isinstance(ev, Mapping)
    if rec.task.get("current_state") == marker.get("source_state"):
        transition_task_record(
            root,
            tid,
            target_state="CLASSIFIED",
            event_type=str(marker.get("resolution_event_type")),
            actor=actor,
            payload={**ev, "resolution_event_sequence": r_seq},
            satisfied_preconditions={"resolution_recorded"},
        )
        rec = read_task_record_strict(root, tid)
    if rec.task.get("current_state") == "CLASSIFIED":
        pre, pl = marker.get("target_preconditions"), marker.get("target_payload")
        _need(
            isinstance(pre, list) and isinstance(pl, Mapping),
            "Invalid cls recovery marker",
            "CLASSIFICATION_RECOVERY_INVALID",
            st_err,
        )
        assert isinstance(pre, list) and isinstance(pl, Mapping)
        transition_task_record(
            root,
            tid,
            target_state=str(target),
            event_type=str(marker.get("target_event_type")),
            actor=actor,
            payload=pl,
            satisfied_preconditions=set(pre),
        )
        rec = read_task_record_strict(root, tid)
    _need(
        rec.task.get("current_state") == target,
        "Recovery state mismatch",
        "CLASSIFICATION_RECOVERY_INVALID",
        st_err,
    )
    try:
        storage.resolve_task_path(root, tid, "classification_pending.json").unlink()
    except OSError as error:
        raise st_err(
            "Classification recovery marker remains", code="CLASSIFICATION_RECOVERY_INVALID"
        ) from error
    return dict(cls)


def _resolution_allowed(
    record: TaskRecord,
    *,
    repository_root: Path,
    task_id: str,
    authorization_required: bool,
    previous: Mapping[str, object] | None,
    input_sha256: str,
    policy_sha256: str,
    effective_route: str,
) -> bool:
    if record.task.get("current_state") not in {"BLOCKED", "ESCALATED"}:
        return True
    if not record.events or record.events[-1].get("event_type") != "resolution_recorded":
        return False
    pl = record.events[-1].get("payload")
    if (
        not isinstance(pl, Mapping)
        or not isinstance(pl.get("reason"), str)
        or not pl["reason"].strip()
    ):
        return False
    refs = pl.get("evidence_refs")
    if not isinstance(refs, list) or not refs or not all(isinstance(i, str) and i for i in refs):
        return False
    if (
        previous is None
        or pl.get("previous_classification_input_sha256")
        != previous.get("classification_input_sha256")
        or pl.get("previous_policy_sha256") != previous.get("policy_sha256")
    ):
        return False
    res_events, esc_event = [], None
    for ev in reversed(record.events):
        if ev.get("event_type") == "resolution_recorded":
            res_events.append(ev)
        else:
            esc_event = ev
            break
    esc_pl = esc_event.get("payload") if esc_event else None
    if isinstance(esc_pl, Mapping):
        req_route = esc_pl.get("new_route")
        if (
            isinstance(req_route, str)
            and req_route in routing.ROUTE_ORDER
            and routing.ROUTE_ORDER.index(effective_route) < routing.ROUTE_ORDER.index(req_route)
        ):
            authorization_required = True
        required = esc_pl.get("required_conditions")
        if isinstance(required, list) and required:
            resolved = {
                ip.get("condition")
                for ev in res_events
                if isinstance((ip := ev.get("payload")), Mapping)
                and ip.get("previous_classification_input_sha256")
                == previous.get("classification_input_sha256")
                and ip.get("previous_policy_sha256") == previous.get("policy_sha256")
            }
            if not set(required).issubset(resolved):
                return False
    if not _resolution_evidence_current(repository_root, task_id, pl):
        return False
    return not (
        authorization_required
        and (
            pl.get("manual_authorization") is not True
            or not isinstance(pl.get("authorized_by"), str)
            or not pl["authorized_by"].strip()
            or pl.get("authorized_classification_input_sha256") != input_sha256
            or pl.get("authorized_policy_sha256") != policy_sha256
        )
    )


def _rank_cmp(new: object, old: object, order: tuple[str, ...]) -> int:
    if isinstance(new, str) and isinstance(old, str) and new in order and old in order:
        return (order.index(new) > order.index(old)) - (order.index(new) < order.index(old))
    return 0


def _classify_transition(
    previous: Mapping[str, object] | None,
    entries: list[dict[str, object]],
    *,
    route: str,
    level: str,
) -> tuple[bool, str]:
    if previous is None:
        return False, "unchanged"
    old_entries = previous.get("classifications")
    if not isinstance(old_entries, list):
        return True, "downgraded"
    old_by_id = {i.get("decision_unit_id"): i for i in old_entries if isinstance(i, Mapping)}
    if any(uid not in {e["decision_unit_id"] for e in entries} for uid in old_by_id):
        return True, "downgraded"
    old_route, old_level = (
        previous.get("effective_route"),
        previous.get("effective_verification_level"),
    )
    old_raw = {i.get("route") for i in old_entries if isinstance(i, Mapping)}
    top_cmp, lvl_cmp = (
        _rank_cmp(route, old_route, routing.ROUTE_ORDER),
        _rank_cmp(level, old_level, VERIFICATION_LEVEL_ORDER),
    )
    # A verification-only BLOCK preserves the raw route as the comparison subject.
    if (top_cmp < 0 and not (old_route == "BLOCK" and "BLOCK" not in old_raw)) or lvl_cmp < 0:
        return True, "downgraded"
    upgraded = top_cmp > 0 or lvl_cmp > 0
    for e in entries:
        old = old_by_id.get(e["decision_unit_id"])
        if not isinstance(old, Mapping):
            continue
        rc = _rank_cmp(e["route"], old.get("route"), routing.ROUTE_ORDER)
        lc = _rank_cmp(
            e["verification_level"], old.get("verification_level"), VERIFICATION_LEVEL_ORDER
        )
        if (
            (routing.entry_requires_ask(old) and not routing.entry_requires_ask(e) and rc <= 0)
            or rc < 0
            or lc < 0
        ):
            return True, "downgraded"
        upgraded = upgraded or rc > 0 or lc > 0
    return False, "upgraded" if upgraded else "unchanged"


def _stable_input(task: Mapping[str, object], units: tuple[dict[str, Any], ...]) -> str:
    return decision_units.classification_input_digest(task, units)


def _is_downgrade(
    previous: Mapping[str, object] | None,
    entries: list[dict[str, object]],
    *,
    effective_route: str,
    effective_level: str,
) -> bool:
    return _classify_transition(previous, entries, route=effective_route, level=effective_level)[0]


def _change_reason(
    previous: Mapping[str, object] | None,
    entries: list[dict[str, object]],
    *,
    route: str,
    level: str,
) -> str:
    return _classify_transition(previous, entries, route=route, level=level)[1]


def classify_task(repository_root: Path, task_id: str, *, actor: str) -> dict[str, Any]:
    """Strictly classify a task, writing evidence before any state transition."""
    root, tid, st_err = repository_root, task_id, errors.StateTransitionError
    _need(bool(actor.strip()), "Classification actor is required", "CLASSIFICATION_ACTOR_INVALID")
    pend_path = storage.resolve_task_path(root, tid, "classification_pending.json")
    if pend_path.is_file():
        pend = storage.read_task_json(root, tid, "classification_pending.json")
        _need(
            isinstance(pend, Mapping),
            "Invalid cls recovery marker",
            "CLASSIFICATION_RECOVERY_INVALID",
            st_err,
        )
        assert isinstance(pend, Mapping)
        return _resume_classification(root, tid, pend)
    rec = read_task_record_strict(root, tid)
    st = rec.task.get("current_state")
    _require_baseline(root, rec.task, recovery=st in {"BLOCKED", "ESCALATED"})
    units = decision_units.parse_decision_units(rec.task)
    scope_ok = _scope_allowed(
        [p for u in units for p in u["impact_scope"]], rec.task.get("allowed_scope")
    )
    _need(scope_ok, "Unit impact exceeds allowed scope", "CLASSIFICATION_SCOPE_EXCEEDED")
    bundle = policy.load_policy_bundle(root)
    stable_hash = decision_units.classification_input_digest(rec.task, units)
    cls_path = storage.resolve_task_path(root, tid, "classification.json")
    prev_raw = (
        storage.read_task_json(root, tid, "classification.json", contract_name="classification")
        if cls_path.is_file()
        else None
    )
    previous = prev_raw if isinstance(prev_raw, Mapping) else None
    ident = (
        stable_hash,
        bundle.sha256,
        rec.task.get("base_commit"),
        rec.task.get("subject_commit"),
    )
    replay_ok = (
        previous is not None
        and ident == _doc_identity(previous)
        and st in {"BLOCKED", "WAITING_FOR_ASK", "WAITING_FOR_SPEC_REVIEW", "READY_TO_IMPLEMENT"}
        and not (
            st == "BLOCKED"
            and (not rec.events or rec.events[-1].get("event_type") != "classification_blocked")
        )
    )
    if replay_ok:
        assert previous is not None
        return dict(previous)
    _require_explicit_risk_facts(units)
    _need(
        st != "CLASSIFIED" or (previous is not None and ident == _doc_identity(previous)),
        "Identity mismatch",
        "CLASSIFICATION_RECOVERY_IDENTITY_MISMATCH",
        st_err,
    )
    _need(
        st in {"NEW", "BLOCKED", "ESCALATED", "CLASSIFIED"},
        "Invalid state",
        "CLASSIFICATION_STATE_INVALID",
        st_err,
    )
    t_units = {**rec.task, "decision_units": list(units)}
    routes, ver = routing.route_task(t_units, bundle), verification_for_task(t_units, bundle)
    blocked = bool(ver.blocking_reasons)
    route, at = "BLOCK" if blocked else routes.effective_route, state.utc_timestamp()
    v_map = {i.decision_unit_id: i for i in ver.unit_decisions}
    entries: list[dict[str, object]] = [
        {
            "decision_unit_id": r.decision_unit_id,
            "route": r.effective_route,
            "verification_level": v.level,
            "rule_id": r.matched_rule_ids[0],
            "explanation": r.explanations[0],
            "matched_rules": [h.to_dict() for h in r.matched_rules],
            "explanations": list(r.explanations),
            "verification_rule_ids": list(v.rule_ids),
            "verification_explanations": list(v.explanations),
            "verification_blocking_reasons": list(v.blocking_reasons),
            "policy_version": bundle.policy_version,
            "policy_sha256": bundle.sha256,
            "classified_at": at,
        }
        for r in routes.unit_decisions
        for v in (v_map[r.decision_unit_id],)
    ]
    downgrade, reason = _classify_transition(previous, entries, route=route, level=ver.level)
    res_ok = _resolution_allowed(
        rec,
        repository_root=root,
        task_id=tid,
        authorization_required=downgrade,
        previous=previous,
        input_sha256=stable_hash,
        policy_sha256=bundle.sha256,
        effective_route=route,
    )
    _need(
        res_ok,
        "Reclassification requires a complete authorized resolution record",
        "CLASSIFICATION_RESOLUTION_REQUIRED",
        st_err,
    )
    cls_doc: dict[str, Any] = {
        "schema_version": "2.0" if ver.level == "V2" else "1.0",
        "task_id": tid,
        "classification_input_sha256": stable_hash,
        "policy_version": bundle.policy_version,
        "policy_sha256": bundle.sha256,
        "base_commit": rec.task["base_commit"],
        "subject_commit": rec.task["subject_commit"],
        "classified_at": at,
        "effective_route": route,
        "effective_verification_level": ver.level,
        "change_reason": reason,
        "classifications": entries,
    }
    contracts.require_valid_contract("classification", cls_doc)
    ev_pl = {
        "classification_input_sha256": stable_hash,
        "policy_sha256": bundle.sha256,
        "effective_route": route,
        "effective_verification_level": ver.level,
        "change_reason": reason,
    }
    tgt_state, ev_type, preconds = _target(route, blocked, entries)
    prev_in = previous.get("classification_input_sha256") if previous else None
    tgt_pl = {
        **ev_pl,
        "blocking_reasons": list(ver.blocking_reasons),
        "previous_classification_input_sha256": prev_in,
        "downgrade": downgrade,
    }
    if st in {"BLOCKED", "ESCALATED"}:
        marker = {
            "schema_version": "1.0",
            "task_id": tid,
            "source_state": st,
            "actor": actor.strip(),
            "classification": cls_doc,
            "evidence": ev_pl,
            "resolution_event_type": "block_resolved" if st == "BLOCKED" else "escalation_resolved",
            "resolution_event_sequence": rec.events[-1]["sequence"],
            "resolution_payload": rec.events[-1].get("payload"),
            "previous_classification_input_sha256": prev_in,
            "previous_policy_sha256": previous.get("policy_sha256") if previous else None,
            "target_state": tgt_state,
            "target_event_type": ev_type,
            "target_preconditions": sorted(preconds),
            "target_payload": tgt_pl,
        }
        atomic_write_json(pend_path, marker)
        return _resume_classification(root, tid, marker)
    atomic_write_json(cls_path, cls_doc)
    if st == "NEW":
        transition_task_record(
            root,
            tid,
            target_state="CLASSIFIED",
            event_type="classification_recorded",
            actor=actor,
            payload=ev_pl,
            satisfied_preconditions={"classification_available"},
        )
    transition_task_record(
        root,
        tid,
        target_state=tgt_state,
        event_type=ev_type,
        actor=actor,
        payload=tgt_pl,
        satisfied_preconditions=preconds,
    )
    return cls_doc
