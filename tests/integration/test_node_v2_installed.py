"""Portable file/guard integration for closed installed-Node execution originals.

Retained task/Git files are real. The shared logical primitive fixture explicitly
records FIXTURE_NO_EXECUTION, and supplied positive facts isolate claim/service
guards only.
"""

from __future__ import annotations

# ruff: noqa: E402 -- Reuse only explicitly located helpers from this checkout.
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
_original_path = list(sys.path)
try:
    sys.path.insert(0, str(ROOT / "tests/unit"))
    from _support import seed_tree_sha256
    from node_helpers import build_public_node_evidence, forbid_calls
    from test_installed_mutation_transactions import (
        ACTOR,
        OS_PROCESS_APIS,
        TASK,
        LogicalRun,
        Model,
        _build_model_seed,
        action_file,
        retained_logical_run,
        snapshot_tree,
    )
finally:
    sys.path[:] = _original_path

import aiflow.installed_mutations as installed
import aiflow.node_execution as node
import aiflow.process_runner as processes
from aiflow.errors import AiflowError
from aiflow.verification import VerificationContext

RUN = "IMUT-0123456789abcdef"
_SEED_ENGINE_MODULES = (
    "__init__.py",
    "policy.py",
    "verifier_service.py",
    "approval.py",
    "gate.py",
    "evidence.py",
    "errors.py",
    "installed_probe.py",
    "installed_mutations.py",
)


@dataclass(frozen=True)
class _NodeV2Seed:
    root: Path
    engine_dir: Path
    base_dir: Path
    task_dir: Path
    inputs: installed.InstalledMutationInputs
    verifier_context: dict
    material: dict
    material_bytes: bytes
    reference: installed.InstalledMutationReference
    action_digest: str
    git_audit_ref: str
    git_audit_logs_rel: dict[str, dict[str, object]]
    baseline_digest: str

    def assert_untouched(self) -> None:
        assert seed_tree_sha256(self.root) == self.baseline_digest, (
            "shared module-scoped node-v2 seed was modified"
        )


def _collect_root_metadata(root: Path, owned_run: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    pending = [root]
    while pending:
        path = pending.pop()
        if path == owned_run:
            continue
        identity = node._metadata_identity(path)
        rows.append({"path": str(path), "identity": identity})
        if stat.S_ISDIR(identity["mode"]):
            with os.scandir(path) as children:
                pending.extend(Path(child.path) for child in children)
    rows.sort(key=lambda row: str(row["path"]).encode("utf-8"))
    return rows


@pytest.fixture(scope="module")
def _node_v2_seed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_NodeV2Seed]:
    seed_root = tmp_path_factory.mktemp("node-v2-seed")
    prefix, base = seed_root / "engine", seed_root / "base"
    site = prefix / "Lib/site-packages/aiflow"
    site.mkdir(parents=True)
    for name in _SEED_ENGINE_MODULES:
        shutil.copyfile(ROOT / "src/aiflow" / name, site / name)
    (prefix / "Scripts").mkdir()
    base.mkdir()
    for p in (prefix / "Scripts/python.exe", base / "python.exe", base / "python311.dll"):
        p.write_bytes(b"public fixture, not an executable\n")
    interpreter = {
        "executable": installed._file(prefix / "Scripts/python.exe"),
        "base_executable": installed._file(base / "python.exe"),
        "runtime": installed._file(base / "python311.dll"),
        "prefix": str(prefix),
        "site": str(site.parent),
        "base_prefix": str(base),
        "implementation": "cpython",
        "version": [3, 11, 0],
        "cache_tag": "cpython-311",
    }
    material = {
        "kind": installed.ACTION_TYPE,
        "version": 1,
        "engine": {"installed": {}, "closure": node._inventory(prefix)},
        "interpreter": interpreter,
        "host_tools": {},
        "probes": installed._probe_contract(),
        "operators": {},
    }
    material_bytes = node._canonical(material)
    task_dir = seed_root / "task"
    model_seed_dir, verifier_context = _build_model_seed("node-v2")
    try:
        shutil.copytree(Path(model_seed_dir.name) / "task", task_dir, copy_function=shutil.copyfile)
    finally:
        model_seed_dir.cleanup()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(installed, "_materials", lambda: material_bytes)
        mp.setattr(node, "_windows_root", lambda: seed_root / "public-windows-role")
        inputs = installed.prepare_installed_mutations(task_dir, TASK, verifier_actor=ACTOR)
        seed_model = Model(
            task_dir,
            inputs,
            deepcopy(verifier_context),
            material,
            installed.record_installed_mutations,
            node._process,
            installed._materials,
        )
        action_file(seed_model)
        seed_logical = retained_logical_run(seed_model)

    run_doc = json.loads(seed_logical.path.read_bytes())
    git_audit = run_doc["before"]["git_audit"]
    seed_git_dir = Path(git_audit["git"])
    assert seed_git_dir == task_dir / ".git" and Path(git_audit["common"]) == seed_git_dir
    seed = _NodeV2Seed(
        root=seed_root,
        engine_dir=prefix,
        base_dir=base,
        task_dir=task_dir,
        inputs=inputs,
        verifier_context=verifier_context,
        material=material,
        material_bytes=material_bytes,
        reference=seed_logical.reference,
        action_digest=str(run_doc["action"]["digest"]),
        git_audit_ref=str(git_audit["ref"]),
        git_audit_logs_rel={
            Path(p).relative_to(seed_git_dir).as_posix(): v for p, v in git_audit["logs"].items()
        },
        baseline_digest=seed_tree_sha256(seed_root),
    )
    yield seed
    seed.assert_untouched()


@pytest.fixture
def model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    _node_v2_seed: _NodeV2Seed,
) -> Iterator[Model]:
    if getattr(request, "param", None) != "node-v2":
        raise ValueError(f"Unsupported model variant: {getattr(request, 'param', None)!r}")
    _node_v2_seed.assert_untouched()
    recorder, process_writer, material_collector = (
        installed.record_installed_mutations,
        node._process,
        installed._materials,
    )
    attempts: list[str] = []

    def no_execution(*args, **kwargs):
        attempts.append("record-or-probe")
        raise AssertionError("portable logic fixture must not record or launch a probe")

    class GitOnlyPopen(subprocess.Popen):
        def __init__(self, argv, *args, **kwargs):
            if not isinstance(argv, (tuple, list)) or Path(argv[0]).name.casefold() not in {
                "git",
                "git.exe",
            }:
                no_execution(argv)
            super().__init__(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", GitOnlyPopen)
    monkeypatch.setattr(installed, "record_installed_mutations", no_execution)
    for name in OS_PROCESS_APIS:
        if hasattr(os, name):
            monkeypatch.setattr(os, name, no_execution)
    for mod, names in (
        (node, ("run_node_process", "_process")),
        (processes, ("run_node_process", "run_execution")),
    ):
        for name in names:
            monkeypatch.setattr(mod, name, no_execution)
    monkeypatch.setattr(installed, "_materials", lambda: _node_v2_seed.material_bytes)
    monkeypatch.setattr(node, "_windows_root", lambda: tmp_path / "public-windows-role")
    root = tmp_path / "task"
    shutil.copytree(_node_v2_seed.task_dir, root, copy_function=shutil.copyfile)
    yield Model(
        root,
        _node_v2_seed.inputs,
        deepcopy(_node_v2_seed.verifier_context),
        deepcopy(_node_v2_seed.material),
        recorder,
        process_writer,
        material_collector,
    )
    assert not attempts, "a caught launch attempt must not make a logical test pass"
    _node_v2_seed.assert_untouched()


@pytest.fixture
def logical_run(model: Model, _node_v2_seed: _NodeV2Seed) -> LogicalRun:
    root = model.root
    logs_dir = root / ".ai/tasks" / TASK / "logs"
    receipt_path = logs_dir / f"installed-action-use-{_node_v2_seed.action_digest}.json"
    claim_path = logs_dir / f"installed-action-launch-{_node_v2_seed.action_digest}.json"
    receipt_identity = node._identity(node._safe_info(receipt_path))

    claim_doc = json.loads(claim_path.read_bytes())
    claim_doc["receipt_identity"] = receipt_identity
    claim_bytes = node._canonical(claim_doc)
    claim_path.write_bytes(claim_bytes)
    claim_identity = node._identity(node._safe_info(claim_path))

    events_path = root / ".ai/tasks" / TASK / "events.jsonl"
    events = [
        json.loads(line)
        for line in events_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    events[-1]["payload"]["receipt_device"] = receipt_identity["device"]
    events[-1]["payload"]["receipt_inode"] = receipt_identity["inode"]
    events_path.write_bytes(
        "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in events).encode(
            "utf-8"
        )
    )

    run_dir = logs_dir / f"IMUT-{'0' * 16}"
    run_path = run_dir / "run.json"
    metadata = _collect_root_metadata(root, run_dir)
    root_identity = node._identity(node._safe_info(root, directory=True))
    git_dir_str = str(root / ".git")
    git_audit = {
        "git": git_dir_str,
        "common": git_dir_str,
        "ref": _node_v2_seed.git_audit_ref,
        "logs": {
            str(root / ".git" / rel): val for rel, val in _node_v2_seed.git_audit_logs_rel.items()
        },
    }

    run_doc = json.loads(run_path.read_bytes())
    run_doc["action"]["receipt"].update(path=str(receipt_path), identity=receipt_identity)
    run_doc["action"]["claim"].update(
        path=str(claim_path),
        size=len(claim_bytes),
        sha256=node._sha(claim_bytes),
        identity=claim_identity,
    )
    for key in ("before", "after"):
        snap = run_doc[key]
        snap["identity"], snap["git"]["git_directory"] = root_identity, git_dir_str
        for row in snap["files"]:
            row["identity"] = node._identity(node._safe_info(root / row["path"]))
        snap["events"], snap["metadata"], snap["git_audit"] = events, metadata, git_audit
    raw_run = node._canonical(run_doc)
    run_path.write_bytes(raw_run)
    reference = installed.InstalledMutationReference(
        _node_v2_seed.reference.ref, len(raw_run), node._sha(raw_run)
    )
    completion_path = run_dir / "completion.json"
    completion_doc = json.loads(completion_path.read_bytes())
    completion_doc["reference"] = asdict(reference)
    completion_path.write_bytes(node._canonical(completion_doc))
    return LogicalRun(model, run_path, reference)


@pytest.fixture
def tmp_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("n")


def _forbid_processes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    return forbid_calls(monkeypatch, (node, "_process"), (node, "run_node_process"))


def output_tree(root: Path, *, level: str = "V2") -> tuple[Path, SimpleNamespace]:
    directory = root / "node"
    directory.mkdir(parents=True)
    for name in ("raw", "home", "tmp", "cache", "checkout"):
        (directory / name).mkdir()
    for name in ("user.npmrc", "global.npmrc", "source-manifest.json", "run.json"):
        (directory / name).write_bytes(b"{}" if name.endswith(".json") else b"")
    for execution in ("setup-clone", "setup-checkout", "synthetic-stage"):
        stage = directory / "raw" / execution
        stage.mkdir()
        for name in ("stdout.raw", "stderr.raw", "stdout.log", "stderr.log", "receipt.json"):
            (stage / name).write_bytes(
                b'{"synthetic_only":true}' if name.endswith(".json") else b""
            )
    if level in {"V1", "V2"}:
        for name in ("coverage", "domain-materials"):
            (directory / name).mkdir()
        for name in ("expected-map.json", "vitest.json"):
            (directory / name).write_bytes(b"{}")
        (directory / "source.diff").write_bytes(b"bounded synthetic source diff\n")
        (directory / "coverage/coverage-final.json").write_bytes(b"{}")
        (directory / "domain-materials/zero.json").write_bytes(b"{}")
    return directory, SimpleNamespace(executions=[SimpleNamespace(execution_id="synthetic-stage")])


def test_complete_owned_node_inventory_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = _forbid_processes(monkeypatch)
    for level in ("V0", "V1", "V2"):
        directory, plan = output_tree(tmp_path / level, level=level)
        before = snapshot_tree(directory)
        result = node._node_inventory(directory, level, plan)
        paths = {row["path"]: row for row in result}
        assert paths["cache"] == {"path": "cache", "kind": "directory"}
        assert paths["raw/synthetic-stage/receipt.json"] == {
            "path": "raw/synthetic-stage/receipt.json",
            "kind": "file",
            "size": len(b'{"synthetic_only":true}'),
            "sha256": hashlib.sha256(b'{"synthetic_only":true}').hexdigest(),
        }
        assert "run.json" not in paths
        assert [row["path"] for row in result] == sorted(paths, key=lambda v: v.encode("utf8"))
        assert snapshot_tree(directory) == before and attempts == []

    directory, plan = output_tree(tmp_path / "self")
    original = node._node_inventory(directory, "V2", plan)
    (directory / "run.json").write_bytes(b"different self-referenced manifest bytes")
    assert node._node_inventory(directory, "V2", plan) == original
    (directory / "vitest.json").write_bytes(b"[]")
    assert node._node_inventory(directory, "V2", plan) != original
    (directory / "vitest.json").write_bytes(b"{}")
    (directory / "cache/retained-cache").write_bytes(b"owned cache bytes")
    changed = node._node_inventory(directory, "V2", plan)
    assert {r["path"] for r in changed} - {r["path"] for r in original} == {"cache/retained-cache"}


def test_node_inventory_rejects_unknown_missing_and_linked_entries(tmp_path: Path) -> None:
    for fault in ("unknown_top", "unknown_raw_execution", "extra_raw_member", "missing_raw_member"):
        directory, plan = output_tree(tmp_path / fault)
        if fault == "unknown_top":
            (directory / "unclaimed-output.json").write_bytes(b"{}")
        elif fault == "unknown_raw_execution":
            (directory / "raw/unplanned").mkdir()
        elif fault == "extra_raw_member":
            (directory / "raw/synthetic-stage/unknown").write_bytes(b"x")
        else:
            (directory / "raw/synthetic-stage/receipt.json").unlink()
        with pytest.raises(AiflowError):
            node._node_inventory(directory, "V2", plan)

    for role in ("coverage", "expected-map.json", "vitest.json", "domain-materials"):
        directory, plan = output_tree(tmp_path / f"v0-{role}", level="V0")
        (directory / role).write_bytes(b"{}") if "." in role else (directory / role).mkdir()
        with pytest.raises(AiflowError):
            node._node_inventory(directory, "V0", plan)

    hardlink_dir, plan = output_tree(tmp_path / "hardlink")
    os.link(hardlink_dir / "vitest.json", tmp_path / "alias.json")
    with pytest.raises(AiflowError):
        node._node_inventory(hardlink_dir, "V2", plan)

    sym_dir, plan = output_tree(tmp_path / "symlink")
    target = tmp_path / "external-owned-fixture"
    target.write_bytes(b"public owned link fixture")
    try:
        (sym_dir / "cache/link").symlink_to(target)
    except OSError as error:
        pytest.skip(f"Host does not allow creating the synthetic symlink: {error.errno}")
    with pytest.raises(AiflowError):
        node._node_inventory(sym_dir, "V2", plan)


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
def test_installed_bridge_and_parent_role_guards(logical_run) -> None:
    root, reference = logical_run.model.root, logical_run.reference
    binding, _bundle = node._binding(root, TASK)
    current, facts = node._installed_for_node(
        root,
        TASK,
        reference,
        verifier_actor=ACTOR,
        binding=binding,
        manifests={"engine.json": {}, "host-tools.json": {}},
    )
    assert current.reference == reference and current.inputs == logical_run.model.inputs
    assert not facts.passed and not facts.all_killed and facts.reason_codes

    with pytest.raises(AiflowError) as caught:
        node.claim_node_v2_run(root, TASK, reference=reference, verifier_actor=ACTOR)
    assert (
        caught.value.code == "NODE_MUTATIONS_INVALID"
        and not (logical_run.path.parent / "node").exists()
    )

    for kwargs in ({"verifier_actor": "another-verifier"}, {}):
        task_arg = TASK if kwargs else "TASK-0002"
        with pytest.raises(AiflowError):
            node._installed_for_node(root, task_arg, reference, **kwargs)
    for field in (
        "repository_id",
        "branch",
        "base_commit",
        "subject_commit",
        "subject_tree",
        "spec_sha256",
        "policy_sha256",
        "classification_input_sha256",
    ):
        altered = dict(binding, **{field: "foreign-bound-value"})
        with pytest.raises(AiflowError) as caught:
            node._installed_for_node(root, TASK, reference, binding=altered)
        assert caught.value.code == "NODE_BINDING_STALE"
    for role in ("engine.json", "host-tools.json"):
        manifests = {"engine.json": {}, "host-tools.json": {}, role: {"foreign": True}}
        with pytest.raises(AiflowError):
            node._installed_for_node(root, TASK, reference, manifests=manifests)

    run = logical_run.path.parent
    completion_path = run / "completion.json"
    orig_completion, orig_run = completion_path.read_bytes(), logical_run.path.read_bytes()
    val = json.loads(orig_completion)
    val["failure"] = None
    completion_path.write_bytes(node._canonical(val))
    with pytest.raises(AiflowError):
        node._installed_for_node(root, TASK, reference, verifier_actor=ACTOR)
    completion_path.unlink()
    with pytest.raises(AiflowError):
        node._installed_for_node(root, TASK, reference, verifier_actor=ACTOR)
    completion_path.write_bytes(orig_completion)
    logical_run.path.write_bytes(orig_run + b"\n")
    with pytest.raises(AiflowError):
        node._installed_for_node(root, TASK, reference, verifier_actor=ACTOR)
    logical_run.path.write_bytes(orig_run)

    for fault in ("extra_parent", "missing_pair", "extra_phase", "missing_context"):
        if fault == "extra_parent":
            (run / "sibling-output").mkdir()
        elif fault == "missing_pair":
            for p in ("0/b", "0/m", "0"):
                (run / p).rmdir()
        elif fault == "extra_phase":
            (run / "0/other").mkdir()
        else:
            orig_ctx = (run / "context.json").read_bytes()
            (run / "context.json").unlink()
        with pytest.raises(AiflowError):
            installed._validate_run_children(root, reference)
        if fault == "extra_parent":
            (run / "sibling-output").rmdir()
        elif fault == "missing_pair":
            for p in ("0", "0/b", "0/m"):
                (run / p).mkdir()
        elif fault == "extra_phase":
            (run / "0/other").rmdir()
        else:
            (run / "context.json").write_bytes(orig_ctx)


def known_claim_facts(monkeypatch: pytest.MonkeyPatch, logical_run):
    current = installed.InstalledMutationCurrent(
        logical_run.model.inputs, logical_run.reference, b"{}", ()
    )
    facts = installed.InstalledMutationFacts(
        True, True, tuple((probe, "killed") for probe in installed.PROBE_IDS), ()
    )
    calls = []

    def collected(root, task, reference, **kwargs):
        calls.append((root, task, reference, kwargs))
        return current, facts

    monkeypatch.setattr(node, "_installed_for_node", collected)
    return current, facts, calls


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
def test_claim_reserves_exactly_one_empty_directory_and_rejects_existing(
    logical_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    _current, _facts, calls = known_claim_facts(monkeypatch, logical_run)
    root, ref, run = logical_run.model.root, logical_run.reference, logical_run.path.parent
    directory = run / "node"
    identity = node.claim_node_v2_run(root, TASK, reference=ref, verifier_actor=ACTOR)
    assert (
        directory.is_dir()
        and not list(directory.iterdir())
        and identity == node._identity(directory.lstat())
    )
    assert len(calls) == 1 and calls[0][2] is ref and calls[0][3]["verifier_actor"] == ACTOR
    before = snapshot_tree(root)
    with pytest.raises(AiflowError):
        node.claim_node_v2_run(root, TASK, reference=ref, verifier_actor=ACTOR)
    assert snapshot_tree(root) == before
    directory.rmdir()
    evidence = run / "evidence.json"
    evidence.write_bytes(b"immutable pre archive fixture")
    before = snapshot_tree(root)
    with pytest.raises(AiflowError):
        node.claim_node_v2_run(root, TASK, reference=ref, verifier_actor=ACTOR)
    assert snapshot_tree(root) == before


def test_execution_refuses_invalid_role_or_mode_before_creating_outputs_or_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    faults = (
        "mode",
        "level",
        "policy_digest",
        "missing_reference",
        "missing_claim",
        "foreign_reference",
        "wrong_run_id",
        "wrong_run_directory",
        "changed_claim_identity",
        "nonempty_node",
    )
    for fault in faults:
        sub = tmp_path / fault
        run = sub / ".ai/tasks" / TASK / "logs" / RUN
        directory = run / "node"
        directory.mkdir(parents=True)
        reference = installed.InstalledMutationReference(
            f".ai/tasks/{TASK}/logs/{RUN}/run.json", 1, "a" * 64
        )
        binding = {"profile": {"id": "agent-bridge-node", "revision": 2}}
        bundle = SimpleNamespace(sha256="a" * 64, policy_version="3.2.0")
        monkeypatch.setattr(node, "_binding", lambda *_a, b=binding, bd=bundle: (b, bd))
        monkeypatch.setattr(node, "_load_prepared", lambda *_a: ({}, {}))
        monkeypatch.setattr(node, "_check_materials", lambda *_a: None)
        context = VerificationContext(sub, TASK, "b" * 40, "c" * 40, sys.executable, RUN)
        facts = SimpleNamespace(mode="local", verification_level="V2", run_dir=run)
        identity = node._identity(directory.lstat())
        kwargs: dict[str, object] = {
            "installed_reference": reference,
            "node_claim_identity": identity,
        }
        if fault == "mode":
            facts.mode = "ci"
        elif fault == "level":
            facts.verification_level = "V3"
        elif fault == "policy_digest":
            bundle = SimpleNamespace(sha256="f" * 64)
        elif fault == "missing_reference":
            kwargs["installed_reference"] = None
        elif fault == "missing_claim":
            kwargs["node_claim_identity"] = None
        elif fault == "foreign_reference":
            kwargs["installed_reference"] = installed.InstalledMutationReference(
                reference.ref.replace(TASK, "TASK-0002"), 1, "a" * 64
            )
        elif fault == "wrong_run_id":
            context = VerificationContext(sub, TASK, "b" * 40, "c" * 40, sys.executable, "other")
        elif fault == "wrong_run_directory":
            facts.run_dir = directory
        elif fault == "changed_claim_identity":
            kwargs["node_claim_identity"] = {**identity, "inode": identity["inode"] + 1}
        else:
            (directory / "unexpected").write_bytes(b"not empty")
        before = snapshot_tree(sub)
        attempts = _forbid_processes(monkeypatch)
        with pytest.raises(AiflowError):
            node.execute_node_verification(
                sub,
                TASK,
                material_sha256="d" * 64,
                context=context,
                bundle=bundle,
                facts=facts,
                **kwargs,
            )
        assert snapshot_tree(sub) == before and not attempts


def service_boundaries(logical_run, monkeypatch: pytest.MonkeyPatch):
    import aiflow.verification_service as service
    from aiflow.task_service import read_task_record_strict

    root, run, selector = logical_run.model.root, logical_run.path.parent, "d" * 64
    _current, mutation_facts, installed_calls = known_claim_facts(monkeypatch, logical_run)
    order: list[str] = []
    executions: list[dict] = []
    replays: list[str] = []
    claim = node.claim_node_v2_run

    def material_boundary(*_args):
        assert (
            root
            / ".ai/tasks"
            / TASK
            / "verifier-contexts"
            / f"{logical_run.model.inputs.verifier_context_sha256}.json"
        ).is_file()
        order.append("materials")
        return {}, {}

    def claim_boundary(*args, **kwargs):
        assert read_task_record_strict(root, TASK).task["current_state"] == "IMPLEMENTING"
        value = claim(*args, **kwargs)
        order.append("claim")
        return value

    def execution_boundary(_root, task, *, material_sha256, context, bundle, facts, **kwargs):
        assert _root == root and task == TASK and material_sha256 == selector
        assert read_task_record_strict(root, TASK).task["current_state"] == "VERIFYING"
        assert kwargs["installed_reference"] == logical_run.reference
        assert kwargs["node_claim_identity"] == node._identity((run / "node").lstat())
        assert not list((run / "node").iterdir())
        order.append("execute-after-start")
        executions.append(kwargs)
        evidence = build_public_node_evidence(root)
        for field in (
            "task_id",
            "repository_id",
            "branch",
            "base_commit",
            "subject_commit",
            "spec_sha256",
            "policy_sha256",
            "classification_input_sha256",
            "verification_level",
        ):
            evidence[field] = getattr(facts, field)
        evidence["decision_unit_ids"] = list(facts.decision_unit_ids)
        evidence["generated_at"] = facts.generated_at
        evidence["reproduce_command"] = list(facts.reproduce_command)
        evidence["node_binding"]["subject_tree"] = logical_run.model.inputs.subject_tree
        evidence["node_binding"]["run"]["ref"] = f"logs/{run.name}/node/run.json"
        evidence["node_binding"]["product_tests"]["report"]["ref"] = (
            f"logs/{run.name}/node/vitest.json"
        )
        for check in evidence["checks"]:
            for execution in check["executions"]:
                for stream in ("stdout", "stderr"):
                    for ref in ("raw_ref", "log_ref"):
                        execution[stream][ref] = execution[stream][ref].replace(RUN, run.name)
        evidence["installed_mutation"] = {
            "reference": asdict(logical_run.reference),
            "inputs_sha256": logical_run.model.inputs.sha256,
            "results": [list(row) for row in mutation_facts.results],
        }
        evidence["node_binding_sha256"] = node._sha(node._canonical(evidence["node_binding"]))
        return evidence

    def original_boundary(_root, task, evidence):
        assert _root == root and task == TASK
        phase = str(evidence["phase"])
        order.append("known-original-boundary:" + phase)
        replays.append(phase)
        return node.NodeEvidenceFacts(
            True,
            True,
            (),
            node._sha(node._canonical(evidence)),
            evidence["node_binding"]["materials_sha256"],
            run.name,
            mutation_facts,
        )

    monkeypatch.setattr(
        node, "precheck_node_materials", lambda *_a: order.append("precheck-materials")
    )
    monkeypatch.setattr(node, "_load_prepared", material_boundary)
    monkeypatch.setattr(node, "claim_node_v2_run", claim_boundary)
    monkeypatch.setattr(node, "execute_node_verification", execution_boundary)
    monkeypatch.setattr(node, "recheck_node_evidence", original_boundary)
    return SimpleNamespace(
        service=service,
        root=root,
        run=run,
        selector=selector,
        order=order,
        executions=executions,
        replays=replays,
        installed_calls=installed_calls,
        mutation_facts=mutation_facts,
    )


def begin_service(case):
    return case.service.verify_task(
        case.root,
        TASK,
        actor=ACTOR,
        node_materials_sha256=case.selector,
        node_installed_mutation_run=case.run.name,
    )


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
def test_service_claims_before_start_and_finalizes_same_snapshot_without_reexecution(
    logical_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiflow.review_service import build_review_context, record_review
    from aiflow.storage import read_task_json
    from aiflow.task_service import read_task_record_strict

    case = service_boundaries(logical_run, monkeypatch)
    assert begin_service(case).conclusion == "passed"
    assert (
        read_task_record_strict(case.root, TASK).task["current_state"] == "WAITING_FOR_FINAL_REVIEW"
    )
    assert case.order[:5] == [
        "precheck-materials",
        "materials",
        "claim",
        "execute-after-start",
        "known-original-boundary:pre_implementation_review",
    ]
    archive = case.run / "evidence.json"
    archive_bytes = archive.read_bytes()
    pre = json.loads(archive_bytes)
    assert archive_bytes == node._canonical(pre) and pre["phase"] == "pre_implementation_review"
    assert set(pre["review_refs"]) == {"design"}
    assert read_task_json(case.root, TASK, "evidence.json", contract_name="evidence") == pre

    context = build_review_context(case.root, TASK, "implementation")
    record_review(
        case.root,
        TASK,
        actor="synthetic-implementation-reviewer",
        input_path={
            "schema_version": "1.0",
            "review_id": "REV-0002",
            "review_stage": "implementation",
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "context_sha256": context["context_sha256"],
            "outcome": "APPROVE",
            "summary": "Synthetic service-boundary fixture only, not runtime acceptance",
            "findings": [],
        },
    )
    before_wrong_actor = snapshot_tree(case.root)
    with pytest.raises(AiflowError) as caught:
        case.service.verify_task(case.root, TASK, actor="alternate-verifier", finalize=True)
    assert (
        caught.value.code == "VERIFY_FINALIZE_ACTOR_STALE"
        and snapshot_tree(case.root) == before_wrong_actor
    )

    assert (
        case.service.verify_task(case.root, TASK, actor=ACTOR, finalize=True).conclusion == "passed"
    )
    assert len(case.executions) == 1 and len(case.installed_calls) == 2
    current = read_task_json(case.root, TASK, "evidence.json", contract_name="evidence")
    assert current["phase"] == "final"
    assert current["verification_snapshot_sha256"] == pre["verification_snapshot_sha256"]
    assert current["review_refs"]["implementation"]["review_id"] == "REV-0002"
    assert archive.read_bytes() == archive_bytes


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
def test_service_negative_archive_context_and_stale_boundaries(logical_run, monkeypatch) -> None:
    from aiflow.task_service import read_task_record_strict

    case = service_boundaries(logical_run, monkeypatch)
    archive = case.run / "evidence.json"
    archive.write_bytes(b"immutable preexisting archive fixture")
    with pytest.raises(AiflowError):
        begin_service(case)
    assert (
        archive.read_bytes() == b"immutable preexisting archive fixture" and case.executions == []
    )
    assert not (case.run / "node").exists()
    assert read_task_record_strict(case.root, TASK).task["current_state"] == "IMPLEMENTING"
    archive.unlink()

    case = service_boundaries(logical_run, monkeypatch)
    context = (
        case.root
        / ".ai/tasks"
        / TASK
        / "verifier-contexts"
        / f"{logical_run.model.inputs.verifier_context_sha256}.json"
    )
    context_bytes = context.read_bytes()
    context.unlink()
    with pytest.raises(AiflowError):
        begin_service(case)
    assert not context.exists() and not (case.run / "node").exists() and case.executions == []
    assert case.order == ["precheck-materials"]
    assert read_task_record_strict(case.root, TASK).task["current_state"] == "IMPLEMENTING"
    context.write_bytes(context_bytes)

    case = service_boundaries(logical_run, monkeypatch)
    monkeypatch.setattr(
        node,
        "recheck_node_evidence",
        lambda *_a: node.NodeEvidenceFacts(
            False, False, ("KNOWN_STALE_BOUNDARY",), None, None, None
        ),
    )
    with pytest.raises(AiflowError) as caught:
        begin_service(case)
    assert caught.value.code == "NODE_EVIDENCE_STALE"
    assert (case.run / "node").is_dir() and not archive.exists()
    assert not (case.root / ".ai/tasks" / TASK / "evidence.json").exists()
    assert len(case.executions) == 1
    assert read_task_record_strict(case.root, TASK).task["current_state"] == "VERIFYING"
