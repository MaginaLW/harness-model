"""Reusable, deterministic workflow precondition evaluation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ConditionStatus = Literal["pass", "fail", "not_applicable"]
_SAFETY_PRIORITY = {
    "ACTION_PERMISSION_DENIED": 10,
    "SCOPE_EXPANDED": 20,
    "GIT_CONTEXT_INVALID": 30,
    "POLICY_SUMMARY_MISMATCH": 40,
    "CLASSIFICATION_STALE": 50,
    "VERIFICATION_CONFIGURATION_INCOMPLETE": 55,
    "SPECIFICATION_TAMPERED": 60,
    "SPECIFICATION_INCOMPLETE": 70,
    "SPECIFICATION_NOT_FROZEN": 80,
    "REQUIRED_APPROVAL_MISSING": 90,
    "STATE_NOT_ALLOWED": 100,
}


@dataclass(frozen=True)
class WorkflowFacts:
    """Facts supplied by a command before it makes a stateful workflow change."""

    current_state: str
    allowed_states: frozenset[str]
    classification_fresh: bool = True
    policy_summary_matches: bool = True
    specification_complete: bool = True
    specification_frozen: bool = False
    specification_summary_matches: bool = True
    require_specification_frozen: bool = False
    approvals_required: bool = False
    approvals_present: bool = False
    git_context_valid: bool = True
    scope_unchanged: bool = True
    action_allowed: bool = True
    verification_configuration_complete: bool = True
    require_verification_configuration: bool = False


@dataclass(frozen=True)
class PreconditionResult:
    """One independently evaluated prerequisite with a stable machine reason."""

    name: str
    status: ConditionStatus
    reason_code: str | None = None


@dataclass(frozen=True)
class WorkflowEvaluation:
    """Complete outcome, ordered for deterministic and safety-first reporting."""

    results: tuple[PreconditionResult, ...]

    @property
    def passed(self) -> bool:
        return not self.failures

    @property
    def failures(self) -> tuple[PreconditionResult, ...]:
        return tuple(r for r in self.results if r.status == "fail")

    @property
    def failure_codes(self) -> tuple[str, ...]:
        return tuple(r.reason_code for r in self.failures if r.reason_code is not None)


def _res(name: str, passed: bool, code: str, enabled: bool = True) -> PreconditionResult:
    return PreconditionResult(
        name,
        ("pass" if passed else "fail") if enabled else "not_applicable",
        None if passed or not enabled else code,
    )


def evaluate_preconditions(facts: WorkflowFacts) -> WorkflowEvaluation:
    """Evaluate shared command prerequisites without inspecting or changing storage."""
    results = [
        _res("action_allowed", facts.action_allowed, "ACTION_PERMISSION_DENIED"),
        _res("scope_unchanged", facts.scope_unchanged, "SCOPE_EXPANDED"),
        _res("git_context_valid", facts.git_context_valid, "GIT_CONTEXT_INVALID"),
        _res("policy_summary_matches", facts.policy_summary_matches, "POLICY_SUMMARY_MISMATCH"),
        _res("classification_fresh", facts.classification_fresh, "CLASSIFICATION_STALE"),
        _res("specification_complete", facts.specification_complete, "SPECIFICATION_INCOMPLETE"),
        _res("state_allowed", facts.current_state in facts.allowed_states, "STATE_NOT_ALLOWED"),
        _res(
            "approvals_present",
            facts.approvals_present,
            "REQUIRED_APPROVAL_MISSING",
            facts.approvals_required,
        ),
        _res(
            "specification_frozen",
            facts.specification_frozen,
            "SPECIFICATION_NOT_FROZEN",
            facts.require_specification_frozen,
        ),
        _res(
            "specification_summary_matches",
            facts.specification_summary_matches,
            "SPECIFICATION_TAMPERED",
            facts.specification_frozen,
        ),
        _res(
            "verification_configuration_complete",
            facts.verification_configuration_complete,
            "VERIFICATION_CONFIGURATION_INCOMPLETE",
            facts.require_verification_configuration,
        ),
    ]
    ordered = tuple(
        sorted(
            results,
            key=lambda r: (
                0 if r.status == "fail" else 1,
                _SAFETY_PRIORITY.get(r.reason_code or "", 1000),
                r.name,
            ),
        )
    )
    return WorkflowEvaluation(ordered)
