"""End-to-end coverage for durable ``aiflow classify`` decisions."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from test_begin_close_commands import create_repository, run_git, start

from aiflow.classification_service import _change_reason, _is_downgrade, _stable_input
from aiflow.cli import main
from aiflow.decision_units import parse_decision_units
from aiflow.errors import StorageError
from aiflow.policy import load_policy_bundle
from aiflow.storage import atomic_write_yaml, read_task_json, read_task_yaml, resolve_task_path
from aiflow.task_service import load_task_record, record_task_event
from tests._support import seed_tree_sha256

_SEED_DIR: Path | None = None
_SEEDS: dict[str, tuple[Path, str]] = {}


def _unit(task_id: str, **changes: object) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "task_id": task_id,
        "decision_unit_id": "DU-001",
        "goal": "bounded change",
        "inputs": [],
        "planned_actions": ["edit"],
        "impact_scope": ["src/module.py"],
        "reversibility": "reversible",
        "verification_methods": ["pytest"],
        "external_side_effects": [],
        "permission_requirements": [],
        "impact_categories": [],
        "controlled_actions": [],
        "scope": {"clear": True},
        "impact": {"level": "low"},
        "protections": {"verified_backup": True, "dry_run": True},
        "verification": {"automatic": True, "tools_missing": False},
        "change_characteristics": {
            "mechanical": True,
            "behavior_changed": False,
            "code_modified": False,
            "interaction_scope": "local",
            "regression_risk": False,
            "error_detectability": "high",
        },
        **changes,
    }


@pytest.fixture(scope="module", autouse=True)
def _classify_module_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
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
            tp = resolve_task_path(sr, "TASK-0001", "task.yaml")
            t = read_task_yaml(sr, "TASK-0001", "task.yaml", contract_name="task")
            assert isinstance(t, dict)
            t["decision_units"] = [_unit("TASK-0001")]
            atomic_write_yaml(tp, t)
        _SEEDS[key] = (sr, seed_tree_sha256(sr))
    return _SEEDS[key][0]


def _set_units(repo: Path, units: list[dict[str, object]]) -> None:
    tp = resolve_task_path(repo, "TASK-0001", "task.yaml")
    t = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(t, dict)
    t["decision_units"] = units
    atomic_write_yaml(tp, t)


def _started_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **changes: object) -> Path:
    repo = tmp_path / "repository"
    shutil.copytree(
        _get_seed("started" if changes else "prepared_default"), repo, copy_function=shutil.copyfile
    )
    monkeypatch.chdir(repo)
    if changes:
        _set_units(repo, [_unit("TASK-0001", **changes)])
    return repo


def _ready_reclassification(
    repo: Path, *, changes: dict[str, object], escalation_route: str
) -> None:
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    assert (
        main(
            [
                "escalate",
                "TASK-0001",
                "--to",
                escalation_route,
                "--reason-code",
                "spec_changed",
                "--impact",
                "changed",
                "--next-step",
                "reclassify",
                "--actor",
                "classifier",
            ]
        )
        == 0
    )
    _set_units(repo, [_unit("TASK-0001", **changes)])
    resolve_task_path(repo, "TASK-0001", "resolution.md").write_text(
        "facts reassessed\n", encoding="utf-8"
    )
    assert (
        main(
            [
                "resolve",
                "TASK-0001",
                "--condition",
                "spec_changed",
                "--evidence-ref",
                "resolution.md",
                "--reason",
                "reassessed",
                "--actor",
                "reviewer",
            ]
        )
        == 0
    )


def _snap(repo: Path, *names: str) -> dict[Path, bytes]:
    return {
        resolve_task_path(repo, "TASK-0001", n): resolve_task_path(
            repo, "TASK-0001", n
        ).read_bytes()
        for n in names
    }


@pytest.mark.parametrize(
    ("changes", "state", "route", "ev_type"),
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
    changes: dict[str, object],
    state: str,
    route: str,
    ev_type: str,
) -> None:
    repo = _started_repository(tmp_path, monkeypatch, **changes)
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    rec = load_task_record(repo, "TASK-0001")
    cls = read_task_json(repo, "TASK-0001", "classification.json", contract_name="classification")
    assert (
        isinstance(cls, dict)
        and rec.task["current_state"] == state
        and cls["effective_route"] == route
    )
    assert (
        cls["effective_verification_level"] == "V0"
        and cls["base_commit"] == rec.task["base_commit"]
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
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        and len(load_task_record(repo, "TASK-0001").events) == cnt
    )


@pytest.mark.parametrize(
    "missing",
    [("impact_categories",), ("controlled_actions",), ("impact_categories", "controlled_actions")],
)
def test_classify_requires_explicit_risk_inputs_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    missing: tuple[str, ...],
) -> None:
    repo = _started_repository(tmp_path, monkeypatch)
    u = _unit("TASK-0001")
    for f in missing:
        u.pop(f)
    _set_units(repo, [u])
    bef = _snap(repo, "task.yaml", "events.jsonl", "approvals.json")
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
    out = capsys.readouterr().err
    assert "Classification requires explicit risk inputs" in out and all(f in out for f in missing)
    assert (
        _snap(repo, "task.yaml", "events.jsonl", "approvals.json") == bef
        and not resolve_task_path(repo, "TASK-0001", "classification.json").exists()
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("impact_categories", None),
        ("impact_categories", "ci"),
        ("controlled_actions", None),
        ("controlled_actions", "deploy"),
        ("controlled_actions", ["unknown"]),
        ("controlled_actions", ["deploy", "deploy"]),
    ],
)
def test_classify_rejects_invalid_risk_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    field: str,
    value: object,
) -> None:
    repo = _started_repository(tmp_path, monkeypatch, **{field: value})
    bef = _snap(repo, "task.yaml", "events.jsonl", "approvals.json")
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
        and field in capsys.readouterr().err
    )
    assert (
        _snap(repo, "task.yaml", "events.jsonl", "approvals.json") == bef
        and not resolve_task_path(repo, "TASK-0001", "classification.json").exists()
    )


def test_legacy_same_identity_and_multi_unit_missing_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _started_repository(tmp_path, monkeypatch)
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    u = _unit("TASK-0001")
    u.pop("impact_categories")
    u.pop("controlled_actions")
    _set_units(repo, [u])
    t = load_task_record(repo, "TASK-0001").task
    cp = resolve_task_path(repo, "TASK-0001", "classification.json")
    cls = read_task_json(repo, "TASK-0001", "classification.json")
    assert isinstance(cls, dict)
    cls["classification_input_sha256"] = _stable_input(t, parse_decision_units(t))
    cp.write_text(json.dumps(cls), encoding="utf-8")
    bef = _snap(repo, "task.yaml", "classification.json", "events.jsonl")
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        and _snap(repo, "task.yaml", "classification.json", "events.jsonl") == bef
    )

    r2 = _started_repository(tmp_path / "m", monkeypatch)
    u1, u2 = _unit("TASK-0001"), _unit("TASK-0001", decision_unit_id="DU-002")
    u1.pop("impact_categories")
    u2.pop("controlled_actions")
    _set_units(r2, [u1, u2])
    b2 = _snap(r2, "task.yaml", "events.jsonl")
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
    err = capsys.readouterr().err
    assert (
        "DU-001: impact_categories" in err
        and "DU-002: controlled_actions" in err
        and _snap(r2, "task.yaml", "events.jsonl") == b2
    )


def _setup_authorized_reclassify(repo: Path, *, advance_head: bool = False) -> dict[str, object]:
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    old = read_task_json(repo, "TASK-0001", "classification.json", contract_name="classification")
    assert isinstance(old, dict)
    if advance_head:
        (repo / "tracked.txt").write_text("advanced\n", encoding="utf-8")
        run_git(repo, "add", "tracked.txt")
        run_git(
            repo,
            "-c",
            "user.name=AI Flow Tests",
            "-c",
            "user.email=aiflow@example.invalid",
            "commit",
            "-m",
            "advance",
        )
        tp = resolve_task_path(repo, "TASK-0001", "task.yaml")
        t = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
        assert isinstance(t, dict)
        t["subject_commit"] = run_git(repo, "rev-parse", "HEAD")
        t["decision_units"] = [_unit("TASK-0001")]
        atomic_write_yaml(tp, t)
    else:
        _set_units(repo, [_unit("TASK-0001")])
    t = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(t, dict)
    record_task_event(
        repo,
        "TASK-0001",
        event_type="resolution_recorded",
        actor="reviewer",
        payload={
            "reason": "removed external transfer",
            "evidence_refs": ["evidence-001"],
            "previous_classification_input_sha256": old["classification_input_sha256"],
            "previous_policy_sha256": old["policy_sha256"],
            "manual_authorization": True,
            "authorized_by": "reviewer",
            "authorized_classification_input_sha256": _stable_input(t, parse_decision_units(t)),
            "authorized_policy_sha256": load_policy_bundle(repo).sha256,
        },
    )
    return old


@pytest.mark.parametrize("stale_fact", ("policy", "controlled_actions", "head", "branch"))
def test_pending_classification_rechecks_identity_and_risk_before_any_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stale_fact: str,
) -> None:
    repo = _started_repository(tmp_path, monkeypatch, external_side_effects=["credential_export"])
    _setup_authorized_reclassify(repo)
    from aiflow import classification_service

    orig = classification_service._resume_classification
    monkeypatch.setattr(
        classification_service,
        "_resume_classification",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            StorageError("simulated", code="STORAGE_WRITE_FAILED")
        ),
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
    monkeypatch.setattr(classification_service, "_resume_classification", orig)
    assert resolve_task_path(repo, "TASK-0001", "classification_pending.json").is_file()

    if stale_fact == "policy":
        rt = repo / ".ai/policy/routing.yaml"
        rt.write_text(
            rt.read_text(encoding="utf-8").replace("user choice.", "a user choice."),
            encoding="utf-8",
        )
    elif stale_fact == "controlled_actions":
        u = _unit("TASK-0001")
        u.pop("controlled_actions")
        _set_units(repo, [u])
    elif stale_fact == "head":
        (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
        run_git(repo, "add", "tracked.txt")
        run_git(
            repo,
            "-c",
            "user.name=AI Flow Tests",
            "-c",
            "user.email=aiflow@example.invalid",
            "commit",
            "-m",
            "drift",
        )
    else:
        run_git(repo, "checkout", "-b", "other-branch")
    bef = _snap(
        repo, "task.yaml", "events.jsonl", "classification.json", "classification_pending.json"
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
    exp = (
        "Classification recovery identity changed"
        if stale_fact == "policy"
        else (
            "Classification requires explicit risk inputs"
            if stale_fact == "controlled_actions"
            else "Classification Git baseline does not match"
        )
    )
    assert (
        exp in capsys.readouterr().err
        and _snap(
            repo, "task.yaml", "events.jsonl", "classification.json", "classification_pending.json"
        )
        == bef
    )


@pytest.mark.parametrize("outside_path", ["tracked.txt", ".ai/tasks/TASK-0999/task.yaml"])
def test_reclassification_rejects_reverted_outside_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outside_path: str
) -> None:
    repo = _started_repository(
        tmp_path,
        monkeypatch,
        impact={"level": "medium"},
        permission_requirements=["action_approval"],
        verification_requirements={
            "acceptance_required": True,
            "integration_required": True,
            "targeted_mutation_required": True,
            "independent_verifier_required": True,
        },
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    subj = read_task_json(repo, "TASK-0001", "classification.json")["subject_commit"]
    sp = resolve_task_path(repo, "TASK-0001", "spec.md")
    sp.write_text(sp.read_text(encoding="utf-8") + "\nSynthetic clarification.\n", encoding="utf-8")
    assert (
        main(
            [
                "escalate",
                "TASK-0001",
                "--to",
                "REVIEW",
                "--reason-code",
                "spec_changed",
                "--impact",
                "clarified",
                "--next-step",
                "Reclassify",
                "--actor",
                "classifier",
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
                "spec_changed",
                "--evidence-ref",
                "spec.md",
                "--reason",
                "reassessed",
                "--actor",
                "reviewer",
            ]
        )
        == 0
    )

    ctrl = tmp_path / "control"
    shutil.copytree(repo, ctrl)
    monkeypatch.chdir(ctrl)
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    assert load_task_record(ctrl, "TASK-0001").task["current_state"] == "WAITING_FOR_SPEC_REVIEW"
    monkeypatch.chdir(repo)

    def git_c(p: str, msg: str) -> str:
        run_git(repo, "add", "-A", "--", p)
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
        return run_git(repo, "rev-parse", "HEAD")

    git_c(".ai/tasks/TASK-0001", "Record task governance")
    tgt = repo / outside_path
    orig = tgt.read_bytes() if tgt.exists() else None
    tgt.parent.mkdir(parents=True, exist_ok=True)
    tgt.write_text("synthetic outside change\n", encoding="utf-8")
    git_c(outside_path, "Change outside path")
    if orig is None:
        tgt.unlink()
    else:
        tgt.write_bytes(orig)
    restored = git_c(outside_path, "Restore outside path")
    assert all(
        p.startswith(".ai/tasks/TASK-0001/")
        for p in run_git(repo, "diff", "--name-only", f"{subj}..{restored}").splitlines()
    )
    td = resolve_task_path(repo, "TASK-0001")
    bef = {p.relative_to(td): p.read_bytes() for p in td.rglob("*") if p.is_file()}
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) != 0
    assert {p.relative_to(td): p.read_bytes() for p in td.rglob("*") if p.is_file()} == bef


def test_completed_pending_replay_only_cleans_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _started_repository(tmp_path, monkeypatch, external_side_effects=["credential_export"])
    _setup_authorized_reclassify(repo, advance_head=True)
    orig_unlink = Path.unlink
    monkeypatch.setattr(
        Path,
        "unlink",
        lambda p, *a, **kw: (
            (_ for _ in ()).throw(OSError("unlink fail"))
            if p.name == "classification_pending.json"
            else orig_unlink(p, *a, **kw)
        ),
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
    assert (
        "Classification recovery marker remains" in capsys.readouterr().err
        and load_task_record(repo, "TASK-0001").task["current_state"] == "READY_TO_IMPLEMENT"
    )
    bef = _snap(repo, "classification.json", "events.jsonl")
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        and not resolve_task_path(repo, "TASK-0001", "classification_pending.json").exists()
        and _snap(repo, "classification.json", "events.jsonl") == bef
    )


def test_co_matched_ask_priority_and_downgrade_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _started_repository(
        tmp_path, monkeypatch, business_direction_count=2, impact_categories=["ci"]
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    cls = read_task_json(repo, "TASK-0001", "classification.json", contract_name="classification")
    assert (
        cls["effective_route"] == "REVIEW"
        and load_task_record(repo, "TASK-0001").task["current_state"] == "WAITING_FOR_ASK"
    )

    r_blk = _started_repository(
        tmp_path / "blk",
        monkeypatch,
        business_direction_count=2,
        external_side_effects=["credential_export"],
    )
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        and load_task_record(r_blk, "TASK-0001").task["current_state"] == "BLOCKED"
    )

    prev = {
        "effective_route": "REVIEW",
        "effective_verification_level": "V0",
        "classifications": [
            {
                "decision_unit_id": "DU-001",
                "route": "REVIEW",
                "verification_level": "V0",
                "matched_rules": [{"route": "REVIEW"}, {"route": "ASK"}],
            }
        ],
    }
    for nr in ("REVIEW", "AUTO"):
        ents = [
            {
                "decision_unit_id": "DU-001",
                "route": nr,
                "verification_level": "V0",
                "matched_rules": [{"route": nr}],
            }
        ]
        assert (
            _is_downgrade(prev, ents, effective_route=nr, effective_level="V0")
            and _change_reason(prev, ents, route=nr, level="V0") == "downgraded"
        )
    blk_ents = [
        {
            "decision_unit_id": "DU-001",
            "route": "BLOCK",
            "verification_level": "V0",
            "matched_rules": [{"route": "BLOCK"}],
        }
    ]
    assert (
        not _is_downgrade(prev, blk_ents, effective_route="BLOCK", effective_level="V0")
        and _change_reason(prev, blk_ents, route="BLOCK", level="V0") == "upgraded"
    )


@pytest.mark.parametrize(
    "changes", [{"impact_categories": ["ci"]}, {}], ids=["same-review", "lower-auto"]
)
def test_cli_rejects_reclassification_that_drops_a_co_matched_ask(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, object],
) -> None:
    repo = _started_repository(
        tmp_path, monkeypatch, business_direction_count=2, impact_categories=["ci"]
    )
    _ready_reclassification(repo, changes=changes, escalation_route="REVIEW")
    bef = _snap(repo, "task.yaml", "events.jsonl", "classification.json")
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
    assert (
        "complete authorized resolution record" in capsys.readouterr().err
        and _snap(repo, "task.yaml", "events.jsonl", "classification.json") == bef
    )


def test_higher_block_and_mixed_ask_review_and_v2_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    r1 = _started_repository(
        tmp_path / "hb", monkeypatch, business_direction_count=2, impact_categories=["ci"]
    )
    _ready_reclassification(
        r1, changes={"external_side_effects": ["credential_export"]}, escalation_route="BLOCK"
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    assert (
        read_task_json(r1, "TASK-0001", "classification.json")["effective_route"] == "BLOCK"
        and load_task_record(r1, "TASK-0001").task["current_state"] == "BLOCKED"
    )

    r2 = tmp_path / "mixed"
    shutil.copytree(_get_seed("started"), r2, copy_function=shutil.copyfile)
    monkeypatch.chdir(r2)
    _set_units(
        r2,
        [
            _unit("TASK-0001", business_direction_count=2),
            _unit("TASK-0001", decision_unit_id="DU-002", impact_categories=["ci"]),
        ],
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    assert read_task_json(r2, "TASK-0001", "classification.json")["effective_route"] == "REVIEW"
    assert load_task_record(r2, "TASK-0001").task["current_state"] == "WAITING_FOR_ASK"

    for i, (rc, exp_r) in enumerate([({}, "AUTO"), ({"impact_categories": ["ci"]}, "REVIEW")]):
        rv = _started_repository(
            tmp_path / f"v2_{i}",
            monkeypatch,
            verification_requirements={
                "acceptance_required": True,
                "integration_required": False,
                "targeted_mutation_required": False,
                "independent_verifier_required": False,
            },
            **rc,
        )
        assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        c = read_task_json(rv, "TASK-0001", "classification.json", contract_name="classification")
        assert (
            c["schema_version"] == "2.0"
            and c["effective_route"] == exp_r
            and c["effective_verification_level"] == "V2"
        )
        assert (
            main(["status", "TASK-0001", "--format", "json"]) == 0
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


def test_reclassification_authorization_upgrade_and_error_atomicity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _started_repository(
        tmp_path / "auth", monkeypatch, external_side_effects=["credential_export"]
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    old = read_task_json(repo, "TASK-0001", "classification.json", contract_name="classification")
    _set_units(repo, [_unit("TASK-0001")])
    rt = repo / ".ai/policy/routing.yaml"
    rt.write_text(
        rt.read_text(encoding="utf-8").replace("user choice.", "a user choice."), encoding="utf-8"
    )
    t = load_task_record(repo, "TASK-0001").task
    ni, np = _stable_input(t, parse_decision_units(t)), load_policy_bundle(repo).sha256
    res = {
        "reason": "removed",
        "evidence_refs": ["evidence-001"],
        "previous_classification_input_sha256": old["classification_input_sha256"],
        "previous_policy_sha256": old["policy_sha256"],
    }
    record_task_event(
        repo, "TASK-0001", event_type="resolution_recorded", actor="reviewer", payload=res
    )
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
        and "authorized" in capsys.readouterr().err.lower()
    )
    record_task_event(
        repo,
        "TASK-0001",
        event_type="resolution_recorded",
        actor="reviewer",
        payload={
            **res,
            "manual_authorization": True,
            "authorized_by": "reviewer",
            "authorized_classification_input_sha256": ni,
            "authorized_policy_sha256": np,
        },
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    assert (
        read_task_json(repo, "TASK-0001", "classification.json")["classification_input_sha256"]
        == ni
    )

    rv = _started_repository(
        tmp_path / "upg", monkeypatch, verification={"automatic": True, "tools_missing": True}
    )
    hp = rv / ".ai/policy/hard-rules.yaml"
    hard = yaml.safe_load(hp.read_text(encoding="utf-8"))
    next(i for i in hard["rules"] if i["id"] == "HARD-BLOCK-VERIFICATION-TOOL-MISSING")[
        "conditions"
    ][0]["value"] = "not-a-boolean"
    hp.write_text(yaml.safe_dump(hard, sort_keys=False), encoding="utf-8")
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    o2 = read_task_json(rv, "TASK-0001", "classification.json")
    _set_units(
        rv,
        [
            _unit(
                "TASK-0001",
                verification={"automatic": True, "tools_missing": False},
                impact_categories=["ci"],
            )
        ],
    )
    record_task_event(
        rv,
        "TASK-0001",
        event_type="resolution_recorded",
        actor="reviewer",
        payload={
            "reason": "restored",
            "evidence_refs": ["evidence-002"],
            "previous_classification_input_sha256": o2["classification_input_sha256"],
            "previous_policy_sha256": o2["policy_sha256"],
        },
    )
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        and read_task_json(rv, "TASK-0001", "classification.json")["change_reason"] == "upgraded"
    )

    from aiflow import classification_service

    rs = _started_repository(tmp_path / "scope", monkeypatch, impact_scope=["src/nested/module.py"])
    ts = load_task_record(rs, "TASK-0001").task
    ts["allowed_scope"] = ["src/*"]
    atomic_write_yaml(resolve_task_path(rs, "TASK-0001", "task.yaml"), ts)
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
        and "scope" in capsys.readouterr().err.lower()
    )

    (rs / ".ai/repository-id").write_text(
        "123e4567-e89b-42d3-a456-426614174001\n", encoding="utf-8"
    )
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
        and "baseline" in capsys.readouterr().err.lower()
    )

    rw = _started_repository(tmp_path / "wf", monkeypatch)
    monkeypatch.setattr(
        classification_service,
        "atomic_write_json",
        lambda *_a: (_ for _ in ()).throw(StorageError("sim", code="STORAGE_WRITE_FAILED")),
    )
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
        and load_task_record(rw, "TASK-0001").task["current_state"] == "NEW"
    )
    monkeypatch.undo()
    monkeypatch.chdir(rw)
    (rw / ".ai/policy/routing.yaml").write_text("invalid: [", encoding="utf-8")
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
        and load_task_record(rw, "TASK-0001").task["current_state"] == "NEW"
    )

    for inv in ("missing", "not-a-list", "invalid-rule-route"):
        ri = _started_repository(tmp_path / f"inv_{inv}", monkeypatch)
        assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        cp = resolve_task_path(ri, "TASK-0001", "classification.json")
        m = json.loads(cp.read_text(encoding="utf-8"))
        if inv == "missing":
            del m["classifications"][0]["matched_rules"]
        elif inv == "not-a-list":
            m["classifications"][0]["matched_rules"] = "not-a-list"
        else:
            m["classifications"][0]["matched_rules"][0]["route"] = "NOT-A-ROUTE"
        cp.write_text(json.dumps(m), encoding="utf-8")
        assert (
            main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
            and "classification" in capsys.readouterr().err.lower()
        )

    r_rec = _started_repository(tmp_path / "rec", monkeypatch)
    orig_tr, calls = classification_service.transition_task_record, 0

    def fail_second(*a: object, **kw: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise StorageError("sim", code="STATE_EVENT_APPEND_FAILED")
        return orig_tr(*a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(classification_service, "transition_task_record", fail_second)
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
        and load_task_record(r_rec, "TASK-0001").task["current_state"] == "CLASSIFIED"
    )
    monkeypatch.setattr(classification_service, "transition_task_record", orig_tr)
    orig_units = load_task_record(r_rec, "TASK-0001").task["decision_units"]
    _set_units(r_rec, [_unit("TASK-0001", goal="changed")])
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
    _set_units(r_rec, orig_units)
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        and load_task_record(r_rec, "TASK-0001").task["current_state"] == "READY_TO_IMPLEMENT"
    )

    with pytest.raises(SystemExit) as caught:
        main(["classify", "--help"])
    assert caught.value.code == 0 and "--actor" in capsys.readouterr().out
