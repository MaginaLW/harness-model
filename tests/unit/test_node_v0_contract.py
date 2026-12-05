"""Node 3.1 policy and rejection contracts, using synthetic data only."""

from __future__ import annotations

import json
import shutil
import tempfile
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from node_helpers import (
    LOW_RISK,
    ROOT,
    assert_checkout_module,
    build_public_node_evidence,
    expect_error,
    forbid_calls,
    node_policy_documents,
    patch_attrs,
    rebind_evidence,
    write_node_policy,
)

import aiflow.approval as approval
import aiflow.gate as gate
import aiflow.node_execution as runtime
import aiflow.node_verification as node_checkout
import aiflow.policy as policy_module
import aiflow.verification_service as verification_service
from aiflow.contracts import validate_contract
from aiflow.errors import ContractError
from aiflow.evidence import validate_node_evidence
from aiflow.policy import PolicyBundle, load_policy_bundle
from aiflow.verification_level import determine_verification_level

assert_checkout_module(node_checkout, "src/aiflow/node_verification.py")


def _legacy_v1_bundle(tmp_path: Path) -> PolicyBundle:
    legacy = load_policy_bundle(ROOT)
    assert legacy.policy_version.startswith("2.")
    target = tmp_path / "legacy-v1"
    if not target.exists():
        target.mkdir(parents=True)
        for name, original in legacy.documents.items():
            doc = deepcopy(original)
            doc["policy_version"] = "1.0.0"
            if name == "verification-levels.yaml":
                doc["levels"] = doc["levels"][:2]
            (target / name).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return load_policy_bundle(tmp_path, policy_directory=target)


def _corrupt_policy(
    tmp_path: Path, policies: Path, failure: str, *, with_schemas: bool = False
) -> Path:
    target = tmp_path / ".ai/policy"
    shutil.copytree(policies, target, dirs_exist_ok=True)
    if with_schemas:
        shutil.copytree(ROOT / ".ai/schemas", tmp_path / ".ai/schemas", dirs_exist_ok=True)
    path = target / "verification-levels.yaml"
    if failure == "missing":
        path.unlink()
    elif failure == "damaged":
        path.write_text(": [broken", encoding="utf-8")
    else:
        for pf in target.glob("*.yaml"):
            doc = yaml.safe_load(pf.read_text(encoding="utf-8"))
            doc["policy_version"] = "4.0.0"
            pf.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return target


def _invoke_verify(tmp_path: Path, entrypoint: str) -> None:
    if entrypoint == "direct_finalize":
        verification_service._finalize_v2_task(
            tmp_path,
            "TASK-0001",
            actor="reviewer",
            check_ids=(),
            ci=False,
            ci_run_dir=None,
            output=None,
        )
    else:
        verification_service.verify_task(
            tmp_path,
            "TASK-0001",
            actor="reviewer",
            finalize=entrypoint == "finalize",
            abandon=entrypoint == "abandon",
            reason="synthetic",
        )


def _rebind_marker_context(values: dict, context: dict) -> None:
    from aiflow.review_service import _context_digest

    context["context_sha256"] = digest = _context_digest(context)
    values["implementation_review"]["context_sha256"] = digest
    values["current_events"][-1]["payload"]["context_sha256"] = digest
    values["marker"]["event"]["payload"]["structured_review"]["context_sha256"] = digest


@pytest.fixture
def policies(tmp_path: Path) -> Path:
    return write_node_policy(tmp_path / "policy", node_policy_documents(1))


@pytest.fixture
def node_policy(tmp_path: Path, policies: Path) -> PolicyBundle:
    return load_policy_bundle(tmp_path, policy_directory=policies)


@pytest.fixture
def legacy_evidence() -> dict:
    return json.loads((ROOT / "tests/fixtures/contracts/valid/evidence.json").read_text("utf-8"))


def test_fixed_node_v0_v1_plan_and_unavailable_rejections(
    tmp_path: Path, node_policy: PolicyBundle
) -> None:
    from aiflow.verification import NodePlanBindings, VerificationContext, parse_verification_plan

    bindings = NodePlanBindings(
        "node.exe",
        "npm-cli.js",
        "git.exe",
        tmp_path / "checkout",
        *(
            tmp_path / n
            for n in ("user.npmrc", "global.npmrc", "coverage", "expected.json", "source.json")
        ),
    )
    context = VerificationContext(
        tmp_path, "TASK-0001", "a" * 40, "b" * 40, "python.exe", "RUN-001", node_bindings=bindings
    )
    for level, processes, pure in (("V0", 8, 0), ("V1", 10, 2)):
        plan = parse_verification_plan(node_policy, context, level=level)
        assert (
            plan.valid
            and len(plan.executions) == processes
            and sum(not c.argv for c in plan.checks) == pure
        )
        assert [e.execution_id for e in plan.executions] == [
            f"EXEC-{i:03d}" for i in range(1, processes + 1)
        ]
        assert plan.executions[0].argv == (
            "python.exe",
            "-I",
            "-B",
            "-m",
            "aiflow",
            "validate",
            "TASK-0001",
        )
        assert plan.executions[3].argv[-1] == "build" and plan.executions[4].argv[-1] == "check"
        assert all(e.environment == {} for e in plan.executions)
        assert all(e.cwd == tmp_path for e in plan.executions[:3]) and all(
            e.cwd == bindings.execution_root for e in plan.executions[3:5]
        )
        assert plan.executions[7].argv[-4:] == ("--check", "a" * 40, "b" * 40, "--")
        if level == "V1":
            assert (
                plan.executions[8].argv[-2]
                == f"--coverage.reportsDirectory={bindings.coverage_directory}"
            )
            assert plan.executions[9].timeout_seconds == 30 and plan.executions[9].check_ids == (
                "ts_coverage",
            )
            assert [c.threshold for c in plan.checks[-2:]] == [85, 90]

    for mode in ("ci", "v2"):
        bad_ctx = VerificationContext(
            tmp_path,
            "TASK-0001",
            "a" * 40,
            "b" * 40,
            "python.exe",
            "RUN-001",
            ci_run_dir=tmp_path if mode == "ci" else None,
        )
        expect_error(
            parse_verification_plan, node_policy, bad_ctx, level="V2" if mode == "v2" else "V0"
        )


def test_early_material_and_run_input_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, node_policy: PolicyBundle
) -> None:
    checked: list = []
    monkeypatch.setattr(verification_service, "load_policy_bundle", lambda *a: node_policy)
    monkeypatch.setattr(
        verification_service, "_classification", lambda *a: {"effective_verification_level": "V0"}
    )
    monkeypatch.setattr(
        runtime,
        "precheck_node_materials",
        lambda r, t, s: (
            checked.append((r, t, s))
            or (_ for _ in ()).throw(ContractError("missing", code="NODE_MATERIALS_INVALID"))
        ),
    )
    forbid_calls(
        monkeypatch,
        (verification_service, "load_task_record"),
        (verification_service, "evaluate_and_sync_verification_subject"),
        (verification_service, "_start_local_verification"),
        message="Invalid materials reached task recovery or a state write",
    )
    expect_error(
        verification_service.verify_task,
        tmp_path,
        "TASK-0001",
        actor="verifier",
        node_materials_sha256="a" * 64,
        code="NODE_MATERIALS_INVALID",
    )
    assert checked == [(tmp_path.resolve(), "TASK-0001", "a" * 64)]

    sub = tmp_path / "inputs"
    (sub / ".ai/tasks/TASK-0001/logs/occupied").mkdir(parents=True)
    before = {p.relative_to(sub) for p in sub.rglob("*")}
    forbid_calls(
        monkeypatch,
        (runtime, "precheck_node_materials"),
        (verification_service, "load_task_record"),
    )
    for actor, run_id in ((None, None), ("verifier", "occupied")):
        expect_error(
            verification_service.verify_task,
            sub,
            "TASK-0001",
            actor=actor,
            run_id=run_id,
            node_materials_sha256="a" * 64,
        )
        assert {p.relative_to(sub) for p in sub.rglob("*")} == before


def test_node_policy_validation_and_legacy_python_levels(
    tmp_path: Path, policies: Path, node_policy: PolicyBundle
) -> None:
    assert node_policy.policy_version == "3.1.0" and node_policy.documents[
        "verification-levels.yaml"
    ]["profile"] == {"id": "agent-bridge-node", "revision": 1}
    unit = {"decision_unit_id": "DU-001", "change_characteristics": LOW_RISK}
    assert determine_verification_level(unit, node_policy).level == "V0"

    orig_levels = (policies / "verification-levels.yaml").read_bytes()
    for mut in (
        lambda d: d["levels"][0]["checks"][0].__setitem__("command", ["unexpected"]),
        lambda d: d["profile"].__setitem__("extra", True),
    ):
        doc = yaml.safe_load(orig_levels)
        mut(doc)
        (policies / "verification-levels.yaml").write_text(
            yaml.safe_dump(doc, sort_keys=False), "utf-8"
        )
        expect_error(load_policy_bundle, tmp_path, policy_directory=policies)

    legacy = load_policy_bundle(ROOT)
    v2_unit = {**unit, "verification_requirements": {"acceptance_required": True}}
    assert (
        legacy.policy_version.startswith("2.")
        and determine_verification_level(unit, legacy).level == "V0"
    )
    assert determine_verification_level(v2_unit, legacy).level == "V2"
    invalid = deepcopy(node_policy.documents)
    invalid["verification-levels.yaml"]["profile"]["revision"] = 2
    dec = determine_verification_level(
        v2_unit, PolicyBundle(invalid, node_policy.policy_version, node_policy.sha256)
    )
    assert dec.level == "V2" and dec.blocking_reasons


def _base_v0_ev() -> dict:
    if not _BASE_V0_EV:
        with tempfile.TemporaryDirectory() as td:
            pdir = write_node_policy(Path(td) / "p", node_policy_documents(1))
            _BASE_V0_EV.append(
                build_public_node_evidence(Path(td), level="V0", revision=1, policy_directory=pdir)
            )
    return deepcopy(_BASE_V0_EV[0])


def test_unshipped_30_rejections_and_zero_execution_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policies: Path,
    node_policy: PolicyBundle,
    legacy_evidence: dict,
) -> None:
    ev30 = {**_base_v0_ev(), "schema_version": "3.0"}
    assert ev30["schema_version"] == "3.0" and validate_contract("evidence", ev30)
    expect_error(validate_node_evidence, ev30, require_passed=False)

    p30 = tmp_path / "p30"
    shutil.copytree(policies, p30)
    for p in p30.glob("*.yaml"):
        d = yaml.safe_load(p.read_text("utf-8"))
        d["policy_version"] = "3.0.0"
        if p.name == "verification-levels.yaml":
            d["profile"], d["levels"] = {"id": "node-v0", "revision": 1}, d["levels"][:1]
        p.write_text(yaml.safe_dump(d, sort_keys=False), encoding="utf-8")
    expect_error(load_policy_bundle, tmp_path, policy_directory=p30)

    with monkeypatch.context() as mp:
        for attr, val in (
            ("read_task_record_strict", lambda *a, **k: SimpleNamespace(task={})),
            ("collect_git_context", lambda *a, **k: None),
            ("read_task_json", lambda *a, **k: {}),
            ("load_policy_bundle", lambda *a, **k: node_policy),
        ):
            mp.setattr(gate, attr, val)
        forbid_calls(mp, (gate, "resolve_task_path"))
        expect_error(
            gate.evaluate_gate, tmp_path, "TASK-0001", evidence_path=tmp_path / "external.json"
        )


def test_policy_trust_recovery_and_revalidation_gates(
    tmp_path: Path,
    policies: Path,
    monkeypatch: pytest.MonkeyPatch,
    node_policy: PolicyBundle,
) -> None:
    def _approve(s: Path):
        return approval.approve_task(
            s, "TASK-0001", approval_type="code", actor="reviewer", reason="test"
        )

    with monkeypatch.context() as mp:
        sub = tmp_path / "trust-missing"
        _corrupt_policy(sub, policies, "missing", with_schemas=True)
        marker = sub / approval.APPROVAL_MARKER
        marker.write_bytes(b'{"synthetic":true}')
        mp.setattr(approval, "resolve_task_path", lambda _r, _t, *parts, s=sub: s.joinpath(*parts))
        forbid_calls(mp, (approval, "_complete_marker"), (approval, "atomic_write_json"))
        expect_error(_approve, sub)
        assert marker.read_bytes() == b'{"synthetic":true}'

    class RecoveryReadReached(Exception):
        pass

    with monkeypatch.context() as mp:
        sub = tmp_path / "py-1"
        sub.mkdir()
        legacy = _legacy_v1_bundle(sub)
        shutil.copytree(sub / "legacy-v1", sub / ".ai/policy")
        marker = sub / approval.APPROVAL_MARKER
        marker.write_bytes(b'{"synthetic":true}')
        sentinel, calls = object(), []
        mp.setattr(
            approval, "resolve_task_path", lambda *a, s=sub, m=marker: s if len(a) == 2 else m
        )
        mp.setattr(
            approval, "_complete_marker", lambda r, t, c=calls, sn=sentinel: c.append((r, t)) or sn
        )
        assert _approve(sub) is sentinel and calls == [(sub, "TASK-0001")]
        mp.setattr(verification_service, "load_policy_bundle", lambda *a, lg=legacy: lg)
        for name in ("load_task_record", "_abandon_interrupted_verification"):
            mp.setattr(
                verification_service,
                name,
                lambda *a, **kw: (_ for _ in ()).throw(RecoveryReadReached()),
            )
        with pytest.raises(RecoveryReadReached):
            _invoke_verify(tmp_path, "verify")

    with monkeypatch.context() as mp:
        mp.setattr(policy_module, "validate_contract", lambda *_a, **_kw: ["fail"])
        mp.setattr(verification_service, "load_policy_bundle", lambda *a: node_policy)
        forbid_calls(
            mp,
            *(
                (verification_service, n)
                for n in ("load_task_record", "_abandon_interrupted_verification", "save_evidence")
            ),
        )
        expect_error(_invoke_verify, tmp_path, "verify")
        sub = tmp_path / "reval-invalid"
        sub.mkdir(exist_ok=True)
        m = sub / approval.APPROVAL_MARKER
        m.write_bytes(b"preserve synthetic marker")
        mp.setattr(approval, "resolve_task_path", lambda _r, _t, *parts, s=sub: s.joinpath(*parts))
        mp.setattr(
            approval, "read_task_record_strict", lambda *a: SimpleNamespace(task={}, events=[])
        )
        forbid_calls(
            mp,
            *((approval, n) for n in ("load_task_record", "_complete_marker", "atomic_write_json")),
        )
        expect_error(_approve, sub)
        assert m.read_bytes() == b"preserve synthetic marker"


_BASE_V0_EV: list[dict] = []


def _node_service_claim(facts, *, outcome: str) -> dict:
    ev = _base_v0_ev()
    for k in (
        "task_id",
        "repository_id",
        "branch",
        "base_commit",
        "subject_commit",
        "spec_sha256",
        "policy_sha256",
        "classification_input_sha256",
        "verification_level",
        "mode",
        "generated_at",
    ):
        ev[k] = getattr(facts, k)
    ev.update(
        decision_unit_ids=list(facts.decision_unit_ids),
        reproduce_command=list(facts.reproduce_command),
    )
    ev["node_binding"]["run"]["ref"] = f"logs/{facts.run_id}/node/run.json"
    if outcome != "passed":
        for i, c in enumerate(ev["checks"]):
            if i == 0:
                c["status"] = "failed"
                c["executions"][0]["returncode"] = 1
            else:
                c["status"], c["executions"] = "unverified", []
        ev["node_binding"]["coverage"] = None
        ev["unverified_scenarios"] = [r["check_id"] for r in ev["checks"][1:]]
        ev["conclusion"] = "failed"
    for c in ev["checks"]:
        for ex in c["executions"]:
            for s in ("stdout", "stderr"):
                for ref in ("raw_ref", "log_ref"):
                    k = ref.split("_")[0]
                    ex[s][ref] = f"logs/{facts.run_id}/node/raw/{ex['execution_id']}/{s}.{k}"
    rebind_evidence(ev)
    validate_node_evidence(ev)
    assert validate_contract("evidence", ev) == []
    return ev


def _make_service_tx(root: Path, monkeypatch: pytest.MonkeyPatch, node_policy: PolicyBundle):
    from aiflow.task_service import TaskRecord
    from aiflow.verification import VerificationContext

    task = json.loads((ROOT / "tests/fixtures/contracts/valid/task.json").read_text("utf-8"))
    task.update(
        current_state="IMPLEMENTING",
        base_commit="a" * 40,
        subject_commit="b" * 40,
        decision_units=[{"decision_unit_id": "DU-001"}],
    )
    directory = root / ".ai/tasks/TASK-0001"
    directory.mkdir(parents=True)
    state_file = directory / "negative-state.json"
    state_file.write_text(json.dumps({"state": "IMPLEMENTING", "events": []}), encoding="utf-8")
    events: list[str] = []

    def transition(_r, _t, **kw):
        events.append(kw["event_type"])
        task["current_state"] = kw["target_state"]
        state_file.write_text(
            json.dumps({"state": task["current_state"], "events": events}), encoding="utf-8"
        )
        return SimpleNamespace(task=dict(task))

    patch_attrs(monkeypatch, verification_service, transition_task_record=transition)
    monkeypatch.setattr(
        runtime,
        "recheck_node_evidence",
        lambda *a: runtime.NodeEvidenceFacts(
            False, False, ("NODE_MATERIALS_UNAVAILABLE",), None, None, None
        ),
    )
    return SimpleNamespace(
        arguments=dict(
            root=root,
            task_id="TASK-0001",
            actor="reviewer",
            context=VerificationContext(
                root, "TASK-0001", "a" * 40, "b" * 40, "python", "RUN-negative"
            ),
            bundle=node_policy,
            record=TaskRecord(task, ()),
            classification={
                "effective_verification_level": "V0",
                "effective_route": "REVIEW",
                "classification_input_sha256": "a" * 64,
            },
            spec_sha256="a" * 64,
            materials="d" * 64,
        ),
        runtime=runtime,
        directory=directory,
        run=directory / "logs/RUN-negative",
        state_file=state_file,
        events=events,
    )


def test_node_service_transaction_negative_passed_and_interrupted_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, node_policy: PolicyBundle
) -> None:
    with monkeypatch.context() as mp:
        seam = _make_service_tx(tmp_path / "neg-failed", mp, node_policy)
        produced: list[dict] = []
        mp.setattr(
            seam.runtime,
            "execute_node_verification",
            lambda *a, p=produced, **kw: (
                p.append(v := _node_service_claim(kw["facts"], outcome="failed")) or v
            ),
        )
        res = verification_service._verify_node_local(**seam.arguments)
        assert res.conclusion == "failed" and res.state == "FAILED"
        assert res.reason_codes == ("NODE_MATERIALS_UNAVAILABLE",)
        assert seam.events == ["verification_started", "verification_failed"]
        assert json.loads(seam.state_file.read_text("utf-8"))["state"] == "FAILED"
        for path in (seam.directory / "evidence.json", seam.run / "evidence.json"):
            assert json.loads(path.read_text("utf-8")) == produced[0]

    with monkeypatch.context() as mp:
        seam = _make_service_tx(tmp_path / "refuse-tf", mp, node_policy)
        sentinel, raw = seam.directory / "evidence.json", seam.run / "node/raw/failure.txt"
        sentinel.write_bytes(b"preserve earlier evidence")
        mp.setattr(
            seam.runtime,
            "execute_node_verification",
            lambda *_a, r=raw, **kw: (
                r.parent.mkdir(parents=True),
                r.write_bytes(b"preserve run originals"),
                _node_service_claim(kw["facts"], outcome="passed"),
            )[2],
        )
        mp.setattr(
            seam.runtime,
            "recheck_node_evidence",
            lambda *a: seam.runtime.NodeEvidenceFacts(
                True, False, ("NODE_EVIDENCE_STALE",), None, None, None
            ),
        )
        forbid_calls(
            mp,
            (verification_service, "save_evidence"),
            (verification_service, "_finish_local_verification"),
        )
        expect_error(
            verification_service._verify_node_local, **seam.arguments, code="NODE_EVIDENCE_STALE"
        )
        assert seam.events == ["verification_started"]
        assert json.loads(seam.state_file.read_text("utf-8"))["state"] == "VERIFYING"
        assert sentinel.read_bytes() == b"preserve earlier evidence"
        assert raw.read_bytes() == b"preserve run originals"
        assert not (seam.run / "evidence.json").exists()


@pytest.fixture
def code_marker_values():
    from aiflow.review_service import _context_digest
    from aiflow.state import TRANSITIONS, create_record_event, create_transition_event

    task = json.loads((ROOT / "tests/fixtures/contracts/valid/task.json").read_text("utf-8"))
    ts = "2026-10-31T00:00:00Z"
    task.update(subject_commit="2" * 40, frozen_spec_sha256="b" * 64, spec_frozen_at=ts)
    events = [
        create_record_event(
            task, event_type="task_created", actor="author", payload={}, sequence=1, occurred_at=ts
        )
    ]
    for target in (
        "CLASSIFIED",
        "WAITING_FOR_SPEC_REVIEW",
        "READY_TO_IMPLEMENT",
        "IMPLEMENTING",
        "VERIFYING",
        "VERIFIED",
        "WAITING_FOR_FINAL_REVIEW",
    ):
        rule = TRANSITIONS[(task["current_state"], target)]
        events.append(
            create_transition_event(
                task,
                target_state=target,
                event_type=rule.event_type,
                actor="author",
                payload={},
                sequence=len(events) + 1,
                satisfied_preconditions=rule.preconditions,
                occurred_at=ts,
            )
        )
        task = {**task, "current_state": target, "updated_at": ts}
    context = {
        "schema_version": "1.0",
        "review_stage": "implementation",
        "task_id": "TASK-0001",
        "decision_unit_ids": ["DU-001"],
        **{k: task[k] for k in ("repository_id", "branch", "base_commit", "subject_commit")},
        "spec_sha256": task["frozen_spec_sha256"],
        "policy_sha256": "c" * 64,
        "classification_input_sha256": "d" * 64,
        "evidence_sha256": "e" * 64,
        "content": {},
    }
    context["context_sha256"] = _context_digest(context)
    review = {
        "schema_version": "1.0",
        "review_id": "REV-0002",
        "revision": 1,
        "task_id": "TASK-0001",
        "review_stage": "implementation",
        "reviewer": "reviewer",
        "recorded_at": ts,
        "context_sha256": context["context_sha256"],
        "outcome": "APPROVE",
        "summary": "Pure marker binding fixture",
        "findings": [],
    }
    reference = {k: review[k] for k in ("review_id", "revision", "review_stage", "context_sha256")}
    events.append(
        create_record_event(
            task,
            event_type="review_recorded",
            actor="reviewer",
            payload=reference,
            sequence=len(events) + 1,
            occurred_at=ts,
        )
    )
    prior = {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "decision_unit_id": "DU-001",
        "approval_type": "spec",
        "actor": "project-owner",
        "reason": "Pure fixture",
        "approved_at": ts,
        **{k: task[k] for k in ("base_commit", "subject_commit")},
        "spec_sha256": task["frozen_spec_sha256"],
        "policy_sha256": "c" * 64,
    }
    candidate = {**prior, "approval_type": "code", "evidence_sha256": "e" * 64}
    event = create_transition_event(
        task,
        target_state="APPROVED_FOR_MERGE",
        event_type="code_approved",
        actor="project-owner",
        payload={"approval_type": "code", "approvals": [candidate], "structured_review": reference},
        sequence=len(events) + 1,
        satisfied_preconditions={"code_approval_valid"},
        occurred_at=ts,
    )
    marker = {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "task": {**task, "current_state": "APPROVED_FOR_MERGE", "updated_at": ts},
        "event": event,
        "approvals": [prior, candidate],
    }
    return dict(
        marker=marker,
        task_id="TASK-0001",
        current_task=task,
        current_events=events,
        current_approvals=[prior],
        policy_sha256="c" * 64,
        classification_sha256="d" * 64,
        evidence_sha256="e" * 64,
        implementation_review=review,
        review_context=context,
        review_unit_ids={"DU-001"},
    )


def _other_marker(values: dict):
    from aiflow.state import create_transition_event

    task, candidate = dict(values["current_task"]), deepcopy(values["current_approvals"][0])
    task["current_state"], events = "WAITING_FOR_SPEC_REVIEW", values["current_events"][:3]
    event = create_transition_event(
        task,
        target_state="READY_TO_IMPLEMENT",
        event_type="spec_approved",
        actor="project-owner",
        payload={"approval_type": "spec", "approvals": [candidate], "structured_review": None},
        sequence=len(events) + 1,
        satisfied_preconditions={"spec_frozen", "spec_approval_valid"},
        occurred_at=task["updated_at"],
    )
    marker = {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "task": {**task, "current_state": event["to_state"], "updated_at": event["occurred_at"]},
        "event": event,
        "approvals": [candidate],
    }
    return marker, task, events, []


def test_pure_node_marker_phases_envelopes_and_rejections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    node_policy: PolicyBundle,
    code_marker_values: dict,
) -> None:
    from aiflow.task_service import TaskRecord

    for phase in ("pending", "event_applied"):
        vals = deepcopy(code_marker_values)
        if phase == "event_applied":
            vals["current_approvals"] = deepcopy(vals["marker"]["approvals"])
            vals["current_task"] = deepcopy(vals["marker"]["task"])
            vals["current_events"].append(deepcopy(vals["marker"]["event"]))
        approval._validate_node_code_approval_marker(**vals)

    for mut in (
        lambda v, m: m.__setitem__("unknown", True),
        lambda v, m: v["implementation_review"].__setitem__("outcome", "REQUEST_CHANGES"),
    ):
        vals = deepcopy(code_marker_values)
        mut(vals, vals["marker"])
        expect_error(approval._validate_node_code_approval_marker, **vals)

    marker, task, events, prior = _other_marker(code_marker_values)
    args = dict(
        task_id="TASK-0001", current_task=task, current_events=events, current_approvals=prior
    )
    approval._validate_node_approval_marker_envelope(marker, **args)
    marker["task"]["goal"] = "unrelated rewrite"
    expect_error(approval._validate_node_approval_marker_envelope, marker, **args)

    with monkeypatch.context() as mp:
        marker = deepcopy(code_marker_values["marker"])
        marker["task"]["goal"] = "unrelated rewrite"
        patch_attrs(
            mp,
            approval,
            load_policy_bundle=lambda *_: node_policy,
            read_task_json=lambda *_, m=marker: m,
            read_task_record_strict=lambda *_: TaskRecord(
                code_marker_values["current_task"], tuple(code_marker_values["current_events"])
            ),
            _load_approvals=lambda *_: code_marker_values["current_approvals"],
        )
        forbid_calls(
            mp,
            *(
                (approval, n)
                for n in ("atomic_write_json", "_persist_event_and_task", "_remove_marker")
            ),
        )
        expect_error(approval._complete_marker, tmp_path, "TASK-0001")


def test_pending_marker_audit_path_requires_current_registered_bindings(
    tmp_path: Path, code_marker_values: dict
) -> None:
    from aiflow.state import create_record_event
    from aiflow.task_service import read_task_record_strict

    policy_dir = write_node_policy(tmp_path / ".ai/policy", node_policy_documents(1))
    policy = load_policy_bundle(tmp_path)
    values = code_marker_values
    task, events = values["current_task"], values["current_events"]
    evidence = build_public_node_evidence(
        tmp_path, level="V0", revision=1, policy_directory=policy_dir
    )
    evidence.update(
        **{k: task[k] for k in ("repository_id", "branch", "base_commit", "subject_commit")},
        spec_sha256=task["frozen_spec_sha256"],
        policy_sha256=policy.sha256,
        classification_input_sha256="d" * 64,
    )
    evidence_sha = runtime._sha(runtime._canonical(evidence))
    for cand in values["marker"]["approvals"]:
        cand["policy_sha256"] = policy.sha256
        if cand["approval_type"] == "code":
            cand["evidence_sha256"] = evidence_sha
    context = values["review_context"]
    context.update(policy_sha256=policy.sha256, evidence_sha256=evidence_sha)
    _rebind_marker_context(values, context)
    digest, review = context["context_sha256"], values["implementation_review"]
    classification = json.loads(
        (ROOT / "tests/fixtures/contracts/valid/classification.json").read_text("utf-8")
    )
    classification.update(
        policy_version="3.1.0",
        policy_sha256=policy.sha256,
        classification_input_sha256="d" * 64,
        subject_commit=task["subject_commit"],
    )
    for entry in classification["classifications"]:
        entry.update(policy_version="3.1.0", policy_sha256=policy.sha256)
    directory = tmp_path / ".ai/tasks/TASK-0001"
    for d in ("reviews", "review-contexts"):
        (directory / d).mkdir(parents=True)
    (directory / "task.yaml").write_text(yaml.safe_dump(task), encoding="utf-8")
    for name, val in [
        ("approvals.json", values["current_approvals"]),
        ("classification.json", classification),
        ("evidence.json", evidence),
        ("reviews/REV-0002-r0001.json", review),
        (f"review-contexts/{digest}.json", context),
        (
            "reviews/REV-0003-r0001.json",
            {**review, "review_id": "REV-0003", "outcome": "REQUEST_CHANGES"},
        ),
    ]:
        (directory / name).write_bytes(runtime._canonical(val))
    ref3 = {
        "review_id": "REV-0003",
        "revision": 1,
        "review_stage": "implementation",
        "context_sha256": digest,
    }
    events.append(
        create_record_event(
            task,
            event_type="review_recorded",
            actor="reviewer",
            payload=ref3,
            sequence=len(events) + 1,
            occurred_at=task["updated_at"],
        )
    )
    values["marker"]["event"]["sequence"] = len(events) + 1
    (directory / "events.jsonl").write_bytes(
        b"".join(runtime._canonical(e) + b"\n" for e in events)
    )
    marker = directory / "approval_pending.json"
    original = runtime._canonical(values["marker"])
    marker.write_bytes(original)
    current = read_task_record_strict(tmp_path, "TASK-0001")
    expect_error(runtime._governance_snapshot, tmp_path, "TASK-0001", current.events)
    assert marker.read_bytes() == original
