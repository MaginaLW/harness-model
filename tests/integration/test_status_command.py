"""Integration tests for read-only status output."""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from test_answer_command import specification
from test_approve_command import _record_review, review_package
from test_begin_close_commands import commit_all, start
from test_begin_close_commands import create_repository as create_policy_repository
from test_gate_command import _prepare_gate
from test_governance_paths import _auto_unit

from aiflow import approval as approval_service
from aiflow import gate as gate_service
from aiflow import status_service, verification_service
from aiflow.cli import main
from aiflow.errors import ContractError
from aiflow.evidence import prepare_v2_pre_evidence
from aiflow.mutation_evidence import TargetedMutationFacts
from aiflow.policy import load_policy_bundle
from aiflow.state import TRANSITIONS, create_record_event, create_transition_event
from aiflow.storage import (
    atomic_write_json,
    atomic_write_text,
    atomic_write_yaml,
    read_task_json,
    read_task_yaml,
    resolve_task_path,
)
from aiflow.task_service import load_task_record
from aiflow.verifier_service import build_verifier_context, save_verifier_context
from tests._support import run_git, seed_tree_sha256

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_ID = "123e4567-e89b-42d3-a456-426614174000"
PATHS: dict[str, list[str]] = {
    "NEW": [],
    "WAITING_FOR_ASK": ["CLASSIFIED", "WAITING_FOR_ASK"],
    "READY_TO_IMPLEMENT": ["CLASSIFIED", "READY_TO_IMPLEMENT"],
    "IMPLEMENTING": ["CLASSIFIED", "READY_TO_IMPLEMENT", "IMPLEMENTING"],
    "FAILED": ["CLASSIFIED", "READY_TO_IMPLEMENT", "IMPLEMENTING", "VERIFYING", "FAILED"],
    "VERIFIED": ["CLASSIFIED", "READY_TO_IMPLEMENT", "IMPLEMENTING", "VERIFYING", "VERIFIED"],
    "APPROVED_FOR_MERGE": [
        "CLASSIFIED",
        "READY_TO_IMPLEMENT",
        "IMPLEMENTING",
        "VERIFYING",
        "VERIFIED",
        "APPROVED_FOR_MERGE",
    ],
    "MERGED": [
        "CLASSIFIED",
        "READY_TO_IMPLEMENT",
        "IMPLEMENTING",
        "VERIFYING",
        "VERIFIED",
        "APPROVED_FOR_MERGE",
        "MERGED",
    ],
}
_SEED: tuple[Path, str] | None = None


@pytest.fixture(scope="module", autouse=True)
def _status_module_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _SEED
    sr = tmp_path_factory.mktemp("status-cmd-seeds") / "repository"
    sr.mkdir()
    run_git(sr, "init", "-b", "main")
    ai = sr / ".ai"
    ai.mkdir()
    shutil.copytree(PROJECT_ROOT / ".ai/schemas", ai / "schemas")
    (ai / "repository-id").write_text(f"{REPOSITORY_ID}\n", encoding="utf-8")
    (sr / "tracked.txt").write_text("initial\n", encoding="utf-8")
    commit_all(sr, "initial")
    _SEED = (sr, seed_tree_sha256(sr))
    try:
        yield
        assert seed_tree_sha256(sr) == _SEED[1], "Status base seed mutated"
    finally:
        _SEED = None


def create_repository(path: Path) -> Path:
    assert _SEED is not None
    return Path(shutil.copytree(_SEED[0], path, copy_function=shutil.copyfile))


def create_task(repository: Path, state: str) -> Path:
    head = run_git(repository, "rev-parse", "HEAD")
    task = json.loads(
        (PROJECT_ROOT / "tests/fixtures/contracts/valid/task.json").read_text(encoding="utf-8")
    )
    task.update(
        task_id="TASK-0001",
        repository_id=REPOSITORY_ID,
        branch="main",
        base_commit=head,
        subject_commit=head,
        worktree_dirty=False,
        current_state=state,
        repository_path_at_creation=repository.resolve().as_posix(),
    )
    task["decision_units"][0]["task_id"] = "TASK-0001"
    et, cur = {"task_id": "TASK-0001", "current_state": "NEW"}, "NEW"
    evs = [
        create_record_event(
            et,
            event_type="task_created",
            actor="aiflow",
            payload={},
            sequence=1,
            occurred_at="2026-08-20T14:00:00Z",
        )
    ]
    for tgt in PATHS[state]:
        rule = TRANSITIONS[(cur, tgt)]
        et["current_state"] = cur
        evs.append(
            create_transition_event(
                et,
                target_state=tgt,
                event_type=rule.event_type,
                actor="tester",
                payload={},
                sequence=len(evs) + 1,
                satisfied_preconditions=set(rule.preconditions),
                occurred_at="2026-08-20T14:00:00Z",
            )
        )
        cur = tgt
    td = repository / ".ai/tasks/TASK-0001"
    td.mkdir(parents=True)
    atomic_write_yaml(td / "task.yaml", task)
    atomic_write_text(
        td / "events.jsonl", "".join(json.dumps(e, sort_keys=True) + "\n" for e in evs)
    )
    atomic_write_json(td / "approvals.json", [])
    return td


@pytest.mark.parametrize("state", list(PATHS))
def test_json_status_for_main_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    repo = create_repository(tmp_path / "repository")
    create_task(repo, state)
    monkeypatch.chdir(repo)
    assert main(["status", "TASK-0001", "--format", "json"]) == 0
    s = json.loads(capsys.readouterr().out)
    assert s["task_id"] == "TASK-0001" and s["current_state"] == state
    assert s["merge_readiness"] == (
        "reverification_required" if state == "APPROVED_FOR_MERGE" else "not_applicable"
    )
    assert s["route"] == s["verification_level"] == "not_available" and isinstance(
        s["next_events"], list
    )
    assert s["observed_head"] == run_git(repo, "rev-parse", "HEAD")
    if state == "APPROVED_FOR_MERGE":
        assert s["missing_conditions"] == ["reverification"]


@pytest.mark.parametrize(
    ("state", "route", "classification", "approvals", "evidence", "expected"),
    [
        ("APPROVED_FOR_MERGE", "REVIEW", "fresh", "current", "passed", "gate_required"),
        ("APPROVED_FOR_MERGE", "AUTO", "fresh", "not_available", "passed", "gate_required"),
        ("APPROVED_FOR_MERGE", "REVIEW", "fresh", "stale", "passed", "reverification_required"),
        ("APPROVED_FOR_MERGE", "REVIEW", "fresh", "current", "stale", "reverification_required"),
        (
            "WAITING_FOR_FINAL_REVIEW",
            "REVIEW",
            "fresh",
            "not_available",
            "passed",
            "not_applicable",
        ),
    ],
)
def test_merge_readiness_projection(
    state: str, route: str, classification: str, approvals: str, evidence: str, expected: str
) -> None:
    assert (
        status_service._merge_readiness(
            state=state,
            route=route,
            classification=classification,
            approvals=approvals,
            evidence=evidence,
        )
        == expected
    )


def test_text_status_and_basic_classifications_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_repository(tmp_path / "r1")
    td = create_task(repo, "READY_TO_IMPLEMENT")
    monkeypatch.chdir(repo)
    tracked = [td / "task.yaml", td / "events.jsonl"]
    bef = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}
    assert main(["status", "TASK-0001"]) == 0
    out = capsys.readouterr().out
    assert (
        "State: READY_TO_IMPLEMENT" in out
        and "Merge readiness: not_applicable" in out
        and "Next events: implementation_started" in out
    )
    assert bef == {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}

    app = json.loads(
        (PROJECT_ROOT / "tests/fixtures/contracts/valid/approval.json").read_text(encoding="utf-8")
    )
    app.update(
        approval_type="action",
        action_sha256="c" * 64,
        expires_at="2099-01-01T00:00:00Z",
        single_use=True,
    )
    atomic_write_json(td / "approvals.json", [app])
    assert main(["status", "TASK-0001", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["approvals"] == "not_applicable"

    r2 = create_repository(tmp_path / "r2")
    d2 = create_task(r2, "WAITING_FOR_ASK")
    atomic_write_json(
        d2 / "classification.json",
        json.loads(
            (PROJECT_ROOT / "tests/fixtures/contracts/valid/classification.json").read_text(
                encoding="utf-8"
            )
        ),
    )
    monkeypatch.chdir(r2)
    assert main(["status", "TASK-0001", "--format", "json"]) == 0
    s2 = json.loads(capsys.readouterr().out)
    assert s2["route"] == "REVIEW" and s2["verification_level"] == "V1"

    for bad_app in (None, {}):
        rb = create_repository(tmp_path / f"bad_{bad_app is None}")
        db = create_task(rb, "NEW")
        atomic_write_json(
            db / "approvals.json",
            [
                json.loads(
                    (PROJECT_ROOT / "tests/fixtures/contracts/valid/approval.json").read_text(
                        encoding="utf-8"
                    )
                )
                if bad_app is None
                else bad_app
            ],
        )
        monkeypatch.chdir(rb)
        assert main(["status", "TASK-0001", "--format", "json"]) == 0
        assert json.loads(capsys.readouterr().out)["approvals"] == "stale"

    rc = create_repository(tmp_path / "corrupt")
    dc = create_task(rc, "NEW")
    (dc / "events.jsonl").write_text("{broken\n", encoding="utf-8")
    monkeypatch.chdir(rc)
    assert main(["status", "TASK-0001"]) == 1 and "parse" in capsys.readouterr().err.lower()

    rm = create_repository(tmp_path / "mismatch")
    dm = create_task(rm, "NEW")
    t = yaml.safe_load((dm / "task.yaml").read_text(encoding="utf-8"))
    t["current_state"] = "CLASSIFIED"
    atomic_write_yaml(dm / "task.yaml", t)
    monkeypatch.chdir(rm)
    assert main(["status", "TASK-0001"]) == 1 and "match" in capsys.readouterr().err.lower()

    with pytest.raises(SystemExit) as caught:
        main(["status", "--help"])
    assert caught.value.code == 0 and "--format" in capsys.readouterr().out


def _approve_current_review_implementation(repository: Path, tmp_path: Path) -> None:
    resolve_task_path(repository, "TASK-0001", "review-package.md").write_text(
        review_package(), encoding="utf-8"
    )
    _record_review(repository, tmp_path, stage="implementation", review_id="REV-9001")
    assert (
        main(
            [
                "approve",
                "TASK-0001",
                "--type",
                "code",
                "--actor",
                "reviewer",
                "--reason",
                "implementation is current",
            ]
        )
        == 0
    )


def _review_approval_status(
    repository: Path, *, required_ids: list[str], current_ids: set[tuple[str, str]], state: str
) -> str:
    bind = {
        "base_commit": "1" * 40,
        "subject_commit": "2" * 40,
        "policy_sha256": "b" * 64,
        "spec_sha256": "a" * 64,
    }
    ev = {"schema_version": "1.0", "conclusion": "passed", **bind}
    ev_sha = status_service._artifact_digest(ev)
    cur = {
        "task_id": "TASK-0001",
        **bind,
        "governance_only": True,
        "evidence_sha256": ev_sha,
        "evidence_current": True,
    }
    apps = [
        {
            "schema_version": "1.0",
            "task_id": "TASK-0001",
            "decision_unit_id": du,
            "approval_type": at,
            "actor": "reviewer",
            "reason": "current approval",
            **bind,
            "approved_at": "2026-08-20T14:00:00Z",
            **({"evidence_sha256": ev_sha} if at == "code" else {}),
        }
        for du, at in current_ids
    ]
    td = repository / ".ai/tasks/TASK-0001"
    td.mkdir(parents=True)
    atomic_write_json(td / "approvals.json", apps)
    cls = {"classifications": [{"decision_unit_id": d, "route": "REVIEW"} for d in required_ids]}
    return status_service._approval_status(
        repository, "TASK-0001", cur, ev, classification=cls, state=state
    )


@pytest.mark.parametrize(
    ("req", "cur", "state", "expected"),
    [
        (
            ["DU-001", "DU-002"],
            {("DU-001", "spec"), ("DU-002", "spec")},
            "READY_TO_IMPLEMENT",
            "current",
        ),
        (
            ["DU-001", "DU-002"],
            {("DU-001", "spec"), ("DU-002", "spec"), ("DU-001", "code")},
            "IMPLEMENTING",
            "current",
        ),
        (
            ["DU-001", "DU-002"],
            {("DU-001", "spec"), ("DU-002", "spec"), ("DU-001", "code")},
            "APPROVED_FOR_MERGE",
            "stale",
        ),
        (
            ["DU-001", "DU-002"],
            {("DU-001", "spec"), ("DU-001", "code"), ("DU-002", "code")},
            "APPROVED_FOR_MERGE",
            "stale",
        ),
        (
            ["DU-001", "DU-002"],
            {("DU-001", "spec"), ("DU-001", "code"), ("DU-002", "spec"), ("DU-002", "code")},
            "APPROVED_FOR_MERGE",
            "current",
        ),
        ([], {("DU-001", "spec")}, "IMPLEMENTING", "not_applicable"),
    ],
)
def test_status_approval_unit_matrix(
    tmp_path: Path, req: list[str], cur: set[tuple[str, str]], state: str, expected: str
) -> None:
    repo = create_repository(tmp_path / "repository")
    assert _review_approval_status(repo, required_ids=req, current_ids=cur, state=state) == expected


def test_status_and_gate_approval_freshness_and_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _prepare_gate(tmp_path / "fresh", monkeypatch, review=True)
    capsys.readouterr()
    _approve_current_review_implementation(repo, tmp_path)
    capsys.readouterr()
    apps = read_task_json(repo, "TASK-0001", "approvals.json")
    cs, cc = (
        next(i for i in apps if i["approval_type"] == "spec"),
        next(i for i in apps if i["approval_type"] == "code"),
    )
    atomic_write_json(
        resolve_task_path(repo, "TASK-0001", "approvals.json"),
        [{**cs, "spec_sha256": "0" * 64}, cs, {**cc, "evidence_sha256": "0" * 64}, cc],
    )
    tracked = [
        resolve_task_path(repo, "TASK-0001", n)
        for n in ("task.yaml", "events.jsonl", "approvals.json", "evidence.json")
    ]
    bef = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}
    assert main(["status", "TASK-0001", "--format", "json"]) == 0
    s = json.loads(capsys.readouterr().out)
    assert (
        s["approvals"] == "current"
        and s["merge_readiness"] == "gate_required"
        and bef == {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}
    )
    assert (
        main(["gate", "TASK-0001", "--format", "json"]) == 0
        and json.loads(capsys.readouterr().out)["passed"] is True
    )

    outside = repo / "outside.txt"
    outside.write_text("dirty\n", encoding="utf-8")
    assert main(["status", "TASK-0001", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["missing_conditions"] == ["reverification"]
    outside.unlink()
    assert (
        main(["status", "TASK-0001", "--format", "json"]) == 0
        and json.loads(capsys.readouterr().out)["merge_readiness"] == "gate_required"
    )
    run_git(repo, "checkout", "-b", "other-branch")
    assert (
        main(["status", "TASK-0001", "--format", "json"]) == 0
        and json.loads(capsys.readouterr().out)["merge_readiness"] == "reverification_required"
    )

    r_stale = _prepare_gate(tmp_path / "stale", monkeypatch, review=True)
    capsys.readouterr()
    sp = next(
        i
        for i in read_task_json(r_stale, "TASK-0001", "approvals.json")
        if i["approval_type"] == "spec"
    )
    atomic_write_json(
        resolve_task_path(r_stale, "TASK-0001", "approvals.json"),
        [
            sp,
            {
                **sp,
                "approval_type": "code",
                "subject_commit": "0" * 40,
                "evidence_sha256": "0" * 64,
            },
        ],
    )
    assert (
        main(["status", "TASK-0001", "--format", "json"]) == 0
        and json.loads(capsys.readouterr().out)["approvals"] == "stale"
    )
    assert (
        main(["gate", "TASK-0001", "--format", "json"]) == 2
        and "GATE_CODE_APPROVAL_STALE" in json.loads(capsys.readouterr().out)["reason_codes"]
    )

    r_drift = _prepare_gate(tmp_path / "drift", monkeypatch, review=True)
    _approve_current_review_implementation(r_drift, tmp_path / "drift")
    capsys.readouterr()
    cls = read_task_json(
        r_drift, "TASK-0001", "classification.json", contract_name="classification"
    )
    cls["effective_route"] = cls["classifications"][0]["route"] = "AUTO"
    atomic_write_json(resolve_task_path(r_drift, "TASK-0001", "classification.json"), cls)
    assert main(["status", "TASK-0001", "--format", "json"]) == 0
    d_out = json.loads(capsys.readouterr().out)
    assert (
        d_out["classification"] == "fresh" and d_out["merge_readiness"] == "reverification_required"
    )

    tp = resolve_task_path(repo, "TASK-0001", "task.yaml")
    t = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    for sub in ("0" * 40, None):
        atomic_write_yaml(tp, {**t, "subject_commit": sub})
        assert (
            main(["status", "TASK-0001", "--format", "json"]) == 0
            and json.loads(capsys.readouterr().out)["merge_readiness"] == "reverification_required"
        )
    atomic_write_yaml(tp, t)
    monkeypatch.setattr(
        status_service,
        "classification_matches_policy",
        lambda *_a, **_kw: (_ for _ in ()).throw(ContractError("bad policy")),
    )
    assert (
        main(["status", "TASK-0001", "--format", "json"]) == 0
        and json.loads(capsys.readouterr().out)["merge_readiness"] == "reverification_required"
    )


def _prepare_native_v2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = create_policy_repository(tmp_path / "repository")
    start(repo, monkeypatch)
    t = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    unit = _auto_unit("TASK-0001")
    unit["impact"] = {"level": "medium"}
    unit["change_characteristics"].update(
        mechanical=False, behavior_changed=True, code_modified=True
    )
    unit["verification_requirements"] = dict.fromkeys(
        (
            "acceptance_required",
            "integration_required",
            "targeted_mutation_required",
            "independent_verifier_required",
        ),
        True,
    )
    t["decision_units"] = [unit]
    atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), t)
    resolve_task_path(repo, "TASK-0001", "spec.md").write_text(specification(), encoding="utf-8")
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        and main(["freeze", "TASK-0001", "--actor", "specifier"]) == 0
    )
    _record_review(repo, tmp_path, stage="design", review_id="REV-1001")
    dctx = json.loads((tmp_path / "REV-1001-context.json").read_text(encoding="utf-8"))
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
                "spec approved",
            ]
        )
        == 0
    )
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
    vctx = build_verifier_context(repo, "TASK-0001")
    save_verifier_context(repo, "TASK-0001", vctx)
    ct, cls = (
        load_task_record(repo, "TASK-0001").task,
        read_task_json(repo, "TASK-0001", "classification.json", contract_name="classification"),
    )
    bundle = load_policy_bundle(repo)
    v2 = next(
        lvl for lvl in bundle.documents["verification-levels.yaml"]["levels"] if lvl["id"] == "V2"
    )
    pre = prepare_v2_pre_evidence(
        {
            "schema_version": "2.0",
            "task_id": "TASK-0001",
            "decision_unit_ids": ["DU-001"],
            "repository_id": ct["repository_id"],
            "branch": ct["branch"],
            "base_commit": ct["base_commit"],
            "subject_commit": ct["subject_commit"],
            "spec_sha256": ct["frozen_spec_sha256"],
            "policy_sha256": bundle.sha256,
            "classification_input_sha256": cls["classification_input_sha256"],
            "verification_level": "V2",
            "mode": "local",
            "checks": [
                {
                    "check_id": c["id"],
                    "category": c["id"],
                    "status": "passed",
                    "reason_code": None,
                    "required": True,
                    "exit_code": 0,
                    "timed_out": False,
                    "duration_ms": 0,
                    "stdout_log_ref": None,
                    "stderr_log_ref": None,
                    "command_summary": "deterministic fixture",
                    "tool_version": "fixture",
                }
                for c in v2["checks"]
            ],
            "unverified_scenarios": [],
            "conclusion": "passed",
            "generated_at": "2026-08-23T05:00:00Z",
            "reproduce_command": [
                "python",
                "-m",
                "aiflow",
                "verify",
                "TASK-0001",
                "--actor",
                "verifier",
            ],
            "verifier_actor": "verifier",
            "verifier_context_sha256": vctx["context_sha256"],
            "review_refs": {
                "design": {"review_id": "REV-1001", "context_sha256": dctx["context_sha256"]}
            },
            "targeted_mutation": {
                "evidence_ref": (
                    ".ai/tasks/TASK-0001/logs/MUTRUN-20260823T050000Z-"
                    "0000000000000000/targeted-mutation/evidence.json"
                ),
                "mutation_evidence_sha256": "0" * 64,
                "manifest_ref": ".ai/mutations/phase-02-critical-manifest.json",
                "results": [
                    {"mutation_id": f"MUT-V2-{i:03d}", "outcome": "killed", "log_ref": None}
                    for i in range(1, 6)
                ],
            },
        }
    )
    atomic_write_json(resolve_task_path(repo, "TASK-0001", "evidence.json"), pre)
    verification_service._start_local_verification(
        repo, "TASK-0001", load_task_record(repo, "TASK-0001"), "verifier"
    )
    assert (
        verification_service._finish_local_verification(
            repo, "TASK-0001", actor="verifier", conclusion="passed", route="REVIEW"
        )
        == "WAITING_FOR_FINAL_REVIEW"
    )
    return repo


def test_status_native_v2_lifecycle_and_freshness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _prepare_native_v2(tmp_path, monkeypatch)
    capsys.readouterr()
    assert main(["status", "TASK-0001", "--format", "json"]) == 0
    ps = json.loads(capsys.readouterr().out)
    assert (
        ps["verification_level"] == "V2"
        and ps["evidence"] == "awaiting_implementation_review_or_finalization"
    )
    assert "code_approved" not in ps["next_events"] and ps["missing_conditions"] == [
        "implementation_review",
        "finalization",
    ]

    resolve_task_path(repo, "TASK-0001", "review-package.md").write_text(
        review_package(), encoding="utf-8"
    )
    _record_review(repo, tmp_path, stage="implementation", review_id="REV-1002")
    capsys.readouterr()
    assert main(["status", "TASK-0001", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["missing_conditions"] == ["finalization"]

    verification_service.verify_task(repo, "TASK-0001", actor="verifier", finalize=True)
    fe = read_task_json(repo, "TASK-0001", "evidence.json", contract_name="evidence")
    mut = fe["targeted_mutation"]
    passing = TargetedMutationFacts(
        True,
        None,
        str(mut["evidence_ref"]),
        str(mut["mutation_evidence_sha256"]),
        str(mut["manifest_ref"]),
        tuple(mut["results"]),
    )
    monkeypatch.setattr(approval_service, "consume_targeted_mutation_evidence", lambda *_a: passing)
    monkeypatch.setattr(gate_service, "consume_targeted_mutation_evidence", lambda *_a: passing)
    assert (
        main(
            [
                "approve",
                "TASK-0001",
                "--type",
                "code",
                "--actor",
                "reviewer",
                "--reason",
                "V2 final approved",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert main(["status", "TASK-0001", "--format", "json"]) == 0
    app = json.loads(capsys.readouterr().out)
    assert (
        app["current_state"] == "APPROVED_FOR_MERGE"
        and app["evidence"] == "passed"
        and app["merge_readiness"] == "gate_required"
    )

    failed = TargetedMutationFacts(
        False,
        "MUTATION_NOT_KILLED",
        str(mut["evidence_ref"]),
        str(mut["mutation_evidence_sha256"]),
        str(mut["manifest_ref"]),
        tuple(mut["results"]),
    )
    monkeypatch.setattr(gate_service, "consume_targeted_mutation_evidence", lambda *_a: failed)
    assert main(["status", "TASK-0001", "--format", "json"]) == 0
    mf = json.loads(capsys.readouterr().out)
    assert (
        mf["evidence"] == mf["approvals"] == "stale"
        and mf["merge_readiness"] == "reverification_required"
    )

    monkeypatch.setattr(gate_service, "consume_targeted_mutation_evidence", lambda *_a: passing)
    atomic_write_json(
        resolve_task_path(repo, "TASK-0001", "evidence.json"),
        {**fe, "generated_at": "2026-08-24T00:00:00Z"},
    )
    assert main(["status", "TASK-0001", "--format", "json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert (
        st["evidence"] == st["approvals"] == "stale"
        and st["merge_readiness"] == "reverification_required"
    )
