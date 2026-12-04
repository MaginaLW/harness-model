"""Logical Node V2 snapshot, shared-guard and pure-marker contracts."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from _support import run_git, seed_tree_sha256
from node_helpers import (
    PRODUCT_CASES,  # noqa: F401
    build_public_node_evidence,
    forbid_calls,
)
from node_helpers import canonical_sha256 as _digest
from node_helpers import set_nested as replace_value
from test_installed_mutation_transactions import model as _governed_model
from test_node_v0_contract import (
    code_marker_values as legacy_code_marker_values,  # noqa: F401
)
from test_node_v2_contract import node_documents, write_policy

from aiflow.errors import AiflowError, ContractError
from aiflow.evidence import validate_v2_snapshot, verification_snapshot_sha256
from aiflow.installed_mutations import InstalledMutationFacts
from aiflow.node_execution import NodeEvidenceFacts

consumer_model = _governed_model
V2_READY_FACTS = (
    "v2_final_evidence",
    "v2_snapshot_current",
    "v2_verifier_independent",
    "v2_context_current",
    "v2_reviews_current",
    "v2_checks_current",
    "v2_mutation_killed",
)


def public_node_evidence(root: Path, *, level: str = "V2") -> dict:
    """Synthetic plan projections only; receipts never establish execution."""
    return build_public_node_evidence(root, level=level)


_STATIC_SEED_ROOT: Path | None = None
_STATIC_SEED_SHA: str | None = None
_STATIC_EVIDENCE_CACHE: dict[str, tuple[dict, str]] = {}


@pytest.fixture(scope="module", autouse=True)
def _static_public_evidence_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _STATIC_SEED_ROOT, _STATIC_SEED_SHA
    _STATIC_SEED_ROOT = tmp_path_factory.mktemp("node-v2-static-policy")
    _STATIC_SEED_SHA = None
    _STATIC_EVIDENCE_CACHE.clear()
    try:
        yield
        if _STATIC_SEED_SHA is not None:
            assert _STATIC_SEED_ROOT is not None
            assert seed_tree_sha256(_STATIC_SEED_ROOT) == _STATIC_SEED_SHA
        for level, (cached, expected_digest) in _STATIC_EVIDENCE_CACHE.items():
            assert _digest(cached) == expected_digest, f"Static evidence({level!r}) mutated"
    finally:
        _STATIC_EVIDENCE_CACHE.clear()
        _STATIC_SEED_SHA = None
        _STATIC_SEED_ROOT = None


def _static_public_node_evidence(*, level: str = "V2") -> dict:
    global _STATIC_SEED_SHA
    entry = _STATIC_EVIDENCE_CACHE.get(level)
    if entry is None:
        assert _STATIC_SEED_ROOT is not None
        if _STATIC_SEED_SHA is None:
            write_policy(_STATIC_SEED_ROOT, node_documents())
            _STATIC_SEED_SHA = seed_tree_sha256(_STATIC_SEED_ROOT)
        ev = public_node_evidence(_STATIC_SEED_ROOT, level=level)
        entry = (ev, _digest(ev))
        _STATIC_EVIDENCE_CACHE[level] = entry
    return deepcopy(entry[0])


@pytest.fixture
def public_node_v2(tmp_path: Path) -> dict:
    evidence = _static_public_node_evidence(level="V2")
    assert _STATIC_SEED_ROOT is not None
    shutil.copytree(_STATIC_SEED_ROOT / ".ai", tmp_path / ".ai", copy_function=shutil.copyfile)
    return evidence


def test_second_node_profile_public_contracts(public_node_v2: dict) -> None:
    from aiflow.contracts import require_valid_contract
    from aiflow.evidence import validate_node_evidence

    for level in ("V0", "V1"):
        ev = _static_public_node_evidence(level=level)
        validate_node_evidence(ev, require_passed=True)
        require_valid_contract("evidence", ev)
        assert ev["schema_version"] == "3.2" and ev["node_binding"]["profile"]["revision"] == 2
        assert "product_tests" not in ev["node_binding"]
        assert "installed_mutation" not in ev and "verification_snapshot_sha256" not in ev
        bad = deepcopy(ev)
        bad["phase"] = "final"
        with pytest.raises(AiflowError):
            validate_node_evidence(bad)
        for field, value in (
            ("attestation_head", "a" * 40),
            ("attestation_governance_only", True),
            ("conclusion", "provisional"),
        ):
            mut = deepcopy(ev)
            mut[field] = value
            for fn in (
                lambda d=mut: require_valid_contract("evidence", d),
                lambda d=mut: validate_node_evidence(d),
            ):
                with pytest.raises(AiflowError):
                    fn()

    before = deepcopy(public_node_v2)
    validate_node_evidence(public_node_v2, require_passed=True)
    require_valid_contract("evidence", public_node_v2)
    assert public_node_v2 == before
    assert [r["check_id"] for r in public_node_v2["checks"]] == [
        "contract",
        "scope",
        "smoke",
        "node_build",
        "node_check",
        "diff_whitespace",
        "ts_coverage",
        "ts_total_lines",
        "ts_diff_lines",
        "acceptance",
        "integration",
        "targeted_mutation",
        "independent_verifier",
    ]
    execs = {r["check_id"]: r["executions"] for r in public_node_v2["checks"]}
    assert len({i["execution_id"] for rows in execs.values() for i in rows}) == 10
    assert execs["acceptance"] == execs["integration"] == execs["ts_coverage"][:1]
    assert [r["execution_id"] for r in execs["ts_coverage"]] == ["EXEC-009", "EXEC-010"]
    for c in ("ts_total_lines", "ts_diff_lines", "targeted_mutation", "independent_verifier"):
        assert execs[c] == []

    for phase in ("pre_implementation_review", "final"):
        ev = deepcopy(public_node_v2)
        ev["phase"] = phase
        if phase == "pre_implementation_review":
            ev["review_refs"].pop("implementation")
        validate_node_evidence(ev, require_passed=True)
        require_valid_contract("evidence", ev)
        assert verification_snapshot_sha256(ev) == public_node_v2["verification_snapshot_sha256"]


def test_public_node_v2_drift_closed_lifecycle_and_reader_rejections(public_node_v2: dict) -> None:
    from aiflow.evidence import validate_node_evidence

    drifts = [
        (("schema_version",), "3.1"),
        (("node_binding", "profile", "revision"), 1),
        (
            ("node_binding", "coverage", "method"),
            "vite-8.2.1-oxc-es2024-ast-v8-to-istanbul-zero-hit-v1",
        ),
        (("node_binding", "product_tests", "acceptance"), []),
        (
            ("node_binding", "product_tests", "integration", 0, "full_name"),
            "unrelated passing test",
        ),
        (("node_binding", "product_tests", "report", "ref"), "logs/other/node/vitest.json"),
        (
            ("installed_mutation", "reference", "ref"),
            ".ai/tasks/TASK-9999/logs/IMUT-0123456789abcdef/run.json",
        ),
        (
            ("installed_mutation", "reference", "ref"),
            ".ai/tasks/TASK-0001/logs/IMUT-9999999999999999/run.json",
        ),
        (("installed_mutation", "results", 0, 1), "survived"),
        (("checks", 9, "executions"), []),
        (("checks", 10, "executions", 0, "duration_ms"), 2),
    ]
    for path, val in drifts:
        ev = deepcopy(public_node_v2)
        replace_value(ev, path, val)
        ev["node_binding_sha256"] = _digest(ev["node_binding"])
        if ev["schema_version"] == "3.2":
            ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
        with pytest.raises(AiflowError):
            validate_node_evidence(ev, require_passed=True)

    closed_paths = [
        (),
        ("node_binding",),
        ("node_binding", "product_tests"),
        ("node_binding", "product_tests", "report"),
        ("node_binding", "product_tests", "acceptance", 0),
        ("installed_mutation",),
        ("installed_mutation", "reference"),
    ]
    for path in closed_paths:
        ev = deepcopy(public_node_v2)
        owner = ev
        for k in path:
            owner = owner[k]
        owner["unregistered"] = True
        ev["node_binding_sha256"] = _digest(ev["node_binding"])
        ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
        with pytest.raises(AiflowError):
            validate_node_evidence(ev)

    claims = (
        "missing-result",
        "extra-result",
        "foreign-result",
        "unknown-outcome",
        "non-pair-result",
        "phase",
        "verifier-command",
        "unobserved-total",
    )
    for fault in claims:
        ev = deepcopy(public_node_v2)
        results = ev["installed_mutation"]["results"]
        if fault == "missing-result":
            results.pop()
        elif fault == "extra-result":
            results.append(["MUT-V2-006", "killed"])
        elif fault == "foreign-result":
            results[0][0] = "MUT-V2-999"
        elif fault == "unknown-outcome":
            results[0][1] = "ignored"
        elif fault == "non-pair-result":
            results[0] = {"id": "MUT-V2-001", "outcome": "killed"}
        elif fault == "phase":
            ev["phase"] = "provisional"
        elif fault == "verifier-command":
            ev["verifier_actor"] = "another-independent-verifier"
        else:
            ev["node_binding"]["coverage"] = None
            next(r for r in ev["checks"] if r["check_id"] == "ts_coverage")["status"] = "failed"
            ev["conclusion"] = "failed"
        ev["node_binding_sha256"] = _digest(ev["node_binding"])
        ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
        with pytest.raises(AiflowError) as caught:
            validate_node_evidence(ev)
        assert caught.value.code == "NODE_EVIDENCE_INVALID"

    for claim_passed in (False, True):
        ev = deepcopy(public_node_v2)
        ev["node_binding"]["product_tests"] = None
        if not claim_passed:
            for r in ev["checks"]:
                if r["check_id"] in {"acceptance", "integration"}:
                    r["status"] = "failed"
            ev["conclusion"] = "failed"
        ev["node_binding_sha256"] = _digest(ev["node_binding"])
        ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
        if claim_passed:
            with pytest.raises(AiflowError) as caught:
                validate_node_evidence(ev)
            assert caught.value.code == "NODE_EVIDENCE_INVALID"
        else:
            validate_node_evidence(ev)
            with pytest.raises(AiflowError) as caught:
                validate_node_evidence(ev, require_passed=True)
            assert caught.value.code == "NODE_EVIDENCE_NOT_PASSED"

    for val in (None, [], "not-an-evidence-object"):
        with pytest.raises(AiflowError) as caught:
            validate_node_evidence(val)
        assert caught.value.code == "NODE_EVIDENCE_INVALID"


def guard_evidence(*, phase: str = "final") -> dict:
    """Minimal actual-guard inputs; deliberately not a public evidence certificate."""
    evidence = {
        "schema_version": "3.2",
        "verification_level": "V2",
        "phase": phase,
        "mode": "local",
        "subject_commit": "a" * 40,
        "policy_sha256": "b" * 64,
        "verifier_actor": "independent-verifier",
        "verifier_context_sha256": "c" * 64,
        "generated_at": "2026-11-01T00:00:00Z",
        "reproduce_command": ["python", "-m", "aiflow", "verify", "TASK-0001"],
        "checks": [{"check_id": "required", "required": True, "status": "passed"}],
        "node_binding": {
            "prepared": {"sha256": "d" * 64},
            "run": {"sha256": "e" * 64},
            "coverage": {"total": {"covered": 85, "executable": 100}},
            "product_tests": {
                "report": {"sha256": "f" * 64},
                "acceptance": [{"file": "tests/local/acceptance.test.ts", "full_name": "fixed"}],
            },
        },
        "installed_mutation": {
            "reference": {
                "ref": ".ai/tasks/TASK-0001/logs/IMUT-0123456789abcdef/run.json",
                "size": 1,
                "sha256": "1" * 64,
            },
            "inputs_sha256": "2" * 64,
            "results": [[f"MUT-V2-{i:03d}", "killed"] for i in range(1, 6)],
        },
        "review_refs": {
            "design": {"review_id": "REV-0001", "context_sha256": "3" * 64},
            "implementation": {"review_id": "REV-0002", "context_sha256": "4" * 64},
        },
    }
    evidence["verification_snapshot_sha256"] = verification_snapshot_sha256(evidence)
    return evidence


def test_node_snapshot_invariants_and_version_strength_guards() -> None:
    pre = guard_evidence(phase="pre_implementation_review")
    pre["review_refs"].pop("implementation")
    validate_v2_snapshot(pre)
    final = deepcopy(pre)
    final["phase"] = "final"
    final["review_refs"]["implementation"] = {"review_id": "REV-0009", "context_sha256": "9" * 64}
    validate_v2_snapshot(final)
    assert final["verification_snapshot_sha256"] == pre["verification_snapshot_sha256"]
    assert verification_snapshot_sha256(final) == verification_snapshot_sha256(pre)

    facts = [
        (("subject_commit",), "9" * 40),
        (("policy_sha256",), "9" * 64),
        (("verifier_actor",), "other-verifier"),
        (("verifier_context_sha256",), "9" * 64),
        (("generated_at",), "2026-11-02T00:00:00Z"),
        (("reproduce_command", 0), "other-python"),
        (("checks", 0, "status"), "failed"),
        (("node_binding", "prepared", "sha256"), "9" * 64),
        (("node_binding", "run", "sha256"), "9" * 64),
        (("node_binding", "coverage", "total", "covered"), 84),
        (("node_binding", "product_tests", "report", "sha256"), "9" * 64),
        (("node_binding", "product_tests", "acceptance", 0, "full_name"), "other"),
        (("installed_mutation", "reference", "sha256"), "9" * 64),
        (("installed_mutation", "inputs_sha256"), "9" * 64),
        (("installed_mutation", "results", 0, 1), "survived"),
        (("review_refs", "design", "context_sha256"), "9" * 64),
    ]
    for path, val in facts:
        ev = guard_evidence()
        replace_value(ev, path, val)
        with pytest.raises(AiflowError) as caught:
            validate_v2_snapshot(ev)
        assert caught.value.code == "EVIDENCE_SNAPSHOT_STALE"

    for ver, lvl in (("3.1", "V2"), ("3.2", "V1"), ("3.2", "V0"), ("4.0", "V2")):
        with pytest.raises(AiflowError):
            verification_snapshot_sha256(
                {"schema_version": ver, "verification_level": lvl, "review_refs": {}}
            )


def node_facts(*, killed: bool = True, current: bool = True) -> NodeEvidenceFacts:
    installed = InstalledMutationFacts(
        current,
        killed,
        tuple((f"MUT-V2-{i:03d}", "killed" if killed else "survived") for i in range(1, 6)),
        () if current and killed else ("logical-negative",),
    )
    return NodeEvidenceFacts(
        current,
        current and killed,
        () if current and killed else ("logical-negative",),
        "a" * 64,
        "b" * 64,
        "IMUT-0123456789abcdef",
        installed_mutation_facts=installed,
    )


def isolate_unrelated_context(monkeypatch, module) -> list:
    for name in ("load_verifier_context", "build_verifier_context"):
        monkeypatch.setattr(module, name, lambda *_: {})
    monkeypatch.setattr(module, "validate_verifier_context_current", lambda *_: None)
    return forbid_calls(
        monkeypatch,
        (module, "consume_targeted_mutation_evidence"),
        message="Node guard fell back to native mutation execution/replay",
    )


def test_shared_code_and_gate_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    import aiflow.approval as approval
    import aiflow.gate as gate

    attempts = isolate_unrelated_context(monkeypatch, approval)
    kw = dict(
        events=[{"event_type": "implementation_started", "actor": "implementer"}],
        policy_checks=[{"id": "required", "required": True}],
    )
    for status in ("passed", "failed", "unverified"):
        for killed in (True, False):
            ev = guard_evidence()
            ev["checks"][0]["status"] = status
            ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
            res = approval._v2_evidence_current(
                Path("logical-only"), "TASK-0001", ev, **kw, node_facts=node_facts(killed=killed)
            )
            assert res is (status == "passed" and killed) and attempts == []

    for fault, fn in (
        (
            "pre",
            lambda ev, nf: (
                ev.__setitem__("phase", "pre_implementation_review")
                or ev["review_refs"].pop("implementation")
            ),
        ),
        (
            "same-actor",
            lambda ev, nf: (
                ev.__setitem__("verifier_actor", "implementer")
                or ev.__setitem__("verification_snapshot_sha256", verification_snapshot_sha256(ev))
            ),
        ),
        ("stale-snapshot", lambda ev, nf: ev["checks"][0].__setitem__("status", "failed")),
        (
            "missing-check",
            lambda ev, nf: (
                ev.__setitem__("checks", [])
                or ev.__setitem__("verification_snapshot_sha256", verification_snapshot_sha256(ev))
            ),
        ),
        (
            "duplicate-check",
            lambda ev, nf: (
                ev["checks"].append(deepcopy(ev["checks"][0]))
                or ev.__setitem__("verification_snapshot_sha256", verification_snapshot_sha256(ev))
            ),
        ),
        ("missing-node-facts", lambda ev, nf: None),
        ("stale-node-facts", lambda ev, nf: node_facts(current=False)),
    ):
        ev, nf = guard_evidence(), node_facts()
        res = fn(ev, nf)
        nf_use = (
            None if fault == "missing-node-facts" else (res if fault == "stale-node-facts" else nf)
        )
        assert (
            approval._v2_evidence_current(
                Path("logical-only"), "TASK-0001", ev, **kw, node_facts=nf_use
            )
            is False
            and attempts == []
        )

    gate_attempts = isolate_unrelated_context(monkeypatch, gate)
    for killed in (True, False):
        ev = guard_evidence()

        def assessment(_r, _t, stage, **kwargs):
            if stage == "implementation":
                assert kwargs["verification_snapshot_sha256"] == ev["verification_snapshot_sha256"]
            return SimpleNamespace(record=dict(ev["review_refs"][stage]))

        monkeypatch.setattr(gate, "latest_review_assessment", assessment)
        facts = gate._v2_gate_facts(
            Path("logical-only"),
            "TASK-0001",
            ev,
            events=({"event_type": "implementation_started", "actor": "implementer"},),
            policy_checks=[{"id": "required", "required": True}],
            decision_unit_ids=["DU-001"],
            node_facts=node_facts(killed=killed),
        )
        assert all(
            facts[k]
            for k in (
                "v2_final_evidence",
                "v2_snapshot_current",
                "v2_verifier_independent",
                "v2_context_current",
                "v2_checks_current",
            )
        )
        assert (
            facts["v2_reviews_current"] is killed
            and facts["v2_mutation_killed"] is killed
            and gate_attempts == []
        )


def _rebind_marker_context(values: dict, context: dict) -> None:
    from aiflow.review_service import _context_digest

    digest = context["context_sha256"] = _context_digest(context)
    values["implementation_review"]["context_sha256"] = digest
    values["current_events"][-1]["payload"]["context_sha256"] = digest
    values["marker"]["event"]["payload"]["structured_review"]["context_sha256"] = digest


@pytest.fixture
def node_v2_marker_values(request):
    values = request.getfixturevalue("legacy_code_marker_values")
    values["current_approvals"] = deepcopy(values["current_approvals"])
    ctx = values["review_context"]
    ctx["schema_version"] = "2.0"
    ctx.pop("evidence_sha256")
    ctx["verification_snapshot_sha256"] = "7" * 64
    values["verification_snapshot_sha256"] = "7" * 64
    _rebind_marker_context(values, ctx)
    return values


def test_node_v2_code_marker_purity_and_bindings(
    monkeypatch: pytest.MonkeyPatch, node_v2_marker_values: dict
) -> None:
    import aiflow.approval as approval
    import aiflow.node_execution as execution
    import aiflow.review_service as reviews

    attempts = forbid_calls(
        monkeypatch,
        (subprocess, "run"),
        (subprocess, "Popen"),
        (execution, "recheck_node_evidence"),
        (reviews, "build_review_context"),
        (approval, "_complete_marker"),
        (approval, "_v2_evidence_current"),
        (Path, "write_text"),
        (Path, "write_bytes"),
        (Path, "mkdir"),
        message="Pure marker validation attempted recovery, process or replay",
    )
    for phase in ("pending", "ledger_written", "event_applied"):
        values = deepcopy(node_v2_marker_values)
        if phase != "pending":
            values["current_approvals"] = deepcopy(values["marker"]["approvals"])
        if phase == "event_applied":
            values["current_task"] = deepcopy(values["marker"]["task"])
            values["current_events"].append(deepcopy(values["marker"]["event"]))
        before = deepcopy(values)
        approval._validate_node_code_approval_marker(**values)
        assert values == before and attempts == []

    for mut in (
        lambda v: v["review_context"].__setitem__("verification_snapshot_sha256", "f" * 64),
        lambda v: v.__setitem__("evidence_sha256", "f" * 64),
        lambda v: v.__setitem__("verification_snapshot_sha256", v["evidence_sha256"]),
        lambda v: v["current_events"][-1]["payload"].__setitem__("review_id", "REV-9999"),
        lambda v: v["marker"]["approvals"][0].__setitem__("reason", "rewritten prior approval"),
        lambda v: v["current_task"].__setitem__("subject_commit", "f" * 40),
        lambda v: v["review_context"].__setitem__("classification_input_sha256", "f" * 64),
        lambda v: v["review_context"].__setitem__("evidence_sha256", v["evidence_sha256"]),
    ):
        values = deepcopy(node_v2_marker_values)
        before_ctx = _digest(values["review_context"])
        mut(values)
        if _digest(values["review_context"]) != before_ctx:
            _rebind_marker_context(values, values["review_context"])
        with pytest.raises(AiflowError):
            approval._validate_node_code_approval_marker(**values)


def test_node_v2_code_freshness_requires_every_explicit_shared_guard_fact(
    public_node_v2: dict,
) -> None:
    from aiflow.freshness import evaluate_freshness

    digest = _digest(public_node_v2)
    base = {
        "node_policy": True,
        "verification_level": "V2",
        "node_evidence_current": True,
        "node_evidence_passed": True,
        "node_evidence_sha256": digest,
        "node_materials_sha256": public_node_v2["node_binding"]["materials_sha256"],
        "evidence_sha256": digest,
        "evidence_current": True,
        **{name: True for name in V2_READY_FACTS},
    }
    approval = {"evidence_sha256": digest}
    assert evaluate_freshness("code_approval", approval, dict(base)).status == "fresh"
    for missing in V2_READY_FACTS:
        for val in (None, False, 1):
            cur = dict(base)
            cur.pop(missing) if val is None else cur.__setitem__(missing, val)
            res = evaluate_freshness("code_approval", approval, cur)
            assert res.status == "stale" and res.reason_codes == ("FRESHNESS_EVIDENCE_NOT_PASSED",)


def test_node_v2_status_uses_actual_shared_final_guards_and_never_recovers_or_writes(
    public_node_v2: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from initialization_helpers import snapshot_tree
    from test_installed_mutation_transactions import pure_guard

    import aiflow.approval as approval_service
    import aiflow.gate as gate
    import aiflow.node_execution as execution
    import aiflow.review_service as reviews
    import aiflow.status_service as status
    from aiflow.task_service import TaskRecord

    faults = (
        None,
        "pre",
        "pre-reviewed",
        "auto-pre",
        "auto-pre-reviewed",
        "snapshot",
        "context",
        "review",
        "same-actor",
        "check",
        "mutations",
        "node",
    )
    for fault in faults:
        with monkeypatch.context() as mp:
            sub = tmp_path / f"s-{fault}"
            ev = deepcopy(public_node_v2)
            pre = fault in {"pre", "pre-reviewed", "auto-pre", "auto-pre-reviewed"}
            reviewed = fault in {"pre-reviewed", "auto-pre-reviewed"}
            auto = fault in {"auto-pre", "auto-pre-reviewed"}
            if pre:
                ev["phase"] = "pre_implementation_review"
                ev["review_refs"].pop("implementation")
            elif fault == "snapshot":
                ev["generated_at"] = "2026-11-02T00:00:00Z"
            elif fault == "same-actor":
                ev["verifier_actor"] = ev["reproduce_command"][6] = "implementer"
                ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
            elif fault == "check":
                ev["checks"][0]["status"] = "failed"
                ev["conclusion"] = "failed"
                ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
            directory = sub / ".ai/tasks/TASK-0001"
            directory.mkdir(parents=True)
            shutil.copytree(
                tmp_path / ".ai/policy", sub / ".ai/policy", copy_function=shutil.copyfile
            )
            (directory / "approval_pending.json").write_bytes(
                b"unfinished marker must remain untouched\n"
            )
            (directory / "evidence.json").write_bytes(execution._canonical(ev))
            spec = {
                "schema_version": "1.0",
                "task_id": "TASK-0001",
                "decision_unit_id": "DU-001",
                "approval_type": "spec",
                "actor": "project-owner",
                "reason": "Logical status fixture",
                "approved_at": ev["generated_at"],
                **{
                    k: ev[k]
                    for k in ("base_commit", "subject_commit", "spec_sha256", "policy_sha256")
                },
            }
            (directory / "approvals.json").write_bytes(
                execution._canonical(
                    [spec, {**spec, "approval_type": "code", "evidence_sha256": _digest(ev)}]
                )
            )
            task = {
                **{
                    k: ev[k]
                    for k in ("task_id", "repository_id", "branch", "base_commit", "subject_commit")
                },
                "goal": "Logical read-only status",
                "current_state": "APPROVED_FOR_MERGE" if auto else "WAITING_FOR_FINAL_REVIEW",
                "decision_units": [{"decision_unit_id": "DU-001"}],
            }
            classification = {
                "effective_route": "AUTO" if auto else "REVIEW",
                "effective_verification_level": "V2",
                "classifications": [
                    {"decision_unit_id": "DU-001", "route": "AUTO" if auto else "REVIEW"}
                ],
                **{
                    k: ev[k]
                    for k in (
                        "base_commit",
                        "subject_commit",
                        "policy_sha256",
                        "classification_input_sha256",
                    )
                },
            }
            cur = {
                **{
                    k: ev[k]
                    for k in (
                        "task_id",
                        "repository_id",
                        "branch",
                        "base_commit",
                        "subject_commit",
                        "spec_sha256",
                        "policy_sha256",
                        "classification_input_sha256",
                    )
                },
                "node_policy": True,
                "verification_level": "V2",
                "governance_only": True,
            }
            mp.setattr(
                status,
                "read_task_record_strict",
                lambda *_, t=task: TaskRecord(
                    t, ({"event_type": "implementation_started", "actor": "implementer"},)
                ),
            )
            mp.setattr(
                status,
                "collect_git_context",
                lambda *_, e=ev: SimpleNamespace(
                    head=e["subject_commit"], worktree_dirty=True, dirty_paths=()
                ),
            )
            mp.setattr(
                status,
                "_classification",
                lambda *_, cl=classification: (cl["effective_route"], "V2", cl, False),
            )
            mp.setattr(status, "_current_facts", lambda *_a, c=cur, **_kw: dict(c))
            attempts = isolate_unrelated_context(mp, gate)
            if fault == "context":
                mp.setattr(
                    gate,
                    "validate_verifier_context_current",
                    lambda *_: (_ for _ in ()).throw(
                        ContractError("Synthetic stale verifier context")
                    ),
                )

            def assessment(_r, _t, stage, e=ev, fl=fault, **kwargs):
                if stage == "implementation":
                    assert (
                        kwargs["verification_snapshot_sha256"] == e["verification_snapshot_sha256"]
                    )
                ref = dict(
                    e["review_refs"].get(
                        stage, {"review_id": "REV-0002", "context_sha256": "2" * 64}
                    )
                )
                if fl == "review":
                    ref["context_sha256"] = "0" * 64
                return SimpleNamespace(record=ref)

            mp.setattr(gate, "latest_review_assessment", assessment)
            status_reviews: list = []

            def current_impl_review(_r, _t, stage, e=ev, rev=reviewed, sr=status_reviews, **kwargs):
                assert stage == "implementation" and kwargs["decision_unit_ids"] == ["DU-001"]
                assert (
                    kwargs["verification_snapshot_sha256"] == e["verification_snapshot_sha256"]
                    and kwargs.get("evidence_sha256") is None
                )
                sr.append(kwargs)
                if not rev:
                    raise ContractError(
                        "Logical missing/stale implementation review", code="REVIEW_RECORD_STALE"
                    )
                return SimpleNamespace(record={"outcome": "APPROVE"})

            mp.setattr(reviews, "latest_review_assessment", current_impl_review)
            derived = replace(
                node_facts(killed=fault != "mutations", current=fault != "node"),
                evidence_sha256=_digest(ev),
                materials_sha256=ev["node_binding"]["materials_sha256"],
            )
            rechecks: list = []
            mp.setattr(
                execution,
                "recheck_node_evidence",
                lambda r, t, v, rc=rechecks, d=derived: rc.append((r, t, v)) or d,
            )
            forbid_calls(
                mp, (approval_service, "_complete_marker"), message="Status attempted recovery"
            )
            before = snapshot_tree(sub)
            with pure_guard(mp):
                summary = status.summarize_task(sub, "TASK-0001")
            assert snapshot_tree(sub) == before and len(rechecks) == 1 and attempts == []
            assert summary.approvals == (
                "not_applicable" if auto else "current" if fault is None else "stale"
            )
            if pre:
                assert summary.evidence == "awaiting_implementation_review_or_finalization"
                assert summary.missing_conditions == (
                    ("finalization",) if reviewed else ("implementation_review", "finalization")
                )
                assert len(status_reviews) == 1 and summary.classification == "fresh"
                if auto:
                    assert summary.merge_readiness == "not_ready"
            else:
                assert status_reviews == []
            assert ("code_approved" in summary.next_events) is (fault is None)


@pytest.fixture
def consumer_inputs(public_node_v2, tmp_path):
    import aiflow.node_execution as execution
    from aiflow.review import REQUIRED_REVIEW_SECTIONS
    from aiflow.specification import specification_digest
    from aiflow.task_service import TaskRecord

    evidence = public_node_v2
    task = json.loads(
        (Path(__file__).parents[2] / "tests/fixtures/contracts/valid/task.json").read_text("utf8")
    )
    task.update(
        {
            k: evidence[k]
            for k in ("task_id", "repository_id", "branch", "base_commit", "subject_commit")
        },
        current_state="WAITING_FOR_FINAL_REVIEW",
        frozen_spec_sha256=specification_digest("Logical frozen specification\n"),
        spec_frozen_at=evidence["generated_at"],
    )
    directory = tmp_path / ".ai/tasks/TASK-0001"
    directory.mkdir(parents=True)
    (directory / "approvals.json").write_bytes(b"[]")
    (directory / "spec.md").write_text("Logical frozen specification\n", encoding="utf8")
    bodies = {k: "Bound logical authority inputs." for k in REQUIRED_REVIEW_SECTIONS}
    bodies.update(
        evidence="已验证：逻辑合同。\n未验证：安装运行。",
        questions="- Does the snapshot match?",
        recommendation="APPROVE",
    )
    (directory / "review-package.md").write_text(
        "\n\n".join(f"## {title}\n\n{bodies[k]}" for k, title in REQUIRED_REVIEW_SECTIONS.items()),
        encoding="utf8",
    )
    evidence["spec_sha256"] = task["frozen_spec_sha256"]
    evidence["verification_snapshot_sha256"] = verification_snapshot_sha256(evidence)
    (directory / "evidence.json").write_bytes(execution._canonical(evidence))
    classification = {
        **{
            k: evidence[k]
            for k in (
                "base_commit",
                "subject_commit",
                "policy_sha256",
                "classification_input_sha256",
            )
        },
        "effective_route": "REVIEW",
        "effective_verification_level": "V2",
        "classifications": [
            {"decision_unit_id": "DU-001", "route": "REVIEW", "verification_level": "V2"}
        ],
    }
    events = ({"event_type": "implementation_started", "actor": "implementer"},)
    reviews = {
        s: {"revision": 1, "review_stage": s, **evidence["review_refs"][s]}
        for s in ("design", "implementation")
    }
    return SimpleNamespace(
        root=tmp_path,
        directory=directory,
        task=task,
        record=TaskRecord(task, events),
        evidence=evidence,
        classification=classification,
        reviews=reviews,
    )


def consumer_authority(monkeypatch, module, inputs):
    import aiflow.node_execution as execution

    monkeypatch.setattr(module, "read_task_record_strict", lambda *_: inputs.record)
    monkeypatch.setattr(
        module,
        "parse_decision_units",
        lambda *_: ({"decision_unit_id": "DU-001", "completed": True},),
    )
    monkeypatch.setattr(
        module,
        "current_classification_input_digest",
        lambda *_: (inputs.evidence["classification_input_sha256"], False),
    )
    actual_read = module.read_task_json
    monkeypatch.setattr(
        module,
        "read_task_json",
        lambda r, t, n, **kw: (
            inputs.classification if n == "classification.json" else actual_read(r, t, n, **kw)
        ),
    )
    isolate_unrelated_context(monkeypatch, module)
    facts = replace(
        node_facts(),
        evidence_sha256=_digest(inputs.evidence),
        materials_sha256=inputs.evidence["node_binding"]["materials_sha256"],
    )
    rechecks: list = []
    monkeypatch.setattr(
        execution, "recheck_node_evidence", lambda r, t, v: rechecks.append((r, t, v)) or facts
    )
    return facts, rechecks


@pytest.mark.parametrize("phase", ["pre_implementation_review", "final"])
def test_actual_code_approval_entry_requires_final_and_selects_snapshot_review_before_any_write(
    consumer_inputs, monkeypatch, phase
):
    from initialization_helpers import snapshot_tree
    from test_installed_mutation_transactions import pure_guard

    import aiflow.approval as approval
    import aiflow.node_execution as execution
    from aiflow.review_service import ReviewAssessment

    inputs, evidence = consumer_inputs, consumer_inputs.evidence
    evidence["phase"] = phase
    if phase != "final":
        evidence["review_refs"].pop("implementation")
    (inputs.directory / "evidence.json").write_bytes(execution._canonical(evidence))
    _facts, rechecks = consumer_authority(monkeypatch, approval, inputs)
    monkeypatch.setattr(approval, "_governance_only", lambda *_: True)
    assessments, markers = [], []

    def assessment(_r, _t, stage, **kwargs):
        assessments.append((stage, kwargs))
        if stage == "implementation":
            assert (
                kwargs["evidence_sha256"] is None
                and kwargs["verification_snapshot_sha256"]
                == evidence["verification_snapshot_sha256"]
            )
        return ReviewAssessment({}, inputs.reviews[stage])

    class WriteBoundaryReached(BaseException):
        pass

    def write(path, value):
        assert path.name == "approval_pending.json"
        markers.append(value)
        raise WriteBoundaryReached()

    monkeypatch.setattr(approval, "latest_review_assessment", assessment)
    monkeypatch.setattr(approval, "atomic_write_json", write)
    before = snapshot_tree(inputs.root)
    with pure_guard(monkeypatch):
        if phase == "final":
            with pytest.raises(WriteBoundaryReached):
                approval.approve_task(
                    inputs.root,
                    "TASK-0001",
                    approval_type="code",
                    actor="project-owner",
                    reason="Logical write-boundary test",
                )
        else:
            with pytest.raises(AiflowError) as caught:
                approval.approve_task(
                    inputs.root,
                    "TASK-0001",
                    approval_type="code",
                    actor="project-owner",
                    reason="Logical pre rejection",
                )
            assert caught.value.code == "CODE_EVIDENCE_STALE"
    assert snapshot_tree(inputs.root) == before and len(rechecks) == 1
    assert [s for s, _ in assessments] == ["implementation", "design"] and bool(markers) is (
        phase == "final"
    )
    if markers:
        candidate = markers[0]["event"]["payload"]["approvals"][0]
        assert (
            candidate["evidence_sha256"]
            == _digest(evidence)
            != evidence["verification_snapshot_sha256"]
        )


@pytest.mark.parametrize("phase", ["pre_implementation_review", "final"])
def test_actual_gate_entry_reaches_shared_node_v2_facts_and_still_requires_real_approvals(
    consumer_inputs, monkeypatch, phase
):
    from initialization_helpers import snapshot_tree
    from test_installed_mutation_transactions import pure_guard

    import aiflow.gate as gate
    import aiflow.node_execution as execution

    inputs, evidence = consumer_inputs, consumer_inputs.evidence
    inputs.task["current_state"] = "APPROVED_FOR_MERGE"
    evidence["phase"] = phase
    if phase != "final":
        evidence["review_refs"].pop("implementation")
    (inputs.directory / "evidence.json").write_bytes(execution._canonical(evidence))
    facts, rechecks = consumer_authority(monkeypatch, gate, inputs)
    monkeypatch.setattr(
        gate,
        "collect_git_context",
        lambda *_: SimpleNamespace(
            head=evidence["subject_commit"],
            repository_id=evidence["repository_id"],
            branch=evidence["branch"],
        ),
    )
    monkeypatch.setattr(
        gate,
        "collect_verification_changed_paths",
        lambda *_a, **_kw: SimpleNamespace(committed=(), attestation=(), worktree=()),
    )
    for name in ("assess_scope", "assess_governance_only_scope"):
        monkeypatch.setattr(gate, name, lambda *_a, **_kw: SimpleNamespace(passed=True))
    monkeypatch.setattr(
        gate,
        "route_task",
        lambda *_: SimpleNamespace(
            effective_route="REVIEW",
            unit_decisions=(SimpleNamespace(decision_unit_id="DU-001", effective_route="REVIEW"),),
        ),
    )
    monkeypatch.setattr(
        gate,
        "verification_for_task",
        lambda *_: SimpleNamespace(
            level="V2", unit_decisions=(SimpleNamespace(decision_unit_id="DU-001", level="V2"),)
        ),
    )
    monkeypatch.setattr(gate, "commits_are_ancestral", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        gate,
        "latest_review_assessment",
        lambda _r, _t, s, **_kw: SimpleNamespace(record=inputs.reviews[s]),
    )
    actual_guard, guard_calls = gate._v2_gate_facts, []
    monkeypatch.setattr(
        gate,
        "_v2_gate_facts",
        lambda *a, **kw: (
            (guard_calls.append(kw) or actual_guard(*a, **kw))
            if kw["node_facts"] is facts
            else pytest.fail("wrong facts")
        ),
    )
    before = snapshot_tree(inputs.root)
    with pure_guard(monkeypatch):
        decision = gate.evaluate_gate(inputs.root, "TASK-0001")
    assert snapshot_tree(inputs.root) == before and len(rechecks) == len(guard_calls) == 1
    assert decision.passed is False and "GATE_CODE_APPROVAL_STALE" in decision.reason_codes
    assert "GATE_V2_MUTATION_NOT_KILLED" not in decision.reason_codes
    assert ("GATE_V2_EVIDENCE_NOT_FINAL" in decision.reason_codes) is (phase != "final")
    assert ("GATE_V2_REVIEW_STALE" in decision.reason_codes) is (phase != "final")


def test_actual_code_approval_entry_cannot_bypass_derived_installed_survival(
    consumer_inputs, monkeypatch
):
    from initialization_helpers import snapshot_tree
    from test_installed_mutation_transactions import pure_guard

    import aiflow.approval as approval
    import aiflow.node_execution as execution
    from aiflow.review_service import ReviewAssessment

    inputs = consumer_inputs
    consumer_authority(monkeypatch, approval, inputs)
    survived = replace(
        node_facts(killed=False),
        current=True,
        passed=True,
        evidence_sha256=_digest(inputs.evidence),
        materials_sha256=inputs.evidence["node_binding"]["materials_sha256"],
    )
    monkeypatch.setattr(execution, "recheck_node_evidence", lambda *_: survived)
    monkeypatch.setattr(approval, "_governance_only", lambda *_: True)
    monkeypatch.setattr(
        approval,
        "latest_review_assessment",
        lambda _r, _t, s, **_kw: ReviewAssessment({}, inputs.reviews[s]),
    )
    before = snapshot_tree(inputs.root)
    with pure_guard(monkeypatch), pytest.raises(AiflowError) as caught:
        approval.approve_task(
            inputs.root,
            "TASK-0001",
            approval_type="code",
            actor="project-owner",
            reason="Logical installed survival rejection",
        )
    assert caught.value.code == "CODE_EVIDENCE_STALE" and snapshot_tree(inputs.root) == before


@pytest.mark.parametrize("consumer_model", ["node-v2"], indirect=True)
class TestNodeV2GovernedConsumerFailures:
    @pytest.fixture
    def tmp_path(self, tmp_path_factory):
        return tmp_path_factory.mktemp("c")

    @pytest.mark.parametrize(
        "fault", ["missing-selector", "invalid-finalize-actor", "already-verifying", "new-subject"]
    )
    def test_public_verify_rejects_incomplete_or_wrong_cycle_before_execution(
        self, consumer_model, monkeypatch, fault
    ):
        from initialization_helpers import snapshot_tree
        from test_installed_mutation_transactions import ACTOR, TASK

        import aiflow.node_execution as execution
        import aiflow.verification_service as service
        from aiflow.task_service import transition_task_record

        root = consumer_model.root
        if fault == "already-verifying":
            transition_task_record(
                root,
                TASK,
                target_state="VERIFYING",
                event_type="verification_started",
                actor=ACTOR,
                payload={},
                satisfied_preconditions={"implementation_complete"},
            )
        elif fault == "new-subject":
            (root / "fixture.py").write_text("value = 2\n", encoding="utf8")
            run_git(root, "add", "fixture.py")
            run_git(root, "commit", "-m", "Synthetic unverified implementation")
        if fault in {"already-verifying", "new-subject"}:
            monkeypatch.setattr(execution, "precheck_node_materials", lambda *_: None)
        attempts = forbid_calls(
            monkeypatch,
            (service, "load_task_record"),
            (service, "_start_local_verification"),
            (service, "save_evidence"),
            (execution, "claim_node_v2_run"),
            (execution, "execute_node_verification"),
            message="Invalid verification reached recovery, claim or execution",
        )
        before = snapshot_tree(root)
        if fault == "invalid-finalize-actor":
            options, expected = (
                {"actor": "verifier/foreign-label", "finalize": True},
                "VERIFY_ACTOR_REQUIRED",
            )
        else:
            options, expected = (
                {"actor": ACTOR, "node_materials_sha256": "a" * 64},
                "NODE_MUTATIONS_INVALID",
            )
            if fault in {"already-verifying", "new-subject"}:
                options["node_installed_mutation_run"] = "IMUT-0000000000000000"
                expected = (
                    "VERIFY_STATE_INVALID" if fault == "already-verifying" else "VERIFY_GIT_STALE"
                )
        with pytest.raises(AiflowError) as caught:
            service.verify_task(root, TASK, **options)
        assert caught.value.code == expected and attempts == []
        after = snapshot_tree(root)
        if fault == "new-subject":
            old_idx, new_idx = before[".git/index"], after[".git/index"]
            assert old_idx[:2] == new_idx[:2] and old_idx[4] == new_idx[4]
            assert {k: v for k, v in after.items() if k != ".git/index"} == {
                k: v for k, v in before.items() if k != ".git/index"
            }
        else:
            assert after == before

    def test_pending_code_approval_rechecks_missing_node_originals_before_recovery_writes(
        self, consumer_model, monkeypatch
    ):
        from initialization_helpers import snapshot_tree
        from test_installed_mutation_transactions import (
            TASK,
            action_file,
            retained_logical_run,
            stage_node_v2_code_marker,
        )

        import aiflow.approval as approval
        import aiflow.node_execution as execution

        action_file(consumer_model)
        run = retained_logical_run(consumer_model)
        original_factory = public_node_evidence

        def bound_evidence(root):
            val = original_factory(root)
            val["node_binding"]["subject_tree"] = consumer_model.inputs.subject_tree
            val["node_binding_sha256"] = _digest(val["node_binding"])
            val["verification_snapshot_sha256"] = verification_snapshot_sha256(val)
            return val

        monkeypatch.setattr(sys.modules[__name__], "public_node_evidence", bound_evidence)
        stage_node_v2_code_marker(run, "pending")
        actual_recheck, observations = execution.recheck_node_evidence, []
        actual_prepared, prepared_reads = execution._load_prepared, []
        monkeypatch.setattr(
            execution,
            "_load_prepared",
            lambda *a, **kw: prepared_reads.append((a, kw)) or actual_prepared(*a, **kw),
        )
        monkeypatch.setattr(
            execution,
            "recheck_node_evidence",
            lambda *a, **kw: observations.append(obs := actual_recheck(*a, **kw)) or obs,
        )
        writes = forbid_calls(
            monkeypatch,
            (approval, "atomic_write_json"),
            (approval, "_persist_event_and_task"),
            (approval, "_remove_marker"),
            message="Missing Node originals reached approval recovery writes",
        )
        before = snapshot_tree(consumer_model.root)
        with pytest.raises(AiflowError) as caught:
            approval.approve_task(
                consumer_model.root,
                TASK,
                approval_type="code",
                actor="project-owner",
                reason="Missing original rejection",
            )
        assert caught.value.code == "CODE_EVIDENCE_STALE" and len(observations) == 1
        assert (
            not observations[0].current
            and not observations[0].passed
            and observations[0].reason_codes == ("NODE_MATERIALS_INVALID",)
        )
        assert len(prepared_reads) == 1 and prepared_reads[0][0][2] == "d" * 64
        assert writes == [] and snapshot_tree(consumer_model.root) == before
