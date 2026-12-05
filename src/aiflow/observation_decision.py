"""Pure deterministic decisions for immutable runtime observations."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from aiflow.contracts import require_valid_contract
from aiflow.errors import ContractError
from aiflow.observation import Observation, ObservationKind, serialize_observation
from aiflow.storage import canonical_sha256


class DecisionDisposition(str, Enum):
    RECORD, ESCALATE, REFUSE = "record", "escalate", "refuse"


class DecisionRoute(str, Enum):
    AUTO, ASK, REVIEW, BLOCK = "AUTO", "ASK", "REVIEW", "BLOCK"


class VerificationLevel(str, Enum):
    V0, V1, V2 = "V0", "V1", "V2"


class DecisionReason(str, Enum):
    SCOPE_EXPANDED = "scope_expanded"
    SCOPE_RECLASSIFICATION_REQUIRED = "scope_reclassification_required"
    POLICY_CHANGED = "policy_changed"
    CONTROLLED_FILE_CHANGED = "controlled_file_changed"
    ACTION_APPROVAL_REQUIRED = "action_approval_required"
    EVIDENCE_CURRENT_AND_PASSED_REQUIRED = "evidence_current_and_passed_required"


class RequiredCondition(str, Enum):
    SCOPE_RECLASSIFICATION_AND_SPEC_FREEZE = "scope_reclassification_and_spec_freeze"
    POLICY_RECLASSIFICATION = "policy_reclassification"
    CONTROLLED_FILE_CONFIRMATION_AND_RECLASSIFICATION = (
        "controlled_file_confirmation_and_reclassification"
    )
    CURRENT_VERSION_SINGLE_USE_ACTION_APPROVAL = "current_version_single_use_action_approval"
    ARTIFACT_CURRENT_AND_PASSED = "artifact_current_and_passed"


_ROUTE_ORDER = (DecisionRoute.AUTO, DecisionRoute.ASK, DecisionRoute.REVIEW, DecisionRoute.BLOCK)


@dataclass(frozen=True)
class ObservationDecision:
    schema_version: str
    observation_sha256: str
    disposition: DecisionDisposition
    reason_code: DecisionReason
    current_route: DecisionRoute
    current_verification_level: VerificationLevel
    execution_allowed: bool
    required_conditions: tuple[RequiredCondition, ...]
    target_route: DecisionRoute | None = None


def _invalid() -> ContractError:
    return ContractError("Observation decision is invalid", code="OBSERVATION_DECISION_INVALID")


def observation_digest(observation: Observation) -> str:
    """Hash exactly the canonical serialized observation bytes."""
    if not isinstance(observation, Observation):
        raise _invalid()
    return canonical_sha256(serialize_observation(observation))


_Rule = tuple[
    DecisionDisposition, DecisionReason, tuple[RequiredCondition, ...], DecisionRoute | None
]
_SIMPLE_RULES: dict[ObservationKind, tuple[DecisionReason, RequiredCondition]] = {
    ObservationKind.CONTROLLED_FILE_CHANGED: (
        DecisionReason.CONTROLLED_FILE_CHANGED,
        RequiredCondition.CONTROLLED_FILE_CONFIRMATION_AND_RECLASSIFICATION,
    ),
    ObservationKind.EVIDENCE_MISSING: (
        DecisionReason.EVIDENCE_CURRENT_AND_PASSED_REQUIRED,
        RequiredCondition.ARTIFACT_CURRENT_AND_PASSED,
    ),
}


def _matrix_rule(kind: ObservationKind, route: DecisionRoute) -> _Rule:
    """Single source of truth for the Chapter 12.2 observation decision matrix."""
    is_block = route is DecisionRoute.BLOCK
    if kind is ObservationKind.SCOPE_OUT_OF_BOUNDS:
        cond = (RequiredCondition.SCOPE_RECLASSIFICATION_AND_SPEC_FREEZE,)
        if route in {DecisionRoute.AUTO, DecisionRoute.ASK}:
            return (
                DecisionDisposition.ESCALATE,
                DecisionReason.SCOPE_EXPANDED,
                cond,
                DecisionRoute.REVIEW,
            )
        return (
            DecisionDisposition.RECORD if is_block else DecisionDisposition.REFUSE,
            DecisionReason.SCOPE_RECLASSIFICATION_REQUIRED,
            cond,
            None,
        )
    if kind is ObservationKind.POLICY_CHANGED:
        cond = (RequiredCondition.POLICY_RECLASSIFICATION,)
        return (
            (DecisionDisposition.RECORD, DecisionReason.POLICY_CHANGED, cond, None)
            if is_block
            else (
                DecisionDisposition.ESCALATE,
                DecisionReason.POLICY_CHANGED,
                cond,
                DecisionRoute.REVIEW,
            )
        )
    if kind in _SIMPLE_RULES:
        rsn, req = _SIMPLE_RULES[kind]
        return (
            DecisionDisposition.RECORD if is_block else DecisionDisposition.REFUSE,
            rsn,
            (req,),
            None,
        )
    if kind is ObservationKind.HIGH_RISK_COMMAND:
        return (
            DecisionDisposition.REFUSE,
            DecisionReason.ACTION_APPROVAL_REQUIRED,
            (RequiredCondition.CURRENT_VERSION_SINGLE_USE_ACTION_APPROVAL,),
            None,
        )
    raise _invalid()


def _matches_matrix(decision: ObservationDecision) -> bool:
    target = (
        decision.disposition,
        decision.reason_code,
        decision.required_conditions,
        decision.target_route,
    )
    return any(_matrix_rule(kind, decision.current_route) == target for kind in ObservationKind)


def decide_observation(
    observation: Observation,
    current_route: DecisionRoute,
    current_verification_level: VerificationLevel,
) -> ObservationDecision:
    """Map a current observation to a non-authorizing, monotonic disposition."""
    if (
        not isinstance(observation, Observation)
        or not isinstance(current_route, DecisionRoute)
        or not isinstance(current_verification_level, VerificationLevel)
    ):
        raise _invalid()
    disp, rsn, conds, tgt = _matrix_rule(observation.kind, current_route)
    return ObservationDecision(
        "1.0",
        observation_digest(observation),
        disp,
        rsn,
        current_route,
        current_verification_level,
        False,
        conds,
        tgt,
    )


def parse_observation_decision(value: object) -> ObservationDecision:
    """Parse one strict contract without accepting a route downgrade."""
    require_valid_contract("observation-decision", value)
    if not isinstance(value, dict):
        raise _invalid()
    try:
        disp, cur = DecisionDisposition(value["disposition"]), DecisionRoute(value["current_route"])
        tv = value.get("target_route")
        tgt = DecisionRoute(tv) if isinstance(tv, str) else None
        if tgt is not None and _ROUTE_ORDER.index(tgt) < _ROUTE_ORDER.index(cur):
            raise _invalid()
        if (disp is DecisionDisposition.ESCALATE) != (tgt is not None):
            raise _invalid()
        conds = value["required_conditions"]
        sv, osha, ex = (
            value["schema_version"],
            value["observation_sha256"],
            value["execution_allowed"],
        )
        if (
            not isinstance(conds, list)
            or not all(isinstance(i, str) for i in conds)
            or not isinstance(sv, str)
            or not isinstance(osha, str)
            or ex is not False
        ):
            raise _invalid()
        decision = ObservationDecision(
            sv,
            osha,
            disp,
            DecisionReason(value["reason_code"]),
            cur,
            VerificationLevel(value["current_verification_level"]),
            False,
            tuple(RequiredCondition(i) for i in conds),
            tgt,
        )
        if not _matches_matrix(decision):
            raise _invalid()
        return decision
    except (KeyError, TypeError, ValueError) as error:
        raise _invalid() from error


def serialize_observation_decision(decision: ObservationDecision) -> dict[str, object]:
    """Return a fresh canonical JSON-compatible decision representation."""
    if not isinstance(decision, ObservationDecision):
        raise _invalid()
    value: dict[str, object] = {
        "schema_version": decision.schema_version,
        "observation_sha256": decision.observation_sha256,
        "disposition": decision.disposition.value,
        "reason_code": decision.reason_code.value,
        "current_route": decision.current_route.value,
        "current_verification_level": decision.current_verification_level.value,
        "execution_allowed": decision.execution_allowed,
        "required_conditions": [c.value for c in decision.required_conditions],
    }
    if decision.target_route is not None:
        value["target_route"] = decision.target_route.value
    require_valid_contract("observation-decision", value)
    if parse_observation_decision(value) != decision:
        raise _invalid()
    return value
