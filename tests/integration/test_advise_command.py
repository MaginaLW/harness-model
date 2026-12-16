"""Integration tests for the read-only non-scoring `aiflow advise` command."""

from __future__ import annotations

import json
import os
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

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
from tests.e2e.scenario_support import (
    base_unit,
    commit_git,
    create_test_repo,
    record_review_doc,
    review_package,
    snap_tree,
)

SPEC_TEXT = (
    "# Task Specification\n\n## 目标\nBounded change\n\n## 范围\n- tracked.txt\n\n"
    "## 非目标\n- None\n\n## 验收条件\n- Pass\n\n## 禁止动作\n- None\n\n"
    "## 错误行为\n- Fail closed\n\n## 回滚\n- Revert\n"
)


def _assert_advise(repo: Path, capsys: pytest.CaptureFixture[str], state: str) -> dict[str, Any]:
    before = snap_tree(repo / ".ai")
    assert main(["advise", "TASK-0001", "--format", "json"]) == 0
    j_out = capsys.readouterr().out
    assert main(["advise", "TASK-0001"]) == 0
    t_out = capsys.readouterr().out
    assert snap_tree(repo / ".ai") == before
    payload = json.loads(j_out)
    assert (
        payload["schema_version"],
        payload["design_version"],
        payload["mode"],
        payload["purpose"],
        payload["probability_status"],
    ) == (
        "1.0",
        "advisory-status-explanation-v0",
        "offline_advisory",
        "offline_status_explanation",
        "unestimated",
    )
    assert (
        payload["execution_allowed"],
        payload["permission_effect"],
        payload["ledger_effect"],
        payload["lifecycle_state"],
    ) == (False, "none", "none", state)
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


def _plan_builder(passed: bool) -> Any:
    def builder(_bundle: Any, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        run_dir = (
            ctx.ci_run_dir
            or (ctx.repository_root / ".ai/tasks" / ctx.task_id / "logs" / ctx.run_id)
        ).resolve()
        argv = (sys.executable, "-c", "print('ok')" if passed else "import sys; sys.exit(1)")
        chk = VerificationCheck(
            "smoke", level, argv, {}, ctx.repository_root.resolve(), 10, True, "exit_zero"
        )
        return VerificationPlan(
            level,
            run_dir,
            (chk,),
            (VerificationExecution("EXEC-001", argv, {}, chk.cwd, 10, ("smoke",)),),
            (),
            (),
            ctx.subject_commit,
        )

    return builder


def test_advise_across_review_lifecycle_and_deep_subdirectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_test_repo(tmp_path / "repo")
    deep = repo / "nested/sub"
    deep.mkdir(parents=True)
    monkeypatch.chdir(repo)

    assert main(["start", "--objective", "bounded review lifecycle", "--allow", "tracked.txt"]) == 0
    capsys.readouterr()
    new_rep = _assert_advise(repo, capsys, "NEW")
    assert [i["category"] for i in new_rep["advice_items"]] == ["continue_mechanical"] and new_rep[
        "bindings"
    ]["policy_sha256"] is None

    before = snap_tree(repo / ".ai")
    with monkeypatch.context() as mp:
        mp.chdir(deep)
        mp.setattr(os, "chdir", lambda *_a: pytest.fail("CLI must never chdir"))
        assert (
            main(["advise", "TASK-0001", "--format", "json"]) == 0
            and json.loads(capsys.readouterr().out) == new_rep
        )
        assert snap_tree(repo / ".ai") == before and Path.cwd() == deep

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
    assert (
        main(["classify", "TASK-0001", "--actor", "p"]) == 0
        and main(["freeze", "TASK-0001", "--actor", "p"]) == 0
    )
    capsys.readouterr()

    spec_rev = _assert_advise(repo, capsys, "WAITING_FOR_SPEC_REVIEW")
    assert [(i["category"], i["condition"]) for i in spec_rev["advice_items"]] == [
        ("continue_mechanical", "design_review"),
        ("residual_human_decision", "spec_approval"),
    ]
    assert spec_rev["bindings"]["policy_sha256"] and spec_rev["bindings"]["frozen_spec_sha256"]

    record_review_doc(repo, stage="design", review_id="REV-0001", actor="independent-reviewer")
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
    commit_git(repo, "implement tracked change", "tracked.txt")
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
        review_package(), encoding="utf-8"
    )
    record_review_doc(
        repo, stage="implementation", review_id="REV-0002", actor="independent-reviewer"
    )
    assert main(["approve", "TASK-0001", "--type", "code", "--actor", "po", "--reason", "ok"]) == 0
    capsys.readouterr()
    fresh = _assert_advise(repo, capsys, "APPROVED_FOR_MERGE")
    assert fresh["native_constraints"]["gate_passed"] is True and (
        fresh["advice_items"][0]["category"],
        fresh["advice_items"][0]["condition"],
    ) == ("continue_mechanical", "external_merge")

    app_p = resolve_task_path(repo, "TASK-0001", "approvals.json")
    orig_app = json.loads(app_p.read_text(encoding="utf-8"))
    stale_app = deepcopy(orig_app)
    stale_app[-1]["subject_commit"] = "0" * 40
    atomic_write_json(app_p, stale_app)
    stale_rep = _assert_advise(repo, capsys, "APPROVED_FOR_MERGE")
    assert stale_rep["native_constraints"]["gate_passed"] is False and any(
        i["category"] == "residual_human_decision" for i in stale_rep["advice_items"]
    )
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
    assert [
        (i["category"], i["condition"])
        for i in _assert_advise(repo, capsys, "MERGED")["advice_items"]
    ] == [("continue_mechanical", "merged")]


def test_advise_waiting_for_ask_blocked_and_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_test_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert (
        main(["advise", "TASK-9999", "--format", "json"]) == 1
        and {"code", "message"} <= json.loads(capsys.readouterr().err).keys()
    )
    assert main(["start", "--objective", "ask and block", "--allow", "tracked.txt"]) == 0
    resolve_task_path(repo, "TASK-0001", "spec.md").write_text(SPEC_TEXT, encoding="utf-8")
    task_p = resolve_task_path(repo, "TASK-0001", "task.yaml")
    task = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(task, dict)
    task["decision_units"][0] = base_unit(
        "TASK-0001",
        **_facts_dict(
            "low", False, {"business_direction_count": 2, "impact_scope": ["tracked.txt"]}
        ),
    )
    atomic_write_yaml(task_p, task)
    assert main(["classify", "TASK-0001", "--actor", "p"]) == 0
    capsys.readouterr()
    assert [
        (i["category"], i["condition"], i["requires_human"])
        for i in _assert_advise(repo, capsys, "WAITING_FOR_ASK")["advice_items"]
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


def test_advise_terminal_merged_after_branch_deleted_and_error_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from aiflow import advisory_service
    from aiflow.errors import AiflowError

    repo = create_test_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    run_git(repo, "checkout", "-b", "codex/merged-feature")

    assert main(["start", "--objective", "merged feature", "--allow", "tracked.txt"]) == 0
    resolve_task_path(repo, "TASK-0001", "spec.md").write_text(SPEC_TEXT, encoding="utf-8")
    facts_p = tmp_path / "facts.json"
    facts_p.write_text(json.dumps(_facts_dict("low", False)), encoding="utf-8")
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
    assert main(["begin", "TASK-0001", "--actor", "impl"]) == 0
    (repo / "tracked.txt").write_text("feature change\n", encoding="utf-8")
    feat_sha = commit_git(repo, "feature commit", "tracked.txt")
    assert main(["sync", "TASK-0001", "--actor", "impl"]) == 0
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan_builder(True))
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0

    run_git(repo, "checkout", "main")
    run_git(
        repo,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@e.i",
        "merge",
        "--no-ff",
        feat_sha,
        "-m",
        "merge feature",
    )
    merge_sha = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "branch", "-D", "codex/merged-feature")
    assert (
        main(
            [
                "close",
                "TASK-0001",
                "--result",
                "merged",
                "--merge-commit",
                merge_sha,
                "--actor",
                "int",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # Even with an unrelated untracked file on main, terminal MERGED emits no false out-of-scope.
    (repo / "unrelated-note.txt").write_text("local\n", encoding="utf-8")
    assert main(["advise", "TASK-0001", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "native_constraints" in payload
    assert [(i["category"], i["condition"]) for i in payload["advice_items"]] == [
        ("continue_mechanical", "merged")
    ]
    assert merge_sha[:12] in payload["advice_items"][0]["reason"]

    assert main(["advise", "TASK-0001"]) == 0
    text_out = capsys.readouterr().out
    assert "Gate: HISTORICAL (terminal MERGED)" in text_out
    assert "Gate: REJECT" not in text_out
    assert "stop_out_of_scope" not in text_out
    (repo / "unrelated-note.txt").unlink()

    # Gate evaluation failure on MERGED must remain visible (never masked as HISTORICAL).
    def _gate_boom(*_a: object, **_kw: object) -> Any:
        raise AiflowError("gate broken", code="GATE_EVALUATION_FAILED")

    with monkeypatch.context() as mp:
        mp.setattr(advisory_service, "evaluate_gate", _gate_boom)
        assert main(["advise", "TASK-0001", "--format", "json"]) == 0
        err_payload = json.loads(capsys.readouterr().out)
        assert err_payload["native_constraints"]["gate_passed"] is None
        assert any(
            i["condition"] == "gate_evaluation_unavailable" for i in err_payload["advice_items"]
        )
        assert main(["advise", "TASK-0001"]) == 0
        err_text = capsys.readouterr().out
        assert "Gate: NOT_EVALUATED" in err_text
        assert "Gate: HISTORICAL" not in err_text

    # Non-empty missing_conditions on MERGED must run advise_task() visibly without masking Gate.
    from dataclasses import replace as dc_replace

    orig_sum = advisory_service.summarize_task(repo, "TASK-0001")
    with monkeypatch.context() as mp:
        mp.setattr(
            advisory_service,
            "summarize_task",
            lambda *_a, **_kw: dc_replace(orig_sum, missing_conditions=("finalization",)),
        )
        assert main(["advise", "TASK-0001", "--format", "json"]) == 0
        miss_payload = json.loads(capsys.readouterr().out)
        assert any(i["condition"] == "finalization" for i in miss_payload["advice_items"])
        assert main(["advise", "TASK-0001"]) == 0
        missing_text = capsys.readouterr().out
        assert "Gate: REJECT" in missing_text and "Gate: HISTORICAL" not in missing_text

    # Helper stops at the latest merge_recorded event rather than falling back to an older SHA.
    assert (
        advisory_service._merged_commit(
            [
                {"event_type": "merge_recorded", "payload": {"merge_commit": "b" * 40}},
                {"event_type": "merge_recorded", "payload": {}},
            ]
        )
        is None
    )


def test_advise_issue_293_unstarted_verification_drift_and_rec11_contrast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_test_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert main(["start", "--objective", "issue 293 repro", "--allow", "tracked.txt"]) == 0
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
    record_review_doc(repo, stage="design", review_id="REV-0001", actor="independent-reviewer")
    assert main(["approve", "TASK-0001", "--type", "spec", "--actor", "po", "--reason", "ok"]) == 0
    assert main(["begin", "TASK-0001", "--actor", "impl"]) == 0
    capsys.readouterr()

    # Repro 1 (IMPLEMENTING): edit file -> dirty -> committed unsynced -> synced without verify;
    # no conflicting legacy implementation_result / subject_sync verify advice leaks.
    (repo / "tracked.txt").write_text("edit-1\n", encoding="utf-8")
    r_dirty = _assert_advise(repo, capsys, "IMPLEMENTING")
    assert (
        r_dirty["native_constraints"]["verification_run_state"] == "not_started"
        and r_dirty["native_constraints"]["verification_drift_reason"]
        == "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE"
        and [i["condition"] for i in r_dirty["advice_items"]] == ["verification_not_started"]
    )

    commit_git(repo, "edit 1", "tracked.txt")
    r_unsynced = _assert_advise(repo, capsys, "IMPLEMENTING")
    assert r_unsynced["native_constraints"][
        "verification_drift_reason"
    ] == "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT" and [
        i["condition"] for i in r_unsynced["advice_items"]
    ] == ["verification_not_started"]

    assert main(["sync", "TASK-0001", "--actor", "impl"]) == 0
    capsys.readouterr()
    r_synced = _assert_advise(repo, capsys, "IMPLEMENTING")
    assert r_synced["native_constraints"][
        "verification_drift_reason"
    ] == "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT" and [
        i["condition"] for i in r_synced["advice_items"]
    ] == ["verification_not_started"]

    # Complete Round 1 verify -> WAITING_FOR_FINAL_REVIEW (passed)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan_builder(True))
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    capsys.readouterr()
    r_pass = _assert_advise(repo, capsys, "WAITING_FOR_FINAL_REVIEW")
    assert (
        r_pass["native_constraints"]["verification_run_state"] == "passed"
        and r_pass["native_constraints"]["verification_drift_reason"] is None
    )

    # Repro 2 (WAITING_FOR_FINAL_REVIEW Round-2 edit): dirty -> unsynced -> synced without verify
    (repo / "tracked.txt").write_text("edit-2\n", encoding="utf-8")
    r2_dirty = _assert_advise(repo, capsys, "WAITING_FOR_FINAL_REVIEW")
    assert (
        r2_dirty["native_constraints"]["verification_run_state"] == "not_started"
        and r2_dirty["native_constraints"]["verification_drift_reason"]
        == "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE"
    )
    commit_git(repo, "edit 2", "tracked.txt")
    r2_unsynced = _assert_advise(repo, capsys, "WAITING_FOR_FINAL_REVIEW")
    assert (
        r2_unsynced["native_constraints"]["verification_drift_reason"]
        == "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT"
    )
    assert main(["sync", "TASK-0001", "--actor", "impl"]) == 0
    capsys.readouterr()
    r2_synced = _assert_advise(repo, capsys, "WAITING_FOR_FINAL_REVIEW")
    assert (
        r2_synced["native_constraints"]["verification_drift_reason"]
        == "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
    )

    # Contrast with REC-11 (VERIFYING): active/interrupted run reports verifying, no drift.
    from aiflow.task_service import load_task_record

    verification_service._start_local_verification(
        repo, "TASK-0001", load_task_record(repo, "TASK-0001"), "verifier"
    )
    r_ver = _assert_advise(repo, capsys, "VERIFYING")
    assert (
        r_ver["native_constraints"]["verification_run_state"] == "verifying"
        and r_ver["native_constraints"]["verification_drift_reason"] is None
        and not any(i["condition"] == "verification_not_started" for i in r_ver["advice_items"])
    )

    # Staged renames from out-of-scope sources (including cache-named tracked files like .coverage
    # and pkg/a.pyc) to allowed destination must emit stop_out_of_scope and suppress actionable
    # drift/verify advice using the single StatusSummary snapshot (no second Git reread).
    from aiflow import advisory_service, status_service
    from aiflow.errors import AiflowError

    for idx, src_rel in enumerate(("tracked.txt", ".coverage", "pkg/a.pyc")):
        r_ren = create_test_repo(tmp_path / f"repo-rename-{idx}")
        if src_rel != "tracked.txt":
            sp = r_ren / src_rel
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text("tracked cache-named file\n", encoding="utf-8")
            run_git(r_ren, "add", "-f", src_rel)
            run_git(
                r_ren,
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@e.i",
                "commit",
                "-m",
                f"add {src_rel}",
            )
        monkeypatch.chdir(r_ren)
        assert main(["start", "--objective", "rename oos", "--allow", "renamed.txt"]) == 0
        resolve_task_path(r_ren, "TASK-0001", "spec.md").write_text(
            SPEC_TEXT.replace("tracked.txt", "renamed.txt"), encoding="utf-8"
        )
        f_ren = tmp_path / f"facts-ren-{idx}.json"
        f_ren.write_text(json.dumps(_facts_dict("low", False)), encoding="utf-8")
        assert (
            main(
                [
                    "facts",
                    "TASK-0001",
                    "--decision-unit",
                    "DU-001",
                    "--input",
                    str(f_ren),
                    "--actor",
                    "p",
                ]
            )
            == 0
        )
        assert main(["classify", "TASK-0001", "--actor", "p"]) == 0
        assert main(["freeze", "TASK-0001", "--actor", "p"]) == 0
        assert main(["begin", "TASK-0001", "--actor", "impl"]) == 0
        run_git(r_ren, "mv", "-f", src_rel, "renamed.txt")
        capsys.readouterr()
        assert not hasattr(advisory_service, "collect_git_context")
        assert not hasattr(advisory_service, "load_policy_bundle")
        ren_rep = _assert_advise(r_ren, capsys, "IMPLEMENTING")
        ren_conds = [i["condition"] for i in ren_rep["advice_items"]]
        assert (
            "worktree_dirty_out_of_scope" in ren_conds
            and "verification_not_started" not in ren_conds
            and "implementation_result" not in ren_conds
        )
        if idx == 0:
            with monkeypatch.context() as mp:
                mp.setattr(
                    status_service,
                    "collect_git_context",
                    lambda *_a, **_kw: (_ for _ in ()).throw(
                        AiflowError("git failed", code="GIT_CONTEXT_FAILED")
                    ),
                )
                assert main(["advise", "TASK-0001", "--format", "json"]) == 1
                capsys.readouterr()
        elif idx == 1:
            # Policy read failure during drift must fail closed as retain_unknown (no verify cmd).
            run_git(r_ren, "reset", "--hard", "HEAD")
            (r_ren / "renamed.txt").write_text("in-scope\n", encoding="utf-8")
            with monkeypatch.context() as mp:
                mp.setattr(
                    status_service,
                    "load_policy_bundle",
                    lambda *_a, **_kw: (_ for _ in ()).throw(
                        AiflowError("policy failed", code="POLICY_READ_FAILED")
                    ),
                )
                pk_rep = _assert_advise(r_ren, capsys, "IMPLEMENTING")
                pk_conds = [i["condition"] for i in pk_rep["advice_items"]]
                assert (
                    "verification_policy_unavailable" in pk_conds
                    and "verification_not_started" not in pk_conds
                    and all(
                        "aiflow verify" not in i["suggested_next_step"]
                        for i in pk_rep["advice_items"]
                    )
                )
            # Escaping symlink at an allowed path must emit stop_out_of_scope (no commit/verify).
            outside_target = tmp_path / "outside-escape-target.txt"
            outside_target.write_text("outside\n", encoding="utf-8")
            (r_ren / "renamed.txt").unlink()
            try:
                (r_ren / "renamed.txt").symlink_to(outside_target)
            except OSError:
                pass
            else:
                sym_rep = _assert_advise(r_ren, capsys, "IMPLEMENTING")
                sym_conds = [i["condition"] for i in sym_rep["advice_items"]]
                assert (
                    "worktree_dirty_out_of_scope" in sym_conds
                    and "verification_not_started" not in sym_conds
                    and "implementation_result" not in sym_conds
                )
        elif idx == 2:
            # RF-011: Committed out-of-scope rename + task-only dirty file in IMPLEMENTING & FAILED
            # must emit committed_scope_out_of_scope and suppress sync/begin/verify.
            run_git(
                r_ren,
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@e.i",
                "commit",
                "-m",
                "commit out-of-scope rename",
            )
            resolve_task_path(r_ren, "TASK-0001", "note.md").write_text("task\n", encoding="utf-8")
            coos_impl = _assert_advise(r_ren, capsys, "IMPLEMENTING")
            impl_conds = [i["condition"] for i in coos_impl["advice_items"]]
            assert (
                "committed_scope_out_of_scope" in impl_conds
                and "verification_not_started" not in impl_conds
                and all(
                    "aiflow verify" not in i["suggested_next_step"]
                    and "aiflow sync" not in i["suggested_next_step"]
                    for i in coos_impl["advice_items"]
                )
            )
            # RF-010 non-drift IMPLEMENTING POLICY_READ_FAILED + RF-011 FAILED committed rename +
            # RF-004 APPROVED_FOR_MERGE unknown-dirty integration checks.
            run_git(r_ren, "reset", "--hard", "HEAD~1")
            resolve_task_path(r_ren, "TASK-0001", "note.md").unlink()
            with monkeypatch.context() as mp:
                mp.setattr(
                    status_service,
                    "load_policy_bundle",
                    lambda *_a, **_kw: (_ for _ in ()).throw(
                        AiflowError("policy failed", code="POLICY_READ_FAILED")
                    ),
                )
                nd_pk = _assert_advise(r_ren, capsys, "IMPLEMENTING")
                assert (
                    nd_pk["native_constraints"]["verification_run_state"] == "no_changes"
                    and "verification_policy_unavailable"
                    in [i["condition"] for i in nd_pk["advice_items"]]
                    and all(
                        "aiflow verify" not in i["suggested_next_step"]
                        for i in nd_pk["advice_items"]
                    )
                )
            (r_ren / "renamed.txt").write_text("ok\n", encoding="utf-8")
            commit_git(r_ren, "add allowed file", "renamed.txt")
            assert main(["sync", "TASK-0001", "--actor", "impl"]) == 0
            monkeypatch.setattr(
                verification_service, "parse_verification_plan", _plan_builder(False)
            )
            assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
            run_git(r_ren, "mv", "-f", src_rel, "renamed.txt")
            run_git(
                r_ren,
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@e.i",
                "commit",
                "-m",
                "commit out-of-scope rename after fail",
            )
            resolve_task_path(r_ren, "TASK-0001", "note.md").write_text("task\n", encoding="utf-8")
            capsys.readouterr()
            coos_fail = _assert_advise(r_ren, capsys, "FAILED")
            fail_conds = [i["condition"] for i in coos_fail["advice_items"]]
            assert (
                "committed_scope_out_of_scope" in fail_conds
                and "verification_not_started" not in fail_conds
                and all(
                    "aiflow begin" not in i["suggested_next_step"]
                    and "aiflow verify" not in i["suggested_next_step"]
                    for i in coos_fail["advice_items"]
                )
            )
            run_git(r_ren, "reset", "--hard", "HEAD~1")
            resolve_task_path(r_ren, "TASK-0001", "note.md").unlink()
            assert main(["begin", "TASK-0001", "--actor", "impl", "--reason", "retry"]) == 0
            monkeypatch.setattr(
                verification_service, "parse_verification_plan", _plan_builder(True)
            )
            assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
            run_git(r_ren, "mv", "-f", src_rel, "renamed.txt")
            capsys.readouterr()
            app_ren = _assert_advise(r_ren, capsys, "APPROVED_FOR_MERGE")
            app_conds = [i["condition"] for i in app_ren["advice_items"]]
            assert (
                "worktree_dirty_out_of_scope" in app_conds
                and "reverification" not in app_conds
                and "verification_not_started" not in app_conds
                and all(
                    "aiflow verify" not in i["suggested_next_step"] for i in app_ren["advice_items"]
                )
            )
            # RF-004: APPROVED_FOR_MERGE with unknown dirty paths integration check.
            from dataclasses import replace as dc_replace

            real_ctx = status_service.collect_git_context(r_ren)
            unk_ctx = dc_replace(
                real_ctx, worktree_dirty=True, dirty_paths=(), worktree_scope_paths=()
            )
            with monkeypatch.context() as mp:
                mp.setattr(status_service, "collect_git_context", lambda *_a, **_kw: unk_ctx)
                app_unk_rep = _assert_advise(r_ren, capsys, "APPROVED_FOR_MERGE")
                app_unk_conds = [i["condition"] for i in app_unk_rep["advice_items"]]
                assert (
                    "worktree_dirty_paths_unknown" in app_unk_conds
                    and "reverification" not in app_unk_conds
                    and "verification_not_started" not in app_unk_conds
                    and all(
                        "aiflow verify" not in i["suggested_next_step"]
                        for i in app_unk_rep["advice_items"]
                    )
                )

    # RF-011: subject..HEAD modifying ONLY another task's explicitly allowed .ai/tasks/<OTHER>/**
    # ledger is unsynchronizable (VERIFY_SCOPE_EXCEEDED); advise must block sync/begin/verify.
    r_other = create_test_repo(tmp_path / "repo-other-task-ledger")
    monkeypatch.chdir(r_other)
    assert main(["start", "--objective", "other ledger", "--allow", ".ai/tasks/TASK-0002/**"]) == 0
    resolve_task_path(r_other, "TASK-0001", "spec.md").write_text(
        SPEC_TEXT.replace("tracked.txt", ".ai/tasks/TASK-0002/**"), encoding="utf-8"
    )
    f_oth = tmp_path / "facts-oth.json"
    f_oth.write_text(json.dumps(_facts_dict("low", False)), encoding="utf-8")
    assert (
        main(
            [
                "facts",
                "TASK-0001",
                "--decision-unit",
                "DU-001",
                "--input",
                str(f_oth),
                "--actor",
                "p",
            ]
        )
        == 0
    )
    assert main(["classify", "TASK-0001", "--actor", "p"]) == 0
    assert main(["freeze", "TASK-0001", "--actor", "p"]) == 0
    record_review_doc(r_other, stage="design", review_id="REV-0001", actor="independent-reviewer")
    assert main(["approve", "TASK-0001", "--type", "spec", "--actor", "po", "--reason", "ok"]) == 0
    assert main(["begin", "TASK-0001", "--actor", "impl"]) == 0
    other_ledger = r_other / ".ai/tasks/TASK-0002/task.yaml"
    other_ledger.parent.mkdir(parents=True, exist_ok=True)
    other_ledger.write_text("schema_version: '1.0'\n# edited\n", encoding="utf-8")
    capsys.readouterr()
    # Before commit (dirty worktree) in IMPLEMENTING: distinct subject_sync_ineligible
    oth_impl_dirty = _assert_advise(r_other, capsys, "IMPLEMENTING")
    assert [(i["category"], i["condition"]) for i in oth_impl_dirty["advice_items"]] == [
        ("repair_in_scope", "subject_sync_ineligible")
    ]
    assert all(
        "aiflow sync" not in i["suggested_next_step"]
        and "aiflow verify" not in i["suggested_next_step"]
        for i in oth_impl_dirty["advice_items"]
    )
    # After commit (subject..HEAD + task-only dirty file) in IMPLEMENTING:
    commit_git(r_other, "edit other task ledger only", ".ai/tasks/TASK-0002/task.yaml")
    resolve_task_path(r_other, "TASK-0001", "note.md").write_text("task\n", encoding="utf-8")
    capsys.readouterr()
    oth_impl = _assert_advise(r_other, capsys, "IMPLEMENTING")
    assert [(i["category"], i["condition"]) for i in oth_impl["advice_items"]] == [
        ("repair_in_scope", "subject_sync_ineligible")
    ]
    run_git(r_other, "reset", "--hard", "HEAD~1")
    resolve_task_path(r_other, "TASK-0001", "note.md").unlink()
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan_builder(False))
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    other_ledger.parent.mkdir(parents=True, exist_ok=True)
    other_ledger.write_text("schema_version: '1.0'\n# edited after fail\n", encoding="utf-8")
    capsys.readouterr()
    # Before commit (dirty worktree) in FAILED:
    oth_fail_dirty = _assert_advise(r_other, capsys, "FAILED")
    assert [(i["category"], i["condition"]) for i in oth_fail_dirty["advice_items"]] == [
        ("repair_in_scope", "subject_sync_ineligible")
    ]
    assert all(
        "aiflow begin" not in i["suggested_next_step"]
        and "aiflow verify" not in i["suggested_next_step"]
        for i in oth_fail_dirty["advice_items"]
    )
    # After commit in FAILED:
    commit_git(r_other, "edit other task ledger after fail", ".ai/tasks/TASK-0002/task.yaml")
    resolve_task_path(r_other, "TASK-0001", "note.md").write_text("task\n", encoding="utf-8")
    capsys.readouterr()
    oth_fail = _assert_advise(r_other, capsys, "FAILED")
    assert [(i["category"], i["condition"]) for i in oth_fail["advice_items"]] == [
        ("repair_in_scope", "subject_sync_ineligible")
    ]

    # RF-011 mixed-revert cancellation: commit allowed source + other-task ledger without syncing,
    # then restore source in worktree to subject_commit version -> net diff contains only other
    # ledger -> advise must emit subject_sync_ineligible in both IMPLEMENTING and FAILED.
    r_mix = create_test_repo(tmp_path / "repo-mixed-cancel")
    orig_tracked = (r_mix / "tracked.txt").read_text(encoding="utf-8")
    monkeypatch.chdir(r_mix)
    assert (
        main(
            [
                "start",
                "--objective",
                "mixed revert cancel",
                "--allow",
                "tracked.txt",
                "--allow",
                ".ai/tasks/TASK-0002/**",
            ]
        )
        == 0
    )
    resolve_task_path(r_mix, "TASK-0001", "spec.md").write_text(SPEC_TEXT, encoding="utf-8")
    f_mix = tmp_path / "facts-mix.json"
    f_mix.write_text(json.dumps(_facts_dict("low", False)), encoding="utf-8")
    assert (
        main(
            [
                "facts",
                "TASK-0001",
                "--decision-unit",
                "DU-001",
                "--input",
                str(f_mix),
                "--actor",
                "p",
            ]
        )
        == 0
    )
    assert main(["classify", "TASK-0001", "--actor", "p"]) == 0
    assert main(["freeze", "TASK-0001", "--actor", "p"]) == 0
    record_review_doc(r_mix, stage="design", review_id="REV-0001", actor="independent-reviewer")
    assert main(["approve", "TASK-0001", "--type", "spec", "--actor", "po", "--reason", "ok"]) == 0
    assert main(["begin", "TASK-0001", "--actor", "impl"]) == 0

    def _commit_mixed(tag: str) -> None:
        (r_mix / "tracked.txt").write_text(f"source-{tag}\n", encoding="utf-8")
        oth = r_mix / ".ai/tasks/TASK-0002/task.yaml"
        oth.parent.mkdir(parents=True, exist_ok=True)
        oth.write_text(f"schema_version: '1.0'\n# {tag}\n", encoding="utf-8")
        run_git(r_mix, "add", "tracked.txt", ".ai/tasks/TASK-0002/task.yaml")
        run_git(
            r_mix,
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@e.i",
            "commit",
            "-m",
            f"mixed {tag}",
        )

    # IMPLEMENTING: non-canceling dirty edit still sync-eligible; restoring tracked.txt cancels it.
    _commit_mixed("impl")
    (r_mix / "tracked.txt").write_text("still-modified\n", encoding="utf-8")
    capsys.readouterr()
    mix_keep = _assert_advise(r_mix, capsys, "IMPLEMENTING")
    assert [i["condition"] for i in mix_keep["advice_items"]] == ["verification_not_started"]
    assert (
        "confirm `subject_commit` advances to HEAD"
        in (mix_keep["advice_items"][0]["suggested_next_step"])
    )
    (r_mix / "tracked.txt").write_text(orig_tracked, encoding="utf-8")
    capsys.readouterr()
    mix_cancel_impl = _assert_advise(r_mix, capsys, "IMPLEMENTING")
    assert [(i["category"], i["condition"]) for i in mix_cancel_impl["advice_items"]] == [
        ("repair_in_scope", "subject_sync_ineligible")
    ]
    assert all(
        "aiflow sync" not in i["suggested_next_step"]
        and "aiflow verify" not in i["suggested_next_step"]
        for i in mix_cancel_impl["advice_items"]
    )

    # FAILED: same mixed-revert cancellation must also block sync/begin/verify.
    run_git(r_mix, "reset", "--hard", "HEAD~1")
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan_builder(False))
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    _commit_mixed("failed")
    (r_mix / "tracked.txt").write_text(orig_tracked, encoding="utf-8")
    capsys.readouterr()
    mix_cancel_fail = _assert_advise(r_mix, capsys, "FAILED")
    assert [(i["category"], i["condition"]) for i in mix_cancel_fail["advice_items"]] == [
        ("repair_in_scope", "subject_sync_ineligible")
    ]
    assert all(
        "aiflow begin" not in i["suggested_next_step"]
        and "aiflow verify" not in i["suggested_next_step"]
        for i in mix_cancel_fail["advice_items"]
    )

    # REV-0014 RF-011/RF-012/RF-013: deleted-restored unstaged cancellation, bound-HEAD MM
    # cancellation, and full-revert empty net diff in both IMPLEMENTING and FAILED.
    def _commit_del_mixed(tag: str) -> None:
        run_git(r_mix, "rm", "tracked.txt")
        oth = r_mix / ".ai/tasks/TASK-0002/task.yaml"
        oth.parent.mkdir(parents=True, exist_ok=True)
        oth.write_text(f"schema_version: '1.0'\n# del-{tag}\n", encoding="utf-8")
        run_git(r_mix, "add", ".ai/tasks/TASK-0002/task.yaml")
        run_git(
            r_mix,
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@e.i",
            "commit",
            "-m",
            f"del mixed {tag}",
        )

    def _assert_rev14_cases(state: str, tag: str) -> None:
        # RF-011: commit deletion of tracked.txt + other-task ledger, then restore tracked.txt
        # unchanged (unstaged) -> subject_sync_ineligible; modify restored file -> sync-eligible.
        _commit_del_mixed(tag)
        (r_mix / "tracked.txt").write_text(orig_tracked, encoding="utf-8")
        capsys.readouterr()
        del_cancel = _assert_advise(r_mix, capsys, state)
        assert [(i["category"], i["condition"]) for i in del_cancel["advice_items"]] == [
            ("repair_in_scope", "subject_sync_ineligible")
        ]
        (r_mix / "tracked.txt").write_text("modified-restored\n", encoding="utf-8")
        capsys.readouterr()
        del_keep = _assert_advise(r_mix, capsys, state)
        assert [i["condition"] for i in del_keep["advice_items"]] == ["verification_not_started"]
        run_git(r_mix, "reset", "--hard", "HEAD~1")
        if (r_mix / ".ai/tasks/TASK-0002/task.yaml").exists():
            (r_mix / ".ai/tasks/TASK-0002/task.yaml").unlink()

        # RF-012: bound HEAD == subject_commit with staged edit + restored working copy (MM)
        # alongside other-task ledger -> subject_sync_ineligible.
        (r_mix / "tracked.txt").write_text(f"staged-{tag}\n", encoding="utf-8")
        run_git(r_mix, "add", "tracked.txt")
        (r_mix / "tracked.txt").write_text(orig_tracked, encoding="utf-8")
        oth = r_mix / ".ai/tasks/TASK-0002/task.yaml"
        oth.parent.mkdir(parents=True, exist_ok=True)
        oth.write_text(f"schema_version: '1.0'\n# mm-{tag}\n", encoding="utf-8")
        capsys.readouterr()
        mm_rep = _assert_advise(r_mix, capsys, state)
        assert [(i["category"], i["condition"]) for i in mm_rep["advice_items"]] == [
            ("repair_in_scope", "subject_sync_ineligible")
        ]
        run_git(r_mix, "reset", "--hard", "HEAD")
        oth.unlink()

        # RF-013: full revert of unsynced mixed commit -> empty net non-governance diff ->
        # revert-and-reassess guidance (no demand that subject_commit advance to HEAD).
        _commit_mixed(f"fullrev-{tag}")
        (r_mix / "tracked.txt").write_text(orig_tracked, encoding="utf-8")
        (r_mix / ".ai/tasks/TASK-0002/task.yaml").unlink()
        capsys.readouterr()
        fr_rep = _assert_advise(r_mix, capsys, state)
        assert [i["condition"] for i in fr_rep["advice_items"]] == ["verification_not_started"]
        fr_step = fr_rep["advice_items"][0]["suggested_next_step"]
        assert (
            "aiflow status TASK-0001" in fr_step
            and "aiflow advise TASK-0001" in fr_step
            and "confirm `subject_commit` advances to HEAD" not in fr_step
            and "aiflow verify" not in fr_step
        )
        run_git(r_mix, "reset", "--hard", "HEAD~1")

    # Run REV-0014 cases in FAILED first (current state), then re-enter IMPLEMENTING and re-run.
    run_git(r_mix, "reset", "--hard", "HEAD~1")
    _assert_rev14_cases("FAILED", "failed")
    assert main(["begin", "TASK-0001", "--actor", "impl", "--reason", "retry rev14"]) == 0
    _assert_rev14_cases("IMPLEMENTING", "impl")
