"""Exercise explicit draft risk facts through the real in-process CLI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_begin_close_commands import commit_all, create_repository

from aiflow import task_service
from aiflow.cli import main
from aiflow.storage import atomic_write_yaml, read_task_json, resolve_task_path
from aiflow.task_service import load_task_record, transition_task_record
from tests._support import run_git, seed_tree_sha256
from tests.e2e.scenario_support import cli_ok, snap_tree

TID = "TASK-0001"
VREQ_KEYS = (
    "acceptance_required",
    "integration_required",
    "targeted_mutation_required",
    "independent_verifier_required",
)
FACTS: dict[str, Any] = {
    "scope": {"clear": True},
    "impact": {"level": "low"},
    "protections": {"verified_backup": True, "dry_run": True},
    "verification": {"automatic": True, "tools_missing": False},
    "impact_categories": [],
    "controlled_actions": [],
    "business_direction_count": 1,
    "change_characteristics": {
        "mechanical": True,
        "behavior_changed": False,
        "code_modified": False,
        "interaction_scope": "local",
        "regression_risk": False,
        "error_detectability": "high",
    },
    "verification_requirements": dict.fromkeys(VREQ_KEYS, False),
    "reversibility": "reversible",
    "external_side_effects": [],
    "permission_requirements": [],
}


@pytest.fixture(scope="module")
def draft_seed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    seed = tmp_path_factory.mktemp("facts-cmd-seed") / "repository"
    create_repository(seed)
    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(seed)
        assert main(["start", "--objective", "bounded", "--allow", "src/module.py"]) == 0
    (seed / "facts.json").write_text(json.dumps(FACTS), encoding="utf-8")
    exp = seed_tree_sha256(seed)
    yield seed
    assert seed_tree_sha256(seed) == exp


@pytest.fixture
def draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    draft_seed: Path,
) -> tuple[Path, Path]:
    repo = tmp_path / "repository"
    shutil.copytree(draft_seed, repo, copy_function=shutil.copyfile)
    monkeypatch.chdir(repo)
    capsys.readouterr()
    return repo, repo / "facts.json"


def _task(repo: Path) -> dict[str, Any]:
    val = yaml.safe_load(resolve_task_path(repo, TID, "task.yaml").read_text(encoding="utf-8"))
    assert isinstance(val, dict)
    return val


def _save(repo: Path, task: dict[str, Any]) -> None:
    atomic_write_yaml(resolve_task_path(repo, TID, "task.yaml"), task)


def _artifacts(repo: Path) -> dict[str, bytes | None]:
    return snap_tree(resolve_task_path(repo, TID))


def _facts(
    source: Path | str, *, unit: str = "DU-001", actor: str = "declarer", preview: bool = False
) -> int:
    argv = ["facts", TID, "--decision-unit", unit, "--input", str(source), "--actor", actor]
    return main([*argv, "--dry-run"] if preview else argv)


def _report(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    cap = capsys.readouterr()
    assert not cap.err
    return dict(json.loads(cap.out))


def test_facts_selected_unit_typed_fields_and_cwd(
    draft: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, source = draft
    orig = _task(repo)
    orig["decision_units"].append(
        {**deepcopy(orig["decision_units"][0]), "decision_unit_id": "DU-002", "goal": "independent"}
    )
    _save(repo, orig)
    assert _facts(source, unit="DU-002") == 0
    bef = {
        "reversibility": "reversible",
        "external_side_effects": [],
        "permission_requirements": [],
    }
    exp = {
        "task_id": TID,
        "decision_unit_id": "DU-002",
        "dry_run": False,
        "changed": True,
        "applied": True,
        "recovered": False,
        "before": bef,
        "after": FACTS,
    }
    assert _report(capsys) == exp
    cur = _task(repo)
    assert cur["decision_units"][0] == orig["decision_units"][0]
    assert cur["decision_units"][1] == {**orig["decision_units"][1], **FACTS}
    rec = load_task_record(repo, TID)
    assert len(rec.events) == 2 and rec.events[-1]["event_type"] == "risk_facts_recorded"

    for fld, val in [
        ("impact_categories", ["ci"]),
        ("controlled_actions", ["deploy"]),
        ("business_direction_count", 2),
        (
            "change_characteristics",
            {**FACTS["change_characteristics"], "interaction_scope": "cross_module"},
        ),
        ("verification_requirements", dict.fromkeys(FACTS["verification_requirements"], True)),
        ("reversibility", "conditionally_reversible"),
    ]:
        source.write_text(json.dumps({fld: val}), encoding="utf-8")
        assert _facts(source) == 0 and _report(capsys)["after"][fld] == val
        assert _task(repo)["decision_units"][0][fld] == val

    d = repo / "nested"
    d.mkdir()
    source.write_text("bad", encoding="utf-8")
    (d / "facts.json").write_text('{"impact":{"level":"medium"}}', encoding="utf-8")
    monkeypatch.chdir(d)
    assert _facts(source.name) == 0 and _report(capsys)["after"]["impact"]["level"] == "medium"


@pytest.mark.parametrize("preview", [False, True])
def test_omitted_facts_and_preview_preserve_artifacts(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str], preview: bool
) -> None:
    repo, source = draft
    source.write_text('{"scope":{"clear":true}}', encoding="utf-8")
    bef = _artifacts(repo)
    assert _facts(source, preview=preview) == 0
    rep = _report(capsys)
    assert rep["dry_run"] is preview and rep["applied"] is not preview
    assert all(
        f not in rep["after"] and f not in _task(repo)["decision_units"][0]
        for f in ("impact_categories", "controlled_actions")
    )
    if preview:
        assert _artifacts(repo) == bef
    assert (
        main(["classify", TID, "--actor", "classifier"]) == 1
        and "impact_categories" in capsys.readouterr().err
    )

    source.write_text('{"reversibility":"reversible"}', encoding="utf-8")
    b2 = _artifacts(repo)
    assert (
        _facts(source, preview=True) == 0
        and _report(capsys)["changed"] is False
        and _artifacts(repo) == b2
    )
    assert _facts(source) == 0 and _report(capsys)["changed"] is False and _artifacts(repo) == b2


@pytest.mark.parametrize(
    ("changes", "route"),
    [
        ({}, "AUTO"),
        ({"business_direction_count": 2}, "ASK"),
        ({"impact_categories": ["ci"]}, "REVIEW"),
        ({"external_side_effects": ["credential_export"]}, "BLOCK"),
    ],
)
def test_facts_do_not_classify_but_classifier_retains_routes(
    draft: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, object],
    route: str,
) -> None:
    repo, source = draft
    source.write_text(json.dumps({**FACTS, **changes}), encoding="utf-8")
    assert _facts(source) == 0 and _task(repo)["current_state"] == "NEW"
    _report(capsys)
    assert main(["classify", TID, "--actor", "classifier"]) == 0
    assert read_task_json(repo, TID, "classification.json")["effective_route"] == route


def test_unicode_recovery_and_subprocess_encodings(
    draft: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, source = draft
    for raw, exp in [
        ('{"business_direction_count":2.0}', {"business_direction_count": 2}),
        (r'{"external_side_effects":["\ud83d\ude00"]}', {"external_side_effects": ["😀"]}),
    ]:
        source.write_text(raw, encoding="utf-8")
        assert _facts(source) == 0
        rep = _report(capsys)
        assert all(
            rep["after"][k] == v and _task(repo)["decision_units"][0][k] == v
            for k, v in exp.items()
        )

    source.write_text(json.dumps(FACTS), encoding="utf-8")
    actor = "declarer\u0085\u2028suffix"
    assert _facts(source, actor=actor) == 0 and _report(capsys)["applied"] is True
    assert load_task_record(repo, TID).events[-1]["actor"] == actor
    assert (
        main(["status", TID, "--format", "json"]) == 0 and _report(capsys)["current_state"] == "NEW"
    )

    val = "测试\u0085😀\u2028line\u2029end"
    source.write_text(json.dumps({"external_side_effects": [val]}), encoding="utf-8")
    with monkeypatch.context() as mp:

        def _rfail(*_a: object) -> None:
            raise OSError("sim")

        mp.setattr(task_service, "_replace_materialized_task", _rfail)
        assert _facts(source) == 1
    capsys.readouterr()
    pend = _artifacts(repo)
    assert (
        "task.yaml.next" in pend and _facts(source, actor="other") == 1 and _artifacts(repo) == pend
    )
    capsys.readouterr()
    assert _facts(source) == 0 and _report(capsys)["recovered"] is True
    assert load_task_record(repo, TID).task["decision_units"][0]["external_side_effects"] == [val]

    facts = {**FACTS, "external_side_effects": ["测试😀"]}
    source.write_text(json.dumps(facts, ensure_ascii=False), encoding="utf-8")
    cmd = [
        sys.executable,
        "-m",
        "aiflow",
        "facts",
        TID,
        "--decision-unit",
        "DU-001",
        "--input",
        str(source),
        "--actor",
        "declarer",
    ]
    for enc in ("ascii", "gbk", "utf-8"):
        env = {
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            "PYTHONIOENCODING": enc,
        }
        res = subprocess.run(cmd, cwd=repo, env=env, capture_output=True, check=False, timeout=10)
        assert (
            res.returncode == 0
            and not res.stderr
            and json.loads(res.stdout.decode(enc))["after"] == facts
        )


def test_invalid_inputs_protected_semantics_and_unreadable_sources(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, source = draft
    bef = _artifacts(repo)
    for raw in [
        "{",
        "{}",
        "[]",
        '"secret-payload"',
        '{"scope":{"clear":true,"clear":false}}',
        '{"business_direction_count":NaN}',
        r'{"external_side_effects":["\ud800"]}',
    ]:
        source.write_text(raw, encoding="utf-8")
        assert _facts(source) == 1
        out = capsys.readouterr()
        assert not out.out and out.err and "Traceback" not in out.err
        assert "secret-payload" not in out.err and _artifacts(repo) == bef

    for fld in ("goal", "task_id", "current_state", "unknown"):
        source.write_text(json.dumps({fld: "private-payload"}), encoding="utf-8")
        assert _facts(source) == 1
        out = capsys.readouterr()
        assert not out.out and "private-payload" not in out.err and _artifacts(repo) == bef

    for bad_sem in [
        {"scope": {"clear": 1}},
        {"impact": {"level": "invalid"}},
        {"protections": {"dry_run": True}},
        {"impact_categories": ["ci", "ci"]},
        {"controlled_actions": ["unknown"]},
        {"business_direction_count": 0},
        {"permission_requirements": ["undeclared_permission"]},
    ]:
        source.write_text(json.dumps(bad_sem), encoding="utf-8")
        assert _facts(source) == 1 and not capsys.readouterr().out and _artifacts(repo) == bef

    source.write_bytes(b"\xff\xfe")
    for src, unit, actor in [
        (repo / "absent.json", "DU-001", "declarer"),
        (repo, "DU-001", "declarer"),
        (source, "DU-001", "declarer"),
        (source, "DU-999", "declarer"),
        (source, "DU-001", " "),
    ]:
        assert (
            _facts(src, unit=unit, actor=actor) == 1
            and not capsys.readouterr().out
            and _artifacts(repo) == bef
        )


@pytest.mark.parametrize(
    "kind",
    [
        "non_new",
        "frozen",
        "classification",
        "corrupt_events",
        "staged",
        "branch",
        "repository",
        "head",
        "base",
        "other_unit",
    ],
)
def test_ineligible_baseline_or_invalid_task_rejected(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    repo, source = draft
    td = resolve_task_path(repo, TID)
    if kind == "non_new":
        transition_task_record(
            repo,
            TID,
            target_state="CLASSIFIED",
            event_type="classification_recorded",
            actor="tester",
            payload={},
            satisfied_preconditions={"classification_available"},
        )
    elif kind == "frozen":
        _save(
            repo,
            {
                **_task(repo),
                "frozen_spec_sha256": "a" * 64,
                "spec_frozen_at": "2026-10-21T00:00:00Z",
            },
        )
    elif kind == "classification":
        (td / "classification.json").write_text("{}", encoding="utf-8")
    elif kind == "corrupt_events":
        (td / "events.jsonl").write_text("{broken", encoding="utf-8")
    elif kind == "staged":
        atomic_write_yaml(td / "task.yaml.next", _task(repo))
    elif kind == "branch":
        run_git(repo, "switch", "-c", "different")
    elif kind == "repository":
        (repo / ".ai/repository-id").write_text(
            "223e4567-e89b-42d3-a456-426614174000\n", encoding="utf-8"
        )
    elif kind == "head":
        (repo / "tracked.txt").write_text("another\n", encoding="utf-8")
        commit_all(repo, "new baseline")
    elif kind == "base":
        _save(repo, {**_task(repo), "base_commit": "2" * 40})
    else:
        t = _task(repo)
        t["decision_units"].append(
            {
                **deepcopy(t["decision_units"][0]),
                "decision_unit_id": "DU-002",
                "permission_requirements": ["undeclared"],
            }
        )
        _save(repo, t)
    bef = _artifacts(repo)
    assert _facts(source) == 1 and not capsys.readouterr().out and _artifacts(repo) == bef


def test_historical_facts_allow_escalation_and_reassessment(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, source = draft
    assert _facts(source) == 0
    _report(capsys)
    cli_ok(f"classify {TID} --actor classifier")
    cli_ok(
        f"escalate {TID} --to REVIEW --reason-code spec_changed --impact r --next-step rc --actor c"
    )
    t = _task(repo)
    t["decision_units"][0]["impact_categories"] = ["ci"]
    _save(repo, t)
    resolve_task_path(repo, TID, "resolution.md").write_text("reassessed\n", encoding="utf-8")
    cli_ok(
        f"resolve {TID} --condition spec_changed --evidence-ref resolution.md"
        " --reason r --actor rev"
    )
    cli_ok(f"classify {TID} --actor classifier")
    assert load_task_record(repo, TID).task["current_state"] == "WAITING_FOR_SPEC_REVIEW"
    capsys.readouterr()
    bef = _artifacts(repo)
    assert _facts(source) == 1 and not capsys.readouterr().out and _artifacts(repo) == bef
