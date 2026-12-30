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
    decision_units,
    freshness,
    git_context,
    policy,
    routing,
    scope,
    specification,
    state,
    storage,
    task_limits,
    workflow,
)
from aiflow.contracts import require_valid_contract, schema_directory_context
from aiflow.errors import (
    AiflowError,
    ContractError,
    StateTransitionError,
    StorageError,
    require_that,
)
from aiflow.storage import (
    atomic_write_json,
    atomic_write_text,
    atomic_write_yaml,
    read_spec_text,
    read_task_dict,
    read_task_json,
    resolve_task_path,
)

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
_tpath = resolve_task_path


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


def _need(cond: bool, msg: str, code: str, cls: type[AiflowError] = ContractError) -> None:
    if not cond:
        raise cls(msg, code=code)


def _st_need(cond: bool, msg: str, code: str) -> None:
    _need(cond, msg, code, StateTransitionError)


def _g_need(cond: bool, msg: str, code: str) -> None:
    _need(cond, msg, code, StorageError)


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
    with schema_directory_context(root / ".ai" / "schemas"):
        bundle = policy.load_policy_bundle(root)
    return [
        a
        for a in bundle.documents["permissions.yaml"]["forbidden_automatic_actions"]
        if a not in {"push", "merge"}
        or policy.evaluate_action_permission(bundle, a).required_approval != "standing_or_action"
    ]


def _complete_bundle(tid: str, task_dir: Path, bundle: dict[str, Any]) -> StartResult:
    task, event, spec, approvals = (bundle.get(k) for k in ("task", "event", "spec", "approvals"))
    if not (
        isinstance(task, dict)
        and task.get("task_id") == tid
        and isinstance(event, dict)
        and event.get("task_id") == tid
        and isinstance(spec, str)
        and isinstance(approvals, list)
    ):
        raise StorageError("Invalid recovery bundle", code="START_RECOVERY_INVALID")
    for cname, item in (("task", task), ("event", event), *(("approval", a) for a in approvals)):
        require_valid_contract(cname, item)
    marker = task_dir / CREATION_MARKER
    atomic_write_json(marker, bundle)
    try:
        atomic_write_yaml(task_dir / "task.yaml", task)
        atomic_write_text(
            task_dir / "events.jsonl", json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"
        )
        atomic_write_text(task_dir / "spec.md", spec)
        atomic_write_json(task_dir / "approvals.json", approvals)
        try:
            marker.unlink()
        except OSError as error:
            raise StorageError("Marker unlink failed", code="START_MARKER_REMOVE_FAILED") from error
    except AiflowError as error:
        try:
            atomic_write_json(
                marker, {**bundle, "status": "creation_failed", "failure_code": error.code}
            )
        except AiflowError:
            pass
        raise StorageError(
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
    ev = state.create_record_event(
        task,
        event_type="task_created",
        actor="aiflow",
        payload={"objective": obj},
        sequence=1,
        occurred_at=ts,
    )
    bundle = {
        "schema_version": "1.0",
        "status": "creating",
        "task_id": tid,
        "task": task,
        "event": ev,
        "spec": spec,
        "approvals": [],
    }
    return _complete_bundle(tid, _tpath(repo, tid), bundle)


def recover_task(repository_root: Path, task_id: str) -> StartResult:
    """Complete a previously interrupted task creation from its marker."""
    ctx, tid = git_context.collect_git_context(repository_root), task_id
    repo = Path(ctx.repository_path)
    try:
        raw = read_task_json(repo, tid, CREATION_MARKER)
    except AiflowError as error:
        raise StorageError(
            f"Task {tid} is not recoverable", code="START_NOT_RECOVERABLE"
        ) from error
    if not isinstance(raw, dict):
        raise StorageError(f"Task {tid} is not recoverable", code="START_RECOVERY_INVALID")
    task = raw.get("task")
    _g_need(
        isinstance(task, dict) and task.get("repository_id") == ctx.repository_id,
        "Repo mismatch",
        "START_RECOVERY_REPOSITORY_MISMATCH",
    )
    return _complete_bundle(tid, _tpath(repo, tid), raw)


def _read_event_log(root: Path, tid: str) -> list[dict[str, Any]]:
    path = _tpath(root, tid, "events.jsonl")
    try:
        with path.open(encoding="utf-8") as stream:
            lines = stream.readlines()
    except (OSError, UnicodeError) as error:
        raise StorageError(
            "Could not read event log", code="STATE_EVENT_LOG_READ_FAILED"
        ) from error
    events: list[dict[str, Any]] = []
    for line in lines:
        try:
            val = json.loads(line)
        except json.JSONDecodeError as error:
            raise StorageError(
                "Could not parse event log", code="STATE_EVENT_LOG_PARSE_FAILED"
            ) from error
        if not isinstance(val, dict):
            raise StorageError("Event must be object", code="STATE_EVENT_LOG_PARSE_FAILED")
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
        raise StorageError("Could not append event", code="STATE_EVENT_APPEND_FAILED") from error
    finally:
        if fd is not None:
            os.close(fd)


def _replace_materialized_task(staged: Path, target: Path) -> None:
    os.replace(staged, target)


def _replace_or_fail(staged: Path, target: Path) -> None:
    try:
        _replace_materialized_task(staged, target)
    except OSError as error:
        raise StorageError(
            "Materialized replace failed", code="STATE_MATERIALIZATION_FAILED"
        ) from error


def _persist_event_and_task(
    task_directory: Path,
    task: Mapping[str, object],
    event: Mapping[str, object],
    *,
    preserve_staged_on_append_failure: bool = False,
) -> None:
    target, staged = task_directory / "task.yaml", task_directory / "task.yaml.next"
    atomic_write_yaml(staged, task)
    try:
        _append_event(task_directory / "events.jsonl", event)
    except AiflowError:
        if not preserve_staged_on_append_failure:
            staged.unlink(missing_ok=True)
        raise
    _replace_or_fail(staged, target)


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
    unlink_fn: Any = None,
    conflict_msg: str,
    conflict_code: str,
    unlink_msg: str,
    unlink_code: str,
) -> Mapping[str, object]:
    """Idempotently commit an event/task pair from a recovery marker and unlink it."""
    rec_ev = next((e for e in record.events if e.get("sequence") == event.get("sequence")), None)
    if rec_ev is not None:
        _g_need(
            rec_ev == event and record.task.get("current_state") == task.get("current_state"),
            conflict_msg,
            conflict_code,
        )
        res_task: Mapping[str, object] = record.task
    else:
        _g_need(len(record.events) + 1 == event.get("sequence"), conflict_msg, conflict_code)
        (_persist_event_and_task if persist_fn is None else persist_fn)(
            _tpath(repository_root, task_id), task, event
        )
        res_task = task
    try:
        if unlink_fn is None:
            marker.unlink(missing_ok=True)
        else:
            unlink_fn(marker)
    except OSError as error:
        raise StorageError(unlink_msg, code=unlink_code) from error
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
    raise ContractError("Exactly one active task required", code="HOOK_TASK_AMBIGUOUS")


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
        if not ok or not isinstance(pl, dict):
            raise StateTransitionError("Risk facts event invalid", code="FACTS_EVENT_INVALID")
        latest[pl["decision_unit_id"]] = pl["after"]
    if latest:
        units = {u["decision_unit_id"]: u for u in decision_units.parse_decision_units(record.task)}
        _st_need(
            all(
                uid in units and decision_units.risk_facts(units[uid]) == after
                for uid, after in latest.items()
            ),
            "Unmaterialized risk facts",
            "FACTS_MATERIALIZATION_MISMATCH",
        )


def _read_yaml_task(
    root: Path, tid: str, name: str, code: str, err_cls: type[AiflowError]
) -> dict[str, Any]:
    return read_task_dict(
        root, tid, name, yaml_doc=True, contract_name="task", code=code, error_cls=err_cls
    )


def _read_base_record(root: Path, tid: str) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    task = _read_yaml_task(root, tid, "task.yaml", "STATE_TASK_INVALID", StorageError)
    events = _read_event_log(root, tid)
    return task, events, state.replay_events(events, task_id=tid)


def require_task_progress(root: Path, tid: str) -> None:
    """Check before a potentially repairing load or approval marker completion."""
    task, events, _ = _read_base_record(root, tid)
    task_limits.require_progress(task, events)


def load_task_record(repository_root: Path, task_id: str) -> TaskRecord:
    """Load and replay a task, repairing event-ahead materialization if necessary."""
    root, tid = repository_root, task_id
    task, events, terminal = _read_base_record(root, tid)
    staged_path = _tpath(root, tid, "task.yaml.next")
    has_staged = staged_path.exists()
    if has_staged and (task.get("current_state") == "VERIFYING" or terminal == "VERIFYING"):
        pol = policy.load_policy_bundle(root)
        if policy.is_node_policy_candidate(pol.documents):
            from aiflow.node_execution import recheck_node_evidence

            _need(policy.is_node_policy(pol), "Node Policy invalid", "POLICY_NODE_INVALID")
            ev = read_task_json(root, tid, "evidence.json", contract_name="evidence")
            if not isinstance(ev, Mapping):
                raise ContractError("Node evidence missing", code="NODE_BINDING_STALE")
            nf = recheck_node_evidence(root, tid, ev)
            _need(nf.current and nf.passed, "Node evidence stale", "NODE_BINDING_STALE")
    _st_need(
        not (has_staged and events[-1].get("event_type") == "risk_facts_recorded"),
        "Pending risk facts",
        "FACTS_RECOVERY_REQUIRED",
    )
    if not has_staged:
        rec = TaskRecord(task=task, events=tuple(events))
        _require_materialized_risk_facts(rec)
        _st_need(
            task.get("current_state") == terminal,
            "Replay mismatch",
            "STATE_MATERIALIZATION_MISMATCH",
        )
        return rec
    staged = _read_yaml_task(
        root, tid, "task.yaml.next", "STATE_MATERIALIZATION_MISMATCH", StateTransitionError
    )
    staged_rec = TaskRecord(task=staged, events=tuple(events))
    if task.get("current_state") == terminal:
        _st_need(
            _is_subject_sync_staged_patch(task, staged, events[-1]),
            "Invalid staged patch",
            "STATE_MATERIALIZATION_MISMATCH",
        )
        _require_materialized_risk_facts(staged_rec)
        _replace_or_fail(staged_path, _tpath(root, tid, "task.yaml"))
        return staged_rec
    _st_need(
        staged_path.is_file() and staged.get("current_state") == terminal,
        "Replay mismatch",
        "STATE_MATERIALIZATION_MISMATCH",
    )
    _require_materialized_risk_facts(staged_rec)
    rec_ev = state.create_record_event(
        staged,
        event_type="state_recovered",
        actor="aiflow",
        payload={"materialized_state": task.get("current_state")},
        sequence=len(events) + 1,
    )
    require_valid_contract("task", staged)
    _persist_event_and_task(_tpath(root, tid), staged, rec_ev)
    return TaskRecord(task=staged, events=tuple([*events, rec_ev]))


def read_task_record(repository_root: Path, task_id: str) -> TaskRecord:
    """Read validated task/state history; pending facts need service-specific checks."""
    task, events, terminal = _read_base_record(repository_root, task_id)
    _st_need(
        task.get("current_state") == terminal, "Replay mismatch", "STATE_MATERIALIZATION_MISMATCH"
    )
    return TaskRecord(task=task, events=tuple(events))


_read_task_record = read_task_record


def read_task_record_strict(repository_root: Path, task_id: str) -> TaskRecord:
    """Read a fully materialized task without repairing or mutating any file."""
    rec = read_task_record(repository_root, task_id)
    _st_need(
        not _tpath(repository_root, task_id, "task.yaml.next").exists(),
        "Pending staged",
        "STATE_MATERIALIZATION_MISMATCH",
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
    if event_type in task_limits.PROGRESS_EVENTS:
        task_limits.require_progress(rec.task, rec.events)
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
    require_valid_contract("task", task)
    _persist_event_and_task(_tpath(root, tid), task, ev)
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
    require_that(mode in {"provisional", "final"}, "Invalid mode", "VERIFY_MODE_INVALID")
    require_that(bool(actor.strip()), "Actor required", "VERIFY_ACTOR_REQUIRED")
    rec = load_task_record(root, tid)
    t = rec.task
    sc = t.get("allowed_scope")
    if not (
        isinstance(sc, list)
        and all(isinstance(v, str) for v in sc)
        and all(
            isinstance(t.get(f), str)
            for f in ("repository_id", "branch", "base_commit", "subject_commit")
        )
    ):
        raise ContractError("Invalid Git binding", code="VERIFY_BINDING_INVALID")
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
    repository_root: Path,
    task_id: str,
    *,
    actor: str,
    allow_waiting_for_ask: bool = False,
    stop_after: str | None = None,
) -> TransitionResult:
    """Validate and freeze the current specification without changing task state."""
    root, tid = repository_root, task_id
    rec = load_task_record(root, tid)
    allowed = FREEZE_ALLOWED_STATES | ({"WAITING_FOR_ASK"} if allow_waiting_for_ask else set())
    _st_need(
        rec.task.get("current_state") in allowed,
        "Cannot freeze in current state",
        "STATE_TRANSITION_NOT_ALLOWED",
    )
    limits = task_limits.freeze_limits(rec.task, rec.events, stop_after)
    spec_path, txt = _tpath(root, tid, "spec.md"), read_spec_text(root, tid)
    ass = specification.validate_specification(txt)
    if ass.normalized != txt:
        atomic_write_text(spec_path, ass.normalized)
    ts = state.utc_timestamp()
    pl = {
        "spec_sha256": ass.sha256,
        "previous_spec_sha256": rec.task.get("frozen_spec_sha256"),
        "normalized": ass.normalized != txt,
        **limits,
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


def _spec_current(root: Path, tid: str, task: Mapping[str, object]) -> bool:
    frozen = task.get("frozen_spec_sha256")
    return (
        isinstance(frozen, str)
        and specification.specification_digest(read_spec_text(root, tid)) == frozen
    )


def specification_is_current(repository_root: Path, task_id: str) -> bool:
    """Return whether the current specification matches the recorded frozen digest."""
    return _spec_current(repository_root, task_id, load_task_record(repository_root, task_id).task)


def ask_answer_status(
    classification: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    spec_sha256: str,
    policy_sha256: str,
) -> tuple[bool, bool]:
    """Return whether ASK is required and whether the current round satisfies it."""
    required = [
        entry["decision_unit_id"]
        for entry in classification["classifications"]
        if routing.entry_requires_ask(entry)
    ]
    if not required:
        # An aggregate ASK without an identifiable unit cannot be satisfied.
        ask_route = classification.get("effective_route") == "ASK"
        return ask_route, not ask_route
    # Each ASK round accepts exactly one answer. Reverting the spec must not revive
    # a choice superseded by a later round, even when the old digest matches.
    for event in reversed(events):
        if event["event_type"] == "ask_required":
            break
        if event["event_type"] != "ask_answered":
            continue
        payload = event["payload"]
        options = payload.get("options")
        return True, (
            isinstance(options, Mapping)
            and options.get("task_id", event["task_id"]) == event["task_id"]
            and required == [options.get("decision_unit_id")]
            and payload.get("specification_sha256") == spec_sha256
            and payload.get("policy_sha256") == policy_sha256
            and payload.get("classification_input_sha256")
            == classification["classification_input_sha256"]
        )
    return True, False


def _require_ready_artifacts(
    root: Path, tid: str, rec: TaskRecord
) -> tuple[list[dict[str, Any]], dict[str, Any], policy.PolicyBundle, tuple[dict[str, Any], ...]]:
    _need(
        isinstance(rec.task.get("frozen_spec_sha256"), str),
        "Task specification is not frozen",
        "BEGIN_SPEC_NOT_FROZEN",
    )
    _need(
        _spec_current(root, tid, rec.task),
        "Task specification changed after freeze",
        "BEGIN_SPEC_CHANGED",
    )
    cls = read_task_dict(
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
    if not (isinstance(entries, list) and isinstance(t_units, list)):
        raise ContractError("Incomplete classification", code="BEGIN_CLASSIFICATION_INVALID")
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
    _, answered = ask_answer_status(
        cls, rec.events, spec_sha256=rec.task["frozen_spec_sha256"], policy_sha256=bundle.sha256
    )
    _need(
        answered,
        f"ASK answer is missing or stale. Run `aiflow advise {tid}` before implementation.",
        "BEGIN_ASK_UNANSWERED",
    )
    rev_entries = [e for e in entries if isinstance(e, Mapping) and e.get("route") == "REVIEW"]
    if rev_entries:
        apps = storage.read_task_approvals(root, tid, code="BEGIN_APPROVAL_INVALID")
        spec_sha = specification.specification_digest(
            read_spec_text(root, tid, message="Spec read failed", code="BEGIN_SPEC_READ_FAILED")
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
    return entries, cls, bundle, units


def _require_git_baseline(
    root: Path, tid: str, task: Mapping[str, object]
) -> git_context.GitContext:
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
    return ctx


def _require_auto_preflight(
    root: Path,
    tid: str,
    rec: TaskRecord,
    entries: Sequence[Mapping[str, Any]],
    *,
    cls: Mapping[str, Any],
    bundle: policy.PolicyBundle,
    units: tuple[dict[str, Any], ...],
    ctx: git_context.GitContext,
) -> None:
    """Require current AUTO evidence, complete verification, and bounded changed paths."""
    t_units = rec.task.get("decision_units")
    if not isinstance(t_units, list):
        raise ContractError("AUTO preflight inputs invalid", code="AUTO_PREFLIGHT_INVALID")
    unfinished = [
        u
        for u in t_units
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
        and bool(e.get("verification_rule_ids"))
        and isinstance(e.get("verification_rule_ids"), list)
        and e.get("verification_blocking_reasons") == []
        for e in unf_e
    )
    chg = scope.collect_changed_paths(
        root,
        base_commit=str(rec.task.get("base_commit")),
        subject_commit=str(rec.task.get("subject_commit")),
        head_commit=ctx.head,
    )
    t_scope = rec.task.get("allowed_scope")
    if not (isinstance(t_scope, list) and all(isinstance(i, str) for i in t_scope)):
        raise ContractError("AUTO task scope invalid", code="AUTO_PREFLIGHT_INVALID")
    u_scopes = [[p for p in u.get("impact_scope", []) if isinstance(p, str)] for u in unfinished]
    sc = scope.assess_auto_scope(chg.paths, t_scope, u_scopes, task_id=tid, repository_root=root)
    cur_in = decision_units.classification_input_digest(rec.task, units)
    cls_fresh = (
        cls.get("base_commit") == rec.task.get("base_commit")
        and cls.get("subject_commit") == rec.task.get("subject_commit")
        and cls.get("classification_input_sha256") == cur_in
    )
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
            specification_summary_matches=True,
            require_specification_frozen=True,
            scope_unchanged=sc.passed,
            action_allowed=not forbid,
            verification_configuration_complete=v_ok,
            require_verification_configuration=True,
        )
    )
    pf = scope.evaluate_auto_preflight(
        scope.AutoPreflightFacts(routes, True, req_app, forbid, sc, v_ok)
    )
    if not wf.passed or not pf.passed:
        codes = tuple(dict.fromkeys((*wf.failure_codes, *pf.failure_codes)))
        raise ContractError(
            f"AUTO preflight rejected the current task: {', '.join(codes)}",
            code="AUTO_PREFLIGHT_FAILED",
        )


def begin_task(
    repository_root: Path, task_id: str, *, actor: str, reason: str | None = None
) -> TransitionResult:
    """Begin an implementation or a safe retry after validating prerequisites."""
    root, tid = repository_root, task_id
    require_task_progress(root, tid)
    rec = load_task_record(root, tid)
    st = rec.task.get("current_state")
    if st == "READY_TO_IMPLEMENT":
        entries, cls, bundle, units = _require_ready_artifacts(root, tid, rec)
        ctx = _require_git_baseline(root, tid, rec.task)
        if entries and all(isinstance(e, Mapping) and e.get("route") == "AUTO" for e in entries):
            _require_auto_preflight(
                root, tid, rec, entries, cls=cls, bundle=bundle, units=units, ctx=ctx
            )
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
    raise StateTransitionError("Cannot begin from state", code="STATE_TRANSITION_NOT_ALLOWED")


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
        raise ContractError(
            "Could not verify merge commit", code="CLOSE_COMMIT_UNAVAILABLE"
        ) from error
    fields = lines[0].split() if len(lines) == 1 else []
    _need(
        bool(fields)
        and fields[0] == commit
        and all(COMMIT_PATTERN.fullmatch(v) is not None for v in fields),
        "Could not verify merge commit",
        "CLOSE_COMMIT_UNAVAILABLE",
    )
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
    _st_need(
        rec.task.get("current_state") == "APPROVED_FOR_MERGE",
        "Cannot close before approval",
        "STATE_TRANSITION_NOT_ALLOWED",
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
