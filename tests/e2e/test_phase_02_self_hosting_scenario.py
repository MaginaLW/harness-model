"""Offline TASK-0025 self-hosting replay and fail-closed scenarios."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from aiflow.approval import canonical_action_sha256
from aiflow.contracts import require_valid_contract
from aiflow.errors import ContractError
from aiflow.evidence import finalize_v2_evidence, prepare_v2_pre_evidence, validate_v2_snapshot
from aiflow.freshness import evaluate_freshness
from aiflow.gate import GateFacts, evaluate_gate_facts
from aiflow.mutation_evidence import (
    consume_targeted_mutation_evidence,
    load_targeted_mutation_evidence,
    read_historical_mutation_evidence,
)
from aiflow.review_service import (
    latest_review_assessment,
    validate_review_context,
    validate_review_record,
)
from aiflow.scope import assess_scope
from aiflow.storage import read_task_json
from aiflow.task_service import read_task_record_strict
from aiflow.verification import V1_CHECK_IDS, V2_EXTRA_CHECK_IDS
from aiflow.verifier_service import (
    build_verifier_context,
    current_implementer_actor,
    load_verifier_context,
    validate_verifier_actor,
    validate_verifier_context_current,
)
from tests._support import run_git, seed_tree_sha256

ROOT = Path(__file__).resolve().parents[2]
TASK_ID = "TASK-0025"
BUNDLE_DIR = ROOT / ".ai/tasks/TASK-0025/historical-snapshots/h1-fe30565"


def _jread(p: Path) -> Any:
    return json.loads(p.read_text(encoding="utf-8"))


def _sha(value: dict[str, object], *, omit: str | None = None) -> str:
    cand = {k: v for k, v in value.items() if k != omit}
    return hashlib.sha256(
        json.dumps(cand, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _manifest() -> dict[str, object]:
    val = _jread(BUNDLE_DIR / "manifest.json")
    assert _sha(val, omit="bundle_sha256") == val["bundle_sha256"]
    return dict(val)


def _by_tgt(m: dict[str, object]) -> dict[str, Path]:
    by_tgt = {e["target_path"]: BUNDLE_DIR / e["bundle_path"] for e in m["files"]}  # type: ignore[attr-defined]
    assert len(by_tgt) == len(m["files"])  # type: ignore[arg-type]
    return by_tgt


@pytest.fixture(scope="module")
def _seed(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[dict[str, object], Path, dict[str, Path]]]:
    m = _manifest()
    bt = _by_tgt(m)
    src_c, ev = m["source_governance_commit"], _jread(bt[str(m["pre_evidence_original_ref"])])
    commits = (src_c, ev["base_commit"], ev["subject_commit"])
    assert all(isinstance(s, str) and re.fullmatch("[0-9a-f]{40}", s) for s in commits)
    replay = tmp_path_factory.mktemp("historical-replay-seed") / "replay"
    subprocess.run(["git", "init", "-q", str(replay)], check=True)
    run_git(replay, "fetch", "--no-tags", "--depth=1", ROOT.as_uri(), *commits)
    run_git(replay, "-c", "core.autocrlf=true", "checkout", "-B", "main", str(src_c))
    assert run_git(replay, "rev-parse", "HEAD") == src_c
    for item in m["non_task_inputs"]:  # type: ignore[attr-defined]
        assert "w/crlf" in run_git(replay, "ls-files", "--eol", "--", item["path"])
        assert hashlib.sha256((replay / item["path"]).read_bytes()).hexdigest() == item["sha256"]
    for e in m["files"]:  # type: ignore[attr-defined]
        tgt = replay / e["target_path"]
        tgt.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(bt[e["target_path"]], tgt)
    exp = seed_tree_sha256(replay)
    yield m, replay, bt
    assert seed_tree_sha256(replay) == exp


@pytest.fixture
def historical_replay(
    tmp_path: Path, _seed: tuple[dict[str, object], Path, dict[str, Path]]
) -> dict[str, object]:
    m, sr, bt = _seed
    replay = tmp_path / "replay"
    shutil.copytree(sr, replay, copy_function=shutil.copyfile)
    return {"manifest": deepcopy(m), "replay": replay, "bundled_by_target": dict(bt)}


def _reviews() -> dict[str, dict[str, object]]:
    m, bt, vals = _manifest(), _by_tgt(_manifest()), {}
    for lbl in ("design", "implementation"):
        d = m[f"{lbl}_review"]
        assert isinstance(d, dict)
        vals[f"{lbl}_context"] = _jread(
            bt[f".ai/tasks/{TASK_ID}/review-contexts/{d['context_sha256']}.json"]
        )
        vals[f"{lbl}_record"] = _jread(
            bt[f".ai/tasks/{TASK_ID}/reviews/{d['review_id']}-r{d['revision']:04d}.json"]
        )
    return vals


def _gate_facts(**ov: Any) -> GateFacts:
    base: dict[str, Any] = dict(
        task_id=TASK_ID,
        current_state="APPROVED_FOR_MERGE",
        route="REVIEW",
        verification_level="V2",
        ask_required=False,
        review_required=True,
        repository_current=True,
        scope_current=True,
        classification_current=True,
        specification_current=True,
        ask_answered=True,
        spec_approval_current=True,
        evidence_current=True,
        evidence_passed=True,
        code_approval_current=True,
        unresolved_block_or_escalation=False,
        v2_final_evidence=True,
        v2_snapshot_current=True,
        v2_verifier_independent=True,
        v2_context_current=True,
        v2_reviews_current=True,
        v2_checks_current=True,
        v2_mutation_killed=True,
    )
    return GateFacts(**{**base, **ov})


def test_historical_h1_replays_real_artifacts(historical_replay: dict[str, object]) -> None:
    m, replay = historical_replay["manifest"], historical_replay["replay"]
    assert isinstance(m, dict) and isinstance(replay, Path)
    td, ev, aref = (
        replay / f".ai/tasks/{TASK_ID}",
        _jread(replay / str(m["pre_evidence_original_ref"])),
        str(m["artifact_original_ref"]),
    )
    hist, art = read_historical_mutation_evidence(replay, TASK_ID, aref), _jread(replay / aref)
    with pytest.raises(ContractError) as leg:
        load_targeted_mutation_evidence(replay, TASK_ID, aref)
    assert leg.value.code == "MUTATION_EVIDENCE_INPUT_MISMATCH"
    facts = consume_targeted_mutation_evidence(replay, TASK_ID, ev)
    act, apps = (
        _jread(td / "action-v2-targeted-mutation-fe30565e.json"),
        _jread(td / "approvals.json"),
    )
    asha = canonical_action_sha256(act)
    ctx = load_verifier_context(replay, TASK_ID, ev["verifier_context_sha256"])
    tr = read_task_record_strict(replay, TASK_ID)
    require_valid_contract("evidence", ev)
    validate_v2_snapshot(ev)
    assert act["subject_commit"] == m["source_subject_commit"] == ev["subject_commit"] and any(
        i.get("action_sha256") == asha for i in apps
    )
    assert asha in (td / f"action-use-{asha}.md").read_text(encoding="utf-8")
    validate_verifier_actor(current_implementer_actor(tr.events), str(ev["verifier_actor"]))
    validate_verifier_context_current(ctx, build_verifier_context(replay, TASK_ID))
    assert (
        tuple(i["check_id"] for i in ev["checks"]) == (*V1_CHECK_IDS, *V2_EXTRA_CHECK_IDS)
        and facts.reason_code == "MUTATION_EVIDENCE_INVALID"
    )
    assert (
        hist.exit_outcomes == tuple((f"MUT-V2-{i:03d}", "killed") for i in range(1, 6))
        and art["mutation_evidence_sha256"] == m["mutation_evidence_sha256"]
    )
    revs = _reviews()
    for lbl in ("design", "implementation"):
        validate_review_context(revs[f"{lbl}_context"])
        validate_review_record(revs[f"{lbl}_record"], revs[f"{lbl}_context"])
    assert latest_review_assessment(replay, TASK_ID, "design").record["outcome"] == "APPROVE"
    with pytest.raises(ContractError) as err:
        latest_review_assessment(
            replay,
            TASK_ID,
            "implementation",
            verification_snapshot_sha256=ev["verification_snapshot_sha256"],
        )
    assert err.value.code == "REVIEW_OUTCOME_NOT_APPROVABLE"


def test_modeled_current_binding_actor_scope_freshness_and_reviews(
    historical_replay: dict[str, object],
) -> None:
    t = read_task_record_strict(ROOT, TASK_ID).task
    cls = read_task_json(ROOT, TASK_ID, "classification.json", contract_name="classification")
    dr = _jread(ROOT / ".ai/tasks/TASK-0025/reviews/REV-0046-r0001.json")
    ev = _jread(ROOT / "tests/fixtures/contracts/valid/evidence-v2.json")
    ev.update(
        task_id=TASK_ID,
        decision_unit_ids=[u["decision_unit_id"] for u in t["decision_units"]],
        repository_id=t["repository_id"],
        branch=t["branch"],
        base_commit=t["base_commit"],
        subject_commit=t["subject_commit"],
        spec_sha256=t["frozen_spec_sha256"],
        policy_sha256=cls["policy_sha256"],
        classification_input_sha256=cls["classification_input_sha256"],
        reproduce_command=["python", "-m", "aiflow", "verify", TASK_ID],
        verifier_actor="modeled-independent-verifier",
        checks=[
            {**ev["checks"][0], "check_id": i, "category": i}
            for i in (*V1_CHECK_IDS, *V2_EXTRA_CHECK_IDS)
        ],
        review_refs={
            "design": {"review_id": dr["review_id"], "context_sha256": dr["context_sha256"]}
        },
    )
    ev["targeted_mutation"]["evidence_ref"] = str(ev["targeted_mutation"]["evidence_ref"]).replace(
        "TASK-0001", TASK_ID
    )
    pre = prepare_v2_pre_evidence(ev)
    fin = finalize_v2_evidence(
        pre, {"review_id": "REV-9999", "context_sha256": "f" * 64, "outcome": "APPROVE"}
    )
    require_valid_contract("evidence", fin)
    validate_v2_snapshot(fin)
    assert (
        fin["phase"] == "final"
        and fin["review_refs"]["implementation"]["review_id"] == "REV-9999"
        and evaluate_gate_facts(_gate_facts()).passed
    )

    for imp, ver, code in [
        ("same", "same", "VERIFIER_ACTOR_NOT_INDEPENDENT"),
        ("same", "", "VERIFIER_ACTOR_REQUIRED"),
        ("", "v", "VERIFIER_IMPLEMENTER_MISSING"),
    ]:
        with pytest.raises(ContractError) as e_act:
            validate_verifier_actor(imp, ver)
        assert e_act.value.code == code

    assert not assess_scope(("src/aiflow/x.py",), ("tests/e2e/**",), task_id=TASK_ID).passed
    m = _manifest()
    hev = _jread(_by_tgt(m)[str(m["pre_evidence_original_ref"])])
    with pytest.raises(ContractError) as se:
        validate_v2_snapshot({**hev, "subject_commit": "3" * 40})
    assert se.value.code == "EVIDENCE_SNAPSHOT_STALE"
    cur = {
        **{
            f: hev[f]
            for f in (
                "task_id",
                "repository_id",
                "branch",
                "base_commit",
                "subject_commit",
                "policy_sha256",
                "spec_sha256",
                "classification_input_sha256",
            )
        },
        "verification_level": "V2",
        "governance_only": True,
        "attestation_governance_only": True,
    }
    assert evaluate_freshness(
        "evidence", hev, {**cur, "subject_commit": "4" * 40}
    ).reason_codes == ("FRESHNESS_SUBJECT_CHANGED",)
    ci = {**hev, "mode": "ci", "attestation_head": "4" * 40, "attestation_governance_only": True}
    assert evaluate_freshness(
        "evidence", ci, {**cur, "attestation_head": "5" * 40}
    ).reason_codes == ("FRESHNESS_ATTESTATION_CHANGED",)
    ci.pop("attestation_head")
    with pytest.raises(ContractError):
        require_valid_contract("evidence", ci)

    revs = _reviews()
    for lbl in ("design", "implementation"):
        changed = deepcopy(revs[f"{lbl}_context"])
        changed["content"]["goal"] = "tampered"  # type: ignore[index]
        with pytest.raises(ContractError) as rc:
            validate_review_context(changed)
        assert rc.value.code == "REVIEW_CONTEXT_HASH_INVALID"

    replay = historical_replay["replay"]
    assert isinstance(replay, Path)
    for stg, dus, snap in [("design", ("DU-999",), None), ("implementation", None, "0" * 64)]:
        with pytest.raises(ContractError) as rb:
            latest_review_assessment(
                replay, TASK_ID, stg, decision_unit_ids=dus, verification_snapshot_sha256=snap
            )
        assert rb.value.code == "REVIEW_RECORD_STALE"


@pytest.mark.parametrize(
    ("scenario", "hist_out"),
    [("survived", "survived"), ("missing", None), ("unexecuted", "unverified"), ("unknown", None)],
)
def test_non_killed_or_invalid_mutant_fails_public_replay_and_gate(
    historical_replay: dict[str, object], scenario: str, hist_out: str | None
) -> None:
    m, replay = historical_replay["manifest"], historical_replay["replay"]
    assert isinstance(m, dict) and isinstance(replay, Path)
    ev, aref = _jread(replay / str(m["pre_evidence_original_ref"])), str(m["artifact_original_ref"])
    ap = replay / aref
    art = _jread(ap)
    results = art["results"]
    if scenario == "missing":
        art["uncovered_mutation_ids"] = [results.pop()["mutation_id"]]
    else:
        res = results[0]
        res.update(
            {
                "survived": {"mutant_exit_code": 0, "reason_code": None, "outcome": "survived"},
                "unexecuted": {
                    "mutant_exit_code": None,
                    "reason_code": "MUTATION_NOT_EXECUTED",
                    "outcome": "unverified",
                },
                "unknown": {"outcome": "unknown"},
            }[scenario]
        )
        lp = replay / res["log_ref"]
        log = {**_jread(lp), **{k: res[k] for k in ("mutant_exit_code", "reason_code", "outcome")}}
        lp.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        res["log_sha256"] = hashlib.sha256(lp.read_bytes()).hexdigest()
        art["uncovered_mutation_ids"] = [res["mutation_id"]]
    art["mutation_evidence_sha256"] = _sha(art, omit="mutation_evidence_sha256")
    ap.write_text(json.dumps(art, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cand = deepcopy(ev)
    cand["targeted_mutation"]["mutation_evidence_sha256"] = art["mutation_evidence_sha256"]
    cand["targeted_mutation"]["results"] = [
        {"mutation_id": i["mutation_id"], "outcome": i["outcome"], "log_ref": i["log_ref"]}
        for i in results
    ]
    if hist_out is None:
        with pytest.raises(ContractError):
            read_historical_mutation_evidence(replay, TASK_ID, aref)
    else:
        assert read_historical_mutation_evidence(replay, TASK_ID, aref).exit_outcomes[0] == (
            "MUT-V2-001",
            hist_out,
        )
    mut = consume_targeted_mutation_evidence(replay, TASK_ID, cand)
    assert not mut.passed and mut.reason_code == "MUTATION_EVIDENCE_INVALID"
    assert (
        "GATE_V2_MUTATION_NOT_KILLED"
        in evaluate_gate_facts(_gate_facts(v2_mutation_killed=mut.passed)).reason_codes
    )
