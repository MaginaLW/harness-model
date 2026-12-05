from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_begin_close_commands import commit_all, create_repository, make_ready, start

from aiflow.cli import main as cli_main
from aiflow.errors import ContractError
from aiflow.escalation import escalate_task
from aiflow.observation import parse_observation
from aiflow.observation_decision import DecisionRoute, VerificationLevel
from aiflow.observation_service import apply_observation
from aiflow.policy import load_policy_bundle
from aiflow.storage import atomic_write_json, atomic_write_yaml, read_task_json
from aiflow.task_service import TaskRecord, TransitionResult, load_task_record
from tests.e2e.scenario_support import cli_ok, snap_files
from tools.hooks import pre_command, pre_commit

DENIED_ACTIONS = [
    ("push", "origin/main"),
    ("merge", "main"),
    ("deploy", "production"),
    ("delete", "release-archive"),
    ("secret_export", "audit-bundle"),
    ("paid_external_call", "provider-request"),
]


def _escalate_block(repo: Path) -> None:
    escalate_task(
        repo,
        "TASK-0001",
        target_route="BLOCK",
        reason_code="policy_changed",
        impact="test blocked",
        next_step="retain blocked",
        actor="setup",
    )


def _bound_obs(repo: Path, kind: str) -> Any:
    task = load_task_record(repo, "TASK-0001").task
    summary: dict[str, object] = (
        {"artifact": "evidence", "reason_code": "stale"}
        if kind == "evidence_missing"
        else {"paths": ["src/outside_scope.py"]}
    )
    return parse_observation(
        {
            "schema_version": "1.0",
            "task_id": "TASK-0001",
            "base_commit": task["base_commit"],
            "subject_commit": task["subject_commit"],
            "policy_sha256": load_policy_bundle(repo).sha256,
            "source": "cli",
            "kind": kind,
            "summary": summary,
        }
    )


def _repo_at(
    tmp_path: Path, mp: pytest.MonkeyPatch, *, route: str, begin: bool = False, block: bool = False
) -> Path:
    repo = create_repository(tmp_path / "repository")
    start(repository=repo, monkeypatch=mp)
    make_ready(repo, route=route, valid_approval=(begin and route == "REVIEW"))
    if block:
        _escalate_block(repo)
    elif begin:
        assert cli_main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
    return repo


def _cmd_events(repo: Path) -> list[dict[str, object]]:
    return [
        e
        for e in load_task_record(repo, "TASK-0001").events
        if e["event_type"] in {"observation_recorded", "observation_refused"}
    ]


def _record_generic_action(
    repo: Path, tmp_path: Path, *, action: str, target: str, expires_at: str
) -> None:
    task = load_task_record(repo, "TASK-0001").task
    ap = tmp_path / "generic-action.json"
    ap.write_text(
        json.dumps(
            {
                "decision_unit_id": "DU-001",
                "action_type": action,
                "target": target,
                "parameter_summary": "generic action approval",
                "subject_commit": task["subject_commit"],
                "conditions": ["current"],
                "expires_at": "2099-01-01T00:00:00Z",
                "single_use": True,
            }
        ),
        encoding="utf-8",
    )
    cli_ok(f"approve TASK-0001 --type action --actor reviewer --reason g --action-file {ap}")
    if expires_at != "2099-01-01T00:00:00Z":
        apps = read_task_json(repo, "TASK-0001", "approvals.json")
        apps[-1]["expires_at"] = expires_at
        atomic_write_json(repo / ".ai/tasks/TASK-0001/approvals.json", apps)


def _assert_refusal(repo: Path, *, action: str, target: str) -> dict[str, object]:
    rec, evs = load_task_record(repo, "TASK-0001"), _cmd_events(repo)
    assert len(evs) == 1
    ev = evs[0]
    pl = ev["payload"]
    assert ev["event_type"] == "observation_refused" and ev["actor"] == "hook_pre_command"
    assert pl["observation"] == {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "base_commit": rec.task["base_commit"],
        "subject_commit": rec.task["subject_commit"],
        "policy_sha256": load_policy_bundle(repo).sha256,
        "source": "hook_pre_command",
        "kind": "high_risk_command",
        "summary": {"action": action, "target_ref": target},
    }
    assert (
        pl["decision"]["disposition"] == "refuse" and pl["decision"]["execution_allowed"] is False
    )
    return ev


def _assert_hook_obs(repo: Path, *, ev_type: str, paths: list[str]) -> dict[str, object]:
    rec = load_task_record(repo, "TASK-0001")
    matching = [e for e in rec.events if e["event_type"] == ev_type]
    assert len(matching) == 1
    ev = matching[0]
    assert ev["actor"] == "hook_pre_commit" and ev["payload"]["observation"]["summary"] == {
        "paths": paths
    }
    return ev


def _add_oos(repo: Path) -> list[str]:
    paths = ["outside/a.py", "outside/z.py"]
    for p in paths:
        t = repo / p
        t.parent.mkdir(parents=True, exist_ok=True)
        t.write_text("outside\n", encoding="utf-8")
    return paths


@pytest.mark.parametrize(
    ("route", "kind", "ev_type"),
    [
        ("BLOCK", "scope_out_of_bounds", "observation_recorded"),
        ("REVIEW", "evidence_missing", "observation_refused"),
    ],
)
def test_ledger_record_refuse_idempotent_and_escalation_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, kind: str, ev_type: str
) -> None:
    repo = _repo_at(tmp_path / "idem", monkeypatch, route=route, block=(route == "BLOCK"))
    bef = load_task_record(repo, "TASK-0001")
    obs = _bound_obs(repo, kind)
    r1, r2 = (
        apply_observation(repo, "TASK-0001", obs, actor="obs"),
        apply_observation(repo, "TASK-0001", obs, actor="obs"),
    )
    aft = load_task_record(repo, "TASK-0001")
    m = [e for e in aft.events if e["event_type"] == ev_type]
    assert aft.task["current_state"] == bef.task["current_state"] and len(m) == 1
    assert (
        r1.audit_event == r2.audit_event == m[0]
        and r1.escalation_event is r2.escalation_event is None
    )

    r_esc = _repo_at(tmp_path / "esc", monkeypatch, route="AUTO")
    o2 = _bound_obs(r_esc, "scope_out_of_bounds")
    from aiflow import observation_service

    real_esc = observation_service.escalate_task
    monkeypatch.setattr(
        observation_service,
        "escalate_task",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            ContractError("int", code="ESCALATION_INTERRUPTED")
        ),
    )
    with pytest.raises(ContractError) as esc_err:
        apply_observation(r_esc, "TASK-0001", o2, actor="obs")
    assert esc_err.value.code == "ESCALATION_INTERRUPTED"
    assert load_task_record(r_esc, "TASK-0001").task["current_state"] == "READY_TO_IMPLEMENT"

    monkeypatch.setattr(observation_service, "escalate_task", real_esc)
    recov = apply_observation(r_esc, "TASK-0001", o2, actor="obs")
    replay = apply_observation(r_esc, "TASK-0001", o2, actor="obs")
    fin = load_task_record(r_esc, "TASK-0001")
    assert (
        fin.task["current_state"] == "ESCALATED"
        and recov.escalation_event is not None
        and replay.escalation_event is None
    )
    assert [e["event_type"] for e in fin.events].count("observation_recorded") == 1


def test_pre_commit_review_auto_ask_block_and_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r_rev = _repo_at(tmp_path / "rev", monkeypatch, route="REVIEW", begin=True)
    p_rev = _add_oos(r_rev)
    assert (
        pre_commit.check_pre_commit(r_rev, "TASK-0001")
        == pre_commit.check_pre_commit(r_rev, "TASK-0001")
        == (False, ("SCOPE_EXPANDED",))
    )
    ev_rev = _assert_hook_obs(r_rev, ev_type="observation_refused", paths=p_rev)
    assert (
        load_task_record(r_rev, "TASK-0001").task["current_state"] == "IMPLEMENTING"
        and ev_rev["payload"]["decision"]["disposition"] == "refuse"
    )

    for route in ("AUTO", "ASK"):
        ra = _repo_at(tmp_path / route, monkeypatch, route=route, begin=True)
        pa = _add_oos(ra)
        assert pre_commit.check_pre_commit(ra, "TASK-0001") == (False, ("SCOPE_EXPANDED",))
        ev_a = _assert_hook_obs(ra, ev_type="observation_recorded", paths=pa)
        assert load_task_record(ra, "TASK-0001").task["current_state"] == "ESCALATED"
        assert ev_a["payload"]["decision"]["target_route"] == "REVIEW"

    r_blk = _repo_at(tmp_path / "blk", monkeypatch, route="BLOCK", block=True)
    pb = _add_oos(r_blk)
    assert pre_commit.check_pre_commit(r_blk, "TASK-0001") == (
        False,
        ("SCOPE_EXPANDED", "STATE_NOT_ALLOWED"),
    )
    _assert_hook_obs(r_blk, ev_type="observation_recorded", paths=pb)


@pytest.mark.parametrize("failure", ("service", "audit", "binding"))
def test_real_pre_commit_observation_failures_never_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    repo = _repo_at(tmp_path, monkeypatch, route="REVIEW", begin=True)
    paths = _add_oos(repo)
    if failure == "service":
        monkeypatch.setattr(
            pre_commit,
            "apply_observation",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                ContractError("s", code="OBSERVATION_SERVICE_FAILED")
            ),
        )
    elif failure == "audit":
        from aiflow import observation_service

        monkeypatch.setattr(
            observation_service,
            "record_task_event",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                ContractError("a", code="OBSERVATION_AUDIT_FAILED")
            ),
        )
    else:
        commit_all(repo, "stale hook binding")
    assert pre_commit.main(["--task", "TASK-0001"]) == 1 and not _cmd_events(repo)
    assert all((repo / p).is_file() for p in paths)


@pytest.mark.parametrize(("action", "target"), DENIED_ACTIONS)
def test_pre_command_refuses_every_denied_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, target: str
) -> None:
    repo = _repo_at(tmp_path, monkeypatch, route="REVIEW", begin=True)
    assert pre_command.main(["--task", "TASK-0001", "--action", action, "--target", target]) == 2
    rec = load_task_record(repo, "TASK-0001")
    _assert_refusal(repo, action=action, target=target)
    assert rec.task["current_state"] == "IMPLEMENTING"


@pytest.mark.parametrize("expires_at", ("2099-01-01T00:00:00Z", "2000-01-01T00:00:00Z"))
def test_generic_action_approval_never_authorizes_high_risk_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expires_at: str
) -> None:
    repo = _repo_at(tmp_path, monkeypatch, route="REVIEW", begin=True)
    _record_generic_action(
        repo, tmp_path, action="push", target="origin/main", expires_at=expires_at
    )
    ap_path = repo / ".ai/tasks/TASK-0001/approvals.json"
    bef = ap_path.read_bytes()
    assert (
        pre_command.main(["--task", "TASK-0001", "--action", "push", "--target", "origin/main"])
        == 2
    )
    _assert_refusal(repo, action="push", target="origin/main")
    assert ap_path.read_bytes() == bef


@pytest.mark.parametrize("route", ("AUTO", "ASK", "REVIEW", "BLOCK"))
def test_pre_command_always_refuses_across_routes_and_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    repo = _repo_at(
        tmp_path, monkeypatch, route=route, begin=(route != "BLOCK"), block=(route == "BLOCK")
    )
    bef = load_task_record(repo, "TASK-0001")
    args = ["--task", "TASK-0001", "--action", "push", "--target", "origin/main"]
    assert pre_command.main(args) == 2 and pre_command.main(args) == 2
    assert load_task_record(repo, "TASK-0001").task["current_state"] == bef.task["current_state"]
    assert (
        _assert_refusal(repo, action="push", target="origin/main")["payload"]["decision"][
            "disposition"
        ]
        == "refuse"
    )


def test_pre_command_unknown_distinct_failures_and_never_executes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r_unk = _repo_at(tmp_path / "unk", monkeypatch, route="REVIEW", begin=True)
    _record_generic_action(
        r_unk, tmp_path, action="notify", target="opaque", expires_at="2099-01-01T00:00:00Z"
    )
    bef = snap_files(r_unk / ".ai/tasks/TASK-0001")
    assert (
        pre_command.main(["--task", "TASK-0001", "--action", " Notify ", "--target", "opaque"]) == 2
    )
    assert snap_files(r_unk / ".ai/tasks/TASK-0001") == bef

    r_dist = _repo_at(tmp_path / "dist", monkeypatch, route="REVIEW", begin=True)
    assert (
        pre_command.main(["--task", "TASK-0001", "--action", "push", "--target", "origin/main"])
        == 2
    )
    assert (
        pre_command.main(["--task", "TASK-0001", "--action", "push", "--target", "origin/rel"]) == 2
    )
    assert len({e["payload"]["observation_sha256"] for e in _cmd_events(r_dist)}) == 2

    for fail in ("service", "audit", "stale_head", "binding"):
        rf = _repo_at(tmp_path / fail, monkeypatch, route="REVIEW", begin=True)
        if fail == "service":
            monkeypatch.setattr(
                pre_command,
                "apply_observation",
                lambda *_a, **_kw: (_ for _ in ()).throw(
                    ContractError("s", code="OBSERVATION_SERVICE_FAILED")
                ),
            )
        elif fail == "audit":
            from aiflow import observation_service

            monkeypatch.setattr(
                observation_service,
                "record_task_event",
                lambda *_a, **_kw: (_ for _ in ()).throw(
                    ContractError("a", code="OBSERVATION_AUDIT_FAILED")
                ),
            )
        elif fail == "stale_head":
            commit_all(rf, "stale")
        else:
            t = load_task_record(rf, "TASK-0001").task
            t["subject_commit"] = "f" * 40
            atomic_write_yaml(rf / ".ai/tasks/TASK-0001/task.yaml", t)
        assert (
            pre_command.main(["--task", "TASK-0001", "--action", "push", "--target", "origin/main"])
            == 1
        )
        assert not _cmd_events(rf)
        monkeypatch.undo()

    monkeypatch.setattr(
        pre_command, "apply_observation", lambda *_a, **_kw: pytest.fail("invalid target")
    )
    assert (
        pre_command.main(["--task", "TASK-0001", "--action", "push", "--target", "$(whoami)"]) == 1
    )

    obs = parse_observation(
        {
            "schema_version": "1.0",
            "task_id": "TASK-0018",
            "base_commit": "a" * 40,
            "subject_commit": "b" * 40,
            "policy_sha256": "c" * 64,
            "source": "cli",
            "kind": "scope_out_of_bounds",
            "summary": {"paths": ["src/outside_scope.py"]},
        }
    )
    task = {
        "task_id": "TASK-0018",
        "base_commit": "a" * 40,
        "subject_commit": "b" * 40,
        "current_state": "IMPLEMENTING",
    }
    monkeypatch.setattr(
        "aiflow.observation_service._current_facts",
        lambda *_a: (task, {}, DecisionRoute.ASK, VerificationLevel.V1),
    )
    monkeypatch.setattr(
        "aiflow.observation_service.load_task_record", lambda *_a: TaskRecord(task, ())
    )
    monkeypatch.setattr(
        "aiflow.observation_service.record_task_event",
        lambda *_a, **_kw: TransitionResult(task, {"event_type": "observation_recorded"}),
    )
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        "aiflow.observation_service.escalate_task",
        lambda *_a, **kw: (
            calls.append(dict(kw)) or TransitionResult(task, {"event_type": "task_escalated"})
        ),
    )
    res = apply_observation(Path("."), "TASK-0018", obs, actor="verifier")
    assert (
        res.decision.execution_allowed is False
        and calls[0]["target_route"] == "REVIEW"
        and "outside_scope" not in str(calls[0])
    )
