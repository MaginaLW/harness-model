"""Contract tests for RUNNER_CLEANUP_UNCONFIRMED evidence and verification stop rules."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

from aiflow import approval as approval_mod
from aiflow import gate as gate_mod
from aiflow import verification_service as vs_mod
from aiflow.approval import approve_task
from aiflow.classification_service import classify_task
from aiflow.errors import ContractError
from aiflow.evidence import (
    EvidenceFacts,
    build_evidence,
    decide_evidence_conclusion,
    finalize_v2_evidence,
    validate_v2_snapshot,
)
from aiflow.facts_service import record_risk_facts
from aiflow.mutation_evidence import TargetedMutationFacts
from aiflow.policy import load_policy_bundle
from aiflow.process_runner import ProcessResult
from aiflow.review_service import ReviewAssessment, build_review_context, record_review
from aiflow.storage import read_task_json, resolve_task_path
from aiflow.task_service import (
    begin_task,
    evaluate_and_sync_verification_subject,
    freeze_task,
    load_task_record,
    start_task,
)
from aiflow.verification import (
    VerificationCheck,
    VerificationContext,
    VerificationExecution,
    VerificationPlan,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
_CLEANUP_CODE = "RUNNER_CLEANUP_UNCONFIRMED"


def _facts(run_dir: Path, **changes: object) -> EvidenceFacts:
    run_dir.mkdir(parents=True, exist_ok=True)
    return EvidenceFacts(
        **{
            "task_id": "TASK-0001",
            "decision_unit_ids": ("DU-001",),
            "repository_id": "123e4567-e89b-42d3-a456-426614174000",
            "branch": "codex/test",
            "base_commit": "a" * 40,
            "subject_commit": "b" * 40,
            "spec_sha256": "c" * 64,
            "policy_sha256": "d" * 64,
            "classification_input_sha256": "e" * 64,
            "verification_level": "V1",
            "mode": "local",
            "run_id": run_dir.name,
            "run_dir": run_dir,
            "generated_at": "2026-12-26T00:00:00Z",
            "reproduce_command": ("python", "-m", "aiflow", "verify", "TASK-0001"),
            **changes,
        }  # type: ignore[arg-type]
    )


def _check(check_id: str, *, required: bool = True, level: str = "V1") -> VerificationCheck:
    return VerificationCheck(
        check_id,
        level,
        (sys.executable, "-c", "pass"),
        {},
        REPO_ROOT,
        10,
        required,
        "exit_zero",
    )


def _proc_result(
    check_id: str,
    *,
    execution_id: str = "EXEC-001",
    returncode: int | None = 0,
    timed_out: bool = False,
    stdout_ref: str = "out.log",
    stderr_ref: str = "err.log",
    conclusion: str = "passed",
    reason_code: str | None = None,
) -> ProcessResult:
    return ProcessResult(
        execution_id,
        check_id,
        "python -c pass",
        "2026-12-26T00:00:00Z",
        "2026-12-26T00:00:01Z",
        10,
        returncode,
        timed_out,
        stdout_ref,
        stderr_ref,
        conclusion,
        reason_code,
    )


def _touch_logs(run_dir: Path, *names: str) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        if name:
            (run_dir / name).write_text("log\n", encoding="utf-8")


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return res.stdout.strip()


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        message,
    )
    return _git(repo, "rev-parse", "HEAD")


def _create_v2_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "codex/cleanup-v2")
    for rel in (".ai/policy", ".ai/schemas", ".ai/templates", ".ai/mutations"):
        shutil.copytree(REPO_ROOT / rel, repo / rel)
    (repo / ".ai/repository-id").write_text(f"{uuid.uuid4()}\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src/target.py").write_text("VALUE = 1\n", encoding="utf-8")
    _commit_all(repo, "initial")

    started = start_task(
        repo,
        objective="Test V2 unconfirmed cleanup stop behavior",
        allowed_scope=("src/target.py",),
        forbidden_actions=(),
    )
    tid = started.task_id
    facts_file = tmp_path / "facts.json"
    facts_file.write_text(
        json.dumps(
            {
                "reversibility": "reversible",
                "external_side_effects": [],
                "permission_requirements": ["spec_approval", "code_approval", "action_approval"],
                "scope": {"clear": True},
                "impact": {"level": "high"},
                "protections": {"verified_backup": True, "dry_run": False},
                "verification": {"automatic": True, "tools_missing": False},
                "impact_categories": ["ci"],
                "controlled_actions": [],
                "business_direction_count": 1,
                "change_characteristics": {
                    "mechanical": False,
                    "behavior_changed": True,
                    "code_modified": True,
                    "interaction_scope": "cross_module",
                    "regression_risk": True,
                    "error_detectability": "low",
                },
                "verification_requirements": {
                    "acceptance_required": True,
                    "integration_required": True,
                    "targeted_mutation_required": True,
                    "independent_verifier_required": True,
                },
            }
        ),
        encoding="utf-8",
    )
    record_risk_facts(repo, tid, decision_unit_id="DU-001", input_path=facts_file, actor="lead")
    classify_task(repo, tid, actor="lead")

    spec_text = (
        "# Task Specification\n\n"
        "## 目标\n\n验证清理未确认停止派发。\n\n"
        "## 范围\n\n仅修改 src/target.py。\n\n"
        "## 验收条件\n\n清理未确认时停止后续派发并锁定失败。\n\n"
        "## 禁止动作\n\n禁止越界。\n\n"
        "## 错误行为\n\n保留失败事实。\n\n"
        "## 回滚\n\n回退提交。\n"
    )
    resolve_task_path(repo, tid, "spec.md").write_text(spec_text, encoding="utf-8", newline="\n")
    freeze_task(repo, tid, actor="lead")

    design_ctx = build_review_context(repo, tid, "design")
    design_rev = tmp_path / "design-rev.json"
    design_rev.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "task_id": tid,
                "review_id": "REV-0001",
                "revision": 1,
                "review_stage": "design",
                "reviewer": "design-reviewer",
                "context_sha256": design_ctx["context_sha256"],
                "outcome": "APPROVE",
                "recorded_at": "2026-12-26T00:00:00Z",
                "summary": "Design approved for contract test.",
                "findings": [],
            }
        ),
        encoding="utf-8",
    )
    record_review(repo, tid, input_path=design_rev, actor="design-reviewer")
    approve_task(
        repo,
        tid,
        approval_type="spec",
        actor="project-owner",
        reason="常设授权: approved for test",
        authorization_mode="standing_delegation",
    )
    begin_task(repo, tid, actor="implementer")

    (repo / "src/target.py").write_text("VALUE = 2\n", encoding="utf-8")
    subject = _commit_all(repo, "implement target")

    cls = read_task_json(repo, tid, "classification.json", contract_name="classification")
    assert isinstance(cls, dict)
    action_path = resolve_task_path(repo, tid, "action-v2-targeted-mutation-01.json")
    action_path.write_text(
        json.dumps(
            {
                "decision_unit_id": "DU-001",
                "classification_input_sha256": cls["classification_input_sha256"],
                "action_type": "targeted_mutation_v2",
                "target": tid,
                "parameter_summary": "Single-use V2 mutation test approval",
                "subject_commit": subject,
                "conditions": ["Run once only"],
                "expires_at": "2099-01-01T00:00:00Z",
                "single_use": True,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    # Sync subject_commit before recording action approval.
    evaluate_and_sync_verification_subject(repo, tid, mode="final", actor="implementer")
    approve_task(
        repo,
        tid,
        approval_type="action",
        actor="project-owner",
        reason="常设授权: action approved for test",
        action_file=action_path,
        authorization_mode="standing_delegation",
    )
    return repo, tid


@pytest.mark.parametrize(
    ("checks", "provisional", "expected"),
    [
        (
            [
                {"required": True, "status": "passed", "reason_code": None},
                {"required": False, "status": "unverified", "reason_code": _CLEANUP_CODE},
            ],
            False,
            "failed",
        ),
        (
            [
                {"required": True, "status": "passed", "reason_code": None},
                {"required": False, "status": "unverified", "reason_code": _CLEANUP_CODE},
            ],
            True,
            "failed",
        ),
        (
            [{"required": True, "status": "failed", "reason_code": _CLEANUP_CODE}],
            True,
            "failed",
        ),
        (
            [{"required": True, "status": "passed", "reason_code": _CLEANUP_CODE}],
            False,
            "failed",
        ),
        (
            [
                {"required": True, "status": "passed", "reason_code": None},
                {"required": False, "status": "unverified", "reason_code": "RUNNER_TIMEOUT"},
            ],
            False,
            "passed",
        ),
        (
            [
                {"required": True, "status": "passed", "reason_code": None},
                {"required": False, "status": "unverified", "reason_code": "RUNNER_TIMEOUT"},
            ],
            True,
            "provisional",
        ),
    ],
)
def test_decide_evidence_conclusion_prioritizes_unconfirmed_cleanup(
    checks: list[dict[str, object]], provisional: bool, expected: str
) -> None:
    assert (
        decide_evidence_conclusion(checks, provisional=provisional, version_complete=True)
        == expected
    )


@pytest.mark.parametrize("timed_out", [True, False])
def test_build_evidence_unconfirmed_cleanup_shared_pytest_and_optional(
    tmp_path: Path, timed_out: bool
) -> None:
    run_dir = tmp_path / "run-1"
    _touch_logs(run_dir, "out.log", "err.log")
    shared_checks = [_check("unit_tests"), _check("regression_tests"), _check("coverage_xml")]
    # Even a defensive non-None synthetic returncode must normalize to None for unconfirmed cleanup.
    shared_results = [
        _proc_result(
            chk.check_id,
            execution_id="EXEC-SHARED",
            returncode=138,
            timed_out=timed_out,
            conclusion="failed",
            reason_code=_CLEANUP_CODE,
        )
        for chk in shared_checks
    ]
    ev = build_evidence(
        _facts(run_dir),
        shared_checks,
        shared_results,
        tool_versions={c.check_id: "pytest:9.1.1" for c in shared_checks},
    )
    assert ev["conclusion"] == "failed"
    checks = ev["checks"]
    assert isinstance(checks, list) and len(checks) == 3
    for entry in checks:
        assert isinstance(entry, dict)
        assert entry["status"] == "failed"
        assert entry["reason_code"] == _CLEANUP_CODE
        assert entry["exit_code"] is None
        assert entry["timed_out"] is timed_out

    # Optional check with unconfirmed cleanup still fails the whole run (normal and provisional).
    opt_checks = [_check("smoke", required=True), _check("opt_check", required=False)]
    opt_results = [
        _proc_result("smoke", conclusion="passed", returncode=0),
        _proc_result(
            "opt_check",
            execution_id="EXEC-002",
            returncode=None,
            timed_out=timed_out,
            conclusion="failed",
            reason_code=_CLEANUP_CODE,
        ),
    ]
    for prov in (False, True):
        ev_opt = build_evidence(
            _facts(run_dir),
            opt_checks,
            opt_results,
            tool_versions={"smoke": "aiflow-local", "opt_check": "aiflow-local"},
            provisional=prov,
        )
        assert ev_opt["conclusion"] == "failed"
        by_id = {c["check_id"]: c for c in ev_opt["checks"]}  # type: ignore[union-attr]
        assert by_id["smoke"]["status"] == "passed"
        assert by_id["opt_check"]["status"] == "unverified"
        assert by_id["opt_check"]["reason_code"] == _CLEANUP_CODE
        assert by_id["opt_check"]["exit_code"] is None
        assert f"check:opt_check:{_CLEANUP_CODE}" in ev_opt["unverified_scenarios"]  # type: ignore[operator]


@pytest.mark.parametrize(
    "primary_reason",
    [_CLEANUP_CODE, "RUNNER_TIMEOUT", "RUNNER_EXECUTION_FAILED"],
)
@pytest.mark.parametrize(
    ("stdout_ref", "stderr_ref"),
    [("", ""), ("ok.stdout.log", ""), ("", "ok.stderr.log")],
)
def test_build_evidence_concurrent_log_write_failure_preserves_primary_reason(
    tmp_path: Path,
    primary_reason: str,
    stdout_ref: str,
    stderr_ref: str,
) -> None:
    run_dir = tmp_path / "run-log"
    _touch_logs(run_dir, stdout_ref, stderr_ref)
    chk = _check("unit_tests")
    res = _proc_result(
        "unit_tests",
        returncode=None,
        timed_out=primary_reason == "RUNNER_TIMEOUT",
        stdout_ref=stdout_ref,
        stderr_ref=stderr_ref,
        conclusion="failed",
        reason_code=primary_reason,
    )
    ev = build_evidence(
        _facts(run_dir),
        [chk],
        [res],
        tool_versions={"unit_tests": "pytest:9.1.1"},
    )
    assert ev["conclusion"] == "failed"
    entry = ev["checks"][0]  # type: ignore[index]
    assert entry["reason_code"] == primary_reason
    assert entry["stdout_log_ref"] == (f"logs/{run_dir.name}/{stdout_ref}" if stdout_ref else None)
    assert entry["stderr_log_ref"] == (f"logs/{run_dir.name}/{stderr_ref}" if stderr_ref else None)
    assert "check:unit_tests:RUNNER_LOG_WRITE_FAILED" in ev["unverified_scenarios"]  # type: ignore[operator]


def test_build_evidence_sole_log_failure_and_nonempty_invalid_ref_guard(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-guard"
    run_dir.mkdir(parents=True)
    chk = _check("smoke")

    sole = _proc_result(
        "smoke",
        returncode=0,
        timed_out=False,
        stdout_ref="dangling.stdout.log",
        stderr_ref="dangling.stderr.log",
        conclusion="failed",
        reason_code="RUNNER_LOG_WRITE_FAILED",
    )
    ev_sole = build_evidence(
        _facts(run_dir), [chk], [sole], tool_versions={"smoke": "aiflow-local"}
    )
    assert ev_sole["conclusion"] == "failed"
    entry = ev_sole["checks"][0]  # type: ignore[index]
    assert entry["reason_code"] == "RUNNER_LOG_WRITE_FAILED"
    assert entry["stdout_log_ref"] is None and entry["stderr_log_ref"] is None
    assert ev_sole["unverified_scenarios"] == []

    for bad_ref in ("../escape.log", "missing.log"):
        bad = _proc_result(
            "smoke",
            returncode=None,
            timed_out=True,
            stdout_ref=bad_ref,
            stderr_ref="",
            conclusion="failed",
            reason_code=_CLEANUP_CODE,
        )
        with pytest.raises(ContractError) as caught:
            build_evidence(_facts(run_dir), [chk], [bad], tool_versions={"smoke": "aiflow-local"})
        assert caught.value.code == "EVIDENCE_LOG_REF_INVALID"


def test_execute_plan_stops_dispatch_on_unconfirmed_cleanup_and_preserves_missing_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "logs" / "run-plan"
    _touch_logs(run_dir, "ok.stdout.log", "ok.stderr.log")
    c_ok = _check("contract")
    c_u = _check("unit_tests")
    c_r = _check("regression_tests")
    c_cov = _check("coverage_xml")
    c_mypy = _check("mypy")
    c_diff = _check("diff_coverage")
    argv = (sys.executable, "-c", "pass")
    plan = VerificationPlan(
        "V1",
        run_dir,
        (c_ok, c_u, c_r, c_cov, c_mypy, c_diff),
        (
            VerificationExecution("EXEC-001", argv, {}, REPO_ROOT, 10, ("contract",)),
            VerificationExecution(
                "EXEC-002",
                argv,
                {},
                REPO_ROOT,
                10,
                ("unit_tests", "regression_tests", "coverage_xml"),
            ),
            VerificationExecution("EXEC-003", argv, {}, REPO_ROOT, 10, ("mypy",)),
            VerificationExecution("EXEC-004", argv, {}, REPO_ROOT, 10, ("diff_coverage",)),
        ),
        ("VERIFICATION_TOOL_MISSING:mypy",),
        (),
        "b" * 40,
    )
    dispatched: list[str] = []

    def fake_run(execution: VerificationExecution, *_args: object, **_kwargs: object):
        dispatched.append(execution.execution_id)
        if execution.execution_id == "EXEC-001":
            return (
                _proc_result(
                    "contract",
                    execution_id="EXEC-001",
                    stdout_ref="ok.stdout.log",
                    stderr_ref="ok.stderr.log",
                ),
            )
        if execution.execution_id == "EXEC-002":
            return tuple(
                _proc_result(
                    cid,
                    execution_id="EXEC-002",
                    returncode=None,
                    timed_out=True,
                    stdout_ref="ok.stdout.log",
                    stderr_ref="",
                    conclusion="failed",
                    reason_code=_CLEANUP_CODE,
                )
                for cid in execution.check_ids
            )
        raise AssertionError(
            f"unexpected dispatch after unconfirmed cleanup: {execution.execution_id}"
        )

    monkeypatch.setattr(vs_mod, "run_execution", fake_run)
    results = vs_mod._execute_plan(REPO_ROOT, plan)
    assert dispatched == ["EXEC-001", "EXEC-002"]

    ev = build_evidence(
        _facts(run_dir),
        plan.checks,
        results,
        tool_versions={c.check_id: "tool:1" for c in plan.checks},
        unverified_scenarios=plan.blocking_reasons,
    )
    assert ev["conclusion"] == "failed"
    by_id = {c["check_id"]: c for c in ev["checks"]}  # type: ignore[union-attr]
    assert by_id["contract"]["status"] == "passed"
    for cid in ("unit_tests", "regression_tests", "coverage_xml"):
        assert by_id[cid]["status"] == "failed"
        assert by_id[cid]["reason_code"] == _CLEANUP_CODE
        assert by_id[cid]["exit_code"] is None
        assert by_id[cid]["timed_out"] is True
        assert f"check:{cid}:RUNNER_LOG_WRITE_FAILED" in ev["unverified_scenarios"]  # type: ignore[operator]
    assert by_id["mypy"]["status"] == "unverified"
    assert by_id["mypy"]["reason_code"] == "VERIFICATION_TOOL_MISSING"
    assert by_id["diff_coverage"]["status"] == "unverified"
    assert by_id["diff_coverage"]["reason_code"] == "VERIFICATION_NO_RESULT"


@pytest.mark.parametrize("prov_ids", [(), ("smoke",)])
def test_upgrade_v2_pre_evidence_locks_failed_before_snapshot(prov_ids: tuple[str, ...]) -> None:
    base_ev = json.loads(
        (REPO_ROOT / "tests/fixtures/contracts/valid/evidence-v2.json").read_text("utf-8")
    )
    base_ev["checks"].append(
        {
            "check_id": "smoke",
            "category": "smoke",
            "status": "passed",
            "reason_code": None,
            "required": True,
            "exit_code": 0,
            "timed_out": False,
            "duration_ms": 5,
            "stdout_log_ref": None,
            "stderr_log_ref": None,
            "command_summary": "python -m aiflow --help",
            "tool_version": "aiflow-local",
        }
    )
    base_ev["checks"].append(
        {
            "check_id": "optional_probe",
            "category": "optional_probe",
            "status": "unverified",
            "reason_code": _CLEANUP_CODE,
            "required": False,
            "exit_code": None,
            "timed_out": True,
            "duration_ms": 1005,
            "stdout_log_ref": None,
            "stderr_log_ref": None,
            "command_summary": "python -c probe",
            "tool_version": "aiflow-local",
        }
    )
    proj = base_ev["targeted_mutation"]
    mut_facts = TargetedMutationFacts(
        True,
        None,
        proj["evidence_ref"],
        proj["mutation_evidence_sha256"],
        proj["manifest_ref"],
        tuple(proj["results"]),
    )
    upgraded = vs_mod._upgrade_v2_pre_evidence(
        base_ev,
        proj,
        mut_facts,
        "independent-verifier",
        "d" * 64,
        ReviewAssessment({"context_sha256": "e" * 64}, {"review_id": "REV-0001"}),
        prov_ids,
    )
    assert upgraded["conclusion"] == "failed"
    assert upgraded["phase"] == "pre_implementation_review"
    validate_v2_snapshot(upgraded)
    with pytest.raises(ContractError) as caught:
        finalize_v2_evidence(upgraded, {"review_id": "REV-0002", "context_sha256": "f" * 64})
    assert caught.value.code == "EVIDENCE_V2_NOT_PASSED"


def test_v2_local_verify_stops_dispatch_consumes_zero_mutation_actions_and_gate_rejects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tid = _create_v2_repo(tmp_path)
    bundle = load_policy_bundle(repo)
    assert bundle.policy_version == "2.6.0"

    def build_plan(_b: object, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        run_dir = (ctx.repository_root / f".ai/tasks/{ctx.task_id}/logs/{ctx.run_id}").resolve()
        cwd = ctx.repository_root.resolve()
        argv = (sys.executable, "-c", "pass")
        chks = (
            VerificationCheck("smoke", level, argv, {}, cwd, 10, True, "exit_zero"),
            VerificationCheck("unit_tests", level, argv, {}, cwd, 10, True, "pytest"),
            VerificationCheck("regression_tests", level, argv, {}, cwd, 10, True, "pytest"),
            VerificationCheck("coverage_xml", level, argv, {}, cwd, 10, True, "coverage_xml"),
            VerificationCheck("diff_coverage", level, argv, {}, cwd, 10, True, "exit_zero"),
            VerificationCheck("acceptance", level, argv, {}, cwd, 10, True, "pytest"),
            VerificationCheck("integration", level, argv, {}, cwd, 10, True, "pytest"),
            VerificationCheck("targeted_mutation", level, argv, {}, cwd, 10, True, "exit_zero"),
            VerificationCheck("independent_verifier", level, argv, {}, cwd, 10, True, "exit_zero"),
        )
        execs = (
            VerificationExecution("EXEC-001", argv, {}, cwd, 10, ("smoke",)),
            VerificationExecution(
                "EXEC-002",
                argv,
                {},
                cwd,
                10,
                ("unit_tests", "regression_tests", "coverage_xml", "acceptance", "integration"),
            ),
            VerificationExecution("EXEC-003", argv, {}, cwd, 10, ("diff_coverage",)),
        )
        return VerificationPlan(level, run_dir, chks, execs, (), (), ctx.subject_commit)

    dispatched: list[str] = []
    mutation_calls = 0

    def fake_run(
        execution: VerificationExecution,
        _checks: object,
        *,
        run_dir: Path,
        **_kwargs: object,
    ) -> tuple[ProcessResult, ...]:
        dispatched.append(execution.execution_id)
        _touch_logs(run_dir, f"{execution.execution_id}.stdout.log")
        if execution.execution_id == "EXEC-001":
            _touch_logs(run_dir, f"{execution.execution_id}.stderr.log")
            return (
                _proc_result(
                    "smoke",
                    execution_id="EXEC-001",
                    stdout_ref="EXEC-001.stdout.log",
                    stderr_ref="EXEC-001.stderr.log",
                ),
            )
        if execution.execution_id == "EXEC-002":
            return tuple(
                _proc_result(
                    cid,
                    execution_id="EXEC-002",
                    returncode=None,
                    timed_out=True,
                    stdout_ref="EXEC-002.stdout.log",
                    stderr_ref="",
                    conclusion="failed",
                    reason_code=_CLEANUP_CODE,
                )
                for cid in execution.check_ids
            )
        raise AssertionError(
            f"must not dispatch {execution.execution_id} after unconfirmed cleanup"
        )

    def forbidden_mutation(*_args: object, **_kwargs: object) -> object:
        nonlocal mutation_calls
        mutation_calls += 1
        raise AssertionError("targeted mutation must not run or consume action approval")

    monkeypatch.setattr(vs_mod, "parse_verification_plan", build_plan)
    monkeypatch.setattr(vs_mod, "run_execution", fake_run)
    monkeypatch.setattr(vs_mod, "record_targeted_mutation_evidence", forbidden_mutation)

    res = vs_mod.verify_task(repo, tid, actor="independent-verifier")
    assert res.conclusion == "failed"
    assert res.state == "FAILED"
    assert _CLEANUP_CODE in res.reason_codes
    assert dispatched == ["EXEC-001", "EXEC-002"]
    assert mutation_calls == 0

    task_dir = resolve_task_path(repo, tid)
    assert list(task_dir.glob("action-use-*.md")) == []
    assert list((task_dir / "logs").glob("action-launch-*.json")) == []
    rec = load_task_record(repo, tid)
    assert not any(
        ev.get("event_type") == "approval_recorded"
        and isinstance(ev.get("payload"), dict)
        and ev["payload"].get("action_status") == "consumed"
        for ev in rec.events
    )

    ev = read_task_json(repo, tid, "evidence.json", contract_name="evidence")
    assert isinstance(ev, dict)
    assert ev["schema_version"] == "2.0"
    assert ev["phase"] == "pre_implementation_review"
    assert ev["conclusion"] == "failed"
    validate_v2_snapshot(ev)
    by_id = {c["check_id"]: c for c in ev["checks"]}
    assert by_id["diff_coverage"]["status"] == "unverified"
    assert by_id["diff_coverage"]["reason_code"] == "VERIFICATION_NO_RESULT"
    assert by_id["targeted_mutation"]["status"] == "failed"
    assert by_id["targeted_mutation"]["reason_code"] == _CLEANUP_CODE
    assert ev["targeted_mutation"]["mutation_evidence_sha256"] == "0" * 64
    assert all(r["outcome"] == "unverified" for r in ev["targeted_mutation"]["results"])
    assert "check:unit_tests:RUNNER_LOG_WRITE_FAILED" in ev["unverified_scenarios"]
    assert f"check:targeted_mutation:{_CLEANUP_CODE}" in ev["unverified_scenarios"]

    decision = gate_mod.evaluate_gate(repo, tid)
    assert decision.passed is False
    assert "GATE_EVIDENCE_NOT_PASSED" in decision.reason_codes
    assert "GATE_V2_MUTATION_NOT_KILLED" in decision.reason_codes


def test_v2_local_partial_check_cleanup_unconfirmed_blocks_provisional_and_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tid = _create_v2_repo(tmp_path)

    def build_plan(_b: object, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        run_dir = (ctx.repository_root / f".ai/tasks/{ctx.task_id}/logs/{ctx.run_id}").resolve()
        cwd = ctx.repository_root.resolve()
        argv = (sys.executable, "-c", "pass")
        chks = (
            VerificationCheck("smoke", level, argv, {}, cwd, 10, True, "exit_zero"),
            VerificationCheck("acceptance", level, argv, {}, cwd, 10, True, "pytest"),
            VerificationCheck("integration", level, argv, {}, cwd, 10, True, "pytest"),
            VerificationCheck("targeted_mutation", level, argv, {}, cwd, 10, True, "exit_zero"),
            VerificationCheck("independent_verifier", level, argv, {}, cwd, 10, True, "exit_zero"),
        )
        execs = (VerificationExecution("EXEC-001", argv, {}, cwd, 10, ("smoke",)),)
        return VerificationPlan(level, run_dir, chks, execs, (), (), ctx.subject_commit)

    mutation_calls = 0

    def fake_run(
        execution: VerificationExecution,
        _checks: object,
        *,
        run_dir: Path,
        **_kwargs: object,
    ) -> tuple[ProcessResult, ...]:
        run_dir.mkdir(parents=True, exist_ok=True)
        return (
            _proc_result(
                "smoke",
                execution_id=execution.execution_id,
                returncode=None,
                timed_out=False,
                stdout_ref="",
                stderr_ref="",
                conclusion="failed",
                reason_code=_CLEANUP_CODE,
            ),
        )

    def forbidden_mutation(*_args: object, **_kwargs: object) -> object:
        nonlocal mutation_calls
        mutation_calls += 1
        raise AssertionError("partial check with unconfirmed cleanup must not trigger mutation")

    monkeypatch.setattr(vs_mod, "parse_verification_plan", build_plan)
    monkeypatch.setattr(vs_mod, "run_execution", fake_run)
    monkeypatch.setattr(vs_mod, "record_targeted_mutation_evidence", forbidden_mutation)

    res = vs_mod.verify_task(
        repo, tid, actor="independent-verifier", check_ids=("smoke", "targeted_mutation")
    )
    assert res.conclusion == "failed"
    assert res.state == "FAILED"
    assert mutation_calls == 0
    ev = read_task_json(repo, tid, "evidence.json", contract_name="evidence")
    assert isinstance(ev, dict) and ev["conclusion"] == "failed"
    validate_v2_snapshot(ev)


def test_v2_ci_verify_preserves_bound_mutation_facts_and_locks_failed_on_optional_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tid = _create_v2_repo(tmp_path)
    mut_results = tuple(
        {"mutation_id": f"MUT-V2-{i:03d}", "outcome": "killed", "log_ref": None}
        for i in range(1, 6)
    )
    bound_facts = TargetedMutationFacts(
        True,
        None,
        f".ai/tasks/{tid}/logs/MUTRUN-20261226T000000Z-0000000000000000/"
        "targeted-mutation/evidence.json",
        "1" * 64,
        ".ai/mutations/phase-02-critical-manifest.json",
        mut_results,
    )

    def full_policy_plan(_b: object, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        run_dir = (
            ctx.ci_run_dir.resolve()
            if ctx.ci_run_dir is not None
            else (ctx.repository_root / f".ai/tasks/{ctx.task_id}/logs/{ctx.run_id}").resolve()
        )
        cwd = ctx.repository_root.resolve()
        argv = (sys.executable, "-c", "pass")
        policy_chks = gate_mod.policy_v2_checks(load_policy_bundle(repo))
        chks = tuple(
            VerificationCheck(str(c["id"]), level, argv, {}, cwd, 10, True, "exit_zero")
            for c in policy_chks
        )
        runnable = tuple(
            c.check_id
            for c in chks
            if c.check_id not in {"targeted_mutation", "independent_verifier"}
        )
        execs = (VerificationExecution("EXEC-LOCAL", argv, {}, cwd, 10, runnable),)
        return VerificationPlan(level, run_dir, chks, execs, (), (), ctx.subject_commit)

    def pass_run(
        execution: VerificationExecution,
        _checks: object,
        *,
        run_dir: Path,
        **_kwargs: object,
    ) -> tuple[ProcessResult, ...]:
        _touch_logs(run_dir, "pass.stdout.log", "pass.stderr.log")
        return tuple(
            _proc_result(
                cid,
                execution_id=execution.execution_id,
                stdout_ref="pass.stdout.log",
                stderr_ref="pass.stderr.log",
            )
            for cid in execution.check_ids
        )

    monkeypatch.setattr(vs_mod, "parse_verification_plan", full_policy_plan)
    monkeypatch.setattr(vs_mod, "run_execution", pass_run)
    monkeypatch.setattr(vs_mod, "_v2_targeted_mutation_artifact", lambda *_a, **_k: bound_facts)
    monkeypatch.setattr(vs_mod, "consume_targeted_mutation_evidence", lambda *_a, **_k: bound_facts)
    monkeypatch.setattr(
        gate_mod, "consume_targeted_mutation_evidence", lambda *_a, **_k: bound_facts
    )
    monkeypatch.setattr(
        approval_mod, "consume_targeted_mutation_evidence", lambda *_a, **_k: bound_facts
    )

    local_res = vs_mod.verify_task(repo, tid, actor="independent-verifier")
    assert local_res.conclusion == "passed" and local_res.state == "WAITING_FOR_FINAL_REVIEW"

    impl_ctx = build_review_context(repo, tid, "implementation")
    impl_rev = tmp_path / "impl-rev.json"
    impl_rev.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "task_id": tid,
                "review_id": "REV-0002",
                "revision": 1,
                "review_stage": "implementation",
                "reviewer": "impl-reviewer",
                "context_sha256": impl_ctx["context_sha256"],
                "outcome": "APPROVE",
                "recorded_at": "2026-12-26T00:00:00Z",
                "summary": "Implementation approved for CI test.",
                "findings": [],
            }
        ),
        encoding="utf-8",
    )
    record_review(repo, tid, input_path=impl_rev, actor="impl-reviewer")
    fin_res = vs_mod.verify_task(repo, tid, actor="independent-verifier", finalize=True)
    assert fin_res.conclusion == "passed"
    review_pkg = resolve_task_path(repo, tid, "review-package.md")
    review_pkg.write_text(
        "# Review Package\n\n"
        "## 审核目标\n\n目标。\n\n"
        "## 背景\n\n背景。\n\n"
        "## 代码地图\n\n`src/target.py`\n\n"
        "## 语义变更\n\n变更。\n\n"
        "## 风险\n\n低。\n\n"
        "## 证据\n\n- 已验证：通过。\n- 未验证：无。\n\n"
        "## 审核问题\n\n- 是否符合预期？\n\n"
        "## 推荐结论\n\nAPPROVE。\n",
        encoding="utf-8",
        newline="\n",
    )
    approve_task(
        repo,
        tid,
        approval_type="code",
        actor="project-owner",
        reason="常设授权: code approved for CI test",
        authorization_mode="standing_delegation",
    )
    _commit_all(repo, "record finalized local V2 evidence")

    # Now run read-only CI verification where an optional check suffers unconfirmed cleanup.
    ci_dispatched: list[str] = []

    def ci_plan(_b: object, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        assert ctx.ci_run_dir is not None
        run_dir = ctx.ci_run_dir.resolve()
        cwd = ctx.repository_root.resolve()
        argv = (sys.executable, "-c", "pass")
        policy_chks = gate_mod.policy_v2_checks(load_policy_bundle(repo))
        chks = tuple(
            VerificationCheck(
                str(c["id"]),
                level,
                argv,
                {},
                cwd,
                10,
                required=(str(c["id"]) != "smoke"),
                result_parser="exit_zero",
            )
            for c in policy_chks
        )
        head_ids = tuple(
            c.check_id
            for c in chks
            if c.check_id
            not in {"smoke", "diff_coverage", "targeted_mutation", "independent_verifier"}
        )
        execs = (
            VerificationExecution("EXEC-CI-1", argv, {}, cwd, 10, head_ids),
            VerificationExecution("EXEC-CI-2", argv, {}, cwd, 10, ("smoke",)),
            VerificationExecution("EXEC-CI-3", argv, {}, cwd, 10, ("diff_coverage",)),
        )
        return VerificationPlan(level, run_dir, chks, execs, (), (), ctx.subject_commit)

    def ci_run(
        execution: VerificationExecution,
        _checks: object,
        *,
        run_dir: Path,
        **_kwargs: object,
    ) -> tuple[ProcessResult, ...]:
        ci_dispatched.append(execution.execution_id)
        _touch_logs(run_dir, f"{execution.execution_id}.stdout.log")
        if execution.execution_id == "EXEC-CI-1":
            _touch_logs(run_dir, f"{execution.execution_id}.stderr.log")
            return tuple(
                _proc_result(
                    cid,
                    execution_id="EXEC-CI-1",
                    stdout_ref="EXEC-CI-1.stdout.log",
                    stderr_ref="EXEC-CI-1.stderr.log",
                )
                for cid in execution.check_ids
            )
        if execution.execution_id == "EXEC-CI-2":
            return (
                _proc_result(
                    "smoke",
                    execution_id="EXEC-CI-2",
                    returncode=None,
                    timed_out=True,
                    stdout_ref="EXEC-CI-2.stdout.log",
                    stderr_ref="",
                    conclusion="failed",
                    reason_code=_CLEANUP_CODE,
                ),
            )
        raise AssertionError("CI must stop dispatching after unconfirmed cleanup")

    def forbidden_record(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("CI must never invoke targeted mutation recorder")

    monkeypatch.setattr(vs_mod, "parse_verification_plan", ci_plan)
    monkeypatch.setattr(vs_mod, "run_execution", ci_run)
    monkeypatch.setattr(vs_mod, "record_targeted_mutation_evidence", forbidden_record)

    with tempfile.TemporaryDirectory(prefix="aiflow-ci-cleanup-") as real_ci_tmp:
        ci_run_dir = Path(real_ci_tmp) / "run"
        ci_run_dir.mkdir()
        ci_out = ci_run_dir / "evidence.json"
        ci_res = vs_mod.verify_task(repo, tid, ci=True, ci_run_dir=ci_run_dir, output=ci_out)
        assert ci_res.conclusion == "failed"
        assert ci_res.state is None
        assert ci_dispatched == ["EXEC-CI-1", "EXEC-CI-2"]

        ci_ev = json.loads(ci_out.read_text(encoding="utf-8"))
        assert ci_ev["mode"] == "ci"
        assert ci_ev["conclusion"] == "failed"
        assert ci_ev["targeted_mutation"]["mutation_evidence_sha256"] == "1" * 64
        assert all(r["outcome"] == "killed" for r in ci_ev["targeted_mutation"]["results"])
        by_id = {c["check_id"]: c for c in ci_ev["checks"]}
        assert by_id["targeted_mutation"]["status"] == "passed"
        assert by_id["smoke"]["required"] is False
        assert by_id["smoke"]["status"] == "unverified"
        assert by_id["smoke"]["reason_code"] == _CLEANUP_CODE
        assert by_id["diff_coverage"]["status"] == "unverified"
        assert by_id["diff_coverage"]["reason_code"] == "VERIFICATION_NO_RESULT"
        validate_v2_snapshot(ci_ev)

        decision = gate_mod.evaluate_gate(repo, tid, evidence_path=ci_out)
        assert decision.passed is False
        assert "GATE_EVIDENCE_NOT_PASSED" in decision.reason_codes

    local_ev = read_task_json(repo, tid, "evidence.json", contract_name="evidence")
    assert isinstance(local_ev, dict) and local_ev["phase"] == "final"
    assert local_ev["conclusion"] == "passed"
