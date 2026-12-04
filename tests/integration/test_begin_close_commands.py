"""Integration tests for begin, failed retry, and close commands."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from aiflow.cli import main
from aiflow.decision_units import classification_input_digest, parse_decision_units
from aiflow.policy import load_policy_bundle
from aiflow.status_service import summarize_task
from aiflow.storage import atomic_write_json, atomic_write_yaml, read_task_json, resolve_task_path
from aiflow.task_service import freeze_task, load_task_record, transition_task_record
from tests._support import run_git, seed_tree_sha256

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_ID = "123e4567-e89b-42d3-a456-426614174000"
_TEMPLATE: list[tempfile.TemporaryDirectory[str]] = []
_SEED_BASE: Path | None = None
_SEEDS: dict[str, tuple[Path, str]] = {}


def commit_all(repository: Path, message: str) -> None:
    run_git(repository, "add", ".")
    run_git(
        repository,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        message,
    )


def _populate_repository(path: Path) -> Path:
    run_git(path, "init", "-b", "main")
    ai = path / ".ai"
    ai.mkdir()
    for d in ("schemas", "policy", "templates"):
        shutil.copytree(PROJECT_ROOT / ".ai" / d, ai / d)
    (ai / "repository-id").write_text(f"{REPOSITORY_ID}\n", encoding="utf-8")
    (path / "tracked.txt").write_text("initial\n", encoding="utf-8")
    commit_all(path, "initial")
    return path


def create_repository(path: Path) -> Path:
    if not _TEMPLATE:
        tmp = tempfile.TemporaryDirectory(prefix="aiflow-template-", ignore_cleanup_errors=True)
        _populate_repository(Path(tmp.name))
        _TEMPLATE.append(tmp)
    return Path(shutil.copytree(_TEMPLATE[0].name, path, copy_function=shutil.copyfile))


@pytest.fixture(scope="module", autouse=True)
def _begin_close_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _SEED_BASE
    _SEED_BASE = tmp_path_factory.mktemp("begin-close-seeds")
    _SEEDS.clear()
    try:
        yield
        for state, (sp, exp) in _SEEDS.items():
            assert seed_tree_sha256(sp) == exp, f"Seed {state!r} mutated"
    finally:
        _SEEDS.clear()
        _SEED_BASE = None


def start(repository: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(repository)
    assert main(["start", "--objective", "bounded", "--allow", "src/**"]) == 0


def classification(route: str, policy_sha: str = "b" * 64) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "classification_input_sha256": "a" * 64,
        "policy_version": "1.0.0",
        "policy_sha256": policy_sha,
        "base_commit": "1" * 40,
        "subject_commit": "1" * 40,
        "classified_at": "2026-08-20T14:00:00Z",
        "effective_route": route,
        "effective_verification_level": "V1",
        "change_reason": "unchanged",
        "classifications": [
            {
                "decision_unit_id": "DU-001",
                "route": route,
                "verification_level": "V1",
                "rule_id": "TEST-RULE",
                "explanation": "test classification",
                "matched_rules": [
                    {
                        "rule_id": "TEST-RULE",
                        "priority": 1,
                        "route": route,
                        "explanation": "test classification",
                        "predicate_explanations": [],
                    }
                ],
                "explanations": ["test classification"],
                "verification_rule_ids": ["TEST-VERIFICATION"],
                "verification_explanations": ["test verification"],
                "verification_blocking_reasons": [],
                "policy_version": "1.0.0",
                "policy_sha256": policy_sha,
                "classified_at": "2026-08-20T14:00:00Z",
            }
        ],
    }


def make_ready(
    repository: Path, *, route: str = "AUTO", freeze_spec: bool = True, valid_approval: bool = False
) -> None:
    td = repository / ".ai/tasks/TASK-0001"
    transition_task_record(
        repository,
        "TASK-0001",
        target_state="CLASSIFIED",
        event_type="classification_recorded",
        actor="tester",
        payload={},
        satisfied_preconditions={"classification_available"},
    )
    if freeze_spec:
        freeze_task(repository, "TASK-0001", actor="tester")
    pol_sha = load_policy_bundle(repository).sha256
    t = load_task_record(repository, "TASK-0001").task
    cls = classification(route, pol_sha)
    cls.update(
        base_commit=t["base_commit"],
        subject_commit=t["subject_commit"],
        classification_input_sha256=classification_input_digest(t, parse_decision_units(t)),
    )
    atomic_write_json(td / "classification.json", cls)
    apps = (
        [
            {
                "schema_version": "1.0",
                "task_id": "TASK-0001",
                "decision_unit_id": "DU-001",
                "approval_type": "spec",
                "actor": "reviewer",
                "reason": "spec is complete",
                "spec_sha256": hashlib.sha256((td / "spec.md").read_bytes()).hexdigest(),
                "policy_sha256": pol_sha,
                "base_commit": t["base_commit"],
                "subject_commit": t["subject_commit"],
                "approved_at": "2026-08-20T14:00:00Z",
            }
        ]
        if valid_approval
        else []
    )
    atomic_write_json(td / "approvals.json", apps)
    transition_task_record(
        repository,
        "TASK-0001",
        target_state="READY_TO_IMPLEMENT",
        event_type="implementation_ready",
        actor="tester",
        payload={},
        satisfied_preconditions={"classification_route_selected", "spec_frozen"},
    )


def make_failed(repository: Path, payload: dict[str, object]) -> None:
    transition_task_record(
        repository,
        "TASK-0001",
        target_state="VERIFYING",
        event_type="verification_started",
        actor="tester",
        payload={},
        satisfied_preconditions={"implementation_complete"},
    )
    transition_task_record(
        repository,
        "TASK-0001",
        target_state="FAILED",
        event_type="verification_failed",
        actor="tester",
        payload=payload,
        satisfied_preconditions={"verification_failed"},
    )


def make_approved(repository: Path) -> None:
    for tgt, et, pre in [
        ("VERIFYING", "verification_started", {"implementation_complete"}),
        ("VERIFIED", "verification_passed", {"verification_passed"}),
        ("APPROVED_FOR_MERGE", "merge_approved_automatically", {"final_review_not_required"}),
    ]:
        transition_task_record(
            repository,
            "TASK-0001",
            target_state=tgt,
            event_type=et,
            actor="tester",
            payload={},
            satisfied_preconditions=pre,
        )


def close_commit(repository: Path, message: str, *parents: str) -> str:
    tree = run_git(repository, "rev-parse", "HEAD^{tree}")
    pargs = [a for p in parents for a in ("-p", p)]
    return run_git(
        repository,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit-tree",
        tree,
        *pargs,
        "-m",
        message,
    )


def _clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str) -> Path:
    if state not in _SEEDS:
        assert _SEED_BASE is not None
        sr = _SEED_BASE / f"seed-{len(_SEEDS)}" / "repo"
        create_repository(sr)
        with pytest.MonkeyPatch.context() as mp:
            start(sr, mp)
            if state == "ready:AUTO:False:unfrozen":
                make_ready(sr, freeze_spec=False)
            elif state.startswith("ready:"):
                _, route, app = state.split(":")
                make_ready(sr, route=route, valid_approval=(app == "True"))
            elif state in {"implementing:AUTO", "approved:AUTO"}:
                make_ready(sr)
                assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
                if state == "approved:AUTO":
                    make_approved(sr)
        _SEEDS[state] = (sr, seed_tree_sha256(sr))
    repo = tmp_path / "repository"
    shutil.copytree(_SEEDS[state][0], repo, copy_function=shutil.copyfile)
    monkeypatch.chdir(repo)
    return repo


@pytest.mark.parametrize(("route", "with_approval"), [("AUTO", False), ("REVIEW", True)])
def test_begin_ready_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, with_approval: bool
) -> None:
    repo = _clone(tmp_path, monkeypatch, f"ready:{route}:{with_approval}")
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
    rec = load_task_record(repo, "TASK-0001")
    assert (
        rec.task["current_state"] == "IMPLEMENTING"
        and rec.events[-1]["event_type"] == "implementation_started"
    )


def test_begin_accepts_spec_approval_after_subject_sync_and_governance_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _clone(tmp_path, monkeypatch, "ready:REVIEW:True")
    commit_all(repo, "record approved specification")
    t = load_task_record(repo, "TASK-0001").task
    t["subject_commit"] = run_git(repo, "rev-parse", "HEAD")
    atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), t)
    cls = read_task_json(repo, "TASK-0001", "classification.json")
    cls["subject_commit"] = t["subject_commit"]
    cls["classification_input_sha256"] = classification_input_digest(t, parse_decision_units(t))
    atomic_write_json(resolve_task_path(repo, "TASK-0001", "classification.json"), cls)
    ap_path = resolve_task_path(repo, "TASK-0001", "approvals.json")
    ap_before = ap_path.read_bytes()
    s = summarize_task(repo, "TASK-0001")
    assert (
        s.classification == "fresh"
        and s.approvals == "current"
        and s.missing_conditions == ("begin",)
    )
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
    assert (
        load_task_record(repo, "TASK-0001").task["current_state"] == "IMPLEMENTING"
        and ap_path.read_bytes() == ap_before
    )

    r2 = _clone(tmp_path / "gov", monkeypatch, "ready:REVIEW:True")
    commit_all(r2, "record current task governance")
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
    rec2 = load_task_record(r2, "TASK-0001")
    assert (
        rec2.task["subject_commit"] != run_git(r2, "rev-parse", "HEAD")
        and rec2.task["current_state"] == "IMPLEMENTING"
    )


@pytest.mark.parametrize(
    ("field", "rep"),
    [
        ("base_commit", "0" * 40),
        ("policy_sha256", "0" * 64),
        ("spec_sha256", "0" * 64),
        ("base_commit", None),
        ("policy_sha256", None),
        ("spec_sha256", None),
        ("approval_type", "code"),
        ("decision_unit_id", "DU-999"),
    ],
)
def test_begin_rejects_invalid_spec_approval_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    field: str,
    rep: str | None,
) -> None:
    repo = _clone(tmp_path, monkeypatch, "ready:REVIEW:True")
    apps = read_task_json(repo, "TASK-0001", "approvals.json")
    if rep is None:
        apps[0].pop(field)
    else:
        apps[0][field] = rep
    atomic_write_json(resolve_task_path(repo, "TASK-0001", "approvals.json"), apps)
    td = repo / ".ai/tasks/TASK-0001"
    bef = {p: p.read_bytes() for p in td.rglob("*") if p.is_file()}
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 1
    err = capsys.readouterr().err
    assert (
        field
        if rep is None and field in {"policy_sha256", "spec_sha256"}
        else "Required specification approval is missing or stale"
    ) in err
    assert {p: p.read_bytes() for p in td.rglob("*") if p.is_file()} == bef


@pytest.mark.parametrize("valid_first", [False, True])
def test_begin_accepts_current_approval_among_stale_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valid_first: bool
) -> None:
    repo = _clone(tmp_path, monkeypatch, "ready:REVIEW:True")
    valid = read_task_json(repo, "TASK-0001", "approvals.json")[0]
    stale = dict(valid, base_commit="0" * 40)
    path = resolve_task_path(repo, "TASK-0001", "approvals.json")
    atomic_write_json(path, [valid, stale] if valid_first else [stale, valid])
    bef = path.read_bytes()
    assert summarize_task(repo, "TASK-0001").approvals == "current"
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0 and path.read_bytes() == bef


@pytest.mark.parametrize("approve_second", [False, True])
def test_begin_requires_approval_for_each_review_unit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    approve_second: bool,
) -> None:
    repo = _clone(tmp_path, monkeypatch, "started")
    t = load_task_record(repo, "TASK-0001").task
    t["decision_units"].append({**deepcopy(t["decision_units"][0]), "decision_unit_id": "DU-002"})
    atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), t)
    make_ready(repo, route="REVIEW", valid_approval=True)
    cls = read_task_json(repo, "TASK-0001", "classification.json")
    cls["classifications"].append(
        {**deepcopy(cls["classifications"][0]), "decision_unit_id": "DU-002"}
    )
    atomic_write_json(resolve_task_path(repo, "TASK-0001", "classification.json"), cls)
    if approve_second:
        apps = read_task_json(repo, "TASK-0001", "approvals.json")
        apps.append(dict(apps[0], decision_unit_id="DU-002"))
        atomic_write_json(resolve_task_path(repo, "TASK-0001", "approvals.json"), apps)
    bef = load_task_record(repo, "TASK-0001")
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == (0 if approve_second else 1)
    aft = load_task_record(repo, "TASK-0001")
    if approve_second:
        assert (
            aft.task["current_state"] == "IMPLEMENTING"
            and aft.events[-1]["event_type"] == "implementation_started"
        )
    else:
        assert (
            "Required specification approval is missing or stale" in capsys.readouterr().err
            and aft == bef
        )


@pytest.mark.parametrize(
    ("seed", "setup", "needle"),
    [
        ("ready:AUTO:False:unfrozen", "", "frozen"),
        ("ready:REVIEW:False", "", "approval"),
        ("ready:AUTO:False", "dirty", "git context"),
        ("ready:REVIEW:True", "business", "git context"),
        ("ready:REVIEW:True", "other-task", "git context"),
    ],
)
def test_begin_rejects_unready_or_drifted_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    seed: str,
    setup: str,
    needle: str,
) -> None:
    repo = _clone(tmp_path, monkeypatch, seed)
    if setup == "dirty":
        (repo / "tracked.txt").write_text("changed after start\n", encoding="utf-8")
    elif setup == "business":
        (repo / "tracked.txt").write_text("committed business drift\n", encoding="utf-8")
        commit_all(repo, "commit drift")
    elif setup == "other-task":
        other = repo / ".ai/tasks/TASK-9999"
        other.mkdir(parents=True)
        (other / "note.txt").write_text("other task\n", encoding="utf-8")
        commit_all(repo, "other task drift")
    assert (
        main(["begin", "TASK-0001", "--actor", "implementer"]) == 1
        and needle in capsys.readouterr().err.lower()
    )


def test_failed_retry_and_early_close_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _clone(tmp_path, monkeypatch, "implementing:AUTO")
    make_failed(repo, {"summary": "tests failed"})
    assert (
        main(["begin", "TASK-0001", "--actor", "implementer"]) == 1
        and "reason" in capsys.readouterr().err.lower()
    )
    assert (
        main(["begin", "TASK-0001", "--actor", "implementer", "--reason", "Fix the failing test"])
        == 0
    )
    rec = load_task_record(repo, "TASK-0001")
    assert (
        rec.task["current_state"] == "IMPLEMENTING"
        and rec.events[-1]["event_type"] == "implementation_retried"
    )

    r2 = _clone(tmp_path / "early", monkeypatch, "ready:AUTO:False")
    close = [
        "close",
        "TASK-0001",
        "--result",
        "merged",
        "--merge-commit",
        "0" * 40,
        "--actor",
        "closer",
    ]
    assert main(close) == 1
    capsys.readouterr()
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
    make_approved(r2)
    assert main(close) == 1 and "commit" in capsys.readouterr().err.lower()


@pytest.mark.parametrize(
    "marker",
    [
        "scope_expanded",
        "new_dependencies",
        "new_permissions",
        "unverifiable",
        "high_risk_side_effects",
    ],
)
def test_risky_failure_requires_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], marker: str
) -> None:
    repo = _clone(tmp_path, monkeypatch, "implementing:AUTO")
    make_failed(repo, {marker: True})
    assert (
        main(["begin", "TASK-0001", "--actor", "implementer", "--reason", "retry"]) == 1
        and "escalat" in capsys.readouterr().err.lower()
    )


@pytest.mark.parametrize(
    "history",
    [
        "root",
        "ordinary",
        "unrelated-merge",
        "first-parent-only",
        "missing-subject",
        "null-subject",
        "unrelated-base",
        "short-sha",
        "uppercase-sha",
    ],
)
def test_close_rejects_unmerged_candidate_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    history: str,
) -> None:
    repo = _clone(tmp_path, monkeypatch, "approved:AUTO")
    base = run_git(repo, "rev-parse", "HEAD")
    subj, unrel, tgt = (
        close_commit(repo, "cand", base),
        close_commit(repo, "unrel"),
        close_commit(repo, "tgt", base),
    )
    merge = close_commit(repo, "merge", tgt, subj)
    if history == "root":
        merge = base
    elif history == "ordinary":
        merge = subj
    elif history == "unrelated-merge":
        merge = close_commit(repo, "other", tgt, unrel)
    elif history == "first-parent-only":
        merge = close_commit(repo, "first", subj, tgt)
    elif history == "missing-subject":
        subj = "0" * 40
    elif history == "null-subject":
        subj = None
    elif history == "unrelated-base":
        base = unrel
    elif history == "short-sha":
        merge = merge[:12]
    else:
        merge = "A" * 40
    tp = resolve_task_path(repo, "TASK-0001", "task.yaml")
    t = load_task_record(repo, "TASK-0001").task
    t.update(base_commit=base, subject_commit=subj)
    atomic_write_yaml(tp, t)
    bef = {p: p.read_bytes() for p in tp.parent.rglob("*") if p.is_file()}
    hb, bb = run_git(repo, "rev-parse", "HEAD"), run_git(repo, "branch", "--show-current")
    capsys.readouterr()
    assert (
        main(
            [
                "close",
                "TASK-0001",
                "--result",
                "merged",
                "--merge-commit",
                merge,
                "--actor",
                "closer",
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert (
        "merge" in err.lower()
        and str(repo) not in err
        and load_task_record(repo, "TASK-0001").task["current_state"] == "APPROVED_FOR_MERGE"
    )
    assert {p: p.read_bytes() for p in tp.parent.rglob("*") if p.is_file()} == bef
    assert (
        run_git(repo, "rev-parse", "HEAD") == hb and run_git(repo, "branch", "--show-current") == bb
    )


@pytest.mark.parametrize(
    "history",
    ["candidate", "later-governance", "subject-equals-base", "third-parent", "both-parents"],
)
def test_close_records_existing_merge_without_running_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: str
) -> None:
    repo = _clone(tmp_path, monkeypatch, "approved:AUTO")
    base = run_git(repo, "rev-parse", "HEAD")
    subj, tgt = close_commit(repo, "cand", base), close_commit(repo, "tgt", base)
    inc = subj
    if history == "subject-equals-base":
        subj = base
    elif history == "later-governance":
        inc = close_commit(repo, "gov", subj)
    elif history == "both-parents":
        tgt = close_commit(repo, "both", subj)
    parents = (
        [tgt, inc] if history != "third-parent" else [tgt, close_commit(repo, "other", base), inc]
    )
    merge = close_commit(repo, "completed merge", *parents)
    t = load_task_record(repo, "TASK-0001").task
    t["subject_commit"] = subj
    atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), t)
    hb, bb = run_git(repo, "rev-parse", "HEAD"), run_git(repo, "branch", "--show-current")
    assert (
        main(
            [
                "close",
                "TASK-0001",
                "--result",
                "merged",
                "--merge-commit",
                merge,
                "--actor",
                "closer",
            ]
        )
        == 0
    )
    rec = load_task_record(repo, "TASK-0001")
    assert rec.task["current_state"] == "MERGED" and rec.events[-1]["payload"] == {
        "merge_commit": merge,
        "result": "merged",
    }
    assert (
        run_git(repo, "rev-parse", "HEAD") == hb and run_git(repo, "branch", "--show-current") == bb
    )


@pytest.mark.parametrize(
    "failure",
    [
        "git-error",
        "os-error",
        "timeout",
        "nonascii",
        "empty",
        "malformed-parent",
        "mismatched-commit",
        "extra-line",
        "ancestry-error",
        "ancestry-timeout",
    ],
)
def test_close_rejects_unavailable_merge_facts_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    repo = _clone(tmp_path, monkeypatch, "approved:AUTO")
    base = run_git(repo, "rev-parse", "HEAD")
    tgt, inc = close_commit(repo, "tgt", base), close_commit(repo, "inc", base)
    merge = close_commit(repo, "merge", tgt, inc)
    td = resolve_task_path(repo, "TASK-0001")
    bef = {p: p.read_bytes() for p in td.rglob("*") if p.is_file()}
    real_run = subprocess.run
    failed_calls: list[list[str]] = []

    def failing_git(args: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        pq, aq = (
            args[1:5] == ["rev-list", "--parents", "-n", "1"],
            args[1:3] == ["merge-base", "--is-ancestor"],
        )
        if not (
            (failure.startswith("ancestry-") and aq) or (not failure.startswith("ancestry-") and pq)
        ):
            return real_run(args, **kw)
        failed_calls.append(args)
        if failure in {"timeout", "ancestry-timeout"}:
            raise subprocess.TimeoutExpired(args, 10, stderr=b"private git detail")
        if failure in {"os-error", "ancestry-error"}:
            raise OSError("private git detail")
        out = {
            "nonascii": b"\xff",
            "empty": b"",
            "malformed-parent": f"{merge} {tgt} invalid-parent\n".encode(),
            "mismatched-commit": f"{base} {tgt} {inc}\n".encode(),
            "extra-line": f"{merge} {tgt} {inc}\n{merge}\n".encode(),
        }.get(failure, b"")
        return subprocess.CompletedProcess(
            args, 128 if failure == "git-error" else 0, stdout=out, stderr=b"private git detail"
        )

    monkeypatch.setattr(subprocess, "run", failing_git)
    capsys.readouterr()
    assert (
        main(
            [
                "close",
                "TASK-0001",
                "--result",
                "merged",
                "--merge-commit",
                merge,
                "--actor",
                "closer",
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert (
        failed_calls
        and err
        and "private git detail" not in err
        and str(repo) not in err
        and {p: p.read_bytes() for p in td.rglob("*") if p.is_file()} == bef
    )


def test_classify_idempotency_and_command_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _clone(tmp_path, monkeypatch, "started")
    t = load_task_record(repo, "TASK-0001").task
    t["decision_units"][0].update(impact_categories=[], controlled_actions=[])
    atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), t)
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
    rec = load_task_record(repo, "TASK-0001")
    assert (
        rec.task["current_state"] == "BLOCKED"
        and (repo / ".ai/tasks/TASK-0001/classification.json").is_file()
    )
    assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0 and len(
        load_task_record(repo, "TASK-0001").events
    ) == len(rec.events)

    for cmd in ("begin", "close", "classify"):
        with pytest.raises(SystemExit) as caught:
            main([cmd, "--help"])
        assert caught.value.code == 0 and "--actor" in capsys.readouterr().out
