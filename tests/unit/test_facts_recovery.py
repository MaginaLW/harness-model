"""Bounded risk-facts persistence failures and exact recovery contracts."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_git_context import create_repository

from aiflow import task_service
from aiflow.cli import main
from aiflow.errors import AiflowError, StorageError
from aiflow.facts_service import record_risk_facts
from aiflow.state import create_record_event
from aiflow.storage import atomic_write_yaml, resolve_task_path
from aiflow.task_service import load_task_record, read_task_record_strict
from tests._support import seed_tree_sha256

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DECLARATION = {"scope": {"clear": True}, "impact_categories": [], "controlled_actions": []}


@pytest.fixture(scope="module")
def draft_seed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    repo = create_repository(tmp_path_factory.mktemp("facts-rec-seed") / "repository")
    for name in ("schemas", "policy", "templates"):
        shutil.copytree(PROJECT_ROOT / ".ai" / name, repo / ".ai" / name)
    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(repo)
        assert main(["start", "--objective", "bounded facts", "--allow", "src/**"]) == 0
    path = resolve_task_path(repo, "TASK-0001", "task.yaml")
    task = yaml.safe_load(path.read_text(encoding="utf-8"))
    second = deepcopy(task["decision_units"][0])
    second["decision_unit_id"] = "DU-002"
    task["decision_units"].append(second)
    atomic_write_yaml(path, task)
    (repo / "facts.json").write_text(json.dumps(DECLARATION), encoding="utf-8")
    exp = seed_tree_sha256(repo)
    yield repo
    assert seed_tree_sha256(repo) == exp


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


def _apply(
    draft: tuple[Path, Path],
    *,
    actor: str = "declarer",
    unit: str = "DU-001",
    preview: bool = False,
) -> dict[str, Any]:
    return record_risk_facts(
        draft[0],
        "TASK-0001",
        decision_unit_id=unit,
        input_path=draft[1],
        actor=actor,
        dry_run=preview,
    )


def _artifacts(repo: Path) -> dict[str, bytes]:
    d = resolve_task_path(repo, "TASK-0001")
    return {p.relative_to(d).as_posix(): p.read_bytes() for p in d.rglob("*") if p.is_file()}


def _interrupt(draft: tuple[Path, Path], mp: pytest.MonkeyPatch) -> None:
    orig = task_service._replace_materialized_task
    mp.setattr(
        task_service,
        "_replace_materialized_task",
        lambda *_a: (_ for _ in ()).throw(OSError("sim")),
    )
    with pytest.raises(StorageError):
        _apply(draft)
    mp.setattr(task_service, "_replace_materialized_task", orig)


@pytest.mark.parametrize("equivalent_input", [None, "format", "unchanged_field"])
def test_exact_recovery_preserves_original_event_actor_and_timestamp(
    draft: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, equivalent_input: str | None
) -> None:
    repo, src = draft
    before = _artifacts(repo)
    _interrupt(draft, monkeypatch)
    interrupted = _artifacts(repo)
    assert interrupted["task.yaml"] == before["task.yaml"] and "task.yaml.next" in interrupted
    evs = [json.loads(ln) for ln in interrupted["events.jsonl"].splitlines()]
    assert len(evs) == 2 and evs[-1]["event_type"] == "risk_facts_recorded"
    if equivalent_input == "format":
        src.write_text(json.dumps(DECLARATION, indent=2, sort_keys=True), encoding="utf-8")
    elif equivalent_input == "unchanged_field":
        src.write_text(json.dumps({**DECLARATION, "reversibility": "reversible"}), encoding="utf-8")
    reps, orig = [], task_service._replace_materialized_task
    monkeypatch.setattr(
        task_service, "_replace_materialized_task", lambda s, t: (reps.append((s, t)), orig(s, t))
    )
    res = _apply(draft)
    recovered = _artifacts(repo)
    assert res["changed"] is res["applied"] is res["recovered"] is True and len(reps) == 1
    assert (
        "task.yaml.next" not in recovered
        and recovered["events.jsonl"] == interrupted["events.jsonl"]
    )
    assert recovered["task.yaml"] == interrupted["task.yaml.next"]
    rec = read_task_record_strict(repo, "TASK-0001")
    assert (
        rec.task["updated_at"] == evs[-1]["occurred_at"] and rec.events[-1]["actor"] == "declarer"
    )
    noop = _apply(draft)
    assert (
        noop["changed"] is noop["applied"] is noop["recovered"] is False
        and _artifacts(repo) == recovered
    )


@pytest.mark.parametrize("failure", ["before", "partial", "after_complete"])
def test_uncertain_append_failures(
    draft: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    repo, _ = draft
    before = _artifacts(repo)
    orig = task_service._append_event

    def fail(path: Path, event: dict[str, Any]) -> None:
        if failure == "partial":
            with path.open("ab") as s:
                s.write(b'{"incomplete":')
        elif failure == "after_complete":
            orig(path, event)
        raise StorageError("uncertain", code="STATE_EVENT_APPEND_FAILED")

    monkeypatch.setattr(task_service, "_append_event", fail)
    with pytest.raises(StorageError):
        _apply(draft)
    monkeypatch.setattr(task_service, "_append_event", orig)
    interrupted = _artifacts(repo)
    assert interrupted["task.yaml"] == before["task.yaml"] and "task.yaml.next" in interrupted
    assert interrupted["events.jsonl"].startswith(before["events.jsonl"])
    if failure == "after_complete":
        assert (
            _apply(draft)["recovered"] is True
            and _artifacts(repo)["events.jsonl"] == interrupted["events.jsonl"]
        )
    else:
        assert (
            (interrupted["events.jsonl"] == before["events.jsonl"])
            if failure == "before"
            else interrupted["events.jsonl"].endswith(b'{"incomplete":')
        )
        with pytest.raises(AiflowError):
            _apply(draft)
        assert _artifacts(repo) == interrupted


@pytest.mark.parametrize("unlink_next", [False, True])
@pytest.mark.parametrize("reader", ["strict", "repairing", "classify", "facts"])
def test_pending_and_unapplied_facts_block_other_readers(
    draft: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    unlink_next: bool,
    reader: str,
) -> None:
    repo, _ = draft
    _interrupt(draft, monkeypatch)
    if unlink_next:
        resolve_task_path(repo, "TASK-0001", "task.yaml.next").unlink()
    before = _artifacts(repo)
    if reader == "classify":
        assert (
            main(["classify", "TASK-0001", "--actor", "classifier"]) == 1
            and not capsys.readouterr().out
        )
    else:
        with pytest.raises(AiflowError):
            if reader == "strict":
                read_task_record_strict(repo, "TASK-0001")
            elif reader == "repairing":
                load_task_record(repo, "TASK-0001")
            else:
                _apply(draft, preview=(not unlink_next))
    assert _artifacts(repo) == before


@pytest.mark.parametrize(
    "mismatch",
    [
        "input",
        "actor",
        "unit",
        "staged_goal",
        "other_unit",
        "timestamp",
        "raw_goal",
        "invalid_staged",
        "event_actor",
        "event_before",
        "event_after",
        "event_task",
    ],
)
def test_recovery_refuses_mismatched_metadata(
    draft: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, mismatch: str
) -> None:
    repo, src = draft
    _interrupt(draft, monkeypatch)
    d = resolve_task_path(repo, "TASK-0001")
    if mismatch == "input":
        src.write_text('{"scope":{"clear":false}}', encoding="utf-8")
    elif mismatch in {"staged_goal", "other_unit", "timestamp", "raw_goal", "invalid_staged"}:
        p = d / ("task.yaml" if mismatch == "raw_goal" else "task.yaml.next")
        t = yaml.safe_load(p.read_text(encoding="utf-8"))
        if mismatch in {"staged_goal", "raw_goal"}:
            t["goal"] = "changed"
        elif mismatch == "other_unit":
            t["decision_units"][1]["goal"] = "changed"
        elif mismatch == "timestamp":
            t["updated_at"] = "2026-01-01T00:00:00Z"
        else:
            t["unknown"] = True
        atomic_write_yaml(p, t)
    elif mismatch.startswith("event_"):
        ep = d / "events.jsonl"
        evs = [json.loads(ln) for ln in ep.read_text(encoding="utf-8").splitlines()]
        if mismatch == "event_actor":
            evs[-1]["actor"] = "other"
        elif mismatch == "event_before":
            evs[-1]["payload"]["before"]["reversibility"] = "irreversible"
        elif mismatch == "event_after":
            evs[-1]["payload"]["after"]["scope"]["clear"] = False
        else:
            evs[-1]["task_id"] = "TASK-0002"
        ep.write_text("".join(json.dumps(e) + "\n" for e in evs), encoding="utf-8")
    before = _artifacts(repo)
    with pytest.raises(AiflowError):
        _apply(
            draft,
            actor="other" if mismatch == "actor" else "declarer",
            unit="DU-002" if mismatch == "unit" else "DU-001",
        )
    assert _artifacts(repo) == before


def test_retryable_recovery_compatibility_sync_guard_and_utf8(
    draft: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = draft
    before = _artifacts(repo)
    strict = read_task_record_strict(repo, "TASK-0001")
    assert (
        strict == load_task_record(repo, "TASK-0001")
        and len(strict.events) == 1
        and strict.task["current_state"] == "NEW"
    )
    assert _artifacts(repo) == before

    _interrupt(draft, monkeypatch)
    mid = _artifacts(repo)
    orig = task_service._replace_materialized_task
    monkeypatch.setattr(
        task_service,
        "_replace_materialized_task",
        lambda *_a: (_ for _ in ()).throw(OSError("retry")),
    )
    with pytest.raises(StorageError):
        _apply(draft)
    assert _artifacts(repo) == mid
    monkeypatch.setattr(task_service, "_replace_materialized_task", orig)
    assert (
        _apply(draft)["recovered"] is True
        and _artifacts(repo)["events.jsonl"] == mid["events.jsonl"]
    )

    _apply(draft, actor="审阅者", unit="DU-002")
    raw = resolve_task_path(repo, "TASK-0001", "events.jsonl").read_bytes()
    assert raw == b"".join(
        (json.dumps(json.loads(ln), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        for ln in raw.splitlines()
    )

    tp = resolve_task_path(repo, "TASK-0001", "task.yaml")
    t = yaml.safe_load(tp.read_text(encoding="utf-8"))
    t["decision_units"][0]["scope"]["clear"] = False
    atomic_write_yaml(tp, t)
    b_unmat = _artifacts(repo)
    for r in (read_task_record_strict, load_task_record):
        with pytest.raises(AiflowError):
            r(repo, "TASK-0001")
    assert _artifacts(repo) == b_unmat

    ev = create_record_event(
        t,
        event_type="subject_commit_synchronized",
        actor="sync",
        payload={
            "old_subject_commit": t["subject_commit"],
            "new_subject_commit": "2" * 40,
            "base_commit": t["base_commit"],
            "repository_id": t["repository_id"],
            "branch": t["branch"],
        },
        sequence=4,
    )
    d = resolve_task_path(repo, "TASK-0001")
    atomic_write_yaml(
        d / "task.yaml.next", {**t, "subject_commit": "2" * 40, "updated_at": ev["occurred_at"]}
    )
    task_service._append_event(d / "events.jsonl", ev)
    b_sync, reps = _artifacts(repo), []
    monkeypatch.setattr(task_service, "_replace_materialized_task", lambda *a: reps.append(a))
    with pytest.raises(AiflowError):
        load_task_record(repo, "TASK-0001")
    assert reps == [] and _artifacts(repo) == b_sync
