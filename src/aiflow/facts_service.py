"""Explicit risk declarations for one unclassified draft decision unit."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from aiflow import contracts, decision_units, errors, git_context, state, storage, task_service


def _need(
    cond: bool, msg: str, code: str, cls: type[errors.AiflowError] = errors.ContractError
) -> None:
    if not cond:
        raise cls(msg, code=code)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    res: dict[str, Any] = {}
    for k, v in pairs:
        if k in res:
            raise ValueError("duplicate JSON key")
        res[k] = v
    return res


def _finite_float(value: str) -> float:
    res = float(value)
    if not math.isfinite(res):
        raise ValueError("non-finite JSON number")
    return res


def _reject_constant(_value: str) -> None:
    raise ValueError("non-finite JSON constant")


def _read_input(path: Path) -> dict[str, Any]:
    try:
        val = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
        # JSON escapes can decode to isolated surrogates that UTF-8 event logs cannot store.
        json.dumps(val, ensure_ascii=False).encode("utf-8")
    except (OSError, UnicodeError, ValueError, RecursionError) as error:
        raise errors.ContractError(
            "Could not read risk facts as strict UTF-8 JSON", code="FACTS_INPUT_INVALID"
        ) from error
    _need(
        isinstance(val, dict) and bool(val),
        "Risk facts must be a nonempty JSON object",
        "FACTS_INPUT_INVALID",
    )
    assert isinstance(val, dict)
    return val


def _require_draft(root: Path, task_id: str, task: Mapping[str, object]) -> None:
    draft_ok = (
        task.get("task_id") == task_id
        and task.get("current_state") == "NEW"
        and "frozen_spec_sha256" not in task
        and "spec_frozen_at" not in task
        and not any(
            storage.resolve_task_path(root, task_id, n).exists()
            for n in ("classification.json", "classification_pending.json")
        )
    )
    _need(
        draft_ok,
        "Risk facts require a NEW, unfrozen and unclassified draft",
        "FACTS_DRAFT_REQUIRED",
    )
    ctx = git_context.collect_git_context(root)
    git_ok = (
        ctx.repository_id == task.get("repository_id")
        and ctx.branch == task.get("branch")
        and ctx.head == task.get("base_commit")
        and ctx.head == task.get("subject_commit")
    )
    _need(git_ok, "Risk facts Git baseline does not match", "FACTS_GIT_MISMATCH")


def record_risk_facts(
    repository_root: Path,
    task_id: str,
    *,
    decision_unit_id: str,
    input_path: Path,
    actor: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Preview, record, or precisely finish one explicit draft-facts update."""
    norm_actor, root, tid = actor.strip(), repository_root, task_id
    _need(bool(norm_actor), "Risk facts actor is required", "FACTS_ACTOR_INVALID")
    facts = _read_input(input_path)
    record = task_service._read_task_record(root, tid)
    _require_draft(root, tid, record.task)
    updated, before, after = decision_units.apply_risk_facts(record.task, decision_unit_id, facts)
    changed = before != after
    staged_path = storage.resolve_task_path(root, tid, "task.yaml.next")
    recovered = staged_path.exists()
    if recovered:
        _need(
            not dry_run,
            "Preview cannot recover a pending task replacement",
            "FACTS_RECOVERY_REQUIRED",
            errors.StateTransitionError,
        )
        staged = storage.read_task_yaml(root, tid, "task.yaml.next", contract_name="task")
        ev = record.events[-1]
        pl = {"decision_unit_id": decision_unit_id, "before": before, "after": after}
        updated["updated_at"] = ev["occurred_at"]
        rec_ok = (
            changed
            and ev.get("event_type") == "risk_facts_recorded"
            and ev.get("actor") == norm_actor
            and ev.get("from_state") == "NEW"
            and ev.get("to_state") == "NEW"
            and ev.get("payload") == pl
            and staged == updated
        )
        _need(
            rec_ok,
            "Pending replacement does not match this exact facts update",
            "FACTS_RECOVERY_MISMATCH",
            errors.StateTransitionError,
        )
        contracts.require_valid_contract("task", updated)
        task_service._require_materialized_risk_facts(
            task_service.TaskRecord(task=record.task, events=record.events[:-1])
        )
        task_service._require_materialized_risk_facts(
            task_service.TaskRecord(task=updated, events=record.events)
        )
        cur = task_service._read_task_record(root, tid)
        _require_draft(root, tid, cur.task)
        cur_ok = (
            cur == record
            and storage.read_task_yaml(root, tid, "task.yaml.next", contract_name="task") == staged
        )
        _need(
            cur_ok,
            "Task changed during facts recovery",
            "FACTS_TASK_CHANGED",
            errors.StateTransitionError,
        )
        try:
            task_service._replace_materialized_task(
                staged_path, storage.resolve_task_path(root, tid, "task.yaml")
            )
        except OSError as error:
            raise errors.StorageError(
                "Could not finish the pending risk facts replacement",
                code="STATE_MATERIALIZATION_FAILED",
            ) from error
    else:
        task_service._require_materialized_risk_facts(record)
        if changed and not dry_run:
            cur = task_service.read_task_record_strict(root, tid)
            _require_draft(root, tid, cur.task)
            _need(
                cur == record,
                "Task changed during facts apply",
                "FACTS_TASK_CHANGED",
                errors.StateTransitionError,
            )
            ev = state.create_record_event(
                record.task,
                event_type="risk_facts_recorded",
                actor=norm_actor,
                payload={"decision_unit_id": decision_unit_id, "before": before, "after": after},
                sequence=len(record.events) + 1,
            )
            updated["updated_at"] = ev["occurred_at"]
            contracts.require_valid_contract("task", updated)
            task_service.persist_event_and_task(
                storage.resolve_task_path(root, tid),
                updated,
                ev,
                preserve_staged_on_append_failure=True,
            )
    return {
        "task_id": tid,
        "decision_unit_id": decision_unit_id,
        "dry_run": dry_run,
        "changed": changed,
        "applied": changed and not dry_run,
        "recovered": recovered,
        "before": before,
        "after": after,
    }
