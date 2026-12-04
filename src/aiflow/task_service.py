"""Application service for creating recoverable AI Flow tasks."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from aiflow import (
    contracts,
    decision_units,
    errors,
    freshness,
    git_context,
    policy,
    scope,
    specification,
    state,
    storage,
    workflow,
)
from aiflow.storage import atomic_write_text

CREATION_MARKER = "creation_failed.json"
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
ESCALATING_FAILURE_MARKERS = frozenset(
    "scope_expanded new_dependencies new_permissions unverifiable high_risk_side_effects".split()
)
FREEZE_ALLOWED_STATES = frozenset(
    {"NEW", "CLASSIFIED", "WAITING_FOR_SPEC_REVIEW", "READY_TO_IMPLEMENT"}
)
task_numbers_in_refs = git_context.task_numbers_in_refs
evaluate_verification_git_context = git_context.evaluate_verification_git_context


@dataclass(frozen=True)
class StartResult:
    """Identity and location printed after task creation or recovery."""

    task_id: str
    task_directory: Path


@dataclass(frozen=True)
class TaskRecord:
    """A validated materialized task and its replayable event history."""

    task: dict[str, Any]
    events: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class TransitionResult:
    """The new task materialization and appended transition event."""

    task: dict[str, Any]
    event: dict[str, Any]


def _need(
    cond: bool, msg: str, code: str, cls: type[errors.AiflowError] = errors.ContractError
) -> None:
    if not cond:
        raise cls(msg, code=code)


def _unique_nonempty(values: Sequence[str], *, field_name: str) -> list[str]:
    result: list[str] = []
    for raw in values:
        val = raw.strip()
        _need(bool(val), f"{field_name} entries cannot be empty", "START_INPUT_INVALID")
        if val not in result:
            result.append(val)
    return result


def _validate_start_input(
    objective: str | None, allowed_scope: Sequence[str]
) -> tuple[str, list[str]]:
    obj = (objective or "").strip()
    _need(bool(obj), "Start objective cannot be empty", "START_INPUT_INVALID")
    sc = _unique_nonempty(allowed_scope, field_name="allow")
    _need(bool(sc), "Start requires at least one allowed scope", "START_INPUT_INVALID")
    _need("**" not in sc, "Start rejects '**' scope", "START_SCOPE_UNBOUNDED")
    return obj, sc


def _load_default_forbidden_actions(root: Path) -> list[str]:
    with contracts.schema_directory_context(root / ".ai" / "schemas"):
        bundle = policy.load_policy_bundle(root)
    return [
        a
        for a in bundle.documents["permissions.yaml"]["forbidden_automatic_actions"]
        if a not in {"push", "merge"}
        or policy.evaluate_action_permission(bundle, a).required_approval != "standing_or_action"
    ]


def _complete_bundle(tid: str, task_dir: Path, bundle: dict[str, Any]) -> StartResult:
    task, event, spec, approvals = (
        bundle.get("task"),
        bundle.get("event"),
        bundle.get("spec"),
        bundle.get("approvals"),
    )
    st_err = errors.StorageError
    _need(
        isinstance(task, dict) and task.get("task_id") == tid,
        "Invalid marker task",
        "START_RECOVERY_INVALID",
        st_err,
    )
    _need(
        isinstance(event, dict) and event.get("task_id") == tid,
        "Invalid marker event",
        "START_RECOVERY_INVALID",
        st_err,
    )
    _need(
        isinstance(spec, str) and isinstance(approvals, list),
        "Incomplete marker",
        "START_RECOVERY_INVALID",
        st_err,
    )
    assert (
        isinstance(task, dict)
        and isinstance(event, dict)
        and isinstance(spec, str)
        and isinstance(approvals, list)
    )
    contracts.require_valid_contract("task", task)
    contracts.require_valid_contract("event", event)
    for app in approvals:
        contracts.require_valid_contract("approval", app)
    marker = task_dir / CREATION_MARKER
    storage.atomic_write_json(marker, bundle)
    try:
        storage.atomic_write_yaml(task_dir / "task.yaml", task)
        atomic_write_text(
            task_dir / "events.jsonl", json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"
        )
        atomic_write_text(task_dir / "spec.md", spec)
        storage.atomic_write_json(task_dir / "approvals.json", approvals)
        try:
            marker.unlink()
        except OSError as error:
            raise st_err(
                "Creation marker unlink failed", code="START_MARKER_REMOVE_FAILED"
            ) from error
    except errors.AiflowError as error:
        try:
            storage.atomic_write_json(
                marker, {**bundle, "status": "creation_failed", "failure_code": error.code}
            )
        except errors.AiflowError:
            pass
        raise st_err(
            f"Task creation failed; run 'aiflow start --recover {tid}'",
            code="START_CREATION_FAILED",
        ) from error
    return StartResult(task_id=tid, task_directory=task_dir)


def start_task(
    repository_root: Path,
    *,
    objective: str | None,
    allowed_scope: Sequence[str],
    forbidden_actions: Sequence[str],
    allow_detached: bool = False,
) -> StartResult:
    """Create a complete initial task or leave an explicit recovery marker."""
    obj, sc = _validate_start_input(objective, allowed_scope)
    ctx = git_context.collect_git_context(repository_root)
    _need(
        ctx.branch != "DETACHED" or allow_detached, "Detached HEAD rejected", "START_DETACHED_HEAD"
    )
    repo = Path(ctx.repository_path)
    defaults = _load_default_forbidden_actions(repo)
    forbidden = list(
        dict.fromkeys([*defaults, *_unique_nonempty(forbidden_actions, field_name="forbid-action")])
    )
    spec = storage.read_utf8_text(
        repo / ".ai" / "templates" / "spec.md",
        message="Cannot read spec template",
        code="STORAGE_TEMPLATE_READ_FAILED",
    )
    tid, ts = (
        storage.reserve_task_id(repo, reserved_numbers=task_numbers_in_refs(repo)),
        state.utc_timestamp(),
    )
    du = {
        "schema_version": "1.0",
        "task_id": tid,
        "decision_unit_id": "DU-001",
        "goal": obj,
        "inputs": [],
        "planned_actions": ["Implement the bounded task objective"],
        "impact_scope": sc,
        "reversibility": "reversible",
        "verification_methods": ["Define and run executable verification"],
        "external_side_effects": [],
        "permission_requirements": [],
    }
    task = {
        "schema_version": "1.0",
        "task_id": tid,
        "goal": obj,
        "repository_id": ctx.repository_id,
        "branch": ctx.branch,
        "base_commit": ctx.head,
        "subject_commit": ctx.head,
        "worktree_dirty": ctx.worktree_dirty,
        "worktree_dirty_paths": list(ctx.dirty_paths),
        "allowed_scope": sc,
        "forbidden_actions": forbidden,
        "current_state": "NEW",
        "created_at": ts,
        "updated_at": ts,
        "decision_units": [du],
    }
    ev = {
        "schema_version": "1.0",
        "task_id": tid,
        "sequence": 1,
        "from_state": "NEW",
        "to_state": "NEW",
        "event_type": "task_created",
        "actor": "aiflow",
        "occurred_at": ts,
        "payload": {"objective": obj},
    }
    bundle = {
        "schema_version": "1.0",
        "status": "creating",
        "task_id": tid,
        "task": task,
        "event": ev,
        "spec": spec,
        "approvals": [],
    }
    return _complete_bundle(tid, storage.resolve_task_path(repo, tid), bundle)


def recover_task(repository_root: Path, task_id: str) -> StartResult:
    """Complete a previously interrupted task creation from its marker."""
    ctx, tid, st_err = (
        git_context.collect_git_context(repository_root),
        task_id,
        errors.StorageError,
    )
    repo = Path(ctx.repository_path)
    try:
        raw = storage.read_task_json(repo, tid, CREATION_MARKER)
    except errors.AiflowError as error:
        raise st_err(f"Task {tid} is not recoverable", code="START_NOT_RECOVERABLE") from error
    _need(isinstance(raw, dict), f"Task {tid} is not recoverable", "START_RECOVERY_INVALID", st_err)
    assert isinstance(raw, dict)
    task = raw.get("task")
    _need(
        isinstance(task, dict) and task.get("repository_id") == ctx.repository_id,
        "Repo mismatch",
        "START_RECOVERY_REPOSITORY_MISMATCH",
        st_err,
    )
    return _complete_bundle(tid, storage.resolve_task_path(repo, tid), raw)


def _read_event_log(root: Path, tid: str) -> list[dict[str, Any]]:
    path, st_err = storage.resolve_task_path(root, tid, "events.jsonl"), errors.StorageError
    try:
        with path.open(encoding="utf-8") as stream:
            lines = stream.readlines()
    except (OSError, UnicodeError) as error:
        raise st_err("Could not read event log", code="STATE_EVENT_LOG_READ_FAILED") from error
    events: list[dict[str, Any]] = []
    for line in lines:
        try:
            val = json.loads(line)
        except json.JSONDecodeError as error:
            raise st_err(
                "Could not parse event log", code="STATE_EVENT_LOG_PARSE_FAILED"
            ) from error
        _need(isinstance(val, dict), "Event must be object", "STATE_EVENT_LOG_PARSE_FAILED", st_err)
        assert isinstance(val, dict)
        events.append(val)
    return events


def _append_event(path: Path, event: Mapping[str, object]) -> None:
    content = (json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    fd: int | None = None
    try:
        fd = os.open(path, os.O_APPEND | os.O_WRONLY | getattr(os, "O_BINARY", 0))
        if os.write(fd, content) != len(content):
            raise OSError("partial event append")
        os.fsync(fd)
    except OSError as error:
        raise errors.StorageError(
            "Could not append event", code="STATE_EVENT_APPEND_FAILED"
        ) from error
    finally:
        if fd is not None:
            os.close(fd)


def _replace_materialized_task(staged: Path, target: Path) -> None:
    os.replace(staged, target)


def _persist_event_and_task(
    task_directory: Path,
    task: Mapping[str, object],
    event: Mapping[str, object],
    *,
    preserve_staged_on_append_failure: bool = False,
) -> None:
    target, staged = task_directory / "task.yaml", task_directory / "task.yaml.next"
    storage.atomic_write_yaml(staged, task)
    try:
        _append_event(task_directory / "events.jsonl", event)
    except errors.AiflowError:
        if not preserve_staged_on_append_failure:
            staged.unlink(missing_ok=True)
        raise
    try:
        _replace_materialized_task(staged, target)
    except OSError as error:
        raise errors.StorageError(
            "Materialized replace failed", code="STATE_MATERIALIZATION_FAILED"
        ) from error


persist_event_and_task = _persist_event_and_task


def complete_pending_marker_commit(
    repository_root: Path,
    task_id: str,
    marker: Path,
    task: Mapping[str, object],
    event: Mapping[str, object],
    *,
    record: TaskRecord,
    persist_fn: Any = None,
    conflict_msg: str,
    conflict_code: str,
    unlink_msg: str,
    unlink_code: str,
) -> Mapping[str, object]:
    """Idempotently commit an event/task pair from a recovery marker and unlink it."""
    st_err = errors.StorageError
    rec_ev = next((e for e in record.events if e.get("sequence") == event.get("sequence")), None)
    if rec_ev is not None:
        same = rec_ev == event and record.task.get("current_state") == task.get("current_state")
        _need(same, conflict_msg, conflict_code, st_err)
        res_task: Mapping[str, object] = record.task
    else:
        _need(len(record.events) + 1 == event.get("sequence"), conflict_msg, conflict_code, st_err)
        (_persist_event_and_task if persist_fn is None else persist_fn)(
            storage.resolve_task_path(repository_root, task_id), task, event
        )
        res_task = task
    try:
        marker.unlink(missing_ok=True)
    except OSError as error:
        raise st_err(unlink_msg, code=unlink_code) from error
    return res_task


def resolve_hook_task_id(repository_root: Path, explicit: str | None) -> str:
    """Select the changed active task, falling back to a unique repository-wide task."""
    if explicit is not None:
        return explicit
    root = repository_root
    changed = {
        p.split("/")[2] for p in scope.changed_task_paths(root) if p.startswith(".ai/tasks/TASK-")
    }
    all_names = {d.name for d in (root / ".ai/tasks").glob("TASK-*") if d.is_dir()}
    for names in (changed, all_names - changed):
        active = [
            n
            for n in sorted(names)
            if read_task_record_strict(root, n).task["current_state"] != "MERGED"
        ]
        if len(active) == 1:
            return active[0]
        if active:
            break
    raise errors.ContractError("Exactly one active task required", code="HOOK_TASK_AMBIGUOUS")


def is_subject_sync_staged_patch(
    raw_task: Mapping[str, object], staged_task: Mapping[str, object], event: Mapping[str, object]
) -> bool:
    """Accept only the exact materialization left after a subject-sync replace interruption."""
    pl = event.get("payload")
    if event.get("event_type") != "subject_commit_synchronized" or not isinstance(pl, Mapping):
        return False
    old_s, new_s, ts = (
        pl.get("old_subject_commit"),
        pl.get("new_subject_commit"),
        event.get("occurred_at"),
    )
    if not all(isinstance(v, str) for v in (old_s, new_s, ts)):
        return False
    for f in ("base_commit", "repository_id", "branch"):
        val = pl.get(f)
        if not isinstance(val, str) or raw_task.get(f) != val or staged_task.get(f) != val:
            return False
    return raw_task.get("subject_commit") == old_s and dict(staged_task) == {
        **raw_task,
        "subject_commit": new_s,
        "updated_at": ts,
    }


_is_subject_sync_staged_patch = is_subject_sync_staged_patch


def _require_materialized_risk_facts(record: TaskRecord) -> None:
    """Refuse unapplied initial facts until strict first classification proves completion."""
    latest: dict[str, dict[str, Any]] = {}
    for ev in record.events:
        if (
            ev.get("event_type") == "classification_recorded"
            and ev.get("from_state") == "NEW"
            and ev.get("to_state") == "CLASSIFIED"
        ):
            latest.clear()
        if ev.get("event_type") != "risk_facts_recorded":
            continue
        pl = ev.get("payload")
        ok = (
            ev.get("from_state") == "NEW"
            and ev.get("to_state") == "NEW"
            and isinstance(pl, dict)
            and set(pl) == {"decision_unit_id", "before", "after"}
            and isinstance(pl.get("decision_unit_id"), str)
            and isinstance(pl.get("before"), dict)
            and isinstance(pl.get("after"), dict)
            and not (set(pl["before"]) - decision_units.RISK_FACT_FIELDS)
            and not (set(pl["after"]) - decision_units.RISK_FACT_FIELDS)
        )
        _need(ok, "Risk facts event invalid", "FACTS_EVENT_INVALID", errors.StateTransitionError)
        assert isinstance(pl, dict)
        latest[pl["decision_unit_id"]] = pl["after"]
    if latest:
        units = {u["decision_unit_id"]: u for u in decision_units.parse_decision_units(record.task)}
        ok = all(
            uid in units and decision_units.risk_facts(units[uid]) == after
            for uid, after in latest.items()
        )
        _need(
            ok,
            "Unmaterialized risk facts",
            "FACTS_MATERIALIZATION_MISMATCH",
            errors.StateTransitionError,
        )


def _read_base_record(root: Path, tid: str) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    task = storage.read_task_dict(
        root,
        tid,
        "task.yaml",
        yaml_doc=True,
        contract_name="task",
        code="STATE_TASK_INVALID",
        error_cls=errors.StorageError,
    )
    events = _read_event_log(root, tid)
    return task, events, state.replay_events(events, task_id=tid)


def load_task_record(repository_root: Path, task_id: str) -> TaskRecord:
    """Load and replay a task, repairing event-ahead materialization if necessary."""
    root, tid, st_err = repository_root, task_id, errors.StateTransitionError
    task, events, terminal = _read_base_record(root, tid)
    staged_path = storage.resolve_task_path(root, tid, "task.yaml.next")
    has_staged = staged_path.exists()
    if has_staged and (task.get("current_state") == "VERIFYING" or terminal == "VERIFYING"):
        pol = policy.load_policy_bundle(root)
        if policy.is_node_policy_candidate(pol.documents):
            from aiflow.node_execution import recheck_node_evidence

            _need(policy.is_node_policy(pol), "Node Policy invalid", "POLICY_NODE_INVALID")
            ev = storage.read_task_json(root, tid, "evidence.json", contract_name="evidence")
            _need(isinstance(ev, Mapping), "Node evidence missing", "NODE_BINDING_STALE")
            assert isinstance(ev, Mapping)
            nf = recheck_node_evidence(root, tid, ev)
            _need(nf.current and nf.passed, "Node evidence stale", "NODE_BINDING_STALE")
    _need(
        not (has_staged and events[-1].get("event_type") == "risk_facts_recorded"),
        "Pending risk facts",
        "FACTS_RECOVERY_REQUIRED",
        st_err,
    )
    if not has_staged:
        rec = TaskRecord(task=task, events=tuple(events))
        _require_materialized_risk_facts(rec)
        _need(
            task.get("current_state") == terminal,
            "Replay mismatch",
            "STATE_MATERIALIZATION_MISMATCH",
            st_err,
        )
        return rec
    staged = storage.read_task_dict(
        root,
        tid,
        "task.yaml.next",
        yaml_doc=True,
        contract_name="task",
        code="STATE_MATERIALIZATION_MISMATCH",
        error_cls=st_err,
    )
    if task.get("current_state") == terminal:
        _need(
            _is_subject_sync_staged_patch(task, staged, events[-1]),
            "Invalid staged patch",
            "STATE_MATERIALIZATION_MISMATCH",
            st_err,
        )
        _require_materialized_risk_facts(TaskRecord(task=staged, events=tuple(events)))
        try:
            _replace_materialized_task(
                staged_path, storage.resolve_task_path(root, tid, "task.yaml")
            )
        except OSError as error:
            raise errors.StorageError(
                "Materialized replace failed", code="STATE_MATERIALIZATION_FAILED"
            ) from error
        return TaskRecord(task=staged, events=tuple(events))
    _need(
        staged_path.is_file() and staged.get("current_state") == terminal,
        "Replay mismatch",
        "STATE_MATERIALIZATION_MISMATCH",
        st_err,
    )
    _require_materialized_risk_facts(TaskRecord(task=staged, events=tuple(events)))
    rec_ev = state.create_record_event(
        staged,
        event_type="state_recovered",
        actor="aiflow",
        payload={"materialized_state": task.get("current_state")},
        sequence=len(events) + 1,
    )
    contracts.require_valid_contract("task", staged)
    _persist_event_and_task(storage.resolve_task_path(root, tid), staged, rec_ev)
    return TaskRecord(task=staged, events=tuple([*events, rec_ev]))


def read_task_record(repository_root: Path, task_id: str) -> TaskRecord:
    """Read validated task/state history; pending facts need service-specific checks."""
    task, events, terminal = _read_base_record(repository_root, task_id)
    _need(
        task.get("current_state") == terminal,
        "Replay mismatch",
        "STATE_MATERIALIZATION_MISMATCH",
        errors.StateTransitionError,
    )
    return TaskRecord(task=task, events=tuple(events))


_read_task_record = read_task_record


def read_task_record_strict(repository_root: Path, task_id: str) -> TaskRecord:
    """Read a fully materialized task without repairing or mutating any file."""
    rec = read_task_record(repository_root, task_id)
    _need(
        not storage.resolve_task_path(repository_root, task_id, "task.yaml.next").exists(),
        "Pending staged",
        "STATE_MATERIALIZATION_MISMATCH",
        errors.StateTransitionError,
    )
    _require_materialized_risk_facts(rec)
    return rec


def _apply_record_mutation(
    root: Path,
    tid: str,
    rec: TaskRecord,
    *,
    event_type: str,
    actor: str,
    payload: Mapping[str, object],
    target_state: str | None = None,
    satisfied_preconditions: set[str] | None = None,
    extra_fields: Mapping[str, object] | None = None,
    occurred_at: str | None = None,
) -> TransitionResult:
    seq = len(rec.events) + 1
    if target_state is not None:
        assert satisfied_preconditions is not None
        ev = state.create_transition_event(
            rec.task,
            target_state=target_state,
            event_type=event_type,
            actor=actor,
            payload=payload,
            sequence=seq,
            satisfied_preconditions=satisfied_preconditions,
            occurred_at=occurred_at,
        )
    else:
        ev = state.create_record_event(
            rec.task,
            event_type=event_type,
            actor=actor,
            payload=payload,
            sequence=seq,
            occurred_at=occurred_at,
        )
    task = {**rec.task, **(extra_fields or {}), "updated_at": ev["occurred_at"]}
    if target_state is not None:
        task["current_state"] = target_state
    contracts.require_valid_contract("task", task)
    _persist_event_and_task(storage.resolve_task_path(root, tid), task, ev)
    return TransitionResult(task=task, event=ev)


def transition_task_record(
    repository_root: Path,
    task_id: str,
    *,
    target_state: str,
    event_type: str,
    actor: str,
    payload: Mapping[str, object],
    satisfied_preconditions: set[str],
) -> TransitionResult:
    """Validate, append, and materialize one state transition."""
    return _apply_record_mutation(
        repository_root,
        task_id,
        load_task_record(repository_root, task_id),
        target_state=target_state,
        event_type=event_type,
        actor=actor,
        payload=payload,
        satisfied_preconditions=satisfied_preconditions,
    )


def record_task_event(
    repository_root: Path,
    task_id: str,
    *,
    event_type: str,
    actor: str,
    payload: Mapping[str, object],
) -> TransitionResult:
    """Append one closed non-state event without changing task state."""
    return _apply_record_mutation(
        repository_root,
        task_id,
        load_task_record(repository_root, task_id),
        event_type=event_type,
        actor=actor,
        payload=payload,
    )


def evaluate_and_sync_verification_subject(
    repository_root: Path, task_id: str, *, mode: str, actor: str
) -> git_context.VerificationGitAssessment:
    """Evaluate a Git verification snapshot and atomically record an eligible subject sync."""
    root, tid = repository_root, task_id
    errors.require_that(mode in {"provisional", "final"}, "Invalid mode", "VERIFY_MODE_INVALID")
    errors.require_that(bool(actor.strip()), "Actor required", "VERIFY_ACTOR_REQUIRED")
    rec = load_task_record(root, tid)
    t = rec.task
    sc = t.get("allowed_scope")
    ok = (
        isinstance(sc, list)
        and all(isinstance(v, str) for v in sc)
        and all(
            isinstance(t.get(f), str)
            for f in ("repository_id", "branch", "base_commit", "subject_commit")
        )
    )
    errors.require_that(ok, "Invalid Git binding", "VERIFY_BINDING_INVALID")
    assert isinstance(sc, list)
    bind = git_context.VerificationGitBinding(
        str(t["repository_id"]), str(t["branch"]), str(t["base_commit"]), str(t["subject_commit"])
    )
    res = evaluate_verification_git_context(
        root,
        task_id=tid,
        allowed_scope=tuple(sc),
        binding=bind,
        mode=cast(Literal["provisional", "final"], mode),
    )
    sync = res.subject_sync_event
    if (
        mode != "provisional"
        and res.gate_eligible
        and sync is not None
        and res.subject_commit != t["subject_commit"]
    ):
        _apply_record_mutation(
            root,
            tid,
            rec,
            event_type="subject_commit_synchronized",
            actor=actor,
            payload={k: v for k, v in sync.items() if k != "event_type"},
            extra_fields={"subject_commit": res.subject_commit},
        )
    return res


def freeze_task(
    repository_root: Path, task_id: str, *, actor: str, allow_waiting_for_ask: bool = False
) -> TransitionResult:
    """Validate and freeze the current specification without changing task state."""
    root, tid = repository_root, task_id
    rec = load_task_record(root, tid)
    allowed = FREEZE_ALLOWED_STATES | ({"WAITING_FOR_ASK"} if allow_waiting_for_ask else set())
    _need(
        rec.task.get("current_state") in allowed,
        "Cannot freeze in current state",
        "STATE_TRANSITION_NOT_ALLOWED",
        errors.StateTransitionError,
    )
    spec_path, txt = (
        storage.resolve_task_path(root, tid, "spec.md"),
        storage.read_spec_text(root, tid),
    )
    ass = specification.validate_specification(txt)
    if ass.normalized != txt:
        atomic_write_text(spec_path, ass.normalized)
    ts = state.utc_timestamp()
    pl = {
        "spec_sha256": ass.sha256,
        "previous_spec_sha256": rec.task.get("frozen_spec_sha256"),
        "normalized": ass.normalized != txt,
    }
    return _apply_record_mutation(
        root,
        tid,
        rec,
        event_type="spec_frozen",
        actor=actor,
        payload=pl,
        extra_fields={"frozen_spec_sha256": ass.sha256, "spec_frozen_at": ts},
        occurred_at=ts,
    )


def specification_is_current(repository_root: Path, task_id: str) -> bool:
    """Return whether the current specification matches the recorded frozen digest."""
    frozen = load_task_record(repository_root, task_id).task.get("frozen_spec_sha256")
    return (
        isinstance(frozen, str)
        and specification.specification_digest(storage.read_spec_text(repository_root, task_id))
        == frozen
    )


def _require_ready_artifacts(root: Path, tid: str, rec: TaskRecord) -> list[dict[str, Any]]:
    _need(
        isinstance(rec.task.get("frozen_spec_sha256"), str),
        "Task specification is not frozen",
        "BEGIN_SPEC_NOT_FROZEN",
    )
    _need(
        specification_is_current(root, tid),
        "Task specification changed after freeze",
        "BEGIN_SPEC_CHANGED",
    )
    cls = storage.read_task_dict(
        root,
        tid,
        "classification.json",
        contract_name="classification",
        code="BEGIN_CLASSIFICATION_INVALID",
    )
    units = decision_units.parse_decision_units(rec.task)
    cur_in, synced = freshness.current_classification_input_digest(rec.task, units, cls, rec.events)
    bundle = policy.load_policy_bundle(root)
    cur = {
        "task_id": tid,
        "base_commit": rec.task.get("base_commit"),
        "subject_commit": rec.task.get("subject_commit"),
        "policy_sha256": bundle.sha256,
        "classification_input_sha256": cur_in,
        "subject_synchronized": synced,
    }
    _need(
        freshness.evaluate_freshness("classification", cls, cur).status == "fresh",
        "Current classification is stale",
        "BEGIN_CLASSIFICATION_STALE",
    )
    entries, t_units = cls.get("classifications"), rec.task.get("decision_units")
    _need(
        isinstance(entries, list) and isinstance(t_units, list),
        "Incomplete classification",
        "BEGIN_CLASSIFICATION_INVALID",
    )
    assert isinstance(entries, list) and isinstance(t_units, list)
    exp_ids = {u.get("decision_unit_id") for u in t_units if isinstance(u, Mapping)}
    cls_ids = {e.get("decision_unit_id") for e in entries if isinstance(e, Mapping)}
    _need(
        exp_ids == cls_ids and None not in exp_ids,
        "Incomplete classification",
        "BEGIN_CLASSIFICATION_INVALID",
    )
    _need(
        not any(isinstance(e, Mapping) and e.get("route") == "BLOCK" for e in entries),
        "Blocked classification",
        "BEGIN_CLASSIFICATION_BLOCKED",
    )
    rev_entries = [e for e in entries if isinstance(e, Mapping) and e.get("route") == "REVIEW"]
    if rev_entries:
        apps = storage.read_task_approvals(root, tid, code="BEGIN_APPROVAL_INVALID")
        spec_sha = specification.specification_digest(
            storage.read_spec_text(
                root, tid, message="Spec read failed", code="BEGIN_SPEC_READ_FAILED"
            )
        )
        bind = {
            "task_id": tid,
            "base_commit": rec.task.get("base_commit"),
            "policy_sha256": bundle.sha256,
            "spec_sha256": spec_sha,
        }
        for e in rev_entries:
            uid = e.get("decision_unit_id")
            ok = any(
                a.get("approval_type") == "spec"
                and a.get("decision_unit_id") == uid
                and freshness.evaluate_freshness("spec_approval", a, bind).status == "fresh"
                for a in apps
            )
            _need(
                ok, "Required specification approval is missing or stale", "BEGIN_APPROVAL_INVALID"
            )
    return entries


def _require_git_baseline(root: Path, tid: str, task: Mapping[str, object]) -> None:
    ctx = git_context.collect_git_context(root)
    base_d = task.get("worktree_dirty_paths")
    exp = set(base_d) if isinstance(base_d, list) else set()
    cur_d = {p for p in ctx.dirty_paths if not scope.is_task_governance_path(p, tid)}
    subj = task.get("subject_commit")
    gov_head = ctx.head == subj
    if isinstance(subj, str) and not gov_head:
        chg = scope.collect_verification_changed_paths(
            root, base_commit=subj, subject_commit=subj, head_commit=ctx.head
        )
        gov_head = git_context.commits_are_ancestral(
            root, base_commit=subj, subject_commit=subj, head_commit=ctx.head
        ) and all(scope.is_task_governance_path(p, tid) for p in chg.attestation)
    ok = (
        ctx.repository_id == task.get("repository_id")
        and gov_head
        and ctx.branch == task.get("branch")
        and cur_d.issubset(exp)
    )
    _need(ok, "Current Git context exceeds baseline", "BEGIN_GIT_CONTEXT_CHANGED")


def _require_auto_preflight(
    root: Path, tid: str, rec: TaskRecord, entries: Sequence[Mapping[str, Any]]
) -> None:
    """Require current AUTO evidence, complete verification, and bounded changed paths."""
    units = rec.task.get("decision_units")
    _need(isinstance(units, list), "AUTO preflight inputs invalid", "AUTO_PREFLIGHT_INVALID")
    assert isinstance(units, list)
    unfinished = [
        u
        for u in units
        if isinstance(u, Mapping)
        and not (
            u.get("completed") is True
            or str(u.get("status", u.get("state", ""))).upper() == "COMPLETED"
        )
    ]
    by_id = {e.get("decision_unit_id"): e for e in entries}
    unf_e = [by_id.get(u.get("decision_unit_id")) for u in unfinished]
    routes = tuple(str(e.get("route")) if isinstance(e, Mapping) else "UNKNOWN" for e in unf_e)
    v_ok = bool(unf_e) and all(
        isinstance(e, Mapping)
        and e.get("verification_level") in {"V0", "V1"}
        and isinstance(e.get("verification_rule_ids"), list)
        and bool(e.get("verification_rule_ids"))
        and e.get("verification_blocking_reasons") == []
        for e in unf_e
    )
    ctx = git_context.collect_git_context(root)
    chg = scope.collect_changed_paths(
        root,
        base_commit=str(rec.task.get("base_commit")),
        subject_commit=str(rec.task.get("subject_commit")),
        head_commit=ctx.head,
    )
    t_scope = rec.task.get("allowed_scope")
    _need(
        isinstance(t_scope, list) and all(isinstance(i, str) for i in t_scope),
        "AUTO task scope invalid",
        "AUTO_PREFLIGHT_INVALID",
    )
    assert isinstance(t_scope, list)
    u_scopes = [[p for p in u.get("impact_scope", []) if isinstance(p, str)] for u in unfinished]
    sc = scope.assess_auto_scope(chg.paths, t_scope, u_scopes, task_id=tid, repository_root=root)
    bundle = policy.load_policy_bundle(root)
    cls = storage.read_task_dict(
        root,
        tid,
        "classification.json",
        contract_name="classification",
        code="BEGIN_CLASSIFICATION_INVALID",
    )
    cur_in = decision_units.classification_input_digest(
        rec.task, decision_units.parse_decision_units(rec.task)
    )
    cls_fresh = (
        cls.get("base_commit") == rec.task.get("base_commit")
        and cls.get("subject_commit") == rec.task.get("subject_commit")
        and cls.get("classification_input_sha256") == cur_in
    )
    spec_cur = specification_is_current(root, tid)
    req_app = any(
        bool(u.get("permission_requirements")) or bool(u.get("external_side_effects"))
        for u in unfinished
    )
    forbid = scope.forbidden_action_present(
        (
            *rec.task.get("forbidden_actions", []),
            *bundle.documents["permissions.yaml"]["forbidden_automatic_actions"],
        ),
        tuple(a for u in unfinished for a in u.get("planned_actions", [])),
    )
    wf = workflow.evaluate_preconditions(
        workflow.WorkflowFacts(
            current_state=str(rec.task.get("current_state")),
            allowed_states=frozenset({"READY_TO_IMPLEMENT"}),
            classification_fresh=cls_fresh,
            policy_summary_matches=cls.get("policy_sha256") == bundle.sha256,
            specification_frozen=isinstance(rec.task.get("frozen_spec_sha256"), str),
            specification_summary_matches=spec_cur,
            require_specification_frozen=True,
            scope_unchanged=sc.passed,
            action_allowed=not forbid,
            verification_configuration_complete=v_ok,
            require_verification_configuration=True,
        )
    )
    pf = scope.evaluate_auto_preflight(
        scope.AutoPreflightFacts(routes, spec_cur, req_app, forbid, sc, v_ok)
    )
    if not wf.passed or not pf.passed:
        codes = tuple(dict.fromkeys((*wf.failure_codes, *pf.failure_codes)))
        raise errors.ContractError(
            f"AUTO preflight rejected the current task: {', '.join(codes)}",
            code="AUTO_PREFLIGHT_FAILED",
        )


def begin_task(
    repository_root: Path, task_id: str, *, actor: str, reason: str | None = None
) -> TransitionResult:
    """Begin an implementation or a safe retry after validating prerequisites."""
    root, tid = repository_root, task_id
    rec = load_task_record(root, tid)
    st = rec.task.get("current_state")
    if st == "READY_TO_IMPLEMENT":
        entries = _require_ready_artifacts(root, tid, rec)
        _require_git_baseline(root, tid, rec.task)
        if entries and all(isinstance(e, Mapping) and e.get("route") == "AUTO" for e in entries):
            _require_auto_preflight(root, tid, rec, entries)
        return transition_task_record(
            root,
            tid,
            target_state="IMPLEMENTING",
            event_type="implementation_started",
            actor=actor,
            payload={},
            satisfied_preconditions={"readiness_satisfied"},
        )
    if st == "FAILED":
        norm = (reason or "").strip()
        _need(bool(norm), "Retry requires a reason", "BEGIN_RETRY_REASON_REQUIRED")
        fail = next(
            (e for e in reversed(rec.events) if e.get("event_type") == "verification_failed"), None
        )
        pl = fail.get("payload") if fail is not None else None
        markers = [m for m in ESCALATING_FAILURE_MARKERS if isinstance(pl, Mapping) and pl.get(m)]
        _need(not markers, "Must escalate before retry", "BEGIN_RETRY_REQUIRES_ESCALATION")
        _require_git_baseline(root, tid, rec.task)
        return transition_task_record(
            root,
            tid,
            target_state="IMPLEMENTING",
            event_type="implementation_retried",
            actor=actor,
            payload={"reason": norm},
            satisfied_preconditions={"retry_reason_recorded"},
        )
    raise errors.StateTransitionError(
        "Cannot begin from state", code="STATE_TRANSITION_NOT_ALLOWED"
    )


def require_merge_commit(
    repository_root: Path, commit: str, *, base_commit: str, subject_commit: str | None
) -> None:
    """Verify a merge commit carries the task candidate through an incoming parent."""
    _need(
        COMMIT_PATTERN.fullmatch(commit) is not None, "Merge commit invalid", "CLOSE_COMMIT_INVALID"
    )
    try:
        res = subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", commit],
            cwd=repository_root,
            capture_output=True,
            check=False,
            timeout=10,
        )
        _need(res.returncode == 0, "Merge commit does not exist", "CLOSE_COMMIT_UNKNOWN")
        lines = res.stdout.decode("ascii").splitlines()
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as error:
        raise errors.ContractError(
            "Could not verify merge commit", code="CLOSE_COMMIT_UNAVAILABLE"
        ) from error
    fields = lines[0].split() if len(lines) == 1 else []
    ok = (
        bool(fields)
        and fields[0] == commit
        and all(COMMIT_PATTERN.fullmatch(v) is not None for v in fields)
    )
    _need(ok, "Could not verify merge commit", "CLOSE_COMMIT_UNAVAILABLE")
    parents = fields[1:]
    _need(len(parents) >= 2, "Commit is not a merge", "CLOSE_NOT_MERGE")
    merged = subject_commit is not None and any(
        git_context.commits_are_ancestral(
            repository_root, base_commit=base_commit, subject_commit=subject_commit, head_commit=p
        )
        for p in parents[1:]
    )
    _need(merged, "Merge lacks incoming subject", "CLOSE_SUBJECT_NOT_MERGED")


_require_merge_commit = require_merge_commit


def close_task(
    repository_root: Path, task_id: str, *, result: str, merge_commit: str, actor: str
) -> TransitionResult:
    """Record an externally completed merge without performing Git writes."""
    root, tid = repository_root, task_id
    rec = load_task_record(root, tid)
    _need(
        rec.task.get("current_state") == "APPROVED_FOR_MERGE",
        "Cannot close before approval",
        "STATE_TRANSITION_NOT_ALLOWED",
        errors.StateTransitionError,
    )
    _need(result == "merged", "Close result must be merged", "CLOSE_RESULT_INVALID")
    ctx = git_context.collect_git_context(root)
    _need(
        ctx.repository_id == rec.task.get("repository_id"),
        "Repository mismatch",
        "CLOSE_REPOSITORY_MISMATCH",
    )
    _require_merge_commit(
        Path(ctx.repository_path),
        merge_commit,
        base_commit=rec.task["base_commit"],
        subject_commit=rec.task["subject_commit"],
    )
    return transition_task_record(
        root,
        tid,
        target_state="MERGED",
        event_type="merge_recorded",
        actor=actor,
        payload={"result": result, "merge_commit": merge_commit},
        satisfied_preconditions={"merge_commit_verified"},
    )
