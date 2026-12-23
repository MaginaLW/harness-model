"""Pure ASK answer validation and deterministic decision-document preparation."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from aiflow import (
    contracts,
    decision_units,
    errors,
    policy,
    routing,
    specification,
    state,
    storage,
    task_limits,
    task_service,
)
from aiflow.task_service import TransitionResult
from aiflow.task_service import persist_event_and_task as _persist_event_and_task

FROZEN_DECISIONS_HEADING = "已冻结决策"
ANSWER_MARKER = "answer_pending.json"


@dataclass(frozen=True)
class AskAnswerPreparation:
    """Validated, durable content that a CLI can persist atomically."""

    event_payload: Mapping[str, object]
    decisions_markdown: str
    frozen_specification: str
    specification: specification.SpecificationAssessment
    target_state: str


def _need(
    cond: bool, msg: str, code: str, cls: type[errors.AiflowError] = errors.ContractError
) -> None:
    if not cond:
        raise cls(msg, code=code)


def validate_ask_options(
    options_document: Mapping[str, object], *, task_id: str
) -> dict[str, object]:
    """Validate the machine contract plus ASK's stable cross-field constraints."""
    val = copy.deepcopy(dict(options_document))
    raw = val.get("options")
    if isinstance(raw, list) and all(isinstance(i, Mapping) for i in raw):
        ids = [i.get("option_id") for i in raw]
        _need(
            not all(isinstance(x, str) for x in ids) or len(ids) == len(set(ids)),
            "Duplicate option IDs",
            "ASK_OPTION_IDS_DUPLICATE",
        )
        _need(
            sum(1 for i in raw if i.get("recommended") is True) <= 1,
            "Multiple recommended",
            "ASK_RECOMMENDATION_MULTIPLE",
        )
    try:
        contracts.require_valid_contract("ask-options", val)
    except errors.ContractError as error:
        raise errors.ContractError("ASK options are invalid", code="ASK_OPTIONS_INVALID") from error
    _need(val["task_id"] == task_id, "ASK options task mismatch", "ASK_TASK_MISMATCH")
    assert isinstance(val["options"], list)
    return val


def target_state_after_answer(classification: Mapping[str, object]) -> str:
    """Keep mixed ASK/REVIEW tasks behind the specification-review gate."""
    entries = classification.get("classifications")
    _need(isinstance(entries, list), "Invalid classification for ASK", "ASK_CLASSIFICATION_INVALID")
    assert isinstance(entries, list)
    units = [e for e in entries if isinstance(e, Mapping)]
    _need(any(routing.entry_requires_ask(e) for e in units), "No ASK decision", "ASK_ROUTE_MISSING")
    routes = {e.get("route") for e in units if isinstance(e.get("route"), str)}
    return "WAITING_FOR_SPEC_REVIEW" if "REVIEW" in routes else "READY_TO_IMPLEMENT"


def _req_ne(value: str, msg: str, code: str) -> str:
    norm = value.strip()
    _need(bool(norm), msg, code)
    return norm


def render_decisions_markdown(
    *,
    decision_unit_id: str,
    selected_option: Mapping[str, object],
    actor: str,
    reason: str,
    answered_at: str,
) -> str:
    """Render a stable, concise human summary without inferring semantic exclusivity."""
    return (
        f"# Frozen Decisions\n\n## {decision_unit_id}\n\n"
        f"- Selected option: `{selected_option['option_id']}`\n"
        f"- Actor: {actor}\n- Answered at: {answered_at}\n- Reason: {reason}\n"
    )


def render_frozen_decision_section(
    *,
    decision_unit_id: str,
    selected_option: Mapping[str, object],
    actor: str,
    reason: str,
    answered_at: str,
) -> str:
    """Render the deterministic specification section for the selected option."""
    return (
        f"## {FROZEN_DECISIONS_HEADING}\n\n### {decision_unit_id}\n\n"
        f"- 已选择：`{selected_option['option_id']}`\n"
        f"- 操作者：{actor}\n- 回答时间：{answered_at}\n- 理由：{reason}\n"
    )


def prepare_answer(
    *,
    task_state: str,
    classification: Mapping[str, object],
    specification: str,
    options_document: Mapping[str, object],
    selected_option_id: str,
    actor: str,
    reason: str,
    answered_at: str,
) -> AskAnswerPreparation:
    """Validate and prepare an ASK answer, without reading or changing task storage."""
    from aiflow import specification as spec_mod

    _need(
        task_state == "WAITING_FOR_ASK",
        "Not waiting for ASK",
        "ASK_STATE_INVALID",
        errors.StateTransitionError,
    )
    n_act = _req_ne(" ".join(actor.split()), "Actor required", "ASK_ACTOR_INVALID")
    n_rsn = _req_ne(" ".join(reason.split()), "Reason required", "ASK_REASON_REQUIRED")
    sel = _req_ne(selected_option_id, "Selection required", "ASK_SELECTION_INVALID")
    opts = validate_ask_options(options_document, task_id=str(classification.get("task_id", "")))
    entries = classification.get("classifications")
    assert isinstance(entries, list)
    ask_u = [e for e in entries if isinstance(e, Mapping) and routing.entry_requires_ask(e)]
    _need(len(ask_u) == 1, "Single ASK unit required", "ASK_DECISION_UNIT_COUNT_UNSUPPORTED")
    _need(
        ask_u[0].get("decision_unit_id") == opts.get("decision_unit_id"),
        "Unit mismatch",
        "ASK_DECISION_UNIT_MISMATCH",
    )
    target = target_state_after_answer(classification)
    items = opts["options"]
    assert isinstance(items, list)
    matches = [dict(o) for o in items if isinstance(o, Mapping) and o.get("option_id") == sel]
    _need(len(matches) == 1, "Selection not in options", "ASK_SELECTION_INVALID")
    selected, du_id = matches[0], str(opts["decision_unit_id"])
    section = render_frozen_decision_section(
        decision_unit_id=du_id,
        selected_option=selected,
        actor=n_act,
        reason=n_rsn,
        answered_at=answered_at,
    )
    heading = f"## {FROZEN_DECISIONS_HEADING}"
    start = specification.find(heading)
    if start < 0:
        frozen_spec = specification.rstrip("\n") + "\n\n" + section
    else:
        nxt = specification.find("\n## ", start + len(heading))
        frozen_spec = (
            specification[:start] + section + ("" if nxt < 0 else specification[nxt + 1 :])
        )
    assessed = spec_mod.validate_specification(frozen_spec)
    pl = MappingProxyType(
        {
            "options": opts,
            "selected_option_id": sel,
            "actor": n_act,
            "reason": n_rsn,
            "answered_at": answered_at,
            "specification_sha256": assessed.sha256,
            "options_sha256": storage.canonical_sha256(opts),
            "classification_input_sha256": classification.get("classification_input_sha256"),
            "policy_sha256": classification.get("policy_sha256"),
            "semantic_distinctness_verified": False,
        }
    )
    dec_md = render_decisions_markdown(
        decision_unit_id=du_id,
        selected_option=selected,
        actor=n_act,
        reason=n_rsn,
        answered_at=answered_at,
    )
    return AskAnswerPreparation(pl, dec_md, assessed.normalized, assessed, target)


def _complete_answer_marker(root: Path, tid: str, stop_after: str | None) -> TransitionResult:
    marker = storage.resolve_task_path(root, tid, ANSWER_MARKER)
    val = storage.read_task_json(root, tid, ANSWER_MARKER)
    _need(
        isinstance(val, dict) and val.get("task_id") == tid,
        "Invalid ASK marker",
        "ASK_RECOVERY_INVALID",
        errors.StorageError,
    )
    assert isinstance(val, dict)
    task, event, spec_t, dec = (
        val.get("task"),
        val.get("event"),
        val.get("specification"),
        val.get("decisions"),
    )
    ok = (
        isinstance(task, dict)
        and isinstance(event, dict)
        and isinstance(spec_t, str)
        and isinstance(dec, str)
    )
    _need(ok, "Incomplete ASK marker", "ASK_RECOVERY_INVALID", errors.StorageError)
    assert (
        isinstance(task, dict)
        and isinstance(event, dict)
        and isinstance(spec_t, str)
        and isinstance(dec, str)
    )
    contracts.require_valid_contract("task", task)
    contracts.require_valid_contract("event", event)
    task_limits.design_only(task, [event])
    record = task_service.load_task_record(root, tid)
    required = task_limits.freeze_limits(record.task, record.events, stop_after)
    _need(
        event["event_type"] == "ask_answered"
        and all(event["payload"].get(k) == v for k, v in required.items())
        and task["forbidden_actions"] == record.task["forbidden_actions"]
        and event["payload"].get("specification_sha256")
        == task.get("frozen_spec_sha256")
        == specification.specification_digest(spec_t),
        "ASK recovery conflicts with task limits",
        "TASK_LIMITS_INVALID",
    )
    conflict = "ASK answer recovery conflicts with task history"
    decisions_path = storage.resolve_task_path(root, tid, "decisions.md")
    if event in record.events:
        # The documents preceded the ledger commit. Only marker cleanup can remain.
        _need(
            record.task["current_state"] == task["current_state"]
            and record.task.get("frozen_spec_sha256") == task["frozen_spec_sha256"]
            and not any(
                e["sequence"] > event["sequence"]
                and e["event_type"] in {"spec_frozen", "ask_answered"}
                for e in record.events
            )
            and storage.read_spec_text(root, tid) == spec_t
            and storage.read_utf8_text(
                decisions_path, message=conflict, code="ASK_RECOVERY_CONFLICT"
            )
            == dec,
            conflict,
            "ASK_RECOVERY_CONFLICT",
        )
    else:
        _need(
            event["sequence"] == len(record.events) + 1
            and task["task_id"] == tid
            and event["from_state"] == record.task["current_state"]
            and event["to_state"] == task["current_state"],
            conflict,
            "ASK_RECOVERY_CONFLICT",
        )
        state.assert_task_matches_events(task, [*record.events, event])
        storage.atomic_write_text(storage.resolve_task_path(root, tid, "spec.md"), spec_t)
        storage.atomic_write_text(decisions_path, dec)
    res_task = task_service.complete_pending_marker_commit(
        root,
        tid,
        marker,
        task,
        event,
        record=record,
        persist_fn=_persist_event_and_task,
        conflict_msg=conflict,
        conflict_code="ASK_RECOVERY_CONFLICT",
        unlink_msg="ASK answer completed but recovery marker remains",
        unlink_code="ASK_MARKER_REMOVE_FAILED",
    )
    return TransitionResult(task=dict(res_task), event=event)


def answer_task(
    repository_root: Path,
    task_id: str,
    *,
    options_file: Path,
    selected_option_id: str,
    actor: str,
    reason: str,
    stop_after: str | None = None,
) -> TransitionResult:
    """Record one ASK answer and atomically bind its decision and frozen specification."""
    root, tid = repository_root, task_id
    marker = storage.resolve_task_path(root, tid, ANSWER_MARKER)
    if marker.is_file():
        return _complete_answer_marker(root, tid, stop_after)
    rec = task_service.load_task_record(root, tid)
    limits = task_limits.freeze_limits(rec.task, rec.events, stop_after)
    cls = storage.read_task_dict(
        root,
        tid,
        "classification.json",
        contract_name="classification",
        code="ASK_CLASSIFICATION_INVALID",
    )
    _need(cls.get("task_id") == tid, "Invalid ASK classification", "ASK_CLASSIFICATION_INVALID")
    pol = policy.load_policy_bundle(root)
    exp_in = decision_units.classification_input_digest(
        rec.task, decision_units.parse_decision_units(rec.task)
    )
    stale_ok = (
        cls.get("classification_input_sha256") == exp_in
        and cls.get("policy_sha256") == pol.sha256
        and cls.get("base_commit") == rec.task.get("base_commit")
        and cls.get("subject_commit") == rec.task.get("subject_commit")
    )
    _need(stale_ok, "ASK classification is stale", "ASK_CLASSIFICATION_STALE")
    spec_t = storage.read_spec_text(root, tid)
    opts_doc = storage.read_json_object(
        options_file,
        message="Unreadable options",
        code="ASK_OPTIONS_READ_FAILED",
        error_cls=errors.StorageError,
    )
    at = state.utc_timestamp()
    prep = prepare_answer(
        task_state=str(rec.task.get("current_state")),
        classification=cls,
        specification=spec_t,
        options_document=opts_doc,
        selected_option_id=selected_option_id,
        actor=actor,
        reason=reason,
        answered_at=at,
    )
    ev = state.create_transition_event(
        rec.task,
        target_state=prep.target_state,
        event_type="ask_answered",
        actor=str(prep.event_payload["actor"]),
        payload={**prep.event_payload, **limits},
        sequence=len(rec.events) + 1,
        satisfied_preconditions={"answer_recorded", "spec_frozen"},
        occurred_at=at,
    )
    task = {
        **rec.task,
        "current_state": prep.target_state,
        "frozen_spec_sha256": prep.specification.sha256,
        "spec_frozen_at": ev["occurred_at"],
        "updated_at": ev["occurred_at"],
    }
    contracts.require_valid_contract("task", task)
    storage.atomic_write_json(
        marker,
        {
            "schema_version": "1.0",
            "task_id": tid,
            "task": task,
            "event": ev,
            "specification": prep.frozen_specification,
            "decisions": prep.decisions_markdown,
        },
    )
    return _complete_answer_marker(root, tid, stop_after)
