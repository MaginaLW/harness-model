"""Portable policy and entry-point boundaries for the second Node profile.

These logical contracts do not establish ordinary-wheel runtime provenance.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from _support import run_git
from node_helpers import (
    forbid_calls,
    node_policy_documents,
    observe_errors,
    tree_bytes,
    write_node_policy,
)

from aiflow.errors import AiflowError
from aiflow.policy import POLICY_FILES, load_policy_bundle
from aiflow.verification_level import determine_verification_level

ROOT = Path(__file__).resolve().parents[2]
V2_EXTRA = ("acceptance", "integration", "targeted_mutation", "independent_verifier")
LOW_RISK = {
    "mechanical": True,
    "behavior_changed": False,
    "code_modified": False,
    "interaction_scope": "local",
    "regression_risk": False,
    "error_detectability": "high",
}


def node_documents(revision: int = 2) -> dict[str, dict]:
    return node_policy_documents(revision)


def write_policy(root: Path, documents: dict[str, dict]) -> Path:
    return write_node_policy(root / ".ai/policy", documents)


def _forbid_v2_service(monkeypatch: pytest.MonkeyPatch, bundle: object, level: str) -> list:
    import aiflow.verification_service as service

    monkeypatch.setattr(service, "_verification_policy", lambda _: bundle)
    monkeypatch.setattr(
        service, "_classification", lambda *_: {"effective_verification_level": level}
    )
    return forbid_calls(
        monkeypatch,
        *(
            (service, n)
            for n in (
                "load_task_record",
                "read_task_record_strict",
                "_execute_plan",
                "_finalize_v2_task",
            )
        ),
        message="Invalid V2 selector or boundary reached recovery/execution",
    )


def test_explicit_node_revisions_and_v2_check_structure(tmp_path: Path) -> None:
    for rev in (1, 2):
        sub = tmp_path / f"rev-{rev}"
        directory = write_policy(sub, node_documents(rev))
        before = {n: (directory / n).read_bytes() for n in POLICY_FILES}
        bundle = load_policy_bundle(sub)
        assert bundle.policy_version == {1: "3.1.0", 2: "3.2.0"}[rev]
        for level in ("V0", "V1", "V2"):
            unit = {"decision_unit_id": "DU-001", "change_characteristics": deepcopy(LOW_RISK)}
            if level == "V1":
                unit["change_characteristics"].update(code_modified=True, mechanical=False)
            elif level == "V2":
                unit["verification_requirements"] = {"targeted_mutation_required": True}
            decision = determine_verification_level(unit, bundle)
            assert decision.level == level
            assert bool(decision.blocking_reasons) is (rev == 1 and level == "V2")
        assert {n: (directory / n).read_bytes() for n in POLICY_FILES} == before

    levels = load_policy_bundle(tmp_path / "rev-2").documents["verification-levels.yaml"]["levels"]
    v0, v1, v2 = (row["checks"] for row in levels)
    assert v1[: len(v0)] == v0 and v2[: len(v1)] == v1 and len(v2) == 13
    assert all(
        r == {"id": n, "required": True, "timeout_seconds": 30}
        for n, r in zip(V2_EXTRA, v2[-4:], strict=True)
    )
    assert [v1[-2]["threshold"], v1[-1]["threshold"]] == [85, 90]


def test_actual_node_v2_plan_shares_only_the_product_suite_and_binds_fixed_flags(
    tmp_path: Path,
) -> None:
    from aiflow.node_execution import node_execution_contract
    from aiflow.verification import NodePlanBindings, VerificationContext, parse_verification_plan

    write_policy(tmp_path, node_documents())
    owned = tmp_path / "checkout"
    roles = NodePlanBindings(
        "node.exe",
        "npm-cli.js",
        "git.exe",
        owned,
        tmp_path / "user.npmrc",
        tmp_path / "global.npmrc",
        tmp_path / "coverage",
        tmp_path / "expected.json",
        tmp_path / "sources.json",
    )
    context = VerificationContext(
        tmp_path,
        "TASK-0001",
        "a" * 40,
        "b" * 40,
        "python.exe",
        "IMUT-0123456789abcdef",
        node_bindings=roles,
    )
    plan = parse_verification_plan(load_policy_bundle(tmp_path), context, level="V2")
    assert plan.valid and len(plan.checks) == 13 and len(plan.executions) == 10
    assert [r.check_id for r in plan.checks] == [
        "contract",
        "scope",
        "smoke",
        "node_build",
        "node_check",
        "diff_whitespace",
        "ts_coverage",
        "ts_total_lines",
        "ts_diff_lines",
        *V2_EXTRA,
    ]
    suite, helper = plan.executions[-2:]
    assert suite.check_ids == ("ts_coverage", "acceptance", "integration") and helper.check_ids == (
        "ts_coverage",
    )
    assert (
        suite.timeout_seconds == 600
        and helper.timeout_seconds == 30
        and suite.cwd == helper.cwd == owned
    )
    assert suite.argv[-5:] == (
        f"--config={owned / 'vitest.config.ts'}",
        "--dangerouslyIgnoreUnhandledErrors=false",
        "--reporter=default",
        "--reporter=json",
        f"--outputFile.json={tmp_path / 'vitest.json'}",
    )
    public_suite, _ = node_execution_contract(plan, context)["executions"][-2:]
    assert public_suite["check_ids"] == ["ts_coverage", "acceptance", "integration"]
    assert public_suite["argv_template"][-5:] == [
        "--config={node_source_config}",
        "--dangerouslyIgnoreUnhandledErrors=false",
        "--reporter=default",
        "--reporter=json",
        "--outputFile.json={node_product_report}",
    ]
    assert "--coverage.provider=istanbul" in public_suite["argv_template"]


def test_node_v2_policy_rejections_and_cross_label_guards(tmp_path: Path) -> None:
    def reject(name: str, mutate) -> None:
        sub = tmp_path / name
        docs = node_documents()
        mutate(docs)
        write_policy(sub, docs)
        with pytest.raises(AiflowError):
            load_policy_bundle(sub)

    for index in range(13):
        reject(
            f"omit-{index}",
            lambda d, i=index: d["verification-levels.yaml"]["levels"][2]["checks"].pop(i),
        )

    def _mutate_checks(fault: str, d: dict) -> None:
        checks = d["verification-levels.yaml"]["levels"][2]["checks"]
        if fault == "order":
            checks[-1], checks[-2] = checks[-2], checks[-1]
        elif fault == "duplicate":
            checks.append(deepcopy(checks[-1]))
        elif fault == "threshold":
            checks[7]["threshold"] = 84
        else:
            k, v = {
                "nonrequired": ("required", False),
                "timeout": ("timeout_seconds", 31),
                "argv": ("command", ["arbitrary"]),
                "bool-timeout": ("timeout_seconds", True),
            }[fault]
            checks[-1][k] = v

    for fault in (
        "order",
        "duplicate",
        "nonrequired",
        "timeout",
        "argv",
        "threshold",
        "bool-timeout",
    ):
        reject(f"chk-{fault}", lambda d, f=fault: _mutate_checks(f, d))

    for i, (ver, rev) in enumerate(
        (("3.1.0", 2), ("3.2.0", 1), ("3.3.0", 2), ("3.2.0", True), ("3.2.0", 2.0))
    ):

        def _cross(d: dict, v=ver, r=rev) -> None:
            for doc in d.values():
                doc["policy_version"] = v
            d["verification-levels.yaml"]["profile"]["revision"] = r

        reject(f"cross-{i}", _cross)

    for where in ("hard-rules.yaml", "routing.yaml", "permissions.yaml"):
        reject(
            f"mark-{where}",
            lambda d, w=where: d[w].__setitem__(
                "profile", {"id": "agent-bridge-node", "revision": 2}
            ),
        )


def test_node_ci_profile_cli_and_selector_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aiflow.initialization as initialization
    import aiflow.verification_service as service
    from aiflow.cli import build_parser

    for rev in (1, 2):
        sub = tmp_path / f"ci-{rev}"
        write_policy(sub, node_documents(rev))
        for opts in ({}, {"finalize": True}, {"abandon": True}):
            attempts = forbid_calls(
                monkeypatch,
                (service, "load_task_record"),
                (service, "read_task_record_strict"),
                (service, "_execute_plan"),
            )
            with pytest.raises(AiflowError) as caught:
                service.verify_task(sub, "TASK-0001", ci=True, **opts)
            assert caught.value.code == "VERIFY_NODE_CI_UNSUPPORTED" and attempts == []

    initialization._profile("agent-bridge-node@2")
    attempts = forbid_calls(monkeypatch, (initialization.git, "observe_initialization_target"))
    with pytest.raises(AiflowError) as caught:
        initialization.preview_initialization(tmp_path, profile="agent-bridge-node@3")
    assert caught.value.code == "INITIALIZATION_PROFILE_UNSUPPORTED" and attempts == []

    parsed = build_parser().parse_args(
        ["verify", "TASK-0001", "--installed-mutations", "IMUT-0123456789abcdef"]
    )
    assert (
        parsed.installed_mutations == "IMUT-0123456789abcdef"
        and parsed.node_materials is None
        and not parsed.ci
    )
    assert json.loads(json.dumps(vars(parsed)))["installed_mutations"] == "IMUT-0123456789abcdef"

    bundle = load_policy_bundle(
        tmp_path, policy_directory=write_policy(tmp_path / "v2", node_documents())
    )
    attempts = _forbid_v2_service(monkeypatch, bundle, "V2")
    bad_selectors = (
        "",
        "IMUT-0123456789abcde",
        "IMUT-0123456789abcdef0",
        "IMUT-0123456789ABCDEf",
        "../IMUT-0123456789abcdef",
        "IMUT-0123456789abcdef/run.json",
        "logs/IMUT-0123456789abcdef",
        "run-0123456789abcdef",
        " IMUT-0123456789abcdef",
        "IMUT-0123456789abcdef\n",
        True,
        1,
    )
    for sel in bad_selectors:
        with pytest.raises(AiflowError):
            service.verify_task(
                tmp_path,
                "TASK-0001",
                actor="verifier",
                node_materials_sha256="a" * 64,
                node_installed_mutation_run=sel,
            )
        assert attempts == []

    incompat = (
        {"ci": True},
        {"ci_run_dir": Path("ci-run")},
        {"output": Path("ci-evidence.json")},
        {"check_ids": ("contract",)},
        {"provisional": True},
        {"run_id": "IMUT-0123456789abcdef"},
        {"run_id": "other-run"},
        {"finalize": True},
        {"finalize": True, "node_materials_sha256": None},
    )
    for opts in incompat:
        params: dict[str, object] = {
            "actor": "verifier",
            "node_materials_sha256": "a" * 64,
            "node_installed_mutation_run": "IMUT-0123456789abcdef",
            **opts,
        }
        with pytest.raises(AiflowError):
            service.verify_task(tmp_path, "TASK-0001", **params)
        assert attempts == []

    for profile, level in (
        ("native", "V2"),
        ("1", "V0"),
        ("1", "V1"),
        ("1", "V2"),
        ("2", "V0"),
        ("2", "V1"),
    ):
        b = (
            load_policy_bundle(ROOT)
            if profile == "native"
            else load_policy_bundle(
                tmp_path / f"p-{profile}",
                policy_directory=write_policy(
                    tmp_path / f"p-{profile}", node_documents(int(profile))
                ),
            )
        )
        attempts = _forbid_v2_service(monkeypatch, b, level)
        with pytest.raises(AiflowError):
            service.verify_task(
                tmp_path,
                "TASK-0001",
                actor="verifier",
                node_installed_mutation_run="IMUT-0123456789abcdef",
            )
        assert attempts == []


@pytest.fixture(scope="module")
def local_bundle(tmp_path_factory):
    from aiflow.resource_bundle import build_bundle

    root = tmp_path_factory.mktemp("n2bundle")
    manifest, resources = build_bundle(ROOT)
    for relative, data in resources.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    return root


@pytest.fixture
def initialization_model(monkeypatch):
    from initialization_helpers import PortableFilesystem

    import aiflow.initialization as initialization

    offset = len(PortableFilesystem.instances)
    monkeypatch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)
    yield initialization
    created = PortableFilesystem.instances[offset:]
    leaked = sum(len(i.handles) for i in created)
    for inst in created:
        for h in list(inst.handles):
            inst.close(h)
    assert leaked == 0


def target_project(root: Path) -> None:
    root.mkdir()
    run_git(root, "init", "-b", "fixture")
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "public-node-init-fixture",
                "scripts": {
                    "build": "fixture build",
                    "check": "fixture check",
                    "test": "fixture test",
                },
            }
        ),
        encoding="utf8",
    )
    (root / "source.ts").write_bytes(b"export const fixture = true;\n")
    run_git(root, "add", "package.json", "source.ts")
    run_git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "Public initialization fixture",
    )


def policy_review(preview: dict) -> dict:
    return {
        "schema_version": "1.0",
        "kind": "aiflow-policy-review",
        "preview_sha256": preview["preview_sha256"],
        "repository_id": preview["repository_id"],
        "profile": preview["profile"],
        "policy_version": preview["policy"]["policy_version"],
        "policies": [
            {"path": r["path"], "sha256": r["sha256"]} for r in preview["policy"]["files"]
        ],
        "reviewer": "independent-synthetic-reviewer",
        "outcome": "APPROVE",
    }


def test_node2_initialization_replay_migration_and_conflict(
    tmp_path: Path, local_bundle: Path, initialization_model
) -> None:
    from initialization_helpers import snapshot_tree

    # Fresh identity and read-only replay
    t1 = tmp_path / "fresh"
    target_project(t1)
    d1 = write_policy(tmp_path / "cand1", node_documents())
    before = snapshot_tree(t1)
    kw = dict(bundle_root=local_bundle, policy_directory=d1)
    preview = initialization_model.preview_initialization(t1, profile="agent-bridge-node@2", **kw)
    assert (
        snapshot_tree(t1) == before
        and preview["profile"] == "agent-bridge-node@2"
        and preview["policy"]["policy_version"] == "3.2.0"
    )
    assert (
        UUID(preview["repository_id"]).version == 4
        and preview["repository_id"] != (ROOT / ".ai/repository-id").read_text("utf8").strip()
    )
    decision = policy_review(preview)
    assert (
        initialization_model.apply_initialization(t1, preview, decision, **kw)["phase"]
        == "installed"
    )
    completed = snapshot_tree(t1)
    assert (
        initialization_model.apply_initialization(t1, preview, decision, **kw)["phase"]
        == "already_complete"
    )
    inspected = initialization_model.inspect_initialization(t1)
    assert (inspected["status"], inspected["profile"], inspected["repository_id"]) == (
        "complete",
        "agent-bridge-node@2",
        preview["repository_id"],
    )
    assert (
        snapshot_tree(t1) == completed
        and (t1 / "source.ts").read_bytes() == b"export const fixture = true;\n"
    )

    # Conflict check on modified managed file
    managed = t1 / ".ai/policy/routing.yaml"
    managed.write_bytes(managed.read_bytes() + b"# target-owned modification\n")
    before_conflict = snapshot_tree(t1)
    assert initialization_model.inspect_initialization(t1)["status"] == "conflict"
    with pytest.raises(AiflowError):
        initialization_model.apply_initialization(t1, preview, decision, **kw)
    assert snapshot_tree(t1) == before_conflict

    # Migration preserves v1 identity and task history
    t2 = tmp_path / "migrate"
    target_project(t2)
    old_p, new_p = (
        write_policy(tmp_path / "old", node_documents(1)),
        write_policy(tmp_path / "new", node_documents(2)),
    )
    p2 = initialization_model.preview_initialization(
        t2, bundle_root=local_bundle, policy_directory=old_p, profile="agent-bridge-node@1"
    )
    initialization_model.apply_initialization(
        t2, p2, policy_review(p2), bundle_root=local_bundle, policy_directory=old_p
    )
    history = t2 / ".ai/tasks/TASK-9999/original.txt"
    history.parent.mkdir(parents=True)
    history.write_bytes(b"original synthetic history\n")
    before_mig = snapshot_tree(t2)
    planned = initialization_model.plan_initialization_migration(
        t2, bundle_root=local_bundle, policy_directory=new_p, profile="agent-bridge-node@2"
    )
    assert (
        planned["read_only"] is True
        and planned["repository_id"] == p2["repository_id"]
        and planned["profile"] == "agent-bridge-node@1"
    )
    assert (
        planned["proposed_policy"]["policy_version"] == "3.2.0"
        and snapshot_tree(t2) == before_mig
        and history.read_bytes() == b"original synthetic history\n"
    )


@pytest.fixture
def node_execution_regression(tmp_path_factory, monkeypatch):
    import test_node_profile_contract as existing

    import aiflow.node_execution as runtime

    source_contract = runtime._source_contract
    directory = existing.tmp_path.__wrapped__(
        tmp_path_factory, SimpleNamespace(param="native-owned")
    )
    materials = existing.negative_material_originals.__wrapped__(directory, monkeypatch)
    policy = existing.node_policy_directory.__wrapped__(
        directory, existing.node_policy_seed_bytes.__wrapped__()
    )
    transaction = existing.negative_node_transaction.__wrapped__(
        materials, policy, monkeypatch, SimpleNamespace(param=(2, True))
    )
    case = existing.native_ownership_transaction.__wrapped__(transaction, monkeypatch)
    case.settings["native_fault"], case.materials, case.source_contract = (
        "valid",
        materials,
        source_contract,
    )
    return case


@pytest.mark.parametrize(
    "fault,message",
    [
        ("source_parent", "Native ownership source ancestor cannot be inspected"),
        ("source_leaf", "Native ownership source role cannot be inspected"),
        ("runtime_parent", "Native ownership runtime ancestor cannot be inspected"),
        ("cache_leaf", "Native ownership cache cannot be inspected"),
        ("enumeration", "Native ownership role names cannot be inspected"),
        ("enumeration_race", "Native ownership role directory changed during enumeration"),
    ],
)
def test_node_first_seal_io_rejects(node_execution_regression, monkeypatch, fault, message) -> None:
    case = node_execution_regression
    runtime = case.runtime
    lstat, scandir = Path.lstat, os.scandir
    fired: list[str] = []
    errors = observe_errors(monkeypatch, runtime)
    roles = {
        "source_parent": "checkout/scripts",
        "source_leaf": "checkout/scripts/windows-owned-launcher.cs",
        "runtime_parent": "checkout/.runtime",
        "cache_leaf": "checkout/.runtime/native-ownership",
    }

    def active(path):
        return (
            not fired
            and case.settings["calls"]
            and case.settings["calls"][-1] == "EXEC-005"
            and "checkout" in Path(path).parts
        )

    def unreadable(path, *args, **kwargs):
        if active(path) and Path(path).as_posix().endswith(roles.get(fault, "/unselected")):
            fired.append(str(path))
            raise PermissionError("controlled one-shot role inspection failure")
        return lstat(path, *args, **kwargs)

    @contextmanager
    def inspected(path):
        selected = (
            active(path)
            and Path(path).name == "checkout"
            and fault in {"enumeration", "enumeration_race"}
        )
        if selected:
            fired.append(str(path))
            if fault == "enumeration":
                raise PermissionError("controlled one-shot enumeration failure")
        with scandir(path) as entries:
            yield entries
        if selected:
            info = lstat(Path(path))
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))

    monkeypatch.setattr(Path, "lstat", unreadable)
    monkeypatch.setattr(os, "scandir", inspected)
    evidence, directory = case.execute("late_materials", "V0")
    assert len(fired) == 1 and ("NODE_MATERIALS_INVALID", message) in errors
    assert evidence["conclusion"] == "failed" and case.settings["calls"][-1] == "EXEC-005"
    doc = runtime._json(directory / "run.json")
    assert [r["execution_id"] for r in doc["executions"]] == [f"EXEC-{n:03d}" for n in range(1, 6)]
    assert all(runtime._successful(r["receipt"]) for r in doc["executions"])
    assert "fixtures" not in doc["outputs"] and evidence["checks"][-1]["status"] == "unverified"


def test_node_prepare_rejects_source_roles_and_istanbul_bytes(
    node_execution_regression, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = node_execution_regression
    runtime, payload, _prepared, manifests = case.materials
    orig_binding, bundle = runtime._binding(case.root, "TASK-0001")
    forbid_calls(
        monkeypatch, (runtime, "_process"), (runtime, "_write_new"), message="Rejected prepare"
    )

    for fault in ("malformed", "duplicate", "profile"):
        with monkeypatch.context() as mp:
            source = deepcopy(manifests["source.json"])
            binding = deepcopy(orig_binding)
            if fault == "malformed":
                source["files"].append({"path": 17})
                expected = "Native ownership source inventory is invalid"
            elif fault == "duplicate":
                source["files"].append(
                    deepcopy(next(r for r in source["files"] if r["path"].endswith(".cs")))
                )
                expected = "Native ownership source role is duplicated"
            else:
                binding["profile"] = {"id": "agent-bridge-node", "revision": 3}
                expected = "Node profile binding is unsupported"
            mp.setattr(runtime, "_binding", lambda *_a, b=binding: (b, bundle))
            mp.setattr(runtime, "_source", lambda *_a, s=source, **_kw: s)
            mp.setattr(runtime, "_source_contract", case.source_contract)
            before = tree_bytes(case.root)
            with pytest.raises(AiflowError, match=expected):
                runtime.prepare_node_materials(case.root, "TASK-0001", payload_root=payload)
            assert tree_bytes(case.root) == before

    dependencies = payload / "dependencies/node_modules"
    versions = {
        "vitest": runtime.VERSIONS["vitest"],
        "vite": runtime.VERSIONS["vite"],
        **runtime.ISTANBUL_PACKAGES,
    }
    packages = {}
    for name, version in versions.items():
        directory = dependencies / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "package.json").write_bytes(
            runtime._canonical({"name": name, "version": version})
        )
        packages["node_modules/" + name] = {
            "version": version,
            "resolved": "https://registry.npmjs.org/public-fixture/-/fixture.tgz",
            "integrity": "sha512-public-fixture",
        }
    producer = dependencies / next(iter(runtime.ISTANBUL_FILES))
    producer.parent.mkdir(parents=True, exist_ok=True)
    producer.write_bytes(b"unreviewed replacement despite the expected package version\n")
    monkeypatch.setattr(runtime, "_binding", lambda *_a: (orig_binding, bundle))
    monkeypatch.setattr(
        runtime, "_source_contract", lambda *_a, **_kw: ({}, {"packages": packages})
    )
    before = tree_bytes(case.root)
    with pytest.raises(AiflowError, match="coverage producer bytes differ"):
        runtime.prepare_node_materials(case.root, "TASK-0001", payload_root=payload)
    assert tree_bytes(case.root) == before


@pytest.mark.parametrize("fault", ["subject_tree", "retained_member"])
def test_node_replay_rejects_role_confusion(node_execution_regression, monkeypatch, fault) -> None:
    case = node_execution_regression
    runtime = case.runtime
    evidence, directory = case.execute("late_materials", "V0")
    assert evidence["conclusion"] == "failed"
    if fault == "subject_tree":
        evidence["node_binding"]["subject_tree"] = "0" * 40
        evidence["node_binding_sha256"] = runtime._sha(runtime._canonical(evidence["node_binding"]))
        message = "Node revision2 public profile/tree binding differs"
    else:
        (directory / "cache/unbound-original.txt").write_bytes(b"retained but never sealed\n")
        message = "The complete Node output content or membership changed"
    errors = observe_errors(monkeypatch, runtime)
    forbid_calls(
        monkeypatch, (runtime, "_process"), (runtime, "_write_new"), message="Read-only consumer"
    )
    before = tree_bytes(case.root)
    result = runtime.recheck_node_evidence(case.root, "TASK-0001", evidence)
    assert not result.current and not result.passed
    assert message in [msg for _code, msg in errors] and tree_bytes(case.root) == before
