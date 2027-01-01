"""Integration tests for deterministic, read-only local and CI Gate decisions."""

from __future__ import annotations

import atexit
import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_approve_command import _record_review, review_package
from test_begin_close_commands import create_repository, make_ready, run_git, start
from test_governance_paths import _auto_unit
from test_verify_command import _plan

from aiflow import gate as gate_service
from aiflow import verification_service
from aiflow.cli import main
from aiflow.mutation_evidence import TargetedMutationFacts
from aiflow.review_service import resolve_review_finding
from aiflow.storage import (
    atomic_write_json,
    atomic_write_yaml,
    read_task_json,
    read_task_yaml,
    resolve_task_path,
)
from aiflow.task_service import freeze_task, load_task_record, transition_task_record
from tests._support import OwnedTempDir, seed_tree_sha256
from tests.e2e.scenario_support import record_review_doc

_GATE_SEED_BASE_DIR: Path | None = None
_GATE_SEED_ENTRIES: dict[tuple[bool, str | None], tuple[Path, str]] = {}
_GATE_FALLBACK_TEMPDIRS: list[OwnedTempDir] = []
_GATE_ATEXIT = False


def _clear_gate_fallback_caches() -> None:
    _GATE_SEED_ENTRIES.clear()


def _cleanup_fallback(*, force: bool = False) -> bool:
    if not force and os.environ.get("AIFLOW_KEEP_TEST_TEMP") == "1":
        return True
    remaining: list[OwnedTempDir] = []
    while _GATE_FALLBACK_TEMPDIRS:
        td = _GATE_FALLBACK_TEMPDIRS.pop()
        if not td.cleanup(force=force) and td.is_still_owned():
            remaining.append(td)
    if remaining:
        _GATE_FALLBACK_TEMPDIRS.extend(reversed(remaining))
        return False
    return True


@pytest.fixture(scope="module", autouse=True)
def _gate_module_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _GATE_SEED_BASE_DIR
    _GATE_SEED_BASE_DIR = tmp_path_factory.mktemp("gate-cmd-seeds")
    _GATE_SEED_ENTRIES.clear()
    try:
        yield
        for key, (seed_path, expected) in _GATE_SEED_ENTRIES.items():
            assert seed_tree_sha256(seed_path) == expected, f"Gate module seed {key!r} mutated"
    finally:
        _GATE_SEED_ENTRIES.clear()
        _GATE_SEED_BASE_DIR = None


def _build_gate_seed(
    repository: Path,
    *,
    review_level: str | None,
    implementation_path: str | None,
    unit_ids: tuple[str, ...] = ("DU-001",),
) -> Path:
    create_repository(repository)
    with pytest.MonkeyPatch.context() as mp:
        start(repository, mp)
        task = read_task_yaml(repository, "TASK-0001", "task.yaml", contract_name="task")
        assert isinstance(task, dict)
        unit = _auto_unit("TASK-0001")
        if review_level:
            unit["impact"] = {"level": "medium"}
        if review_level == "V1":
            unit["change_characteristics"].update(
                {"mechanical": False, "behavior_changed": True, "code_modified": True}
            )
        task["decision_units"] = [{**unit, "decision_unit_id": uid} for uid in unit_ids]
        atomic_write_yaml(resolve_task_path(repository, "TASK-0001", "task.yaml"), task)
        if review_level:
            assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
            assert main(["freeze", "TASK-0001", "--actor", "author"]) == 0
            record_review_doc(repository, stage="design", review_id="REV-9000")
            assert (
                main(["approve", "TASK-0001", "--type", "spec", "--actor", "r", "--reason", "ok"])
                == 0
            )
        else:
            make_ready(repository)
            cls = read_task_json(
                repository, "TASK-0001", "classification.json", contract_name="classification"
            )
            assert isinstance(cls, dict)
            cls["effective_verification_level"] = cls["classifications"][0][
                "verification_level"
            ] = "V0"
            atomic_write_json(
                resolve_task_path(repository, "TASK-0001", "classification.json"), cls
            )
        assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
        if implementation_path is not None:
            impl = repository / implementation_path
            impl.parent.mkdir(parents=True, exist_ok=True)
            impl.write_text("implemented\n", encoding="utf-8")
            run_git(repository, "add", implementation_path)
            run_git(
                repository,
                "-c",
                "user.name=AI Flow Tests",
                "-c",
                "user.email=aiflow@example.invalid",
                "commit",
                "-m",
                "impl",
            )
        mp.setattr(verification_service, "parse_verification_plan", _plan())
        assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    return repository


def _get_gate_seed(review: bool, implementation_path: str | None) -> Path:
    global _GATE_ATEXIT
    key = (review, implementation_path)
    if key in _GATE_SEED_ENTRIES:
        return _GATE_SEED_ENTRIES[key][0]
    if _GATE_SEED_BASE_DIR is None:
        td = OwnedTempDir(prefix="gate-cmd-seeds-", on_cleanup=_clear_gate_fallback_caches)
        _GATE_FALLBACK_TEMPDIRS.append(td)
        if not _GATE_ATEXIT:
            atexit.register(_cleanup_fallback)
            _GATE_ATEXIT = True
        base = Path(td.name)
    else:
        base = _GATE_SEED_BASE_DIR
    seed_repo = base / f"seed-{len(_GATE_SEED_ENTRIES)}" / "repository"
    _build_gate_seed(
        seed_repo, review_level="V1" if review else None, implementation_path=implementation_path
    )
    _GATE_SEED_ENTRIES[key] = (seed_repo, seed_tree_sha256(seed_repo))
    return seed_repo


def _prepare_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    review: bool = False,
    implementation_path: str | None = None,
) -> Path:
    repository = tmp_path / "repository"
    shutil.copytree(
        _get_gate_seed(bool(review), implementation_path), repository, copy_function=shutil.copyfile
    )
    monkeypatch.chdir(repository)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    return repository


def _gate_json(
    capsys: pytest.CaptureFixture[str], expected_rc: int, *extra: str
) -> dict[str, object]:
    capsys.readouterr()
    assert main(["gate", "TASK-0001", *extra, "--format", "json"]) == expected_rc
    data = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert isinstance(data, dict)
    return data


def test_auto_gate_repeatable_and_scope_or_ancestry_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _prepare_gate(tmp_path / "clean", monkeypatch)
    paths = [
        resolve_task_path(repo, "TASK-0001", n)
        for n in ("task.yaml", "events.jsonl", "approvals.json", "evidence.json")
    ]
    before = {p: p.read_bytes() for p in paths}
    first, second = _gate_json(capsys, 0), _gate_json(capsys, 0)
    assert (
        first == second and first["passed"] is True and before == {p: p.read_bytes() for p in paths}
    )

    (repo / "tracked.txt").write_text("new tail\n", encoding="utf-8")
    run_git(repo, "add", "tracked.txt")
    run_git(
        repo,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        "outside tail",
    )
    assert "GATE_SCOPE_CHANGED" in _gate_json(capsys, 2)["reason_codes"]  # type: ignore[operator]

    _prepare_gate(
        tmp_path / "subj", monkeypatch, implementation_path="src/outside-decision-unit.py"
    )
    assert "GATE_SCOPE_CHANGED" in _gate_json(capsys, 2)["reason_codes"]  # type: ignore[operator]

    monkeypatch.setattr(gate_service, "commits_are_ancestral", lambda *_a, **_k: False)
    assert "GATE_REPOSITORY_CHANGED" in _gate_json(capsys, 2)["reason_codes"]  # type: ignore[operator]


def test_review_and_action_approval_gate_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _prepare_gate(tmp_path, monkeypatch, review=True)
    assert "GATE_CODE_APPROVAL_STALE" in _gate_json(capsys, 2)["reason_codes"]  # type: ignore[operator]
    task = load_task_record(repo, "TASK-0001").task
    ap = tmp_path / "action.json"
    ap.write_text(
        json.dumps(
            {
                "decision_unit_id": "DU-001",
                "action_type": "notify",
                "target": "issue-1",
                "parameter_summary": "n",
                "subject_commit": task["subject_commit"],
                "conditions": ["reviewed"],
                "expires_at": "2099-01-01T00:00:00Z",
                "single_use": True,
            }
        ),
        encoding="utf-8",
    )
    assert (
        main(
            [
                "approve",
                "TASK-0001",
                "--type",
                "action",
                "--action-file",
                str(ap),
                "--actor",
                "r",
                "--reason",
                "n",
            ]
        )
        == 0
    )
    assert "GATE_CODE_APPROVAL_STALE" in _gate_json(capsys, 2)["reason_codes"]  # type: ignore[operator]

    resolve_task_path(repo, "TASK-0001", "review-package.md").write_text(
        review_package(), encoding="utf-8"
    )
    _record_review(repo, tmp_path, stage="implementation", review_id="REV-9001")
    assert (
        main(["approve", "TASK-0001", "--type", "code", "--actor", "r", "--reason", "approved"])
        == 0
    )
    assert _gate_json(capsys, 0)["passed"] is True


def test_v0_review_requires_exact_approval_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tid = "TASK-0001"
    repo = _build_gate_seed(tmp_path / "repository", review_level="V0", implementation_path=None)
    monkeypatch.chdir(repo)
    resolve_task_path(repo, tid, "review-package.md").write_text(review_package(), encoding="utf-8")
    record_review_doc(
        repo,
        stage="implementation",
        review_id="REV-0001",
        outcome="APPROVE_WITH_CONDITIONS",
        findings=[
            {
                "finding_id": "RF-001",
                "severity": "low",
                "status": "open",
                "title": "Clarify result",
                "location": {"path": "spec.md"},
                "evidence_refs": ["spec.md"],
            }
        ],
    )
    assert main(["approve", tid, "--type", "code", "--actor", "r", "--reason", "ok"]) == 0
    assert _gate_json(capsys, 0)["verification_level"] == "V0"
    # Exercise absent and malformed references without editing the ledger on disk.
    with monkeypatch.context() as mp:
        record = load_task_record(repo, tid)
        mp.setattr(gate_service, "read_task_record_strict", lambda *_: record)
        payload = record.events[-1]["payload"]
        ref = payload.pop("structured_review")
        assert _gate_json(capsys, 2)["reason_codes"] == ["GATE_CODE_APPROVAL_STALE"]
        payload["structured_review"] = {**ref, "revision": True}
        assert _gate_json(capsys, 2)["reason_codes"] == ["GATE_CODE_APPROVAL_STALE"]
        payload["structured_review"] = {**ref, "context_sha256": "0" * 64}
        assert _gate_json(capsys, 2)["reason_codes"] == ["GATE_CODE_APPROVAL_STALE"]
        payload["structured_review"] = ref
        app = payload["approvals"][0]
        for bad in ([], [{**app, "decision_unit_id": "DU-002"}], [{**app, "reason": "other"}]):
            payload["approvals"] = bad
            assert _gate_json(capsys, 2)["reason_codes"] == ["GATE_CODE_APPROVAL_STALE"]
        payload["approvals"] = [{**app, "approved_at": "2026-01-01T00:00:00Z"}]
        assert _gate_json(capsys, 0)["passed"] is True
        # An event cannot grant approval for a review that had not yet been registered.
        prior, approval = record.events[-2:]
        later = dict(
            prior,
            sequence=approval["sequence"],
            from_state="APPROVED_FOR_MERGE",
            to_state="APPROVED_FOR_MERGE",
        )
        reordered = (*record.events[:-2], dict(approval, sequence=prior["sequence"]), later)
        mp.setattr(
            gate_service,
            "read_task_record_strict",
            lambda *_: SimpleNamespace(task=record.task, events=reordered),
        )
        assert _gate_json(capsys, 2)["reason_codes"] == ["GATE_CODE_APPROVAL_STALE"]
    # Resolving a low finding preserves the approvable outcome but changes the bound revision.
    resolve_review_finding(
        repo, tid, review_id="REV-0001", finding_id="RF-001", actor="reviewer", reason="Clarified"
    )
    assert _gate_json(capsys, 2)["reason_codes"] == ["GATE_CODE_APPROVAL_STALE"]


def test_gate_binds_co_matched_ask_to_its_decision_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for answered_unit, directory, expected_ask_missing in [
        ("DU-002", "wrong-answer", True),
        ("DU-001", "correct-answer", False),
    ]:
        repo = create_repository(tmp_path / directory)
        start(repo, monkeypatch)
        task = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
        assert isinstance(task, dict)
        co = {**_auto_unit("TASK-0001"), "business_direction_count": 2, "impact_categories": ["ci"]}
        pr = {**_auto_unit("TASK-0001"), "decision_unit_id": "DU-002", "impact_categories": ["ci"]}
        task["decision_units"] = [co, pr]
        atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), task)
        assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        cls = read_task_json(
            repo, "TASK-0001", "classification.json", contract_name="classification"
        )
        assert isinstance(cls, dict) and cls["classifications"][0]["route"] == "REVIEW"
        assert {e["decision_unit_id"] for e in cls["classifications"]} == {"DU-001", "DU-002"}
        assert any(r["route"] == "ASK" for r in cls["classifications"][0]["matched_rules"])
        freeze_task(repo, "TASK-0001", actor="specifier", allow_waiting_for_ask=True)
        frozen = load_task_record(repo, "TASK-0001").task
        transition_task_record(
            repo,
            "TASK-0001",
            target_state="WAITING_FOR_SPEC_REVIEW",
            event_type="ask_answered",
            actor="fixture",
            payload={
                "options": {"decision_unit_id": answered_unit},
                "specification_sha256": frozen["frozen_spec_sha256"],
                "policy_sha256": cls["policy_sha256"],
                "classification_input_sha256": cls["classification_input_sha256"],
            },
            satisfied_preconditions={"answer_recorded", "spec_frozen"},
        )
        reasons = _gate_json(capsys, 2)["reason_codes"]
        assert isinstance(reasons, list) and "GATE_CLASSIFICATION_STALE" not in reasons
        assert ("GATE_ASK_UNANSWERED" in reasons) is expected_ask_missing


@pytest.mark.parametrize("malformed", [[], None])
def test_gate_rejects_malformed_persisted_matched_rules_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    malformed: object,
) -> None:
    repo = _prepare_gate(tmp_path, monkeypatch, review=True)
    path = resolve_task_path(repo, "TASK-0001", "classification.json")
    cls = read_task_json(repo, "TASK-0001", "classification.json")
    assert isinstance(cls, dict)
    entry = cls["classifications"][0]
    entry.pop("matched_rules") if malformed is None else entry.__setitem__(
        "matched_rules", malformed
    )
    atomic_write_json(path, cls)
    paths = [
        resolve_task_path(repo, "TASK-0001", n)
        for n in (
            "task.yaml",
            "events.jsonl",
            "approvals.json",
            "evidence.json",
            "classification.json",
        )
    ]
    before = {p: p.read_bytes() for p in paths}
    capsys.readouterr()
    assert main(["gate", "TASK-0001", "--format", "json"]) == 1 and before == {
        p: p.read_bytes() for p in paths
    }


def test_ci_gate_external_evidence_v2_design_review_and_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare_gate(tmp_path, monkeypatch)
    ci_dir = tmp_path / "gate-ci"
    ci_dir.mkdir()
    external = ci_dir / "evidence.json"
    assert (
        main(
            ["verify", "TASK-0001", "--ci", "--ci-run-dir", str(ci_dir), "--output", str(external)]
        )
        == 0
    )
    assert _gate_json(capsys, 0, "--evidence", str(external))["passed"] is True

    broken = tmp_path / "broken.json"
    broken.write_text("{broken", encoding="utf-8")
    assert main(["gate", "TASK-0001", "--evidence", str(broken)]) == 1

    with pytest.raises(SystemExit) as caught:
        main(["gate", "--help"])
    assert (
        caught.value.code == 0
        and "--evidence" in (out := capsys.readouterr().out)
        and "--format" in out
    )


def test_v2_ci_evidence_uses_current_design_review_without_implementation_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ev = {
        "schema_version": "2.0",
        "phase": "pre_implementation_review",
        "verifier_actor": "verifier",
        "verifier_context_sha256": "context",
        "verification_snapshot_sha256": "snapshot",
        "checks": [{"check_id": "required", "status": "passed"}],
        "targeted_mutation": {},
        "review_refs": {"design": {"review_id": "REV-1", "context_sha256": "design"}},
    }
    stages: list[str] = []
    for name, fn in [
        ("validate_v2_snapshot", lambda _e: None),
        ("current_implementer_actor", lambda _ev: "implementer"),
        ("validate_verifier_actor", lambda *_a: None),
        ("load_verifier_context", lambda *_a: object()),
        ("build_verifier_context", lambda *_a: object()),
        ("validate_verifier_context_current", lambda *_a: None),
        (
            "consume_targeted_mutation_evidence",
            lambda *_a: TargetedMutationFacts(True, None, None, None, None, ()),
        ),
        (
            "latest_review_assessment",
            lambda *_a, **_k: (
                stages.append(str(_a[2]))
                or SimpleNamespace(record={"review_id": "REV-1", "context_sha256": "design"})
            ),
        ),
    ]:
        monkeypatch.setattr(gate_service, name, fn)
    facts = gate_service._v2_gate_facts(
        Path("."),
        "TASK-0001",
        ev,
        events=(),
        policy_checks=[{"id": "required", "required": True}],
        decision_unit_ids=["DU-001"],
        review_stages=("design",),
    )
    assert facts["v2_reviews_current"] is True and stages == ["design"]


@pytest.mark.parametrize(
    ("tamper", "reason"),
    [
        (None, None),
        ("local_stale", "GATE_EVIDENCE_STALE"),
        ("local_final", "GATE_V2_EVIDENCE_NOT_FINAL"),
        ("code_approval", "GATE_CODE_APPROVAL_STALE"),
        ("ci_phase", "GATE_EVIDENCE_STALE"),
        ("ci_check", "GATE_V2_CHECKS_INCOMPLETE"),
        ("ci_mutation", "GATE_V2_MUTATION_NOT_KILLED"),
        ("ci_attestation", "GATE_EVIDENCE_STALE"),
    ],
)
def test_v2_ci_gate_merges_local_final_and_external_pre_facts_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str | None, reason: str | None
) -> None:
    repo = _prepare_gate(tmp_path, monkeypatch, review=True)
    record = load_task_record(repo, "TASK-0001")
    gate_rec = SimpleNamespace(
        task={**record.task, "current_state": "APPROVED_FOR_MERGE"}, events=record.events
    )
    local = {
        "mode": "local",
        "phase": "final",
        "conclusion": "passed",
        "decision_unit_ids": ["DU-001"],
    }
    ext = {
        "mode": "ci",
        "phase": "final" if tamper == "ci_phase" else "pre_implementation_review",
        "conclusion": "passed",
        "decision_unit_ids": ["DU-001"],
    }
    v2_keys = (
        "v2_final_evidence",
        "v2_snapshot_current",
        "v2_verifier_independent",
        "v2_context_current",
        "v2_reviews_current",
        "v2_checks_current",
        "v2_mutation_killed",
    )
    local_v2, ci_v2 = {k: True for k in v2_keys}, {k: True for k in v2_keys}
    cmap = {"ci_check": "v2_checks_current", "ci_mutation": "v2_mutation_killed"}
    if tamper == "local_final":
        local_v2["v2_final_evidence"] = False
    elif tamper in cmap:
        ci_v2[cmap[tamper]] = False

    cls = {
        "effective_route": "REVIEW",
        "effective_verification_level": "V2",
        "classifications": [
            {"decision_unit_id": "DU-001", "route": "REVIEW", "verification_level": "V2"}
        ],
    }
    approvals = [{"approval_type": "spec", "decision_unit_id": "DU-001"}] + (
        []
        if tamper == "code_approval"
        else [{"approval_type": "code", "decision_unit_id": "DU-001"}]
    )
    route = SimpleNamespace(
        effective_route="REVIEW",
        unit_decisions=(SimpleNamespace(decision_unit_id="DU-001", effective_route="REVIEW"),),
    )
    ver = SimpleNamespace(
        level="V2", unit_decisions=(SimpleNamespace(decision_unit_id="DU-001", level="V2"),)
    )

    for name, fn in [
        ("read_task_record_strict", lambda *_a: gate_rec),
        ("read_task_json", lambda *_a, **_k: cls),
        ("_read_local_evidence", lambda *_a: None if tamper == "local_missing" else local),
        ("_read_external_evidence", lambda *_a: ext),
        ("_read_approvals", lambda *_a: tuple(approvals)),
        (
            "evaluate_freshness",
            lambda _k, art, _c: SimpleNamespace(
                status="stale"
                if (tamper == "local_stale" and art is local)
                or (tamper == "ci_attestation" and art is ext)
                else "fresh"
            ),
        ),
        ("route_task", lambda *_a: route),
        ("verification_for_task", lambda *_a: ver),
        (
            "_v2_gate_facts",
            lambda *_a, **kw: local_v2 if kw.get("review_stages") != ("design",) else ci_v2,
        ),
    ]:
        monkeypatch.setattr(gate_service, name, fn)

    decision = gate_service.evaluate_gate(repo, "TASK-0001", evidence_path=tmp_path / "ci.json")
    assert decision.passed is (reason is None)
    if reason is not None:
        assert reason in decision.reason_codes
