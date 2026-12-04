"""Chapter 5 end-to-end verification, evidence, freshness, and Gate regression."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_approve_command import review_package
from test_begin_close_commands import create_repository, make_ready, run_git, start
from test_gate_command import _prepare_gate
from test_governance_paths import _auto_unit
from test_verify_command import _plan

from aiflow import verification_service
from aiflow.cli import main
from aiflow.review_service import build_review_context, record_review
from aiflow.storage import (
    atomic_write_json,
    atomic_write_yaml,
    read_task_json,
    read_task_yaml,
    resolve_task_path,
)
from aiflow.task_service import load_task_record
from aiflow.verification import (
    V0_CHECK_IDS,
    V1_CHECK_IDS,
    VerificationCheck,
    VerificationContext,
    VerificationExecution,
    VerificationPlan,
)
from tests._support import seed_tree_sha256

_FLOW_SEED_BASE_DIR: Path | None = None
_FLOW_SEED_ENTRIES: dict[str, tuple[Path, str]] = {}


def _commit(repo: Path, msg: str, *paths: str) -> None:
    run_git(repo, "add", *paths)
    run_git(
        repo,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        msg,
    )


def _assert_no_known_paths(value: object, paths: tuple[Path, ...]) -> None:
    if isinstance(value, str):
        norm = value.replace("\\", "/")
        flags = re.IGNORECASE if os.name == "nt" else 0
        for p in paths:
            root = re.escape(str(p.resolve()).replace("\\", "/"))
            assert re.search(rf"(?<![\w./~+\-]){root}(?=$|/|[^\w.~+\-])", norm, flags) is None
    elif isinstance(value, dict):
        for k, v in value.items():
            _assert_no_known_paths(k, paths)
            _assert_no_known_paths(v, paths)
    elif isinstance(value, list):
        for item in value:
            _assert_no_known_paths(item, paths)


def test_evidence_path_scan_respects_components_and_platform_case(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _assert_no_known_paths({"arg": f"--config={root}-other/config.toml"}, (root,))
    for bad in (
        {"arg": f"--config={root}/config.toml"},
        [f"--config={str(root).replace(chr(92), '/')}/config.toml"],
    ):
        with pytest.raises(AssertionError):
            _assert_no_known_paths(bad, (root,))
    diff_case = {"arg": f"--config={str(root).swapcase()}/config.toml"}
    if os.name == "nt":
        with pytest.raises(AssertionError):
            _assert_no_known_paths(diff_case, (root,))
    else:
        _assert_no_known_paths(diff_case, (root,))


def _full_category_plan():
    def build(_b, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        cids = V0_CHECK_IDS if level == "V0" else V1_CHECK_IDS
        run_dir = (
            ctx.ci_run_dir.resolve()
            if ctx.ci_run_dir is not None
            else (ctx.repository_root / f".ai/tasks/{ctx.task_id}/logs/{ctx.run_id}").resolve()
        )
        argv = (sys.executable, "-c", "print('chapter-five-checks-passed')")
        cwd = ctx.repository_root.resolve()
        checks = tuple(
            VerificationCheck(cid, level, argv, {}, cwd, 10, True, "exit_zero") for cid in cids
        )
        return VerificationPlan(
            level,
            run_dir,
            checks,
            (VerificationExecution("EXEC-CHAPTER-05", argv, {}, cwd, 10, tuple(cids)),),
            (),
            (),
            ctx.subject_commit,
        )

    return build


def _missing_tool_plan():
    base = _plan()

    def build(b, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        p = base(b, ctx, level=level)
        return VerificationPlan(
            p.level,
            p.run_dir,
            p.checks,
            p.executions,
            ("VERIFICATION_TOOL_MISSING:smoke",),
            (),
            p.comparison_subject,
        )

    return build


def _timeout_plan():
    def build(_b, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        run_dir = (ctx.repository_root / f".ai/tasks/{ctx.task_id}/logs/{ctx.run_id}").resolve()
        argv, cwd = (
            (sys.executable, "-c", "import time; time.sleep(2)"),
            ctx.repository_root.resolve(),
        )
        chk = VerificationCheck("smoke", level, argv, {}, cwd, 1, True, "exit_zero")
        return VerificationPlan(
            level,
            run_dir,
            (chk,),
            (VerificationExecution("EXEC-TIMEOUT", argv, {}, cwd, 1, ("smoke",)),),
            (),
            (),
            ctx.subject_commit,
        )

    return build


@pytest.fixture(scope="module", autouse=True)
def _flow_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _FLOW_SEED_BASE_DIR
    _FLOW_SEED_BASE_DIR = tmp_path_factory.mktemp("flow-evidence-seeds")
    _FLOW_SEED_ENTRIES.clear()
    try:
        yield
        for state, (seed_path, expected) in _FLOW_SEED_ENTRIES.items():
            assert seed_tree_sha256(seed_path) == expected, f"Module seed {state!r} mutated"
    finally:
        _FLOW_SEED_ENTRIES.clear()
        _FLOW_SEED_BASE_DIR = None


def _build_real_policy_base_seed(repo: Path) -> None:
    create_repository(repo)
    (repo / "src").mkdir()
    (repo / "src/sample.py").write_text("value: int = 1\n", encoding="utf-8")
    (repo / "tests/unit").mkdir(parents=True)
    (repo / "tests/unit/test_sample.py").write_text(
        "from pathlib import Path\n\nimport aiflow\n\n\n"
        "def test_sample_source_exists() -> None:\n"
        '    assert (Path(__file__).parents[2] / "src" / "sample.py").is_file()\n'
        "    assert aiflow.__version__\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\ntestpaths = ['tests']\n"
        "[tool.mypy]\npython_version = '3.11'\nstrict = true\nfiles = ['src']\n"
        "[tool.ruff]\ntarget-version = 'py311'\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(
        ".pytest_cache/\n.mypy_cache/\n.ruff_cache/\n__pycache__/\n*.pyc\n", encoding="utf-8"
    )
    _commit(repo, "verification fixture", "src", "tests", "pyproject.toml", ".gitignore")
    with pytest.MonkeyPatch.context() as mp:
        start(repo, mp)


def _prepare_real_policy_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, review: bool
) -> Path:
    if "real_policy_base" not in _FLOW_SEED_ENTRIES:
        assert _FLOW_SEED_BASE_DIR is not None
        seed_repo = _FLOW_SEED_BASE_DIR / "real-policy-base/repository"
        _build_real_policy_base_seed(seed_repo)
        _FLOW_SEED_ENTRIES["real_policy_base"] = (seed_repo, seed_tree_sha256(seed_repo))
    repo = tmp_path / "repository"
    shutil.copytree(_FLOW_SEED_ENTRIES["real_policy_base"][0], repo, copy_function=shutil.copyfile)
    monkeypatch.chdir(repo)

    task = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    unit = _auto_unit("TASK-0001")
    if review:
        unit["impact"] = {"level": "medium"}
        unit["change_characteristics"] = {
            "mechanical": False,
            "behavior_changed": True,
            "code_modified": True,
            "interaction_scope": "cross_module",
            "regression_risk": True,
            "error_detectability": "low",
        }
    task["decision_units"] = [unit]
    atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), task)
    make_ready(repo, route="REVIEW" if review else "AUTO", valid_approval=review)
    cls = read_task_json(repo, "TASK-0001", "classification.json", contract_name="classification")
    if not review:
        cls["effective_verification_level"] = cls["classifications"][0]["verification_level"] = "V0"
        atomic_write_json(resolve_task_path(repo, "TASK-0001", "classification.json"), cls)
    else:
        approvals = read_task_json(repo, "TASK-0001", "approvals.json")
        approvals[0]["base_commit"] = task["base_commit"]
        atomic_write_json(resolve_task_path(repo, "TASK-0001", "approvals.json"), approvals)
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
    return repo


def _record_structured_review(repo: Path, *, stage: str) -> None:
    rdir = resolve_task_path(repo, "TASK-0001", "reviews")
    rid = f"REV-{9001 + len(list(rdir.glob('REV-*-r*.json'))):04d}"
    ctx = build_review_context(repo, "TASK-0001", stage)
    record_review(
        repo,
        "TASK-0001",
        actor="reviewer",
        input_path={
            "schema_version": "1.0",
            "review_id": rid,
            "review_stage": stage,
            "recorded_at": "2026-08-22T01:00:00Z",
            "context_sha256": ctx["context_sha256"],
            "outcome": "APPROVE",
            "summary": f"current {stage} context approved",
            "findings": [],
        },
    )


def _approve_code(repo: Path, *, reason: str) -> None:
    resolve_task_path(repo, "TASK-0001", "review-package.md").write_text(
        review_package(), encoding="utf-8"
    )
    _record_structured_review(repo, stage="implementation")
    assert (
        main(["approve", "TASK-0001", "--type", "code", "--actor", "reviewer", "--reason", reason])
        == 0
    )


@pytest.mark.parametrize(
    ("review", "expected_level", "expected_check_ids"),
    [(False, "V0", V0_CHECK_IDS), (True, "V1", V1_CHECK_IDS)],
)
def test_v0_v1_evidence_reproduction_and_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    review: bool,
    expected_level: str,
    expected_check_ids: tuple[str, ...],
) -> None:
    repo = _prepare_real_policy_plan(tmp_path, monkeypatch, review=review)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _full_category_plan())
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    ev = read_task_json(repo, "TASK-0001", "evidence.json", contract_name="evidence")
    assert ev["verification_level"] == expected_level
    assert tuple(c["check_id"] for c in ev["checks"]) == expected_check_ids
    run_dir = repo / ".ai/tasks/TASK-0001" / Path(ev["checks"][0]["stdout_log_ref"]).parent
    _assert_no_known_paths(ev, (Path(sys.executable), repo, run_dir))
    for chk in ev["checks"]:
        assert all(
            tok in chk["command_summary"]
            for tok in ("${PYTHON}", "-c", "chapter-five-checks-passed")
        )
    assert (
        ev["reproduce_command"][:3] == ["python", "-m", "aiflow"]
        and main(ev["reproduce_command"][3:]) == 0
    )
    if review:
        _approve_code(repo, reason="chapter exit review")
    assert main(["gate", "TASK-0001", "--format", "json"]) == 0
    assert not (repo / ".coverage").exists() and not (repo / "coverage.xml").exists()


def test_failed_evidence_and_logs_are_retained_after_reasoned_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _prepare_gate(tmp_path, monkeypatch)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan(failed=True))
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    failed = read_task_json(repo, "TASK-0001", "evidence.json", contract_name="evidence")
    failed_ref = failed["checks"][0]["stdout_log_ref"]
    failed_log = resolve_task_path(repo, "TASK-0001", failed_ref)
    failed_archive = resolve_task_path(
        repo, "TASK-0001", f"logs/{Path(failed_ref).parts[1]}/evidence.json"
    )
    assert (
        failed["conclusion"] == "failed"
        and failed_log.is_file()
        and main(["gate", "TASK-0001", "--format", "json"]) == 2
    )

    assert (
        main(
            [
                "begin",
                "TASK-0001",
                "--actor",
                "implementer",
                "--reason",
                "fix the failed verification",
            ]
        )
        == 0
    )
    impl = repo / "src/module.py"
    impl.parent.mkdir(exist_ok=True)
    impl.write_text("fixed after failed verification\n", encoding="utf-8")
    _commit(repo, "fix failed verification", "src/module.py")
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    passed = read_task_json(repo, "TASK-0001", "evidence.json", contract_name="evidence")
    assert (
        passed["conclusion"] == "passed"
        and passed["checks"][0]["stdout_log_ref"] != failed_ref
        and failed_log.is_file()
    )
    assert (
        json.loads(failed_archive.read_text("utf-8"))["conclusion"] == "failed"
        and main(["gate", "TASK-0001", "--format", "json"]) == 0
    )


def test_governance_attestation_and_review_business_change_flows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    auto_repo = _prepare_gate(tmp_path / "auto", monkeypatch)
    subj = load_task_record(auto_repo, "TASK-0001").task["subject_commit"]
    resolve_task_path(auto_repo, "TASK-0001", "attestation.md").write_text(
        "governance attestation\n", encoding="utf-8"
    )
    _commit(auto_repo, "task governance attestation", ".ai/tasks/TASK-0001/attestation.md")
    assert (
        main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
        and load_task_record(auto_repo, "TASK-0001").task["subject_commit"] == subj
    )
    ci_run = tmp_path / "chapter-ci-run"
    ci_run.mkdir()
    ci_ev = ci_run / "evidence.json"
    assert (
        main(["verify", "TASK-0001", "--ci", "--ci-run-dir", str(ci_run), "--output", str(ci_ev)])
        == 0
    )
    assert main(["gate", "TASK-0001", "--evidence", str(ci_ev), "--format", "json"]) == 0
    rec = json.loads(ci_ev.read_text("utf-8"))
    repro = rec["reproduce_command"]
    assert rec["attestation_governance_only"] and repro[:6] == [
        "python",
        "-m",
        "aiflow",
        "verify",
        "TASK-0001",
        "--ci",
    ]
    assert (
        repro[repro.index("--ci-run-dir") + 1] == "${CI_RUN_DIR}"
        and repro[repro.index("--output") + 1] == "${CI_EVIDENCE}"
    )
    _assert_no_known_paths(rec, (Path(sys.executable), auto_repo, ci_run, ci_ev))
    assert "${PYTHON}" in rec["checks"][0]["command_summary"]

    rev_repo = _prepare_gate(tmp_path / "rev", monkeypatch, review=True)
    _approve_code(rev_repo, reason="approve first review snapshot")
    assert main(["gate", "TASK-0001", "--format", "json"]) == 0
    r_subj = load_task_record(rev_repo, "TASK-0001").task["subject_commit"]
    _commit(
        rev_repo,
        "review evidence attestation",
        ".ai/tasks/TASK-0001/evidence.json",
        ".ai/tasks/TASK-0001/approvals.json",
        ".ai/tasks/TASK-0001/events.jsonl",
    )
    r_ci = tmp_path / "review-ci"
    r_ci.mkdir()
    ext = r_ci / "evidence.json"
    assert (
        main(["verify", "TASK-0001", "--ci", "--ci-run-dir", str(r_ci), "--output", str(ext)]) == 0
    )
    assert main(["gate", "TASK-0001", "--evidence", str(ext), "--format", "json"]) == 0
    assert load_task_record(rev_repo, "TASK-0001").task["subject_commit"] == r_subj

    impl = rev_repo / "src/module.py"
    impl.parent.mkdir(exist_ok=True)
    impl.write_text("reviewed business update\n", encoding="utf-8")
    _commit(rev_repo, "review business update", "src/module.py")
    assert (
        main(["gate", "TASK-0001", "--format", "json"]) == 2
        and main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    )
    capsys.readouterr()
    assert main(["gate", "TASK-0001", "--format", "json"]) == 2
    assert "GATE_CODE_APPROVAL_STALE" in json.loads(capsys.readouterr().out)["reason_codes"]
    _approve_code(rev_repo, reason="approve updated review snapshot")
    assert main(["gate", "TASK-0001", "--format", "json"]) == 0


def test_business_commit_stales_gate_until_reverification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _prepare_gate(tmp_path, monkeypatch)
    impl = repo / "src/module.py"
    impl.parent.mkdir(exist_ok=True)
    for text in ("changed after evidence\n", "second implementation snapshot\n"):
        impl.write_text(text, encoding="utf-8")
        _commit(repo, text.strip(), "src/module.py")
        assert main(["gate", "TASK-0001", "--format", "json"]) == 2
        assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
        assert main(["gate", "TASK-0001", "--format", "json"]) == 0


@pytest.mark.parametrize(
    ("plan_builder", "reason_code", "timed_out"),
    [
        (_missing_tool_plan, "VERIFICATION_TOOL_MISSING", False),
        (_timeout_plan, "RUNNER_TIMEOUT", True),
    ],
)
def test_missing_tool_and_timeout_produce_failed_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plan_builder, reason_code: str, timed_out: bool
) -> None:
    repo = _prepare_gate(tmp_path, monkeypatch)
    monkeypatch.setattr(verification_service, "parse_verification_plan", plan_builder())
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    ev = read_task_json(repo, "TASK-0001", "evidence.json", contract_name="evidence")
    assert (
        ev["conclusion"] == "failed"
        and ev["checks"][0]["reason_code"] == reason_code
        and ev["checks"][0]["timed_out"] is timed_out
    )
    assert load_task_record(repo, "TASK-0001").task["current_state"] == "FAILED"
    assert any(
        json.loads(p.read_text("utf-8"))["checks"][0]["reason_code"] == reason_code
        for p in resolve_task_path(repo, "TASK-0001", "logs").glob("*/evidence.json")
    )


@pytest.mark.parametrize("kind", ["spec_changed", "policy_changed"])
def test_spec_or_policy_change_recovers_via_escalate_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    repo = _prepare_gate(tmp_path, monkeypatch)
    task = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    unit = task["decision_units"][0]
    unit["impact"] = {"level": "medium"}
    unit["change_characteristics"].update(
        {"mechanical": False, "behavior_changed": True, "code_modified": True}
    )
    if kind == "spec_changed":
        spec = resolve_task_path(repo, "TASK-0001", "spec.md")
        spec.write_text(spec.read_text("utf-8") + "\nChanged requirement.\n", encoding="utf-8")
        atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), task)
    else:
        pp = repo / ".ai/policy/routing.yaml"
        pp.write_text(
            pp.read_text("utf-8").replace(
                "Multiple reasonable business directions require a user choice.",
                "Multiple reasonable business directions require an explicit user choice.",
            ),
            encoding="utf-8",
        )
        task["allowed_scope"].append(".ai/policy/**")
        unit["impact_scope"].append(".ai/policy/routing.yaml")
        atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), task)
        _commit(repo, "update verification policy explanation", ".ai/policy/routing.yaml")
        assert main(["sync", "TASK-0001", "--actor", "implementer"]) == 0
    resolve_task_path(repo, "TASK-0001", "resolution.md").write_text(
        "reviewed recovery\n", encoding="utf-8"
    )
    assert (
        main(
            [
                "escalate",
                "TASK-0001",
                "--to",
                "REVIEW",
                "--reason-code",
                kind,
                "--impact",
                "binding changed",
                "--next-step",
                "reclassify and reapprove",
                "--actor",
                "implementer",
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "resolve",
                "TASK-0001",
                "--condition",
                kind,
                "--evidence-ref",
                "resolution.md",
                "--reason",
                "ready",
                "--actor",
                "implementer",
            ]
        )
        == 0
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    assert main(["freeze", "TASK-0001", "--actor", "specifier"]) == 0
    _record_structured_review(repo, stage="design")
    assert (
        main(
            [
                "approve",
                "TASK-0001",
                "--type",
                "spec",
                "--actor",
                "reviewer",
                "--reason",
                "revised approved",
            ]
        )
        == 0
    )
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    _approve_code(repo, reason="recovered implementation approved")
    assert main(["gate", "TASK-0001", "--format", "json"]) == 0


@pytest.mark.parametrize(
    ("changed_artifact", "expected"),
    [("spec", "GATE_SPEC_STALE"), ("policy", "GATE_CLASSIFICATION_STALE")],
)
def test_specification_and_policy_changes_invalidate_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed_artifact: str,
    expected: str,
) -> None:
    repo = _prepare_gate(tmp_path, monkeypatch)
    capsys.readouterr()
    if changed_artifact == "spec":
        p = resolve_task_path(repo, "TASK-0001", "spec.md")
        p.write_text(p.read_text("utf-8") + "\nChanged requirement.\n", encoding="utf-8")
    else:
        p = repo / ".ai/policy/routing.yaml"
        p.write_text(
            p.read_text("utf-8").replace(
                "Multiple reasonable business directions require a user choice.",
                "Multiple reasonable business directions require an explicit user choice.",
            ),
            encoding="utf-8",
        )
    assert main(["gate", "TASK-0001", "--format", "json"]) == 2
    assert expected in json.loads(capsys.readouterr().out)["reason_codes"]
