"""Portable authority/transaction/parser tests, never Windows execution evidence."""

from __future__ import annotations

import ast
import atexit
import builtins
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, local
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from initialization_helpers import fixture_git, snapshot_tree
from test_policy import v2_documents

from aiflow import installed_mutations as runtime
from aiflow import node_execution as node
from aiflow import process_runner as processes
from aiflow.approval import approve_task
from aiflow.classification_service import classify_task
from aiflow.errors import AiflowError, ContractError, PolicyError
from aiflow.facts_service import record_risk_facts
from aiflow.mutation_runner import _outside_target_dump
from aiflow.redaction import redact_text
from aiflow.review_service import build_review_context, record_review
from aiflow.specification import REQUIRED_SECTIONS
from aiflow.storage import read_task_yaml, resolve_task_path
from aiflow.task_service import (
    begin_task,
    freeze_task,
    record_task_event,
    start_task,
    transition_task_record,
)
from aiflow.verifier_service import build_verifier_context, save_verifier_context
from tests._support import seed_tree_sha256

ROOT = Path(__file__).resolve().parents[2]
TASK, ACTOR, PROBE = "TASK-0001", "fixture-independent-verifier", "MUT-V2-001"
OS_PROCESS_APIS = (
    "system",
    "popen",
    "execv",
    "execve",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
    "posix_spawn",
    "startfile",
)
POLICY_SOURCE = ROOT / "src/aiflow/policy.py"
SYMBOL = "_validate_cross_file"
EXTRAS = ("acceptance", "integration", "targeted_mutation", "independent_verifier")
COMPARISON = ast.parse(
    "tuple(check['id'] for check in v2_checks[len(v1_checks):]) != extras", mode="eval"
).body
NODE_COMPARISON = ast.parse(
    "tuple(check['id'] for check in node_v2_checks[len(NODE_V1_CHECKS):]) != node_v2_extras",
    mode="eval",
).body
_GUARDED_MODULES: set[int] = set()
_SEED_BUNDLE_CACHE: list[_ModelSeedBundle] = []


def put_json(path: Path, value: object) -> None:
    path.write_bytes(node._canonical(value))


def _assert_err(
    fn: Callable[..., Any],
    *args: Any,
    exc: type[BaseException] = AiflowError,
    code: str | None = None,
    match: str | None = None,
    **kwargs: Any,
) -> None:
    with pytest.raises(exc, match=match) as caught:
        fn(*args, **kwargs)
    if code is not None:
        assert getattr(caught.value, "code", None) == code


@contextmanager
def pure_guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Count attempts even when production code catches the injected exception."""
    attempts: list[str] = []

    def forbidden(*args: object, **kwargs: object) -> None:
        attempts.append("process-or-write")
        raise AssertionError("pure reader attempted a process or filesystem write")

    actual_open, actual_io_open = os.open, io.open

    def read_fd(path: Any, flags: int, *args: Any, **kwargs: Any) -> Any:
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            forbidden(path, flags)
        return actual_open(path, flags, *args, **kwargs)

    def read_stream(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(flag in mode for flag in "wax+"):
            forbidden(path, mode)
        return actual_io_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as mp:
        for name in OS_PROCESS_APIS:
            if hasattr(os, name):
                mp.setattr(os, name, forbidden)
        os_writes = (
            "mkdir makedirs remove unlink rmdir rename replace write ftruncate truncate chmod utime"
        ).split()
        path_writes = "write_bytes write_text mkdir unlink rmdir rename replace touch chmod".split()
        for mod, names in (
            (subprocess, ("Popen", "run", "call", "check_call", "check_output")),
            (node, ("run_node_process", "_process")),
            (processes, ("run_node_process", "run_execution")),
            (os, os_writes),
            (Path, path_writes),
        ):
            for name in names:
                mp.setattr(mod, name, forbidden)
        mp.setattr(os, "open", read_fd)
        mp.setattr(io, "open", read_stream)
        mp.setattr(builtins, "open", read_stream)
        yield attempts
    assert not attempts, "the reader caught a forbidden operation instead of avoiding it"


@dataclass(frozen=True)
class Model:
    root: Path
    inputs: runtime.InstalledMutationInputs
    context: dict
    materials: dict
    recorder: Callable
    process_writer: Callable
    material_collector: Callable


@dataclass(frozen=True)
class _SeedVariant:
    task_root: Path
    logical_run_task_root: Path
    verifier_context: dict[str, Any]
    inputs: runtime.InstalledMutationInputs
    input_document: dict[str, Any]
    action_use: dict[str, Any]
    root_snapshot: dict[str, Any]


@dataclass(frozen=True)
class _ModelSeedBundle:
    seed_root: Path
    engine_prefix: Path
    base_prefix: Path
    material: dict[str, Any]
    material_bytes: bytes
    policy_seed: Path
    policy_bytes: bytes
    policy_sha256: str
    variants: dict[str, _SeedVariant]
    baseline_digest: str


def _build_engine_seed(seed_root: Path) -> tuple[Path, Path, dict[str, Any], bytes]:
    prefix, base = seed_root / "e", seed_root / "b"
    site = prefix / "Lib/site-packages/aiflow"
    site.mkdir(parents=True)
    mods = (
        "__init__ policy verifier_service approval gate evidence errors "
        "installed_probe installed_mutations"
    ).split()
    for name in mods:
        shutil.copyfile(ROOT / "src/aiflow" / f"{name}.py", site / f"{name}.py")
    (prefix / "Scripts").mkdir()
    base.mkdir()
    for path in (prefix / "Scripts/python.exe", base / "python.exe", base / "python311.dll"):
        path.write_bytes(b"public fixture, not an executable\n")
    interp = dict(
        executable=runtime._file(prefix / "Scripts/python.exe"),
        base_executable=runtime._file(base / "python.exe"),
        runtime=runtime._file(base / "python311.dll"),
        prefix=str(prefix),
        site=str(site.parent),
        base_prefix=str(base),
        implementation="cpython",
        version=[3, 11, 0],
        cache_tag="cpython-311",
    )
    mat = dict(
        kind=runtime.ACTION_TYPE,
        version=1,
        engine={"installed": {}, "closure": node._inventory(prefix)},
        interpreter=interp,
        host_tools={},
        probes=runtime._probe_contract(),
        operators={},
    )
    return prefix, base, mat, node._canonical(mat)


def _write_action_file(
    root: Path, inputs: runtime.InstalledMutationInputs, *, approved: bool, suffix: str
) -> Path:
    action = dict(
        action_type=runtime.ACTION_TYPE,
        target=TASK,
        parameter_summary=runtime._summary(inputs),
        decision_unit_id="DU-001",
        classification_input_sha256=inputs.classification_input_sha256,
        subject_commit=inputs.subject_commit,
        conditions=["Synthetic fixture only", suffix],
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        single_use=True,
    )
    path = resolve_task_path(root, TASK, f"action-installed-engine-mutation-{suffix}.json")
    put_json(path, action)
    if approved:
        approve_task(
            root,
            TASK,
            approval_type="action",
            actor="project-owner",
            reason="Logical temporary fixture; never authorizes host execution",
            action_file=path,
        )
    return path


def _create_task_seed_repo(seed_base: Path, variant: str) -> tuple[Path, dict[str, Any]]:
    seed_base.mkdir(parents=True, exist_ok=True)
    root = seed_base / "task"
    root.mkdir()
    for name in ("policy", "schemas", "templates"):
        shutil.copytree(ROOT / ".ai" / name, root / ".ai" / name, copy_function=shutil.copyfile)
    if variant == "node-v2":
        import yaml
        from test_node_v2_contract import node_documents

        for name, doc in node_documents().items():
            (root / ".ai/policy" / name).write_text(
                yaml.safe_dump(doc, sort_keys=False), encoding="utf8"
            )
    (root / ".ai/repository-id").write_text(str(uuid4()) + "\n", encoding="utf8")
    (root / "fixture.py").write_text("value = 1\n", encoding="utf8")
    (root / ".gitignore").write_text(".ai/tasks/*/logs/\n__pycache__/\n", encoding="utf8")
    fixture_git(root, "init", "-b", "fixture")
    fixture_git(root, "config", "user.name", "Public Fixture")
    fixture_git(root, "config", "user.email", "fixture@example.invalid")
    fixture_git(root, "add", ".")
    fixture_git(root, "commit", "-m", "public synthetic fixture")
    started = start_task(
        root,
        objective="Closed transaction model",
        allowed_scope=["fixture.py"],
        forbidden_actions=["push", "deploy"],
    )
    assert started.task_id == TASK
    req = {
        k: True
        for k in (
            "acceptance_required",
            "integration_required",
            "targeted_mutation_required",
            "independent_verifier_required",
        )
    }
    facts = dict(
        impact_categories=[],
        controlled_actions=[],
        permission_requirements=["action_approval"],
        reversibility="reversible",
        business_direction_count=1,
        scope={"clear": True},
        impact={"level": "medium"},
        protections={"verified_backup": False, "dry_run": False},
        verification={"automatic": True, "tools_missing": False},
        change_characteristics=dict(
            mechanical=False,
            behavior_changed=True,
            code_modified=True,
            interaction_scope="cross_module",
            regression_risk=True,
            error_detectability="high",
        ),
        verification_requirements=req,
    )
    facts_path = seed_base / "facts.json"
    put_json(facts_path, facts)
    record_risk_facts(
        root, TASK, decision_unit_id="DU-001", input_path=facts_path, actor="fixture-classifier"
    )
    spec_body = "\n\n".join(
        f"## {h}\n\nRun bounded fixture checks; retain synthetic originals."
        for h in REQUIRED_SECTIONS.values()
    )
    resolve_task_path(root, TASK, "spec.md").write_text(
        f"# Public fixture\n\n{spec_body}\n", encoding="utf8"
    )
    freeze_task(root, TASK, actor="fixture-specifier")
    cls = classify_task(root, TASK, actor="fixture-classifier")
    assert cls["effective_route"] == "REVIEW" and cls["effective_verification_level"] == "V2"
    ctx = build_review_context(root, TASK, "design")
    record_review(
        root,
        TASK,
        actor="fixture-design-reviewer",
        input_path=dict(
            schema_version="1.0",
            review_id="REV-0001",
            review_stage="design",
            recorded_at=datetime.now(timezone.utc).isoformat(),
            context_sha256=ctx["context_sha256"],
            outcome="APPROVE",
            summary="Public synthetic fixture only",
            findings=[],
        ),
    )
    approve_task(root, TASK, approval_type="spec", actor="project-owner", reason="Fixture only")
    begin_task(root, TASK, actor="fixture-implementer")
    vctx = build_verifier_context(root, TASK)
    save_verifier_context(root, TASK, vctx)
    return root, vctx


def _build_model_seed(variant: str) -> tuple[tempfile.TemporaryDirectory[str], dict[str, Any]]:
    seed_dir = tempfile.TemporaryDirectory(prefix="aiflow-model-seed-", ignore_cleanup_errors=True)
    _, verifier_context = _create_task_seed_repo(Path(seed_dir.name), variant)
    return seed_dir, verifier_context


def _git_refresh(root: Path) -> None:
    subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "update-index", "--refresh", "-q"],
        cwd=root,
        capture_output=True,
        check=False,
        timeout=10,
    )


def _build_seed_variant(seed_root: Path, variant: str, material_bytes: bytes) -> _SeedVariant:
    seed_base = seed_root / ("n" if variant == "node-v2" else "d")
    root, vctx = _create_task_seed_repo(seed_base, variant)
    with patch.object(runtime, "_materials", lambda: material_bytes):
        inputs = runtime.prepare_installed_mutations(root, TASK, verifier_actor=ACTOR)
        lr_root = seed_base / "lr"
        shutil.copytree(root, lr_root, copy_function=shutil.copyfile)
        _git_refresh(lr_root)
        _write_action_file(lr_root, inputs, approved=True, suffix="fixture")
        run = resolve_task_path(lr_root, TASK, "logs") / ("IMUT-" + "0" * 16)
        use = runtime._consume_action(lr_root, inputs, run.relative_to(lr_root).as_posix())
        run.mkdir()
        put_json(run / "context.json", vctx)
        for index in range(5):
            (run / str(index) / "b").mkdir(parents=True)
            (run / str(index) / "m").mkdir()
        snap = node._root_snapshot(lr_root, TASK, run)
        input_doc = runtime._input_document(inputs)
    return _SeedVariant(root, lr_root, vctx, inputs, input_doc, use, snap)


def _verify_seed_bundle_immutability(bundle: _ModelSeedBundle) -> None:
    assert seed_tree_sha256(bundle.seed_root) == bundle.baseline_digest, (
        "Module-scoped read-only seed was modified during tests"
    )
    assert hashlib.sha256(POLICY_SOURCE.read_bytes()).hexdigest() == bundle.policy_sha256, (
        "Mutation touched the original Policy module"
    )


def _get_model_seed_bundle(request: pytest.FixtureRequest | None = None) -> _ModelSeedBundle:
    if not _SEED_BUNDLE_CACHE:
        seed_dir = tempfile.TemporaryDirectory(prefix="mt-", ignore_cleanup_errors=True)
        atexit.register(seed_dir.cleanup)
        seed_root = Path(seed_dir.name)
        prefix, base, mat, mat_bytes = _build_engine_seed(seed_root)
        policy_bytes = POLICY_SOURCE.read_bytes()
        policy_seed = seed_root / "policy.py"
        shutil.copyfile(POLICY_SOURCE, policy_seed)
        variants = {v: _build_seed_variant(seed_root, v, mat_bytes) for v in ("default", "node-v2")}
        _SEED_BUNDLE_CACHE.append(
            _ModelSeedBundle(
                seed_root,
                prefix,
                base,
                mat,
                mat_bytes,
                policy_seed,
                policy_bytes,
                hashlib.sha256(policy_bytes).hexdigest(),
                variants,
                seed_tree_sha256(seed_root),
            )
        )
    bundle = _SEED_BUNDLE_CACHE[0]
    if request is not None:
        mod_node = request.node.getparent(pytest.Module)
        if mod_node is not None and id(mod_node) not in _GUARDED_MODULES:
            _GUARDED_MODULES.add(id(mod_node))
            mod_node.addfinalizer(lambda: _verify_seed_bundle_immutability(bundle))
    return bundle


@pytest.fixture(scope="module", autouse=True)
def _model_seed_immutability_guard(request: pytest.FixtureRequest) -> Iterator[None]:
    bundle = _get_model_seed_bundle(request)
    try:
        yield
    finally:
        _verify_seed_bundle_immutability(bundle)


def _install_no_execution_guards(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    attempts: list[str] = []

    def no_exec(*_a: Any, **_kw: Any) -> Any:
        attempts.append("record-or-probe")
        raise AssertionError("portable logic fixture must not record or launch a probe")

    actual_popen = subprocess.Popen

    class GitOnlyPopen(actual_popen):
        def __init__(self, argv: Any, *args: Any, **kwargs: Any) -> None:
            if not isinstance(argv, (tuple, list)) or Path(argv[0]).name.casefold() not in {
                "git",
                "git.exe",
            }:
                no_exec(argv)
            super().__init__(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", GitOnlyPopen)
    monkeypatch.setattr(runtime, "record_installed_mutations", no_exec)
    for name in OS_PROCESS_APIS:
        if hasattr(os, name):
            monkeypatch.setattr(os, name, no_exec)
    for mod, names in (
        (node, ("run_node_process", "_process")),
        (processes, ("run_node_process", "run_execution")),
    ):
        for name in names:
            monkeypatch.setattr(mod, name, no_exec)
    return attempts


@pytest.fixture
def model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[Model]:
    bundle = _get_model_seed_bundle(request)
    orig = (runtime.record_installed_mutations, node._process, runtime._materials)
    attempts = _install_no_execution_guards(monkeypatch)
    variant = "node-v2" if getattr(request, "param", None) == "node-v2" else "default"
    seed = bundle.variants[variant]
    src = seed.logical_run_task_root if "logical_run" in request.fixturenames else seed.task_root
    root = Path(shutil.copytree(src, tmp_path / "task", copy_function=shutil.copyfile))
    _git_refresh(root)
    monkeypatch.setattr(runtime, "_materials", lambda: bundle.material_bytes)
    monkeypatch.setattr(node, "_windows_root", lambda: tmp_path / "public-windows-role")
    yield Model(
        root, seed.inputs, deepcopy(seed.verifier_context), deepcopy(bundle.material), *orig
    )
    assert not attempts, "a caught launch attempt must not make a logical test pass"


def action_file(model: Model, *, approved: bool = True, suffix: str = "fixture") -> Path:
    return _write_action_file(model.root, model.inputs, approved=approved, suffix=suffix)


def _transition_verifying(root: Path) -> None:
    transition_task_record(
        root,
        TASK,
        target_state="VERIFYING",
        event_type="verification_started",
        actor=ACTOR,
        payload={},
        satisfied_preconditions={"implementation_complete"},
    )


def test_prepare_uses_real_git_without_consumption_or_target_writes(model: Model) -> None:
    before = snapshot_tree(model.root)
    again = runtime.prepare_installed_mutations(model.root, TASK, verifier_actor=ACTOR)
    assert again.sha256 == model.inputs.sha256
    assert snapshot_tree(model.root) == before
    assert not list(resolve_task_path(model.root, TASK, "logs").glob("installed-action-*"))


@pytest.mark.parametrize("change", "source actor state".split())
def test_authority_rejects_drift_before_consumption(model: Model, change: str) -> None:
    actor = ACTOR
    if change == "source":
        (model.root / "fixture.py").write_text("value = 2\n", encoding="utf8")
    elif change == "actor":
        actor = "fixture-implementer"
    else:
        _transition_verifying(model.root)
    before = snapshot_tree(model.root)
    _assert_err(runtime.prepare_installed_mutations, model.root, TASK, verifier_actor=actor)
    assert snapshot_tree(model.root) == before


@pytest.mark.parametrize("unapproved", [False, True])
def test_missing_action_rejects_without_creating_receipt(model: Model, unapproved: bool) -> None:
    if unapproved:
        action_file(model, approved=False)
    before = snapshot_tree(model.root)
    _assert_err(runtime._select_action, model.root, model.inputs, code="ACTION_APPROVAL_REQUIRED")
    assert snapshot_tree(model.root) == before


def test_duplicate_current_approvals_are_ambiguous(model: Model) -> None:
    action_file(model, suffix="first")
    action_file(model, suffix="second")
    _assert_err(runtime._select_action, model.root, model.inputs, code="ACTION_APPROVAL_AMBIGUOUS")


def test_consumption_keeps_exact_originals_and_rejects_reuse(model: Model) -> None:
    action_file(model)
    ref = f".ai/tasks/{TASK}/logs/IMUT-{'0' * 16}"
    use = runtime._consume_action(model.root, model.inputs, ref)
    runtime._action_originals(model.root, model.inputs, use, model.root / ref)
    before = snapshot_tree(model.root)
    _assert_err(runtime._consume_action, model.root, model.inputs, ref, code="ACTION_APPROVAL_USED")
    assert snapshot_tree(model.root) == before


class Interrupted(BaseException):
    """Simulate loss of the transaction owner, without claiming process success."""


@pytest.mark.parametrize("point", ["event", "claim"])
def test_interrupted_reservation_cannot_be_reused(
    model: Model, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    action_file(model)
    with monkeypatch.context() as mp:
        if point == "event":
            mp.setattr(
                runtime,
                "record_task_event",
                lambda *_a, **_kw: (_ for _ in ()).throw(Interrupted()),
            )
        else:
            actual_write = node._write_new

            def stop_claim(path: Path, data: bytes) -> Any:
                if path.name.startswith("installed-action-launch-"):
                    raise Interrupted()
                return actual_write(path, data)

            mp.setattr(node, "_write_new", stop_claim)
        _assert_err(
            runtime._consume_action,
            model.root,
            model.inputs,
            f".ai/tasks/{TASK}/logs/IMUT-{'0' * 16}",
            exc=Interrupted,
        )
    _assert_err(runtime._select_action, model.root, model.inputs, code="ACTION_APPROVAL_USED")
    assert (
        len(list(resolve_task_path(model.root, TASK, "logs").glob("installed-action-use-*"))) == 1
    )


def test_concurrent_reservations_have_one_owner(
    model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    action_file(model)
    barrier, per_thread, select = Barrier(2), local(), runtime._select_action

    def simultaneous_select(*args: Any) -> Any:
        val = select(*args)
        if not getattr(per_thread, "selected", False):
            per_thread.selected = True
            barrier.wait(timeout=15)
        return val

    monkeypatch.setattr(runtime, "_select_action", simultaneous_select)

    def reserve(idx: int) -> Any:
        try:
            return runtime._consume_action(
                model.root, model.inputs, f".ai/tasks/{TASK}/logs/IMUT-{idx:016x}"
            )
        except AiflowError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(reserve, (1, 2)))
    assert sum(isinstance(v, dict) for v in outcomes) == 1 and "ACTION_APPROVAL_USED" in outcomes
    logs = resolve_task_path(model.root, TASK, "logs")
    assert len(list(logs.glob("installed-action-use-*"))) == 1
    assert len(list(logs.glob("installed-action-launch-*"))) == 1


@pytest.mark.parametrize("mode", "not_started interrupted root_changed".split())
def test_recorder_failure_retains_spent_action_without_any_probe_execution(
    model: Model, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    action_file(model)
    calls: list[Any] = []

    def rejected_job(argv: tuple[str, ...], **kw: Any) -> processes.NodeProcessResult:
        calls.append((argv, kw))
        assert argv[1:4] == ("-I", "-S", "-B") and kw["timeout_seconds"] == 60
        assert kw["cwd"].name == "b" and kw["environment"]["TMP"] == str(kw["cwd"] / "t")
        if mode == "interrupted":
            raise Interrupted()
        if mode == "root_changed":
            (model.root / "fixture.py").write_text("value = 9\n", encoding="utf8")
        return processes.NodeProcessResult(None, False, b"", b"", False, False, "not_started", True)

    monkeypatch.setattr(node, "_process", model.process_writer)
    monkeypatch.setattr(node, "run_node_process", rejected_job)
    kwargs = dict(verifier_actor=ACTOR, expected_inputs_sha256=model.inputs.sha256)
    if mode == "interrupted":
        _assert_err(model.recorder, model.root, TASK, exc=Interrupted, **kwargs)
    else:
        ref = model.recorder(model.root, TASK, **kwargs)
        doc = node._json(model.root / ref.ref)
        comp = node._json(model.root / ref.ref.removesuffix("run.json") / "completion.json")
        assert doc["failure"] is not None and comp["reference"] == asdict(ref)
        assert comp["failure"] == doc["failure"]
        assert doc["pairs"][0]["baseline"]["receipt"]["cleanup"] == "not_started"
        assert doc["pairs"][0]["mutant"] is None
        assert all(pair["baseline"] is None for pair in doc["pairs"][1:])
        if mode == "root_changed":
            assert doc["failure"] == "INSTALLED_MUTATION_ROOT_CHANGED"
    assert len(calls) == 1
    assert read_task_yaml(model.root, TASK, "task.yaml")["current_state"] == "IMPLEMENTING"
    logs = resolve_task_path(model.root, TASK, "logs")
    assert len(list(logs.glob("installed-action-use-*"))) == 1
    assert len(list(logs.glob("installed-action-launch-*"))) == 1
    _assert_err(model.recorder, model.root, TASK, **kwargs)
    assert len(calls) == 1, "a spent action reached the Job boundary a second time"


def test_recorder_rejects_stale_preparation_before_action_consumption(model: Model) -> None:
    action_file(model)
    before = snapshot_tree(model.root)
    _assert_err(
        model.recorder, model.root, TASK, verifier_actor=ACTOR, expected_inputs_sha256="0" * 64
    )
    assert snapshot_tree(model.root) == before


@pytest.mark.parametrize("probe_id", runtime.PROBE_IDS)
def test_stage_copies_and_fixed_overlay_stop_at_process_boundary(
    model: Model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe_id: str
) -> None:
    original = snapshot_tree(Path(model.materials["engine"]["closure"]["root"]))
    pair, calls = dict(id=probe_id, overlay=None, baseline=None, mutant=None), []
    monkeypatch.setattr(
        node,
        "_process",
        lambda *a, **kw: (calls.append((a, kw)), (_ for _ in ()).throw(Interrupted()))[1],
    )
    limits = [node.MAX_ENTRIES, node.MAX_TOTAL_BYTES]
    for role in ("baseline", "mutant"):
        _assert_err(
            runtime._run_stage,
            tmp_path / role,
            pair,
            role,
            probe_id,
            model.materials,
            limits,
            exc=Interrupted,
        )
        assert pair[role]["receipt"] is None and pair[role]["cache"]["entries"] == []
        assert all(
            i["identity"]["nlink"] == 1
            for i in pair[role]["closure"]["entries"]
            if i["kind"] == "file"
        )
    rel = "Lib/site-packages/aiflow/" + runtime._TARGETS[probe_id][0]
    before, changed = (
        (tmp_path / "baseline/i" / rel).read_bytes(),
        (tmp_path / "mutant/i" / rel).read_bytes(),
    )
    assert changed == runtime._transformed(probe_id, before) and changed != before
    assert pair["overlay"] == dict(
        path=rel, before_sha256=node._sha(before), after_sha256=node._sha(changed)
    )
    assert len(calls) == 2
    assert snapshot_tree(Path(model.materials["engine"]["closure"]["root"])) == original


@dataclass(frozen=True)
class LogicalRun:
    model: Model
    path: Path
    reference: runtime.InstalledMutationReference


def _rebind_root_snapshot(
    seed_snapshot: dict[str, Any], root: Path, run: Path, last_event: dict[str, Any]
) -> dict[str, Any]:
    git_dir, rows, pending = root / ".git", [], [root]
    while pending:
        path = pending.pop()
        if path == run:
            continue
        identity = node._metadata_identity(path)
        rows.append({"path": str(path), "identity": identity})
        if stat.S_ISDIR(identity["mode"]):
            with os.scandir(path) as children:
                pending.extend(Path(c.path) for c in children)
    rows.sort(key=lambda row: row["path"].encode("utf-8"))
    events = deepcopy(seed_snapshot["events"])
    events[-1] = last_event
    seed_git = Path(seed_snapshot["git_audit"]["git"])
    return {
        "identity": node._identity(node._safe_info(root, directory=True)),
        "git": {
            **seed_snapshot["git"],
            "index_sha256": node._sha(node._read(git_dir / "index")),
            "git_directory": str(git_dir),
        },
        "files": [
            {**r, "identity": node._identity(node._safe_info(root / r["path"]))}
            for r in seed_snapshot["files"]
        ],
        "task": deepcopy(seed_snapshot["task"]),
        "events": events,
        "governance": deepcopy(seed_snapshot["governance"]),
        "metadata": rows,
        "git_audit": {
            "git": str(git_dir),
            "common": str(git_dir),
            "ref": seed_snapshot["git_audit"]["ref"],
            "logs": {
                str(git_dir / Path(p).relative_to(seed_git)): deepcopy(info)
                for p, info in seed_snapshot["git_audit"]["logs"].items()
            },
        },
    }


def _make_logical_run(
    model: Model, use: dict[str, Any], run: Path, snap: dict[str, Any]
) -> LogicalRun:
    doc = dict(
        kind="installed-mutation-run-v1",
        version=1,
        inputs=runtime._input_document(model.inputs),
        action=use,
        before=snap,
        after=snap,
        pairs=[dict(id=p, overlay=None, baseline=None, mutant=None) for p in runtime.PROBE_IDS],
        failure="FIXTURE_NO_EXECUTION",
    )
    return LogicalRun(model, run / "run.json", rewrite_run(run / "run.json", doc, model.inputs))


@pytest.fixture
def logical_run(model: Model) -> LogicalRun:
    """A closed failure record with no probe reports and no claimed Job execution."""
    bundle = _get_model_seed_bundle()
    seed = next(v for v in bundle.variants.values() if v.inputs == model.inputs)
    logs = resolve_task_path(model.root, TASK, "logs")
    run = logs / ("IMUT-" + "0" * 16)
    assert run.is_dir()
    digest = seed.action_use["digest"]
    rec_path, clm_path = (
        logs / f"installed-action-use-{digest}.json",
        logs / f"installed-action-launch-{digest}.json",
    )
    rec_file = runtime._file(rec_path)
    claim = node._json(clm_path)
    claim["receipt_identity"] = rec_file["identity"]
    put_json(clm_path, claim)
    ev_path = resolve_task_path(model.root, TASK, "events.jsonl")
    lines = ev_path.read_text(encoding="utf8").splitlines()
    last_ev = json.loads(lines[-1])
    last_ev["payload"].update(
        receipt_device=rec_file["identity"]["device"], receipt_inode=rec_file["identity"]["inode"]
    )
    lines[-1] = json.dumps(last_ev, ensure_ascii=False, sort_keys=True)
    ev_path.write_text("\n".join(lines) + "\n", encoding="utf8")
    use = {**seed.action_use, "receipt": rec_file, "claim": runtime._file(clm_path)}
    snap = _rebind_root_snapshot(seed.root_snapshot, model.root, run, last_ev)
    return _make_logical_run(model, use, run, snap)


def retained_logical_run(model: Model) -> LogicalRun:
    run = resolve_task_path(model.root, TASK, "logs") / ("IMUT-" + "0" * 16)
    use = runtime._consume_action(model.root, model.inputs, run.relative_to(model.root).as_posix())
    run.mkdir()
    put_json(run / "context.json", model.context)
    for index in range(5):
        (run / str(index) / "b").mkdir(parents=True)
        (run / str(index) / "m").mkdir()
    return _make_logical_run(model, use, run, node._root_snapshot(model.root, TASK, run))


def rewrite_run(path: Path, document: dict, inputs: Any) -> runtime.InstalledMutationReference:
    raw = node._canonical(document)
    path.write_bytes(raw)
    ref = runtime.InstalledMutationReference(
        path.relative_to(path.parents[5]).as_posix(), len(raw), node._sha(raw)
    )
    assert ref.ref.startswith(".ai/tasks/")
    put_json(
        path.parent / "completion.json",
        dict(
            kind="installed-mutation-completion-v1",
            version=1,
            inputs_sha256=inputs.sha256,
            reference=asdict(ref),
            failure=document["failure"],
        ),
    )
    return ref


class ParserReached(BaseException):
    """Stop before any incomplete pair can be projected as executed or killed."""


def parser_sentinel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        runtime, "_pair_originals", lambda *_a, **_kw: (_ for _ in ()).throw(ParserReached())
    )


def collect(run: LogicalRun, reference: Any = None) -> runtime.InstalledMutationCurrent:
    return runtime.collect_installed_mutation_current(
        run.model.root, reference or run.reference, verifier_actor=ACTOR
    )


def _assert_rejected_facts(facts: Any) -> None:
    assert not facts.current and not facts.passed and facts.reason_codes


def test_current_is_typed_reference_bound_and_authority_is_read_only(
    logical_run: LogicalRun,
) -> None:
    before = snapshot_tree(logical_run.model.root)
    cur = collect(logical_run)
    assert type(cur) is runtime.InstalledMutationCurrent
    assert (
        cur.inputs.sha256 == logical_run.model.inputs.sha256
        and cur.reference == logical_run.reference
    )
    assert type(cur.root_snapshot) is bytes
    assert cur.root_snapshot == node._canonical(node._json_bytes(cur.root_snapshot))
    assert cur.allowed_git_paths == tuple(sorted(set(cur.allowed_git_paths)))
    assert snapshot_tree(logical_run.model.root) == before


def test_valid_logical_prefix_reaches_pair_parser_without_execution_or_write(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    cur = collect(logical_run)
    parser_sentinel(monkeypatch)
    before = snapshot_tree(logical_run.model.root)
    with pure_guard(monkeypatch), pytest.raises(ParserReached):
        runtime.replay_installed_mutations(
            logical_run.model.root, logical_run.reference, current=cur
        )
    assert snapshot_tree(logical_run.model.root) == before


def stage_node_v2_code_marker(run: LogicalRun, phase: str) -> dict:
    """Real ledger/files, synthetic public evidence; never authorize an execution."""
    from test_node_v2_evidence import public_node_evidence

    from aiflow.contracts import require_valid_contract
    from aiflow.evidence import verification_snapshot_sha256
    from aiflow.policy import load_policy_bundle
    from aiflow.review_service import _context_digest
    from aiflow.state import TRANSITIONS, create_transition_event
    from aiflow.task_service import _persist_event_and_task, read_task_record_strict

    root = run.model.root
    directory = resolve_task_path(root, TASK)
    for target in ("VERIFYING", "VERIFIED", "WAITING_FOR_FINAL_REVIEW"):
        rec = read_task_record_strict(root, TASK)
        rule = TRANSITIONS[(rec.task["current_state"], target)]
        transition_task_record(
            root,
            TASK,
            target_state=target,
            event_type=rule.event_type,
            actor=ACTOR,
            payload={},
            satisfied_preconditions=rule.preconditions,
        )
    rec = read_task_record_strict(root, TASK)
    cls, pol_sha = node._json(directory / "classification.json"), load_policy_bundle(root).sha256
    ev = public_node_evidence(root)
    common = {k: rec.task[k] for k in ("repository_id", "branch", "base_commit", "subject_commit")}
    design = node._json(directory / "reviews/REV-0001-r0001.json")
    ev.update(
        **common,
        spec_sha256=rec.task["frozen_spec_sha256"],
        classification_input_sha256=cls["classification_input_sha256"],
        verifier_actor=ACTOR,
        verifier_context_sha256=run.model.inputs.verifier_context_sha256,
    )
    ev["reproduce_command"][6] = ACTOR
    ev["review_refs"]["design"] = {k: design[k] for k in ("review_id", "context_sha256")}
    ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
    ctx = {
        "schema_version": "2.0",
        "review_stage": "implementation",
        "task_id": TASK,
        "decision_unit_ids": ["DU-001"],
        **common,
        "spec_sha256": rec.task["frozen_spec_sha256"],
        "policy_sha256": pol_sha,
        "classification_input_sha256": cls["classification_input_sha256"],
        "verification_snapshot_sha256": ev["verification_snapshot_sha256"],
        "content": {},
    }
    ctx["context_sha256"] = _context_digest(ctx)
    rev = {
        "schema_version": "1.0",
        "review_id": "REV-0002",
        "revision": 1,
        "task_id": TASK,
        "review_stage": "implementation",
        "reviewer": "fixture-code-reviewer",
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "context_sha256": ctx["context_sha256"],
        "outcome": "APPROVE",
        "summary": "Synthetic interrupted transaction only",
        "findings": [],
    }
    require_valid_contract("review-context", ctx)
    require_valid_contract("review-record", rev)
    put_json(directory / f"review-contexts/{ctx['context_sha256']}.json", ctx)
    put_json(directory / "reviews/REV-0002-r0001.json", rev)
    rev_ref = {k: rev[k] for k in ("review_id", "revision", "review_stage", "context_sha256")}
    record_task_event(
        root, TASK, event_type="review_recorded", actor=rev["reviewer"], payload=rev_ref
    )
    ev["review_refs"]["implementation"] = {k: rev[k] for k in ("review_id", "context_sha256")}
    require_valid_contract("evidence", ev)
    put_json(directory / "evidence.json", ev)
    approvals = node._json(directory / "approvals.json")
    rec = read_task_record_strict(root, TASK)
    instant = datetime.now(timezone.utc).isoformat()
    cand = {
        **approvals[0],
        "approval_type": "code",
        "approved_at": instant,
        "reason": "Logical staged transaction; no host execution claim",
        "evidence_sha256": node._sha(node._canonical(ev)),
    }
    event = create_transition_event(
        rec.task,
        target_state="APPROVED_FOR_MERGE",
        event_type="code_approved",
        actor="project-owner",
        payload={"approval_type": "code", "approvals": [cand], "structured_review": rev_ref},
        sequence=len(rec.events) + 1,
        satisfied_preconditions={"code_approval_valid"},
        occurred_at=instant,
    )
    marker = {
        "schema_version": "1.0",
        "task_id": TASK,
        "task": {**rec.task, "current_state": "APPROVED_FOR_MERGE", "updated_at": instant},
        "event": event,
        "approvals": [*approvals, cand],
    }
    put_json(directory / "approval_pending.json", marker)
    if phase in {"ledger_written", "event_applied"}:
        put_json(directory / "approvals.json", marker["approvals"])
    if phase == "event_applied":
        _persist_event_and_task(directory, marker["task"], event)
    return marker


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
@pytest.mark.parametrize("phase", "pending ledger_written event_applied".split())
def test_node_v2_real_current_replays_each_valid_code_transaction_phase_without_writes(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    stage_node_v2_code_marker(logical_run, phase)
    before = snapshot_tree(logical_run.model.root)
    cur = collect(logical_run)
    assert (
        f".ai/tasks/{TASK}/approval_pending.json"
        in node._json_bytes(cur.root_snapshot)["governance"]["paths"]
    )
    parser_sentinel(monkeypatch)
    with pure_guard(monkeypatch), pytest.raises(ParserReached):
        runtime.replay_installed_mutations(
            logical_run.model.root, logical_run.reference, current=cur
        )
    assert snapshot_tree(logical_run.model.root) == before


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
@pytest.mark.parametrize("role", ["before", "after"])
def test_node_v2_live_pending_exception_cannot_validate_a_forged_historical_role(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    stage_node_v2_code_marker(logical_run, "ledger_written")
    cur = collect(logical_run)
    live = node._json_bytes(cur.root_snapshot)
    assert (
        runtime._snapshot(live, logical_run.model.root, logical_run.model.inputs, current=True)
        == live
    )
    with pure_guard(monkeypatch):
        _assert_err(runtime._snapshot, live, logical_run.model.root, logical_run.model.inputs)
    doc = node._json(logical_run.path)
    doc[role] = deepcopy(live)
    ref = rewrite_run(logical_run.path, doc, logical_run.model.inputs)
    before = snapshot_tree(logical_run.model.root)
    _assert_err(collect, logical_run, ref)
    parser_sentinel(monkeypatch)
    with pure_guard(monkeypatch):
        _assert_rejected_facts(
            runtime.replay_installed_mutations(
                logical_run.model.root, ref, current=replace(cur, reference=ref)
            )
        )
    assert snapshot_tree(logical_run.model.root) == before


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
@pytest.mark.parametrize("finalize", [False, True])
def test_node_v2_public_service_rejects_implementer_before_claim_or_execution(
    model: Model, monkeypatch: pytest.MonkeyPatch, finalize: bool
) -> None:
    import aiflow.verification_service as service
    from aiflow.verifier_service import validate_verifier_actor

    observed, attempts = [], []

    def actor_guard(imp: str, ver: str) -> Any:
        observed.append((imp, ver))
        return validate_verifier_actor(imp, ver)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        attempts.append((args, kwargs))
        raise AssertionError("The implementer reached claim, transition or execution")

    monkeypatch.setattr(service, "validate_verifier_actor", actor_guard)
    monkeypatch.setattr(node, "precheck_node_materials", lambda *_: None)
    monkeypatch.setattr(service, "_ci_git_assessment", lambda *_: None)
    for target in (
        (service, "_start_local_verification"),
        (node, "claim_node_v2_run"),
        (node, "execute_node_verification"),
    ):
        monkeypatch.setattr(*target, forbidden)
    before = snapshot_tree(model.root)
    opts: dict[str, Any] = (
        {"finalize": True}
        if finalize
        else {
            "node_materials_sha256": "a" * 64,
            "node_installed_mutation_run": "IMUT-0123456789abcdef",
        }
    )
    _assert_err(
        service.verify_task,
        model.root,
        TASK,
        actor="fixture-implementer",
        code="VERIFIER_ACTOR_NOT_INDEPENDENT",
        **opts,
    )
    assert observed == [("fixture-implementer", "fixture-implementer")] and attempts == []
    assert snapshot_tree(model.root) == before


def test_preparation_inputs_cannot_stand_in_for_typed_current(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    parser_sentinel(monkeypatch)
    with pure_guard(monkeypatch):
        _assert_rejected_facts(
            runtime.replay_installed_mutations(
                logical_run.model.root, logical_run.reference, current=logical_run.model.inputs
            )
        )


@pytest.mark.parametrize("change", "path size digest".split())
def test_current_cannot_be_reused_for_another_reference(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    cur = collect(logical_run)
    wrong = replace(
        logical_run.reference,
        **{
            "path": {"ref": logical_run.reference.ref.replace("IMUT-000", "IMUT-100")},
            "size": {"size": logical_run.reference.size + 1},
            "digest": {"sha256": "f" * 64},
        }[change],
    )
    parser_sentinel(monkeypatch)
    with pure_guard(monkeypatch):
        _assert_rejected_facts(
            runtime.replay_installed_mutations(logical_run.model.root, wrong, current=cur)
        )


@pytest.mark.parametrize("key", "files metadata".split())
def test_self_rehashed_missing_inventory_is_rejected_before_pair_parser(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    parser_sentinel(monkeypatch)
    orig = collect(logical_run)
    with pure_guard(monkeypatch), pytest.raises(ParserReached):
        runtime.replay_installed_mutations(
            logical_run.model.root, logical_run.reference, current=orig
        )
    doc = node._json(logical_run.path)
    assert doc["before"][key]
    doc["before"][key] = doc["after"][key] = []
    ref = rewrite_run(logical_run.path, doc, logical_run.model.inputs)
    try:
        cur = collect(logical_run, ref)
    except AiflowError:
        return
    with pure_guard(monkeypatch):
        _assert_rejected_facts(
            runtime.replay_installed_mutations(logical_run.model.root, ref, current=cur)
        )


def test_collector_accepts_registered_state_advancement_with_stable_inputs(
    logical_run: LogicalRun,
) -> None:
    _transition_verifying(logical_run.model.root)
    cur = collect(logical_run)
    assert read_task_yaml(logical_run.model.root, TASK, "task.yaml")["current_state"] == "VERIFYING"
    assert cur.inputs.sha256 == logical_run.model.inputs.sha256


def test_collector_accepts_registered_governance_only_commit(logical_run: LogicalRun) -> None:
    model = logical_run.model
    approve_task(
        model.root,
        TASK,
        approval_type="action",
        actor="project-owner",
        reason="Append-only fixture approval; never grants host execution",
        action_file=resolve_task_path(
            model.root, TASK, "action-installed-engine-mutation-fixture.json"
        ),
    )
    p = f".ai/tasks/{TASK}/"
    fixture_git(model.root, "add", p + "approvals.json", p + "events.jsonl", p + "task.yaml")
    fixture_git(model.root, "commit", "-m", "append fixture governance only")
    cur = collect(logical_run)
    assert cur.inputs.sha256 == model.inputs.sha256 and cur.allowed_git_paths


@pytest.mark.parametrize("drift", "tracked ignored unregistered_governance history".split())
def test_collector_rejects_complete_root_or_history_drift(
    logical_run: LogicalRun, drift: str
) -> None:
    root = logical_run.model.root
    if drift == "tracked":
        (root / "fixture.py").write_text("value = 2\n", encoding="utf8")
    elif drift == "ignored":
        (root / "__pycache__").mkdir()
        (root / "__pycache__/unbound.pyc").write_bytes(b"unbound")
    elif drift == "unregistered_governance":
        resolve_task_path(root, TASK, "unregistered.json").write_bytes(b"{}")
    else:
        reflog = root / ".git/logs/HEAD"
        history = reflog.read_bytes()
        assert history.endswith(b"\n")
        reflog.write_bytes(history[:-1])
    before = snapshot_tree(root)
    _assert_err(collect, logical_run)
    assert snapshot_tree(root) == before


def _tamper_snapshot_fault(snap: dict[str, Any], root: Path, fault: str) -> None:
    sent = "--untrusted-historical-argument"
    if fault in {"head_argument", "tree_argument"}:
        snap["git"][fault.split("_")[0]] = sent
    elif fault == "index_digest":
        snap["git"]["index_sha256"] = "A" * 64
    elif fault == "git_parent_escape":
        snap["git"]["git_directory"] += "/../foreign.git"
    elif fault == "foreign_git_role":
        snap["git_audit"]["git"] = str(root.parent / "foreign.git")
    elif fault == "branch_ref_escape":
        snap["git_audit"]["ref"] = "refs/heads/../../foreign"
    elif fault == "reflog_digest":
        next(iter(snap["git_audit"]["logs"].values()))["sha256"] = "not-a-digest"
    elif fault == "protected_path_escape":
        snap["files"][0]["path"] = "../foreign.py"
    elif fault == "protected_digest":
        snap["files"][0]["sha256"] = "not-a-digest"
    elif fault == "protected_boolean_size":
        snap["files"][0]["size"] = True
    elif fault == "identity_type":
        snap["identity"]["inode"] = True
    elif fault == "foreign_metadata":
        snap["metadata"][0]["path"] = str(root.parent / "foreign.py")
    elif fault == "metadata_alias":
        snap["metadata"].append(deepcopy(snap["metadata"][0]))
    elif fault == "immutable_inventory":
        assert snap["governance"]["immutable"]
        snap["governance"]["immutable"] = {}
    elif fault == "approval_prefix":
        snap["governance"]["approvals"][0]["reason"] = "rewritten historical approval"
    elif fault == "approval_inventory_shortened":
        assert snap["governance"]["approvals"]
        snap["governance"]["approvals"] = []
    elif fault == "consume_digest":
        snap["events"][-1]["payload"]["action_sha256"] = "0" * 64
    else:
        snap["events"].pop()


@pytest.mark.parametrize(
    "fault",
    (
        "head_argument tree_argument index_digest git_parent_escape foreign_git_role "
        "branch_ref_escape reflog_digest protected_path_escape protected_digest "
        "protected_boolean_size identity_type foreign_metadata metadata_alias "
        "immutable_inventory approval_prefix approval_inventory_shortened "
        "consume_digest consume_prefix"
    ).split(),
)
def test_self_rehashed_historical_bindings_reject_before_untrusted_git_use(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    doc = node._json(logical_run.path)
    for snap in (doc["before"], doc["after"]):
        _tamper_snapshot_fault(snap, logical_run.model.root, fault)
    ref = rewrite_run(logical_run.path, doc, logical_run.model.inputs)
    actual_git, unsafe, sent = node._git, [], "--untrusted-historical-argument"

    def checked_git(root: Path, *arguments: str) -> Any:
        if any(sent in val for val in arguments):
            unsafe.append(arguments)
            raise AssertionError("historical command data reached Git before validation")
        return actual_git(root, *arguments)

    monkeypatch.setattr(node, "_git", checked_git)
    before = snapshot_tree(logical_run.model.root)
    _assert_err(collect, logical_run, ref)
    assert not unsafe and snapshot_tree(logical_run.model.root) == before


def test_retried_approval_identity_keeps_first_seen_ledger_record(
    model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    action_file(model)
    first = deepcopy(node._json(resolve_task_path(model.root, TASK, "approvals.json"))[-1])
    duplicate = {**first, "approved_at": "2000-01-01T00:00:00Z"}
    assert duplicate != first
    record_task_event(
        model.root,
        TASK,
        event_type="approval_recorded",
        actor=first["actor"],
        payload={"approval_type": "action", "approvals": [duplicate]},
    )
    run = retained_logical_run(model)
    assert node._json(run.path)["before"]["governance"]["approvals"][-1] == first
    cur = collect(run)
    parser_sentinel(monkeypatch)
    with pure_guard(monkeypatch), pytest.raises(ParserReached):
        runtime.replay_installed_mutations(model.root, run.reference, current=cur)


@pytest.mark.parametrize(
    "fault",
    (
        "snapshot_protocol noncanonical_snapshot git_directory_allowance foreign_allowance "
        "duplicate_allowance post_collection_bytes post_collection_metadata post_collection_history"
    ).split(),
)
def test_pure_reader_rejects_changed_authority_or_current_files_without_git_or_writes(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    cur, root = collect(logical_run), logical_run.model.root
    if fault == "snapshot_protocol":
        cur = replace(cur, root_snapshot=b"{}")
    elif fault == "noncanonical_snapshot":
        cur = replace(cur, root_snapshot=cur.root_snapshot + b"\n")
    elif fault == "git_directory_allowance":
        cur = replace(cur, allowed_git_paths=(str(root / ".git/objects"),))
    elif fault == "foreign_allowance":
        cur = replace(cur, allowed_git_paths=(str(root / "fixture.py"),))
    elif fault == "duplicate_allowance":
        cur = replace(cur, allowed_git_paths=(str(root / ".git/index"),) * 2)
    elif fault == "post_collection_bytes":
        (root / "fixture.py").write_bytes(b"value = 2\n")
    elif fault == "post_collection_metadata":
        (root / "__pycache__").mkdir()
    else:
        _transition_verifying(root)
    parser_sentinel(monkeypatch)
    before = snapshot_tree(root)
    with pure_guard(monkeypatch):
        _assert_rejected_facts(
            runtime.replay_installed_mutations(root, logical_run.reference, current=cur)
        )
    assert snapshot_tree(root) == before


@dataclass(frozen=True)
class PhaseFixture:
    phase: Path
    stage: dict
    materials: dict
    report: dict


@pytest.fixture
def phase_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[PhaseFixture]:
    """Exact parser input files, not an assertion that their synthetic Job ran."""
    bundle = _get_model_seed_bundle()
    attempts = _install_no_execution_guards(monkeypatch)
    monkeypatch.setattr(runtime, "_materials", lambda: bundle.material_bytes)
    monkeypatch.setattr(node, "_windows_root", lambda: tmp_path / "public-windows-role")
    yield parser_phase(deepcopy(bundle.material), tmp_path / "parser-phase", PROBE)
    assert not attempts, "a caught launch attempt must not make a logical test pass"


def parser_phase(
    model: Model | dict[str, Any],
    phase: Path,
    probe_id: str,
    *,
    stage: Any = None,
    mutant: bool = False,
) -> PhaseFixture:
    mats = model.materials if isinstance(model, Model) else model
    if stage is None:
        phase.mkdir()
        closure = node._copy_tree(
            Path(mats["engine"]["closure"]["root"]), phase / "i", mats["engine"]["closure"]
        )
        for name in ("c", "t", "h"):
            (phase / name).mkdir()
        stage = dict(closure=closure, cache=node._inventory(phase / "c"), receipt=None)
    closure = stage["closure"]
    (phase / "raw").mkdir()
    report: dict[str, Any] = dict(
        protocol="installed-probe-v1",
        probe_id=probe_id,
        terminal="complete",
        cases=[
            dict(
                id=cid,
                setup="passed",
                call="passed",
                teardown="passed",
                observed=obs,
                exception=None,
            )
            for cid, obs in mats["probes"]["cases"][probe_id]
        ],
    )
    if mutant:
        anchor = mats["probes"]["anchors"][probe_id]
        report["cases"][-1].update(
            call="failed",
            observed=mats["probes"]["mutant_observations"][probe_id],
            exception=dict(
                type="AssertionError",
                message="synthetic classifier input only",
                frames=[
                    dict(
                        path=str(phase / "i/Lib/site-packages/aiflow/installed_probe.py"),
                        line=anchor["line"],
                        function=anchor["function"],
                    )
                ],
            ),
        )
    files = {
        i["path"].removeprefix("Lib/site-packages/"): i
        for i in closure["entries"]
        if i["kind"] == "file"
    }
    target = runtime._TARGETS[probe_id][0].removesuffix(".py")
    loaded = [
        dict(name=n, path=r, size=files[r]["size"], sha256=files[r]["sha256"])
        for n, r in sorted(
            (
                ("aiflow", "aiflow/__init__.py"),
                ("aiflow.installed_probe", "aiflow/installed_probe.py"),
                (f"aiflow.{target}", f"aiflow/{target}.py"),
            )
        )
    ]
    interp = mats["interpreter"]
    outer = dict(
        kind="installed-probe-execution-v1",
        probe=report,
        loaded=loaded,
        interpreter=dict(
            executable=interp["executable"]["path"],
            base_executable=interp["base_executable"]["path"],
            base_prefix=interp["base_prefix"],
            implementation="cpython",
            version=[3, 11, 0],
            cache_tag="cpython-311",
            isolated=1,
            no_site=1,
            optimize=0,
            dont_write_bytecode=True,
            debug=True,
            cache_prefix=str(phase / "c"),
        ),
    )
    job = dict(
        process_id=100,
        creation_time_filetime=100,
        created_suspended=True,
        assigned=True,
        initial_membership=True,
        resumed=True,
        job_empty=True,
        stdout_eof=True,
        stderr_eof=True,
        terminate_requested=False,
        closed=True,
    )
    raw = node._canonical(outer) + b"\n"
    receipt = dict(
        returncode=int(mutant),
        timed_out=False,
        stdout_overflow=False,
        stderr_overflow=False,
        cleanup="confirmed",
        execution_error=False,
        receipt=job,
        stdout_sha256=node._sha(raw),
        stderr_sha256=node._sha(b""),
        stdout_size=len(raw),
        stderr_size=0,
        argv=list(runtime._argv(phase, probe_id, mats)),
        cwd=str(phase),
        environment_sha256=node._sha(node._canonical(runtime._environment(phase, interp))),
        timeout_seconds=60,
        duration_ms=1,
    )
    stage["receipt"] = receipt
    for sub, content in (
        ("raw/stdout.raw", raw),
        ("raw/stdout.log", raw),
        ("raw/stderr.raw", b""),
        ("raw/stderr.log", b""),
    ):
        (phase / sub).write_bytes(content)
    put_json(phase / "raw/receipt.json", receipt)
    put_json(phase / "report.json", outer)
    return PhaseFixture(phase, stage, mats, report)


def test_closed_report_parser_reads_valid_synthetic_protocol_without_side_effects(
    phase_fixture: PhaseFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = snapshot_tree(phase_fixture.phase)
    with pure_guard(monkeypatch):
        report = runtime._envelope(
            phase_fixture.phase, phase_fixture.stage, PROBE, phase_fixture.materials
        )
    assert report == phase_fixture.report and snapshot_tree(phase_fixture.phase) == before


def make_parser_pair(
    model: Model, run: Path, probe_id: str, monkeypatch: pytest.MonkeyPatch, *, index: int = 0
) -> dict:
    """Stop real copy/AST logic before execution, then write synthetic protocol inputs."""
    (run / str(index)).mkdir(parents=True, exist_ok=True)
    pair: dict[str, Any] = dict(id=probe_id, overlay=None, baseline=None, mutant=None)
    limits = [node.MAX_ENTRIES, node.MAX_TOTAL_BYTES]
    with monkeypatch.context() as mp:
        mp.setattr(node, "_process", lambda *_a, **_kw: (_ for _ in ()).throw(Interrupted()))
        for role, name in (("baseline", "b"), ("mutant", "m")):
            phase = run / str(index) / name
            if phase.exists():
                assert not any(phase.iterdir()), "only the fixture-created empty role is reusable"
                phase.rmdir()
            _assert_err(
                runtime._run_stage,
                phase,
                pair,
                role,
                probe_id,
                model.materials,
                limits,
                exc=Interrupted,
            )
            parser_phase(model, phase, probe_id, stage=pair[role], mutant=role == "mutant")
    return pair


@pytest.mark.parametrize("failure", ["FIXTURE_NO_EXECUTION", "invalid failure marker"])
def test_synthetic_logical_failure_cannot_become_execution_pass(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    model, doc = logical_run.model, node._json(logical_run.path)
    doc["pairs"] = [
        make_parser_pair(model, logical_run.path.parent, pid, monkeypatch, index=i)
        for i, pid in enumerate(runtime.PROBE_IDS)
    ]
    doc["failure"] = failure
    ref = rewrite_run(logical_run.path, doc, model.inputs)
    try:
        cur = collect(logical_run, ref)
    except AiflowError:
        assert failure != "FIXTURE_NO_EXECUTION"
        return
    with pure_guard(monkeypatch):
        facts = runtime.replay_installed_mutations(model.root, ref, current=cur)
    assert not facts.passed and not facts.all_killed
    assert facts.current is (failure == "FIXTURE_NO_EXECUTION")
    if facts.current:
        assert list(facts.results) == [(p, "killed") for p in runtime.PROBE_IDS]


@pytest.mark.parametrize("probe_id", runtime.PROBE_IDS)
def test_synthetic_pair_protocol_binds_real_fixed_overlay_without_claiming_execution(
    model: Model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe_id: str
) -> None:
    run = tmp_path / "synthetic-parser-run"
    pair = make_parser_pair(model, run, probe_id, monkeypatch)
    before = snapshot_tree(run)
    with pure_guard(monkeypatch):
        outcome = runtime._pair_originals(run, 0, pair, probe_id, model.materials)
    assert outcome == "killed", "synthetic classifier input did not match its fixed assertion"
    assert snapshot_tree(run) == before


@pytest.mark.parametrize(
    "fault", "overlay role baseline_bytes extra_mutant_change shared_identity".split()
)
def test_pair_parser_rejects_bound_copy_or_overlay_substitution(
    model: Model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    run = tmp_path / "synthetic-parser-run"
    pair = make_parser_pair(model, run, PROBE, monkeypatch)
    if fault == "overlay":
        pair["overlay"]["after_sha256"] = "0" * 64
    elif fault == "role":
        pair["mutant"]["closure"]["root"] = pair["baseline"]["closure"]["root"]
    elif fault in {"baseline_bytes", "extra_mutant_change"}:
        name, role = ("b", "baseline") if fault == "baseline_bytes" else ("m", "mutant")
        prefix = run / "0" / name / "i"
        (prefix / "Lib/site-packages/aiflow/errors.py").write_bytes(b"unrelated = True\n")
        pair[role]["closure"] = node._inventory(prefix)
    else:
        orig = next(
            i for i in model.materials["engine"]["closure"]["entries"] if i["kind"] == "file"
        )
        row = next(i for i in pair["baseline"]["closure"]["entries"] if i["path"] == orig["path"])
        row["identity"] = orig["identity"]
    with pure_guard(monkeypatch):
        _assert_err(runtime._pair_originals, run, 0, pair, PROBE, model.materials)


def test_failed_positive_control_in_synthetic_pair_is_unverified(
    model: Model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = tmp_path / "synthetic-parser-run"
    pair = make_parser_pair(model, run, PROBE, monkeypatch)
    phase = run / "0/b"
    outer = node._json(phase / "report.json")
    outer["probe"]["cases"][0]["observed"] = {"unrelated": True}
    data = node._canonical(outer) + b"\n"
    put_json(phase / "report.json", outer)
    (phase / "raw/stdout.raw").write_bytes(data)
    (phase / "raw/stdout.log").write_bytes(data)
    pair["baseline"]["receipt"].update(stdout_size=len(data), stdout_sha256=node._sha(data))
    put_json(phase / "raw/receipt.json", pair["baseline"]["receipt"])
    with pure_guard(monkeypatch):
        assert runtime._pair_originals(run, 0, pair, PROBE, model.materials) == "unverified"


def interpreter_layout(model: Model, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Model the host-layout parser with ordinary data files, never run them."""
    interp = model.materials["interpreter"]
    facts = dict(
        prefix=interp["prefix"],
        base_prefix=interp["base_prefix"],
        executable=interp["executable"]["path"],
        _base_executable=interp["base_executable"]["path"],
        implementation=SimpleNamespace(name="cpython", cache_tag="cpython-311"),
        version_info=(3, 11, 0),
        dont_write_bytecode=True,
        flags=SimpleNamespace(isolated=0),
    )
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(**facts))
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))
    return facts


def test_supported_layout_parser_binds_all_interpreter_file_bytes(
    model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    interpreter_layout(model, monkeypatch)
    with pure_guard(monkeypatch):
        assert runtime._interpreter() == model.materials["interpreter"]


@pytest.mark.parametrize(
    "fault", "bytecode_enabled base_install wrong_executable wrong_version".split()
)
def test_layout_parser_rejects_unsupported_or_write_enabled_parent(
    model: Model, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    facts = interpreter_layout(model, monkeypatch)
    if fault == "bytecode_enabled":
        facts["dont_write_bytecode"] = False
    elif fault == "base_install":
        facts["prefix"] = facts["base_prefix"]
    elif fault == "wrong_executable":
        facts["executable"] = facts["_base_executable"]
    else:
        facts["version_info"] = (3, 12, 0)
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(**facts))
    with pure_guard(monkeypatch):
        _assert_err(runtime._interpreter)


def test_material_collector_binds_copyable_distribution_and_fixed_probe_sources(
    model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiflow import installed_probe

    with pure_guard(monkeypatch):
        _assert_err(
            runtime._input_document, replace(model.inputs, materials=model.inputs.materials + b"\n")
        )
    interp = model.materials["interpreter"]
    prefix = Path(interp["prefix"])
    files = [runtime._file(p) for p in prefix.rglob("*") if p.is_file()]
    installed = dict(
        distributions=[dict(files=files)], startup=dict(files=[], pyvenv_configuration=None)
    )
    monkeypatch.setattr(runtime, "_interpreter", lambda: interp)
    monkeypatch.setattr(
        runtime, "__file__", str(Path(interp["site"]) / "aiflow/installed_mutations.py")
    )
    monkeypatch.setattr(
        installed_probe, "__file__", str(Path(interp["site"]) / "aiflow/installed_probe.py")
    )
    monkeypatch.setattr(node, "_engine", lambda **kw: installed)
    monkeypatch.setattr(node, "_host_tools", lambda **kw: {})
    with pure_guard(monkeypatch):
        material = node._json_bytes(model.material_collector())
    assert material["engine"]["closure"] == runtime._closure(installed, prefix)
    assert material["probes"]["source"]["path"] == installed_probe.__file__
    assert material["operators"]["bootstrap_sha256"] == node._sha(runtime._BOOTSTRAP.encode())
    monkeypatch.setattr(runtime, "__file__", str(ROOT / "src/aiflow/installed_mutations.py"))
    with pure_guard(monkeypatch):
        _assert_err(model.material_collector)


def test_distribution_closure_rejects_file_outside_bound_prefix(
    model: Model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside.py"
    outside.write_bytes(b"unbound = True\n")
    installed = dict(
        distributions=[dict(files=[runtime._file(outside)])],
        startup=dict(files=[], pyvenv_configuration=None),
    )
    with pure_guard(monkeypatch):
        _assert_err(runtime._closure, installed, Path(model.materials["interpreter"]["prefix"]))


BOOTSTRAP_MODULES = {
    "plain": "def plain():\n    return 'bound'\n",
    "contextmanager": (
        "from contextlib import contextmanager\ndef plain():\n    return 'bound'\n"
        "@contextmanager\ndef guard():\n    yield 'bound'\n"
    ),
    "wrong_plain_filename": (
        "exec(compile(\"def guard():\\n    return 'foreign'\\n\", 'foreign.py', 'exec'))\n"
    ),
    "forged_wrapped_plain": (
        "def generator():\n    yield 'bound'\n"
        "exec(compile(\"def guard():\\n    return 'foreign'\\n\", 'foreign.py', 'exec'))\n"
        "guard.__wrapped__ = generator\n"
    ),
    "foreign_decorator": (
        "from functools import wraps\ndef generator():\n    yield 'bound'\n"
        "ns={'__name__':'foreign_decorator','wraps':wraps}\n"
        "exec(compile('def dec(f):\\n @wraps(f)\\n def h(*a,**kw):\\n  return f(*a,**kw)\\n"
        " return h\\n', 'foreign_decorator.py', 'exec'),ns)\nguard=ns['dec'](generator)\n"
    ),
    "foreign_wrapper_globals": (
        "import contextlib\nfrom types import FunctionType\nfrom functools import update_wrapper\n"
        "def generator():\n    yield 'bound'\n"
        "orig=contextlib.contextmanager(generator)\n"
        "guard=FunctionType(orig.__code__,dict(vars(contextlib)),closure=orig.__closure__)\n"
        "update_wrapper(guard,generator)\n"
    ),
    "wrong_closure": (
        "from contextlib import contextmanager\n@contextmanager\ndef guard():\n    yield 'bound'\n"
        "def other():\n    yield 'bound'\nguard.__wrapped__=other\n"
    ),
    "nongenerator_wrapped": (
        "from contextlib import contextmanager\n@contextmanager\ndef guard():\n    return 'bound'\n"
    ),
    "wrong_wrapped_filename": (
        "from contextlib import contextmanager\n"
        "exec(compile(\"def generator():\\n    yield 'foreign'\\n\",'foreign.py','exec'))\n"
        "guard=contextmanager(generator)\ndel generator\n"
    ),
    "empty_closure": (
        "from contextlib import contextmanager\n@contextmanager\ndef guard():\n    yield 'bound'\n"
        "del guard.__closure__[0].cell_contents\n"
    ),
    "nonfunction_wrapped": (
        "from contextlib import contextmanager\n@contextmanager\ndef guard():\n    yield 'bound'\n"
        "guard.__wrapped__=object()\n"
    ),
    "async_generator_wrapped": (
        "from contextlib import contextmanager\n"
        "@contextmanager\nasync def guard():\n    yield 'bound'\n"
    ),
}


@pytest.mark.parametrize("case", tuple(BOOTSTRAP_MODULES))
def test_real_isolated_bootstrap_enforces_bound_function_origin_and_exact_wire(
    tmp_path: Path, case: str
) -> None:
    site = tmp_path / "site"
    pkg = site / "aiflow"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf8")
    (pkg / "guards.py").write_text(BOOTSTRAP_MODULES[case], encoding="utf8")
    (pkg / "installed_probe.py").write_text(
        "from . import guards\ndef run_probe(probe_id):\n    assert probe_id == 'MUT-V2-001'\n"
        "    return dict(protocol='synthetic-bootstrap-only',probe_id=probe_id,"
        "terminal='complete',cases=[dict(id='synthetic-only',setup='passed',call='passed',"
        "teardown='passed',observed={'synthetic':True},exception=None)])\n",
        encoding="utf8",
    )
    cache, temporary, home = (tmp_path / n for n in ("c", "t", "h"))
    for d in (cache, temporary, home):
        d.mkdir()
    env = {
        "PATH": os.defpath,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TMP": str(temporary),
        "TEMP": str(temporary),
        "TMPDIR": str(temporary),
        **{k: os.environ[k] for k in ("SystemRoot", "WINDIR", "SystemDrive") if k in os.environ},
    }
    before = snapshot_tree(site)
    argv = [
        sys.executable,
        "-I",
        "-S",
        "-B",
        "-X",
        f"pycache_prefix={cache}",
        "-c",
        runtime._BOOTSTRAP,
        str(site),
        PROBE,
        str(cache),
    ]
    res = subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, timeout=30, check=False)
    assert snapshot_tree(site) == before and not list(cache.iterdir())
    if case in {"plain", "contextmanager"}:
        assert res.returncode == 0 and res.stderr == b""
        outer = node._json_bytes(res.stdout)
        assert res.stdout == node._canonical(outer) + b"\n" and res.stdout.count(b"\n") == 1
        assert outer["probe"]["protocol"] == "synthetic-bootstrap-only"
        assert [r["name"] for r in outer["loaded"]] == [
            "aiflow",
            "aiflow.guards",
            "aiflow.installed_probe",
        ]
        assert outer["interpreter"]["isolated"] == outer["interpreter"]["no_site"] == 1
        assert outer["interpreter"]["dont_write_bytecode"] is True
        assert outer["interpreter"]["cache_prefix"] == str(cache)
    else:
        assert (
            res.returncode != 0
            and res.stdout == b""
            and b"GUARD_CODE_ORIGIN_MISMATCH" in res.stderr
        )


def _tamper_protocol_fault(
    phase: Path, stage: dict, receipt: dict, outer: dict, fault: str
) -> bool:
    updates_outer = False
    if fault == "unknown_cleanup":
        receipt["cleanup"] = "unknown"
    elif fault == "missing_job":
        receipt["receipt"] = None
    elif fault == "job_eof":
        receipt["receipt"]["stdout_eof"] = False
    elif fault == "timeout":
        receipt["timed_out"] = True
    elif fault == "overflow":
        receipt["stderr_overflow"] = True
    elif fault == "wrong_argv":
        receipt["argv"].append("unbound")
    elif fault == "wrong_environment":
        receipt["environment_sha256"] = "0" * 64
    elif fault == "boolean_exit":
        receipt["returncode"] = False
    elif fault == "wrong_cwd":
        receipt["cwd"] = str(phase.parent)
    elif fault == "wrong_duration":
        receipt["duration_ms"] = True
    elif fault == "raw_mismatch":
        (phase / "raw/stdout.raw").write_bytes(b"{}\n")
    elif fault == "stderr":
        data = b"Traceback (most recent call last):\nRuntimeError: unreported\n"
        (phase / "raw/stderr.raw").write_bytes(data)
        (phase / "raw/stderr.log").write_bytes(redact_text(data.decode()).encode())
        receipt.update(stderr_size=len(data), stderr_sha256=node._sha(data))
    elif fault == "undeclared_output":
        (phase / "unexpected.txt").write_bytes(b"unbound")
    elif fault == "cache_output":
        (phase / "c/unbound.pyc").write_bytes(b"unbound")
    elif fault == "closure_changed":
        (phase / "i/Lib/site-packages/aiflow/errors.py").write_bytes(b"unbound")
    else:
        updates_outer = True
        if fault == "loaded_path":
            outer["loaded"][-1]["path"] = "aiflow/unbound.py"
        elif fault == "loaded_valid_wrong_name":
            row = next(
                i
                for i in stage["closure"]["entries"]
                if i["path"] == "Lib/site-packages/aiflow/errors.py"
            )
            outer["loaded"][-1].update(
                path="aiflow/errors.py", size=row["size"], sha256=row["sha256"]
            )
        elif fault == "missing_guard":
            outer["loaded"].pop()
        elif fault == "duplicate_module":
            outer["loaded"].append(outer["loaded"][-1])
        elif fault == "wrong_interpreter":
            outer["interpreter"]["isolated"] = 0
        elif fault == "extra_field":
            outer["probe"]["unbound"] = True
    return updates_outer


@pytest.mark.parametrize(
    "fault",
    (
        "unknown_cleanup missing_job job_eof timeout overflow wrong_argv wrong_environment "
        "boolean_exit wrong_cwd wrong_duration raw_mismatch stderr loaded_path "
        "loaded_valid_wrong_name missing_guard duplicate_module wrong_interpreter extra_field "
        "duplicate_key undeclared_output cache_output closure_changed"
    ).split(),
)
def test_closed_parser_rejects_self_rehashed_unsafe_protocol(
    phase_fixture: PhaseFixture, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    phase, stage = phase_fixture.phase, phase_fixture.stage
    receipt, outer = deepcopy(stage["receipt"]), node._json(phase / "report.json")
    if _tamper_protocol_fault(phase, stage, receipt, outer, fault):
        data = node._canonical(outer)
        put_json(phase / "report.json", outer)
        if fault == "duplicate_key":
            data = b'{"kind":"installed-probe-execution-v1",' + data[1:]
        data += b"\n"
        (phase / "raw/stdout.raw").write_bytes(data)
        (phase / "raw/stdout.log").write_bytes(redact_text(data.decode()).encode())
        receipt.update(stdout_size=len(data), stdout_sha256=node._sha(data))
    stage["receipt"] = receipt
    put_json(phase / "raw/receipt.json", receipt)
    before = snapshot_tree(phase)
    with pure_guard(monkeypatch):
        _assert_err(runtime._envelope, phase, stage, PROBE, phase_fixture.materials)
    assert snapshot_tree(phase) == before


@pytest.fixture
def copied_policy(tmp_path: Path) -> Iterator[Path]:
    bundle = _get_model_seed_bundle()
    path = tmp_path / "policy.py"
    shutil.copyfile(bundle.policy_seed, path)
    yield path
    assert POLICY_SOURCE.read_bytes() == bundle.policy_bytes, (
        "Mutation touched the original Policy module"
    )


def _target(tree: ast.Module) -> ast.FunctionDef:
    matches = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == SYMBOL]
    assert len(matches) == 1
    return matches[0]


def _comparison(function: ast.FunctionDef, template: ast.AST = COMPARISON) -> ast.Compare:
    expected = ast.dump(template, include_attributes=False)
    matches = [
        n
        for n in ast.walk(function)
        if isinstance(n, ast.Compare) and ast.dump(n, include_attributes=False) == expected
    ]
    assert len(matches) == 1
    return matches[0]


def _load_policy(path: Path) -> ModuleType:
    name = "aiflow._installed_mutation_policy_fixture"
    mod = ModuleType(name)
    mod.__file__ = str(path)
    with patch.dict(sys.modules, {name: mod}):
        exec(compile(path.read_bytes(), str(path), "exec"), mod.__dict__)
    return mod


def _without_check(identifier: str, *, node_v2: bool = False) -> dict:
    if node_v2:
        from test_node_v2_contract import node_documents

        docs = node_documents()
        lvl = docs["verification-levels.yaml"]["levels"][2]
    else:
        docs = v2_documents()
        lvl = next(
            item for item in docs["verification-levels.yaml"]["levels"] if item["id"] == "V2"
        )
    lvl["checks"] = [c for c in lvl["checks"] if c["id"] != identifier]
    return docs


def test_installed_001_changes_only_the_fixed_native_and_node_comparisons(
    copied_policy: Path,
) -> None:
    before = ast.parse(copied_policy.read_bytes())
    expected = deepcopy(before)
    for name, template in (("extras", COMPARISON), ("node_v2_extras", NODE_COMPARISON)):
        cmp_node = _comparison(_target(expected), template)
        cmp_node.ops = [ast.NotIn()]
        cmp_node.comparators = [
            ast.Tuple(
                elts=[
                    ast.Name(id=name, ctx=ast.Load()),
                    ast.Tuple(
                        elts=[ast.Constant(value=v) for v in EXTRAS if v != "targeted_mutation"],
                        ctx=ast.Load(),
                    ),
                ],
                ctx=ast.Load(),
            )
        ]
    runtime._mutate("MUT-V2-001", copied_policy)
    after_bytes = copied_policy.read_bytes()
    after = ast.parse(after_bytes)
    assert ast.dump(after, include_attributes=False) == ast.dump(expected, include_attributes=False)
    assert _outside_target_dump(after, SYMBOL) == _outside_target_dump(before, SYMBOL)
    for name in ("extras", "node_v2_extras"):
        assigns = [
            n
            for n in ast.walk(_target(after))
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)
        ]
        assert len(assigns) == 1 and ast.literal_eval(assigns[0].value) == EXTRAS
    compile(after_bytes, str(copied_policy), "exec")


@pytest.mark.parametrize(("node_v2", "ver"), [(False, "2.6.0"), (True, "3.2.0")])
def test_installed_001_controls(copied_policy: Path, node_v2: bool, ver: str) -> None:
    from test_node_v2_contract import node_documents

    full_docs = node_documents if node_v2 else v2_documents
    baseline = _load_policy(copied_policy)
    assert baseline._validate_cross_file(full_docs()) == ver
    _assert_err(
        baseline._validate_cross_file,
        _without_check("targeted_mutation", node_v2=node_v2),
        exc=PolicyError,
        code="POLICY_CHECK_REFERENCE_INVALID",
    )
    runtime._mutate("MUT-V2-001", copied_policy)
    mutant = _load_policy(copied_policy)
    assert mutant._validate_cross_file(full_docs()) == ver
    assert mutant._validate_cross_file(_without_check("targeted_mutation", node_v2=node_v2)) == ver
    for other in ("acceptance", "integration", "independent_verifier"):
        _assert_err(
            mutant._validate_cross_file,
            _without_check(other, node_v2=node_v2),
            exc=PolicyError,
            code="POLICY_CHECK_REFERENCE_INVALID",
        )


def test_installed_001_keeps_the_positive_policy_control(copied_policy: Path) -> None:
    test_installed_001_controls(copied_policy, False, "2.6.0")


def test_installed_001_has_the_same_positive_and_designated_negative_controls_for_node2(
    copied_policy: Path,
) -> None:
    test_installed_001_controls(copied_policy, True, "3.2.0")


@pytest.mark.parametrize("mutation_id", "MUT-V2-000 MUT-V2-006 unknown".split())
def test_installed_mutator_rejects_unknown_ids_without_writes(
    copied_policy: Path, mutation_id: str
) -> None:
    orig = copied_policy.read_bytes()
    _assert_err(runtime._mutate, mutation_id, copied_policy, exc=ContractError)
    assert copied_policy.read_bytes() == orig


def _tamper_ast_guard(
    copied_policy: Path, shape: str, template: ast.AST, extras_id: str | None = None
) -> None:
    tree = ast.parse(copied_policy.read_bytes())
    fn = _target(tree)
    cmp_node = _comparison(fn, template)
    if shape == "missing_comparison":
        cmp_node.ops = [ast.Eq()]
    elif shape == "duplicate_comparison":
        owner = next(
            n for n in ast.walk(fn) if isinstance(n, ast.If) and cmp_node in list(ast.walk(n.test))
        )
        owner.test = ast.BoolOp(op=ast.Or(), values=[owner.test, deepcopy(cmp_node)])
    elif shape == "missing_symbol":
        fn.name = "_different_policy_symbol"
    else:
        assert extras_id is not None
        ex = next(
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == extras_id for t in n.targets)
        )
        if shape == "duplicate_extras":
            fn.body.append(deepcopy(ex))
        elif shape == "missing_extras":
            ex.targets[0].id = "foreign_extras"  # type: ignore[attr-defined]
        else:
            ex.value = ast.Tuple(elts=[ast.Constant(value="unsupported")], ctx=ast.Load())
    copied_policy.write_text(ast.unparse(ast.fix_missing_locations(tree)) + "\n", encoding="utf8")


@pytest.mark.parametrize("shape", "missing_comparison duplicate_comparison missing_symbol".split())
def test_installed_001_rejects_unknown_or_ambiguous_ast_without_writes(
    copied_policy: Path, shape: str
) -> None:
    _tamper_ast_guard(copied_policy, shape, COMPARISON)
    orig = copied_policy.read_bytes()
    _assert_err(runtime._mutate, "MUT-V2-001", copied_policy, exc=ContractError)
    assert copied_policy.read_bytes() == orig


@pytest.mark.parametrize(
    "shape",
    (
        "missing_comparison duplicate_comparison missing_extras duplicate_extras changed_extras"
    ).split(),
)
def test_installed_001_rejects_unknown_node_guard_shapes_without_writes(
    copied_policy: Path, shape: str
) -> None:
    _tamper_ast_guard(copied_policy, shape, NODE_COMPARISON, "node_v2_extras")
    orig = copied_policy.read_bytes()
    _assert_err(
        runtime._mutate,
        "MUT-V2-001",
        copied_policy,
        exc=ContractError,
        code="INSTALLED_MUTATION_OPERATOR_INVALID",
    )
    assert copied_policy.read_bytes() == orig


@pytest.mark.parametrize("invalid", [b"def broken(", b"\xff"])
def test_installed_001_rejects_invalid_source_without_writes(
    copied_policy: Path, invalid: bytes
) -> None:
    copied_policy.write_bytes(invalid)
    _assert_err(runtime._mutate, "MUT-V2-001", copied_policy, exc=ContractError)
    assert copied_policy.read_bytes() == invalid


@pytest.mark.parametrize(
    ("mutation_id", "name", "source"),
    [
        ("MUT-V2-001", "unrelated.py", "policy.py"),
        ("MUT-V2-001", "policy.py", "evidence.py"),
        ("MUT-V2-002", "policy.py", "verifier_service.py"),
        ("MUT-V2-003", "policy.py", "approval.py"),
        ("MUT-V2-004", "policy.py", "gate.py"),
        ("MUT-V2-005", "policy.py", "evidence.py"),
    ],
)
def test_installed_mutator_rejects_wrong_file_targets(
    tmp_path: Path, mutation_id: str, name: str, source: str
) -> None:
    orig = (ROOT / "src/aiflow" / source).read_bytes()
    path = tmp_path / name
    path.write_bytes(orig)
    _assert_err(runtime._mutate, mutation_id, path, exc=ContractError)
    assert path.read_bytes() == orig


def node_archive_framing(run: LogicalRun) -> SimpleNamespace:
    """Schema/byte framing only: the primitive remains FIXTURE_NO_EXECUTION."""
    from test_node_v2_evidence import public_node_evidence

    from aiflow.evidence import prepare_v2_pre_evidence, validate_node_evidence

    inputs, directory = run.model.inputs, run.path.parent
    ev = public_node_evidence(run.model.root)
    impl = ev["review_refs"]["implementation"]
    keys = (
        "task_id repository_id branch base_commit subject_commit spec_sha256 policy_sha256 "
        "classification_input_sha256 verifier_actor verifier_context_sha256"
    ).split()
    for key in keys:
        ev[key] = getattr(inputs, key)
    ev["decision_unit_ids"] = list(inputs.decision_unit_ids)
    ev["reproduce_command"][6] = inputs.verifier_actor
    ev["reproduce_command"][-1] = directory.name
    for chk in ev["checks"]:
        for exc in chk["executions"]:
            for stream in ("stdout", "stderr"):
                for role in ("raw_ref", "log_ref"):
                    exc[stream][role] = exc[stream][role].replace(
                        "IMUT-0123456789abcdef", directory.name
                    )
    proj = {
        "reference": asdict(run.reference),
        "inputs_sha256": inputs.sha256,
        "results": [[p, "killed"] for p in runtime.PROBE_IDS],
    }
    ev["installed_mutation"] = proj
    (directory / "node").mkdir()
    orig = {
        "kind": "aiflow-node-run-3.2",
        "installed_mutation": deepcopy(proj),
        "unit_fixture_no_execution": True,
    }
    put_json(directory / "node/run.json", orig)
    ev["node_binding"]["subject_tree"] = inputs.subject_tree
    ev["node_binding"]["product_tests"]["report"]["ref"] = f"logs/{directory.name}/node/vitest.json"
    raw_orig = node._canonical(orig)
    ev["node_binding"]["run"] = {
        "ref": f"logs/{directory.name}/node/run.json",
        "size": len(raw_orig),
        "sha256": node._sha(raw_orig),
    }
    ev["node_binding_sha256"] = node._sha(node._canonical(ev["node_binding"]))
    ev = prepare_v2_pre_evidence(ev)
    validate_node_evidence(ev)
    archive = directory / "evidence.json"
    current = resolve_task_path(run.model.root, TASK, "evidence.json")
    put_json(archive, ev)
    put_json(current, ev)
    assert node._json(run.path)["failure"] == "FIXTURE_NO_EXECUTION"
    return SimpleNamespace(
        run=run, evidence=ev, original=orig, archive=archive, current=current, implementation=impl
    )


def write_archive_framing(case: SimpleNamespace) -> None:
    from aiflow.evidence import validate_node_evidence, verification_snapshot_sha256

    ev = case.evidence
    ev["node_binding_sha256"] = node._sha(node._canonical(ev["node_binding"]))
    ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
    validate_node_evidence(ev)
    put_json(case.archive, ev)
    put_json(case.current, ev)


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("final_role", "pre archive has the wrong role"),
        ("noncanonical", "pre archive has the wrong role"),
        ("foreign_actor", "foreign task binding"),
        ("foreign_branch", "foreign task binding"),
        ("foreign_units", "foreign decision units"),
        ("mutation_reference", "foreign mutation original"),
        ("mutation_inputs", "foreign mutation original"),
        ("mutation_results", "foreign mutation original"),
        ("node_size", "foreign Node run"),
        ("subject_tree", "foreign Node run"),
        ("node_kind", "does not bind this exact mutation original"),
        ("node_projection", "does not bind this exact mutation original"),
        ("current_snapshot", "differs from the current stable snapshot"),
    ],
)
def test_node_archive_rejects_corrupt_framing_with_real_schema_and_byte_guards(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, fault: str, message: str
) -> None:
    from aiflow.evidence import verification_snapshot_sha256

    case = node_archive_framing(logical_run)
    ev = case.evidence
    if fault == "final_role":
        ev["phase"] = "final"
        ev["review_refs"]["implementation"] = case.implementation
    elif fault == "foreign_actor":
        ev["verifier_actor"] = "foreign-verifier"
        ev["reproduce_command"][6] = "foreign-verifier"
    elif fault == "foreign_branch":
        ev["branch"] = "foreign-branch"
    elif fault == "foreign_units":
        ev["decision_unit_ids"] = ["DU-999"]
    elif fault == "mutation_reference":
        ev["installed_mutation"]["reference"]["size"] += 1
    elif fault == "mutation_inputs":
        ev["installed_mutation"]["inputs_sha256"] = "a" * 64
    elif fault == "mutation_results":
        ev["installed_mutation"]["results"][0][1] = "survived"
        for chk in ev["checks"]:
            if chk["check_id"] in {"targeted_mutation", "independent_verifier"}:
                chk["status"] = "failed"
        ev["conclusion"] = "failed"
    elif fault == "node_size":
        ev["node_binding"]["run"]["size"] += 1
    elif fault == "subject_tree":
        ev["node_binding"]["subject_tree"] = "a" * 40
    elif fault in {"node_kind", "node_projection"}:
        if fault == "node_kind":
            case.original["kind"] = "foreign-node-role"
        else:
            case.original["installed_mutation"]["inputs_sha256"] = "a" * 64
        raw = node._canonical(case.original)
        (logical_run.path.parent / "node/run.json").write_bytes(raw)
        ev["node_binding"]["run"].update(size=len(raw), sha256=node._sha(raw))
    write_archive_framing(case)
    if fault == "noncanonical":
        case.archive.write_bytes(case.archive.read_bytes() + b"\n")
    elif fault == "current_snapshot":
        cur = deepcopy(ev)
        cur["node_binding"]["materials_sha256"] = "a" * 64
        cur["node_binding_sha256"] = node._sha(node._canonical(cur["node_binding"]))
        cur["verification_snapshot_sha256"] = verification_snapshot_sha256(cur)
        put_json(case.current, cur)
    before = snapshot_tree(logical_run.model.root)
    with pure_guard(monkeypatch):
        _assert_err(
            runtime._validate_node_pre_archive,
            logical_run.model.root,
            logical_run.reference,
            logical_run.model.inputs,
            logical_run.path.parent,
            match=message,
        )
    assert snapshot_tree(logical_run.model.root) == before
    assert node._json(logical_run.path)["failure"] == "FIXTURE_NO_EXECUTION"


def _downgrade_classification_v1(root: Path) -> None:
    from aiflow.contracts import require_valid_contract

    path = resolve_task_path(root, TASK, "classification.json")
    cls = node._json(path)
    cls["schema_version"], cls["effective_verification_level"] = "1.0", "V1"
    for item in cls["classifications"]:
        item["verification_level"] = "V1"
    require_valid_contract("classification", cls)
    put_json(path, cls)


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("decision_units", "decision units are invalid"),
        ("foreign_task", "belongs to a different task"),
        ("lower_level", "Only Node V2 may own additional installed run roles"),
        ("archive_without_node", "archive has no owned Node role"),
        ("node_file", "directory"),
        ("unknown_child", "missing or undeclared outputs"),
        ("extra_phase", "missing or undeclared phases"),
    ],
)
def test_node_installed_run_children_reject_invalid_inputs_or_owned_roles(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, fault: str, message: str
) -> None:
    root, run, ref = logical_run.model.root, logical_run.path.parent, logical_run.reference
    if fault in {"decision_units", "foreign_task"}:
        doc = node._json(logical_run.path)
        doc["inputs"]["decision_unit_ids" if fault == "decision_units" else "task_id"] = (
            "DU-001" if fault == "decision_units" else "TASK-0002"
        )
        ref = rewrite_run(logical_run.path, doc, logical_run.model.inputs)
        comp = node._json(run / "completion.json")
        comp["inputs_sha256"] = node._sha(node._canonical(doc["inputs"]))
        put_json(run / "completion.json", comp)
    elif fault == "lower_level":
        (run / "node").mkdir()
        _downgrade_classification_v1(root)
    elif fault == "archive_without_node":
        put_json(run / "evidence.json", {})
    elif fault == "node_file":
        (run / "node").write_bytes(b"not a directory")
    elif fault == "unknown_child":
        (run / "unowned").mkdir()
    else:
        (run / "0/extra").mkdir()
    before = snapshot_tree(root)
    with pure_guard(monkeypatch):
        _assert_err(runtime._validate_run_children, root, ref, match=message)
    assert snapshot_tree(root) == before
    if fault in {"decision_units", "foreign_task"}:
        _assert_err(collect, logical_run, ref)
        assert snapshot_tree(root) == before


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
def test_owned_empty_node_role_does_not_turn_a_failed_primitive_into_execution(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = logical_run.model.root
    (logical_run.path.parent / "node").mkdir()
    cur, before, reached, parse = (
        collect(logical_run),
        snapshot_tree(root),
        [],
        runtime._pair_originals,
    )
    monkeypatch.setattr(
        runtime, "_pair_originals", lambda *a, **kw: (reached.append(True), parse(*a, **kw))[1]
    )
    with pure_guard(monkeypatch):
        facts = runtime.replay_installed_mutations(root, logical_run.reference, current=cur)
    assert reached and not facts.passed and not facts.all_killed and facts.reason_codes
    assert facts.results == () and snapshot_tree(root) == before


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
@pytest.mark.parametrize("fault", ["pre_phase", "classification"])
def test_node_pending_code_exception_rejects_wrong_phase_or_verification_strength(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    stage_node_v2_code_marker(logical_run, "pending")
    root = logical_run.model.root
    if fault == "pre_phase":
        path = resolve_task_path(root, TASK, "evidence.json")
        ev = node._json(path)
        ev["phase"] = "pre_implementation_review"
        put_json(path, ev)
        before = snapshot_tree(root)
        _assert_err(collect, logical_run, match="Only current Node V2 final code approval")
    else:
        _downgrade_classification_v1(root)
        before = snapshot_tree(root)
        with pure_guard(monkeypatch):
            _assert_err(
                runtime._require_pending_approval,
                root,
                TASK,
                executing=False,
                node_v2=True,
                match="Only a Node V2 task",
            )
        _assert_err(collect, logical_run)
    assert snapshot_tree(root) == before


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
@pytest.mark.parametrize("fault", ["approval_inventory", "event_prefix"])
def test_node_pending_current_rejects_a_different_valid_snapshot_without_recovery(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    stage_node_v2_code_marker(logical_run, "ledger_written")
    cur = collect(logical_run)
    snap = node._json_bytes(cur.root_snapshot)
    if fault == "approval_inventory":
        snap["governance"]["approvals"][-1]["reason"] = "different valid approval text"
    else:
        snap["events"].pop()
    corrupted = replace(cur, root_snapshot=node._canonical(snap))
    messages, orig_err = [], runtime._error
    monkeypatch.setattr(
        runtime,
        "_error",
        lambda *a, **kw: (err := orig_err(*a, **kw), messages.append(err.message), err)[-1],
    )
    before = snapshot_tree(logical_run.model.root)
    with pure_guard(monkeypatch):
        facts = runtime.replay_installed_mutations(
            logical_run.model.root, logical_run.reference, current=corrupted
        )
    assert not facts.current and not facts.passed and facts.results == ()
    assert "Current pending approval inventory is not the exact validated live state" in messages
    assert snapshot_tree(logical_run.model.root) == before


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
def test_node_archive_dispatcher_validates_the_actual_current_snapshot(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiflow.evidence import verification_snapshot_sha256

    case = node_archive_framing(logical_run)
    cur = deepcopy(case.evidence)
    cur["generated_at"] = "2026-09-01T00:00:00Z"
    cur["verification_snapshot_sha256"] = verification_snapshot_sha256(cur)
    put_json(case.current, cur)
    before = snapshot_tree(logical_run.model.root)
    with pure_guard(monkeypatch):
        _assert_err(
            runtime._validate_run_children,
            logical_run.model.root,
            logical_run.reference,
            match="current stable snapshot",
        )
    assert snapshot_tree(logical_run.model.root) == before
    assert node._json(logical_run.path)["failure"] == "FIXTURE_NO_EXECUTION"
