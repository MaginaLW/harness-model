from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from aiflow.contracts import SCHEMA_RELATIVE_DIRECTORY, schema_directory_context
from aiflow.errors import AiflowError, ContractError
from aiflow.git_context import resolve_repository_root
from aiflow.observation import parse_observation
from aiflow.observation_service import apply_observation
from aiflow.policy import evaluate_action_permission, load_policy_bundle
from aiflow.task_service import read_task_record_strict, resolve_hook_task_id
from aiflow.workflow import WorkflowFacts, evaluate_preconditions


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Check one normalized external action")
    parser.add_argument("--action", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--task")
    return parser


def check_pre_command(
    root: Path, action: str, target: str, task_id: str | None = None
) -> tuple[bool, tuple[str, ...]]:
    if not target.strip():
        raise ContractError("Action target is required", code="HOOK_TARGET_INVALID")
    root = resolve_repository_root(root)
    with schema_directory_context(root / SCHEMA_RELATIVE_DIRECTORY):
        policy = load_policy_bundle(root)
        perm = evaluate_action_permission(policy, action)
        # Fail-closed fast-deny: unknown/non-canonical actions (PERMISSION-DEFAULT-DENY)
        # intentionally skip task resolution and ledger observation so they cannot exit 1
        # on missing/ambiguous tasks or spam task ledgers, and instead always route
        # through evaluate_preconditions(..., action_allowed=False) to exit 2 with
        # ACTION_PERMISSION_DENIED.
        if not perm.allowed_automatically and perm.rule_id != "PERMISSION-DEFAULT-DENY":
            resolved = resolve_hook_task_id(root, task_id)
            rec = read_task_record_strict(root, resolved)
            obs = parse_observation(
                {
                    "schema_version": "1.0",
                    "task_id": resolved,
                    "base_commit": str(rec.task["base_commit"]),
                    "subject_commit": str(
                        rec.task.get("subject_commit") or rec.task["base_commit"]
                    ),
                    "policy_sha256": policy.sha256,
                    "source": "hook_pre_command",
                    "kind": "high_risk_command",
                    "summary": {"action": perm.action, "target_ref": target},
                }
            )
            apply_observation(root, resolved, obs, actor="hook_pre_command")
        ev = evaluate_preconditions(
            WorkflowFacts(
                current_state="ACTION_CHECK",
                allowed_states=frozenset({"ACTION_CHECK"}),
                action_allowed=perm.allowed_automatically,
            )
        )
        return ev.passed, ev.failure_codes


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        passed, reasons = check_pre_command(
            Path.cwd().resolve(), args.action, args.target, args.task
        )
    except AiflowError as error:
        print(error.message, file=sys.stderr)
        return 1
    if not passed:
        print("pre-command denied: " + ",".join(reasons), file=sys.stderr)
        return 2
    print("pre-command allowed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
