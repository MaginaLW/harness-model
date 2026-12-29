from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
from test_advise_command import _assert_advise
from test_approve_command import _record_review, review_package
from test_gate_command import _build_gate_seed, _prepare_gate
from test_start_command import create_repository
from test_status_command import _approve_current_review_implementation, _prepare_native_v2

from aiflow import advisory_service, cli, status_service, verification_service
from aiflow import approval as approval_service
from aiflow import gate as gate_service
from aiflow.gate import GateFacts, evaluate_gate, evaluate_gate_facts
from aiflow.mutation_evidence import TargetedMutationFacts
from aiflow.review_service import resolve_review_finding
from aiflow.status_service import summarize_task
from aiflow.storage import atomic_write_json, read_task_json, resolve_task_path
from tests.e2e.scenario_support import record_review_doc, snap_tree
from tools.ci import resolve_task

TABLE = Path(__file__).resolve().parents[2] / "tests/fixtures/parity/decision-table.json"
_PASSING_GATE_PROOFS: dict[str, bool] = {
    "repository_current": True,
    "scope_current": True,
    "classification_current": True,
    "specification_current": True,
    "ask_answered": True,
    "spec_approval_current": True,
    "evidence_current": True,
    "evidence_passed": True,
    "code_approval_current": True,
    "v2_final_evidence": True,
    "v2_snapshot_current": True,
    "v2_verifier_independent": True,
    "v2_context_current": True,
    "v2_reviews_current": True,
    "v2_checks_current": True,
    "v2_mutation_killed": True,
}


def _rows() -> list[dict[str, object]]:
    value = json.loads(TABLE.read_text(encoding="utf-8"))
    assert isinstance(value, list)
    return value


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _mut_facts(
    mutation: dict[str, object], passed: bool, code: str | None = None
) -> TargetedMutationFacts:
    return TargetedMutationFacts(
        passed,
        code,
        str(mutation["evidence_ref"]),
        str(mutation["mutation_evidence_sha256"]),
        str(mutation["manifest_ref"]),
        tuple(mutation["results"]),  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    "row", [row for row in _rows() if "facts" in row], ids=lambda row: str(row["id"])
)
def test_package_local_and_ci_gate_have_identical_machine_decisions(
    row: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    before = _digest(TABLE)
    facts = row["facts"]
    assert isinstance(facts, dict)
    package = evaluate_gate_facts(GateFacts(**{**_PASSING_GATE_PROOFS, **facts}))  # type: ignore[arg-type]
    monkeypatch.setattr(cli, "evaluate_gate", lambda *args, **kwargs: package)
    repository = create_repository(tmp_path / "repository")
    monkeypatch.chdir(repository)

    local_exit = cli.main(["gate", "TASK-0001", "--format", "json"])
    local = json.loads(capsys.readouterr().out)
    evidence = tmp_path / "ci-evidence.json"
    evidence.write_text("{}\n", encoding="utf-8")
    ci_exit = cli.main(["gate", "TASK-0001", "--evidence", str(evidence), "--format", "json"])
    ci = json.loads(capsys.readouterr().out)

    assert package.passed is row["passed"] and list(package.reason_codes) == row["reasons"]
    assert local == package.to_dict() == ci and local_exit == ci_exit == (
        0 if package.passed else 2
    )
    assert _digest(TABLE) == before


def test_ambiguous_task_and_checkout_independent_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    row = next(item for item in _rows() if item["id"] == "ambiguous-task")
    paths = row["resolver_candidates"]
    assert isinstance(paths, list)
    identity = tmp_path / ".ai/repository-id"
    identity.parent.mkdir(parents=True)
    identity.write_text("shared-repository\n", encoding="utf-8")
    before = _digest(identity)
    monkeypatch.setattr(resolve_task, "_git_paths", lambda *_a: tuple(paths))
    with pytest.raises(ValueError, match=str(row["resolver_error"])):
        resolve_task.resolve_task_id(tmp_path, "a" * 40, "b" * 40)
    assert _digest(identity) == before

    roots = (tmp_path / "one", tmp_path / "two")
    for root in roots:
        (root / ".ai/tasks/TASK-0001").mkdir(parents=True)
        (root / ".ai/repository-id").write_text("shared-repository\n", encoding="utf-8")
    assert [resolve_task.resolve_task_id(r, "a" * 40, "b" * 40, "TASK-0001") for r in roots] == [
        "TASK-0001",
        "TASK-0001",
    ]


def test_multi_unit_approval_requires_one_consistent_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = "TASK-0001"
    repo = _build_gate_seed(
        tmp_path / "repository",
        review_level="V1",
        implementation_path=None,
        unit_ids=("DU-001", "DU-002"),
    )
    monkeypatch.chdir(repo)
    _approve_current_review_implementation(repo, tmp_path)
    record = gate_service.read_task_record_strict(repo, tid)
    payload = record.events[-1]["payload"]
    first, second = payload["approvals"]
    other = {**second, "authorization_mode": "standing_delegation"}
    path = resolve_task_path(repo, tid, "approvals.json")
    apps = read_task_json(repo, tid, "approvals.json")
    atomic_write_json(path, [*apps, other])
    for service in (gate_service, status_service):
        monkeypatch.setattr(service, "read_task_record_strict", lambda *_: record)
    # A deduplicated event can contain just the additions, in any order.
    for batch in ([first, second], [second, first], [second]):
        payload["approvals"] = batch
        assert evaluate_gate(repo, tid).passed
        assert summarize_task(repo, tid).approvals == "current"
    for batch in ([first, other], [other, first], [first, first], [second, other]):
        payload["approvals"] = batch
        assert evaluate_gate(repo, tid).reason_codes == ("GATE_CODE_APPROVAL_STALE",)
        assert summarize_task(repo, tid).approvals == "stale"
    payload["approvals"] = [first]
    atomic_write_json(path, [app for app in apps if app != second] + [other])
    assert evaluate_gate(repo, tid).reason_codes == ("GATE_CODE_APPROVAL_STALE",)


@pytest.mark.parametrize("approved", [False, True])
def test_design_return_with_scope_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    approved: bool,
) -> None:
    repo = _prepare_gate(tmp_path, monkeypatch, review=True)
    if approved:
        _approve_current_review_implementation(repo, tmp_path)
    record_review_doc(repo, stage="design", review_id="REV-0002", outcome="REQUEST_CHANGES")
    (repo / "outside.txt").write_text("outside scope\n", encoding="utf-8")
    capsys.readouterr()
    state = "APPROVED_FOR_MERGE" if approved else "WAITING_FOR_FINAL_REVIEW"
    items = _assert_advise(repo, capsys, state)["advice_items"]
    assert [item["condition"] for item in items] == [
        "worktree_dirty_out_of_scope",
        "design_review",
        "approval_revalidation",
    ]
    assert items[1]["evidence_refs"] == ["reviews:REV-0002-r0001"]
    assert all("aiflow approve" not in item["suggested_next_step"] for item in items)


def test_superseded_design_blocks_final_approval_advice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _prepare_gate(tmp_path, monkeypatch, review=True)
    record_review_doc(repo, stage="design", review_id="REV-0002", outcome="REJECT")
    capsys.readouterr()
    tid = "TASK-0001"
    decision = evaluate_gate(repo, tid)
    assert "GATE_SPEC_APPROVAL_STALE" in decision.reason_codes
    assert decision.recovery_argv == (("aiflow", "advise", tid),)
    status = summarize_task(repo, tid)
    for state, condition, run_state in (
        ("WAITING_FOR_FINAL_REVIEW", "code_approval", "passed"),
        ("IMPLEMENTING", "implementation_result", "not_started"),
        ("VERIFYING", "verification_result", "verifying"),
        ("FAILED", "retry_reason_or_escalation", "failed"),
    ):
        summary = replace(
            status,
            current_state=state,
            missing_conditions=(condition,),
            verification_run_state=run_state,
            verification_drift_reason=(
                "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
                if run_state == "not_started"
                else None
            ),
        )
        monkeypatch.setattr(advisory_service, "summarize_task", lambda *_: summary)
        items = _assert_advise(repo, capsys, state)["advice_items"]
        assert [i["condition"] for i in items] == ["design_review", "approval_revalidation"]
        assert items[0]["evidence_refs"] == ["reviews:REV-0002-r0001"]
        summary = replace(summary, classification="stale")
        items = _assert_advise(repo, capsys, state)["advice_items"]
        assert [i["condition"] for i in items] == [
            "classification_stale",
            "design_review",
            "approval_revalidation",
        ]
        assert items[1]["evidence_refs"] == ["reviews:REV-0002-r0001"]


@pytest.mark.parametrize(
    ("stage", "reason"),
    [("design", "GATE_SPEC_APPROVAL_STALE"), ("implementation", "GATE_CODE_APPROVAL_STALE")],
)
def test_later_review_invalidates_approval_across_gate_status_and_advice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stage: str,
    reason: str,
) -> None:
    tid = "TASK-0001"
    repo = _prepare_gate(tmp_path, monkeypatch, review=True)
    _approve_current_review_implementation(repo, tmp_path)
    ci = tmp_path / "ci"
    ci.mkdir()
    external = ci / "evidence.json"
    assert (
        cli.main(["verify", tid, "--ci", "--ci-run-dir", str(ci), "--output", str(external)]) == 0
    )
    assert evaluate_gate(repo, tid).passed
    assert evaluate_gate(repo, tid, evidence_path=external).passed
    capsys.readouterr()

    def assert_blocked(revision: int | None) -> None:
        before = snap_tree(repo / ".ai")
        decision = evaluate_gate(repo, tid)
        assert decision.reason_codes == (reason,)
        assert evaluate_gate(repo, tid, evidence_path=external) == decision
        assert all("approve" not in cmd for cmd in decision.recovery_argv)
        status = summarize_task(repo, tid)
        assert (status.approvals, status.merge_readiness) == ("stale", "reverification_required")
        items = _assert_advise(repo, capsys, "APPROVED_FOR_MERGE")["advice_items"]
        by_condition = {item["condition"]: item for item in items}
        assert "external_merge" not in by_condition and "status_gate_mismatch" not in by_condition
        assert by_condition["approval_revalidation"]["requires_human"]
        if revision is None:
            assert f"{stage}_review" not in by_condition
        else:
            item = by_condition[f"{stage}_review"]
            assert item["category"] == "repair_in_scope"
            assert item["evidence_refs"] == [f"reviews:REV-0004-r{revision:04d}"]
        assert snap_tree(repo / ".ai") == before

    # Lower IDs registered later supersede the approved review, even with identical context.
    record_review_doc(
        repo,
        stage=stage,
        review_id="REV-0004",
        outcome="REQUEST_CHANGES",
        findings=[
            {
                "finding_id": "RF-001",
                "severity": "high",
                "status": "open",
                "title": "Incorrect result",
                "location": {"path": "spec.md"},
                "evidence_refs": ["spec.md"],
            }
        ],
    )
    assert_blocked(1)
    resolve_review_finding(
        repo,
        tid,
        review_id="REV-0004",
        finding_id="RF-001",
        actor="reviewer",
        reason="Fixed in scope",
    )
    assert_blocked(2)
    record_review_doc(repo, stage=stage, review_id="REV-0003")
    assert_blocked(None)
    if stage == "implementation":
        assert cli.main(["verify", tid, "--actor", "verifier"]) == 0
        record_review_doc(repo, stage=stage, review_id="REV-0002")
        assert (
            cli.main(["approve", tid, "--type", "code", "--actor", "r", "--reason", "fresh"]) == 0
        )
        assert summarize_task(repo, tid).approvals == "current"
        assert evaluate_gate(repo, tid).passed


def test_status_merge_readiness_matches_evaluate_gate_across_drift_and_native_v2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def assert_parity(repo: Path, *, expected: bool) -> None:
        assert (
            (summarize_task(repo, "TASK-0001").merge_readiness == "gate_required")
            is evaluate_gate(repo, "TASK-0001").passed
            is expected
        )

    review_repo = _prepare_gate(tmp_path / "review", monkeypatch, review=True)
    _approve_current_review_implementation(review_repo, tmp_path / "review")
    assert_parity(review_repo, expected=True)

    dirty_path = review_repo / "outside.txt"
    dirty_path.write_text("out-of-scope\n", encoding="utf-8")
    assert_parity(review_repo, expected=False)
    dirty_path.unlink()
    assert_parity(review_repo, expected=True)

    cls_path = resolve_task_path(review_repo, "TASK-0001", "classification.json")
    cls = read_task_json(review_repo, "TASK-0001", "classification.json")
    assert isinstance(cls, dict)
    cls["effective_route"] = cls["classifications"][0]["route"] = "BLOCK"
    atomic_write_json(cls_path, cls)
    assert_parity(review_repo, expected=False)

    v2_tmp = tmp_path / "v2"
    v2_tmp.mkdir()
    v2_repo = _prepare_native_v2(v2_tmp, monkeypatch)
    resolve_task_path(v2_repo, "TASK-0001", "review-package.md").write_text(
        review_package(), encoding="utf-8"
    )
    _record_review(v2_repo, v2_tmp, stage="implementation", review_id="REV-1002")
    verification_service.verify_task(v2_repo, "TASK-0001", actor="verifier", finalize=True)
    final_ev = read_task_json(v2_repo, "TASK-0001", "evidence.json")
    assert isinstance(final_ev, dict) and isinstance(final_ev["targeted_mutation"], dict)
    passing = _mut_facts(final_ev["targeted_mutation"], True)
    monkeypatch.setattr(approval_service, "consume_targeted_mutation_evidence", lambda *_a: passing)
    monkeypatch.setattr(gate_service, "consume_targeted_mutation_evidence", lambda *_a: passing)
    assert (
        cli.main(
            ["approve", "TASK-0001", "--type", "code", "--actor", "reviewer", "--reason", "V2"]
        )
        == 0
    )
    assert_parity(v2_repo, expected=True)

    monkeypatch.setattr(
        gate_service,
        "consume_targeted_mutation_evidence",
        lambda *_a: _mut_facts(final_ev["targeted_mutation"], False, "MUTATION_NOT_KILLED"),
    )
    assert_parity(v2_repo, expected=False)

    monkeypatch.setattr(gate_service, "consume_targeted_mutation_evidence", lambda *_a: passing)
    atomic_write_json(
        resolve_task_path(v2_repo, "TASK-0001", "evidence.json"),
        {**final_ev, "generated_at": "2026-08-24T00:00:00Z"},
    )
    assert_parity(v2_repo, expected=False)
