from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiflow.cli import main as cli_main
from aiflow.observation import parse_observation
from aiflow.observation_decision import DecisionRoute, VerificationLevel, decide_observation
from aiflow.policy import load_policy_bundle
from aiflow.task_service import load_task_record
from tests.e2e.scenario_support import (
    TASK_ID,
    commit_git,
    create_test_repo,
    make_ready_task,
    snap_tree,
    start_task_cli,
)
from tools.hooks import pre_command, pre_commit

SOURCES = ("hook_pre_commit", "hook_pre_command", "cli", "ci")
SUMMARIES: dict[str, dict[str, object]] = {
    "scope_out_of_bounds": {"paths": ["outside/file.py"]},
    "policy_changed": {"paths": [".ai/policy/routing.yaml"]},
    "controlled_file_changed": {"paths": [".github/workflows/gate.yml"]},
    "high_risk_command": {"action": "push", "target_ref": "origin/main"},
    "evidence_missing": {"artifact": "evidence", "reason_code": "stale"},
}


def _sem(d: dict[str, object]) -> tuple[object, ...]:
    return (
        d["schema_version"],
        d["disposition"],
        d["reason_code"],
        d["current_route"],
        d["current_verification_level"],
        d["execution_allowed"],
        tuple(d["required_conditions"]),
        d.get("target_route"),
    )


def _ready(path: Path, mp: pytest.MonkeyPatch, route: str = "REVIEW") -> Path:
    repo = create_test_repo(path)
    start_task_cli(repo, mp)
    make_ready_task(repo, route=route, valid_approval=route == "REVIEW")
    if route != "BLOCK":
        assert cli_main(["begin", TASK_ID, "--actor", "implementer"]) == 0
    return repo


def _payload(repo: Path, source: str, kind: str, summary: dict[str, object]) -> dict[str, object]:
    task = load_task_record(repo, TASK_ID).task
    return {
        "schema_version": "1.0",
        "task_id": TASK_ID,
        "base_commit": task["base_commit"],
        "subject_commit": task["subject_commit"],
        "policy_sha256": load_policy_bundle(repo).sha256,
        "source": source,
        "kind": kind,
        "summary": summary,
    }


def _observe(
    repo: Path,
    mp: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    payload: dict[str, object],
    name: str,
) -> dict[str, object]:
    mp.chdir(repo)
    p = repo / name
    p.write_text(json.dumps(payload), encoding="utf-8")
    argv = ["observe", TASK_ID, "--input", str(p), "--mode", mode] + (
        ["--actor", "cli-observer"] if mode == "apply" else []
    )
    assert cli_main(argv) == 2
    cap = capsys.readouterr()
    res = json.loads(cap.out)
    assert cap.err == "" and res["mode"] == mode and res["decision"]["execution_allowed"] is False
    return res


def _latest_decision(repo: Path) -> dict[str, object]:
    evs = [
        e
        for e in load_task_record(repo, TASK_ID).events
        if e["event_type"] in {"observation_recorded", "observation_refused"}
    ]
    assert len(evs) == 1
    return evs[0]["payload"]["decision"]


@pytest.mark.parametrize("kind", sorted(SUMMARIES))
def test_all_sources_have_source_sensitive_identity_but_identical_semantics(kind: str) -> None:
    for route in DecisionRoute:
        for level in VerificationLevel:
            decs = [
                {
                    "schema_version": d.schema_version,
                    "observation_sha256": d.observation_sha256,
                    "disposition": d.disposition.value,
                    "reason_code": d.reason_code.value,
                    "current_route": d.current_route.value,
                    "current_verification_level": d.current_verification_level.value,
                    "execution_allowed": d.execution_allowed,
                    "required_conditions": [i.value for i in d.required_conditions],
                    **(
                        {"target_route": d.target_route.value} if d.target_route is not None else {}
                    ),
                }
                for src in SOURCES
                for d in (
                    decide_observation(
                        parse_observation(
                            {
                                "schema_version": "1.0",
                                "task_id": TASK_ID,
                                "base_commit": "a" * 40,
                                "subject_commit": "b" * 40,
                                "policy_sha256": "c" * 64,
                                "source": src,
                                "kind": kind,
                                "summary": SUMMARIES[kind],
                            }
                        ),
                        route,
                        level,
                    ),
                )
            ]
            assert len({_sem(i) for i in decs}) == 1 and len(
                {i["observation_sha256"] for i in decs}
            ) == len(SOURCES)
            assert all(i["execution_allowed"] is False for i in decs)


def _assert_parity(
    adapter: Path,
    hook_dec: dict[str, object],
    mp: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    summary: dict[str, object],
    prefix: str,
) -> tuple[dict[str, object], dict[str, object]]:
    td = adapter / ".ai/tasks" / TASK_ID
    before = snap_tree(td)
    dry = _observe(
        adapter,
        mp,
        capsys,
        "dry-run",
        _payload(adapter, "cli", kind, summary),
        f"{prefix}-dry.json",
    )
    ci = _observe(
        adapter, mp, capsys, "ci", _payload(adapter, "ci", kind, summary), f"{prefix}-ci.json"
    )
    assert snap_tree(td) == before
    app = _observe(
        adapter, mp, capsys, "apply", _payload(adapter, "cli", kind, summary), f"{prefix}-app.json"
    )
    decs = [hook_dec, dry["decision"], ci["decision"], app["decision"]]
    assert len({_sem(i) for i in decs}) == 1 and len({i["observation_sha256"] for i in decs}) == 3
    return app, dry


def test_pre_commit_cli_ci_scope_parity_and_in_scope_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hook = _ready(tmp_path / "hook", monkeypatch)
    capsys.readouterr()
    out = hook / "outside/file.py"
    out.parent.mkdir(parents=True)
    out.write_text("outside\n", encoding="utf-8")
    monkeypatch.chdir(hook)
    assert pre_commit.main(["--task", TASK_ID]) == 2 and capsys.readouterr().err.startswith(
        "pre-commit denied:"
    )

    adapter = _ready(tmp_path / "adapter", monkeypatch)
    capsys.readouterr()
    summary = {"paths": ["outside/file.py"]}
    app, _ = _assert_parity(
        adapter,
        _latest_decision(hook),
        monkeypatch,
        capsys,
        "scope_out_of_bounds",
        summary,
        "scope",
    )
    rep = _observe(
        adapter,
        monkeypatch,
        capsys,
        "apply",
        _payload(adapter, "cli", "scope_out_of_bounds", summary),
        "scope-app.json",
    )
    assert (
        app["audit_event"] == rep["audit_event"]
        and app["escalation_event"] is rep["escalation_event"] is None
    )
    assert (
        len(
            [
                e
                for e in load_task_record(adapter, TASK_ID).events
                if e["event_type"] == "observation_refused"
            ]
        )
        == 1
    )

    ok = _ready(tmp_path / "ok", monkeypatch)
    capsys.readouterr()
    src = ok / "src/inside.py"
    src.parent.mkdir()
    src.write_text("inside\n", encoding="utf-8")
    monkeypatch.chdir(ok)
    assert pre_commit.main(["--task", TASK_ID]) == 0
    cap_ok = capsys.readouterr()
    assert cap_ok.out == "pre-commit allowed\n" and cap_ok.err == ""
    assert not any(
        e["event_type"] in {"observation_recorded", "observation_refused"}
        for e in load_task_record(ok, TASK_ID).events
    )


@pytest.mark.parametrize("action", ("push", "deploy"))
def test_pre_command_cli_ci_high_risk_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], action: str
) -> None:
    hook = _ready(tmp_path / f"hook-{action}", monkeypatch)
    capsys.readouterr()
    monkeypatch.chdir(hook)
    assert pre_command.main(
        ["--action", action, "--target", "origin/main", "--task", TASK_ID]
    ) == 2 and capsys.readouterr().err.startswith("pre-command denied:")
    adapter = _ready(tmp_path / f"adapter-{action}", monkeypatch)
    capsys.readouterr()
    app, dry = _assert_parity(
        adapter,
        _latest_decision(hook),
        monkeypatch,
        capsys,
        "high_risk_command",
        {"action": action, "target_ref": "origin/main"},
        action,
    )
    assert app["decision"]["disposition"] == dry["decision"]["disposition"] == "refuse"
    assert (
        app["decision"]["reason_code"]
        == dry["decision"]["reason_code"]
        == "action_approval_required"
    )


@pytest.mark.parametrize(("mode", "source"), [("dry-run", "cli"), ("ci", "ci")])
def test_read_only_mode_binding_drift_fails_without_echo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    source: str,
) -> None:
    repo = _ready(tmp_path / mode, monkeypatch)
    capsys.readouterr()
    payload = _payload(repo, source, "scope_out_of_bounds", {"paths": ["outside/SECRET_VALUE.py"]})
    td = repo / ".ai/tasks" / TASK_ID
    before = snap_tree(td)
    (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    commit_git(repo, "advance head")
    monkeypatch.chdir(repo)
    p = repo / f"{mode}.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    assert cli_main(["observe", TASK_ID, "--input", str(p), "--mode", mode]) == 1
    cap = capsys.readouterr()
    assert cap.out == "" and "SECRET_VALUE" not in cap.err and snap_tree(td) == before


@pytest.mark.parametrize(("route", "expected_disp"), [("REVIEW", "refuse"), ("BLOCK", "record")])
def test_not_started_evidence_missing_route_parity_and_unsynced_head_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    route: str,
    expected_disp: str,
) -> None:
    repo = _ready(tmp_path / f"not-started-{route}", monkeypatch, route=route)
    capsys.readouterr()
    summary: dict[str, object] = {"artifact": "evidence", "reason_code": "not_started"}
    td = repo / ".ai/tasks" / TASK_ID
    before = snap_tree(td)
    dry = _observe(
        repo,
        monkeypatch,
        capsys,
        "dry-run",
        _payload(repo, "cli", "evidence_missing", summary),
        "ns-dry.json",
    )
    ci = _observe(
        repo,
        monkeypatch,
        capsys,
        "ci",
        _payload(repo, "ci", "evidence_missing", summary),
        "ns-ci.json",
    )
    assert snap_tree(td) == before
    app = _observe(
        repo,
        monkeypatch,
        capsys,
        "apply",
        _payload(repo, "cli", "evidence_missing", summary),
        "ns-app.json",
    )
    for res in (dry, ci, app):
        dec = res["decision"]
        assert isinstance(dec, dict)
        assert (
            dec["disposition"] == expected_disp
            and dec["reason_code"] == "evidence_current_and_passed_required"
            and dec["execution_allowed"] is False
        )
    assert len({_sem(r["decision"]) for r in (dry, ci, app)}) == 1  # type: ignore[arg-type]

    # Unsynced HEAD rejects before the decision matrix with exit 1 and zero writes.
    before_unsynced = snap_tree(td)
    (repo / "tracked.txt").write_text("unsynced edit\n", encoding="utf-8")
    commit_git(repo, "unsynced commit")
    monkeypatch.chdir(repo)
    for mode, src in (("dry-run", "cli"), ("ci", "ci")):
        p = repo / f"ns-unsynced-{mode}.json"
        p.write_text(json.dumps(_payload(repo, src, "evidence_missing", summary)), encoding="utf-8")
        assert cli_main(["observe", TASK_ID, "--input", str(p), "--mode", mode]) == 1
        cap = capsys.readouterr()
        assert cap.out == "" and snap_tree(td) == before_unsynced


@pytest.mark.parametrize(("mode", "source"), [("dry-run", "cli"), ("ci", "ci")])
def test_read_only_observe_rejects_pending_recovery_without_mutating_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    source: str,
) -> None:
    import yaml

    from aiflow.errors import StateTransitionError
    from aiflow.observation_adapter import parse_observation_mode, run_observation_file
    from aiflow.state import create_transition_event

    repo = _ready(tmp_path / f"pending-{mode}", monkeypatch)
    capsys.readouterr()
    td = repo / ".ai/tasks" / TASK_ID
    payload = _payload(
        repo, source, "evidence_missing", {"artifact": "evidence", "reason_code": "not_started"}
    )
    # Build a genuinely recoverable interrupted transition (events -> VERIFYING, task.yaml ->
    # IMPLEMENTING, task.yaml.next -> VERIFYING) that load_task_record would recover/mutate.
    rec = load_task_record(repo, TASK_ID)
    tr_ev = create_transition_event(
        rec.task,
        target_state="VERIFYING",
        event_type="verification_started",
        actor="verifier",
        payload={},
        sequence=len(rec.events) + 1,
        satisfied_preconditions={"implementation_complete"},
    )
    staged_task = {**rec.task, "current_state": "VERIFYING", "updated_at": tr_ev["occurred_at"]}
    (td / "events.jsonl").write_text(
        "".join(json.dumps(e, sort_keys=True) + "\n" for e in (*rec.events, tr_ev)),
        encoding="utf-8",
    )
    (td / "task.yaml.next").write_text(
        yaml.safe_dump(staged_task, sort_keys=True), encoding="utf-8"
    )
    before = snap_tree(td)
    monkeypatch.chdir(repo)
    p = repo / f"pending-{mode}.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(StateTransitionError) as exc_info:
        run_observation_file(repo, TASK_ID, p, mode=parse_observation_mode(mode))
    assert exc_info.value.code == "STATE_MATERIALIZATION_MISMATCH" and snap_tree(td) == before
    assert cli_main(["observe", TASK_ID, "--input", str(p), "--mode", mode]) == 1
    cap = capsys.readouterr()
    assert cap.out == "" and "Replay mismatch" in cap.err and snap_tree(td) == before
    # Confirm the recovering loader really would mutate the same pending fixture.
    recovered = load_task_record(repo, TASK_ID)
    assert recovered.task["current_state"] == "VERIFYING" and snap_tree(td) != before
