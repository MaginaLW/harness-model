"""Thin CLI checks used by executable V0/V1 Policy commands."""

from __future__ import annotations

from pathlib import Path

from aiflow.contracts import require_valid_contract
from aiflow.decision_units import parse_decision_units
from aiflow.errors import ContractError
from aiflow.git_context import VerificationGitBinding, evaluate_verification_git_context
from aiflow.policy import load_policy_bundle
from aiflow.review_service import validate_review_artifacts
from aiflow.specification import validate_specification
from aiflow.storage import read_task_json, resolve_task_path
from aiflow.task_service import read_task_record_strict


def validate_task_artifacts(repository_root: Path, task_id: str) -> None:
    """Validate the strict task record and every governed artifact currently present."""
    root = repository_root.resolve()
    parse_decision_units(read_task_record_strict(root, task_id).task)
    load_policy_bundle(root)
    spec = resolve_task_path(root, task_id, "spec.md").read_text(encoding="utf-8")
    validate_specification(spec)
    for name, kind in (("classification.json", "classification"), ("evidence.json", "evidence")):
        if resolve_task_path(root, task_id, name).is_file():
            read_task_json(root, task_id, name, contract_name=kind)
    if resolve_task_path(root, task_id, "approvals.json").is_file():
        approvals = read_task_json(root, task_id, "approvals.json")
        if not isinstance(approvals, list):
            raise ContractError("Task approvals are invalid", code="VALIDATE_ARTIFACT_INVALID")
        for item in approvals:
            require_valid_contract("approval", item)
    validate_review_artifacts(root, task_id)


def validate_task_scope(repository_root: Path, task_id: str) -> None:
    """Re-use the final verification Git assessment for the Policy scope check."""
    root = repository_root.resolve()
    task = read_task_record_strict(root, task_id).task
    scope, fields = (
        task.get("allowed_scope"),
        ("repository_id", "branch", "base_commit", "subject_commit"),
    )
    if (
        not isinstance(scope, list)
        or not all(isinstance(x, str) for x in scope)
        or not all(isinstance(task.get(f), str) for f in fields)
    ):
        raise ContractError("Task scope binding is invalid", code="SCOPE_BINDING_INVALID")
    binding = VerificationGitBinding(*(str(task[f]) for f in fields))
    res = evaluate_verification_git_context(
        root, task_id=task_id, allowed_scope=tuple(scope), binding=binding, mode="final"
    )
    if not res.gate_eligible:
        raise ContractError(
            "Task scope is not ready for final verification",
            code="SCOPE_CHECK_FAILED",
            details={"reason_codes": res.reason_codes},
        )
