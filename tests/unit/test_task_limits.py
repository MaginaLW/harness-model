"""Immutable design stops and pre-existing task bans."""

from __future__ import annotations

from typing import Any

import pytest

from aiflow.errors import ContractError
from aiflow.task_limits import design_only, freeze_limits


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
