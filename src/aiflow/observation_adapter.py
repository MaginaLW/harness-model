"""Bounded CLI and CI adapters for immutable runtime observations."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from aiflow.errors import ContractError
from aiflow.observation import Observation, ObservationSource, parse_observation
from aiflow.observation_decision import ObservationDecision, serialize_observation_decision
from aiflow.observation_service import apply_observation, evaluate_observation


class ObservationMode(str, Enum):
    """The three closed observation adapter modes."""

    APPLY = "apply"
    DRY_RUN = "dry-run"
    CI = "ci"


@dataclass(frozen=True)
class ObservationAdapterResult:
    """One safe machine-readable observation adapter result."""

    task_id: str
    mode: ObservationMode
    ledger_effect: str
    decision: ObservationDecision
    audit_event: Mapping[str, object] | None = None
    escalation_event: Mapping[str, object] | None = None


def _need(cond: bool, code: str = "OBSERVATION_ADAPTER_INVALID") -> None:
    if not cond:
        raise ContractError("Observation adapter input is invalid", code=code)


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    val: dict[str, object] = {}
    for k, item in pairs:
        _need(k not in val, "OBSERVATION_INPUT_INVALID")
        val[k] = item
    return val


def load_observation_file(path: Path) -> Observation:
    """Read exactly one UTF-8 JSON object without echoing caller-controlled data."""
    try:
        val = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_object)
    except ContractError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ContractError(
            "Observation adapter input is invalid", code="OBSERVATION_INPUT_INVALID"
        ) from error
    _need(isinstance(val, dict), "OBSERVATION_INPUT_INVALID")
    return parse_observation(val)


def parse_observation_mode(value: object) -> ObservationMode:
    """Parse a closed adapter mode with a stable non-reflective error."""
    try:
        return ObservationMode(value)
    except (TypeError, ValueError) as error:
        raise ContractError(
            "Observation adapter input is invalid", code="OBSERVATION_MODE_INVALID"
        ) from error


def _event_ref(event: Mapping[str, object] | None) -> dict[str, object] | None:
    if event is None:
        return None
    et, seq = event.get("event_type"), event.get("sequence")
    _need(
        isinstance(et, str) and isinstance(seq, int) and not isinstance(seq, bool),
        "OBSERVATION_RESULT_INVALID",
    )
    return {"event_type": et, "sequence": seq}


def run_observation(
    repository_root: Path,
    task_id: str,
    observation: Observation,
    *,
    mode: ObservationMode,
    actor: str | None = None,
) -> ObservationAdapterResult:
    """Apply or read-only evaluate an observation through one closed mode."""
    _need(isinstance(mode, ObservationMode), "OBSERVATION_MODE_INVALID")
    _need(isinstance(observation, Observation), "OBSERVATION_INVALID")
    _need(observation.task_id == task_id, "OBSERVATION_TASK_MISMATCH")
    if mode is ObservationMode.APPLY:
        _need(observation.source is ObservationSource.CLI, "OBSERVATION_SOURCE_MODE_MISMATCH")
        _need(actor is not None and bool(actor.strip()), "OBSERVATION_ACTOR_REQUIRED")
        assert actor is not None
        app = apply_observation(repository_root, task_id, observation, actor=actor)
        return ObservationAdapterResult(
            task_id, mode, "task_local", app.decision, app.audit_event, app.escalation_event
        )
    _need(actor is None, "OBSERVATION_ACTOR_FORBIDDEN")
    exp_src = ObservationSource.CLI if mode is ObservationMode.DRY_RUN else ObservationSource.CI
    _need(observation.source is exp_src, "OBSERVATION_SOURCE_MODE_MISMATCH")
    return ObservationAdapterResult(
        task_id, mode, "none", evaluate_observation(repository_root, task_id, observation)
    )


def run_observation_file(
    repository_root: Path,
    task_id: str,
    input_path: Path,
    *,
    mode: ObservationMode,
    actor: str | None = None,
) -> ObservationAdapterResult:
    """Load and run one observation input file."""
    return run_observation(
        repository_root, task_id, load_observation_file(input_path), mode=mode, actor=actor
    )


def serialize_observation_result(result: ObservationAdapterResult) -> dict[str, object]:
    """Return the closed JSON protocol without raw observation summaries."""
    _need(
        isinstance(result, ObservationAdapterResult)
        and result.ledger_effect in {"none", "task_local"},
        "OBSERVATION_RESULT_INVALID",
    )
    _need(
        (result.mode is ObservationMode.APPLY) == (result.ledger_effect == "task_local"),
        "OBSERVATION_RESULT_INVALID",
    )
    audit, esc = _event_ref(result.audit_event), _event_ref(result.escalation_event)
    _need(
        result.mode is ObservationMode.APPLY or (audit is None and esc is None),
        "OBSERVATION_RESULT_INVALID",
    )
    return {
        "schema_version": "1.0",
        "task_id": result.task_id,
        "mode": result.mode.value,
        "ledger_effect": result.ledger_effect,
        "decision": serialize_observation_decision(result.decision),
        "audit_event": audit,
        "escalation_event": esc,
    }
