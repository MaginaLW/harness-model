from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from test_begin_close_commands import commit_all, create_repository, make_ready, start

from aiflow.cli import main as cli_main
from aiflow.observation import parse_observation
from aiflow.observation_decision import DecisionRoute, VerificationLevel, decide_observation
from aiflow.policy import load_policy_bundle
from aiflow.task_service import load_task_record
from tools.hooks import pre_command, pre_commit

TASK_ID = "TASK-0001"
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


def _digest(d: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(i for i in d.rglob("*") if i.is_file()):
        h.update(p.relative_to(d).as_posix().encode("utf-8") + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def _ready(path: Path, mp: pytest.MonkeyPatch, route: str = "REVIEW") -> Path:
    repo = create_repository(path)
    start(repo, mp)
    make_ready(repo, route=route, valid_approval=route == "REVIEW")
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
    assert cap.err == ""
    res = json.loads(cap.out)
    assert res["mode"] == mode and res["decision"]["execution_allowed"] is False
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
@pytest.mark.parametrize("route", list(DecisionRoute))
@pytest.mark.parametrize("level", list(VerificationLevel))
def test_all_sources_have_source_sensitive_identity_but_identical_semantics(
    kind: str, route: DecisionRoute, level: VerificationLevel
) -> None:
    decs = []
    for src in SOURCES:
        d = decide_observation(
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
        )
        decs.append(
            {
                "schema_version": d.schema_version,
                "observation_sha256": d.observation_sha256,
                "disposition": d.disposition.value,
                "reason_code": d.reason_code.value,
                "current_route": d.current_route.value,
                "current_verification_level": d.current_verification_level.value,
                "execution_allowed": d.execution_allowed,
                "required_conditions": [i.value for i in d.required_conditions],
                **({"target_route": d.target_route.value} if d.target_route is not None else {}),
            }
        )
    assert len({_sem(i) for i in decs}) == 1 and len(
        {i["observation_sha256"] for i in decs}
    ) == len(SOURCES)
    assert all(i["execution_allowed"] is False for i in decs)
    for i in decs:
        if (t := i.get("target_route")) is not None:
            assert list(DecisionRoute).index(DecisionRoute(t)) >= list(DecisionRoute).index(route)


def _assert_parity(
    adapter: Path,
    hook_dec: dict[str, object],
    mp: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    summary: dict[str, object],
    prefix: str,
) -> tuple[dict[str, object], dict[str, object]]:
    td = adapter / ".ai" / "tasks" / TASK_ID
    before = _digest(td)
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
    assert _digest(td) == before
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
    out = hook / "outside" / "file.py"
    out.parent.mkdir(parents=True)
    out.write_text("outside\n", encoding="utf-8")
    monkeypatch.chdir(hook)
    assert pre_commit.main(["--task", TASK_ID]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err.startswith("pre-commit denied:")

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
        and app["escalation_event"] == rep["escalation_event"] is None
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
    src = ok / "src" / "inside.py"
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


@pytest.mark.parametrize(
    "action", ("push", "merge", "deploy", "delete", "secret_export", "paid_external_call")
)
def test_pre_command_cli_ci_high_risk_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], action: str
) -> None:
    hook = _ready(tmp_path / f"hook-{action}", monkeypatch)
    capsys.readouterr()
    monkeypatch.chdir(hook)
    assert pre_command.main(["--action", action, "--target", "origin/main", "--task", TASK_ID]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err.startswith("pre-command denied:")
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


@pytest.mark.parametrize("mode,source", [("dry-run", "cli"), ("ci", "ci")])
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
    td = repo / ".ai" / "tasks" / TASK_ID
    before = _digest(td)
    (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    commit_all(repo, "advance head")
    monkeypatch.chdir(repo)
    p = repo / f"{mode}.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    assert cli_main(["observe", TASK_ID, "--input", str(p), "--mode", mode]) == 1
    cap = capsys.readouterr()
    assert cap.out == "" and "SECRET_VALUE" not in cap.err and _digest(td) == before
