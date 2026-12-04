"""Regression tests for bounded standing delivery authorization."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from test_governance_paths import _auto_unit
from test_verify_command import _plan

from aiflow import task_service, verification_service
from aiflow.cli import main
from aiflow.contracts import schema_directory_context
from aiflow.errors import PolicyError
from aiflow.policy import evaluate_action_permission, load_policy_bundle
from aiflow.storage import atomic_write_yaml, read_task_json, read_task_yaml, resolve_task_path
from aiflow.task_service import load_task_record, transition_task_record
from tests._support import seed_tree_sha256
from tests.e2e.scenario_support import ROOT, create_test_repo

ACTIONS = {"push", "merge", "deploy", "delete", "secret_export", "paid_external_call"}
OTHER_ACTIONS = ACTIONS - {"push", "merge"}
_SEED_DIR: Path | None = None
_SEEDS: dict[str, tuple[Path, str]] = {}


@pytest.fixture(scope="module", autouse=True)
def _standing_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _SEED_DIR
    _SEED_DIR = tmp_path_factory.mktemp("standing-delivery-seeds")
    _SEEDS.clear()
    try:
        yield
        for s, (sp, exp) in _SEEDS.items():
            assert seed_tree_sha256(sp) == exp, f"Seed {s!r} mutated"
    finally:
        _SEEDS.clear()
        _SEED_DIR = None


def _seed(state: str) -> Path:
    if state not in _SEEDS:
        assert _SEED_DIR is not None
        repo = _SEED_DIR / state / "repository"
        create_test_repo(repo)
        if state == "started":
            with pytest.MonkeyPatch.context() as mp:
                assert _start(mp, repo) == 0
        _SEEDS[state] = (repo, seed_tree_sha256(repo))
    return _SEEDS[state][0]


def _clone(path: Path) -> Path:
    return Path(shutil.copytree(_seed("base"), path, copy_function=shutil.copyfile))


def _perms(repo: Path) -> tuple[Path, dict[str, object]]:
    p = repo / ".ai/policy/permissions.yaml"
    val = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert isinstance(val, dict)
    return p, val


def _dump(p: Path, val: dict[str, object]) -> None:
    p.write_text(yaml.safe_dump(val, sort_keys=False), encoding="utf-8")


def _set_app(val: dict[str, object], action: str, app: str) -> None:
    next(r for r in val["rules"] if r["action"] == action)["required_approval"] = app  # type: ignore[attr-defined]


def _start(mp: pytest.MonkeyPatch, repo: Path, *extra: str) -> int:
    mp.chdir(repo)
    return main(["start", "--objective", "bounded", "--allow", "src/**", *extra])


def test_active_policy_and_schema_standing_rules(tmp_path: Path) -> None:
    with schema_directory_context(ROOT / ".ai/schemas"):
        pol = load_policy_bundle(ROOT)
    for act in ACTIONS:
        dec = evaluate_action_permission(pol, act)
        exp = "standing_or_action" if act in {"push", "merge"} else "action"
        assert not dec.allowed_automatically and dec.required_approval == exp

    for act in ("push", "merge"):
        ok_r, bad_r = _clone(tmp_path / f"ok_{act}"), _clone(tmp_path / f"bad_{act}")
        p, perms = _perms(ok_r)
        _set_app(perms, act, "standing_or_action")
        _dump(p, perms)
        with schema_directory_context(ok_r / ".ai/schemas"):
            assert (
                evaluate_action_permission(load_policy_bundle(ok_r), act).required_approval
                == "standing_or_action"
            )
        pb, perms_b = _perms(bad_r)
        _set_app(perms_b, act, "standing_or_action")
        next(r for r in perms_b["rules"] if r["action"] == act)["effect"] = "allow_automatic"  # type: ignore[attr-defined]
        _dump(pb, perms_b)
        with schema_directory_context(bad_r / ".ai/schemas"), pytest.raises(PolicyError) as err:
            load_policy_bundle(bad_r)
        assert err.value.code == "POLICY_SCHEMA_INVALID"

    r3 = _clone(tmp_path / "rej_deploy")
    p3, perms3 = _perms(r3)
    _set_app(perms3, "deploy", "standing_or_action")
    _dump(p3, perms3)
    with schema_directory_context(r3 / ".ai/schemas"), pytest.raises(PolicyError) as err2:
        load_policy_bundle(r3)
    assert err2.value.code == "POLICY_SCHEMA_INVALID"


def test_legacy_v25_standing_omission_and_explicit_forbids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _clone(tmp_path / "v25")
    p, perms = _perms(repo)
    for a in ("push", "merge"):
        _set_app(perms, a, "action")
    perms["policy_version"] = "2.5.0"
    for name in ("hard-rules.yaml", "routing.yaml", "verification-levels.yaml"):
        dp = p.parent / name
        doc = yaml.safe_load(dp.read_text(encoding="utf-8"))
        doc["policy_version"] = "2.5.0"
        _dump(dp, doc)
    _dump(p, perms)
    with schema_directory_context(repo / ".ai/schemas"):
        assert (
            evaluate_action_permission(load_policy_bundle(repo), "push").required_approval
            == "action"
        )
    assert _start(monkeypatch, repo) == 0
    task = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(task, dict) and set(task["forbidden_actions"]) == ACTIONS

    for explicit in ([], ["push"], ["push", "merge"]):
        re = _clone(tmp_path / f"ex_{len(explicit)}")
        assert _start(monkeypatch, re, *[i for a in explicit for i in ("--forbid-action", a)]) == 0
        t = read_task_yaml(re, "TASK-0001", "task.yaml", contract_name="task")
        assert isinstance(t, dict) and set(t["forbidden_actions"]) == OTHER_ACTIONS | set(explicit)

    rs = _clone(tmp_path / "st_push")
    ps, pss = _perms(rs)
    for a in ("push", "merge"):
        _set_app(pss, a, "standing_or_action" if a == "push" else "action")
    _dump(ps, pss)
    assert _start(monkeypatch, rs) == 0
    ts = read_task_yaml(rs, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(ts, dict) and set(ts["forbidden_actions"]) == ACTIONS - {"push"}


@pytest.mark.parametrize(
    "corruption", ["duplicate_rule", "unknown_approval", "dup_yaml", "malformed", "schema_bad"]
)
def test_invalid_policy_and_schema_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    corruption: str,
) -> None:
    repo = _clone(tmp_path / "repo")
    p, perms = _perms(repo)
    text = p.read_text(encoding="utf-8")
    if corruption == "duplicate_rule":
        perms["rules"].append(dict(perms["rules"][0]))  # type: ignore[attr-defined]
        _dump(p, perms)
    elif corruption == "unknown_approval":
        _set_app(perms, "push", "invalid")
        _dump(p, perms)
    elif corruption == "dup_yaml":
        blk = "\n" + yaml.safe_dump(
            {"forbidden_automatic_actions": perms["forbidden_automatic_actions"]}, sort_keys=False
        )
        p.write_text(text + blk, encoding="utf-8")
    elif corruption == "malformed":
        p.write_text(text + "\n? [unhashable, key]\n: value\n", encoding="utf-8")
    else:
        (repo / ".ai/schemas/policy.schema.json").write_text(
            json.dumps({"not": {}}), encoding="utf-8"
        )
        monkeypatch.chdir(ROOT)
        with pytest.raises(PolicyError):
            task_service.start_task(
                repo, objective="bounded", allowed_scope=["src/**"], forbidden_actions=[]
            )
        assert not (repo / ".ai/tasks/TASK-0001").exists()
        return
    assert _start(monkeypatch, repo) == 1 and "Traceback" not in capsys.readouterr().err

    if corruption == "malformed":
        with schema_directory_context(repo / ".ai/schemas"), pytest.raises(PolicyError) as err:
            load_policy_bundle(repo)
        assert err.value.code == "POLICY_READ_FAILED"


def _classified_auto(tmp_path: Path, mp: pytest.MonkeyPatch, action: str, explicit: bool) -> Path:
    key = f"cls:{action}:{explicit}"
    if key not in _SEEDS:
        assert _SEED_DIR is not None
        seed = _SEED_DIR / f"s_{len(_SEEDS)}" / "repository"
        shutil.copytree(_seed("started"), seed, copy_function=shutil.copyfile)
        with pytest.MonkeyPatch.context() as ctx_mp:
            ctx_mp.chdir(seed)
            tp = resolve_task_path(seed, "TASK-0001", "task.yaml")
            task = read_task_yaml(seed, "TASK-0001", "task.yaml", contract_name="task")
            assert isinstance(task, dict)
            task["forbidden_actions"] = sorted(OTHER_ACTIONS | ({action} if explicit else set()))
            unit = _auto_unit("TASK-0001")
            unit["planned_actions"] = [action]
            task["decision_units"] = [unit]
            atomic_write_yaml(tp, task)
            assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
            assert (
                read_task_json(seed, "TASK-0001", "classification.json")["effective_route"]
                == "AUTO"
            )
            assert main(["freeze", "TASK-0001", "--actor", "specifier"]) == 0
        _SEEDS[key] = (seed, seed_tree_sha256(seed))
    repo = tmp_path / "repository"
    shutil.copytree(_SEEDS[key][0], repo, copy_function=shutil.copyfile)
    mp.chdir(repo)
    return repo


@pytest.mark.parametrize(
    ("action", "explicit"), [("push", False), ("merge", True), ("publish", True)]
)
def test_auto_begin_and_gate_reject_forbidden_declared_actions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    explicit: bool,
) -> None:
    repo = _classified_auto(tmp_path / "begin", monkeypatch, action, explicit)
    capsys.readouterr()
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 1
    assert "AUTO_FORBIDDEN_ACTION" in capsys.readouterr().err
    assert load_task_record(repo, "TASK-0001").task["current_state"] == "READY_TO_IMPLEMENT"

    rg = _classified_auto(tmp_path / "gate", monkeypatch, action, explicit)
    transition_task_record(
        rg,
        "TASK-0001",
        target_state="IMPLEMENTING",
        event_type="implementation_started",
        actor="fixture",
        payload={},
        satisfied_preconditions={"readiness_satisfied"},
    )
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    capsys.readouterr()
    assert main(["gate", "TASK-0001", "--format", "json"]) == 2
    assert "GATE_SCOPE_CHANGED" in json.loads(capsys.readouterr().out)["reason_codes"]


def test_auto_gate_allows_unforbidden_edit_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _classified_auto(tmp_path, monkeypatch, "edit", False)
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    capsys.readouterr()
    assert main(["gate", "TASK-0001", "--format", "json"]) == 0
    dec = json.loads(capsys.readouterr().out)
    assert dec["passed"] is True and dec["reason_codes"] == []
