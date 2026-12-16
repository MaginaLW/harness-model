"""Pure, immutable types for Chapter 12 runtime observations."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TypeAlias

from aiflow.contracts import require_valid_contract
from aiflow.errors import ContractError


class ObservationKind(str, Enum):
    SCOPE_OUT_OF_BOUNDS = "scope_out_of_bounds"
    POLICY_CHANGED = "policy_changed"
    CONTROLLED_FILE_CHANGED = "controlled_file_changed"
    HIGH_RISK_COMMAND = "high_risk_command"
    EVIDENCE_MISSING = "evidence_missing"


class ObservationSource(str, Enum):
    HOOK_PRE_COMMIT = "hook_pre_commit"
    HOOK_PRE_COMMAND = "hook_pre_command"
    CLI = "cli"
    CI = "ci"


class HighRiskAction(str, Enum):
    PUSH = "push"
    MERGE = "merge"
    DEPLOY = "deploy"
    DELETE = "delete"
    SECRET_EXPORT = "secret_export"
    PAID_EXTERNAL_CALL = "paid_external_call"


class EvidenceArtifact(str, Enum):
    CLASSIFICATION = "classification"
    SPECIFICATION = "specification"
    DESIGN_REVIEW = "design_review"
    SPEC_APPROVAL = "spec_approval"
    EVIDENCE = "evidence"
    VERIFICATION_SNAPSHOT = "verification_snapshot"
    TARGETED_MUTATION_EVIDENCE = "targeted_mutation_evidence"
    IMPLEMENTATION_REVIEW = "implementation_review"
    CODE_APPROVAL = "code_approval"
    ACTION_APPROVAL = "action_approval"
    CI_EVIDENCE = "ci_evidence"


class EvidenceReason(str, Enum):
    MISSING = "missing"
    INVALID = "invalid"
    STALE = "stale"
    NOT_PASSED = "not_passed"
    NOT_STARTED = "not_started"


@dataclass(frozen=True)
class PathsSummary:
    paths: tuple[str, ...]


@dataclass(frozen=True)
class CommandSummary:
    action: HighRiskAction
    target_ref: str


@dataclass(frozen=True)
class EvidenceSummary:
    artifact: EvidenceArtifact
    reason_code: EvidenceReason


ObservationSummary: TypeAlias = PathsSummary | CommandSummary | EvidenceSummary


@dataclass(frozen=True)
class Observation:
    schema_version: str
    task_id: str
    base_commit: str
    subject_commit: str
    policy_sha256: str
    source: ObservationSource
    kind: ObservationKind
    summary: ObservationSummary


_PATH_KINDS = frozenset(
    {
        ObservationKind.SCOPE_OUT_OF_BOUNDS,
        ObservationKind.POLICY_CHANGED,
        ObservationKind.CONTROLLED_FILE_CHANGED,
    }
)


def _err() -> ContractError:
    return ContractError("Observation payload is invalid", code="OBSERVATION_INVALID")


def parse_observation(value: object) -> Observation:
    """Validate one JSON-compatible observation and return an immutable value."""
    require_valid_contract("observation", value)
    if not isinstance(value, dict):
        raise _err()
    try:
        kind, source, sv = (
            ObservationKind(value["kind"]),
            ObservationSource(value["source"]),
            value["summary"],
        )
        if not isinstance(sv, dict):
            raise _err()
        if kind in _PATH_KINDS:
            paths = sv.get("paths")
            if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
                raise _err()
            summary: ObservationSummary = PathsSummary(tuple(paths))
        elif kind is ObservationKind.HIGH_RISK_COMMAND:
            act, tgt = sv.get("action"), sv.get("target_ref")
            if not isinstance(act, str) or not isinstance(tgt, str):
                raise _err()
            summary = CommandSummary(HighRiskAction(act), tgt)
        else:
            art, rc = sv.get("artifact"), sv.get("reason_code")
            if not isinstance(art, str) or not isinstance(rc, str):
                raise _err()
            summary = EvidenceSummary(EvidenceArtifact(art), EvidenceReason(rc))
        hdr = [
            value.get(k)
            for k in ("schema_version", "task_id", "base_commit", "subject_commit", "policy_sha256")
        ]
        if not all(isinstance(v, str) for v in hdr):
            raise _err()
        sv_s, tid, base, subj, psha = (str(v) for v in hdr)
        return Observation(sv_s, tid, base, subj, psha, source, kind, summary)
    except (KeyError, TypeError, ValueError) as error:
        raise _err() from error


def serialize_observation(observation: Observation) -> dict[str, object]:
    """Return a fresh deterministic JSON-compatible representation."""
    if not isinstance(observation, Observation):
        raise _err()
    s = observation.summary
    if isinstance(s, PathsSummary):
        summary: dict[str, object] = {"paths": list(s.paths)}
    elif isinstance(s, CommandSummary):
        summary = {"action": s.action.value, "target_ref": s.target_ref}
    elif isinstance(s, EvidenceSummary):
        summary = {"artifact": s.artifact.value, "reason_code": s.reason_code.value}
    else:
        raise _err()
    value: dict[str, object] = {
        "schema_version": observation.schema_version,
        "task_id": observation.task_id,
        "base_commit": observation.base_commit,
        "subject_commit": observation.subject_commit,
        "policy_sha256": observation.policy_sha256,
        "source": observation.source.value,
        "kind": observation.kind.value,
        "summary": summary,
    }
    require_valid_contract("observation", value)
    return value
