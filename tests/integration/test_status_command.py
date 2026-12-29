"""Integration tests for read-only status output."""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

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
from tests.e2e.scenario_support import DEFAULT_REPO_ID as REPOSITORY_ID
from tests.e2e.scenario_support import cli_ok

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TID = "TASK-0001"
_BASE = ["CLASSIFIED", "READY_TO_IMPLEMENT", "IMPLEMENTING", "VERIFYING", "VERIFIED"]
PATHS: dict[str, list[str]] = {
    "NEW": [],
    "WAITING_FOR_ASK": ["CLASSIFIED", "WAITING_FOR_ASK"],
    "READY_TO_IMPLEMENT": _BASE[:2],
    "IMPLEMENTING": _BASE[:3],
    "FAILED": [*_BASE[:4], "FAILED"],
    "VERIFIED": _BASE,
    "APPROVED_FOR_MERGE": [*_BASE, "APPROVED_FOR_MERGE"],
    "MERGED": [*_BASE, "APPROVED_FOR_MERGE", "MERGED"],
}
_SEED: tuple[Path, str] | None = None


def _fx(name: str) -> dict[str, Any]:
    return json.loads(
        (PROJECT_ROOT / f"tests/fixtures/contracts/valid/{name}.json").read_text(encoding="utf-8")
    )


@pytest.fixture(scope="module", autouse=True)
def _status_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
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
    task = _fx("task")
    task.update(
        task_id=TID,
        repository_id=REPOSITORY_ID,
        branch="main",
        base_commit=head,
        subject_commit=head,
        worktree_dirty=False,
        current_state=state,
        repository_path_at_creation=repository.resolve().as_posix(),
    )
    task["decision_units"][0]["task_id"] = TID
    et, cur, ts = {"task_id": TID, "current_state": "NEW"}, "NEW", "2026-08-20T14:00:00Z"
    evs = [
        create_record_event(
            et, event_type="task_created", actor="aiflow", payload={}, sequence=1, occurred_at=ts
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
                occurred_at=ts,
            )
        )
        cur = tgt
    td = repository / ".ai/tasks" / TID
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
    assert main(["status", TID, "--format", "json"]) == 0
    s = json.loads(capsys.readouterr().out)
    exp_mr = "reverification_required" if state == "APPROVED_FOR_MERGE" else "not_applicable"
    assert s["task_id"] == TID and s["current_state"] == state and s["merge_readiness"] == exp_mr
    assert (
        s["observed_head"] == run_git(repo, "rev-parse", "HEAD")
        and s["route"] == s["verification_level"] == "not_available"
    )
    if state == "APPROVED_FOR_MERGE":
        assert s["missing_conditions"] == ["reverification"]


@pytest.mark.parametrize(
    ("st", "route", "cls", "app", "ev", "exp"),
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
    st: str, route: str, cls: str, app: str, ev: str, exp: str
) -> None:
    assert (
        status_service._merge_readiness(
            state=st,
            route=route,
            classification=cls,
            approvals=app,
            evidence=ev,
            policy_ready=True,
            repository_ready=True,
            scope_ready=True,
        )
        == exp
    )


def test_status_fail_closed_defaults_and_missing_or_unavailable_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # _merge_readiness defaults fail closed in APPROVED_FOR_MERGE
    for route, approvals in (("REVIEW", "current"), ("AUTO", "not_available")):
        assert (
            status_service._merge_readiness(
                state="APPROVED_FOR_MERGE",
                route=route,
                classification="fresh",
                approvals=approvals,
                evidence="passed",
            )
            == "reverification_required"
        )
    for flag in ("policy_ready", "repository_ready", "scope_ready"):
        flags = {"policy_ready": True, "repository_ready": True, "scope_ready": True, flag: False}
        assert (
            status_service._merge_readiness(
                state="APPROVED_FOR_MERGE",
                route="AUTO",
                classification="fresh",
                approvals="not_available",
                evidence="passed",
                **flags,
            )
            == "reverification_required"
        )

    # _evidence_status fails closed when V2 facts are missing or non-True
    bind = {
        "base_commit": "1" * 40,
        "subject_commit": "2" * 40,
        "policy_sha256": "b" * 64,
        "spec_sha256": "a" * 64,
    }
    ev = {"schema_version": "1.0", "conclusion": "passed", "verification_level": "V2", **bind}
    base_cur: dict[str, object] = {
        "task_id": TID,
        **bind,
        "governance_only": True,
        "verification_level": "V2",
    }
    all_v2_true = dict.fromkeys(status_service.V2_CODE_APPROVAL_FACTS, True)
    assert status_service._evidence_status(ev, {**base_cur, **all_v2_true}) == "passed"
    assert status_service._evidence_status(ev, base_cur) == "stale"
    for key in status_service.V2_CODE_APPROVAL_FACTS:
        missing_key = {**base_cur, **all_v2_true}
        missing_key.pop(key)
        assert status_service._evidence_status(ev, missing_key) == "stale"
        assert (
            status_service._evidence_status(ev, {**base_cur, **all_v2_true, key: None}) == "stale"
        )
        assert (
            status_service._evidence_status(ev, {**base_cur, **all_v2_true, key: "unavailable"})
            == "stale"
        )

    # summarize_task fails closed on missing/"unavailable" readiness keys, detached HEAD, no policy
    repo = _prepare_gate(tmp_path / "fail_closed", monkeypatch, review=True)
    _approve_current_review_implementation(repo, tmp_path / "fail_closed")
    assert status_service.summarize_task(repo, TID).merge_readiness == "gate_required"

    real_current_facts = status_service._current_facts
    for key in ("classification_policy_current", "merge_repository_current", "merge_scope_current"):
        for mode in ("missing", None, "unavailable"):

            def _patched_facts(
                *args: Any,
                _key: str = key,
                _mode: object = mode,
                **kwargs: Any,
            ) -> dict[str, object]:
                facts = real_current_facts(*args, **kwargs)
                if _mode == "missing":
                    facts.pop(_key, None)
                else:
                    facts[_key] = _mode
                return facts

            monkeypatch.setattr(status_service, "_current_facts", _patched_facts)
            assert (
                status_service.summarize_task(repo, TID).merge_readiness
                == "reverification_required"
            )
    monkeypatch.setattr(status_service, "_current_facts", real_current_facts)
    assert status_service.summarize_task(repo, TID).merge_readiness == "gate_required"

    branch = run_git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    run_git(repo, "checkout", "--detach", "HEAD")
    assert status_service.summarize_task(repo, TID).merge_readiness == "reverification_required"
    run_git(repo, "checkout", branch)
    assert status_service.summarize_task(repo, TID).merge_readiness == "gate_required"

    shutil.rmtree(repo / ".ai/policy")
    assert status_service.summarize_task(repo, TID).merge_readiness == "reverification_required"


def test_text_status_and_basic_classifications_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = create_repository(tmp_path / "r1")
    td = create_task(repo, "READY_TO_IMPLEMENT")
    monkeypatch.chdir(repo)
    tracked = [td / "task.yaml", td / "events.jsonl"]
    bef = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}
    assert main(["status", TID]) == 0
    out = capsys.readouterr().out
    assert "State: READY_TO_IMPLEMENT" in out and "Next events: implementation_started" in out
    assert bef == {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}

    valid_app = _fx("approval")
    act_app = {
        **valid_app,
        "approval_type": "action",
        "action_sha256": "c" * 64,
        "expires_at": "2099-01-01T00:00:00Z",
        "single_use": True,
    }
    atomic_write_json(td / "approvals.json", [act_app])
    assert main(["status", TID, "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["approvals"] == "not_applicable"

    r2 = create_repository(tmp_path / "r2")
    d2 = create_task(r2, "WAITING_FOR_ASK")
    atomic_write_json(d2 / "classification.json", _fx("classification"))
    monkeypatch.chdir(r2)
    assert main(["status", TID, "--format", "json"]) == 0
    s2 = json.loads(capsys.readouterr().out)
    assert s2["route"] == "REVIEW" and s2["verification_level"] == "V1"

    for bad_app in (valid_app, {}):
        rb = create_repository(tmp_path / f"bad_{bool(bad_app)}")
        atomic_write_json(create_task(rb, "NEW") / "approvals.json", [bad_app])
        monkeypatch.chdir(rb)
        assert (
            main(["status", TID, "--format", "json"]) == 0
            and json.loads(capsys.readouterr().out)["approvals"] == "stale"
        )

    rc = create_repository(tmp_path / "corrupt")
    (create_task(rc, "NEW") / "events.jsonl").write_text("{broken\n", encoding="utf-8")
    monkeypatch.chdir(rc)
    assert main(["status", TID]) == 1 and "parse" in capsys.readouterr().err.lower()

    rm = create_repository(tmp_path / "mismatch")
    dm = create_task(rm, "NEW")
    t = yaml.safe_load((dm / "task.yaml").read_text(encoding="utf-8"))
    t["current_state"] = "CLASSIFIED"
    atomic_write_yaml(dm / "task.yaml", t)
    monkeypatch.chdir(rm)
    assert main(["status", TID]) == 1 and "match" in capsys.readouterr().err.lower()

    with pytest.raises(SystemExit) as caught:
        main(["status", "--help"])
    assert caught.value.code == 0 and "--format" in capsys.readouterr().out


def _status_json(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    cli_ok(f"status {TID} --format json")
    val = json.loads(capsys.readouterr().out)
    assert isinstance(val, dict)
    return val


def _approve_current_review_implementation(repository: Path, tmp_path: Path) -> None:
    resolve_task_path(repository, TID, "review-package.md").write_text(
        review_package(), encoding="utf-8"
    )
    _record_review(repository, tmp_path, stage="implementation", review_id="REV-9001")
    cli_ok(f"approve {TID} --type code --actor reviewer --reason current")


def _rev_app_status(
    repository: Path, *, req: list[str], cur: set[tuple[str, str]], state: str
) -> str:
    bind = {
        "base_commit": "1" * 40,
        "subject_commit": "2" * 40,
        "policy_sha256": "b" * 64,
        "spec_sha256": "a" * 64,
    }
    ev = {"schema_version": "1.0", "conclusion": "passed", **bind}
    ev_sha = status_service._artifact_digest(ev)
    cur_doc = {
        "task_id": TID,
        **bind,
        "governance_only": True,
        "evidence_sha256": ev_sha,
        "evidence_current": True,
    }
    apps = [
        {
            "schema_version": "1.0",
            "task_id": TID,
            "decision_unit_id": du,
            "approval_type": at,
            "actor": "reviewer",
            "reason": "ok",
            **bind,
            "approved_at": "2026-08-20T14:00:00Z",
            **({"evidence_sha256": ev_sha} if at == "code" else {}),
        }
        for du, at in cur
    ]
    td = repository / ".ai/tasks" / TID
    td.mkdir(parents=True)
    atomic_write_json(td / "approvals.json", apps)
    cls = {"classifications": [{"decision_unit_id": d, "route": "REVIEW"} for d in req]}
    return status_service._approval_status(
        repository, TID, cur_doc, ev, classification=cls, state=state, events=()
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
    assert (
        _rev_app_status(create_repository(tmp_path / "repository"), req=req, cur=cur, state=state)
        == expected
    )


def test_status_and_gate_approval_freshness_and_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _prepare_gate(tmp_path / "fresh", monkeypatch, review=True)
    capsys.readouterr()
    _approve_current_review_implementation(repo, tmp_path)
    capsys.readouterr()
    apps = read_task_json(repo, TID, "approvals.json")
    cs = next(i for i in apps if i["approval_type"] == "spec")
    cc = next(i for i in apps if i["approval_type"] == "code")
    atomic_write_json(
        resolve_task_path(repo, TID, "approvals.json"),
        [{**cs, "spec_sha256": "0" * 64}, cs, {**cc, "evidence_sha256": "0" * 64}, cc],
    )
    assert main(["status", TID, "--format", "json"]) == 0
    s = json.loads(capsys.readouterr().out)
    assert s["approvals"] == "current" and s["merge_readiness"] == "gate_required"
    assert (
        main(["gate", TID, "--format", "json"]) == 0
        and json.loads(capsys.readouterr().out)["passed"] is True
    )

    outside = repo / "outside.txt"
    outside.write_text("dirty\n", encoding="utf-8")
    assert _status_json(capsys)["missing_conditions"] == ["reverification"]
    outside.unlink()
    assert _status_json(capsys)["merge_readiness"] == "gate_required"
    run_git(repo, "checkout", "-b", "other-branch")
    assert _status_json(capsys)["merge_readiness"] == "reverification_required"

    r_stale = _prepare_gate(tmp_path / "stale", monkeypatch, review=True)
    capsys.readouterr()
    sp = next(
        i for i in read_task_json(r_stale, TID, "approvals.json") if i["approval_type"] == "spec"
    )
    atomic_write_json(
        resolve_task_path(r_stale, TID, "approvals.json"),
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
    assert _status_json(capsys)["approvals"] == "stale"
    assert main(["gate", TID, "--format", "json"]) == 2
    assert "GATE_CODE_APPROVAL_STALE" in json.loads(capsys.readouterr().out)["reason_codes"]

    r_drift = _prepare_gate(tmp_path / "drift", monkeypatch, review=True)
    _approve_current_review_implementation(r_drift, tmp_path / "drift")
    capsys.readouterr()
    cls = read_task_json(r_drift, TID, "classification.json", contract_name="classification")
    cls["effective_route"] = cls["classifications"][0]["route"] = "AUTO"
    atomic_write_json(resolve_task_path(r_drift, TID, "classification.json"), cls)
    d_out = _status_json(capsys)
    assert (
        d_out["classification"] == "fresh" and d_out["merge_readiness"] == "reverification_required"
    )

    tp = resolve_task_path(repo, TID, "task.yaml")
    t = read_task_yaml(repo, TID, "task.yaml", contract_name="task")
    for sub in ("0" * 40, None):
        atomic_write_yaml(tp, {**t, "subject_commit": sub})
        assert _status_json(capsys)["merge_readiness"] == "reverification_required"
    atomic_write_yaml(tp, t)

    def _cboom(*_a: object, **_kw: object) -> bool:
        raise ContractError("bad")

    monkeypatch.setattr(status_service, "classification_matches_policy", _cboom)
    assert _status_json(capsys)["merge_readiness"] == "reverification_required"


def _prepare_native_v2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = create_policy_repository(tmp_path / "repository")
    start(repo, monkeypatch)
    t = read_task_yaml(repo, TID, "task.yaml", contract_name="task")
    unit = _auto_unit(TID)
    unit["impact"] = {"level": "medium"}
    unit["change_characteristics"].update(
        mechanical=False, behavior_changed=True, code_modified=True
    )
    req_keys = (
        "acceptance_required",
        "integration_required",
        "targeted_mutation_required",
        "independent_verifier_required",
    )
    unit["verification_requirements"] = dict.fromkeys(req_keys, True)
    t["decision_units"] = [unit]
    atomic_write_yaml(resolve_task_path(repo, TID, "task.yaml"), t)
    resolve_task_path(repo, TID, "spec.md").write_text(specification(), encoding="utf-8")
    cli_ok(f"classify {TID} --actor classifier")
    cli_ok(f"freeze {TID} --actor specifier")
    _record_review(repo, tmp_path, stage="design", review_id="REV-1001")
    dctx = json.loads((tmp_path / "REV-1001-context.json").read_text(encoding="utf-8"))
    cli_ok(f"approve {TID} --type spec --actor reviewer --reason approved")
    cli_ok(f"begin {TID} --actor implementer")
    vctx = build_verifier_context(repo, TID)
    save_verifier_context(repo, TID, vctx)
    ct, cls, bundle = (
        load_task_record(repo, TID).task,
        read_task_json(repo, TID, "classification.json", contract_name="classification"),
        load_policy_bundle(repo),
    )
    v2 = next(
        lvl for lvl in bundle.documents["verification-levels.yaml"]["levels"] if lvl["id"] == "V2"
    )
    ev = _fx("evidence-v2")
    chk0 = {
        **ev["checks"][0],
        "stdout_log_ref": None,
        "stderr_log_ref": None,
        "duration_ms": 0,
        "command_summary": "fixture",
        "tool_version": "fixture",
    }
    ev.update(
        task_id=TID,
        repository_id=ct["repository_id"],
        branch=ct["branch"],
        base_commit=ct["base_commit"],
        subject_commit=ct["subject_commit"],
        spec_sha256=ct["frozen_spec_sha256"],
        policy_sha256=bundle.sha256,
        classification_input_sha256=cls["classification_input_sha256"],
        checks=[{**chk0, "check_id": c["id"], "category": c["id"]} for c in v2["checks"]],
        reproduce_command=["python", "-m", "aiflow", "verify", TID, "--actor", "verifier"],
        verifier_actor="verifier",
        verifier_context_sha256=vctx["context_sha256"],
        review_refs={"design": {"review_id": "REV-1001", "context_sha256": dctx["context_sha256"]}},
    )
    atomic_write_json(resolve_task_path(repo, TID, "evidence.json"), prepare_v2_pre_evidence(ev))
    verification_service._start_local_verification(
        repo, TID, load_task_record(repo, TID), "verifier"
    )
    assert (
        verification_service._finish_local_verification(
            repo, TID, actor="verifier", conclusion="passed", route="REVIEW"
        )
        == "WAITING_FOR_FINAL_REVIEW"
    )
    return repo


def test_status_native_v2_lifecycle_and_freshness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _prepare_native_v2(tmp_path, monkeypatch)
    capsys.readouterr()
    ps = _status_json(capsys)
    assert (
        ps["verification_level"] == "V2"
        and ps["evidence"] == "awaiting_implementation_review_or_finalization"
        and ps["verification_run_state"] == "awaiting_finalization"
        and ps["verification_drift_reason"] is None
    )
    assert ps["missing_conditions"] == ["implementation_review", "finalization"]

    resolve_task_path(repo, TID, "review-package.md").write_text(review_package(), encoding="utf-8")
    _record_review(repo, tmp_path, stage="implementation", review_id="REV-1002")
    capsys.readouterr()
    assert _status_json(capsys)["missing_conditions"] == ["finalization"]

    verification_service.verify_task(repo, TID, actor="verifier", finalize=True)
    fe = read_task_json(repo, TID, "evidence.json", contract_name="evidence")
    mut = fe["targeted_mutation"]
    mut_args = (
        str(mut["evidence_ref"]),
        str(mut["mutation_evidence_sha256"]),
        str(mut["manifest_ref"]),
        tuple(mut["results"]),
    )
    passing = TargetedMutationFacts(True, None, *mut_args)
    monkeypatch.setattr(approval_service, "consume_targeted_mutation_evidence", lambda *_a: passing)
    monkeypatch.setattr(gate_service, "consume_targeted_mutation_evidence", lambda *_a: passing)
    cli_ok(f"approve {TID} --type code --actor reviewer --reason approved")
    capsys.readouterr()
    app = _status_json(capsys)
    assert (
        app["current_state"] == "APPROVED_FOR_MERGE"
        and app["evidence"] == "passed"
        and app["merge_readiness"] == "gate_required"
        and app["verification_run_state"] == "passed"
        and app["verification_drift_reason"] is None
    )

    failed = TargetedMutationFacts(False, "MUTATION_NOT_KILLED", *mut_args)
    monkeypatch.setattr(gate_service, "consume_targeted_mutation_evidence", lambda *_a: failed)
    mf = _status_json(capsys)
    assert (
        mf["evidence"] == mf["approvals"] == "stale"
        and mf["merge_readiness"] == "reverification_required"
    )

    monkeypatch.setattr(gate_service, "consume_targeted_mutation_evidence", lambda *_a: passing)
    atomic_write_json(
        resolve_task_path(repo, TID, "evidence.json"),
        {**fe, "generated_at": "2026-08-24T00:00:00Z"},
    )
    st = _status_json(capsys)
    assert (
        st["evidence"] == st["approvals"] == "stale"
        and st["merge_readiness"] == "reverification_required"
    )


def test_status_merged_historical_text_and_json_key_stability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    expected_json_keys = {
        "task_id",
        "goal",
        "repository_id",
        "current_state",
        "merge_readiness",
        "route",
        "verification_level",
        "next_events",
        "missing_conditions",
        "base_commit",
        "subject_commit",
        "observed_head",
        "worktree_dirty",
        "dirty_paths",
        "classification",
        "approvals",
        "evidence",
        "verification_run_state",
        "verification_drift_reason",
    }

    # Case 1: MERGED fixture with empty merge_recorded payload omits Merge commit line.
    repo = create_repository(tmp_path / "merged-empty")
    td = create_task(repo, "MERGED")
    monkeypatch.chdir(repo)
    assert main(["status", TID, "--format", "json"]) == 0
    payload_empty = json.loads(capsys.readouterr().out)
    assert set(payload_empty.keys()) == expected_json_keys
    assert payload_empty["verification_run_state"] == "not_applicable"
    assert payload_empty["verification_drift_reason"] is None
    assert main(["status", TID]) == 0
    text_empty = capsys.readouterr().out
    assert "(historical — task MERGED)" in text_empty
    assert "Merge commit:" not in text_empty
    assert "Verification run: not_applicable" in text_empty

    # Case 2: MERGED event carrying merge_commit surfaces Merge commit in text, keeps JSON keys.
    merge_sha = "a" * 40
    evs = [
        json.loads(line)
        for line in (td / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    evs[-1]["payload"] = {"result": "merged", "merge_commit": merge_sha}
    atomic_write_text(
        td / "events.jsonl", "".join(json.dumps(e, sort_keys=True) + "\n" for e in evs)
    )
    assert main(["status", TID, "--format", "json"]) == 0
    payload_sha = json.loads(capsys.readouterr().out)
    assert set(payload_sha.keys()) == expected_json_keys
    assert payload_sha["verification_run_state"] == "not_applicable"
    assert payload_sha["verification_drift_reason"] is None
    assert main(["status", TID]) == 0
    text_sha = capsys.readouterr().out
    assert f"Merge commit: {merge_sha}" in text_sha
    assert "(historical — task MERGED)" in text_sha

    # Case 3: StatusSummary preserves 17-arg, 18-arg (merge_commit), and keyword construction.
    z = "0" * 40
    args17: tuple[Any, ...] = (
        TID,
        "goal",
        REPOSITORY_ID,
        "MERGED",
        "not_applicable",
        "REVIEW",
        "V1",
        (),
        (),
        z,
        z,
        z,
        False,
        (),
        "fresh",
        "current",
        "passed",
    )
    s17 = status_service.StatusSummary(*args17)
    s18 = status_service.StatusSummary(*args17, merge_sha)
    skw = status_service.StatusSummary(
        *args17,
        merge_commit=merge_sha,
        verification_run_state="not_started",
        verification_drift_reason="VERIFICATION_NOT_STARTED_DIRTY_WORKTREE",
    )
    assert s17.merge_commit is None and s17.verification_run_state == "not_applicable"
    assert s18.merge_commit == merge_sha and s18.verification_run_state == "not_applicable"
    assert s18.verification_drift_reason is None
    assert (
        skw.merge_commit == merge_sha
        and skw.verification_run_state == "not_started"
        and skw.verification_drift_reason == "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE"
    )
    assert (
        "Verification run: not_started (VERIFICATION_NOT_STARTED_DIRTY_WORKTREE)" in skw.to_text()
    )


def test_unstarted_verification_drift_across_lifecycle_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. IMPLEMENTING: untouched -> no_changes; gov-only dirty -> no_changes;
    #    non-gov dirty -> DIRTY_WORKTREE; committed unsynced -> UNSYNCED_COMMIT;
    #    double-synced change+revert (empty diff) -> UNVERIFIED_SUBJECT;
    #    provisional verification_checked -> UNVERIFIED_SUBJECT.
    repo = _prepare_gate(tmp_path / "impl", monkeypatch, review=True)
    capsys.readouterr()
    # Build a fresh IMPLEMENTING task on a clean repo
    r_impl = create_policy_repository(tmp_path / "r-impl")
    start(r_impl, monkeypatch)
    t_impl = read_task_yaml(r_impl, TID, "task.yaml", contract_name="task")
    u_impl = _auto_unit(TID)
    u_impl["impact_scope"] = ["tracked.txt"]
    t_impl["decision_units"] = [u_impl]
    t_impl["allowed_scope"] = ["tracked.txt"]
    atomic_write_yaml(resolve_task_path(r_impl, TID, "task.yaml"), t_impl)
    resolve_task_path(r_impl, TID, "spec.md").write_text(specification(), encoding="utf-8")
    cli_ok(f"classify {TID} --actor c")
    cli_ok(f"freeze {TID} --actor s")
    cli_ok(f"begin {TID} --actor impl")
    capsys.readouterr()

    s0 = _status_json(capsys)
    assert s0["verification_run_state"] == "no_changes" and s0["verification_drift_reason"] is None

    # Governance-only dirty file does not trigger drift
    gov_note = resolve_task_path(r_impl, TID, "notes.md")
    gov_note.write_text("gov only\n", encoding="utf-8")
    s_gov = _status_json(capsys)
    assert (
        s_gov["verification_run_state"] == "no_changes"
        and s_gov["verification_drift_reason"] is None
    )
    gov_note.unlink()

    # Non-governance dirty edit -> VERIFICATION_NOT_STARTED_DIRTY_WORKTREE
    (r_impl / "tracked.txt").write_text("edited\n", encoding="utf-8")
    s_dirty = _status_json(capsys)
    assert (
        s_dirty["verification_run_state"] == "not_started"
        and s_dirty["verification_drift_reason"] == "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE"
    )

    # Committed without sync -> VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT
    commit_all(r_impl, "edit tracked")
    s_unsynced = _status_json(capsys)
    assert (
        s_unsynced["verification_run_state"] == "not_started"
        and s_unsynced["verification_drift_reason"] == "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT"
    )

    # Synced without verify -> VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT
    cli_ok(f"sync {TID} --actor impl")
    capsys.readouterr()
    s_synced = _status_json(capsys)
    assert (
        s_synced["verification_run_state"] == "not_started"
        and s_synced["verification_drift_reason"] == "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
    )

    # Revert change and sync again (empty base..subject diff) -> still UNVERIFIED_SUBJECT
    (r_impl / "tracked.txt").write_text("initial\n", encoding="utf-8")
    commit_all(r_impl, "revert tracked")
    cli_ok(f"sync {TID} --actor impl")
    capsys.readouterr()
    s_reverted = _status_json(capsys)
    assert (
        s_reverted["verification_run_state"] == "not_started"
        and s_reverted["verification_drift_reason"] == "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
    )

    # Provisional verification_checked returns to IMPLEMENTING -> still UNVERIFIED_SUBJECT
    verification_service._start_local_verification(r_impl, TID, load_task_record(r_impl, TID), "v")
    s_verifying = _status_json(capsys)
    assert (
        s_verifying["current_state"] == "VERIFYING"
        and s_verifying["verification_run_state"] == "verifying"
        and s_verifying["verification_drift_reason"] is None
    )
    verification_service._finish_local_verification(
        r_impl, TID, actor="v", conclusion="provisional", route="AUTO"
    )
    s_prov = _status_json(capsys)
    assert (
        s_prov["current_state"] == "IMPLEMENTING"
        and s_prov["verification_run_state"] == "not_started"
        and s_prov["verification_drift_reason"] == "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
    )

    # 2. VERIFIED & APPROVED_FOR_MERGE: passed with clean or gov-only attestation;
    #    dirty / unsynced / synced-unverified -> not_started with exact reasons.
    monkeypatch.chdir(repo)
    _approve_current_review_implementation(repo, tmp_path / "impl")
    capsys.readouterr()
    assert _status_json(capsys)["verification_run_state"] == "passed"
    resolve_task_path(repo, TID, "attestation-approved.md").write_text(
        "gov approved\n", encoding="utf-8"
    )
    commit_all(repo, "gov attestation approved")
    s_app_att = _status_json(capsys)
    assert (
        s_app_att["observed_head"] != s_app_att["subject_commit"]
        and s_app_att["verification_run_state"] == "passed"
        and s_app_att["verification_drift_reason"] is None
    )
    allowed_app = load_task_record(repo, TID).task["allowed_scope"]
    app_target = repo / ("tracked.txt" if "tracked.txt" in allowed_app else "src/post_approve.py")
    app_target.parent.mkdir(parents=True, exist_ok=True)
    app_target.write_text("post-approve dirty\n", encoding="utf-8")
    s_app_dirty = _status_json(capsys)
    assert (
        s_app_dirty["verification_run_state"] == "not_started"
        and s_app_dirty["verification_drift_reason"] == "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE"
    )
    commit_all(repo, "post-approve commit")
    s_app_unsynced = _status_json(capsys)
    assert (
        s_app_unsynced["observed_head"] != s_app_unsynced["subject_commit"]
        and s_app_unsynced["verification_run_state"] == "not_started"
        and s_app_unsynced["verification_drift_reason"]
        == "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT"
    )
    cli_ok(f"sync {TID} --actor impl")
    capsys.readouterr()
    s_app_synced = _status_json(capsys)
    assert (
        s_app_synced["observed_head"] == s_app_synced["subject_commit"]
        and s_app_synced["verification_run_state"] == "not_started"
        and s_app_synced["verification_drift_reason"]
        == "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
    )

    # VERIFIED state drift matrix with real passed evidence + governance-only attestation commit
    r_ver = _prepare_gate(tmp_path / "r-ver", monkeypatch, review=False)
    capsys.readouterr()
    t_ver = read_task_yaml(r_ver, TID, "task.yaml", contract_name="task")
    t_ver["current_state"] = "VERIFIED"
    atomic_write_yaml(resolve_task_path(r_ver, TID, "task.yaml"), t_ver)
    evs_ver = [
        json.loads(line)
        for line in resolve_task_path(r_ver, TID, "events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line
    ]
    assert evs_ver[-1]["event_type"] == "merge_approved_automatically"
    atomic_write_text(
        resolve_task_path(r_ver, TID, "events.jsonl"),
        "".join(json.dumps(e, sort_keys=True) + "\n" for e in evs_ver[:-1]),
    )
    s_ver_pass = _status_json(capsys)
    assert (
        s_ver_pass["current_state"] == "VERIFIED"
        and s_ver_pass["evidence"] == "passed"
        and s_ver_pass["verification_run_state"] == "passed"
        and s_ver_pass["verification_drift_reason"] is None
    )
    # Governance-only attestation commit (HEAD != subject_commit) stays passed
    att_note = resolve_task_path(r_ver, TID, "attestation-note.md")
    att_note.write_text("gov attestation\n", encoding="utf-8")
    commit_all(r_ver, "gov attestation commit")
    s_ver_att = _status_json(capsys)
    assert (
        s_ver_att["observed_head"] != s_ver_att["subject_commit"]
        and s_ver_att["verification_run_state"] == "passed"
        and s_ver_att["verification_drift_reason"] is None
    )
    # Non-governance edit -> dirty -> unsynced commit -> synced (old pass must not mask later sync)
    allowed_ver = load_task_record(r_ver, TID).task["allowed_scope"]
    ver_target = r_ver / ("tracked.txt" if "tracked.txt" in allowed_ver else "src/ver_edit.py")
    ver_target.parent.mkdir(parents=True, exist_ok=True)
    ver_target.write_text("ver dirty\n", encoding="utf-8")
    assert (
        _status_json(capsys)["verification_drift_reason"]
        == "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE"
    )
    commit_all(r_ver, "ver unsynced")
    s_ver_unsync = _status_json(capsys)
    assert (
        s_ver_unsync["observed_head"] != s_ver_unsync["subject_commit"]
        and s_ver_unsync["verification_drift_reason"] == "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT"
    )
    cli_ok(f"sync {TID} --actor impl")
    capsys.readouterr()
    s_ver_synced = _status_json(capsys)
    assert (
        s_ver_synced["observed_head"] == s_ver_synced["subject_commit"]
        and s_ver_synced["verification_run_state"] == "not_started"
        and s_ver_synced["verification_drift_reason"]
        == "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
    )

    # 3. V2 pre-review pass -> abandon rerun -> FAILED ((failed, None), no finalization override)
    #    -> retry into IMPLEMENTING ((not_started, UNVERIFIED_SUBJECT), no finalization override)
    r_v2 = _prepare_native_v2(tmp_path / "v2-abandon", monkeypatch)
    capsys.readouterr()
    verification_service._start_local_verification(
        r_v2, TID, load_task_record(r_v2, TID), "verifier"
    )
    cli_ok(f"verify {TID} --abandon --actor verifier --reason interrupted")
    capsys.readouterr()
    s_abandoned = _status_json(capsys)
    assert (
        s_abandoned["current_state"] == "FAILED"
        and s_abandoned["verification_run_state"] == "failed"
        and s_abandoned["verification_drift_reason"] is None
        and s_abandoned["missing_conditions"] == ["retry_reason_or_escalation"]
    )
    # Unchanged FAILED -> dirty -> unsynced -> synced after failure -> not_started
    (r_v2 / "tracked.txt").write_text("failed edit\n", encoding="utf-8")
    assert (
        _status_json(capsys)["verification_drift_reason"]
        == "VERIFICATION_NOT_STARTED_DIRTY_WORKTREE"
    )
    commit_all(r_v2, "failed fix commit")
    assert (
        _status_json(capsys)["verification_drift_reason"]
        == "VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT"
    )
    # Reset to clean failed subject and retry: old V2 pre-review evidence must not mask drift.
    r_v2_retry = _prepare_native_v2(tmp_path / "v2-retry", monkeypatch)
    capsys.readouterr()
    verification_service._start_local_verification(
        r_v2_retry, TID, load_task_record(r_v2_retry, TID), "verifier"
    )
    cli_ok(f"verify {TID} --abandon --actor verifier --reason interrupted")
    cli_ok(f"begin {TID} --actor implementer --reason retry")
    capsys.readouterr()
    s_retried = _status_json(capsys)
    assert (
        s_retried["current_state"] == "IMPLEMENTING"
        and s_retried["verification_run_state"] == "not_started"
        and s_retried["verification_drift_reason"] == "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
        and s_retried["missing_conditions"] == ["implementation_result"]
    )

    # FAILED with post-failure sync on clean new subject -> not_started
    r_fsync = create_policy_repository(tmp_path / "r-fsync")
    start(r_fsync, monkeypatch)
    tf = read_task_yaml(r_fsync, TID, "task.yaml", contract_name="task")
    uf = _auto_unit(TID)
    uf["impact_scope"] = ["tracked.txt"]
    tf["decision_units"] = [uf]
    tf["allowed_scope"] = ["tracked.txt"]
    atomic_write_yaml(resolve_task_path(r_fsync, TID, "task.yaml"), tf)
    resolve_task_path(r_fsync, TID, "spec.md").write_text(specification(), encoding="utf-8")
    cli_ok(f"classify {TID} --actor c")
    cli_ok(f"freeze {TID} --actor s")
    cli_ok(f"begin {TID} --actor impl")
    verification_service._start_local_verification(
        r_fsync, TID, load_task_record(r_fsync, TID), "v"
    )
    verification_service._finish_local_verification(
        r_fsync, TID, actor="v", conclusion="failed", route="AUTO"
    )
    capsys.readouterr()
    assert _status_json(capsys)["verification_run_state"] == "failed"
    (r_fsync / "tracked.txt").write_text("post-fail fix\n", encoding="utf-8")
    commit_all(r_fsync, "post-fail commit")
    cli_ok(f"sync {TID} --actor impl")
    capsys.readouterr()
    s_fsync = _status_json(capsys)
    assert (
        s_fsync["current_state"] == "FAILED"
        and s_fsync["verification_run_state"] == "not_started"
        and s_fsync["verification_drift_reason"] == "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
    )

    # 4. Fail-closed _current_facts paths: empty dirty_paths, AiflowError, subj=None, bad base.
    from aiflow.git_context import GitContext

    head_sha = run_git(r_fsync, "rev-parse", "HEAD")
    dirty_empty_ctx = GitContext(REPOSITORY_ID, str(r_fsync), "main", head_sha, True, (), ())
    f_empty = status_service._current_facts(
        r_fsync,
        TID,
        {
            "repository_id": REPOSITORY_ID,
            "branch": "main",
            "base_commit": head_sha,
            "subject_commit": head_sha,
        },
        observed_head=head_sha,
        classification=None,
        events=(),
        context=dirty_empty_ctx,
    )
    assert f_empty["worktree_non_gov"] is True
    f_no_allow = status_service._current_facts(
        r_fsync,
        TID,
        {
            "repository_id": REPOSITORY_ID,
            "branch": "main",
            "base_commit": load_task_record(r_fsync, TID).task["base_commit"],
            "subject_commit": head_sha,
            "allowed_scope": [],
        },
        observed_head=head_sha,
        classification=None,
        events=(),
        context=None,
    )
    assert f_no_allow["committed_scope_oos"] is None

    base_sha = run_git(r_fsync, "rev-parse", "HEAD~1")
    f_subj_none = status_service._current_facts(
        r_fsync,
        TID,
        {
            "repository_id": REPOSITORY_ID,
            "branch": "main",
            "base_commit": base_sha,
            "subject_commit": None,
        },
        observed_head=head_sha,
        classification=None,
        events=(),
        context=None,
    )
    assert f_subj_none["head_ahead_non_gov"] is True

    f_subj_none_err = status_service._current_facts(
        r_fsync,
        TID,
        {
            "repository_id": REPOSITORY_ID,
            "branch": "main",
            "base_commit": "0" * 40,
            "subject_commit": None,
        },
        observed_head=head_sha,
        classification=None,
        events=(),
        context=None,
    )
    assert f_subj_none_err["head_ahead_non_gov"] is True

    f_bad_base = status_service._current_facts(
        r_fsync,
        TID,
        {
            "repository_id": REPOSITORY_ID,
            "branch": "main",
            "base_commit": None,
            "subject_commit": "0" * 40,
        },
        observed_head=head_sha,
        classification=None,
        events=(),
        context=None,
    )
    assert f_bad_base["head_ahead_non_gov"] is True

    with monkeypatch.context() as mp:
        mp.setattr(
            status_service.scope,
            "assess_governance_only_scope",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                ContractError("bad", code="SCOPE_PATH_INVALID")
            ),
        )
        dirty_ctx = GitContext(
            REPOSITORY_ID, str(r_fsync), "main", head_sha, True, ("tracked.txt",), ("tracked.txt",)
        )
        f_wt_err = status_service._current_facts(
            r_fsync,
            TID,
            {
                "repository_id": REPOSITORY_ID,
                "branch": "main",
                "base_commit": head_sha,
                "subject_commit": head_sha,
            },
            observed_head=head_sha,
            classification=None,
            events=(),
            context=dirty_ctx,
        )
        assert f_wt_err["worktree_non_gov"] is True

    # Clean baseline IMPLEMENTING (worktree_dirty=False, HEAD == subject == base): AiflowError in
    # path collection or governance assessment must fail closed as unverified drift, not no_changes.
    r_err = create_repository(tmp_path / "r-err")
    create_task(r_err, "IMPLEMENTING")
    clean_head = run_git(r_err, "rev-parse", "HEAD")
    clean_ctx = GitContext(REPOSITORY_ID, str(r_err), "main", clean_head, False, (), ())
    monkeypatch.chdir(r_err)
    for attr in ("collect_verification_changed_paths", "assess_governance_only_scope"):
        with monkeypatch.context() as mp:
            mp.setattr(status_service, "collect_git_context", lambda *_a, **_kw: clean_ctx)
            mp.setattr(
                status_service.scope,
                attr,
                lambda *_a, **_kw: (_ for _ in ()).throw(
                    ContractError("boom", code="SCOPE_PATH_INVALID")
                ),
            )
            s_err = _status_json(capsys)
            assert (
                s_err["worktree_dirty"] is False
                and s_err["verification_run_state"] == "not_started"
                and s_err["verification_drift_reason"]
                == "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT"
            )
