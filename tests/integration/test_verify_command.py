"""Integration coverage for local and read-only CI verification lifecycles."""

from __future__ import annotations

import atexit
import json
import shutil
import sys
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest
from test_begin_close_commands import commit_all, create_repository, make_ready, run_git, start

from aiflow import cli, mutation_evidence, mutation_runner, verification_service
from aiflow.approval import canonical_action_sha256, validate_action_file
from aiflow.cli import build_parser, main
from aiflow.decision_units import classification_input_digest, parse_decision_units
from aiflow.errors import ContractError, StorageError
from aiflow.mutation_manifest import load_mutation_manifest
from aiflow.review_service import ReviewAssessment, build_review_context
from aiflow.storage import atomic_write_json, atomic_write_yaml, read_task_json, resolve_task_path
from aiflow.task_service import load_task_record
from aiflow.verification import (
    VerificationCheck,
    VerificationContext,
    VerificationExecution,
    VerificationPlan,
)
from aiflow.verification_service import VerifyResult
from tests._support import seed_tree_sha256

_SEED_BASE_DIR: Path | None = None
_SEED_ENTRIES: dict[str, tuple[Path, str]] = {}
_FALLBACK_TEMPDIRS: list[tempfile.TemporaryDirectory[str]] = []
_ATEXIT = False


def _cleanup_seeds() -> None:
    while _FALLBACK_TEMPDIRS:
        _FALLBACK_TEMPDIRS.pop().cleanup()


def _mutation_artifact(outcome: str = "killed", task_id: str = "TASK-0001") -> dict[str, object]:
    results = [
        {"mutation_id": f"MUT-V2-{i:03d}", "outcome": outcome, "log_ref": None} for i in range(1, 6)
    ]
    return {
        "evidence_ref": (
            f".ai/tasks/{task_id}/logs/MUTRUN-20260825T120000Z-"
            "0000000000000000/targeted-mutation/evidence.json"
        ),
        "mutation_evidence_sha256": "1" * 64,
        "manifest_ref": ".ai/mutations/phase-02-critical-manifest.json",
        "results": results,
        "uncovered_mutation_ids": []
        if outcome == "killed"
        else [r["mutation_id"] for r in results],
    }


def _plan(*, failed: bool = False):
    def build(_bundle, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        run_dir = (
            ctx.ci_run_dir.resolve()
            if ctx.ci_run_dir is not None
            else (ctx.repository_root / f".ai/tasks/{ctx.task_id}/logs/{ctx.run_id}").resolve()
        )
        argv = (
            sys.executable,
            "-c",
            "import sys; print('checked'); sys.exit(1)" if failed else "print('checked')",
        )
        cwd = ctx.repository_root.resolve()
        chk = VerificationCheck("smoke", level, argv, {}, cwd, 10, True, "exit_zero")
        return VerificationPlan(
            level,
            run_dir,
            (chk,),
            (VerificationExecution("EXEC-001", argv, {}, cwd, 10, ("smoke",)),),
            (),
            (),
            ctx.subject_commit,
        )

    return build


def _v2_plan_builder(
    levels_out: list[str] | None = None,
    *,
    fail_acceptance: bool = False,
    extra_exec_limit: int = 2,
    parser_override: str | None = None,
):
    base = _plan()

    def build(bundle, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        if levels_out is not None:
            levels_out.append(level)
        prefix = base(bundle, ctx, level=level)
        cwd = ctx.repository_root.resolve()
        extras = (
            VerificationCheck(
                "acceptance",
                "V2",
                (
                    sys.executable,
                    "-c",
                    "import sys; sys.exit(1)" if fail_acceptance else "print('acceptance')",
                ),
                {},
                cwd,
                10,
                True,
                parser_override or "pytest",
            ),
            VerificationCheck(
                "integration",
                "V2",
                (sys.executable, "-c", "print('integration')"),
                {},
                cwd,
                10,
                True,
                parser_override or "pytest",
            ),
            VerificationCheck(
                "targeted_mutation",
                "V2",
                (sys.executable, "-m", "aiflow", "--help"),
                {},
                cwd,
                10,
                True,
                "exit_zero",
            ),
            VerificationCheck(
                "independent_verifier",
                "V2",
                (sys.executable, "-m", "aiflow", "--help"),
                {},
                cwd,
                10,
                True,
                "exit_zero",
            ),
        )
        ex = tuple(
            VerificationExecution(
                f"EXEC-V2-{i:03d}", c.argv, c.environment, c.cwd, c.timeout_seconds, (c.check_id,)
            )
            for i, c in enumerate(extras[:extra_exec_limit], start=1)
        )
        return VerificationPlan(
            level,
            prefix.run_dir,
            (*prefix.checks, *extras),
            (*prefix.executions, *ex),
            (),
            (),
            prefix.comparison_subject,
        )

    return build


@pytest.fixture(scope="module", autouse=True)
def _verify_module_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _SEED_BASE_DIR
    _SEED_BASE_DIR = tmp_path_factory.mktemp("verify-cmd-seeds")
    _SEED_ENTRIES.clear()
    try:
        yield
        for k, (p, expected) in _SEED_ENTRIES.items():
            assert seed_tree_sha256(p) == expected, f"Module seed repository {k!r} mutated"
    finally:
        _SEED_ENTRIES.clear()
        _SEED_BASE_DIR = None


def _enable_v2(repository: Path) -> None:
    cls = read_task_json(
        repository, "TASK-0001", "classification.json", contract_name="classification"
    )
    assert isinstance(cls, dict)
    cls["schema_version"], cls["effective_verification_level"] = "2.0", "V2"
    entry = cls["classifications"][0]
    assert isinstance(entry, dict)
    entry.update(
        {
            "verification_level": "V2",
            "verification_rule_ids": [
                "VERIFICATION-V2-ACCEPTANCE-REQUIRED",
                "VERIFICATION-V2-INTEGRATION-REQUIRED",
                "VERIFICATION-V2-TARGETED-MUTATION-REQUIRED",
                "VERIFICATION-V2-INDEPENDENT-VERIFIER-REQUIRED",
            ],
            "verification_explanations": ["V2 verification is required."],
        }
    )
    atomic_write_json(resolve_task_path(repository, "TASK-0001", "classification.json"), cls)


def _enable_v2_action_requirement(repo: Path) -> None:
    task = load_task_record(repo, "TASK-0001").task
    unit = task["decision_units"][0]
    assert isinstance(unit, dict)
    unit["permission_requirements"] = ["action_approval"]
    unit["verification_requirements"] = {
        k: True
        for k in (
            "acceptance_required",
            "integration_required",
            "targeted_mutation_required",
            "independent_verifier_required",
        )
    }
    atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), task)
    cls = read_task_json(repo, "TASK-0001", "classification.json", contract_name="classification")
    assert isinstance(cls, dict)
    cls["classification_input_sha256"] = classification_input_digest(
        task, parse_decision_units(task)
    )
    atomic_write_json(resolve_task_path(repo, "TASK-0001", "classification.json"), cls)


def _approve_v2_action(repo: Path, suffix: str) -> tuple[Path, str]:
    rec = load_task_record(repo, "TASK-0001")
    cls = read_task_json(repo, "TASK-0001", "classification.json", contract_name="classification")
    assert isinstance(cls, dict)
    action_path = resolve_task_path(repo, "TASK-0001", f"action-v2-targeted-mutation-{suffix}.json")
    atomic_write_json(
        action_path,
        {
            "decision_unit_id": "DU-001",
            "classification_input_sha256": cls["classification_input_sha256"],
            "action_type": "targeted_mutation_v2",
            "target": "TASK-0001",
            "parameter_summary": (
                f"fixed V2 mutation collection {suffix}; one runner; five worktrees maximum"
            ),
            "subject_commit": rec.task["subject_commit"],
            "conditions": [
                f"Action {suffix}: launch, failure, or interruption consumes approval; no retry."
            ],
            "expires_at": "2999-01-01T00:00:00Z",
            "single_use": True,
        },
    )
    assert (
        main(
            [
                "approve",
                "TASK-0001",
                "--type",
                "action",
                "--actor",
                "user",
                "--reason",
                f"approve {suffix}",
                "--action-file",
                str(action_path),
            ]
        )
        == 0
    )
    approvals = read_task_json(repo, "TASK-0001", "approvals.json")
    assert isinstance(approvals, list)
    return action_path, str(approvals[-1]["action_sha256"])


def _build_seed_repo(key: str, repo: Path) -> None:
    if key.startswith("prepared:"):
        route = key.split(":", 1)[1]
        create_repository(repo)
        with pytest.MonkeyPatch.context() as mp:
            start(repo, mp)
            make_ready(repo, route=route, valid_approval=route == "REVIEW")
            if route == "REVIEW":
                app = read_task_json(repo, "TASK-0001", "approvals.json")
                app[0]["base_commit"] = load_task_record(repo, "TASK-0001").task["base_commit"]
                atomic_write_json(resolve_task_path(repo, "TASK-0001", "approvals.json"), app)
            assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
    elif key == "v2_prepared":
        shutil.copytree(_get_seed_repo("prepared:AUTO"), repo)
        _enable_v2(repo)
    elif key == "v2_action_required":
        shutil.copytree(_get_seed_repo("v2_prepared"), repo)
        _enable_v2_action_requirement(repo)
    elif key == "v2_action_approved":
        shutil.copytree(_get_seed_repo("v2_action_required"), repo)
        with pytest.MonkeyPatch.context() as mp:
            mp.chdir(repo)
            _approve_v2_action(repo, "001")
    elif key == "verified_v1":
        shutil.copytree(_get_seed_repo("prepared:AUTO"), repo)
        with pytest.MonkeyPatch.context() as mp:
            mp.chdir(repo)
            mp.setattr(verification_service, "parse_verification_plan", _plan())
            assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    elif key == "verified_v2":
        shutil.copytree(_get_seed_repo("verified_v1"), repo)
        _enable_v2(repo)
    elif key == "interrupted":
        shutil.copytree(_get_seed_repo("prepared:AUTO"), repo)
        with pytest.MonkeyPatch.context() as mp:
            mp.chdir(repo)
            mp.setattr(verification_service, "parse_verification_plan", _plan())
            mp.setattr(
                verification_service,
                "_execute_plan",
                lambda *_a, **_k: (_ for _ in ()).throw(KeyboardInterrupt()),
            )
            with pytest.raises(KeyboardInterrupt):
                main(["verify", "TASK-0001", "--actor", "implementer"])
        assert load_task_record(repo, "TASK-0001").task["current_state"] == "VERIFYING"
    else:
        raise AssertionError(f"Unknown seed: {key!r}")


def _get_seed_repo(key: str) -> Path:
    global _ATEXIT, _SEED_BASE_DIR
    if key in _SEED_ENTRIES:
        return _SEED_ENTRIES[key][0]
    if _SEED_BASE_DIR is None:
        td = tempfile.TemporaryDirectory(prefix="verify-cmd-seeds-", ignore_cleanup_errors=True)
        _FALLBACK_TEMPDIRS.append(td)
        if not _ATEXIT:
            atexit.register(_cleanup_seeds)
            _ATEXIT = True
        _SEED_BASE_DIR = Path(td.name)
    repo = _SEED_BASE_DIR / key.replace(":", "-")
    try:
        _build_seed_repo(key, repo)
    except Exception:
        shutil.rmtree(repo, ignore_errors=True)
        raise
    _SEED_ENTRIES[key] = (repo, seed_tree_sha256(repo))
    return repo


def _clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str) -> Path:
    repo = tmp_path / "repository"
    shutil.copytree(_get_seed_repo(key), repo)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    return repo


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, route: str = "AUTO") -> Path:
    return _clone(tmp_path, monkeypatch, f"prepared:{route}")


def _prepare_v2_action(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = _clone(tmp_path, monkeypatch, "v2_action_approved")
    rec = load_task_record(repo, "TASK-0001")
    subject = str(rec.task["subject_commit"])
    verification_service._start_local_verification(repo, "TASK-0001", rec, "verifier")
    action_path = resolve_task_path(repo, "TASK-0001", "action-v2-targeted-mutation-001.json")
    digest = str(read_task_json(repo, "TASK-0001", "approvals.json")[-1]["action_sha256"])
    return (
        repo,
        action_path,
        digest,
        subject,
        *mutation_evidence._validate_bindings(repo, "TASK-0001", subject),
    )


def _task_tree_bytes(repo: Path) -> dict[Path, bytes]:
    root = resolve_task_path(repo, "TASK-0001")
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _patch_v2_ci(
    monkeypatch: pytest.MonkeyPatch,
    source: dict[str, object],
    *,
    snap_err: str | None = None,
    ctx_err: str | None = None,
    ev_fresh: str = "fresh",
) -> None:
    orig_read = verification_service.read_task_json
    monkeypatch.setattr(
        verification_service,
        "read_task_json",
        lambda *a, **k: source if len(a) >= 3 and a[2] == "evidence.json" else orig_read(*a, **k),
    )
    monkeypatch.setattr(
        verification_service,
        "validate_v2_snapshot",
        (lambda *_a: (_ for _ in ()).throw(ContractError("s", code=snap_err)))
        if snap_err
        else (lambda *_a: None),
    )
    monkeypatch.setattr(
        verification_service,
        "evaluate_freshness",
        lambda k, *_a: SimpleNamespace(status=ev_fresh if k == "evidence" else "fresh"),
    )
    monkeypatch.setattr(verification_service, "load_verifier_context", lambda *_a: object())
    monkeypatch.setattr(verification_service, "build_verifier_context", lambda *_a: object())
    monkeypatch.setattr(
        verification_service,
        "validate_verifier_context_current",
        (lambda *_a: (_ for _ in ()).throw(ContractError("c", code=ctx_err)))
        if ctx_err
        else (lambda *_a: None),
    )
    design, impl = (
        ReviewAssessment({"context_sha256": "d" * 64}, {"review_id": "REV-0001"}),
        ReviewAssessment({"context_sha256": "i" * 64}, {"review_id": "REV-0002"}),
    )
    monkeypatch.setattr(
        verification_service,
        "latest_review_assessment",
        lambda *_a, **_k: impl if _a[2] == "implementation" else design,
    )


def test_v2_mutation_collection_seam_records_once_then_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str]] = []
    art = _mutation_artifact()
    ref = str(art["evidence_ref"])
    expected = mutation_evidence.TargetedMutationFacts(
        True,
        None,
        ref,
        str(art["mutation_evidence_sha256"]),
        str(art["manifest_ref"]),
        tuple(art["results"]),
    )  # type: ignore[arg-type]
    monkeypatch.setattr(
        verification_service,
        "record_targeted_mutation_evidence",
        lambda _r, tid, subj: (
            calls.append((tid, subj))
            or mutation_evidence.MutationEvidenceArtifact(
                "MUTRUN-20260825T120000Z-0000000000000000",
                ref,
                str(art["mutation_evidence_sha256"]),
                (),
            )
        ),
    )
    monkeypatch.setattr(
        verification_service,
        "consume_targeted_mutation_evidence",
        lambda _r, tid, ev, *, recorded_artifact: (
            assert_empty := ev == {},
            calls.append((tid, recorded_artifact.evidence_ref)),
            expected if assert_empty else expected,
        )[-1],
    )
    assert (
        verification_service._v2_targeted_mutation_artifact(tmp_path, "TASK-0001", "f" * 40)
        == expected
    )
    assert calls == [("TASK-0001", "f" * 40), ("TASK-0001", ref)]


def test_v2_recorder_requires_approved_nonpending_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mutation_evidence,
        "run_targeted_mutations",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("runner must not run")),
    )
    v2_repo = _clone(tmp_path / "no-act", monkeypatch, "v2_prepared")
    rec = load_task_record(v2_repo, "TASK-0001")
    verification_service._start_local_verification(v2_repo, "TASK-0001", rec, "verifier")
    with pytest.raises(ContractError) as c1:
        mutation_evidence.record_targeted_mutation_evidence(
            v2_repo, "TASK-0001", str(rec.task["subject_commit"])
        )
    assert c1.value.code == "ACTION_APPROVAL_REQUIRED"

    p_repo, _, _, subj, *_ = _prepare_v2_action(tmp_path / "pend", monkeypatch)
    atomic_write_json(
        resolve_task_path(p_repo, "TASK-0001", "approval_pending.json"), {"incomplete": True}
    )
    with pytest.raises(ContractError) as c2:
        mutation_evidence.record_targeted_mutation_evidence(p_repo, "TASK-0001", subj)
    assert c2.value.code == "ACTION_APPROVAL_PENDING"


@pytest.mark.parametrize(
    ("attestation_path", "reaches_consume"),
    [
        (".ai/tasks/TASK-0001/attestation.md", True),
        ("src/attestation.py", False),
        (".ai/tasks/TASK-0002/attestation.md", False),
    ],
)
def test_v2_mutation_binding_allows_only_current_task_governance_attestation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attestation_path: str, reaches_consume: bool
) -> None:
    repo = _clone(tmp_path, monkeypatch, "v2_action_approved")
    subj = str(load_task_record(repo, "TASK-0001").task["subject_commit"])
    p = repo / attestation_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("attestation\n", encoding="utf-8")
    commit_all(repo, "attestation after fixed subject")
    verification_service._start_local_verification(
        repo, "TASK-0001", load_task_record(repo, "TASK-0001"), "verifier"
    )
    reached: list[str] = []
    monkeypatch.setattr(
        mutation_evidence,
        "_consume_targeted_mutation_action",
        lambda *_a, **_k: (
            reached.append("consume"),
            (_ for _ in ()).throw(ContractError("c", code="TEST_ACTION_CONSUME_REACHED")),
        ),
    )
    monkeypatch.setattr(
        mutation_evidence,
        "run_targeted_mutations",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("binding failures must precede runner")
        ),
    )
    with pytest.raises(ContractError) as caught:
        mutation_evidence.record_targeted_mutation_evidence(repo, "TASK-0001", subj)
    assert caught.value.code == (
        "TEST_ACTION_CONSUME_REACHED" if reaches_consume else "MUTATION_EVIDENCE_BINDING_STALE"
    )
    assert reached == (["consume"] if reaches_consume else [])
    td = resolve_task_path(repo, "TASK-0001")
    assert not tuple(td.glob("action-use-*.md")) and not tuple(
        (td / "logs").glob("action-launch-*.json")
    )
    assert not any(
        e["event_type"] == "approval_recorded" and e["payload"].get("action_status") == "consumed"
        for e in load_task_record(repo, "TASK-0001").events
    )


def test_v2_runner_allows_governance_head_and_records_launch_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _clone(tmp_path, monkeypatch, "v2_action_approved")
    digest = str(read_task_json(repo, "TASK-0001", "approvals.json")[-1]["action_sha256"])
    subj = str(load_task_record(repo, "TASK-0001").task["subject_commit"])
    (repo / ".ai/tasks/TASK-0001/attestation.md").write_text(
        "current task governance attestation\n", encoding="utf-8"
    )
    commit_all(repo, "current task governance attestation after subject")
    assert (
        run_git(repo, "rev-parse", "HEAD") != subj
        and run_git(repo, "merge-base", subj, "HEAD") == subj
    )

    verification_service._start_local_verification(
        repo, "TASK-0001", load_task_record(repo, "TASK-0001"), "verifier"
    )
    task, cls, pol = mutation_evidence._validate_bindings(repo, "TASK-0001", subj)
    au = mutation_evidence._consume_targeted_mutation_action(
        repo, "TASK-0001", subj, task, cls, pol
    )
    mutation_evidence._revalidate_targeted_mutation_action(repo, "TASK-0001", subj, au)
    auth = mutation_runner._issue_runner_authorization(
        repo,
        "TASK-0001",
        subj,
        action_sha256=au.action_sha256,
        receipt_path=au.receipt_path,
        action_path=au.action_path,
        decision_unit_id=au.decision_unit_id,
        spec_sha256=au.spec_sha256,
        policy_sha256=au.policy_sha256,
        base_commit=au.base_commit,
        classification_input_sha256=au.classification_input_sha256,
    )
    wt_before = run_git(repo, "worktree", "list", "--porcelain")
    manifest = load_mutation_manifest(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(mutation_runner, "load_mutation_manifest", lambda _r: manifest)
    monkeypatch.setattr(
        mutation_runner,
        "_controlled_paths",
        lambda *_a, **_k: (_ for _ in ()).throw(
            ContractError("s", code="TEST_CONTROLLED_PATHS_REACHED")
        ),
    )
    with pytest.raises(ContractError) as caught:
        mutation_runner.run_targeted_mutations(repo, subj, authorization=auth)
    assert caught.value.code == "TEST_CONTROLLED_PATHS_REACHED"
    receipt = au.receipt_path.read_text("utf-8")
    assert "Status: `started`" in receipt and "Approval consumed: `true`" in receipt
    td = resolve_task_path(repo, "TASK-0001")
    claim = json.loads((td / f"logs/action-launch-{digest}.json").read_text("utf-8"))
    assert (
        claim["action_sha256"] == digest
        and claim["receipt_device"] == au.receipt_device
        and claim["receipt_inode"] == au.receipt_inode
        and claim["single_use"] is True
        and claim["subject_commit"] == subj
    )
    assert run_git(repo, "worktree", "list", "--porcelain") == wt_before and not tuple(
        (td / "logs").glob("MUTRUN-*/targeted-mutation/evidence.json")
    )


def test_v2_mutation_binding_rejects_equivalent_nonancestor_business_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _clone(tmp_path, monkeypatch, "v2_action_required")
    base = str(load_task_record(repo, "TASK-0001").task["base_commit"])
    bp = repo / "src/equivalent.py"
    bp.parent.mkdir(exist_ok=True)
    bp.write_text("same business tree\n", encoding="utf-8")
    run_git(repo, "add", "src/equivalent.py")
    run_git(
        repo,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        "subject business change",
    )
    subj = run_git(repo, "rev-parse", "HEAD")
    task = load_task_record(repo, "TASK-0001").task
    task["subject_commit"] = subj
    atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), task)
    cls = read_task_json(repo, "TASK-0001", "classification.json")
    cls["subject_commit"], cls["classification_input_sha256"] = (
        subj,
        classification_input_digest(task, parse_decision_units(task)),
    )
    atomic_write_json(resolve_task_path(repo, "TASK-0001", "classification.json"), cls)
    commit_all(repo, "current task governance after subject")
    gov_head = run_git(repo, "rev-parse", "HEAD")

    run_git(repo, "switch", "-c", "equivalent-nonancestor", base)
    bp.parent.mkdir(exist_ok=True)
    bp.write_text("same business tree\n", encoding="utf-8")
    run_git(repo, "add", "src/equivalent.py")
    run_git(
        repo,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        "equivalent business change",
    )
    run_git(repo, "checkout", gov_head, "--", ".ai/tasks/TASK-0001")
    commit_all(repo, "current task governance attestation")
    head = run_git(repo, "rev-parse", "HEAD")
    assert (
        run_git(repo, "merge-base", subj, head) != subj
        and run_git(repo, "show", f"{subj}:src/equivalent.py") == "same business tree"
    )

    verification_service._start_local_verification(
        repo, "TASK-0001", load_task_record(repo, "TASK-0001"), "verifier"
    )
    monkeypatch.setattr(
        mutation_evidence,
        "_consume_targeted_mutation_action",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("consume must not run")),
    )
    monkeypatch.setattr(
        mutation_evidence,
        "run_targeted_mutations",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("runner must not run")),
    )
    with pytest.raises(ContractError) as caught:
        mutation_evidence.record_targeted_mutation_evidence(repo, "TASK-0001", subj)
    assert caught.value.code == "MUTATION_EVIDENCE_BINDING_STALE"


def test_v2_action_consumption_ledger_concurrency_and_reclassification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Single-use launch, replay rejection, and binding staleness
    repo, ap, digest, subj, task, cls, pol = _prepare_v2_action(tmp_path / "single", monkeypatch)
    au = mutation_evidence._consume_targeted_mutation_action(
        repo, "TASK-0001", subj, task, cls, pol
    )
    assert (
        au.action_sha256 == digest
        and au.receipt_path.name == f"action-use-{digest}.md"
        and "Status: `started`" in au.receipt_path.read_text("utf-8")
    )
    mutation_evidence._revalidate_targeted_mutation_action(repo, "TASK-0001", subj, au)
    kw = dict(
        action_sha256=au.action_sha256,
        receipt_path=au.receipt_path,
        action_path=au.action_path,
        decision_unit_id=au.decision_unit_id,
        spec_sha256=au.spec_sha256,
        policy_sha256=au.policy_sha256,
        base_commit=au.base_commit,
        classification_input_sha256=au.classification_input_sha256,
        receipt_device=au.receipt_device,
        receipt_inode=au.receipt_inode,
    )
    mutation_evidence._authorize_targeted_mutation_runner_launch(repo, "TASK-0001", subj, **kw)
    assert resolve_task_path(repo, "TASK-0001", f"logs/action-launch-{digest}.json").is_file()
    for fn in (
        lambda: mutation_evidence._authorize_targeted_mutation_runner_launch(
            repo, "TASK-0001", subj, **kw
        ),
        lambda: mutation_evidence._consume_targeted_mutation_action(
            repo, "TASK-0001", subj, task, cls, pol
        ),
    ):
        with pytest.raises(ContractError) as err:
            fn()
        assert err.value.code == "ACTION_APPROVAL_USED"
    atomic_write_json(
        ap, {**read_task_json(repo, "TASK-0001", ap.name), "parameter_summary": "changed"}
    )
    with pytest.raises(ContractError) as stale:
        mutation_evidence._revalidate_targeted_mutation_action(repo, "TASK-0001", subj, au)
    assert stale.value.code == "ACTION_BINDING_STALE"

    # 2. Synthetic receipt rejected without consumption ledger
    r2, ap2, d2, s2, t2, _, p2 = _prepare_v2_action(tmp_path / "synth", monkeypatch)
    recp = resolve_task_path(r2, "TASK-0001", f"action-use-{d2}.md")
    recp.write_text("synthetic receipt\n", encoding="utf-8")
    auth = mutation_runner._issue_runner_authorization(
        r2,
        "TASK-0001",
        s2,
        action_sha256=d2,
        receipt_path=recp,
        action_path=ap2,
        decision_unit_id="DU-001",
        spec_sha256=str(t2["frozen_spec_sha256"]),
        policy_sha256=p2,
        base_commit=str(t2["base_commit"]),
        classification_input_sha256=str(cls["classification_input_sha256"]),
    )
    with pytest.raises(ContractError) as syn:
        mutation_runner._consume_runner_authorization(r2, s2, auth)
    assert (
        syn.value.code == "ACTION_BINDING_STALE"
        and not resolve_task_path(r2, "TASK-0001", f"logs/action-launch-{d2}.json").exists()
    )

    # 3. Receipt deletion & replaced receipt checks
    rd, _, _, sd, td, cd, pd = _prepare_v2_action(tmp_path / "del", monkeypatch)
    aud = mutation_evidence._consume_targeted_mutation_action(rd, "TASK-0001", sd, td, cd, pd)
    aud.receipt_path.unlink()
    with pytest.raises(ContractError) as del_err:
        mutation_evidence._consume_targeted_mutation_action(rd, "TASK-0001", sd, td, cd, pd)
    assert del_err.value.code == "ACTION_APPROVAL_USED"

    r3, _, _, s3, t3, c3, p3 = _prepare_v2_action(tmp_path / "repl", monkeypatch)
    au3 = mutation_evidence._consume_targeted_mutation_action(r3, "TASK-0001", s3, t3, c3, p3)
    orig = au3.receipt_path.with_suffix(".original")
    au3.receipt_path.replace(orig)
    au3.receipt_path.write_text("replacement must remain unchanged\n", encoding="utf-8")
    with pytest.raises(ContractError) as repl_err:
        mutation_evidence._complete_targeted_mutation_action(
            au3,
            mutation_evidence.MutationEvidenceArtifact(
                "MUTRUN-20260825T000000Z-0123456789abcdef",
                ".ai/tasks/TASK-0001/logs/MUTRUN-20260825T000000Z-0123456789abcdef/"
                "targeted-mutation/evidence.json",
                "a" * 64,
                (),
            ),
        )
    assert (
        repl_err.value.code == "ACTION_RECEIPT_WRITE_FAILED"
        and "## Result" not in orig.read_text("utf-8")
    )

    # 4. Event persistence failure leaves receipt used
    r4, _, d4, s4, t4, c4, p4 = _prepare_v2_action(tmp_path / "evfail", monkeypatch)
    orig_rec = mutation_evidence.record_task_event
    monkeypatch.setattr(
        mutation_evidence,
        "record_task_event",
        lambda *_a, **_k: (_ for _ in ()).throw(
            StorageError("no", code="STATE_EVENT_APPEND_FAILED")
        ),
    )
    with pytest.raises(ContractError) as evf:
        mutation_evidence._consume_targeted_mutation_action(r4, "TASK-0001", s4, t4, c4, p4)
    assert (
        evf.value.code == "ACTION_RECEIPT_WRITE_FAILED"
        and resolve_task_path(r4, "TASK-0001", f"action-use-{d4}.md").is_file()
    )
    monkeypatch.setattr(mutation_evidence, "record_task_event", orig_rec)
    with pytest.raises(ContractError) as reuse:
        mutation_evidence._consume_targeted_mutation_action(r4, "TASK-0001", s4, t4, c4, p4)
    assert reuse.value.code == "ACTION_APPROVAL_USED"

    # 5. Separately approved retry vs ambiguous multiple unused actions & concurrency
    _approve_v2_action(r4, "002")
    assert (
        mutation_evidence._consume_targeted_mutation_action(
            r4, "TASK-0001", s4, t4, c4, p4
        ).action_sha256
        != d4
    )
    r5, _, _, s5, t5, c5, p5 = _prepare_v2_action(tmp_path / "ambig", monkeypatch)
    _approve_v2_action(r5, "002")
    with pytest.raises(ContractError) as amb:
        mutation_evidence._consume_targeted_mutation_action(r5, "TASK-0001", s5, t5, c5, p5)
    assert amb.value.code == "ACTION_APPROVAL_AMBIGUOUS"

    r6, _, _, s6, t6, c6, p6 = _prepare_v2_action(tmp_path / "conc", monkeypatch)
    barrier = Barrier(2)

    def _race(_idx: int) -> str:
        barrier.wait()
        try:
            mutation_evidence._consume_targeted_mutation_action(r6, "TASK-0001", s6, t6, c6, p6)
            return "OK"
        except ContractError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        res = tuple(pool.map(_race, range(2)))
    assert sorted(res) == ["ACTION_APPROVAL_USED", "OK"]

    # 6. Action digest binding & reclassification rejection
    base_act = {
        "decision_unit_id": "DU-001",
        "classification_input_sha256": "a" * 64,
        "action_type": "targeted_mutation_v2",
        "target": "TASK-0001",
        "parameter_summary": "one",
        "subject_commit": "b" * 40,
        "conditions": ["c"],
        "expires_at": "2999-01-01T00:00:00Z",
        "single_use": True,
    }
    d_base = canonical_action_sha256(validate_action_file(base_act, subject_commit="b" * 40))
    assert d_base != canonical_action_sha256(
        validate_action_file({**base_act, "decision_unit_id": "DU-002"}, subject_commit="b" * 40)
    )
    assert d_base != canonical_action_sha256(
        validate_action_file(
            {**base_act, "classification_input_sha256": "c" * 64}, subject_commit="b" * 40
        )
    )

    r7 = _clone(tmp_path / "recls", monkeypatch, "v2_action_approved")
    t7 = load_task_record(r7, "TASK-0001").task
    t7["decision_units"][0]["planned_actions"].append("extra")
    atomic_write_yaml(resolve_task_path(r7, "TASK-0001", "task.yaml"), t7)
    c7 = read_task_json(r7, "TASK-0001", "classification.json", contract_name="classification")
    c7["classification_input_sha256"] = classification_input_digest(t7, parse_decision_units(t7))
    atomic_write_json(resolve_task_path(r7, "TASK-0001", "classification.json"), c7)
    rec7 = load_task_record(r7, "TASK-0001")
    verification_service._start_local_verification(r7, "TASK-0001", rec7, "verifier")
    monkeypatch.setattr(
        mutation_evidence,
        "run_targeted_mutations",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("stale action must fail")),
    )
    with pytest.raises(ContractError) as st_act:
        mutation_evidence.record_targeted_mutation_evidence(
            r7, "TASK-0001", str(rec7.task["subject_commit"])
        )
    assert st_act.value.code == "ACTION_CLASSIFICATION_MISMATCH"


@pytest.mark.parametrize("route", ["AUTO", "ASK"])
def test_full_non_review_verification_reaches_merge_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    route: str,
) -> None:
    repository = _prepare(tmp_path, monkeypatch, route=route)

    def unexpected_mutation(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("V1 must not collect or consume targeted mutation evidence")

    monkeypatch.setattr(verification_service, "_v2_targeted_mutation_artifact", unexpected_mutation)

    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0

    record = load_task_record(repository, "TASK-0001")
    assert record.task["current_state"] == "APPROVED_FOR_MERGE"
    assert [event["event_type"] for event in record.events[-3:]] == [
        "verification_started",
        "verification_passed",
        "merge_approved_automatically",
    ]
    evidence = read_task_json(repository, "TASK-0001", "evidence.json", contract_name="evidence")
    assert evidence["conclusion"] == "passed"
    assert "APPROVED_FOR_MERGE passed" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("route", "expected_state"),
    [("AUTO", "APPROVED_FOR_MERGE"), ("REVIEW", "WAITING_FOR_FINAL_REVIEW")],
)
def test_review_and_reverify_state_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, expected_state: str
) -> None:
    repo = _prepare(tmp_path, monkeypatch, route=route)
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    assert load_task_record(repo, "TASK-0001").task["current_state"] == expected_state
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    rec = load_task_record(repo, "TASK-0001")
    assert rec.task["current_state"] == expected_state
    assert [e["event_type"] for e in rec.events[-3:]] == [
        "verification_restarted",
        "verification_passed",
        "final_review_required" if route == "REVIEW" else "merge_approved_automatically",
    ]


def test_failure_provisional_subject_sync_and_prechecks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    r_fail = _prepare(tmp_path / "fail", monkeypatch)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan(failed=True))
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    assert load_task_record(r_fail, "TASK-0001").task["current_state"] == "FAILED"
    assert (
        read_task_json(r_fail, "TASK-0001", "evidence.json", contract_name="evidence")["conclusion"]
        == "failed"
    )

    r_prov = _prepare(tmp_path / "prov", monkeypatch)
    assert main(["verify", "TASK-0001", "--actor", "verifier", "--check", "smoke"]) == 0
    rec_p = load_task_record(r_prov, "TASK-0001")
    assert rec_p.task["current_state"] == "IMPLEMENTING" and [
        e["event_type"] for e in rec_p.events[-2:]
    ] == ["verification_started", "verification_checked"]
    assert (
        read_task_json(r_prov, "TASK-0001", "evidence.json", contract_name="evidence")["conclusion"]
        == "provisional"
    )

    r_sync = _prepare(tmp_path / "sync", monkeypatch)
    (r_sync / "src").mkdir()
    (r_sync / "src/module.py").write_text("implemented\n", encoding="utf-8")
    run_git(r_sync, "add", "src/module.py")
    run_git(
        r_sync,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        "implementation",
    )
    capsys.readouterr()
    assert (
        main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
        and main(["status", "TASK-0001", "--format", "json"]) == 0
    )
    rec_s = load_task_record(r_sync, "TASK-0001")
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (
        rec_s.task["subject_commit"] == run_git(r_sync, "rev-parse", "HEAD")
        and summary["classification"] == "fresh"
        and summary["evidence"] == "passed"
    )
    assert any(e["event_type"] == "subject_commit_synchronized" for e in rec_s.events)

    r_stale = _prepare(tmp_path / "stale", monkeypatch)
    cls = read_task_json(
        r_stale, "TASK-0001", "classification.json", contract_name="classification"
    )
    cls["policy_sha256"] = "0" * 64
    atomic_write_json(resolve_task_path(r_stale, "TASK-0001", "classification.json"), cls)
    monkeypatch.setattr(
        verification_service,
        "run_execution",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("runner must not start")),
    )
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 1
    assert load_task_record(r_stale, "TASK-0001").task["current_state"] == "IMPLEMENTING"


@pytest.mark.parametrize(
    ("actor", "expected_code"),
    [(" ", "VERIFIER_ACTOR_REQUIRED"), (" implementer ", "VERIFIER_ACTOR_NOT_INDEPENDENT")],
)
def test_v2_actor_rejections_happen_before_plan_or_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    actor: str,
    expected_code: str,
) -> None:
    repository = _clone(tmp_path, monkeypatch, "v2_prepared")

    def unexpected(*_args, **_kwargs):
        raise AssertionError("V2 rejection must happen before plan parsing or runner start")

    monkeypatch.setattr(verification_service, "parse_verification_plan", unexpected)
    monkeypatch.setattr(verification_service, "_start_local_verification", unexpected)
    monkeypatch.setattr(verification_service, "run_execution", unexpected)

    with pytest.raises(ContractError) as caught:
        verification_service.verify_task(repository, "TASK-0001", actor=actor)

    assert caught.value.code == expected_code
    assert load_task_record(repository, "TASK-0001").task["current_state"] == "IMPLEMENTING"


def test_v2_rejects_blank_implementer_and_invalid_finalize_or_legacy_actor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stop(*_a, **_k):
        raise AssertionError("must reject before plan or runner")

    monkeypatch.setattr(verification_service, "parse_verification_plan", stop)
    monkeypatch.setattr(verification_service, "run_execution", stop)

    r_blank = _clone(tmp_path / "blank", monkeypatch, "v2_prepared")
    ep = resolve_task_path(r_blank, "TASK-0001", "events.jsonl")
    evs = [json.loads(ln) for ln in ep.read_text("utf-8").splitlines()]
    evs[-1]["actor"] = " "
    ep.write_text("".join(json.dumps(e, sort_keys=True) + "\n" for e in evs), encoding="utf-8")
    monkeypatch.setattr(verification_service, "_start_local_verification", stop)
    with pytest.raises(ContractError) as c1:
        verification_service.verify_task(r_blank, "TASK-0001", actor="verifier")
    assert c1.value.code == "VERIFIER_IMPLEMENTER_MISSING"

    with pytest.raises(ContractError):
        verification_service.verify_task(
            r_blank, "TASK-0001", actor="verifier", finalize=True, check_ids=("smoke",)
        )
    with pytest.raises(ContractError):
        verification_service.verify_task(r_blank, "TASK-0001", actor="verifier", finalize=True)

    r_v1 = _prepare(tmp_path / "v1", monkeypatch)
    with pytest.raises(ContractError) as c2:
        verification_service.verify_task(r_v1, "TASK-0001", actor="verifier", finalize=True)
    assert c2.value.code == "VERIFY_FINALIZE_LEVEL_INVALID"
    with pytest.raises(ContractError) as c3:
        verification_service.verify_task(r_v1, "TASK-0001", actor=" ")
    assert c3.value.code == "VERIFY_ACTOR_REQUIRED"

    with pytest.raises(SystemExit) as sysex:
        build_parser().parse_args(
            ["verify", "TASK-0001", "--actor", "verifier", "--finalize", "--check", "smoke"]
        )
    assert sysex.value.code == 2

    received: dict[str, object] = {}
    monkeypatch.setattr(
        cli,
        "verify_task",
        lambda *_a, **kw: (
            received.update(kw)
            or VerifyResult("TASK-0001", "failed", "FAILED", Path("evidence.json"), ())
        ),
    )
    assert (
        cli.main(["verify", "TASK-0001", "--actor", "verifier", "--finalize"]) == 0
        and received["finalize"] is True
    )


@pytest.mark.parametrize(
    ("mutation_outcome", "expected_conclusion", "expected_reason"),
    [
        ("killed", "passed", None),
        ("survived", "failed", "MUTATION_EVIDENCE_NOT_KILLED"),
        ("unverified", "failed", "MUTATION_EVIDENCE_NOT_KILLED"),
        (None, "failed", "ACTION_APPROVAL_REQUIRED"),
    ],
)
def test_v2_live_run_consumes_current_mutation_or_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation_outcome: str | None,
    expected_conclusion: str,
    expected_reason: str | None,
) -> None:
    repo = _clone(tmp_path, monkeypatch, "v2_prepared")
    levels: list[str] = []
    loader_calls: list[str] = []
    monkeypatch.setattr(verification_service, "parse_verification_plan", _v2_plan_builder(levels))
    monkeypatch.setattr(
        verification_service,
        "latest_review_assessment",
        lambda *_a, **_k: ReviewAssessment({"context_sha256": "d" * 64}, {"review_id": "REV-0001"}),
    )
    if mutation_outcome is not None:
        art = _mutation_artifact(mutation_outcome)
        monkeypatch.setattr(
            verification_service,
            "record_targeted_mutation_evidence",
            lambda *_a: mutation_evidence.MutationEvidenceArtifact(
                "MUTRUN-20260825T120000Z-0000000000000000",
                str(art["evidence_ref"]),
                str(art["mutation_evidence_sha256"]),
                (),
            ),
        )
        monkeypatch.setattr(
            mutation_evidence,
            "load_targeted_mutation_evidence",
            lambda _r, _t, er: loader_calls.append(er) or art,
        )

    res = verification_service.verify_task(repo, "TASK-0001", actor="verifier")
    assert (
        levels == ["V2"]
        and len(loader_calls) == (1 if mutation_outcome is not None else 0)
        and res.conclusion == expected_conclusion
    )
    ev = read_task_json(repo, "TASK-0001", "evidence.json", contract_name="evidence")
    chks = {str(c["check_id"]): c for c in ev["checks"]}
    assert (
        ev["phase"] == "pre_implementation_review"
        and ev["verification_level"] == "V2"
        and len(str(ev["verifier_context_sha256"])) == 64
    )
    for cid in ("acceptance", "integration"):
        assert (
            chks[cid]["status"] == "passed"
            and chks[cid]["stdout_log_ref"]
            and str(chks[cid]["tool_version"]).endswith(":available")
        )
    assert (
        chks["targeted_mutation"]["status"]
        == ("passed" if mutation_outcome == "killed" else "failed")
        and chks["targeted_mutation"]["reason_code"] == expected_reason
    )
    assert chks["independent_verifier"]["status"] == "passed"


@pytest.mark.parametrize("selected_check", ["acceptance", "integration"])
def test_v2_selected_check_missing_mutation_and_failure_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected_check: str
) -> None:
    repo = _clone(tmp_path / "miss", monkeypatch, "v2_prepared")
    monkeypatch.setattr(verification_service, "parse_verification_plan", _v2_plan_builder())
    monkeypatch.setattr(
        verification_service,
        "latest_review_assessment",
        lambda *_a, **_k: ReviewAssessment({"context_sha256": "d" * 64}, {"review_id": "REV-0001"}),
    )
    res = verification_service.verify_task(
        repo, "TASK-0001", actor="verifier", check_ids=(selected_check,)
    )
    assert res.conclusion == "failed" and res.state == "FAILED"
    ev = read_task_json(repo, "TASK-0001", "evidence.json", contract_name="evidence")
    chks = {str(c["check_id"]): c for c in ev["checks"]}
    other = "integration" if selected_check == "acceptance" else "acceptance"
    assert (
        chks[selected_check]["status"] == "passed"
        and chks[other]["status"] == "unverified"
        and chks["targeted_mutation"]["reason_code"] == "MUTATION_EVIDENCE_MISSING"
    )
    assert ev["targeted_mutation"]["mutation_evidence_sha256"] == "0" * 64 and all(
        r["outcome"] == "unverified" for r in ev["targeted_mutation"]["results"]
    )

    r2 = _clone(tmp_path / "fail", monkeypatch, "v2_prepared")
    monkeypatch.setattr(
        verification_service,
        "parse_verification_plan",
        _v2_plan_builder(fail_acceptance=True, extra_exec_limit=1),
    )
    r2_res = verification_service.verify_task(
        r2, "TASK-0001", actor="verifier", check_ids=("acceptance",)
    )
    assert r2_res.conclusion == "failed" and r2_res.state == "FAILED"
    r2_chks = {
        str(c["check_id"]): c
        for c in read_task_json(r2, "TASK-0001", "evidence.json", contract_name="evidence")[
            "checks"
        ]
    }
    assert r2_chks["acceptance"]["status"] == "failed"


def test_evidence_write_failure_enters_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r_w = _prepare(tmp_path / "wf", monkeypatch)
    monkeypatch.setattr(
        verification_service,
        "save_evidence",
        lambda *_a, **_k: (_ for _ in ()).throw(StorageError("no", code="STORAGE_WRITE_FAILED")),
    )
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 1
    rec = load_task_record(r_w, "TASK-0001")
    assert (
        rec.task["current_state"] == "FAILED"
        and rec.events[-1]["payload"]["reason_code"] == "EVIDENCE_WRITE_FAILED"
    )


def test_ci_verification_writes_only_external_run_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r_ci = _clone(tmp_path / "ci", monkeypatch, "verified_v1")
    before = {
        p: p.read_bytes()
        for p in (
            resolve_task_path(r_ci, "TASK-0001", n)
            for n in ("task.yaml", "events.jsonl", "evidence.json")
        )
    }
    ci_dir = tmp_path / "ci-run"
    ci_dir.mkdir()
    out = ci_dir / "ci-evidence.json"
    monkeypatch.setattr(
        verification_service,
        "load_task_record",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("CI must not recover")),
    )
    assert (
        main(["verify", "TASK-0001", "--ci", "--ci-run-dir", str(ci_dir), "--output", str(out)])
        == 0
    )
    assert before == {p: p.read_bytes() for p in before}
    ci_ev = json.loads(out.read_text("utf-8"))
    assert (
        ci_ev["mode"] == "ci"
        and ci_ev["conclusion"] == "passed"
        and ci_ev["attestation_governance_only"] is True
    )
    assert main(["verify", "TASK-0001", "--ci"]) == 1
    assert (
        main(
            [
                "verify",
                "TASK-0001",
                "--ci",
                "--ci-run-dir",
                str(ci_dir),
                "--output",
                str(tmp_path / "outside.json"),
            ]
        )
        == 1
    )


@pytest.mark.parametrize(
    ("mutation_reason", "actor"),
    [
        (None, None),
        (None, "verifier"),
        ("MUTATION_EVIDENCE_INVALID", None),
        ("MUTATION_EVIDENCE_PROJECTION_INVALID", None),
        ("MUTATION_EVIDENCE_NOT_KILLED", None),
    ],
)
def test_v2_ci_replays_final_source_without_mutation_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation_reason: str | None, actor: str | None
) -> None:
    repo = _clone(tmp_path, monkeypatch, "verified_v2")
    before = _task_tree_bytes(repo)
    art = _mutation_artifact()
    source: dict[str, object] = {
        "schema_version": "2.0",
        "verification_level": "V2",
        "mode": "local",
        "phase": "final",
        "conclusion": "passed",
        "verifier_actor": "verifier",
        "verifier_context_sha256": "c" * 64,
        "verification_snapshot_sha256": "s" * 64,
        "review_refs": {
            "design": {"review_id": "REV-0001", "context_sha256": "d" * 64},
            "implementation": {"review_id": "REV-0002", "context_sha256": "i" * 64},
        },
        "targeted_mutation": art,
    }
    facts = mutation_evidence.TargetedMutationFacts(
        mutation_reason is None,
        mutation_reason,
        str(art["evidence_ref"]),
        str(art["mutation_evidence_sha256"]),
        str(art["manifest_ref"]),
        tuple(art["results"]),
    )  # type: ignore[arg-type]
    replayed: list[object] = []

    def stop(*_a: object, **_k: object) -> object:
        raise AssertionError("V2 CI must not collect/run mutations")

    monkeypatch.setattr(
        verification_service,
        "parse_verification_plan",
        _v2_plan_builder(parser_override="exit_zero") if mutation_reason is None else stop,
    )
    _patch_v2_ci(monkeypatch, source)
    monkeypatch.setattr(
        verification_service,
        "consume_targeted_mutation_evidence",
        lambda _r, _t, ev, **_k: replayed.append(ev) or facts,
    )
    monkeypatch.setattr(verification_service, "record_targeted_mutation_evidence", stop)
    monkeypatch.setattr(mutation_evidence, "_consume_targeted_mutation_action", stop)
    monkeypatch.setattr(mutation_evidence, "run_targeted_mutations", stop)
    ci_dir = tmp_path / "ci-v2"
    ci_dir.mkdir()
    out = ci_dir / "evidence.json"

    if mutation_reason is not None:
        with pytest.raises(ContractError) as caught:
            verification_service.verify_task(
                repo, "TASK-0001", actor=actor, ci=True, ci_run_dir=ci_dir, output=out
            )
        assert (
            caught.value.code == mutation_reason
            and replayed == [source]
            and _task_tree_bytes(repo) == before
        )
        return
    res = verification_service.verify_task(
        repo, "TASK-0001", actor=actor, ci=True, ci_run_dir=ci_dir, output=out
    )
    assert res.conclusion == "passed" and replayed == [source] and _task_tree_bytes(repo) == before
    ev = json.loads(out.read_text("utf-8"))
    assert {c["check_id"]: c for c in ev["checks"]}["targeted_mutation"][
        "status"
    ] == "passed" and ev["verifier_actor"] == "verifier"


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("missing_source", "VERIFY_FINALIZE_EVIDENCE_INVALID"),
        ("partial_check", "VERIFY_CI_V2_PARTIAL_INVALID"),
        ("partial_provisional", "VERIFY_CI_V2_PARTIAL_INVALID"),
        ("nonfinal_phase", "VERIFY_FINALIZE_EVIDENCE_INVALID"),
        ("nonfinal_mode", "VERIFY_FINALIZE_EVIDENCE_INVALID"),
        ("nonfinal_conclusion", "VERIFY_FINALIZE_EVIDENCE_INVALID"),
        ("actor_mismatch", "VERIFY_FINALIZE_ACTOR_STALE"),
        ("stale_evidence", "VERIFY_FINALIZE_EVIDENCE_STALE"),
        ("stale_snapshot", "EVIDENCE_SNAPSHOT_STALE"),
        ("stale_context", "VERIFIER_CONTEXT_STALE"),
        ("stale_design_review", "VERIFY_FINALIZE_REVIEW_STALE"),
        ("stale_impl_review", "VERIFY_FINALIZE_REVIEW_STALE"),
    ],
)
def test_v2_ci_rejections_before_plan_or_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, expected: str
) -> None:
    repo = _clone(tmp_path, monkeypatch, "verified_v2")

    def stop(*_a: object, **_k: object) -> object:
        raise AssertionError("must stop before plan/runner")

    monkeypatch.setattr(verification_service, "parse_verification_plan", stop)
    monkeypatch.setattr(verification_service, "run_execution", stop)
    ci_dir = tmp_path / f"ci-{kind}"
    ci_dir.mkdir()
    kw: dict[str, object] = {"ci": True, "ci_run_dir": ci_dir, "output": ci_dir / "evidence.json"}

    source: dict[str, object] = {
        "schema_version": "2.0",
        "verification_level": "V2",
        "mode": "local",
        "phase": "final",
        "conclusion": "passed",
        "verifier_actor": "verifier",
        "verifier_context_sha256": "c" * 64,
        "verification_snapshot_sha256": "s" * 64,
        "review_refs": {
            "design": {"review_id": "REV-0001", "context_sha256": "d" * 64},
            "implementation": {"review_id": "REV-0002", "context_sha256": "i" * 64},
        },
    }
    if kind == "missing_source":
        resolve_task_path(repo, "TASK-0001", "evidence.json").unlink()
    elif kind in {"partial_check", "partial_provisional"}:
        monkeypatch.setattr(verification_service, "_load_v2_ci_source_evidence", stop)
        kw.update({"check_ids": ("smoke",)} if kind == "partial_check" else {"provisional": True})
    else:
        if kind == "nonfinal_phase":
            source["phase"] = "pre_implementation_review"
        elif kind == "nonfinal_mode":
            source["mode"] = "ci"
        elif kind == "nonfinal_conclusion":
            source["conclusion"] = "failed"
        elif kind == "stale_design_review":
            source["review_refs"]["design"]["review_id"] = "REV-0003"  # type: ignore[index]
        elif kind == "stale_impl_review":
            source["review_refs"]["implementation"]["review_id"] = "REV-0003"  # type: ignore[index]
        elif kind == "actor_mismatch":
            kw["actor"] = "other-verifier"
            monkeypatch.setattr(verification_service, "consume_targeted_mutation_evidence", stop)
        _patch_v2_ci(
            monkeypatch,
            source,
            snap_err="EVIDENCE_SNAPSHOT_STALE" if kind == "stale_snapshot" else None,
            ctx_err="VERIFIER_CONTEXT_STALE" if kind == "stale_context" else None,
            ev_fresh="stale" if kind == "stale_evidence" else "fresh",
        )
        if kind in {"stale_context", "stale_design_review", "stale_impl_review"}:
            monkeypatch.setattr(verification_service, "consume_targeted_mutation_evidence", stop)

    with pytest.raises(ContractError) as caught:
        verification_service.verify_task(repo, "TASK-0001", **kw)  # type: ignore[arg-type]
    assert caught.value.code == expected


def test_v2_ci_real_consumer_rejects_tampered_log_before_plan_or_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.mutation_evidence_helpers import replay_synthetic_mutation

    repo = _clone(tmp_path, monkeypatch, "verified_v2")
    artifact, val = replay_synthetic_mutation(
        repo, monkeypatch, now=datetime(2000, 1, 1, tzinfo=timezone.utc)
    )
    (repo / str(val["results"][0]["log_ref"])).write_text("{}", encoding="utf-8")
    before = _task_tree_bytes(repo)
    source = {
        "schema_version": "2.0",
        "verification_level": "V2",
        "mode": "local",
        "phase": "final",
        "conclusion": "passed",
        "verifier_actor": "verifier",
        "verifier_context_sha256": "c" * 64,
        "verification_snapshot_sha256": "s" * 64,
        "review_refs": {
            "design": {"review_id": "REV-0001", "context_sha256": "d" * 64},
            "implementation": {"review_id": "REV-0002", "context_sha256": "i" * 64},
        },
        "targeted_mutation": {
            "evidence_ref": artifact.evidence_ref,
            "mutation_evidence_sha256": artifact.mutation_evidence_sha256,
            "manifest_ref": val["manifest_ref"],
            "results": [
                {"mutation_id": r["mutation_id"], "outcome": r["outcome"], "log_ref": r["log_ref"]}
                for r in val["results"]
            ],
        },
    }
    _patch_v2_ci(monkeypatch, source)
    monkeypatch.setattr(
        verification_service,
        "parse_verification_plan",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not parse")),
    )
    ci_dir = tmp_path / "ci-real-tamper"
    ci_dir.mkdir()
    with pytest.raises(ContractError) as caught:
        verification_service.verify_task(
            repo, "TASK-0001", ci=True, ci_run_dir=ci_dir, output=ci_dir / "evidence.json"
        )
    assert caught.value.code == "MUTATION_EVIDENCE_INVALID" and _task_tree_bytes(repo) == before


def test_verify_help_abandon_and_review_context_recipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as sysex:
        main(["verify", "--help"])
    assert (
        sysex.value.code == 0
        and "--ci-run-dir" in (out := capsys.readouterr().out)
        and "--check" in out
    )

    r_int = _clone(tmp_path / "int", monkeypatch, "interrupted")
    root_dir = resolve_task_path(r_int, "TASK-0001")
    gov_before = {
        str(p.relative_to(root_dir)): p.read_bytes()
        for p in sorted(root_dir.rglob("*"))
        if p.is_file() and p.name not in {"events.jsonl", "task.yaml"}
    }
    assert (
        main(
            [
                "verify",
                "TASK-0001",
                "--abandon",
                "--actor",
                "implementer",
                "--reason",
                "interrupted",
            ]
        )
        == 0
    )
    rec = load_task_record(r_int, "TASK-0001")
    assert (
        rec.task["current_state"] == "FAILED"
        and rec.events[-1]["from_state"] == "VERIFYING"
        and rec.events[-1]["payload"]["abandoned"] is True
    )
    assert {
        str(p.relative_to(root_dir)): p.read_bytes()
        for p in sorted(root_dir.rglob("*"))
        if p.is_file() and p.name not in {"events.jsonl", "task.yaml"}
    } == gov_before
    assert (
        main(["validate", "TASK-0001"]) == 0
        and main(["begin", "TASK-0001", "--actor", "implementer", "--reason", "retry"]) == 0
    )
    assert load_task_record(r_int, "TASK-0001").task["current_state"] == "IMPLEMENTING"

    for reason in (None, "   "):
        r_r = _clone(tmp_path / f"rsn-{reason!r}", monkeypatch, "interrupted")
        assert (
            main(
                [
                    "verify",
                    "TASK-0001",
                    "--abandon",
                    "--actor",
                    "implementer",
                    *(["--reason", reason] if reason is not None else []),
                ]
            )
            == 1
        )
        assert load_task_record(r_r, "TASK-0001").task["current_state"] == "VERIFYING"

    r_mod = _clone(tmp_path / "mode", monkeypatch, "interrupted")
    assert (
        main(
            [
                "verify",
                "TASK-0001",
                "--abandon",
                "--ci",
                "--actor",
                "implementer",
                "--reason",
                "combined",
            ]
        )
        == 1
    )
    assert load_task_record(r_mod, "TASK-0001").task["current_state"] == "VERIFYING"
    parser = build_parser()
    for conflicting in (["--check", "smoke"], ["--finalize"]):
        with pytest.raises(SystemExit):
            parser.parse_args(["verify", "TASK-0001", "--abandon", *conflicting])

    r_no = _prepare(tmp_path / "no-int", monkeypatch)
    assert (
        main(["verify", "TASK-0001", "--abandon", "--actor", "implementer", "--reason", "no run"])
        == 1
    )
    assert load_task_record(r_no, "TASK-0001").task["current_state"] == "IMPLEMENTING"
    assert (
        main(["verify", "TASK-0001", "--actor", "implementer"]) == 0
        and main(["verify", "TASK-0001", "--abandon", "--actor", "implementer", "--reason", "late"])
        == 1
    )

    captured: dict[str, object] = {}
    monkeypatch.setattr(
        verification_service,
        "_finalize_v2_task",
        lambda *_a, **kw: (
            captured.update(kw)
            or VerifyResult("TASK-0001", "passed", "VERIFIED", tmp_path / "evidence.json", ())
        ),
    )
    monkeypatch.setattr(
        verification_service,
        "parse_verification_plan",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not parse")),
    )
    monkeypatch.setattr(
        verification_service,
        "run_execution",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not run")),
    )
    assert (
        verification_service.verify_task(
            tmp_path, "TASK-0001", actor="verifier", finalize=True
        ).state
        == "VERIFIED"
        and captured["actor"] == "verifier"
    )

    r_rev = _clone(tmp_path / "rev", monkeypatch, "verified_v1")
    ctx = build_review_context(r_rev, "TASK-0001", "implementation")
    assert ctx["content"]["verification_summary"]["reproduce_command"] == [
        "python",
        "-m",
        "aiflow",
        "verify",
        "TASK-0001",
        "--actor",
        "verifier",
    ]
