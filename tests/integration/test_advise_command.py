"""Integration tests for the read-only non-scoring `aiflow advise` command."""

from __future__ import annotations

import json
import os
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from test_begin_close_commands import create_repository

from aiflow import verification_service
from aiflow.cli import main
from aiflow.storage import atomic_write_json, atomic_write_yaml, read_task_yaml, resolve_task_path
from aiflow.verification import (
    VerificationCheck,
    VerificationContext,
    VerificationExecution,
    VerificationPlan,
)
from tests._support import run_git

SPEC_TEXT = (
    "# Task Specification\n\n## 目标\nBounded change\n\n## 范围\n- tracked.txt\n\n"
    "## 非目标\n- None\n\n## 验收条件\n- Pass\n\n## 禁止动作\n- None\n\n"
    "## 错误行为\n- Fail closed\n\n## 回滚\n- Revert\n"
)
REVIEW_PKG_TEXT = (
    "# Review Package\n\n## 审核目标\nApprove tracked.txt.\n\n## 背景\nReview.\n\n"
    "## 代码地图\n- tracked.txt\n\n## 语义变更\nUpdates tracked.txt.\n\n## 风险\nLow.\n\n"
    "## 证据\n已验证：Passed；未验证：None.\n\n## 审核问题\n- Ok?\n\n## 推荐结论\nAPPROVE\n"
)


def _snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
        for p in sorted(root.rglob("*"))
    }


def _assert_advise(repo: Path, capsys: pytest.CaptureFixture[str], state: str) -> dict[str, Any]:
    before = _snapshot(repo / ".ai")
    assert main(["advise", "TASK-0001", "--format", "json"]) == 0
    j_out = capsys.readouterr().out
    assert main(["advise", "TASK-0001"]) == 0
    t_out = capsys.readouterr().out
    assert _snapshot(repo / ".ai") == before
    payload = json.loads(j_out)
    assert payload["schema_version"] == "1.0"
    assert payload["design_version"] == "advisory-status-explanation-v0"
    assert (payload["mode"], payload["purpose"], payload["probability_status"]) == (
        "offline_advisory",
        "offline_status_explanation",
        "unestimated",
    )
    assert (
        payload["execution_allowed"],
        payload["permission_effect"],
        payload["ledger_effect"],
    ) == (
        False,
        "none",
        "none",
    )
    assert payload["lifecycle_state"] == state
    assert f"State: {state}" in t_out and "execution_allowed=false" in t_out
    return payload


def _facts_dict(impact: str, changed: bool, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "impact_categories": [],
        "controlled_actions": [],
        "external_side_effects": [],
        "impact": {"level": impact},
        "reversibility": "reversible",
        "scope": {"clear": True},
        "verification": {"automatic": True, "tools_missing": False},
        "change_characteristics": {
            "behavior_changed": changed,
            "code_modified": changed,
            "regression_risk": changed,
            "interaction_scope": "local",
            "error_detectability": "high",
            "mechanical": not changed,
        },
        "verification_requirements": {
            "integration_required": False,
            "acceptance_required": False,
            "independent_verifier_required": False,
            "targeted_mutation_required": False,
        },
        **(extra or {}),
    }


def _record_review(tmp_path: Path, stage: str, rid: str) -> None:
    ctx_p = tmp_path / f"{stage}-ctx.json"
    assert main(["review", "context", "TASK-0001", "--stage", stage, "--output", str(ctx_p)]) == 0
    ctx = json.loads(ctx_p.read_text(encoding="utf-8"))
    rev_p = tmp_path / f"{stage}-rev.json"
    rev_p.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "review_id": rid,
                "revision": 1,
                "task_id": "TASK-0001",
                "review_stage": stage,
                "reviewer": "independent-reviewer",
                "recorded_at": "2026-10-08T00:00:00Z",
                "context_sha256": ctx["context_sha256"],
                "outcome": "APPROVE",
                "summary": f"{stage} approved",
                "findings": [],
            }
        ),
        encoding="utf-8",
    )
    assert (
        main(
            [
                "review",
                "record",
                "TASK-0001",
                "--input",
                str(rev_p),
                "--actor",
                "independent-reviewer",
            ]
        )
        == 0
    )


def _plan_builder(passed: bool) -> Any:
    def builder(_bundle: Any, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        run_dir = (
            ctx.ci_run_dir.resolve()
            if ctx.ci_run_dir is not None
            else (ctx.repository_root / ".ai/tasks" / ctx.task_id / "logs" / ctx.run_id).resolve()
        )
        argv = (sys.executable, "-c", "print('ok')" if passed else "import sys; sys.exit(1)")
        chk = VerificationCheck(
            "smoke", level, argv, {}, ctx.repository_root.resolve(), 10, True, "exit_zero"
        )
        exe = VerificationExecution("EXEC-001", argv, {}, chk.cwd, 10, ("smoke",))
        return VerificationPlan(level, run_dir, (chk,), (exe,), (), (), ctx.subject_commit)

    return builder


def test_advise_across_review_lifecycle_and_deep_subdirectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_repository(tmp_path / "repo")
    deep = repo / "nested" / "sub"
    deep.mkdir(parents=True)
    monkeypatch.chdir(repo)

    assert main(["start", "--objective", "bounded review lifecycle", "--allow", "tracked.txt"]) == 0
    capsys.readouterr()
    new_rep = _assert_advise(repo, capsys, "NEW")
    assert [i["category"] for i in new_rep["advice_items"]] == ["continue_mechanical"]
    assert new_rep["bindings"]["policy_sha256"] is None

    before = _snapshot(repo / ".ai")
    with monkeypatch.context() as mp:
        mp.chdir(deep)
        mp.setattr(os, "chdir", lambda *_a: pytest.fail("CLI must never chdir"))
        assert main(["advise", "TASK-0001", "--format", "json"]) == 0
        assert json.loads(capsys.readouterr().out) == new_rep
        assert _snapshot(repo / ".ai") == before and Path.cwd() == deep

    resolve_task_path(repo, "TASK-0001", "spec.md").write_text(SPEC_TEXT, encoding="utf-8")
    facts_p = tmp_path / "facts.json"
    facts_p.write_text(json.dumps(_facts_dict("medium", True)), encoding="utf-8")
    assert (
        main(
            [
                "facts",
                "TASK-0001",
                "--decision-unit",
                "DU-001",
                "--input",
                str(facts_p),
                "--actor",
                "p",
            ]
        )
        == 0
    )
    assert main(["classify", "TASK-0001", "--actor", "p"]) == 0
    assert main(["freeze", "TASK-0001", "--actor", "p"]) == 0
    capsys.readouterr()

    spec_rev = _assert_advise(repo, capsys, "WAITING_FOR_SPEC_REVIEW")
    assert [(i["category"], i["condition"]) for i in spec_rev["advice_items"]] == [
        ("continue_mechanical", "design_review"),
        ("residual_human_decision", "spec_approval"),
    ]
    assert spec_rev["bindings"]["policy_sha256"] and spec_rev["bindings"]["frozen_spec_sha256"]

    _record_review(tmp_path, "design", "REV-0001")
    assert main(["approve", "TASK-0001", "--type", "spec", "--actor", "po", "--reason", "ok"]) == 0
    capsys.readouterr()
    assert [
        i["category"] for i in _assert_advise(repo, capsys, "READY_TO_IMPLEMENT")["advice_items"]
    ] == ["continue_mechanical"]

    assert main(["begin", "TASK-0001", "--actor", "impl"]) == 0
    capsys.readouterr()
    assert [
        i["category"] for i in _assert_advise(repo, capsys, "IMPLEMENTING")["advice_items"]
    ] == ["continue_mechanical"]

    (repo / "unlisted.txt").write_text("oops\n", encoding="utf-8")
    assert any(
        i["category"] == "stop_out_of_scope"
        for i in _assert_advise(repo, capsys, "IMPLEMENTING")["advice_items"]
    )
    (repo / "unlisted.txt").unlink()

    (repo / "tracked.txt").write_text("updated\n", encoding="utf-8")
    run_git(repo, "add", "tracked.txt")
    run_git(
        repo,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@e.i",
        "commit",
        "-m",
        "implement tracked change",
    )
    assert main(["sync", "TASK-0001", "--actor", "impl"]) == 0
    capsys.readouterr()

    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan_builder(False))
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    capsys.readouterr()
    assert (
        _assert_advise(repo, capsys, "FAILED")["advice_items"][0]["category"] == "repair_in_scope"
    )

    assert main(["begin", "TASK-0001", "--actor", "impl", "--reason", "retry"]) == 0
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan_builder(True))
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    capsys.readouterr()
    wait_final = _assert_advise(repo, capsys, "WAITING_FOR_FINAL_REVIEW")
    assert [(i["category"], i["condition"]) for i in wait_final["advice_items"]] == [
        ("continue_mechanical", "implementation_review"),
        ("residual_human_decision", "code_approval"),
    ]

    resolve_task_path(repo, "TASK-0001", "review-package.md").write_text(
        REVIEW_PKG_TEXT, encoding="utf-8"
    )
    _record_review(tmp_path, "implementation", "REV-0002")
    assert main(["approve", "TASK-0001", "--type", "code", "--actor", "po", "--reason", "ok"]) == 0
    capsys.readouterr()
    fresh = _assert_advise(repo, capsys, "APPROVED_FOR_MERGE")
    assert fresh["native_constraints"]["gate_passed"] is True
    assert fresh["advice_items"][0]["category"] == "continue_mechanical"
    assert fresh["advice_items"][0]["condition"] == "external_merge"

    app_p = resolve_task_path(repo, "TASK-0001", "approvals.json")
    orig_app = json.loads(app_p.read_text(encoding="utf-8"))
    stale_app = deepcopy(orig_app)
    stale_app[-1]["subject_commit"] = "0" * 40
    atomic_write_json(app_p, stale_app)
    stale_rep = _assert_advise(repo, capsys, "APPROVED_FOR_MERGE")
    assert stale_rep["native_constraints"]["gate_passed"] is False
    assert any(i["category"] == "residual_human_decision" for i in stale_rep["advice_items"])
    atomic_write_json(app_p, orig_app)

    base_c, subj_c = fresh["bindings"]["base_commit"], fresh["bindings"]["subject_commit"]
    assert isinstance(base_c, str) and isinstance(subj_c, str)
    run_git(repo, "checkout", "-b", "merge-target", base_c)
    run_git(
        repo, "-c", "user.name=T", "-c", "user.email=t@e.i", "merge", "--no-ff", subj_c, "-m", "m"
    )
    merge_c = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "checkout", "main")
    assert (
        main(
            [
                "close",
                "TASK-0001",
                "--result",
                "merged",
                "--merge-commit",
                merge_c,
                "--actor",
                "int",
            ]
        )
        == 0
    )
    capsys.readouterr()
    merged = _assert_advise(repo, capsys, "MERGED")
    assert [(i["category"], i["condition"]) for i in merged["advice_items"]] == [
        ("continue_mechanical", "merged")
    ]


def test_advise_waiting_for_ask_and_blocked_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_repository(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert main(["start", "--objective", "ask and block", "--allow", "tracked.txt"]) == 0
    resolve_task_path(repo, "TASK-0001", "spec.md").write_text(SPEC_TEXT, encoding="utf-8")
    task_p = resolve_task_path(repo, "TASK-0001", "task.yaml")
    task = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(task, dict)
    task["decision_units"][0].update(_facts_dict("low", False, {"business_direction_count": 2}))
    atomic_write_yaml(task_p, task)
    assert main(["classify", "TASK-0001", "--actor", "p"]) == 0
    capsys.readouterr()

    ask_rep = _assert_advise(repo, capsys, "WAITING_FOR_ASK")
    assert [
        (i["category"], i["condition"], i["requires_human"]) for i in ask_rep["advice_items"]
    ] == [
        ("residual_human_decision", "ask_answer", True),
        ("continue_mechanical", "spec_frozen", False),
    ]

    assert (
        main(
            [
                "escalate",
                "TASK-0001",
                "--to",
                "BLOCK",
                "--reason-code",
                "verification_unavailable",
                "--impact",
                "offline",
                "--next-step",
                "restore",
                "--actor",
                "p",
            ]
        )
        == 0
    )
    capsys.readouterr()
    blk = _assert_advise(repo, capsys, "BLOCKED")
    assert (blk["advice_items"][0]["category"], blk["advice_items"][0]["condition"]) == (
        "repair_in_scope",
        "block_resolution",
    )


def test_advise_invalid_task_fails_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_repository(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert main(["advise", "TASK-9999", "--format", "json"]) == 1
    cap = capsys.readouterr()
    assert cap.out == "" and {"code", "message"} <= json.loads(cap.err).keys()
    assert not (repo / ".ai" / "tasks").exists()
