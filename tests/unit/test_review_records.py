"""Structured REVIEW context and immutable record validation tests."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiflow import review_service
from aiflow import scope as scope_mod
from aiflow.contracts import validate_contract
from aiflow.errors import ContractError, StateTransitionError, StorageError
from aiflow.policy import load_policy_bundle
from aiflow.review_service import (
    _committed_diff_summary,
    _stage,
    build_review_context,
    latest_review_assessment,
    latest_review_event_from_log,
    list_review_records,
    record_review,
    resolve_review_finding,
    review_is_approvable,
    validate_review_artifacts,
    validate_review_context,
    validate_review_record,
)
from aiflow.storage import atomic_write_json, atomic_write_yaml
from tests._support import run_git
from tests.e2e.scenario_support import commit_git

HASH, COMMIT = "a" * 64, "b" * 40
REPO_ROOT = Path(__file__).resolve().parents[2]


def _digest(d: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def context(stage: str = "design") -> dict[str, Any]:
    val: dict[str, Any] = {
        "schema_version": "1.0",
        "review_stage": stage,
        "task_id": "TASK-0001",
        "decision_unit_ids": ["DU-001"],
        "repository_id": "b85e5a53-4935-4436-bdbc-c26a241bfae8",
        "branch": "main",
        "base_commit": COMMIT,
        "spec_sha256": HASH,
        "policy_sha256": HASH,
        "classification_input_sha256": HASH,
        "content": {"goal": "review one bounded change"},
    }
    if stage == "implementation":
        val["subject_commit"], val["evidence_sha256"] = COMMIT, HASH
    val["context_sha256"] = _digest(val)
    return val


def record(stage: str = "design", *, outcome: str = "APPROVE") -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "review_id": "REV-0001",
        "revision": 1,
        "task_id": "TASK-0001",
        "review_stage": stage,
        "reviewer": "reviewer",
        "recorded_at": "2026-08-22T12:00:00Z",
        "context_sha256": context(stage)["context_sha256"],
        "outcome": outcome,
        "summary": "bounded review conclusion",
        "findings": [],
    }


def _finding(fid: str, sev: str, *, resolved: bool = False) -> dict[str, Any]:
    val: dict[str, Any] = {
        "finding_id": fid,
        "severity": sev,
        "title": "f",
        "location": {"path": "src/aiflow/review.py", "line": 1},
        "evidence_refs": ["ctx"],
        "status": "resolved" if resolved else "open",
    }
    if resolved:
        val["resolution"] = {
            "reason": "verified fixed",
            "actor": "resolver",
            "resolved_at": "2026-08-22T12:01:00Z",
        }
    return val


def test_context_hash_stages_and_v2_snapshot() -> None:
    first = context()
    validate_review_context(first)
    tampered = deepcopy(first)
    tampered["content"]["goal"] = "different"
    with pytest.raises(ContractError) as err:
        validate_review_context(tampered)
    assert err.value.code == "REVIEW_CONTEXT_HASH_INVALID"
    with pytest.raises(ContractError) as serr:
        _stage("final")
    assert serr.value.code == "REVIEW_STAGE_INVALID"
    design = context()
    design["subject_commit"], design["context_sha256"] = COMMIT, "c" * 64
    assert any(
        "contract constraint failed" in e for e in validate_contract("review-context", design)
    )
    impl = context("implementation")
    impl.pop("evidence_sha256")
    impl["context_sha256"] = "c" * 64
    assert any(
        "required property is missing" in e for e in validate_contract("review-context", impl)
    )
    impl2 = context("implementation")
    impl2["schema_version"] = "2.0"
    impl2.pop("evidence_sha256")
    impl2["verification_snapshot_sha256"] = HASH
    impl2["context_sha256"] = _digest({k: v for k, v in impl2.items() if k != "context_sha256"})
    validate_review_context(impl2)
    impl2["evidence_sha256"] = HASH
    assert any(
        "contract constraint failed" in e for e in validate_contract("review-context", impl2)
    )


def test_committed_diff_summary_numstat_and_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repository"
    repo.mkdir()
    run_git(repo, "init", "-b", "main")
    (repo / "alpha.txt").write_text("one\ntwo\n", encoding="utf-8")
    base = commit_git(repo, "base", "alpha.txt")
    (repo / "alpha.txt").write_text("one\nthree\n", encoding="utf-8")
    (repo / "beta.txt").write_text("new\n", encoding="utf-8")
    (repo / "中文.txt").write_text("unicode\n", encoding="utf-8")
    subj = commit_git(repo, "subject", "alpha.txt", "beta.txt", "中文.txt")
    assert _committed_diff_summary(repo, base, subj) == {
        "changed_paths": ["alpha.txt", "beta.txt", "中文.txt"],
        "files": [
            {"path": "alpha.txt", "additions": 1, "deletions": 1, "binary": False},
            {"path": "beta.txt", "additions": 1, "deletions": 0, "binary": False},
            {"path": "中文.txt", "additions": 1, "deletions": 0, "binary": False},
        ],
        "totals": {"files": 3, "additions": 3, "deletions": 1},
    }
    assert _committed_diff_summary(repo, subj, subj) == {
        "changed_paths": [],
        "files": [],
        "totals": {"files": 0, "additions": 0, "deletions": 0},
    }

    for bad_base, bad_subj in (("not-a-sha", COMMIT), (COMMIT, f"{COMMIT}\n")):
        with pytest.raises(ContractError) as err:
            _committed_diff_summary(tmp_path, bad_base, bad_subj)
        assert err.value.code == "REVIEW_DIFF_INVALID"

    for exc, code in [
        (subprocess.TimeoutExpired(["git"], 10), "REVIEW_DIFF_TIMEOUT"),
        (OSError("unavail"), "REVIEW_DIFF_FAILED"),
    ]:
        monkeypatch.setattr(
            review_service.subprocess, "run", lambda *_a, _e=exc, **_k: (_ for _ in ()).throw(_e)
        )
        with pytest.raises(ContractError) as err:
            _committed_diff_summary(tmp_path, COMMIT, COMMIT)
        assert err.value.code == code
    for out_b, rc, code in [
        (b"", 1, "REVIEW_DIFF_FAILED"),
        (b"\xff\x00", 0, "REVIEW_DIFF_INVALID"),
        (b"1\t0\tno-nul.txt", 0, "REVIEW_DIFF_INVALID"),
        (b"1\t0\ta.txt\x00\x00", 0, "REVIEW_DIFF_INVALID"),
        (b"malformed\x00", 0, "REVIEW_DIFF_INVALID"),
        (b"1\t0\tdir\\bad.txt\x00", 0, "REVIEW_DIFF_INVALID"),
        (b"1\t0\t../escape.txt\x00", 0, "REVIEW_DIFF_INVALID"),
        (b"x\t1\tbad.txt\x00", 0, "REVIEW_DIFF_INVALID"),
    ]:
        monkeypatch.setattr(
            review_service.subprocess,
            "run",
            lambda *_a, _p=subprocess.CompletedProcess(["git"], rc, out_b, b""), **_k: _p,
        )
        with pytest.raises(ContractError) as err:
            _committed_diff_summary(tmp_path, COMMIT, COMMIT)
        assert err.value.code == code

    seen: dict[str, object] = {}

    def _capture_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen["cmd"] = cmd
        seen["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(["git"], 0, b"-\t-\tasset.bin\x00", b"")

    monkeypatch.setattr(review_service.subprocess, "run", _capture_run)
    assert _committed_diff_summary(tmp_path, COMMIT, COMMIT)["files"] == [
        {"path": "asset.bin", "additions": None, "deletions": None, "binary": True}
    ]
    cmd, env = seen["cmd"], seen["env"]
    assert isinstance(cmd, list) and "-z" in cmd and "--ignore-submodules=none" in cmd
    assert cmd[-1] == "--"
    assert isinstance(env, dict)
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert env["GIT_NO_LAZY_FETCH"] == "1"


def test_record_findings_bindings_actor_and_outcomes(tmp_path: Path) -> None:
    cur = context()
    dup = record()
    dup["findings"] = [_finding("RF-001", "low"), _finding("RF-001", "medium")]
    with pytest.raises(ContractError) as e1:
        validate_review_record(dup, cur)
    assert e1.value.code == "REVIEW_FINDING_DUPLICATE"
    blk = record()
    blk["findings"] = [_finding("RF-001", "high")]
    with pytest.raises(ContractError) as e2:
        validate_review_record(blk, cur)
    assert e2.value.code == "REVIEW_FINDING_UNRESOLVED" and not review_is_approvable(blk)
    cur_i, rev = (
        context("implementation"),
        record("implementation", outcome="APPROVE_WITH_CONDITIONS"),
    )
    rev["findings"] = [_finding("RF-001", "critical", resolved=True)]
    validate_review_record(rev, cur_i)
    assert review_is_approvable(rev)
    for field, bad_v in (("context_sha256", "c" * 64), ("task_id", "TASK-0002")):
        bad = {**rev, field: bad_v}
        with pytest.raises(ContractError) as err:
            validate_review_record(bad, cur_i)
        assert err.value.code == "REVIEW_CONTEXT_MISMATCH"
    review_service._validate_findings({"findings": None})
    with pytest.raises(ContractError) as e5:
        review_service.record_review(tmp_path, "TASK-0001", input_path={}, actor=" ")
    assert e5.value.code == "REVIEW_ACTOR_INVALID"
    rc = record(outcome="REQUEST_CHANGES")
    validate_review_record(rc, cur)
    assert not review_is_approvable(rc)

    # Trailing newline rejection in validate_review_context & validate_review_record
    bad_ctx = deepcopy(cur)
    bad_ctx["context_sha256"] = f"{cur['context_sha256']}\n"
    with pytest.raises(ContractError) as err_ctx:
        validate_review_context(bad_ctx)
    assert err_ctx.value.code == "REVIEW_RECORD_INVALID"

    bad_rid = {**record(), "review_id": "REV-0001\n"}
    with pytest.raises(ContractError) as err_rid:
        validate_review_record(bad_rid, cur)
    assert err_rid.value.code == "REVIEW_RECORD_INVALID"

    bad_fid = {**record(), "findings": [_finding("RF-001\n", "low")]}
    with pytest.raises(ContractError) as err_fid:
        validate_review_record(bad_fid, cur)
    assert err_fid.value.code == "REVIEW_RECORD_INVALID"


def _setup_task_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    ai_dir = repo / ".ai"
    shutil.copytree(REPO_ROOT / ".ai/policy", ai_dir / "policy")
    task_dir = ai_dir / "tasks/TASK-0001"
    task_dir.mkdir(parents=True)
    (task_dir / "spec.md").write_text("# Spec\n\n## 验收条件\n\n- pass\n", encoding="utf-8")
    pol = load_policy_bundle(repo)
    fixtures_dir = Path(__file__).resolve().parents[1] / "fixtures/contracts/valid"
    task_doc: dict[str, Any] = json.loads((fixtures_dir / "task.json").read_text(encoding="utf-8"))
    atomic_write_yaml(task_dir / "task.yaml", task_doc)
    init_ev = {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "sequence": 1,
        "from_state": "NEW",
        "to_state": "NEW",
        "event_type": "task_created",
        "actor": "tester",
        "occurred_at": task_doc["created_at"],
        "payload": {},
    }
    (task_dir / "events.jsonl").write_text(
        json.dumps(init_ev, sort_keys=True) + "\n", encoding="utf-8"
    )
    from aiflow.classification_service import _stable_input
    from aiflow.decision_units import parse_decision_units

    cls_doc: dict[str, Any] = json.loads(
        (fixtures_dir / "classification.json").read_text(encoding="utf-8")
    )
    cls_doc.update(
        policy_version=pol.policy_version,
        policy_sha256=pol.sha256,
        base_commit=task_doc["base_commit"],
        subject_commit=task_doc["base_commit"],
        classification_input_sha256=_stable_input(task_doc, parse_decision_units(task_doc)),
    )
    for item in cls_doc["classifications"]:
        item["policy_version"] = pol.policy_version
        item["policy_sha256"] = pol.sha256
    atomic_write_json(task_dir / "classification.json", cls_doc)
    return repo


def _snapshot(root: Path) -> dict[Path, bytes]:
    return {p.relative_to(root): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _make_review_payload(
    ctx: Mapping[str, Any],
    *,
    rid: str = "REV-0001",
    outcome: str = "APPROVE",
    findings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "review_id": rid,
        "revision": 1,
        "task_id": "TASK-0001",
        "review_stage": ctx["review_stage"],
        "reviewer": "reviewer",
        "recorded_at": "2026-08-22T12:00:00Z",
        "context_sha256": ctx["context_sha256"],
        "outcome": outcome,
        "summary": "review summary",
        "findings": findings if findings is not None else [],
    }


def _fake_reparse_lstat(target_name: str):
    real_lstat = os.lstat

    def _lstat(p: os.PathLike[str] | str) -> object:
        if Path(p).name == target_name:
            return SimpleNamespace(
                st_mode=stat.S_IFLNK | 0o777,
                st_nlink=1,
                st_file_attributes=0,
                st_reparse_tag=0,
            )
        return real_lstat(p)

    return _lstat


def test_review_ledger_hardlink_symlink_and_task_next_zero_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _setup_task_repo(tmp_path)
    task_dir = repo / ".ai/tasks/TASK-0001"
    ctx = build_review_context(repo, "TASK-0001", "design")
    p1 = _make_review_payload(ctx, rid="REV-0001", findings=[_finding("RF-001", "low")])

    # Hardlinked spec.md rejected by build_review_context
    spec_alias = tmp_path / "spec-alias.md"
    os.link(task_dir / "spec.md", spec_alias)
    with pytest.raises(ContractError) as err:
        build_review_context(repo, "TASK-0001", "design")
    assert err.value.code == "SCOPE_PATH_ESCAPE"
    spec_alias.unlink()

    # Symlinked governance directory rejected by build_review_context
    real_lstat = os.lstat
    monkeypatch.setattr(scope_mod.os, "lstat", _fake_reparse_lstat("TASK-0001"))
    with pytest.raises(ContractError) as err:
        build_review_context(repo, "TASK-0001", "design")
    assert err.value.code == "SCOPE_PATH_ESCAPE"
    monkeypatch.setattr(scope_mod.os, "lstat", real_lstat)

    # Hardlinked events.jsonl rejected by record_review with zero writes to both aliases
    ev_alias = tmp_path / "events-alias.jsonl"
    os.link(task_dir / "events.jsonl", ev_alias)
    before_repo = _snapshot(repo)
    before_alias = ev_alias.read_bytes()
    with pytest.raises(ContractError) as err:
        record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")
    assert err.value.code == "SCOPE_PATH_ESCAPE"
    assert _snapshot(repo) == before_repo and ev_alias.read_bytes() == before_alias
    ev_alias.unlink()

    # Pending regular task.yaml.next rejected by record_review with STATE_MATERIALIZATION_MISMATCH
    next_file = task_dir / "task.yaml.next"
    next_file.write_text("pending: true\n", encoding="utf-8")
    before_repo = _snapshot(repo)
    with pytest.raises(StateTransitionError) as serr:
        record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")
    assert serr.value.code == "STATE_MATERIALIZATION_MISMATCH"
    assert _snapshot(repo) == before_repo

    # Symlink task.yaml.next rejected by record_review with SCOPE_PATH_ESCAPE
    monkeypatch.setattr(scope_mod.os, "lstat", _fake_reparse_lstat("task.yaml.next"))
    with pytest.raises(ContractError) as err:
        record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")
    assert err.value.code == "SCOPE_PATH_ESCAPE"
    assert _snapshot(repo) == before_repo
    monkeypatch.setattr(scope_mod.os, "lstat", real_lstat)
    next_file.unlink()

    # Record REV-0001 cleanly, then test resolve_review_finding ledger preflights
    res = record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")
    assert res.event_recorded is True

    os.link(task_dir / "events.jsonl", ev_alias)
    before_repo = _snapshot(repo)
    before_alias = ev_alias.read_bytes()
    with pytest.raises(ContractError) as err:
        resolve_review_finding(
            repo,
            "TASK-0001",
            review_id="REV-0001",
            finding_id="RF-001",
            reason="fixed",
            actor="dev",
        )
    assert err.value.code == "SCOPE_PATH_ESCAPE"
    assert _snapshot(repo) == before_repo and ev_alias.read_bytes() == before_alias
    ev_alias.unlink()

    next_file.write_text("pending: true\n", encoding="utf-8")
    before_repo = _snapshot(repo)
    with pytest.raises(StateTransitionError) as serr:
        resolve_review_finding(
            repo,
            "TASK-0001",
            review_id="REV-0001",
            finding_id="RF-001",
            reason="fixed",
            actor="dev",
        )
    assert serr.value.code == "STATE_MATERIALIZATION_MISMATCH"
    assert _snapshot(repo) == before_repo
    monkeypatch.setattr(scope_mod.os, "lstat", _fake_reparse_lstat("task.yaml.next"))
    with pytest.raises(ContractError) as err:
        resolve_review_finding(
            repo,
            "TASK-0001",
            review_id="REV-0001",
            finding_id="RF-001",
            reason="fixed",
            actor="dev",
        )
    assert err.value.code == "SCOPE_PATH_ESCAPE"
    assert _snapshot(repo) == before_repo


def test_review_superseded_resolution_pending_and_cross_stage_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _setup_task_repo(tmp_path)
    task_dir = repo / ".ai/tasks/TASK-0001"
    ctx = build_review_context(repo, "TASK-0001", "design")

    # REV-0005 RF-001: A (APPROVE + open low) then B (REQUEST_CHANGES + open high)
    rec_a = _make_review_payload(
        ctx, rid="REV-0001", outcome="APPROVE", findings=[_finding("RF-001", "low")]
    )
    rec_b = _make_review_payload(
        ctx, rid="REV-0002", outcome="REQUEST_CHANGES", findings=[_finding("RF-002", "high")]
    )
    record_review(repo, "TASK-0001", input_path=rec_a, actor="reviewer")
    record_review(repo, "TASK-0001", input_path=rec_b, actor="reviewer")

    # Attempting to resolve open finding on superseded A fails with REVIEW_RECORD_STALE (zero write)
    before = _snapshot(repo)
    with pytest.raises(ContractError) as err:
        resolve_review_finding(
            repo, "TASK-0001", review_id="REV-0001", finding_id="RF-001", reason="fix", actor="dev"
        )
    assert err.value.code == "REVIEW_RECORD_STALE"
    assert _snapshot(repo) == before

    # latest_review_event_from_log & latest_review_assessment select B (REQUEST_CHANGES)
    events = [
        json.loads(line)
        for line in (task_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert latest_review_event_from_log(events, "design") == ("REV-0002", 1)
    # Historical TASK-0028 pattern: resolution on older A after B does not displace B
    hist_events = [
        *events,
        {
            "event_type": "review_finding_resolved",
            "payload": {"review_id": "REV-0001", "revision": 2, "finding_id": "RF-001"},
        },
    ]
    assert latest_review_event_from_log(hist_events, "design") == ("REV-0002", 1)
    with pytest.raises(ContractError) as err:
        latest_review_assessment(repo, "TASK-0001", "design")
    assert err.value.code == "REVIEW_OUTCOME_NOT_APPROVABLE"

    # REV-0005 RF-003: tampering B's event review_stage fails before stage filtering
    ev_path = task_dir / "events.jsonl"
    orig_ev_bytes = ev_path.read_bytes()
    tampered_events = deepcopy(events)
    tampered_events[-1]["payload"]["review_stage"] = "implementation"
    ev_path.write_text(
        "\n".join(json.dumps(e, sort_keys=True) for e in tampered_events) + "\n", encoding="utf-8"
    )
    with pytest.raises(ContractError) as err:
        latest_review_assessment(repo, "TASK-0001", "design")
    assert err.value.code == "REVIEW_CONTEXT_MISMATCH"
    ev_path.write_bytes(orig_ev_bytes)

    # REV-0005 RF-002: pending unregistered r1 blocks competing ops until exact retry
    rec_c = _make_review_payload(ctx, rid="REV-0003", outcome="APPROVE", findings=[])
    orig_record_ev = review_service.record_task_event
    monkeypatch.setattr(
        review_service,
        "record_task_event",
        lambda *_a, **_k: (_ for _ in ()).throw(StorageError("boom", code="STORAGE_WRITE_FAILED")),
    )
    with pytest.raises(StorageError):
        record_review(repo, "TASK-0001", input_path=rec_c, actor="reviewer")
    monkeypatch.setattr(review_service, "record_task_event", orig_record_ev)

    before = _snapshot(repo)
    rec_d = _make_review_payload(ctx, rid="REV-0004", outcome="APPROVE", findings=[])
    with pytest.raises(ContractError) as err:
        record_review(repo, "TASK-0001", input_path=rec_d, actor="reviewer")
    assert err.value.code == "REVIEW_IMMUTABLE_CONFLICT"
    assert _snapshot(repo) == before

    with pytest.raises(ContractError) as err:
        resolve_review_finding(
            repo, "TASK-0001", review_id="REV-0002", finding_id="RF-002", reason="fix", actor="dev"
        )
    assert err.value.code == "REVIEW_IMMUTABLE_CONFLICT"
    assert _snapshot(repo) == before

    with pytest.raises(ContractError) as err:
        latest_review_assessment(repo, "TASK-0001", "design")
    assert err.value.code == "REVIEW_IMMUTABLE_CONFLICT"

    # Exact retry recovers REV-0003
    recovered = record_review(repo, "TASK-0001", input_path=rec_c, actor="reviewer")
    assert recovered.event_recorded is True
    assert latest_review_assessment(repo, "TASK-0001", "design").record["review_id"] == "REV-0003"


def test_review_id_regex_replay_missing_r1_and_dual_target_preflight(tmp_path: Path) -> None:
    repo = _setup_task_repo(tmp_path)
    task_dir = repo / ".ai/tasks/TASK-0001"
    ctx = build_review_context(repo, "TASK-0001", "design")
    digest = str(ctx["context_sha256"])

    # REV-0002 RF-006 & REV-0005 RF-004: wildcards & trailing newlines rejected with zero writes
    before = _snapshot(repo)
    for bad_payload in (
        _make_review_payload(ctx, rid="REV-*"),
        _make_review_payload(ctx, rid="REV-0001\n"),
        _make_review_payload(ctx, rid="REV-0001", findings=[_finding("RF-001\n", "low")]),
    ):
        with pytest.raises(ContractError) as err:
            record_review(repo, "TASK-0001", input_path=bad_payload, actor="reviewer")
        assert err.value.code == "REVIEW_RECORD_INVALID"
        assert _snapshot(repo) == before

    for bad_rid, bad_fid in (
        ("REV-*", "RF-001"),
        ("REV-0001\n", "RF-001"),
        ("REV-0001", "RF-001\n"),
    ):
        with pytest.raises(ContractError) as err:
            resolve_review_finding(
                repo, "TASK-0001", review_id=bad_rid, finding_id=bad_fid, reason="r", actor="dev"
            )
        assert err.value.code == "REVIEW_RECORD_INVALID"
        assert _snapshot(repo) == before

    # REV-0002 RF-004: dual-target preflight rejects conflict/corrupt rev without writing ctx
    p1 = _make_review_payload(ctx, rid="REV-0001")
    rev_file = task_dir / "reviews/REV-0001-r0001.json"
    rev_file.parent.mkdir(parents=True, exist_ok=True)
    rev_file.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(StorageError) as serr:
        record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")
    assert serr.value.code == "REVIEW_STORAGE_INVALID"
    assert not (task_dir / "review-contexts" / f"{digest}.json").exists()

    atomic_write_json(rev_file, {**p1, "summary": "different"})
    with pytest.raises(ContractError) as err:
        record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")
    assert err.value.code == "REVIEW_IMMUTABLE_CONFLICT"
    assert not (task_dir / "review-contexts" / f"{digest}.json").exists()
    rev_file.unlink()

    # Record cleanly, then exact replay is idempotent
    res1 = record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")
    assert res1.event_recorded is True
    res2 = record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")
    assert res2.event_recorded is False

    # REV-0006 RF-001 & REV-0003 RF-001: replay with missing r1/ctx -> REVIEW_IMMUTABLE_CONFLICT
    r1_bytes = rev_file.read_bytes()
    rev_file.unlink()
    before = _snapshot(repo)
    with pytest.raises(ContractError) as err:
        record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")
    assert err.value.code == "REVIEW_IMMUTABLE_CONFLICT"
    assert _snapshot(repo) == before
    rev_file.write_bytes(r1_bytes)

    ctx_file = task_dir / "review-contexts" / f"{digest}.json"
    ctx_bytes = ctx_file.read_bytes()
    ctx_file.unlink()
    before = _snapshot(repo)
    with pytest.raises(ContractError) as err:
        record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")
    assert err.value.code == "REVIEW_IMMUTABLE_CONFLICT"
    assert _snapshot(repo) == before
    ctx_file.write_bytes(ctx_bytes)


def test_review_chain_resolution_dedup_malformed_events_and_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _setup_task_repo(tmp_path)
    task_dir = repo / ".ai/tasks/TASK-0001"
    ctx = build_review_context(repo, "TASK-0001", "design")
    digest = str(ctx["context_sha256"])

    # Record review with one open low finding and one already-resolved low finding
    p1 = _make_review_payload(
        ctx,
        rid="REV-0001",
        outcome="APPROVE",
        findings=[_finding("RF-001", "low"), _finding("RF-002", "low", resolved=True)],
    )
    record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")

    # Unregistered review_id in resolve_review_finding -> REVIEW_CONTEXT_MISMATCH
    with pytest.raises(ContractError) as err:
        resolve_review_finding(
            repo, "TASK-0001", review_id="REV-9999", finding_id="RF-001", reason="fix", actor="dev"
        )
    assert err.value.code == "REVIEW_CONTEXT_MISMATCH"

    # Retrying finding resolved in r1 appends zero events
    before = _snapshot(repo)
    res_r1 = resolve_review_finding(
        repo,
        "TASK-0001",
        review_id="REV-0001",
        finding_id="RF-002",
        reason="verified fixed",
        actor="resolver",
    )
    assert res_r1.event_recorded is False and _snapshot(repo) == before

    # Resolve RF-001 -> r2, then retry -> zero event appends (REV-0004 RF-001)
    res_open = resolve_review_finding(
        repo, "TASK-0001", review_id="REV-0001", finding_id="RF-001", reason="fixed", actor="dev"
    )
    assert res_open.event_recorded is True and res_open.record["revision"] == 2
    before = _snapshot(repo)
    res_dup = resolve_review_finding(
        repo, "TASK-0001", review_id="REV-0001", finding_id="RF-001", reason="fixed", actor="dev"
    )
    assert res_dup.event_recorded is False and _snapshot(repo) == before

    # Tail-only missing-event repair succeeds when event was lost
    ev_path = task_dir / "events.jsonl"
    ev_lines = ev_path.read_text(encoding="utf-8").splitlines()
    ev_path.write_text("\n".join(ev_lines[:-1]) + "\n", encoding="utf-8")
    # While r2 is unlogged, competing same-stage record_review is blocked
    with pytest.raises(ContractError) as err:
        record_review(
            repo,
            "TASK-0001",
            input_path=_make_review_payload(ctx, rid="REV-0002"),
            actor="reviewer",
        )
    assert err.value.code == "REVIEW_IMMUTABLE_CONFLICT"
    repaired = resolve_review_finding(
        repo, "TASK-0001", review_id="REV-0001", finding_id="RF-001", reason="fixed", actor="dev"
    )
    assert repaired.event_recorded is True

    # Validate artifacts & list_review_records pass on clean chain
    validate_review_artifacts(repo, "TASK-0001")
    assert len(list_review_records(repo, "TASK-0001", stage="design")) == 1

    # REV-0004 RF-002: tampering r2 outcome or summary or missing r1 -> REVIEW_RECORD_INVALID
    r2_path = task_dir / "reviews/REV-0001-r0002.json"
    r2_orig = r2_path.read_bytes()
    r2_doc = json.loads(r2_orig.decode("utf-8"))
    r2_doc["outcome"] = "REQUEST_CHANGES"
    atomic_write_json(r2_path, r2_doc)
    for fn in (
        lambda: list_review_records(repo, "TASK-0001"),
        lambda: validate_review_artifacts(repo, "TASK-0001"),
        lambda: latest_review_assessment(repo, "TASK-0001", "design"),
        lambda: resolve_review_finding(
            repo,
            "TASK-0001",
            review_id="REV-0001",
            finding_id="RF-001",
            reason="fixed",
            actor="dev",
        ),
    ):
        with pytest.raises(ContractError) as err:
            fn()
        assert err.value.code == "REVIEW_RECORD_INVALID"
    r2_path.write_bytes(r2_orig)

    # Missing r1 -> REVIEW_RECORD_INVALID
    r1_path = task_dir / "reviews/REV-0001-r0001.json"
    r1_orig = r1_path.read_bytes()
    r1_path.unlink()
    with pytest.raises(ContractError) as err:
        list_review_records(repo, "TASK-0001")
    assert err.value.code == "REVIEW_RECORD_INVALID"
    with pytest.raises(ContractError) as err:
        validate_review_artifacts(repo, "TASK-0001")
    assert err.value.code == "REVIEW_RECORD_INVALID"
    r1_path.write_bytes(r1_orig)

    # REV-0002 RF-003: tampered context content -> REVIEW_CONTEXT_HASH_INVALID
    ctx_path = task_dir / "review-contexts" / f"{digest}.json"
    ctx_orig = ctx_path.read_bytes()
    tampered_ctx = json.loads(ctx_orig.decode("utf-8"))
    tampered_ctx["content"]["goal"] = "tampered"
    atomic_write_json(ctx_path, tampered_ctx)
    with pytest.raises(ContractError) as err:
        latest_review_assessment(repo, "TASK-0001", "design")
    assert err.value.code == "REVIEW_CONTEXT_HASH_INVALID"
    ctx_path.write_bytes(ctx_orig)

    # Hardlinked review file rejected by list_review_records
    r1_alias = tmp_path / "r1-alias.json"
    os.link(r1_path, r1_alias)
    with pytest.raises(ContractError) as err:
        list_review_records(repo, "TASK-0001")
    assert err.value.code == "SCOPE_PATH_ESCAPE"
    r1_alias.unlink()

    # Wrong task_id or filename rejected by list_review_records
    bad_name = task_dir / "reviews/REV-0001-r0099.json"
    bad_name.write_bytes(r1_orig)
    with pytest.raises(ContractError) as err:
        list_review_records(repo, "TASK-0001")
    assert err.value.code == "REVIEW_RECORD_INVALID"
    bad_name.unlink()

    # REV-0004 RF-003: malformed events rejected strictly (preserving custom strict_code)
    valid_rec_ev = {
        "event_type": "review_recorded",
        "payload": {
            "review_id": "REV-0001",
            "revision": 1,
            "review_stage": "design",
            "context_sha256": HASH,
        },
    }
    bad_logs = [
        [
            valid_rec_ev,
            {
                "event_type": "review_recorded",
                "payload": {
                    "review_id": "REV-0002",
                    "revision": "1",
                    "review_stage": "design",
                    "context_sha256": HASH,
                },
            },
        ],
        [
            valid_rec_ev,
            {
                "event_type": "review_recorded",
                "payload": {
                    "review_id": "REV-0001",
                    "revision": 1,
                    "review_stage": "design",
                    "context_sha256": HASH,
                },
            },
        ],
        [
            {
                "event_type": "review_finding_resolved",
                "payload": {"review_id": "REV-0001", "revision": 2, "finding_id": "RF-001"},
            }
        ],
        [
            valid_rec_ev,
            {
                "event_type": "review_finding_resolved",
                "payload": {"review_id": "REV-0001", "revision": 3, "finding_id": "RF-001"},
            },
        ],
        [
            valid_rec_ev,
            {
                "event_type": "review_finding_resolved",
                "payload": {"review_id": "REV-0001", "revision": 2, "finding_id": "RF-001\n"},
            },
        ],
        [
            valid_rec_ev,
            {
                "event_type": "review_finding_resolved",
                "payload": {"review_id": "REV-0001", "revision": 2, "finding_id": "RF-001"},
            },
            {
                "event_type": "review_finding_resolved",
                "payload": {"review_id": "REV-0001", "revision": 3, "finding_id": "RF-001"},
            },
        ],
    ]
    for bad_log in bad_logs:
        with pytest.raises(ContractError) as err:
            latest_review_event_from_log(bad_log, "design")
        assert err.value.code == "REVIEW_RECORD_INVALID"
        with pytest.raises(ContractError) as err_strict:
            latest_review_event_from_log(bad_log, "design", strict_code="APPROVAL_RECOVERY_INVALID")
        assert err_strict.value.code == "APPROVAL_RECOVERY_INVALID"


def test_rev0008_hardening_scandir_r2_tamper_bool_context_wildcard_and_multi_res(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _setup_task_repo(tmp_path)
    task_dir = repo / ".ai/tasks/TASK-0001"
    ctx = build_review_context(repo, "TASK-0001", "design")
    digest = str(ctx["context_sha256"])

    # RF-008: wildcard context_sha256 fails with REVIEW_RECORD_INVALID (not schema error)
    bad_ctx = dict(ctx)
    bad_ctx["context_sha256"] = "*" * 64
    with pytest.raises(ContractError) as werr:
        validate_review_context(bad_ctx)
    assert werr.value.code == "REVIEW_RECORD_INVALID"

    # RF-005: two resolutions at r2 and r3, newer REQUEST_CHANGES, then retry r2 finding
    p1 = _make_review_payload(
        ctx,
        rid="REV-0001",
        outcome="APPROVE",
        findings=[_finding("RF-001", "low"), _finding("RF-002", "low")],
    )
    record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")
    r2 = resolve_review_finding(
        repo, "TASK-0001", review_id="REV-0001", finding_id="RF-001", reason="fix1", actor="dev"
    )
    r3 = resolve_review_finding(
        repo, "TASK-0001", review_id="REV-0001", finding_id="RF-002", reason="fix2", actor="dev"
    )
    assert r2.record["revision"] == 2 and r3.record["revision"] == 3

    # RF-002: tampering logged r2 summary blocks competing same-stage record_review before writes
    r2_path = task_dir / "reviews/REV-0001-r0002.json"
    r2_orig = r2_path.read_bytes()
    r2_tampered = json.loads(r2_orig.decode("utf-8"))
    r2_tampered["summary"] = "tampered summary"
    atomic_write_json(r2_path, r2_tampered)
    before = _snapshot(repo)
    with pytest.raises(ContractError) as t_err:
        record_review(
            repo,
            "TASK-0001",
            input_path=_make_review_payload(ctx, rid="REV-0002", outcome="REQUEST_CHANGES"),
            actor="reviewer",
        )
    assert t_err.value.code == "REVIEW_RECORD_INVALID"
    assert _snapshot(repo) == before
    r2_path.write_bytes(r2_orig)

    # Register newer REQUEST_CHANGES (REV-0002), then retry RF-001 (resolved at r2)
    record_review(
        repo,
        "TASK-0001",
        input_path=_make_review_payload(
            ctx, rid="REV-0002", outcome="REQUEST_CHANGES", findings=[_finding("RF-001", "high")]
        ),
        actor="reviewer",
    )
    before = _snapshot(repo)
    retry = resolve_review_finding(
        repo, "TASK-0001", review_id="REV-0001", finding_id="RF-001", reason="fix1", actor="dev"
    )
    assert retry.event_recorded is False
    assert _snapshot(repo) == before
    with pytest.raises(ContractError) as rej_err:
        latest_review_assessment(repo, "TASK-0001", "design")
    assert rej_err.value.code == "REVIEW_OUTCOME_NOT_APPROVABLE"

    # RF-001: PermissionError during os.scandir with a pending unregistered r1 must not silently
    # treat the directory as empty or register a competing review.
    pending_r1 = _make_review_payload(ctx, rid="REV-0003", outcome="APPROVE")
    atomic_write_json(task_dir / "reviews/REV-0003-r0001.json", pending_r1)
    before = _snapshot(repo)
    real_scandir = review_service.os.scandir

    def _deny_reviews_scandir(path: os.PathLike[str] | str) -> Any:
        if Path(path) == task_dir / "reviews":
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(review_service.os, "scandir", _deny_reviews_scandir)
    for fn in (
        lambda: record_review(
            repo,
            "TASK-0001",
            input_path=_make_review_payload(ctx, rid="REV-0004", outcome="APPROVE"),
            actor="reviewer",
        ),
        lambda: list_review_records(repo, "TASK-0001"),
        lambda: validate_review_artifacts(repo, "TASK-0001"),
    ):
        with pytest.raises(ContractError) as p_err:
            fn()
        assert p_err.value.code == "REVIEW_STORAGE_INVALID"
    monkeypatch.undo()
    assert _snapshot(repo) == before
    (task_dir / "reviews/REV-0003-r0001.json").unlink()

    # RF-003: existing unreferenced context with numeric 0 for boolean fails preflight before write
    ctx_path = task_dir / "review-contexts" / f"{digest}.json"
    fake_ctx_target = task_dir / "review-contexts" / "tmp-bool.json"
    atomic_write_json(fake_ctx_target, {"binary": 0})
    with pytest.raises(ContractError) as b_err:
        review_service._preflight_immutable_target(
            fake_ctx_target, {"binary": False}, validate_context=False
        )
    assert b_err.value.code == "REVIEW_IMMUTABLE_CONFLICT"
    fake_ctx_target.unlink()
    # Also verify validate_context=True rejects a tampered saved context before reuse
    corrupted = dict(ctx)
    corrupted["content"] = dict(ctx["content"], goal="corrupted")
    ctx_orig = ctx_path.read_bytes()
    atomic_write_json(ctx_path, corrupted)
    before = _snapshot(repo)
    with pytest.raises(ContractError) as vc_err:
        record_review(
            repo,
            "TASK-0001",
            input_path=_make_review_payload(ctx, rid="REV-0005", outcome="APPROVE"),
            actor="reviewer",
        )
    assert vc_err.value.code == "REVIEW_CONTEXT_HASH_INVALID"
    assert _snapshot(repo) == before
    ctx_path.write_bytes(ctx_orig)


def test_rev0009_case_aliases_swapped_resolutions_and_lone_surrogate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _setup_task_repo(tmp_path)
    task_dir = repo / ".ai/tasks/TASK-0001"
    ctx = build_review_context(repo, "TASK-0001", "design")
    digest = str(ctx["context_sha256"])

    # Record REV-0001 (APPROVE) with two open low findings + one already-resolved low finding
    p1 = _make_review_payload(
        ctx,
        rid="REV-0001",
        outcome="APPROVE",
        findings=[
            _finding("RF-001", "low"),
            _finding("RF-002", "low"),
            _finding("RF-003", "low", resolved=True),
        ],
    )
    record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")

    # REV-0009 RF-001: simulated Windows case-alias listing REV-0008-r0001.JSON blocks writes
    # and assessment instead of being skipped by case-sensitive filtering.
    pending_path = task_dir / "reviews/REV-0008-r0001.json"
    atomic_write_json(
        pending_path,
        _make_review_payload(
            ctx, rid="REV-0008", outcome="REQUEST_CHANGES", findings=[_finding("RF-001", "high")]
        ),
    )
    before = _snapshot(repo)
    real_scandir = review_service.os.scandir

    class _AliasScandir:
        def __init__(self, target: Path, from_name: str, to_name: str) -> None:
            self._inner = real_scandir(target)
            self._from = from_name
            self._to = to_name

        def __enter__(self) -> list[Any]:
            entries = self._inner.__enter__()
            return [
                type("E", (), {"name": self._to if e.name == self._from else e.name})()
                for e in entries
            ]

        def __exit__(self, *args: object) -> None:
            self._inner.__exit__(*args)

    def _alias_reviews(path: os.PathLike[str] | str) -> Any:
        if Path(path) == task_dir / "reviews":
            return _AliasScandir(Path(path), "REV-0008-r0001.json", "REV-0008-r0001.JSON")
        return real_scandir(path)

    monkeypatch.setattr(review_service.os, "scandir", _alias_reviews)
    for fn in (
        lambda: record_review(
            repo,
            "TASK-0001",
            input_path=_make_review_payload(ctx, rid="REV-0008", outcome="APPROVE"),
            actor="reviewer",
        ),
        lambda: record_review(
            repo,
            "TASK-0001",
            input_path=_make_review_payload(ctx, rid="REV-0009", outcome="APPROVE"),
            actor="reviewer",
        ),
        lambda: latest_review_assessment(repo, "TASK-0001", "design"),
        lambda: list_review_records(repo, "TASK-0001"),
        lambda: validate_review_artifacts(repo, "TASK-0001"),
    ):
        with pytest.raises(ContractError) as alias_err:
            fn()
        assert alias_err.value.code == "REVIEW_RECORD_INVALID"
    monkeypatch.undo()
    assert _snapshot(repo) == before
    pending_path.unlink()

    # Context case alias <digest>.JSON is also rejected before reuse/read
    def _alias_ctx(path: os.PathLike[str] | str) -> Any:
        if Path(path) == task_dir / "review-contexts":
            return _AliasScandir(Path(path), f"{digest}.json", f"{digest}.JSON")
        return real_scandir(path)

    before = _snapshot(repo)
    monkeypatch.setattr(review_service.os, "scandir", _alias_ctx)
    with pytest.raises(ContractError) as ctx_alias_err:
        record_review(
            repo,
            "TASK-0001",
            input_path=_make_review_payload(ctx, rid="REV-0009", outcome="APPROVE"),
            actor="reviewer",
        )
    assert ctx_alias_err.value.code == "REVIEW_CONTEXT_HASH_INVALID"
    with pytest.raises(ContractError) as ctx_assess_err:
        latest_review_assessment(repo, "TASK-0001", "design")
    assert ctx_assess_err.value.code == "REVIEW_CONTEXT_HASH_INVALID"
    monkeypatch.undo()
    assert _snapshot(repo) == before

    # REV-0009 RF-002: swapping logged finding_ids between r2 and r3 makes exact retry return
    # REVIEW_IMMUTABLE_CONFLICT (spec.md line 72), while global checks still return INVALID.
    resolve_review_finding(
        repo, "TASK-0001", review_id="REV-0001", finding_id="RF-001", reason="fix1", actor="dev"
    )
    resolve_review_finding(
        repo, "TASK-0001", review_id="REV-0001", finding_id="RF-002", reason="fix2", actor="dev"
    )
    ev_path = task_dir / "events.jsonl"
    ev_orig = ev_path.read_bytes()
    swapped_lines: list[str] = []
    for raw_line in ev_orig.decode("utf-8").splitlines():
        ev = json.loads(raw_line)
        if ev.get("event_type") == "review_finding_resolved":
            pl = ev["payload"]
            if pl.get("revision") == 2:
                pl["finding_id"] = "RF-002"
            elif pl.get("revision") == 3:
                pl["finding_id"] = "RF-001"
        swapped_lines.append(json.dumps(ev, sort_keys=True))
    ev_path.write_text("\n".join(swapped_lines) + "\n", encoding="utf-8")
    before = _snapshot(repo)
    with pytest.raises(ContractError) as swap_retry:
        resolve_review_finding(
            repo, "TASK-0001", review_id="REV-0001", finding_id="RF-001", reason="fix1", actor="dev"
        )
    assert swap_retry.value.code == "REVIEW_IMMUTABLE_CONFLICT"
    with pytest.raises(ContractError) as swap_r1:
        resolve_review_finding(
            repo,
            "TASK-0001",
            review_id="REV-0001",
            finding_id="RF-003",
            reason="verified fixed",
            actor="resolver",
        )
    assert swap_r1.value.code == "REVIEW_RECORD_INVALID"
    with pytest.raises(ContractError) as swap_assess:
        latest_review_assessment(repo, "TASK-0001", "design")
    assert swap_assess.value.code == "REVIEW_RECORD_INVALID"
    assert _snapshot(repo) == before
    ev_path.write_bytes(ev_orig)

    # REV-0009 RF-003: escaped lone surrogate in existing r1 summary maps to REVIEW_STORAGE_INVALID
    r1_path = task_dir / "reviews/REV-0001-r0001.json"
    r1_orig = r1_path.read_bytes()
    orig_summary = json.loads(r1_orig.decode("utf-8"))["summary"]
    r1_text = r1_orig.decode("utf-8").replace(
        f'"summary": {json.dumps(orig_summary)}', '"summary": "bad\\ud800"'
    )
    assert "\\ud800" in r1_text
    r1_path.write_text(r1_text, encoding="utf-8")
    before = _snapshot(repo)
    with pytest.raises(ContractError) as sur_err:
        record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")
    assert sur_err.value.code == "REVIEW_STORAGE_INVALID"
    assert _snapshot(repo) == before
    r1_path.write_bytes(r1_orig)


def test_rev0010_real_case_alias_surrogate_reads_candidate_and_huge_int(tmp_path: Path) -> None:
    repo = _setup_task_repo(tmp_path / "main_repo")
    task_dir = repo / ".ai/tasks/TASK-0001"
    ctx = build_review_context(repo, "TASK-0001", "design")
    digest = str(ctx["context_sha256"])

    p1 = _make_review_payload(
        ctx, rid="REV-0001", outcome="APPROVE", findings=[_finding("RF-001", "low")]
    )
    record_review(repo, "TASK-0001", input_path=p1, actor="reviewer")

    # RF-001: actual on-disk rename to <digest>.JSON (Windows Path.resolve() restores stored case)
    ctx_path = task_dir / "review-contexts" / f"{digest}.json"
    upper_ctx_path = ctx_path.with_name(f"{digest}.JSON")
    ctx_path.rename(upper_ctx_path)
    before = _snapshot(repo)
    for fn in (
        lambda: latest_review_assessment(repo, "TASK-0001", "design"),
        lambda: record_review(
            repo,
            "TASK-0001",
            input_path=_make_review_payload(ctx, rid="REV-0009", outcome="APPROVE"),
            actor="reviewer",
        ),
        lambda: validate_review_artifacts(repo, "TASK-0001"),
    ):
        with pytest.raises(ContractError) as err:
            fn()
        assert err.value.code == "REVIEW_CONTEXT_HASH_INVALID"
    assert _snapshot(repo) == before
    upper_ctx_path.rename(ctx_path)

    # RF-002: escaped lone surrogate in logged r1 summary rejected by all read/write/approval paths
    r1_path = task_dir / "reviews/REV-0001-r0001.json"
    r1_orig = r1_path.read_bytes()
    orig_summary = json.loads(r1_orig.decode("utf-8"))["summary"]
    sur_text = r1_orig.decode("utf-8").replace(
        f'"summary": {json.dumps(orig_summary)}', '"summary": "bad\\ud800"'
    )
    assert "\\ud800" in sur_text
    r1_path.write_text(sur_text, encoding="utf-8")
    before = _snapshot(repo)
    for fn in (
        lambda: latest_review_assessment(repo, "TASK-0001", "design"),
        lambda: record_review(
            repo,
            "TASK-0001",
            input_path=_make_review_payload(ctx, rid="REV-0009", outcome="APPROVE"),
            actor="reviewer",
        ),
        lambda: resolve_review_finding(
            repo, "TASK-0001", review_id="REV-0001", finding_id="RF-001", reason="fix", actor="dev"
        ),
        lambda: list_review_records(repo, "TASK-0001"),
        lambda: validate_review_artifacts(repo, "TASK-0001"),
    ):
        with pytest.raises(ContractError) as err:
            fn()
        assert err.value.code == "REVIEW_STORAGE_INVALID"
    assert _snapshot(repo) == before
    r1_path.write_bytes(r1_orig)

    # RF-004: 5,000-digit integer in existing r1 maps ValueError to REVIEW_STORAGE_INVALID,
    # while non-UTF-8 bytes still preserve STORAGE_READ_FAILED.
    huge_text = r1_orig.decode("utf-8").replace('"revision": 1', f'"revision": {"9" * 5000}')
    r1_path.write_text(huge_text, encoding="utf-8")
    before = _snapshot(repo)
    for fn in (
        lambda: record_review(repo, "TASK-0001", input_path=p1, actor="reviewer"),
        lambda: list_review_records(repo, "TASK-0001"),
        lambda: validate_review_artifacts(repo, "TASK-0001"),
        lambda: latest_review_assessment(repo, "TASK-0001", "design"),
    ):
        with pytest.raises(ContractError) as err:
            fn()
        assert err.value.code == "REVIEW_STORAGE_INVALID"
    assert _snapshot(repo) == before
    r1_path.write_bytes(b"\xff\xfe")
    with pytest.raises(StorageError) as non_utf8_err:
        list_review_records(repo, "TASK-0001")
    assert non_utf8_err.value.code == "STORAGE_READ_FAILED"
    r1_path.write_bytes(r1_orig)

    # RF-003: candidate lone surrogate fails before either context or r1 file is written
    fresh_repo = _setup_task_repo(tmp_path / "fresh_repo")
    fresh_task_dir = fresh_repo / ".ai/tasks/TASK-0001"
    fresh_ctx = build_review_context(fresh_repo, "TASK-0001", "design")
    fresh_digest = str(fresh_ctx["context_sha256"])
    bad_cand = _make_review_payload(fresh_ctx, rid="REV-0001", outcome="APPROVE")
    bad_cand["summary"] = "bad\ud800"
    before_fresh = _snapshot(fresh_repo)
    with pytest.raises(ContractError) as cand_err:
        record_review(fresh_repo, "TASK-0001", input_path=bad_cand, actor="reviewer")
    assert cand_err.value.code == "REVIEW_RECORD_INVALID"
    assert not (fresh_task_dir / "review-contexts" / f"{fresh_digest}.json").exists()
    assert not (fresh_task_dir / "reviews/REV-0001-r0001.json").exists()
    assert _snapshot(fresh_repo) == before_fresh
