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
from node_helpers import (
    PRODUCT_CASES,  # noqa: F401
    build_public_node_evidence,
    expect_error,
    forbid_calls,
    patch_attrs,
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
_STATIC_EVIDENCE_CACHE: dict[str, dict] = {}


@pytest.fixture(scope="module", autouse=True)
def _static_public_evidence_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _STATIC_SEED_ROOT
    _STATIC_SEED_ROOT = tmp_path_factory.mktemp("node-v2-static-policy")
    write_policy(_STATIC_SEED_ROOT, node_documents())
    _STATIC_EVIDENCE_CACHE.clear()
    try:
        yield
    finally:
        _STATIC_EVIDENCE_CACHE.clear()
        _STATIC_SEED_ROOT = None


def _static_public_node_evidence(*, level: str = "V2") -> dict:
    if level not in _STATIC_EVIDENCE_CACHE:
        assert _STATIC_SEED_ROOT is not None
        _STATIC_EVIDENCE_CACHE[level] = public_node_evidence(_STATIC_SEED_ROOT, level=level)
    return deepcopy(_STATIC_EVIDENCE_CACHE[level])


@pytest.fixture
def public_node_v2(tmp_path: Path) -> dict:
    evidence = _static_public_node_evidence(level="V2")
    assert _STATIC_SEED_ROOT is not None
    shutil.copytree(_STATIC_SEED_ROOT / ".ai", tmp_path / ".ai", copy_function=shutil.copyfile)
    return evidence


def test_second_node_profile_public_contracts(public_node_v2: dict) -> None:
    from aiflow.contracts import require_valid_contract
    from aiflow.evidence import validate_node_evidence

    ev = _static_public_node_evidence(level="V0")
    validate_node_evidence(ev, require_passed=True)
    require_valid_contract("evidence", ev)
    assert ev["schema_version"] == "3.2" and ev["node_binding"]["profile"]["revision"] == 2
    assert (
        "product_tests" not in ev["node_binding"]
        and "installed_mutation" not in ev
        and "verification_snapshot_sha256" not in ev
    )
    for field, value in (
        ("phase", "final"),
        ("attestation_head", "a" * 40),
        ("conclusion", "provisional"),
    ):
        mut = deepcopy(ev)
        mut[field] = value
        if field != "phase":
            expect_error(require_valid_contract, "evidence", mut)
        expect_error(validate_node_evidence, mut)

    before = deepcopy(public_node_v2)
    validate_node_evidence(public_node_v2, require_passed=True)
    require_valid_contract("evidence", public_node_v2)
    assert public_node_v2 == before
    assert [r["check_id"] for r in public_node_v2["checks"]] == (
        "contract scope smoke node_build node_check diff_whitespace "
        "ts_coverage ts_total_lines ts_diff_lines acceptance integration "
        "targeted_mutation independent_verifier"
    ).split()
    execs = {r["check_id"]: r["executions"] for r in public_node_v2["checks"]}
    assert len({i["execution_id"] for rows in execs.values() for i in rows}) == 10
    assert execs["acceptance"] == execs["integration"] == execs["ts_coverage"][:1]
    assert [r["execution_id"] for r in execs["ts_coverage"]] == ["EXEC-009", "EXEC-010"]
    assert all(
        execs[c] == []
        for c in ("ts_total_lines", "ts_diff_lines", "targeted_mutation", "independent_verifier")
    )

    ev = deepcopy(public_node_v2)
    ev["phase"] = "pre_implementation_review"
    ev["review_refs"].pop("implementation")
    validate_node_evidence(ev, require_passed=True)
    require_valid_contract("evidence", ev)
    assert verification_snapshot_sha256(ev) == public_node_v2["verification_snapshot_sha256"]


def test_public_node_v2_drift_closed_lifecycle_and_reader_rejections(public_node_v2: dict) -> None:
    from aiflow.evidence import validate_node_evidence

    drifts = [(("schema_version",), "3.1"), (("installed_mutation", "results", 0, 1), "survived")]
    for path, val in drifts:
        ev = deepcopy(public_node_v2)
        replace_value(ev, path, val)
        ev["node_binding_sha256"] = _digest(ev["node_binding"])
        if ev["schema_version"] == "3.2":
            ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
        expect_error(validate_node_evidence, ev, require_passed=True)

    ev = deepcopy(public_node_v2)
    ev["node_binding"]["unregistered"] = True
    ev["node_binding_sha256"] = _digest(ev["node_binding"])
    ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
    expect_error(validate_node_evidence, ev)

    for fault in ("missing-result", "phase", "product_tests"):
        ev = deepcopy(public_node_v2)
        if fault == "missing-result":
            ev["installed_mutation"]["results"].pop()
        elif fault == "phase":
            ev["phase"] = "provisional"
        else:
            ev["node_binding"]["product_tests"] = None
        ev["node_binding_sha256"] = _digest(ev["node_binding"])
        ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
        expect_error(validate_node_evidence, ev, code="NODE_EVIDENCE_INVALID")
    expect_error(validate_node_evidence, None, code="NODE_EVIDENCE_INVALID")


def guard_evidence(*, phase: str = "final") -> dict:
    """Minimal actual-guard inputs; deliberately not a public evidence certificate."""
    ev = {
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
            "product_tests": {"report": {"sha256": "f" * 64}, **deepcopy(PRODUCT_CASES)},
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
            s: {"review_id": f"REV-{i:04d}", "context_sha256": str(i + 2) * 64}
            for i, s in enumerate(("design", "implementation"), 1)
        },
    }
    ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
    return ev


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

    for path, val in (
        (("subject_commit",), "9" * 40),
        (("installed_mutation", "results", 0, 1), "survived"),
    ):
        ev = guard_evidence()
        replace_value(ev, path, val)
        expect_error(validate_v2_snapshot, ev, code="EVIDENCE_SNAPSHOT_STALE")

    expect_error(
        verification_snapshot_sha256,
        {"schema_version": "3.1", "verification_level": "V2", "review_refs": {}},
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
    for status, killed in (("passed", True), ("passed", False), ("failed", True)):
        ev = guard_evidence()
        ev["checks"][0]["status"] = status
        ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
        got = approval._v2_evidence_current(
            Path("logical-only"), "TASK-0001", ev, **kw, node_facts=node_facts(killed=killed)
        )
        assert got is (status == "passed" and killed) and attempts == []

    for fault, fn in (
        (
            "pre",
            lambda e, _: (
                e.__setitem__("phase", "pre_implementation_review")
                or e["review_refs"].pop("implementation")
            ),
        ),
        (
            "same-actor",
            lambda e, _: (
                e.__setitem__("verifier_actor", "implementer")
                or e.__setitem__("verification_snapshot_sha256", verification_snapshot_sha256(e))
            ),
        ),
        ("stale-node-facts", lambda _e, _nf: node_facts(current=False)),
    ):
        ev, nf = guard_evidence(), node_facts()
        nf_use = fn(ev, nf) if fault == "stale-node-facts" else (fn(ev, nf) and None or nf)
        got = approval._v2_evidence_current(
            Path("logical-only"), "TASK-0001", ev, **kw, node_facts=nf_use
        )
        assert not got and not attempts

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
        ok_keys = (
            "v2_final_evidence",
            "v2_snapshot_current",
            "v2_verifier_independent",
            "v2_context_current",
            "v2_checks_current",
        )
        assert all(facts[k] for k in ok_keys) and not gate_attempts
        assert facts["v2_reviews_current"] is killed and facts["v2_mutation_killed"] is killed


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
    for phase in ("pending", "event_applied"):
        values = deepcopy(node_v2_marker_values)
        if phase == "event_applied":
            values["current_approvals"] = deepcopy(values["marker"]["approvals"])
            values["current_task"] = deepcopy(values["marker"]["task"])
            values["current_events"].append(deepcopy(values["marker"]["event"]))
        before = deepcopy(values)
        approval._validate_node_code_approval_marker(**values)
        assert values == before and attempts == []

    for mut in (
        lambda v: v["review_context"].__setitem__("verification_snapshot_sha256", "f" * 64),
        lambda v: v.__setitem__("evidence_sha256", "f" * 64),
    ):
        values = deepcopy(node_v2_marker_values)
        before_ctx = _digest(values["review_context"])
        mut(values)
        if _digest(values["review_context"]) != before_ctx:
            _rebind_marker_context(values, values["review_context"])
        expect_error(approval._validate_node_code_approval_marker, **values)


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
        cur = dict(base)
        cur[missing] = False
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

    for fault in (None, "pre", "mutations"):
        with monkeypatch.context() as mp:
            sub = tmp_path / f"s-{fault}"
            ev = deepcopy(public_node_v2)
            pre = fault == "pre"
            if pre:
                ev["phase"] = "pre_implementation_review"
                ev["review_refs"].pop("implementation")
            directory = sub / ".ai/tasks/TASK-0001"
            directory.mkdir(parents=True)
            shutil.copytree(
                tmp_path / ".ai/policy", sub / ".ai/policy", copy_function=shutil.copyfile
            )
            (directory / "approval_pending.json").write_bytes(
                b"unfinished marker must remain untouched\n"
            )
            (directory / "evidence.json").write_bytes(execution._canonical(ev))
            pick = lambda *ks: {k: ev[k] for k in ks}  # noqa: E731
            spec = {
                "schema_version": "1.0",
                "task_id": "TASK-0001",
                "decision_unit_id": "DU-001",
                "approval_type": "spec",
                "actor": "project-owner",
                "reason": "Logical status fixture",
                "approved_at": ev["generated_at"],
                **pick("base_commit", "subject_commit", "spec_sha256", "policy_sha256"),
            }
            (directory / "approvals.json").write_bytes(
                execution._canonical(
                    [spec, {**spec, "approval_type": "code", "evidence_sha256": _digest(ev)}]
                )
            )
            task = {
                **pick("task_id", "repository_id", "branch", "base_commit", "subject_commit"),
                "goal": "Logical read-only status",
                "current_state": "WAITING_FOR_FINAL_REVIEW",
                "decision_units": [{"decision_unit_id": "DU-001"}],
            }
            cl = {
                "effective_route": "REVIEW",
                "effective_verification_level": "V2",
                "classifications": [{"decision_unit_id": "DU-001", "route": "REVIEW"}],
                **pick(
                    "base_commit", "subject_commit", "policy_sha256", "classification_input_sha256"
                ),
            }
            cur = {
                **pick(
                    "task_id",
                    "repository_id",
                    "branch",
                    "base_commit",
                    "subject_commit",
                    "spec_sha256",
                    "policy_sha256",
                    "classification_input_sha256",
                ),
                "node_policy": True,
                "verification_level": "V2",
                "governance_only": True,
            }
            patch_attrs(
                mp,
                status,
                read_task_record_strict=lambda *_, t=task: TaskRecord(
                    t,
                    (
                        {"event_type": "implementation_started", "actor": "implementer"},
                        {"event_type": "verification_passed", "actor": "verifier"},
                    ),
                ),
                collect_git_context=lambda *_, e=ev: SimpleNamespace(
                    head=e["subject_commit"], worktree_dirty=False, dirty_paths=()
                ),
                _classification=lambda *_, cl=cl: (cl["effective_route"], "V2", cl, False),
                _current_facts=lambda *_a, c=cur, **_kw: dict(c),
            )
            attempts = isolate_unrelated_context(mp, gate)
            mp.setattr(
                gate,
                "latest_review_assessment",
                lambda _r, _t, stage, e=ev, **kw: SimpleNamespace(
                    record=dict(
                        e["review_refs"].get(
                            stage, {"review_id": "REV-0002", "context_sha256": "2" * 64}
                        )
                    )
                ),
            )
            status_reviews: list = []

            def current_impl_review(_r, _t, stage, e=ev, sr=status_reviews, **kwargs):
                assert stage == "implementation" and kwargs["decision_unit_ids"] == ["DU-001"]
                assert (
                    kwargs["verification_snapshot_sha256"] == e["verification_snapshot_sha256"]
                    and kwargs.get("evidence_sha256") is None
                )
                sr.append(kwargs)
                raise ContractError(
                    "Logical missing/stale implementation review", code="REVIEW_RECORD_STALE"
                )

            mp.setattr(reviews, "latest_review_assessment", current_impl_review)
            derived = replace(
                node_facts(killed=fault != "mutations", current=True),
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
        assert summary.approvals == ("current" if fault is None else "stale")
        if pre:
            assert (summary.evidence, summary.missing_conditions, summary.classification) == (
                "awaiting_implementation_review_or_finalization",
                ("implementation_review", "finalization"),
                "fresh",
            )
            assert len(status_reviews) == 1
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
    bodies = {
        **{k: "Bound logical authority inputs." for k in REQUIRED_REVIEW_SECTIONS},
        "evidence": "已验证：逻辑合同。\n未验证：安装运行。",
        "questions": "- ok?",
        "recommendation": "APPROVE",
    }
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

    actual_read = module.read_task_json
    patch_attrs(
        monkeypatch,
        module,
        read_task_record_strict=lambda *_: inputs.record,
        parse_decision_units=lambda *_: ({"decision_unit_id": "DU-001", "completed": True},),
        current_classification_input_digest=lambda *_: (
            inputs.evidence["classification_input_sha256"],
            False,
        ),
        read_task_json=lambda r, t, n, **kw: (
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


def _set_consumer_phase(inputs, phase: str) -> dict:
    import aiflow.node_execution as execution

    evidence = inputs.evidence
    evidence["phase"] = phase
    if phase != "final":
        evidence["review_refs"].pop("implementation")
    (inputs.directory / "evidence.json").write_bytes(execution._canonical(evidence))
    return evidence


def _stub_approval_entry(monkeypatch, inputs, *, recheck_result=None, assessment=None, write=None):
    import aiflow.approval as approval
    import aiflow.node_execution as execution
    from aiflow.review_service import ReviewAssessment

    facts, rechecks = consumer_authority(monkeypatch, approval, inputs)
    if recheck_result is not None:
        monkeypatch.setattr(execution, "recheck_node_evidence", lambda *_: recheck_result)
    monkeypatch.setattr(approval, "_governance_only", lambda *_: True)
    monkeypatch.setattr(
        approval,
        "latest_review_assessment",
        assessment or (lambda _r, _t, s, **_kw: ReviewAssessment({}, inputs.reviews[s])),
    )
    if write is not None:
        monkeypatch.setattr(approval, "atomic_write_json", write)
    return approval, facts, rechecks


@pytest.mark.parametrize("phase", ["pre_implementation_review", "final"])
def test_actual_code_approval_entry_requires_final_and_selects_snapshot_review_before_any_write(
    consumer_inputs, monkeypatch, phase
):
    from initialization_helpers import snapshot_tree
    from test_installed_mutation_transactions import pure_guard

    from aiflow.review_service import ReviewAssessment

    inputs, evidence = consumer_inputs, _set_consumer_phase(consumer_inputs, phase)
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

    approval, _facts, rechecks = _stub_approval_entry(
        monkeypatch, inputs, assessment=assessment, write=write
    )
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
            expect_error(
                approval.approve_task,
                inputs.root,
                "TASK-0001",
                approval_type="code",
                actor="project-owner",
                reason="Logical pre rejection",
                code="CODE_EVIDENCE_STALE",
            )
    assert (
        snapshot_tree(inputs.root) == before
        and len(rechecks) == 1
        and [s for s, _ in assessments] == ["implementation", "design"]
        and bool(markers) is (phase == "final")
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

    inputs, evidence = consumer_inputs, _set_consumer_phase(consumer_inputs, phase)
    inputs.task["current_state"] = "APPROVED_FOR_MERGE"
    facts, rechecks = consumer_authority(monkeypatch, gate, inputs)

    patch_attrs(
        monkeypatch,
        gate,
        collect_git_context=lambda *_: SimpleNamespace(
            head=evidence["subject_commit"],
            repository_id=evidence["repository_id"],
            branch=evidence["branch"],
        ),
        collect_verification_changed_paths=lambda *_a, **_kw: SimpleNamespace(
            committed=(), attestation=(), worktree=()
        ),
        assess_scope=lambda *_a, **_kw: SimpleNamespace(passed=True),
        assess_governance_only_scope=lambda *_a, **_kw: SimpleNamespace(passed=True),
        route_task=lambda *_: SimpleNamespace(
            effective_route="REVIEW",
            unit_decisions=(SimpleNamespace(decision_unit_id="DU-001", effective_route="REVIEW"),),
        ),
        verification_for_task=lambda *_: SimpleNamespace(
            level="V2",
            unit_decisions=(SimpleNamespace(decision_unit_id="DU-001", level="V2"),),
        ),
        commits_are_ancestral=lambda *_a, **_kw: True,
        latest_review_assessment=lambda _r, _t, s, **_kw: SimpleNamespace(record=inputs.reviews[s]),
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

    inputs = consumer_inputs
    survived = replace(
        node_facts(killed=False),
        current=True,
        passed=True,
        evidence_sha256=_digest(inputs.evidence),
        materials_sha256=inputs.evidence["node_binding"]["materials_sha256"],
    )
    approval, _facts, _rechecks = _stub_approval_entry(monkeypatch, inputs, recheck_result=survived)
    before = snapshot_tree(inputs.root)
    with pure_guard(monkeypatch):
        expect_error(
            approval.approve_task,
            inputs.root,
            "TASK-0001",
            approval_type="code",
            actor="project-owner",
            reason="Logical installed survival rejection",
            code="CODE_EVIDENCE_STALE",
        )
    assert snapshot_tree(inputs.root) == before


@pytest.mark.parametrize("consumer_model", ["node-v2"], indirect=True)
class TestNodeV2GovernedConsumerFailures:
    @pytest.fixture
    def tmp_path(self, tmp_path_factory):
        return tmp_path_factory.mktemp("c")

    def test_public_verify_rejects_incomplete_or_wrong_cycle_before_execution(
        self, consumer_model, monkeypatch
    ):
        from initialization_helpers import snapshot_tree
        from test_installed_mutation_transactions import ACTOR, TASK

        import aiflow.node_execution as execution
        import aiflow.verification_service as service

        root = consumer_model.root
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
        expect_error(
            service.verify_task,
            root,
            TASK,
            actor=ACTOR,
            node_materials_sha256="a" * 64,
            code="NODE_MUTATIONS_INVALID",
        )
        assert attempts == [] and snapshot_tree(root) == before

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
        assert not observations[0].current and not observations[0].passed
        assert observations[0].reason_codes == ("NODE_MATERIALS_INVALID",)
        assert len(prepared_reads) == 1 and prepared_reads[0][0][2] == "d" * 64
        assert writes == [] and snapshot_tree(consumer_model.root) == before
