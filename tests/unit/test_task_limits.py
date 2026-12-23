"""Immutable design stops and pre-existing task bans."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiflow import ask_service, state, status_service, task_service
from aiflow.errors import ContractError
from aiflow.git_context import GitContext
from aiflow.specification import specification_digest
from aiflow.storage import atomic_write_json, atomic_write_text, resolve_task_path
from aiflow.task_limits import design_only, freeze_limits
from aiflow.task_service import TaskRecord
from tests.e2e.scenario_support import snap_tree


def test_limits_bind_both_freeze_events_and_do_not_change_classified_facts() -> None:
    task = {"forbidden_actions": ["delete", " Publish "], "frozen_spec_sha256": "a" * 64}
    old: dict[str, Any] = {"event_type": "spec_frozen", "payload": {"spec_sha256": "a" * 64}}
    assert not design_only(task, [old])
    assert freeze_limits(task, [old], None) == {}
    limits = freeze_limits(task, [old], "design-review")
    assert limits == {
        "stop_after": "design-review",
        "forbidden_actions": [
            "approve",
            "begin",
            "delete",
            "implementation",
            "merge",
            "publish",
            "push",
        ],
    }
    assert task["forbidden_actions"] == ["delete", " Publish "]
    frozen = {"event_type": "spec_frozen", "payload": {**old["payload"], **limits}}
    assert freeze_limits(task, [old, frozen], None) == limits
    answer = {"event_type": "ask_answered", "payload": {"specification_sha256": "b" * 64, **limits}}
    history = [old, frozen, {"event_type": "review_recorded"}, answer]
    changed = {**task, "frozen_spec_sha256": "b" * 64}
    assert design_only(changed, history)
    with pytest.raises(ContractError, match="differ"):
        design_only(task, history)
    with pytest.raises(ContractError, match="Invalid"):
        design_only(changed, [*history, old])
    with pytest.raises(ContractError, match="Unknown"):
        freeze_limits(task, [old], "later")


@pytest.mark.parametrize("ban", [" APPROVE", "implementation", "Begin "])
def test_legacy_limits(ban: str) -> None:
    assert design_only({"forbidden_actions": [ban]}, [])
    assert not design_only({"forbidden_actions": ["merge", "push", "beginning"]}, [])


@pytest.mark.parametrize(
    "patch",
    [
        {"stop_after": "later"},
        {"forbidden_actions": []},
        {"spec_sha256": "invalid"},
        {"spec_sha256": None},
    ],
)
def test_malformed_stop_never_becomes_permission(patch: dict[str, Any]) -> None:
    task = {"forbidden_actions": [], "frozen_spec_sha256": "a" * 64}
    limits = freeze_limits(task, [], "design-review")
    event = {"event_type": "spec_frozen", "payload": {"spec_sha256": "a" * 64, **limits, **patch}}
    with pytest.raises(ContractError, match="Invalid"):
        freeze_limits(task, [event], None)


def _task() -> dict[str, Any]:
    path = Path(__file__).parents[1] / "fixtures/contracts/valid/task.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("refrozen", [False, True])
def test_recorded_answer_recovery_never_rewrites_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refrozen: bool
) -> None:
    task = _task()
    tid = task["task_id"]
    directory = resolve_task_path(tmp_path, tid)
    directory.mkdir(parents=True)
    spec = "Original\n"
    digest = specification_digest(spec)
    limits = freeze_limits(task, [], "design-review")
    task["current_state"] = "WAITING_FOR_ASK"
    answer = state.create_transition_event(
        task,
        target_state="READY_TO_IMPLEMENT",
        event_type="ask_answered",
        actor="owner",
        payload={"specification_sha256": digest, **limits},
        sequence=4,
        satisfied_preconditions={"answer_recorded", "spec_frozen"},
    )
    task.update(
        current_state=answer["to_state"],
        frozen_spec_sha256=digest,
        spec_frozen_at=answer["occurred_at"],
        updated_at=answer["occurred_at"],
    )
    marker = directory / "answer_pending.json"
    atomic_write_json(
        marker,
        {
            "schema_version": "1.0",
            "task_id": tid,
            "task": task,
            "event": answer,
            "specification": spec,
            "decisions": "Selected\n",
        },
    )
    events = [answer]
    if refrozen:
        spec = "Revised\n"
        task["frozen_spec_sha256"] = specification_digest(spec)
        events.append(
            state.create_record_event(
                task,
                event_type="spec_frozen",
                actor="author",
                payload={"spec_sha256": task["frozen_spec_sha256"], **limits},
                sequence=5,
            )
        )
    atomic_write_text(directory / "spec.md", spec)
    atomic_write_text(directory / "decisions.md", "Selected\n")
    before = snap_tree(directory)
    record = TaskRecord(task, tuple(events))
    monkeypatch.setattr(task_service, "load_task_record", lambda *_: record)

    def retry() -> None:
        ask_service.answer_task(
            tmp_path,
            tid,
            actor="owner",
            options_file=tmp_path / "options.json",
            selected_option_id="OPT-01",
            reason="retry",
        )

    if refrozen:
        with pytest.raises(ContractError) as err:
            retry()
        assert err.value.code == "ASK_RECOVERY_CONFLICT"
    else:
        monkeypatch.setattr(ask_service.storage, "atomic_write_text", lambda *_: pytest.fail())
        retry()
        del before[marker.name]
    assert snap_tree(directory) == before


def test_legacy_stop_preserves_reverification_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _task()
    task.update(current_state="APPROVED_FOR_MERGE", forbidden_actions=[" Begin "])
    record = TaskRecord(task, ())
    ctx = GitContext(task["repository_id"], str(tmp_path), "main", task["base_commit"], False, ())
    monkeypatch.setattr(status_service, "read_task_record_strict", lambda *_: record)
    monkeypatch.setattr(status_service, "collect_git_context", lambda *_: ctx)
    summary = status_service.summarize_task(tmp_path, task["task_id"])
    assert summary.missing_conditions == ("reverification",)
    assert summary.merge_readiness == "not_ready"
    assert not {"merge_recorded", "verification_restarted"}.intersection(summary.next_events)
