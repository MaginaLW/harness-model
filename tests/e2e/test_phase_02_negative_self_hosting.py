"""Chapter 13.4 negative self-hosting chains through public entry points."""

from __future__ import annotations

import shutil
import sys
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
for sub in ("tests/e2e", "tests/integration"):
    if str(ROOT / sub) not in sys.path:
        sys.path.insert(0, str(ROOT / sub))

from scenario_support import (  # noqa: E402
    TASK_ID,
    complete_spec,
    prepare_task,
    review_package,
    snap_tree,
)
from test_begin_close_commands import create_repository, make_ready, run_git, start  # noqa: E402
from test_v2_verifier_scenario import _passed_v2_pre, _record_approving_review  # noqa: E402
from test_verify_command import _enable_v2, _plan  # noqa: E402

from aiflow import gate as gate_service  # noqa: E402
from aiflow import verification_service  # noqa: E402
from aiflow.cli import main  # noqa: E402
from aiflow.decision_units import classification_input_digest, parse_decision_units  # noqa: E402
from aiflow.errors import ContractError  # noqa: E402
from aiflow.gate import evaluate_gate  # noqa: E402
from aiflow.observation import parse_observation  # noqa: E402
from aiflow.observation_service import apply_observation  # noqa: E402
from aiflow.review_service import ReviewAssessment  # noqa: E402
from aiflow.storage import (  # noqa: E402
    atomic_write_json,
    atomic_write_yaml,
    read_task_json,
    read_task_yaml,
    resolve_task_path,
)
from aiflow.task_service import load_task_record  # noqa: E402
from tests._support import seed_tree_sha256  # noqa: E402
from tests.mutation_evidence_helpers import replay_synthetic_mutation  # noqa: E402

_SEED_DIR: Path | None = None
_SEEDS: dict[tuple[str, str], tuple[Path, str]] = {}


@pytest.fixture(scope="module", autouse=True)
def _neg_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _SEED_DIR
    _SEED_DIR = tmp_path_factory.mktemp("phase02-neg-seeds")
    _SEEDS.clear()
    try:
        yield
        for k, (sp, exp) in _SEEDS.items():
            assert seed_tree_sha256(sp) == exp, f"Seed {k!r} mutated"
    finally:
        _SEEDS.clear()
        _SEED_DIR = None


def _get_seed(kind: str, route: str) -> Path:
    if (kind, route) not in _SEEDS:
        assert _SEED_DIR is not None
        repo = _SEED_DIR / f"seed-{kind}-{route}" / "repository"
        if kind == "prepared":
            create_repository(repo)
            with pytest.MonkeyPatch.context() as mp:
                start(repo, mp)
                make_ready(repo, route=route, valid_approval=(route == "REVIEW"))
                if route == "REVIEW":
                    apps = read_task_json(repo, "TASK-0001", "approvals.json")
                    apps[0]["base_commit"] = load_task_record(repo, "TASK-0001").task["base_commit"]
                    atomic_write_json(resolve_task_path(repo, "TASK-0001", "approvals.json"), apps)
                assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
        else:
            shutil.copytree(_get_seed("prepared", route), repo, copy_function=shutil.copyfile)
            _enable_v2(repo)
        _SEEDS[(kind, route)] = (repo, seed_tree_sha256(repo))
    return _SEEDS[(kind, route)][0]


def _clone(tmp_path: Path, mp: pytest.MonkeyPatch, kind: str, *, route: str = "AUTO") -> Path:
    repo = tmp_path / "repository"
    shutil.copytree(_get_seed(kind, route), repo, copy_function=shutil.copyfile)
    mp.chdir(repo)
    mp.setattr(verification_service, "parse_verification_plan", _plan())
    return repo


def _stub_v2(mp: pytest.MonkeyPatch, mod: object, source: dict[str, object]) -> None:
    orig = mod.read_task_json  # type: ignore[attr-defined]
    mp.setattr(
        mod,
        "read_task_json",
        lambda *a, **k: source if len(a) >= 3 and a[2] == "evidence.json" else orig(*a, **k),
    )
    for fn, rv in [
        ("validate_v2_snapshot", None),
        ("evaluate_freshness", SimpleNamespace(status="fresh")),
        ("load_verifier_context", object()),
        ("build_verifier_context", object()),
        ("validate_verifier_context_current", None),
    ]:
        mp.setattr(mod, fn, lambda *_a, _v=rv: _v)
    mp.setattr(
        mod,
        "latest_review_assessment",
        lambda *_a, **_k: ReviewAssessment(
            {"context_sha256": "i" * 64 if _a[2] == "implementation" else "d" * 64},
            {"review_id": "REV-0002" if _a[2] == "implementation" else "REV-0001"},
        ),
    )


@pytest.mark.parametrize(("actor", "message"), [("implementer", "must differ"), (" ", "required")])
def test_invalid_v2_actor_verify_fails_before_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    actor: str,
    message: str,
) -> None:
    repo = _clone(tmp_path, monkeypatch, "v2", route="AUTO")
    bef = snap_tree(resolve_task_path(repo, "TASK-0001"))
    for fn in ("parse_verification_plan", "run_execution"):
        monkeypatch.setattr(
            verification_service, fn, lambda *_a, _n=fn, **_k: pytest.fail(f"reached {_n}")
        )
    assert (
        main(["verify", "TASK-0001", "--actor", actor]) == 1
        and message in capsys.readouterr().err.lower()
    )
    assert snap_tree(resolve_task_path(repo, "TASK-0001")) == bef
    assert load_task_record(repo, "TASK-0001").task["current_state"] == "IMPLEMENTING"


def test_survived_ci_mutation_replay_rejects_without_source_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _clone(tmp_path, monkeypatch, "prepared", route="REVIEW")
    prep = load_task_record(repo, "TASK-0001").task
    prep["decision_units"][0]["impact_scope"] = ["src/**"]
    atomic_write_yaml(resolve_task_path(repo, "TASK-0001", "task.yaml"), prep)
    cls = read_task_json(repo, "TASK-0001", "classification.json")
    cls["classification_input_sha256"] = classification_input_digest(
        prep, parse_decision_units(prep)
    )
    atomic_write_json(resolve_task_path(repo, "TASK-0001", "classification.json"), cls)
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    _enable_v2(repo)
    art, val = replay_synthetic_mutation(
        repo, monkeypatch, now=datetime(2000, 1, 1, tzinfo=timezone.utc), first_survived=True
    )
    assert (val["results"][0]["outcome"], val["uncovered_mutation_ids"]) == (
        "survived",
        ["MUT-V2-001"],
    )
    source: dict[str, object] = {
        "schema_version": "2.0",
        "task_id": "TASK-0001",
        "decision_unit_ids": ["DU-001"],
        "verification_level": "V2",
        "mode": "local",
        "phase": "final",
        "conclusion": "passed",
        "verifier_actor": "verifier",
        "verifier_context_sha256": "c" * 64,
        "verification_snapshot_sha256": "s" * 64,
        "review_refs": {
            "design": {"review_id": "REV-0001", "context_sha256": "d" * 64},
            "implementation": {"review_id": "REV-0002", "context_sha256": "i" * 64},
        },
        "targeted_mutation": {
            "evidence_ref": art.evidence_ref,
            "mutation_evidence_sha256": art.mutation_evidence_sha256,
            "manifest_ref": val["manifest_ref"],
            "results": [
                {"mutation_id": r["mutation_id"], "outcome": r["outcome"], "log_ref": r["log_ref"]}
                for r in val["results"]
            ],
        },
    }
    _stub_v2(monkeypatch, verification_service, source)
    monkeypatch.setattr(
        verification_service,
        "parse_verification_plan",
        lambda *_a, **_k: pytest.fail("reached plan"),
    )
    run_dir = tmp_path / "ci"
    run_dir.mkdir()
    bef, refs_bef = snap_tree(resolve_task_path(repo, "TASK-0001")), run_git(repo, "show-ref")
    with pytest.raises(ContractError) as err:
        verification_service.verify_task(
            repo, "TASK-0001", ci=True, ci_run_dir=run_dir, output=run_dir / "evidence.json"
        )
    assert (
        err.value.code == "MUTATION_EVIDENCE_NOT_KILLED"
        and snap_tree(resolve_task_path(repo, "TASK-0001")) == bef
    )
    assert run_git(repo, "show-ref") == refs_bef and not (run_dir / "evidence.json").exists()
    _stub_v2(monkeypatch, gate_service, source)
    gd = evaluate_gate(repo, "TASK-0001")
    assert not gd.passed and "GATE_V2_MUTATION_NOT_KILLED" in gd.reason_codes


def test_scope_observation_persists_escalation_and_blocks_begin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _clone(tmp_path, monkeypatch, "prepared", route="AUTO")
    task = load_task_record(repo, "TASK-0001").task
    pol_sha = read_task_json(repo, "TASK-0001", "classification.json")["policy_sha256"]
    obs = parse_observation(
        {
            "schema_version": "1.0",
            "task_id": "TASK-0001",
            "base_commit": task["base_commit"],
            "subject_commit": task["subject_commit"],
            "policy_sha256": pol_sha,
            "source": "hook_pre_commit",
            "kind": "scope_out_of_bounds",
            "summary": {"paths": ["outside.txt"]},
        }
    )
    assert (
        apply_observation(
            repo, "TASK-0001", obs, actor="hook_pre_commit"
        ).decision.disposition.value
        == "escalate"
    )
    rec = load_task_record(repo, "TASK-0001")
    assert (rec.task["current_state"], rec.events[-1]["event_type"]) == (
        "ESCALATED",
        "task_escalated",
    )
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 1


def test_latest_non_approving_review_prevents_approval_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, unit, _ = prepare_task(tmp_path, monkeypatch, "review-workflow-change")
    unit["verification_requirements"] = dict.fromkeys(
        ("acceptance_required", "integration_required", "targeted_mutation_required"), False
    )
    unit["verification_requirements"]["independent_verifier_required"] = True
    task = read_task_yaml(repo, TASK_ID, "task.yaml", contract_name="task")
    task["decision_units"] = [unit]
    atomic_write_yaml(resolve_task_path(repo, TASK_ID, "task.yaml"), task)
    resolve_task_path(repo, TASK_ID, "spec.md").write_text(complete_spec(unit), encoding="utf-8")
    assert (
        main(["classify", TASK_ID, "--actor", "c"]) == 0
        and main(["freeze", TASK_ID, "--actor", "s"]) == 0
    )
    design_ctx = _record_approving_review(repo, "design", "REV-1001", tmp_path)
    assert main(["approve", TASK_ID, "--type", "spec", "--actor", "r", "--reason", "ok"]) == 0
    assert main(["begin", TASK_ID, "--actor", "impl"]) == 0
    ev_p = resolve_task_path(repo, TASK_ID, "evidence.json")
    atomic_write_json(ev_p, _passed_v2_pre(repo, design_ctx))
    verification_service._start_local_verification(
        repo, TASK_ID, load_task_record(repo, TASK_ID), "verifier"
    )
    fin_s = verification_service._finish_local_verification(
        repo, TASK_ID, actor="verifier", conclusion="passed", route="REVIEW"
    )
    assert fin_s == "WAITING_FOR_FINAL_REVIEW"
    imp_ctx = _record_approving_review(repo, "implementation", "REV-1002", tmp_path)
    neg_p = tmp_path / "REV-1003.json"
    atomic_write_json(
        neg_p,
        {
            "schema_version": "1.0",
            "review_id": "REV-1003",
            "review_stage": "implementation",
            "recorded_at": "2026-08-23T05:01:00Z",
            "context_sha256": imp_ctx["context_sha256"],
            "outcome": "REQUEST_CHANGES",
            "summary": "Reject.",
            "findings": [],
        },
    )
    assert (
        main(["review", "record", TASK_ID, "--input", str(neg_p), "--actor", "second-reviewer"])
        == 0
    )
    ev_b, app_p = ev_p.read_bytes(), resolve_task_path(repo, TASK_ID, "approvals.json")
    app_b = app_p.read_bytes()
    with pytest.raises(ContractError) as err:
        verification_service.verify_task(repo, TASK_ID, actor="verifier", finalize=True)
    assert err.value.code == "REVIEW_OUTCOME_NOT_APPROVABLE" and ev_p.read_bytes() == ev_b
    resolve_task_path(repo, TASK_ID, "review-package.md").write_text(
        review_package(), encoding="utf-8"
    )
    assert main(["approve", TASK_ID, "--type", "code", "--actor", "approver", "--reason", "r"]) == 1
    assert app_p.read_bytes() == app_b
    dec = evaluate_gate(repo, TASK_ID)
    assert not dec.passed and {"GATE_V2_EVIDENCE_NOT_FINAL", "GATE_V2_REVIEW_STALE"} <= set(
        dec.reason_codes
    )
