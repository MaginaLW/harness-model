"""Design-only mandates are monotonic across the two specification freeze paths."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from aiflow.errors import ContractError, StateTransitionError

DESIGN_REVIEW = "design-review"
PROGRESS_EVENTS = frozenset(
    "spec_approved approval_recorded implementation_started implementation_retried "
    "verification_started verification_restarted code_approved merge_approved_automatically "
    "merge_recorded".split()
)
_DESIGN_BANS = {"approve", "begin", "implementation"}
_FREEZES = {"spec_frozen": "spec_sha256", "ask_answered": "specification_sha256"}


def _bans(task: Mapping[str, Any]) -> set[str]:
    return {a.strip().casefold() for a in task.get("forbidden_actions", ())}


def _limits(bans: set[str]) -> dict[str, object]:
    return {
        "stop_after": DESIGN_REVIEW,
        "forbidden_actions": sorted(bans | _DESIGN_BANS | {"push", "merge"}),
    }


def design_only(task: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> bool:
    """Read the ledger without inferring permissions from prose or review outcomes."""
    bans = _bans(task)
    bound = None
    for event in events:
        field = _FREEZES.get(event.get("event_type", ""))
        if not field:
            continue
        payload = event["payload"]
        if bound is None and "stop_after" not in payload and "forbidden_actions" not in payload:
            continue  # Older events and ordinary tasks.
        digest = payload.get(field)
        if (
            not isinstance(digest, str)
            or not re.fullmatch("[a-f0-9]{64}", digest)
            or any(payload.get(k) != v for k, v in _limits(bans).items())
        ):
            raise ContractError("Invalid frozen task limits", code="TASK_LIMITS_INVALID")
        bound = digest
    if bound is not None and bound != task.get("frozen_spec_sha256"):
        raise ContractError("Task limits differ from frozen spec", code="TASK_LIMITS_INVALID")
    return bound is not None or bool(bans & _DESIGN_BANS)


def require_progress(task: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> None:
    if design_only(task, events):
        raise StateTransitionError(
            "Design review is the limit of this task", code="TASK_DESIGN_REVIEW_STOP"
        )


def freeze_limits(
    task: Mapping[str, Any], events: Sequence[Mapping[str, Any]], stop_after: str | None
) -> dict[str, object]:
    """Snapshot effective bans without modifying the classified task inputs."""
    if stop_after is not None and stop_after != DESIGN_REVIEW:
        raise ContractError("Unknown task stop", code="TASK_LIMITS_INVALID")
    if design_only(task, events) or stop_after is not None:
        return _limits(_bans(task))
    return {}
