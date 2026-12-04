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
    "verification_requirements": {
        "acceptance_required": False,
        "integration_required": False,
        "targeted_mutation_required": False,
        "independent_verifier_required": False,
    },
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
    val = yaml.safe_load(
        resolve_task_path(repo, "TASK-0001", "task.yaml").read_text(encoding="utf-8")
    )
    assert isinstance(val, dict)
    return val


def _save(repo: Path, task: dict[str, Any]) -> None:
    atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), task)


def _artifacts(repo: Path) -> dict[str, bytes]:
    td = resolve_task_path(repo, "TASK-0001")
    return {p.relative_to(td).as_posix(): p.read_bytes() for p in td.rglob("*") if p.is_file()}


def _facts(
    source: Path | str, *, unit: str = "DU-001", actor: str = "declarer", preview: bool = False
) -> int:
    return main(
        [
            "facts",
            "TASK-0001",
            "--decision-unit",
            unit,
            "--input",
            str(source),
            "--actor",
            actor,
            *(["--dry-run"] if preview else []),
        ]
    )


def _report(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    cap = capsys.readouterr()
    assert not cap.err
    return dict(json.loads(cap.out))


def test_facts_changes_only_selected_unit_and_projections(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, source = draft
    orig = _task(repo)
    orig["decision_units"].append(
        {
            **deepcopy(orig["decision_units"][0]),
            "decision_unit_id": "DU-002",
            "goal": "independent unit",
        }
    )
    _save(repo, orig)
    assert _facts(source, unit="DU-002") == 0
    bef = {
        "reversibility": "reversible",
        "external_side_effects": [],
        "permission_requirements": [],
    }
    assert _report(capsys) == {
        "task_id": "TASK-0001",
        "decision_unit_id": "DU-002",
        "dry_run": False,
        "changed": True,
        "applied": True,
        "recovered": False,
        "before": bef,
        "after": FACTS,
    }
    cur = _task(repo)
    assert cur["decision_units"][0] == orig["decision_units"][0] and cur["decision_units"][1] == {
        **orig["decision_units"][1],
        **FACTS,
    }
    rec = load_task_record(repo, "TASK-0001")
    assert (
        len(rec.events) == 2
        and rec.events[-1]["event_type"] == "risk_facts_recorded"
        and cur["updated_at"] == rec.events[-1]["occurred_at"]
    )
    assert (
        not resolve_task_path(repo, "TASK-0001", "classification.json").exists()
        and not resolve_task_path(repo, "TASK-0001", "task.yaml.next").exists()
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("scope", {"clear": False}),
        ("impact", {"level": "high"}),
        ("protections", {"verified_backup": False, "dry_run": False}),
        ("verification", {"automatic": False, "tools_missing": True}),
        ("impact_categories", ["ci"]),
        ("controlled_actions", ["deploy"]),
        ("business_direction_count", 2),
        (
            "change_characteristics",
            {**FACTS["change_characteristics"], "interaction_scope": "cross_module"},
        ),
        ("verification_requirements", dict.fromkeys(FACTS["verification_requirements"], True)),
        ("reversibility", "conditionally_reversible"),
        ("external_side_effects", ["credential_export"]),
        ("permission_requirements", ["spec_approval"]),
    ],
)
def test_every_declared_risk_field_accepts_typed_replacement(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str], field: str, value: object
) -> None:
    repo, source = draft
    source.write_text(json.dumps({field: value}), encoding="utf-8")
    assert (
        _facts(source) == 0
        and _report(capsys)["after"][field] == value
        and _task(repo)["decision_units"][0][field] == value
    )


@pytest.mark.parametrize("preview", [False, True])
def test_omitted_facts_and_preview_noop_and_cwd_behavior(
    draft: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    preview: bool,
) -> None:
    repo, source = draft
    source.write_text('{"scope":{"clear":true}}', encoding="utf-8")
    bef = _artifacts(repo)
    assert _facts(source, preview=preview) == 0
    rep = _report(capsys)
    assert all(
        f not in rep["after"] and f not in _task(repo)["decision_units"][0]
        for f in ("impact_categories", "controlled_actions", "impact", "verification")
    )
    if preview:
        assert _artifacts(repo) == bef
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
        and "impact_categories" in capsys.readouterr().err
    )


@pytest.mark.parametrize("changed", [False, True])
def test_preview_and_noop_preserve_artifacts(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str], changed: bool
) -> None:
    repo, source = draft
    if not changed:
        source.write_text('{"reversibility":"reversible"}', encoding="utf-8")
    bef = _artifacts(repo)
    assert _facts(source, preview=True) == 0
    rep = _report(capsys)
    assert (
        rep["dry_run"] is True
        and rep["changed"] is changed
        and not rep["applied"]
        and not rep["recovered"]
        and _artifacts(repo) == bef
    )
    assert _facts(source) == 0
    _report(capsys)
    applied = _artifacts(repo)
    assert (
        _facts(source) == 0 and _report(capsys)["changed"] is False and _artifacts(repo) == applied
    )


@pytest.mark.parametrize("sub", [False, True])
def test_explicit_input_path_uses_invocation_dir(
    draft: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sub: bool,
) -> None:
    repo, source = draft
    if sub:
        d = repo / "nested"
        d.mkdir()
        source.write_text("bad", encoding="utf-8")
        (d / "facts.json").write_text('{"impact":{"level":"medium"}}', encoding="utf-8")
        monkeypatch.chdir(d)
    assert _facts(source.name) == 0 and _report(capsys)["after"]["impact"]["level"] == (
        "medium" if sub else "low"
    )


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
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        and read_task_json(repo, "TASK-0001", "classification.json")["effective_route"] == route
    )


@pytest.mark.parametrize(
    "raw",
    [
        "{",
        "{}",
        "[]",
        "null",
        '"secret-payload"',
        '{"scope":{"clear":true,"clear":false}}',
        '{"impact":{"level":"low"},"impact":{"level":"high"}}',
        '{"business_direction_count":NaN}',
        '{"business_direction_count":Infinity}',
        '{"business_direction_count":-Infinity}',
        '{"business_direction_count":1e9999}',
        r'{"external_side_effects":["\ud800"]}',
        r'{"external_side_effects":["\udfff"]}',
        r'{"\ud800":true}',
    ],
)
def test_invalid_json_rejected_without_echo(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str], raw: str
) -> None:
    repo, source = draft
    source.write_text(raw, encoding="utf-8")
    bef = _artifacts(repo)
    assert _facts(source) == 1
    out = capsys.readouterr()
    assert (
        not out.out
        and out.err
        and "Traceback" not in out.err
        and "secret-payload" not in out.err
        and _artifacts(repo) == bef
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"business_direction_count":2.0}', {"business_direction_count": 2}),
        ('{"external_side_effects":["测试😀"]}', {"external_side_effects": ["测试😀"]}),
        (r'{"external_side_effects":["\ud83d\ude00"]}', {"external_side_effects": ["😀"]}),
    ],
)
def test_valid_finite_numbers_and_unicode(
    draft: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    raw: str,
    expected: dict[str, object],
) -> None:
    repo, source = draft
    source.write_text(raw, encoding="utf-8")
    assert _facts(source) == 0
    rep = _report(capsys)
    assert all(
        rep["after"][k] == v and _task(repo)["decision_units"][0][k] == v
        for k, v in expected.items()
    )


@pytest.mark.parametrize("sep", ["\u0085", "\u2028", "\u2029"])
def test_unicode_actor_and_nel_recovery(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str], sep: str
) -> None:
    repo, source = draft
    actor = f"declarer{sep}suffix"
    assert _facts(source, actor=actor) == 0 and _report(capsys)["applied"] is True
    app = _artifacts(repo)
    assert load_task_record(repo, "TASK-0001").events[-1]["actor"] == actor
    assert (
        main(["status", "TASK-0001", "--format", "json"]) == 0
        and _report(capsys)["current_state"] == "NEW"
    )
    assert (
        _facts(source, actor=actor) == 0
        and _report(capsys)["changed"] is False
        and _artifacts(repo) == app
    )


@pytest.mark.parametrize("interrupted", [False, True])
def test_nel_fact_value_survives_recovery_and_noop(
    draft: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    interrupted: bool,
) -> None:
    repo, source = draft
    val = "测试\u0085😀\u2028line\u2029end"
    source.write_text(json.dumps({"external_side_effects": [val]}), encoding="utf-8")
    if interrupted:
        with monkeypatch.context() as mp:
            mp.setattr(
                task_service,
                "_replace_materialized_task",
                lambda *_a: (_ for _ in ()).throw(OSError("sim")),
            )
            assert _facts(source) == 1
        capsys.readouterr()
        pend = _artifacts(repo)
        assert (
            "task.yaml.next" in pend
            and _facts(source, actor="different") == 1
            and _artifacts(repo) == pend
        )
        capsys.readouterr()
    assert _facts(source) == 0
    rep = _report(capsys)
    assert rep["applied"] is True and rep["recovered"] is interrupted
    app = _artifacts(repo)
    assert load_task_record(repo, "TASK-0001").task["decision_units"][0][
        "external_side_effects"
    ] == [val]
    assert _facts(source) == 0 and _report(capsys)["changed"] is False and _artifacts(repo) == app


@pytest.mark.parametrize("encoding", ["ascii", "gbk", "utf-8"])
def test_unicode_facts_subprocess_encoding(draft: tuple[Path, Path], encoding: str) -> None:
    repo, source = draft
    facts = {**FACTS, "external_side_effects": ["测试😀"]}
    source.write_text(json.dumps(facts, ensure_ascii=False), encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        "PYTHONIOENCODING": encoding,
    }
    cmd = [
        sys.executable,
        "-m",
        "aiflow",
        "facts",
        "TASK-0001",
        "--decision-unit",
        "DU-001",
        "--input",
        str(source),
        "--actor",
        "declarer",
    ]
    bef = {
        "reversibility": "reversible",
        "external_side_effects": [],
        "permission_requirements": [],
    }
    orig, app = _artifacts(repo), {}
    for mode in ("preview", "apply", "noop"):
        res = subprocess.run(
            [*cmd, *(["--dry-run"] if mode == "preview" else [])],
            cwd=repo,
            env=env,
            capture_output=True,
            check=False,
            timeout=10,
        )
        assert res.returncode == 0 and not res.stderr
        assert json.loads(res.stdout.decode(encoding)) == {
            "task_id": "TASK-0001",
            "decision_unit_id": "DU-001",
            "dry_run": mode == "preview",
            "changed": mode != "noop",
            "applied": mode == "apply",
            "recovered": False,
            "before": facts if mode == "noop" else bef,
            "after": facts,
        }
        if mode == "preview":
            assert _artifacts(repo) == orig
        elif mode == "apply":
            app = _artifacts(repo)
        else:
            assert _artifacts(repo) == app


@pytest.mark.parametrize(
    "field",
    [
        "goal",
        "task_id",
        "decision_unit_id",
        "schema_version",
        "inputs",
        "planned_actions",
        "impact_scope",
        "verification_methods",
        "allowed_scope",
        "current_state",
        "subject_commit",
        "unknown",
    ],
)
def test_protected_and_unknown_fields_rejected(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str], field: str
) -> None:
    repo, source = draft
    source.write_text(json.dumps({field: "private-payload"}), encoding="utf-8")
    bef = _artifacts(repo)
    assert _facts(source) == 1
    out = capsys.readouterr()
    assert not out.out and "private-payload" not in out.err and _artifacts(repo) == bef


@pytest.mark.parametrize(
    "value",
    [
        {"scope": {"clear": 1}},
        {"scope": {"clear": True, "extra": False}},
        {"impact": {"level": "invalid"}},
        {"protections": {"dry_run": True}},
        {"verification": {"automatic": True}},
        {"impact_categories": ["ci", "ci"]},
        {"controlled_actions": ["unknown"]},
        {"business_direction_count": 0},
        {"change_characteristics": {"mechanical": True}},
        {"verification_requirements": {"acceptance_required": True}},
        {"reversibility": "unknown"},
        {"external_side_effects": [""]},
        {"permission_requirements": ["undeclared_permission"]},
    ],
)
def test_invalid_semantic_values_preserve_artifacts(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str], value: dict[str, object]
) -> None:
    repo, source = draft
    source.write_text(json.dumps(value), encoding="utf-8")
    bef = _artifacts(repo)
    assert _facts(source) == 1 and not capsys.readouterr().out and _artifacts(repo) == bef


@pytest.mark.parametrize(
    "kind", ["missing", "directory", "invalid_utf8", "missing_unit", "blank_actor"]
)
def test_unreadable_input_and_identity_preserve_artifacts(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    repo, source = draft
    if kind == "missing":
        source = repo / "absent.json"
    elif kind == "directory":
        source = repo
    elif kind == "invalid_utf8":
        source.write_bytes(b"\xff\xfe")
    bef = _artifacts(repo)
    assert (
        _facts(
            source,
            unit="DU-999" if kind == "missing_unit" else "DU-001",
            actor=" " if kind == "blank_actor" else "declarer",
        )
        == 1
    )
    assert not capsys.readouterr().out and _artifacts(repo) == bef


@pytest.mark.parametrize(
    "kind",
    [
        "non_new",
        "frozen",
        "classification",
        "classification_pending",
        "corrupt_events",
        "staged",
        "branch",
        "repository",
        "head",
        "base",
        "subject",
        "other_unit",
        "duplicate_unit",
        "task_contract",
        "task_identity",
    ],
)
def test_ineligible_baseline_or_invalid_task_rejected(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    repo, source = draft
    td = resolve_task_path(repo, "TASK-0001")
    if kind == "non_new":
        transition_task_record(
            repo,
            "TASK-0001",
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
    elif kind in {"classification", "classification_pending"}:
        (td / f"{kind}.json").write_text("{}", encoding="utf-8")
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
    elif kind in {"base", "subject"}:
        _save(repo, {**_task(repo), f"{kind}_commit": "2" * 40})
    elif kind == "task_identity":
        t = _task(repo)
        t["task_id"] = "TASK-0002"
        for u in t["decision_units"]:
            u["task_id"] = "TASK-0002"
        _save(repo, t)
    elif kind == "task_contract":
        _save(repo, {**_task(repo), "goal": ""})
    else:
        t = _task(repo)
        other = deepcopy(t["decision_units"][0])
        if kind == "other_unit":
            other.update(decision_unit_id="DU-002", permission_requirements=["undeclared"])
        t["decision_units"].append(other)
        _save(repo, t)
    bef = _artifacts(repo)
    assert _facts(source) == 1 and not capsys.readouterr().out and _artifacts(repo) == bef


def test_historical_facts_allow_escalation_and_reassessment(
    draft: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, source = draft
    assert _facts(source) == 0
    _report(capsys)
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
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
                "facts reassessed",
                "--next-step",
                "reclassify",
                "--actor",
                "classifier",
            ]
        )
        == 0
    )
    t = _task(repo)
    t["decision_units"][0]["impact_categories"] = ["ci"]
    _save(repo, t)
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
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        and read_task_json(repo, "TASK-0001", "classification.json")["effective_route"] == "REVIEW"
    )
    assert load_task_record(repo, "TASK-0001").task["current_state"] == "WAITING_FOR_SPEC_REVIEW"
    capsys.readouterr()
    bef = _artifacts(repo)
    assert _facts(source) == 1 and not capsys.readouterr().out and _artifacts(repo) == bef
