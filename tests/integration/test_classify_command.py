"""End-to-end coverage for durable ``aiflow classify`` decisions."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_begin_close_commands import commit_all, create_repository, run_git, start

from aiflow import classification_service
from aiflow.classification_service import _change_reason, _is_downgrade, _stable_input
from aiflow.cli import main
from aiflow.decision_units import parse_decision_units
from aiflow.errors import StorageError
from aiflow.policy import load_policy_bundle
from aiflow.storage import atomic_write_yaml, read_task_json, read_task_yaml, resolve_task_path
from aiflow.task_service import load_task_record, record_task_event
from tests._support import seed_tree_sha256
from tests.e2e.scenario_support import base_unit, cli_ok, snap_files

_SEED_DIR: Path | None = None
_SEEDS: dict[str, tuple[Path, str]] = {}
TID = "TASK-0001"


def _unit(task_id: str, **changes: object) -> dict[str, object]:
    return base_unit(task_id, **changes)


def _clf() -> int:
    return main(["classify", TID, "--actor", "classifier"])


def _cls(repo: Path) -> dict[str, Any]:
    out = read_task_json(repo, TID, "classification.json", contract_name="classification")
    assert isinstance(out, dict)
    return out


def _cur(repo: Path) -> str:
    return str(load_task_record(repo, TID).task["current_state"])


@pytest.fixture(scope="module", autouse=True)
def _classify_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _SEED_DIR
    _SEED_DIR = tmp_path_factory.mktemp("classify-cmd-seeds")
    _SEEDS.clear()
    try:
        yield
        for k, (sp, exp) in _SEEDS.items():
            assert seed_tree_sha256(sp) == exp, f"Seed {k!r} mutated"
    finally:
        _SEEDS.clear()
        _SEED_DIR = None


def _get_seed(key: str) -> Path:
    if key not in _SEEDS:
        assert _SEED_DIR is not None
        sr = _SEED_DIR / key / "repository"
        create_repository(sr)
        with pytest.MonkeyPatch.context() as mp:
            start(sr, mp)
        if key == "prepared_default":
            _set_units(sr, [_unit(TID)])
        _SEEDS[key] = (sr, seed_tree_sha256(sr))
    return _SEEDS[key][0]


def _set_units(repo: Path, units: list[dict[str, object]]) -> None:
    tp = resolve_task_path(repo, TID, "task.yaml")
    t = read_task_yaml(repo, TID, "task.yaml", contract_name="task")
    assert isinstance(t, dict)
    t["decision_units"] = units
    atomic_write_yaml(tp, t)


def _started(tmp_path: Path, mp: pytest.MonkeyPatch, **ch: object) -> Path:
    repo = tmp_path / "repository"
    shutil.copytree(
        _get_seed("started" if ch else "prepared_default"), repo, copy_function=shutil.copyfile
    )
    mp.chdir(repo)
    if ch:
        _set_units(repo, [_unit(TID, **ch)])
    return repo


def _ready_reclass(repo: Path, *, changes: dict[str, object], route: str) -> None:
    cli_ok(f"classify {TID} --actor classifier")
    cli_ok(
        f"escalate {TID} --to {route} --reason-code spec_changed --impact c --next-step R --actor c"
    )
    _set_units(repo, [_unit(TID, **changes)])
    resolve_task_path(repo, TID, "resolution.md").write_text("facts\n", encoding="utf-8")
    cli_ok(
        f"resolve {TID} --condition spec_changed --evidence-ref resolution.md"
        " --reason r --actor rev"
    )


def _snap(repo: Path, *names: str) -> dict[Path, bytes]:
    return {
        resolve_task_path(repo, TID, n): resolve_task_path(repo, TID, n).read_bytes() for n in names
    }


@pytest.mark.parametrize(
    ("ch", "state", "route", "ev_type"),
    [
        ({}, "READY_TO_IMPLEMENT", "AUTO", "implementation_ready"),
        ({"business_direction_count": 2}, "WAITING_FOR_ASK", "ASK", "ask_required"),
        (
            {"impact_categories": ["ci"]},
            "WAITING_FOR_SPEC_REVIEW",
            "REVIEW",
            "spec_review_required",
        ),
        (
            {"external_side_effects": ["credential_export"]},
            "BLOCKED",
            "BLOCK",
            "classification_blocked",
        ),
    ],
)
def test_classify_routes_all_four_outcomes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ch: dict[str, object],
    state: str,
    route: str,
    ev_type: str,
) -> None:
    repo = _started(tmp_path, monkeypatch, **ch)
    assert _clf() == 0
    rec, cls = load_task_record(repo, TID), _cls(repo)
    assert rec.task["current_state"] == state and cls["effective_route"] == route
    assert (
        cls["effective_verification_level"] == "V0"
        and cls["subject_commit"] == rec.task["subject_commit"]
    )
    assert [e["event_type"] for e in rec.events] == [
        "task_created",
        "classification_recorded",
        ev_type,
    ]
    assert (
        rec.events[-1]["payload"]["classification_input_sha256"]
        == cls["classification_input_sha256"]
    )
    cnt = len(rec.events)
    assert _clf() == 0 and len(load_task_record(repo, TID).events) == cnt


def test_classify_risk_input_guards_and_legacy_same_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _started(tmp_path / "miss", monkeypatch)
    tp = resolve_task_path(repo, TID, "task.yaml")
    base_t = read_task_yaml(repo, TID, "task.yaml", contract_name="task")
    assert isinstance(base_t, dict)
    for field, val in [
        ("impact_categories", None),
        ("controlled_actions", "deploy"),
        ("controlled_actions", ["unknown"]),
    ]:
        atomic_write_yaml(tp, {**base_t, "decision_units": [_unit(TID, **{field: val})]})
        bef = _snap(repo, "task.yaml", "events.jsonl", "approvals.json")
        assert _clf() == 1 and field in capsys.readouterr().err
        assert _snap(repo, "task.yaml", "events.jsonl", "approvals.json") == bef

    u = _unit(TID)
    u.pop("impact_categories")
    atomic_write_yaml(tp, {**base_t, "decision_units": [u]})
    assert _clf() == 1 and "Classification requires explicit risk inputs" in capsys.readouterr().err

    u1, u2 = _unit(TID), _unit(TID, decision_unit_id="DU-002")
    u1.pop("impact_categories")
    u2.pop("controlled_actions")
    atomic_write_yaml(tp, {**base_t, "decision_units": [u1, u2]})
    assert _clf() == 1
    err = capsys.readouterr().err
    assert "DU-001: impact_categories" in err and "DU-002: controlled_actions" in err

    r2 = _started(tmp_path / "leg", monkeypatch)
    assert _clf() == 0
    ul = _unit(TID)
    ul.pop("impact_categories")
    ul.pop("controlled_actions")
    _set_units(r2, [ul])
    t, cp, cls = (
        load_task_record(r2, TID).task,
        resolve_task_path(r2, TID, "classification.json"),
        _cls(r2),
    )
    cls["classification_input_sha256"] = _stable_input(t, parse_decision_units(t))
    cp.write_text(json.dumps(cls), encoding="utf-8")
    bef = _snap(r2, "task.yaml", "classification.json", "events.jsonl")
    assert _clf() == 0 and _snap(r2, "task.yaml", "classification.json", "events.jsonl") == bef


def _record_res(
    repo: Path, old: dict[str, object], *, reason: str, ref: str, **extra: object
) -> None:
    record_task_event(
        repo,
        TID,
        event_type="resolution_recorded",
        actor="reviewer",
        payload={
            "reason": reason,
            "evidence_refs": [ref],
            "previous_classification_input_sha256": old["classification_input_sha256"],
            "previous_policy_sha256": old["policy_sha256"],
            **extra,
        },
    )


def _setup_auth_reclass(repo: Path, *, adv: bool = False) -> dict[str, object]:
    cli_ok(f"classify {TID} --actor classifier")
    old = _cls(repo)
    if adv:
        (repo / "tracked.txt").write_text("advanced\n", encoding="utf-8")
        commit_all(repo, "advance")
        tp = resolve_task_path(repo, TID, "task.yaml")
        t = read_task_yaml(repo, TID, "task.yaml", contract_name="task")
        assert isinstance(t, dict)
        t["subject_commit"] = run_git(repo, "rev-parse", "HEAD")
        t["decision_units"] = [_unit(TID)]
        atomic_write_yaml(tp, t)
    else:
        _set_units(repo, [_unit(TID)])
    t = read_task_yaml(repo, TID, "task.yaml", contract_name="task")
    _record_res(
        repo,
        old,
        reason="removed transfer",
        ref="evidence-001",
        manual_authorization=True,
        authorized_by="reviewer",
        authorized_classification_input_sha256=_stable_input(t, parse_decision_units(t)),
        authorized_policy_sha256=load_policy_bundle(repo).sha256,
    )
    return old


@pytest.mark.parametrize("stale", ("policy", "controlled_actions", "head", "branch"))
def test_pending_classification_rechecks_identity_before_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stale: str
) -> None:
    repo = _started(tmp_path, monkeypatch, external_side_effects=["credential_export"])
    _setup_auth_reclass(repo)
    orig = classification_service._resume_classification

    def _boom(*_a: object, **_kw: object) -> object:
        raise StorageError("sim", code="STORAGE_WRITE_FAILED")

    monkeypatch.setattr(classification_service, "_resume_classification", _boom)
    assert _clf() == 1
    monkeypatch.setattr(classification_service, "_resume_classification", orig)
    assert resolve_task_path(repo, TID, "classification_pending.json").is_file()

    if stale == "policy":
        rt = repo / ".ai/policy/routing.yaml"
        rt.write_text(
            rt.read_text(encoding="utf-8").replace("user choice.", "a user choice."),
            encoding="utf-8",
        )
        exp = "Classification recovery identity changed"
    elif stale == "controlled_actions":
        u = _unit(TID)
        u.pop("controlled_actions")
        _set_units(repo, [u])
        exp = "Classification requires explicit risk inputs"
    elif stale == "head":
        (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
        commit_all(repo, "drift")
        exp = "Classification Git baseline does not match"
    else:
        run_git(repo, "checkout", "-b", "other-branch")
        exp = "Classification Git baseline does not match"

    keys = ("task.yaml", "events.jsonl", "classification.json", "classification_pending.json")
    bef = _snap(repo, *keys)
    assert _clf() == 1 and exp in capsys.readouterr().err and _snap(repo, *keys) == bef


@pytest.mark.parametrize("out_p", ["tracked.txt", ".ai/tasks/TASK-0999/task.yaml"])
def test_reclassification_rejects_reverted_outside_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, out_p: str
) -> None:
    vreq = dict.fromkeys(
        (
            "acceptance_required",
            "integration_required",
            "targeted_mutation_required",
            "independent_verifier_required",
        ),
        True,
    )
    repo = _started(
        tmp_path,
        monkeypatch,
        impact={"level": "medium"},
        permission_requirements=["action_approval"],
        verification_requirements=vreq,
    )
    cli_ok(f"classify {TID} --actor classifier")
    subj = _cls(repo)["subject_commit"]
    sp = resolve_task_path(repo, TID, "spec.md")
    sp.write_text(sp.read_text(encoding="utf-8") + "\nClarified.\n", encoding="utf-8")
    cli_ok(
        f"escalate {TID} --to REVIEW --reason-code spec_changed --impact c --next-step R --actor c"
    )
    cli_ok(f"resolve {TID} --condition spec_changed --evidence-ref spec.md --reason r --actor rev")

    def git_c(p: str, msg: str) -> str:
        run_git(repo, "add", "-A", "--", p)
        commit_all(repo, msg)
        return run_git(repo, "rev-parse", "HEAD")

    git_c(f".ai/tasks/{TID}", "Record task governance")
    tgt = repo / out_p
    orig = tgt.read_bytes() if tgt.exists() else None
    tgt.parent.mkdir(parents=True, exist_ok=True)
    tgt.write_text("outside\n", encoding="utf-8")
    git_c(out_p, "Change outside")
    tgt.unlink() if orig is None else tgt.write_bytes(orig)
    restored = git_c(out_p, "Restore outside")
    assert all(
        p.startswith(f".ai/tasks/{TID}/")
        for p in run_git(repo, "diff", "--name-only", f"{subj}..{restored}").splitlines()
    )
    bef = snap_files(resolve_task_path(repo, TID))
    assert _clf() != 0 and snap_files(resolve_task_path(repo, TID)) == bef


def test_completed_pending_replay_and_co_matched_ask_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _started(tmp_path / "pend", monkeypatch, external_side_effects=["credential_export"])
    _setup_auth_reclass(repo, adv=True)
    orig_unlink = Path.unlink

    def _fail_unlink(p: Path, *a: Any, **kw: Any) -> Any:
        if p.name == "classification_pending.json":
            raise OSError("fail")
        return orig_unlink(p, *a, **kw)

    monkeypatch.setattr(Path, "unlink", _fail_unlink)
    assert _clf() == 1 and "Classification recovery marker remains" in capsys.readouterr().err
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    bef = _snap(repo, "classification.json", "events.jsonl")
    assert _clf() == 0 and not resolve_task_path(repo, TID, "classification_pending.json").exists()
    assert _snap(repo, "classification.json", "events.jsonl") == bef

    ra = _started(
        tmp_path / "ask", monkeypatch, business_direction_count=2, impact_categories=["ci"]
    )
    assert _clf() == 0 and _cls(ra)["effective_route"] == "REVIEW" and _cur(ra) == "WAITING_FOR_ASK"

    rb = _started(
        tmp_path / "blk",
        monkeypatch,
        business_direction_count=2,
        external_side_effects=["credential_export"],
    )
    assert _clf() == 0 and _cur(rb) == "BLOCKED"

    mc = [
        {
            "decision_unit_id": "DU-001",
            "route": "REVIEW",
            "verification_level": "V0",
            "matched_rules": [{"route": "REVIEW"}, {"route": "ASK"}],
        }
    ]
    prev = {
        "effective_route": "REVIEW",
        "effective_verification_level": "V0",
        "classifications": mc,
    }
    for nr, dng, rsn in [("AUTO", True, "downgraded"), ("BLOCK", False, "upgraded")]:
        ents = [
            {
                "decision_unit_id": "DU-001",
                "route": nr,
                "verification_level": "V0",
                "matched_rules": [{"route": nr}],
            }
        ]
        assert _is_downgrade(prev, ents, effective_route=nr, effective_level="V0") is dng
        assert _change_reason(prev, ents, route=nr, level="V0") == rsn


def test_reclass_ask_block_mixed_v2_and_error_atomicity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    r0 = _started(
        tmp_path / "drop_ask", monkeypatch, business_direction_count=2, impact_categories=["ci"]
    )
    _ready_reclass(r0, changes={"impact_categories": ["ci"]}, route="REVIEW")
    assert _clf() == 1 and "complete authorized resolution record" in capsys.readouterr().err

    r1 = _started(
        tmp_path / "hb", monkeypatch, business_direction_count=2, impact_categories=["ci"]
    )
    _ready_reclass(r1, changes={"external_side_effects": ["credential_export"]}, route="BLOCK")
    assert _clf() == 0 and _cur(r1) == "BLOCKED"

    r2 = tmp_path / "mixed"
    shutil.copytree(_get_seed("started"), r2, copy_function=shutil.copyfile)
    monkeypatch.chdir(r2)
    _set_units(
        r2,
        [
            _unit(TID, business_direction_count=2),
            _unit(TID, decision_unit_id="DU-002", impact_categories=["ci"]),
        ],
    )
    assert _clf() == 0 and _cur(r2) == "WAITING_FOR_ASK"

    vreq = {
        "acceptance_required": True,
        "integration_required": False,
        "targeted_mutation_required": False,
        "independent_verifier_required": False,
    }
    rv = _started(tmp_path / "v2", monkeypatch, verification_requirements=vreq)
    assert _clf() == 0
    c = _cls(rv)
    assert c["schema_version"] == "2.0" and c["effective_verification_level"] == "V2"
    assert (
        main(["status", TID, "--format", "json"]) == 0
        and '"verification_level": "V2"' in capsys.readouterr().out
    )

    v1_e = [{"decision_unit_id": "DU-001", "route": "AUTO", "verification_level": "V1"}]
    v2_e = [{"decision_unit_id": "DU-001", "route": "AUTO", "verification_level": "V2"}]
    assert _is_downgrade(
        {"effective_route": "AUTO", "effective_verification_level": "V2", "classifications": v2_e},
        v1_e,
        effective_route="AUTO",
        effective_level="V1",
    )
    assert (
        _change_reason(
            {
                "effective_route": "AUTO",
                "effective_verification_level": "V1",
                "classifications": v1_e,
            },
            v2_e,
            route="AUTO",
            level="V2",
        )
        == "upgraded"
    )

    ra = _started(tmp_path / "auth", monkeypatch, external_side_effects=["credential_export"])
    assert _clf() == 0
    old = _cls(ra)
    _set_units(ra, [_unit(TID)])
    rt = ra / ".ai/policy/routing.yaml"
    rt.write_text(
        rt.read_text(encoding="utf-8").replace("user choice.", "a user choice."), encoding="utf-8"
    )
    t = load_task_record(ra, TID).task
    ni, np = _stable_input(t, parse_decision_units(t)), load_policy_bundle(ra).sha256
    _record_res(ra, old, reason="removed", ref="evidence-001")
    assert _clf() == 1 and "authorized" in capsys.readouterr().err.lower()
    _record_res(
        ra,
        old,
        reason="r",
        ref="ev",
        manual_authorization=True,
        authorized_by="rev",
        authorized_classification_input_sha256=ni,
        authorized_policy_sha256=np,
    )
    assert _clf() == 0

    ru = _started(
        tmp_path / "upg", monkeypatch, verification={"automatic": True, "tools_missing": True}
    )
    hp = ru / ".ai/policy/hard-rules.yaml"
    hard = yaml.safe_load(hp.read_text(encoding="utf-8"))
    next(i for i in hard["rules"] if i["id"] == "HARD-BLOCK-VERIFICATION-TOOL-MISSING")[
        "conditions"
    ][0]["value"] = "bad"
    hp.write_text(yaml.safe_dump(hard, sort_keys=False), encoding="utf-8")
    cli_ok(f"classify {TID} --actor classifier")
    o2 = _cls(ru)
    _set_units(
        ru,
        [
            _unit(
                TID,
                verification={"automatic": True, "tools_missing": False},
                impact_categories=["ci"],
            )
        ],
    )
    _record_res(ru, o2, reason="restored", ref="ev2")
    assert _clf() == 0 and _cls(ru)["change_reason"] == "upgraded"

    rs = _started(tmp_path / "scope", monkeypatch, impact_scope=["src/nested/module.py"])
    ts = load_task_record(rs, TID).task
    ts["allowed_scope"] = ["src/*"]
    atomic_write_yaml(resolve_task_path(rs, TID, "task.yaml"), ts)
    assert _clf() == 1 and "scope" in capsys.readouterr().err.lower()

    (rs / ".ai/repository-id").write_text(
        "123e4567-e89b-42d3-a456-426614174001\n", encoding="utf-8"
    )
    assert _clf() == 1 and "baseline" in capsys.readouterr().err.lower()

    rw = _started(tmp_path / "wf", monkeypatch)

    def _wboom(*_a: object) -> None:
        raise StorageError("s", code="STORAGE_WRITE_FAILED")

    monkeypatch.setattr(classification_service, "atomic_write_json", _wboom)
    assert _clf() == 1 and _cur(rw) == "NEW"
    monkeypatch.undo()
    monkeypatch.chdir(rw)
    (rw / ".ai/policy/routing.yaml").write_text("invalid: [", encoding="utf-8")
    assert _clf() == 1

    ri = _started(tmp_path / "inv", monkeypatch)
    assert _clf() == 0
    cp = resolve_task_path(ri, TID, "classification.json")
    m = json.loads(cp.read_text(encoding="utf-8"))
    del m["classifications"][0]["matched_rules"]
    cp.write_text(json.dumps(m), encoding="utf-8")
    assert _clf() == 1

    rr = _started(tmp_path / "rec", monkeypatch)
    orig_tr, calls = classification_service.transition_task_record, 0

    def fail2(*a: object, **kw: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise StorageError("s", code="STATE_EVENT_APPEND_FAILED")
        return orig_tr(*a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(classification_service, "transition_task_record", fail2)
    assert _clf() == 1 and _cur(rr) == "CLASSIFIED"
    monkeypatch.setattr(classification_service, "transition_task_record", orig_tr)
    orig_u = load_task_record(rr, TID).task["decision_units"]
    _set_units(rr, [_unit(TID, goal="changed")])
    assert _clf() == 1
    _set_units(rr, orig_u)
    assert _clf() == 0 and _cur(rr) == "READY_TO_IMPLEMENT"

    with pytest.raises(SystemExit) as caught:
        main(["classify", "--help"])
    assert caught.value.code == 0 and "--actor" in capsys.readouterr().out
