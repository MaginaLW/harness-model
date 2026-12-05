"""Review-package and pure approval preparation tests."""

from __future__ import annotations

import pytest

import aiflow.approval as approval
import aiflow.mutation_evidence as mutation_evidence
from aiflow.approval import (
    ApprovalContext,
    approval_is_current,
    canonical_action_sha256,
    prepare_approval,
    validate_action_file,
)
from aiflow.errors import ContractError, StateTransitionError
from aiflow.review import assess_review_package, validate_review_package

NOW, LATER, HASH, COMMIT = "2026-08-21T01:00:00Z", "2026-08-22T01:00:00Z", "a" * 64, "b" * 40


def package(rec: str = "APPROVE") -> str:
    return (
        f"# Review Package\n\n## 审核目标\n\n决定。\n\n## 背景\n\n最小。\n\n"
        f"## 代码地图\n\n`src/aiflow/module.py`。\n\n## 语义变更\n\n检查。\n\n"
        f"## 风险\n\n输入无效时拒绝。\n\n## 证据\n\n- 已验证：`pytest`。\n- 未验证：生产。\n\n"
        f"## 审核问题\n\n- 是否满足规格？\n\n## 推荐结论\n\n{rec}\n"
    )


def context(state: str = "WAITING_FOR_SPEC_REVIEW", **ch: object) -> ApprovalContext:
    return ApprovalContext(
        **{
            "task_id": "TASK-0001",
            "decision_unit_id": "DU-001",
            "task_state": state,
            "spec_sha256": HASH,
            "policy_sha256": HASH,
            "base_commit": COMMIT,
            "subject_commit": COMMIT,
            **ch,
        }
    )  # type: ignore[arg-type]


def action_file(**ch: object) -> dict[str, object]:
    return {
        "action_type": "notify",
        "target": "issue-123",
        "parameter_summary": "one notification",
        "subject_commit": COMMIT,
        "conditions": ["review approved"],
        "expires_at": LATER,
        "single_use": True,
        **ch,
    }


def test_complete_review_package_has_valid_recommendation() -> None:
    a = assess_review_package(package("APPROVE_WITH_CONDITIONS"))
    assert a.valid is True and a.recommendation == "APPROVE_WITH_CONDITIONS"


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (package().replace("## 风险\n\n输入无效时拒绝。\n\n", ""), "REVIEW_SECTION_MISSING"),
        (package().replace("已验证", "已经检查"), "REVIEW_EVIDENCE_VERIFIED_MISSING"),
        (package().replace("未验证", "待检查"), "REVIEW_EVIDENCE_UNVERIFIED_MISSING"),
        (package("MAYBE"), "REVIEW_RECOMMENDATION_INVALID"),
        (package().replace("- 是否满足规格？", "请审核上述内容"), "REVIEW_QUESTION_MISSING"),
    ],
)
def test_review_package_reports_stable_issues(content: str, code: str) -> None:
    assert code in {i.code for i in assess_review_package(content).issues}
    with pytest.raises(ContractError) as err:
        validate_review_package(content)
    assert err.value.code == "REVIEW_PACKAGE_INVALID"


def test_spec_code_and_action_approvals(tmp_path: object, monkeypatch: pytest.MonkeyPatch) -> None:
    prep = prepare_approval(
        approval_type="spec",
        context=context(),
        actor="reviewer",
        reason="meets direction",
        approved_at=NOW,
    )
    assert approval_is_current(prep.record, context()) and not approval_is_current(
        prep.record, context(spec_sha256="c" * 64)
    )
    for atype, ctx, kwargs, exc_t, code in [
        (
            "spec",
            context("WAITING_FOR_SPEC_REVIEW"),
            {"authorization_mode": "unknown"},
            ContractError,
            "APPROVAL_AUTHORIZATION_MODE_INVALID",
        ),
        (
            "code",
            context("WAITING_FOR_FINAL_REVIEW"),
            {"review_package": package()},
            ContractError,
            "CODE_EVIDENCE_STALE",
        ),
        ("spec", context("READY_TO_IMPLEMENT"), {}, StateTransitionError, "APPROVAL_STATE_INVALID"),
    ]:
        with pytest.raises(exc_t) as err:
            prepare_approval(
                approval_type=atype,
                context=ctx,
                actor="reviewer",
                reason="ok",
                approved_at=NOW,
                **kwargs,
            )  # type: ignore[arg-type]
        assert err.value.code == code
    assert (
        prepare_approval(
            approval_type="code",
            context=context("WAITING_FOR_FINAL_REVIEW"),
            actor="reviewer",
            reason="ok",
            approved_at=NOW,
            review_package=package(),
            evidence_current=True,
            worktree_governance_only=True,
        ).record["approval_type"]
        == "code"
    )
    assert (
        validate_action_file(action_file(), subject_commit=COMMIT, now=NOW)["parameter_summary"]
        == "one notification"
    )
    for bad, code in [
        (action_file(single_use=False), "ACTION_SINGLE_USE_REQUIRED"),
        (action_file(expires_at=NOW), "ACTION_APPROVAL_EXPIRED"),
        (action_file(decision_unit_id="invalid"), "ACTION_FILE_INVALID"),
        (action_file(classification_input_sha256="not-a-digest"), "ACTION_FILE_INVALID"),
    ]:
        with pytest.raises(ContractError) as err:
            validate_action_file(bad, subject_commit=COMMIT, now=NOW)
        assert err.value.code == code
    with pytest.raises(ContractError) as cerr:
        canonical_action_sha256({"invalid": object()})
    assert cerr.value.code == "ACTION_FILE_INVALID"
    sent = object()
    monkeypatch.setattr(mutation_evidence, "consume_targeted_mutation_evidence", lambda *_a: sent)
    assert approval.consume_targeted_mutation_evidence(tmp_path, "TASK-0001", {}) is sent  # type: ignore[arg-type]
    ap_act = prepare_approval(
        approval_type="action",
        context=context(),
        actor="reviewer",
        reason="ok",
        approved_at=NOW,
        action_file=action_file(),
    )
    sha = ap_act.record["action_sha256"]
    assert (
        ap_act.record["approval_type"] == "action"
        and ap_act.action
        and ap_act.action["target"] == "issue-123"
    )
    assert (
        isinstance(sha, str)
        and approval_is_current(ap_act.record, context(action_sha256=sha), now=NOW)
        and not approval_is_current(ap_act.record, context(action_sha256=sha), now=LATER)
    )
