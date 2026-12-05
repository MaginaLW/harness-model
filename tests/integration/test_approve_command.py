"""Integration coverage for independent spec, code, and action approvals."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_answer_command import specification
from test_begin_close_commands import classification as base_classification
from test_begin_close_commands import commit_all, create_repository, start

from aiflow import approval as approval_service
from aiflow.classification_service import _stable_input
from aiflow.cli import main
from aiflow.decision_units import parse_decision_units
from aiflow.errors import StorageError
from aiflow.policy import load_policy_bundle
from aiflow.storage import atomic_write_json, read_task_json, read_task_yaml, resolve_task_path
from aiflow.task_service import freeze_task, load_task_record, transition_task_record
from tests._support import seed_tree_sha256
from tests.e2e.scenario_support import cli_fail, cli_ok
from tests.e2e.scenario_support import review_package as _shared_review_package

_DEFAULT_CREATE_REPOSITORY = create_repository
_SEED_BASE: Path | None = None
_SEEDS: dict[str, tuple[Path, str]] = {}


@pytest.fixture(scope="module", autouse=True)
def _approve_module_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _SEED_BASE
    _SEED_BASE = tmp_path_factory.mktemp("approve-cmd-seeds")
    _SEEDS.clear()
    try:
        yield
        for s, (sp, exp) in _SEEDS.items():
            assert seed_tree_sha256(sp) == exp, f"Approve seed {s!r} mutated"
    finally:
        _SEEDS.clear()
        _SEED_BASE = None


def review_package() -> str:
    return _shared_review_package()


def _classification(repository: Path) -> dict[str, object]:
    t = read_task_yaml(repository, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(t, dict)
    pol = load_policy_bundle(repository)
    doc = base_classification("REVIEW")
    doc.update(
        classification_input_sha256=_stable_input(t, parse_decision_units(t)),
        policy_version=pol.policy_version,
        policy_sha256=pol.sha256,
        base_commit=t["base_commit"],
        subject_commit=t["subject_commit"],
        effective_route="REVIEW",
        effective_verification_level="V1",
    )
    doc["classifications"][0].update(policy_version=pol.policy_version, policy_sha256=pol.sha256)
    return doc


def _populate_prepared_repository(
    repository: Path, monkeypatch: pytest.MonkeyPatch, *, state: str
) -> Path:
    start(repository, monkeypatch)
    (repository / ".ai/task-sequence").unlink(missing_ok=True)
    resolve_task_path(repository, "TASK-0001", "spec.md").write_text(
        specification(), encoding="utf-8"
    )
    freeze_task(repository, "TASK-0001", actor="specifier")
    atomic_write_json(
        resolve_task_path(repository, "TASK-0001", "classification.json"),
        _classification(repository),
    )
    transition_task_record(
        repository,
        "TASK-0001",
        target_state="CLASSIFIED",
        event_type="classification_recorded",
        actor="classifier",
        payload={},
        satisfied_preconditions={"classification_available"},
    )
    if state == "WAITING_FOR_SPEC_REVIEW":
        transition_task_record(
            repository,
            "TASK-0001",
            target_state=state,
            event_type="spec_review_required",
            actor="classifier",
            payload={},
            satisfied_preconditions={"classification_route_selected"},
        )
    elif state == "WAITING_FOR_FINAL_REVIEW":
        for tgt, et, act, pre in [
            (
                "READY_TO_IMPLEMENT",
                "implementation_ready",
                "classifier",
                {"classification_route_selected"},
            ),
            ("IMPLEMENTING", "implementation_started", "implementer", {"readiness_satisfied"}),
            ("VERIFYING", "verification_started", "verifier", {"implementation_complete"}),
            ("VERIFIED", "verification_passed", "verifier", {"verification_passed"}),
            (state, "final_review_required", "verifier", {"final_review_required"}),
        ]:
            transition_task_record(
                repository,
                "TASK-0001",
                target_state=tgt,
                event_type=et,
                actor=act,
                payload={},
                satisfied_preconditions=pre,
            )
    elif state != "CLASSIFIED":
        raise AssertionError(f"unsupported test state: {state}")
    return repository


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, state: str) -> Path:
    if create_repository is not _DEFAULT_CREATE_REPOSITORY or _SEED_BASE is None:
        return _populate_prepared_repository(
            create_repository(tmp_path / "repository"), monkeypatch, state=state
        )
    if state not in _SEEDS:
        sr = _SEED_BASE / f"seed-{len(_SEEDS)}" / "repository"
        _DEFAULT_CREATE_REPOSITORY(sr)
        with pytest.MonkeyPatch.context() as mp:
            _populate_prepared_repository(sr, mp, state=state)
        _SEEDS[state] = (sr, seed_tree_sha256(sr))
    repo = tmp_path / "repository"
    shutil.copytree(_SEEDS[state][0], repo, copy_function=shutil.copyfile)
    monkeypatch.chdir(repo)
    return repo


def _evidence(repository: Path, *, conclusion: str = "passed") -> dict[str, object]:
    t = load_task_record(repository, "TASK-0001").task
    cls = read_task_json(
        repository, "TASK-0001", "classification.json", contract_name="classification"
    )
    assert isinstance(cls, dict)
    return {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "decision_unit_ids": ["DU-001"],
        "repository_id": t["repository_id"],
        "branch": t["branch"],
        "base_commit": t["base_commit"],
        "subject_commit": t["subject_commit"],
        "spec_sha256": t["frozen_spec_sha256"],
        "policy_sha256": cls["policy_sha256"],
        "classification_input_sha256": cls["classification_input_sha256"],
        "verification_level": "V1",
        "mode": "local",
        "checks": [
            {
                "check_id": "pytest",
                "category": "pytest",
                "status": conclusion,
                "reason_code": None,
                "required": True,
                "exit_code": 0,
                "timed_out": False,
                "duration_ms": 1,
                "stdout_log_ref": "logs/run/pytest.stdout.log",
                "stderr_log_ref": "logs/run/pytest.stderr.log",
                "command_summary": "python -m pytest",
                "tool_version": "test",
            }
        ],
        "unverified_scenarios": [],
        "conclusion": conclusion,
        "generated_at": "2026-08-21T01:00:00Z",
        "reproduce_command": ["python", "-m", "pytest"],
    }


def _record_review(repository: Path, tmp_path: Path, *, stage: str, review_id: str) -> None:
    cp = tmp_path / f"{review_id}-context.json"
    assert main(["review", "context", "TASK-0001", "--stage", stage, "--output", str(cp)]) == 0
    ctx = json.loads(cp.read_text(encoding="utf-8"))
    rp = tmp_path / f"{review_id}.json"
    atomic_write_json(
        rp,
        {
            "schema_version": "1.0",
            "review_id": review_id,
            "review_stage": stage,
            "recorded_at": "2026-08-22T01:00:00Z",
            "context_sha256": ctx["context_sha256"],
            "outcome": "APPROVE",
            "summary": "ok",
            "findings": [],
        },
    )
    assert main(["review", "record", "TASK-0001", "--input", str(rp), "--actor", "reviewer"]) == 0


@pytest.mark.parametrize("mode", [None, "direct_human", "standing_delegation"])
def test_spec_approval_persists_all_review_units_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str | None
) -> None:
    repo = _prepare(tmp_path, monkeypatch, state="WAITING_FOR_SPEC_REVIEW")
    args = ["approve", "TASK-0001", "--type", "spec", "--actor", "reviewer", "--reason", "ok"] + (
        ["--authorization-mode", mode] if mode else []
    )
    assert (
        main(args) == 1
        and load_task_record(repo, "TASK-0001").task["current_state"] == "WAITING_FOR_SPEC_REVIEW"
    )
    _record_review(repo, tmp_path, stage="design", review_id="REV-0001")
    assert main(args) == 0
    first, apps = (
        load_task_record(repo, "TASK-0001"),
        read_task_json(repo, "TASK-0001", "approvals.json"),
    )
    assert (
        first.task["current_state"] == "READY_TO_IMPLEMENT"
        and len(apps) == 1
        and apps[0]["approval_type"] == "spec"
    )
    assert (apps[0].get("authorization_mode") if mode else "authorization_mode" not in apps[0]) == (
        mode or True
    )
    assert main(args) == 0 and load_task_record(repo, "TASK-0001").events == first.events


def test_approve_rejects_bad_auth_tampered_spec_wrong_state_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as caught:
        cli_ok(
            "approve TASK-0001 --type spec --actor reviewer --reason r --authorization-mode unknown"
        )
    assert caught.value.code == 2 and "--authorization-mode" in capsys.readouterr().err

    repo = _prepare(tmp_path / "tamper", monkeypatch, state="WAITING_FOR_SPEC_REVIEW")
    sp = resolve_task_path(repo, "TASK-0001", "spec.md")
    sp.write_text(sp.read_text(encoding="utf-8") + "\nchanged\n", encoding="utf-8")
    cmd = "approve TASK-0001 --type spec --actor reviewer --reason approved"
    bef = load_task_record(repo, "TASK-0001")
    cli_fail(cmd)
    assert load_task_record(repo, "TASK-0001").events == bef.events

    other = _prepare(tmp_path / "other", monkeypatch, state="CLASSIFIED")
    cli_fail(cmd)
    assert load_task_record(other, "TASK-0001").task["current_state"] == "CLASSIFIED"

    rec_repo = _prepare(tmp_path / "recover", monkeypatch, state="WAITING_FOR_SPEC_REVIEW")
    _record_review(rec_repo, tmp_path / "recover", stage="design", review_id="REV-0004")
    orig = approval_service._persist_event_and_task
    monkeypatch.setattr(
        approval_service,
        "_persist_event_and_task",
        lambda *_a, **_kw: (_ for _ in ()).throw(StorageError("inj", code="STORAGE_WRITE_FAILED")),
    )
    cli_fail(cmd)
    assert resolve_task_path(rec_repo, "TASK-0001", "approval_pending.json").is_file()
    monkeypatch.setattr(approval_service, "_persist_event_and_task", orig)
    cli_ok(cmd)
    rec = load_task_record(rec_repo, "TASK-0001")
    assert (
        rec.task["current_state"] == "READY_TO_IMPLEMENT"
        and not resolve_task_path(rec_repo, "TASK-0001", "approval_pending.json").exists()
    )


def test_code_approval_preconditions_worktree_and_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _prepare(tmp_path / "ok", monkeypatch, state="WAITING_FOR_FINAL_REVIEW")
    cmd = "approve TASK-0001 --type code --actor reviewer --reason approved"
    cli_fail(cmd)
    resolve_task_path(repo, "TASK-0001", "review-package.md").write_text(
        review_package(), encoding="utf-8"
    )
    cli_fail(cmd)
    atomic_write_json(resolve_task_path(repo, "TASK-0001", "evidence.json"), _evidence(repo))
    cli_fail(cmd)
    _record_review(repo, tmp_path / "ok", stage="implementation", review_id="REV-0002")
    cli_ok(cmd)
    rec, apps = (
        load_task_record(repo, "TASK-0001"),
        read_task_json(repo, "TASK-0001", "approvals.json"),
    )
    assert (
        rec.task["current_state"] == "APPROVED_FOR_MERGE"
        and apps[-1]["approval_type"] == "code"
        and "evidence_sha256" in apps[-1]
    )

    for kind in ("dirty", "committed"):
        r2 = _prepare(tmp_path / kind, monkeypatch, state="WAITING_FOR_FINAL_REVIEW")
        resolve_task_path(r2, "TASK-0001", "review-package.md").write_text(
            review_package(), encoding="utf-8"
        )
        atomic_write_json(resolve_task_path(r2, "TASK-0001", "evidence.json"), _evidence(r2))
        _record_review(r2, tmp_path / kind, stage="implementation", review_id="REV-0003")
        (r2 / "tracked.txt").write_text(f"{kind}\n", encoding="utf-8")
        if kind == "committed":
            commit_all(r2, "business change")
        cli_fail(cmd)
        assert load_task_record(r2, "TASK-0001").task["current_state"] == "WAITING_FOR_FINAL_REVIEW"

    r_act = _prepare(tmp_path / "act", monkeypatch, state="CLASSIFIED")
    subj = load_task_record(r_act, "TASK-0001").task["subject_commit"]
    ap = tmp_path / "action.json"
    base = {
        "decision_unit_id": "DU-001",
        "action_type": "notify",
        "target": "issue-1",
        "parameter_summary": "p",
        "subject_commit": subj,
        "conditions": ["c"],
        "expires_at": "2099-01-01T00:00:00Z",
        "single_use": True,
    }
    ap.write_text(json.dumps(base), encoding="utf-8")
    acmd = f"approve TASK-0001 --type action --actor reviewer --reason approved --action-file {ap}"
    cli_ok(acmd)
    first, apps2 = (
        load_task_record(r_act, "TASK-0001"),
        read_task_json(r_act, "TASK-0001", "approvals.json"),
    )
    assert apps2[-1]["approval_type"] == "action" and "action_sha256" in apps2[-1]
    cli_ok(acmd)
    assert load_task_record(r_act, "TASK-0001").events == first.events
    for bad in (
        {**base, "action_type": "targeted_mutation_v2", "target": "TASK-0001"},
        {**base, "conditions": [], "expires_at": "2020-01-01T00:00:00Z", "single_use": False},
    ):
        ap.write_text(json.dumps(bad), encoding="utf-8")
        cli_fail(acmd)
        assert load_task_record(r_act, "TASK-0001").events == first.events
