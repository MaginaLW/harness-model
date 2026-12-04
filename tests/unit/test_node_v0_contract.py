"""Node 3.1 policy and rejection contracts, using synthetic data only."""

from __future__ import annotations

import hashlib
import json
import shutil
import stat
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from node_helpers import (
    CHECKS,
    ROOT,
    assert_checkout_module,
    build_public_node_evidence,
    forbid_calls,
    node_policy_documents,
    write_node_policy,
)

import aiflow.approval as approval
import aiflow.cli as cli
import aiflow.gate as gate
import aiflow.node_execution as runtime
import aiflow.node_verification as node_checkout
import aiflow.policy as policy_module
import aiflow.process_runner as process_runner
import aiflow.status_service as status_service
import aiflow.verification_service as verification_service
from aiflow.contracts import validate_contract
from aiflow.errors import AiflowError, ContractError, StorageError
from aiflow.evidence import validate_node_evidence
from aiflow.freshness import evaluate_freshness
from aiflow.policy import PolicyBundle, load_policy_bundle
from aiflow.verification_level import determine_verification_level

assert_checkout_module(node_checkout, "src/aiflow/node_verification.py")

LOW_RISK = {
    "mechanical": True,
    "behavior_changed": False,
    "code_modified": False,
    "interaction_scope": "local",
    "regression_risk": False,
    "error_detectability": "high",
}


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
        tmp_path / "user.npmrc",
        tmp_path / "global.npmrc",
        tmp_path / "coverage",
        tmp_path / "expected.json",
        tmp_path / "source.json",
    )
    context = VerificationContext(
        tmp_path, "TASK-0001", "a" * 40, "b" * 40, "python.exe", "RUN-001", node_bindings=bindings
    )
    for level, processes, pure in (("V0", 8, 0), ("V1", 10, 2)):
        plan = parse_verification_plan(node_policy, context, level=level)
        assert plan.valid and len(plan.executions) == processes
        assert sum(not c.argv for c in plan.checks) == pure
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
        assert all(e.cwd == tmp_path for e in plan.executions[:3])
        assert all(e.cwd == bindings.execution_root for e in plan.executions[3:5])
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

    for mode in ("missing_bindings", "ci", "v2"):
        bad_ctx = VerificationContext(
            tmp_path,
            "TASK-0001",
            "a" * 40,
            "b" * 40,
            "python.exe",
            "RUN-001",
            ci_run_dir=tmp_path if mode == "ci" else None,
        )
        with pytest.raises(AiflowError):
            parse_verification_plan(node_policy, bad_ctx, level="V2" if mode == "v2" else "V0")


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
    with pytest.raises(AiflowError) as caught:
        verification_service.verify_task(
            tmp_path, "TASK-0001", actor="verifier", node_materials_sha256="a" * 64
        )
    assert caught.value.code == "NODE_MATERIALS_INVALID" and checked == [
        (tmp_path.resolve(), "TASK-0001", "a" * 64)
    ]

    sub = tmp_path / "inputs"
    (sub / ".ai/tasks/TASK-0001/logs/occupied").mkdir(parents=True)
    before = {p.relative_to(sub) for p in sub.rglob("*")}
    forbid_calls(
        monkeypatch,
        (runtime, "precheck_node_materials"),
        (verification_service, "load_task_record"),
    )
    for actor, run_id in (
        (None, None),
        ("/private/path", None),
        ("verifier", "../escape"),
        ("verifier", "CON"),
        ("verifier", "occupied"),
    ):
        with pytest.raises(AiflowError):
            verification_service.verify_task(
                sub, "TASK-0001", actor=actor, run_id=run_id, node_materials_sha256="a" * 64
            )
        assert {p.relative_to(sub) for p in sub.rglob("*")} == before


def test_node_policy_validation_and_legacy_python_levels(
    tmp_path: Path, policies: Path, node_policy: PolicyBundle
) -> None:
    assert node_policy.policy_version == "3.1.0"
    assert node_policy.documents["verification-levels.yaml"]["profile"] == {
        "id": "agent-bridge-node",
        "revision": 1,
    }
    unit = {"decision_unit_id": "DU-001", "change_characteristics": LOW_RISK}
    assert determine_verification_level(unit, node_policy).level == "V0"

    orig_levels = (policies / "verification-levels.yaml").read_bytes()
    for mut in (
        lambda d: d["levels"][0]["checks"].pop(),
        lambda d: d["levels"][0]["checks"].__setitem__(1, deepcopy(d["levels"][0]["checks"][0])),
        lambda d: d["levels"][0]["checks"].reverse(),
        lambda d: d["levels"][0]["checks"][0].__setitem__(
            "timeout_seconds", d["levels"][0]["checks"][0]["timeout_seconds"] + 1
        ),
        lambda d: d["levels"][0]["checks"][0].__setitem__("timeout_seconds", True),
        lambda d: d["levels"][0]["checks"][0].__setitem__("required", False),
        lambda d: d["levels"][0]["checks"][0].__setitem__("command", ["unexpected"]),
    ):
        (policies / "verification-levels.yaml").write_bytes(orig_levels)
        doc = yaml.safe_load(orig_levels)
        mut(doc)
        (policies / "verification-levels.yaml").write_text(
            yaml.safe_dump(doc, sort_keys=False), encoding="utf-8"
        )
        with pytest.raises(AiflowError):
            load_policy_bundle(tmp_path, policy_directory=policies)

    for idx, (fname, mut) in enumerate(
        (
            ("verification-levels.yaml", lambda d: d["profile"].__setitem__("extra", True)),
            ("verification-levels.yaml", lambda d: d["profile"].__setitem__("revision", True)),
            ("verification-levels.yaml", lambda d: d.__setitem__("unexpected", True)),
            (
                "routing.yaml",
                lambda d: d.__setitem__("profile", {"id": "agent-bridge-node", "revision": 1}),
            ),
        )
    ):
        sub_p = write_node_policy(tmp_path / f"p-{idx}", node_policy_documents(1))
        path = sub_p / fname
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        mut(doc)
        path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        with pytest.raises(AiflowError):
            load_policy_bundle(tmp_path, policy_directory=sub_p)

    legacy = load_policy_bundle(ROOT)
    v2_unit = {**unit, "verification_requirements": {"acceptance_required": True}}
    assert (
        legacy.policy_version.startswith("2.")
        and determine_verification_level(unit, legacy).level == "V0"
    )
    assert determine_verification_level(v2_unit, legacy).level == "V2"
    legacy_v1 = _legacy_v1_bundle(tmp_path)
    assert (
        legacy_v1.policy_version == "1.0.0"
        and determine_verification_level(unit, legacy_v1).level == "V0"
    )
    invalid = deepcopy(node_policy.documents)
    invalid["verification-levels.yaml"]["profile"]["revision"] = 2
    dec = determine_verification_level(
        v2_unit, PolicyBundle(invalid, node_policy.policy_version, node_policy.sha256)
    )
    assert dec.level == "V2" and dec.blocking_reasons


def test_unshipped_30_rejections_and_zero_execution_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policies: Path,
    node_policy: PolicyBundle,
    legacy_evidence: dict,
) -> None:
    h, commit, tree = "a" * 64, "b" * 40, "c" * 40
    root_rec = dict(
        identity_sha256=h,
        head=commit,
        tree=tree,
        index_sha256=h,
        before_sha256=h,
        after_sha256=h,
        authorized_paths=[],
    )
    npm = ["N", "M", "--userconfig", "U", "--globalconfig", "C", "--offline", "run"]
    g = [
        "G",
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
    ]
    cmds = [
        [["P", "-m", "aiflow", "validate", "T"]],
        [["P", "-m", "aiflow", "scope", "T"]],
        [["P", "-m", "aiflow", "--help"]],
        [npm + ["check"]],
        [npm + ["build"]],
        [g + ["--check", "--"], g + ["--cached", "--check", "--"], g + ["--check", "B", "S", "--"]],
    ]
    ev30 = {
        "schema_version": "3.0",
        "task_id": "TASK-0001",
        "decision_unit_ids": ["DU-001"],
        "repository_id": "12345678-1234-1234-1234-123456789abc",
        "branch": "branch",
        "base_commit": commit,
        "subject_commit": commit,
        "spec_sha256": h,
        "policy_sha256": h,
        "classification_input_sha256": h,
        "verification_level": "V0",
        "mode": "local",
        "checks": [
            {
                "check_id": name,
                "required": True,
                "status": "passed",
                "executions": [
                    {
                        "argv_template": argv,
                        "cwd_role": "isolated" if name.startswith("node_") else "original",
                        "timeout_seconds": timeout,
                        "returncode": 0,
                        "timed_out": False,
                        "stdout_bytes": 0,
                        "stderr_bytes": 0,
                        "stdout_sha256": h,
                        "stderr_sha256": h,
                        "stdout_raw_ref": "raw/stdout",
                        "stderr_raw_ref": "raw/stderr",
                        "stdout_log_ref": "log/stdout",
                        "stderr_log_ref": "log/stderr",
                        "stdout_overflow": False,
                        "stderr_overflow": False,
                        "cleanup": "confirmed",
                    }
                    for argv in ex
                ],
            }
            for (name, timeout), ex in zip(CHECKS, cmds, strict=True)
        ],
        "unverified_scenarios": [],
        "conclusion": "passed",
        "generated_at": "2026-10-30T00:00:00Z",
        "reproduce_command": ["aiflow", "verify"],
        "node_binding": {
            "profile": {"id": "node-v0", "revision": 1},
            "subject_tree": tree,
            "original_root": deepcopy(root_rec),
            "isolated_root": deepcopy(root_rec),
            "tracked_inputs": [
                {"path": "package-lock.json", "git_blob": commit, "sha256": h},
                {"path": "package.json", "git_blob": commit, "sha256": h},
            ],
            "installed_inputs": [],
            "environment_sha256": h,
            "semantic_contract_sha256": h,
            "execution_contract_sha256": h,
            "toolchain": {
                "platform": {"os": "windows", "arch": "x64"},
                "node_version": "1.2.3",
                "npm_version": "1.2.3",
                "node_source": "node_installation",
                "npm_source": "node_installation",
                "node_sha256": h,
                "npm_installation_sha256": h,
                "python_sha256": h,
                "git_sha256": h,
                "aiflow_runtime_sha256": h,
                "package_manager": "npm@1.2.3",
                "runtime_materials": [],
                "executed_tools": [
                    {
                        "role": "script_shell",
                        "root_role": "system",
                        "relative_path": "bin/shell",
                        "object_identity_sha256": h,
                        "content_sha256": h,
                        "source": "system",
                        "version": "1",
                    }
                ],
            },
        },
        "node_binding_sha256": "60cf7592b82b3384260dc7e6637984d81b33b641f2e462aaa0abe4c00faf7ea0",
    }
    assert ev30["schema_version"] == "3.0" and validate_contract("evidence", ev30)
    for rp in (False, True):
        with pytest.raises(AiflowError):
            validate_node_evidence(ev30, require_passed=rp)

    p30 = tmp_path / "p30"
    shutil.copytree(policies, p30)
    for p in p30.glob("*.yaml"):
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        d["policy_version"] = "3.0.0"
        if p.name == "verification-levels.yaml":
            d["profile"], d["levels"] = {"id": "node-v0", "revision": 1}, d["levels"][:1]
        p.write_text(yaml.safe_dump(d, sort_keys=False), encoding="utf-8")
    with pytest.raises(AiflowError):
        load_policy_bundle(tmp_path, policy_directory=p30)

    # Freshness and status do not pass legacy evidence when node_policy=True
    cur = {**legacy_evidence, "governance_only": True, "node_policy": True}
    assert evaluate_freshness("evidence", legacy_evidence, cur).status != "fresh"
    assert status_service._evidence_status(legacy_evidence, cur) != "passed"
    cur["node_policy"] = False
    assert evaluate_freshness("evidence", legacy_evidence, cur).status == "fresh"
    assert status_service._evidence_status(legacy_evidence, cur) == "passed"

    # CI, gate external evidence, V2 finalize
    with monkeypatch.context() as mp:
        ci_dir = tmp_path / "ci"
        ci_dir.mkdir()
        before = {
            p.relative_to(ci_dir): p.read_bytes() if p.is_file() else None
            for p in ci_dir.rglob("*")
        }
        mp.setattr(
            verification_service,
            "read_task_record_strict",
            lambda *a, **k: SimpleNamespace(task={"current_state": "VERIFIED"}),
        )
        mp.setattr(
            verification_service, "_ci_paths", lambda *a, **k: (ci_dir / "run", ci_dir / "out")
        )
        mp.setattr(verification_service, "_classification", lambda *a, **k: {})
        mp.setattr(verification_service, "load_policy_bundle", lambda *a, **k: node_policy)
        mp.setattr(
            verification_service,
            "run_node_process",
            lambda *a, **k: pytest.fail("forbidden"),
            raising=False,
        )
        forbid_calls(
            mp,
            (verification_service, "_abandon_interrupted_verification"),
            (verification_service, "load_task_record"),
            (verification_service, "run_execution"),
            (process_runner, "run_node_process"),
            (verification_service, "save_evidence"),
        )
        for opts in ({}, {"check_ids": ("contract",)}, {"abandon": True}, {"finalize": True}):
            with pytest.raises(AiflowError):
                verification_service.verify_task(ci_dir, "TASK-0001", ci=True, **opts)
            assert {
                p.relative_to(ci_dir): p.read_bytes() if p.is_file() else None
                for p in ci_dir.rglob("*")
            } == before

    with monkeypatch.context() as mp:
        mp.setattr(gate, "read_task_record_strict", lambda *a, **k: SimpleNamespace(task={}))
        mp.setattr(gate, "collect_git_context", lambda *a, **k: None)
        mp.setattr(gate, "read_task_json", lambda *a, **k: {})
        mp.setattr(gate, "load_policy_bundle", lambda *a, **k: node_policy)
        forbid_calls(mp, (gate, "resolve_task_path"))
        with pytest.raises(AiflowError):
            gate.evaluate_gate(tmp_path, "TASK-0001", evidence_path=tmp_path / "external.json")

    with monkeypatch.context() as mp:
        mp.setattr(
            verification_service, "load_task_record", lambda *a: SimpleNamespace(task={}, events=[])
        )
        mp.setattr(
            verification_service,
            "_classification",
            lambda *a: {"effective_verification_level": "V2"},
        )
        mp.setattr(verification_service, "load_policy_bundle", lambda *a: node_policy)
        forbid_calls(
            mp, (verification_service, "_read_spec"), (verification_service, "save_evidence")
        )
        with pytest.raises(AiflowError):
            verification_service.verify_task(tmp_path, "TASK-0001", actor="reviewer", finalize=True)


def test_policy_trust_recovery_and_revalidation_gates(
    tmp_path: Path,
    policies: Path,
    monkeypatch: pytest.MonkeyPatch,
    node_policy: PolicyBundle,
    legacy_evidence: dict,
) -> None:
    cli_args = ["approve", "TASK-0001", "--type", "code", "--actor", "reviewer", "--reason", "test"]
    for failure in ("missing", "damaged", "unsupported"):
        with monkeypatch.context() as mp:
            sub = tmp_path / f"trust-{failure}"
            _corrupt_policy(sub, policies, failure, with_schemas=True)
            marker, task_f, ev_f = (
                sub / approval.APPROVAL_MARKER,
                sub / "task.json",
                sub / "events.jsonl",
            )
            marker.write_bytes(b'{"synthetic":true}')
            task_f.write_bytes(b"synthetic task before recovery")
            ev_f.write_bytes(b"synthetic event before recovery")
            mp.setattr(
                approval, "resolve_task_path", lambda _r, _t, *parts, s=sub: s.joinpath(*parts)
            )
            forbid_calls(mp, (approval, "_complete_marker"), (approval, "atomic_write_json"))
            with pytest.raises(AiflowError):
                approval.approve_task(
                    sub, "TASK-0001", approval_type="code", actor="reviewer", reason="test"
                )
            assert marker.read_bytes() == b'{"synthetic":true}'
            marker.unlink()
            forbid_calls(mp, (approval, "load_task_record"), (approval, "read_task_record_strict"))
            with pytest.raises(AiflowError):
                approval.approve_task(
                    sub, "TASK-0001", approval_type="code", actor="reviewer", reason="test"
                )
            mp.setattr(cli, "resolve_repository_root", lambda _p, s=sub: s)
            assert cli.main(cli_args) != 0 and not marker.exists()
            assert (
                task_f.read_bytes() == b"synthetic task before recovery"
                and ev_f.read_bytes() == b"synthetic event before recovery"
            )

        with monkeypatch.context() as mp:
            vsub = tmp_path / f"vtrust-{failure}"
            _corrupt_policy(vsub, policies, failure)
            tf = vsub / ".ai/tasks/TASK-0001/task.json"
            tf.parent.mkdir(parents=True)
            tf.write_bytes(b"t")
            ef = tf.parent / "events.jsonl"
            ef.write_bytes(b"e")
            forbid_calls(
                mp,
                (verification_service, "load_task_record"),
                (verification_service, "read_task_record_strict"),
                (verification_service, "_abandon_interrupted_verification"),
                (verification_service, "save_evidence"),
            )
            for ep in ("verify", "finalize", "abandon", "direct_finalize"):
                with pytest.raises(AiflowError):
                    _invoke_verify(vsub, ep)
            assert tf.read_bytes() == b"t" and ef.read_bytes() == b"e"

    # Valid Python v1/v2 policies still reach recovery
    for major in (1, 2):
        with monkeypatch.context() as mp:
            sub = tmp_path / f"py-{major}"
            sub.mkdir()
            if major == 1:
                _legacy_v1_bundle(sub)
                shutil.copytree(sub / "legacy-v1", sub / ".ai/policy")
            else:
                shutil.copytree(ROOT / ".ai/policy", sub / ".ai/policy")
            marker = sub / approval.APPROVAL_MARKER
            marker.write_bytes(b'{"synthetic":true}')
            sentinel, calls = object(), []
            mp.setattr(
                approval, "resolve_task_path", lambda *a, s=sub, m=marker: s if len(a) == 2 else m
            )
            mp.setattr(
                approval,
                "_complete_marker",
                lambda r, t, c=calls, sn=sentinel: c.append((r, t)) or sn,
            )
            assert (
                approval.approve_task(
                    sub, "TASK-0001", approval_type="code", actor="reviewer", reason="test"
                )
                is sentinel
            )
            assert calls == [(sub, "TASK-0001")] and marker.read_bytes() == b'{"synthetic":true}'

    class RecoveryReadReached(Exception):
        pass

    for major in (1, 2):
        with monkeypatch.context() as mp:
            legacy = (
                _legacy_v1_bundle(tmp_path / f"lv-{major}")
                if major == 1
                else load_policy_bundle(ROOT)
            )
            mp.setattr(verification_service, "load_policy_bundle", lambda *a, lg=legacy: lg)
            for name in ("load_task_record", "_abandon_interrupted_verification"):
                mp.setattr(
                    verification_service,
                    name,
                    lambda *a, **kw: (_ for _ in ()).throw(RecoveryReadReached()),
                )
            for ep in ("verify", "finalize", "abandon", "direct_finalize"):
                with pytest.raises(RecoveryReadReached):
                    _invoke_verify(tmp_path, ep)

    root_py_policy = load_policy_bundle(ROOT)
    for ep in ("service", "cli"):
        with monkeypatch.context() as mp:
            mp.setattr(
                approval, "resolve_task_path", lambda _r, _t, *parts: tmp_path.joinpath(*parts)
            )
            mp.setattr(approval, "load_policy_bundle", lambda *a, p=root_py_policy: p)
            mp.setattr(
                approval,
                "load_task_record",
                lambda *a, **kw: (_ for _ in ()).throw(RecoveryReadReached()),
            )
            forbid_calls(mp, (approval, "read_task_record_strict"))
            with pytest.raises(RecoveryReadReached):
                if ep == "service":
                    approval.approve_task(
                        tmp_path, "TASK-0001", approval_type="code", actor="reviewer", reason="test"
                    )
                else:
                    mp.setattr(cli, "resolve_repository_root", lambda _p: tmp_path)
                    cli.main(cli_args)

    # Nonregular approval marker rejected & preserved
    for kind in ("directory", "dangling_link", "special"):
        for ep in ("service", "cli"):
            with monkeypatch.context() as mp:
                sub = tmp_path / f"nr-{kind}-{ep}"
                sub.mkdir()
                marker, injected = sub / approval.APPROVAL_MARKER, False
                if kind == "directory":
                    marker.mkdir()
                    (marker / "keep").write_bytes(b"preserve directory entry")
                elif kind == "dangling_link":
                    try:
                        marker.symlink_to("missing-target")
                    except OSError:
                        marker.write_bytes(b"synthetic link stand-in")
                        injected = True
                else:
                    marker.write_bytes(b"synthetic special-file stand-in")
                    injected = True
                if injected:
                    orig_lstat = Path.lstat
                    sim_mode = stat.S_IFLNK if kind == "dangling_link" else stat.S_IFIFO
                    mp.setattr(
                        Path,
                        "lstat",
                        lambda p, *a, m=marker, ol=orig_lstat, sm=sim_mode, **kw: (
                            SimpleNamespace(st_mode=sm, st_file_attributes=0)
                            if p == m
                            else ol(p, *a, **kw)
                        ),
                    )
                mp.setattr(
                    approval, "resolve_task_path", lambda _r, _t, *parts, s=sub: s.joinpath(*parts)
                )
                forbid_calls(
                    mp,
                    (approval, "load_task_record"),
                    (approval, "load_policy_bundle"),
                    (approval, "_complete_marker"),
                    (approval, "atomic_write_json"),
                )
                if ep == "service":
                    with pytest.raises(AiflowError):
                        approval.approve_task(
                            sub, "TASK-0001", approval_type="code", actor="reviewer", reason="test"
                        )
                else:
                    mp.setattr(cli, "resolve_repository_root", lambda _p, s=sub: s)
                    assert cli.main(cli_args) != 0
                if kind == "directory":
                    assert (
                        marker.is_dir()
                        and (marker / "keep").read_bytes() == b"preserve directory entry"
                    )
                elif kind == "dangling_link" and not injected:
                    assert marker.is_symlink() and marker.readlink() == Path("missing-target")
                else:
                    assert marker.read_bytes() == (
                        b"synthetic link stand-in"
                        if kind == "dangling_link"
                        else b"synthetic special-file stand-in"
                    )

    # Failed revalidation blocks verify/approval/gate/status
    for mode in ("schema_error", "schema_invalid"):
        with monkeypatch.context() as mp:
            mp.setattr(
                policy_module,
                "validate_contract",
                lambda *_a, m=mode, **_kw: (
                    (_ for _ in ()).throw(OSError("err")) if m == "schema_error" else ["fail"]
                ),
            )
            mp.setattr(verification_service, "load_policy_bundle", lambda *a: node_policy)
            forbid_calls(
                mp,
                (verification_service, "load_task_record"),
                (verification_service, "_abandon_interrupted_verification"),
                (verification_service, "save_evidence"),
            )
            for ep in ("verify", "finalize", "abandon", "direct_finalize"):
                with pytest.raises(AiflowError):
                    _invoke_verify(tmp_path, ep)

            for has_marker in (False, True):
                sub = tmp_path / f"reval-{mode}-{has_marker}"
                sub.mkdir(exist_ok=True)
                m = sub / approval.APPROVAL_MARKER
                if has_marker:
                    m.write_bytes(b"preserve synthetic marker")
                mp.setattr(
                    approval, "resolve_task_path", lambda _r, _t, *parts, s=sub: s.joinpath(*parts)
                )
                mp.setattr(approval, "load_policy_bundle", lambda *a: node_policy)
                mp.setattr(
                    approval,
                    "read_task_record_strict",
                    lambda *a: SimpleNamespace(task={}, events=[]),
                )
                forbid_calls(
                    mp,
                    (approval, "load_task_record"),
                    (approval, "_complete_marker"),
                    (approval, "atomic_write_json"),
                )
                with pytest.raises(AiflowError):
                    approval.approve_task(
                        sub, "TASK-0001", approval_type="code", actor="reviewer", reason="test"
                    )
                if has_marker:
                    assert m.read_bytes() == b"preserve synthetic marker"

            mp.setattr(gate, "read_task_record_strict", lambda *a: SimpleNamespace(task={}))
            mp.setattr(gate, "collect_git_context", lambda *a: None)
            mp.setattr(gate, "read_task_json", lambda *a, **k: {})
            mp.setattr(gate, "load_policy_bundle", lambda *a: node_policy)
            forbid_calls(mp, (gate, "resolve_task_path"))
            for ext in (False, True):
                with pytest.raises(AiflowError):
                    gate.evaluate_gate(
                        tmp_path,
                        "TASK-0001",
                        evidence_path=tmp_path / "external.json" if ext else None,
                    )

            mp.setattr(status_service, "load_policy_bundle", lambda *a: node_policy)
            mp.setattr(status_service, "resolve_task_path", lambda *a: tmp_path / "missing-spec")
            mp.setattr(status_service, "parse_decision_units", lambda *a: [])
            assert (
                status_service._current_facts(
                    tmp_path,
                    "TASK-0001",
                    {},
                    observed_head="a" * 40,
                    classification=None,
                    events=(),
                )["node_policy"]
                is True
            )
            assert (
                status_service._evidence_status(
                    legacy_evidence,
                    {**legacy_evidence, "governance_only": True, "node_policy": True},
                )
                != "passed"
            )


def _node_service_claim(facts, *, outcome: str) -> dict:
    from aiflow.evidence import _node_digest, _node_evidence_plan

    plan = _node_evidence_plan("V0")
    checks = []
    for index, check in enumerate(plan["checks"]):
        executions = []
        if outcome == "passed" or outcome == "failed" and index == 0:
            for fixed in plan["executions"]:
                if fixed["check_ids"] != [check["check_id"]]:
                    continue
                ex = {k: v for k, v in fixed.items() if k != "check_ids"}
                ex.update(
                    returncode=0 if outcome == "passed" else 1,
                    timed_out=False,
                    duration_ms=1,
                    stdout_overflow=False,
                    stderr_overflow=False,
                    cleanup="confirmed",
                    execution_error=False,
                )
                for stream in ("stdout", "stderr"):
                    prefix = f"logs/{facts.run_id}/node/raw/{fixed['execution_id']}/{stream}"
                    ex[stream] = {
                        "bytes": 0,
                        "sha256": hashlib.sha256(b"").hexdigest(),
                        "raw_ref": prefix + ".raw",
                        "log_ref": prefix + ".log",
                    }
                executions.append(ex)
        checks.append(
            {
                "check_id": check["check_id"],
                "required": True,
                "status": outcome if executions else "unverified",
                "executions": executions,
            }
        )
    binding = {
        "profile": {"id": "agent-bridge-node", "revision": 1},
        "subject_tree": "c" * 40,
        "prepared": {
            "ref": f"logs/node-prepared/{'d' * 64}/prepared.json",
            "size": 1,
            "sha256": "d" * 64,
        },
        "run": {"ref": f"logs/{facts.run_id}/node/run.json", "size": 1, "sha256": "e" * 64},
        "materials_sha256": "f" * 64,
        "semantic_contract_sha256": "a" * 64,
        "execution_contract_sha256": _node_digest(plan),
        "environment_sha256": "b" * 64,
        "coverage": None,
    }
    value = {
        "schema_version": "3.1",
        **{
            k: getattr(facts, k)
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
            )
        },
        "decision_unit_ids": list(facts.decision_unit_ids),
        "checks": checks,
        "unverified_scenarios": [r["check_id"] for r in checks if r["status"] == "unverified"],
        "conclusion": "passed" if outcome == "passed" else "failed",
        "reproduce_command": list(facts.reproduce_command),
        "node_binding": binding,
        "node_binding_sha256": _node_digest(binding),
    }
    validate_node_evidence(value)
    assert validate_contract("evidence", value) == []
    return value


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

    monkeypatch.setattr(verification_service, "transition_task_record", transition)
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
    import aiflow.evidence as evidence_module

    for outcome in ("failed", "unverified"):
        with monkeypatch.context() as mp:
            seam = _make_service_tx(tmp_path / f"neg-{outcome}", mp, node_policy)
            produced: list[dict] = []
            mp.setattr(
                seam.runtime,
                "execute_node_verification",
                lambda *a, p=produced, oc=outcome, **kw: (
                    p.append(v := _node_service_claim(kw["facts"], outcome=oc)) or v
                ),
            )
            res = verification_service._verify_node_local(**seam.arguments)
            assert (
                res.conclusion == "failed"
                and res.state == "FAILED"
                and res.reason_codes == ("NODE_MATERIALS_UNAVAILABLE",)
            )
            assert seam.events == ["verification_started", "verification_failed"]
            assert json.loads(seam.state_file.read_text("utf-8"))["state"] == "FAILED"
            for path in (seam.directory / "evidence.json", seam.run / "evidence.json"):
                assert json.loads(path.read_text("utf-8")) == produced[0]

    for current, passed in ((False, False), (True, False), (False, True)):
        with monkeypatch.context() as mp:
            seam = _make_service_tx(tmp_path / f"refuse-{current}-{passed}", mp, node_policy)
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
                lambda *a, c=current, p=passed: seam.runtime.NodeEvidenceFacts(
                    c, p, ("NODE_EVIDENCE_STALE",), None, None, None
                ),
            )
            forbid_calls(
                mp,
                (verification_service, "save_evidence"),
                (verification_service, "_finish_local_verification"),
            )
            with pytest.raises(AiflowError) as caught:
                verification_service._verify_node_local(**seam.arguments)
            assert caught.value.code == "NODE_EVIDENCE_STALE" and seam.events == [
                "verification_started"
            ]
            assert json.loads(seam.state_file.read_text("utf-8"))["state"] == "VERIFYING"
            assert (
                sentinel.read_bytes() == b"preserve earlier evidence"
                and raw.read_bytes() == b"preserve run originals"
            )
            assert not (seam.run / "evidence.json").exists()

    for phase in ("execute", "save"):
        with monkeypatch.context() as mp:
            seam = _make_service_tx(tmp_path / f"int-{phase}", mp, node_policy)
            sentinel, raw = seam.directory / "evidence.json", seam.run / "node/raw/failure.txt"
            sentinel.write_bytes(b"preserve earlier evidence")

            def execute(*_a, ph=phase, r=raw, **kw):
                r.parent.mkdir(parents=True)
                r.write_bytes(b"preserve interrupted run")
                if ph == "execute":
                    raise StorageError(
                        "synthetic execution interruption", code="NODE_TEST_INTERRUPTED"
                    )
                return _node_service_claim(kw["facts"], outcome="failed")

            actual_write = evidence_module.atomic_write_json

            def write(path, value, s=sentinel, run=seam.run, aw=actual_write):
                if path == s:
                    assert (run / "evidence.json").is_file()
                    raise StorageError(
                        "synthetic current-evidence failure", code="NODE_TEST_INTERRUPTED"
                    )
                return aw(path, value)

            mp.setattr(seam.runtime, "execute_node_verification", execute)
            mp.setattr(evidence_module, "atomic_write_json", write)
            forbid_calls(mp, (verification_service, "_finish_local_verification"))
            with pytest.raises(StorageError) as caught:
                verification_service._verify_node_local(**seam.arguments)
            assert caught.value.code == "NODE_TEST_INTERRUPTED" and seam.events == [
                "verification_started"
            ]
            assert json.loads(seam.state_file.read_text("utf-8"))["state"] == "VERIFYING"
            assert (
                sentinel.read_bytes() == b"preserve earlier evidence"
                and raw.read_bytes() == b"preserve interrupted run"
            )
            if phase == "save":
                archived = json.loads((seam.run / "evidence.json").read_text("utf-8"))
                validate_node_evidence(archived)
                assert archived["conclusion"] == "failed"
            else:
                assert not (seam.run / "evidence.json").exists()

    legacy = load_policy_bundle(ROOT)
    for abandon in (False, True):
        with monkeypatch.context() as mp:
            sub = tmp_path / f"py-mat-{abandon}"
            sub.mkdir()
            sentinel = sub / "preserve.txt"
            sentinel.write_bytes(b"unrelated caller state")
            mp.setattr(verification_service, "_verification_policy", lambda *a: legacy)
            forbid_calls(
                mp,
                *(
                    (verification_service, n)
                    for n in (
                        "load_task_record",
                        "read_task_record_strict",
                        "_classification",
                        "save_evidence",
                        "_abandon_interrupted_verification",
                        "transition_task_record",
                    )
                ),
            )
            with pytest.raises(AiflowError) as caught:
                verification_service.verify_task(
                    sub,
                    "TASK-0001",
                    actor="reviewer",
                    node_materials_sha256="a" * 64,
                    abandon=abandon,
                    reason="not a Node profile",
                )
            assert (
                caught.value.code == "NODE_MATERIALS_UNEXPECTED"
                and list(sub.iterdir()) == [sentinel]
                and sentinel.read_bytes() == b"unrelated caller state"
            )


@pytest.fixture
def code_marker_values():
    from aiflow.review_service import _context_digest
    from aiflow.state import TRANSITIONS, create_record_event, create_transition_event

    task = json.loads((ROOT / "tests/fixtures/contracts/valid/task.json").read_text("utf-8"))
    instant = "2026-10-31T00:00:00Z"
    task.update(subject_commit="2" * 40, frozen_spec_sha256="b" * 64, spec_frozen_at=instant)
    events = [
        create_record_event(
            task,
            event_type="task_created",
            actor="author",
            payload={},
            sequence=1,
            occurred_at=instant,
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
                occurred_at=instant,
            )
        )
        task = {**task, "current_state": target, "updated_at": instant}
    context = {
        "schema_version": "1.0",
        "review_stage": "implementation",
        "task_id": "TASK-0001",
        "decision_unit_ids": ["DU-001"],
        "repository_id": task["repository_id"],
        "branch": task["branch"],
        "base_commit": task["base_commit"],
        "subject_commit": task["subject_commit"],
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
        "recorded_at": instant,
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
            occurred_at=instant,
        )
    )
    prior = {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "decision_unit_id": "DU-001",
        "approval_type": "spec",
        "actor": "project-owner",
        "reason": "Pure fixture",
        "approved_at": instant,
        "base_commit": task["base_commit"],
        "subject_commit": task["subject_commit"],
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
        occurred_at=instant,
    )
    marker = {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "task": {**task, "current_state": "APPROVED_FOR_MERGE", "updated_at": instant},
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


def _other_marker(values: dict, kind: str):
    from aiflow.state import create_record_event, create_transition_event

    task, prior = dict(values["current_task"]), deepcopy(values["current_approvals"])
    candidate = deepcopy(prior[0])
    if kind == "spec":
        task["current_state"], events, prior = (
            "WAITING_FOR_SPEC_REVIEW",
            values["current_events"][:3],
            [],
        )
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
    else:
        events = values["current_events"]
        candidate.update(
            approval_type="action",
            action_sha256="a" * 64,
            expires_at="2050-01-01T00:00:00Z",
            single_use=True,
        )
        event = create_record_event(
            task,
            event_type="approval_recorded",
            actor="project-owner",
            payload={"approval_type": "action", "approvals": [candidate]},
            sequence=len(events) + 1,
            occurred_at=task["updated_at"],
        )
    marker = {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "task": {**task, "current_state": event["to_state"], "updated_at": event["occurred_at"]},
        "event": event,
        "approvals": [*prior, candidate],
    }
    return marker, task, events, prior


def test_pure_node_marker_phases_envelopes_and_rejections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    node_policy: PolicyBundle,
    code_marker_values: dict,
) -> None:
    from aiflow.state import create_record_event
    from aiflow.task_service import TaskRecord

    for phase in ("pending", "ledger_written", "event_applied"):
        vals = deepcopy(code_marker_values)
        if phase != "pending":
            vals["current_approvals"] = deepcopy(vals["marker"]["approvals"])
        if phase == "event_applied":
            vals["current_task"] = deepcopy(vals["marker"]["task"])
            vals["current_events"].append(deepcopy(vals["marker"]["event"]))
        approval._validate_node_code_approval_marker(**vals)

    for stage in ("implementation", "design"):
        vals = deepcopy(code_marker_values)
        ref = {
            **vals["marker"]["event"]["payload"]["structured_review"],
            "review_id": "REV-0003",
            "review_stage": stage,
        }
        vals["current_events"].append(
            create_record_event(
                vals["current_task"],
                event_type="review_recorded",
                actor="new-reviewer",
                payload=ref,
                sequence=len(vals["current_events"]) + 1,
                occurred_at="2026-10-31T00:00:00Z",
            )
        )
        vals["marker"]["event"]["sequence"] = len(vals["current_events"]) + 1
        if stage == "design":
            approval._validate_node_code_approval_marker(**vals)
        else:
            with pytest.raises(AiflowError):
                approval._validate_node_code_approval_marker(**vals)

    def _ctx_mut(v: dict, k: str, val: str) -> None:
        v["review_context"][k] = val
        _rebind_marker_context(v, v["review_context"])

    marker_muts = (
        lambda v, m, e, c: m.__setitem__("unknown", True),
        lambda v, m, e, c: m.__setitem__("schema_version", "2.0"),
        lambda v, m, e, c: m.__setitem__("task_id", "TASK-9999"),
        lambda v, m, e, c: m["task"].__setitem__("goal", "unrelated task rewrite"),
        lambda v, m, e, c: e.__setitem__("sequence", float(e["sequence"])),
        lambda v, m, e, c: e.__setitem__("sequence", True),
        lambda v, m, e, c: e.__setitem__("actor", "other"),
        lambda v, m, e, c: e.__setitem__("event_type", "approval_recorded"),
        lambda v, m, e, c: e["payload"].__setitem__("unknown", True),
        lambda v, m, e, c: e["payload"].__setitem__("approval_type", []),
        lambda v, m, e, c: m["approvals"].__setitem__(
            0, {**m["approvals"][0], "reason": "rewritten"}
        ),
        lambda v, m, e, c: (
            e["payload"]["approvals"].append(deepcopy(c)) or m["approvals"].append(deepcopy(c))
        ),
        lambda v, m, e, c: c.__setitem__("subject_commit", "f" * 40),
        lambda v, m, e, c: c.__setitem__("spec_sha256", "f" * 64),
        lambda v, m, e, c: c.__setitem__("policy_sha256", "f" * 64),
        lambda v, m, e, c: c.__setitem__("evidence_sha256", "f" * 64),
        lambda v, m, e, c: c.__setitem__("decision_unit_id", "DU-999"),
        lambda v, m, e, c: e["payload"]["structured_review"].__setitem__("revision", 1.0),
        lambda v, m, e, c: v["current_events"][-1]["payload"].__setitem__("review_id", "REV-0999"),
        lambda v, m, e, c: v["implementation_review"].__setitem__("outcome", "REQUEST_CHANGES"),
        lambda v, m, e, c: _ctx_mut(v, "evidence_sha256", "f" * 64),
        lambda v, m, e, c: _ctx_mut(v, "classification_input_sha256", "f" * 64),
        lambda v, m, e, c: _ctx_mut(v, "branch", "other"),
    )
    for mut in marker_muts:
        vals = deepcopy(code_marker_values)
        m, e = vals["marker"], vals["marker"]["event"]
        mut(vals, m, e, e["payload"]["approvals"][0])
        with pytest.raises(AiflowError):
            approval._validate_node_code_approval_marker(**vals)

    for kind in ("spec", "action"):
        marker, task, events, prior = _other_marker(code_marker_values, kind)
        args = dict(
            task_id="TASK-0001", current_task=task, current_events=events, current_approvals=prior
        )
        approval._validate_node_approval_marker_envelope(marker, **args)
        marker["task"]["goal"] = "unrelated rewrite"
        with pytest.raises(AiflowError):
            approval._validate_node_approval_marker_envelope(marker, **args)

    for kind in ("spec", "action", "code"):
        with monkeypatch.context() as mp:
            if kind == "code":
                marker = deepcopy(code_marker_values["marker"])
                task, events, prior = (
                    code_marker_values[k]
                    for k in ("current_task", "current_events", "current_approvals")
                )
            else:
                marker, task, events, prior = _other_marker(code_marker_values, kind)
            marker["task"]["goal"] = "unrelated rewrite"
            mp.setattr(approval, "load_policy_bundle", lambda *_: node_policy)
            mp.setattr(approval, "read_task_json", lambda *_, m=marker: m)
            mp.setattr(
                approval,
                "read_task_record_strict",
                lambda *_, t=task, e=events: TaskRecord(t, tuple(e)),
            )
            mp.setattr(approval, "_load_approvals", lambda *_, p=prior: p)
            forbid_calls(
                mp,
                (approval, "atomic_write_json"),
                (approval, "_persist_event_and_task"),
                (approval, "_remove_marker"),
            )
            with pytest.raises(AiflowError):
                approval._complete_marker(tmp_path, "TASK-0001")


@pytest.mark.parametrize(
    "fault", [None, "extra", "reference", "unregistered", "float_revision", "later_rejection"]
)
def test_pending_marker_audit_path_requires_current_registered_bindings(
    tmp_path: Path, code_marker_values: dict, fault: str | None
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
        repository_id=task["repository_id"],
        branch=task["branch"],
        base_commit=task["base_commit"],
        subject_commit=task["subject_commit"],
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
    digest, review, reference = (
        context["context_sha256"],
        values["implementation_review"],
        values["marker"]["event"]["payload"]["structured_review"],
    )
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
    (directory / "reviews").mkdir(parents=True)
    (directory / "review-contexts").mkdir()
    (directory / "task.yaml").write_text(yaml.safe_dump(task), encoding="utf-8")
    (directory / "events.jsonl").write_bytes(
        b"".join(runtime._canonical(e) + b"\n" for e in events)
    )
    for name, val in [
        ("approvals.json", values["current_approvals"]),
        ("classification.json", classification),
        ("evidence.json", evidence),
        ("reviews/REV-0002-r0001.json", review),
        (f"review-contexts/{digest}.json", context),
    ]:
        (directory / name).write_bytes(runtime._canonical(val))
    if fault == "extra":
        values["marker"]["unknown"] = True
    elif fault == "reference":
        reference["context_sha256"] = "f" * 64
    elif fault == "unregistered":
        reference["review_id"] = "REV-0999"
    elif fault == "float_revision":
        reference["revision"] = 1.0
    marker = directory / "approval_pending.json"
    if fault == "later_rejection":
        (directory / "reviews/REV-0003-r0001.json").write_bytes(
            runtime._canonical({**review, "review_id": "REV-0003", "outcome": "REQUEST_CHANGES"})
        )
        events.append(
            create_record_event(
                task,
                event_type="review_recorded",
                actor="reviewer",
                payload={
                    "review_id": "REV-0003",
                    "revision": 1,
                    "review_stage": "implementation",
                    "context_sha256": digest,
                },
                sequence=len(events) + 1,
                occurred_at=task["updated_at"],
            )
        )
        values["marker"]["event"]["sequence"] = len(events) + 1
        (directory / "events.jsonl").write_bytes(
            b"".join(runtime._canonical(e) + b"\n" for e in events)
        )
    original = runtime._canonical(values["marker"])
    marker.write_bytes(original)
    current = read_task_record_strict(tmp_path, "TASK-0001")
    if fault is not None:
        with pytest.raises(AiflowError):
            runtime._governance_snapshot(tmp_path, "TASK-0001", current.events)
    else:
        assert (
            ".ai/tasks/TASK-0001/approval_pending.json"
            in runtime._governance_snapshot(tmp_path, "TASK-0001", current.events)["paths"]
        )
    assert marker.read_bytes() == original
