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
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from initialization_helpers import fixture_git, snapshot_tree
from test_node_v2_contract import node_documents

from aiflow import installed_mutations as runtime
from aiflow import node_execution as node
from aiflow import process_runner as processes
from aiflow.approval import approve_task
from aiflow.classification_service import classify_task
from aiflow.errors import AiflowError, ContractError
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
OS_PROCESS_APIS = tuple(
    "system popen execv execve spawnv spawnve spawnvp spawnvpe posix_spawn startfile".split()
)
POLICY_SOURCE, SYMBOL = ROOT / "src/aiflow/policy.py", "_validate_cross_file"
EXTRAS = ("acceptance", "integration", "targeted_mutation", "independent_verifier")
COMPARISON = ast.parse(
    "tuple(check['id'] for check in v2_checks[len(v1_checks):]) != extras", mode="eval"
).body
NODE_COMPARISON = ast.parse(
    "tuple(check['id'] for check in node_v2_checks[len(NODE_V1_CHECKS):]) != node_v2_extras",
    mode="eval",
).body
_GUARDED_MODULES: set[int] = set()
_SEED_BUNDLE_CACHE: list[Any] = []
_ALL_REQ = {f"{k}_required": True for k in EXTRAS}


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
    with pytest.raises(exc) as info:
        fn(*args, **kwargs)
    if code is not None:
        assert getattr(info.value, "code", None) == code
    if match is not None:
        assert match in str(info.value)


def _node_documents() -> dict[str, Any]:
    return deepcopy(node_documents())


def _forbid_os_and_procs(
    mp: pytest.MonkeyPatch, reject: Callable[..., Any], *, writes: bool = True
) -> None:
    targets: list[tuple[Any, tuple[str, ...]]] = [
        (processes, ("run_node_process", "run_execution")),
        (node, ("run_node_process", "_process")),
        (os, OS_PROCESS_APIS),
    ]
    if writes:
        os_w = (
            "mkdir makedirs remove unlink rmdir rename replace "
            "write ftruncate truncate chmod utime".split()
        )
        p_w = "write_bytes write_text mkdir unlink rmdir rename replace touch chmod".split()
        targets += [
            (subprocess, ("Popen", "run", "call", "check_call", "check_output")),
            (os, tuple(os_w)),
            (Path, tuple(p_w)),
        ]
    for mod, attrs in targets:
        for attr in attrs:
            if hasattr(mod, attr):
                mp.setattr(mod, attr, reject)
    if not writes:
        return
    orig_os, orig_io = os.open, io.open
    wbits = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    mp.setattr(
        os, "open", lambda p, f, *a, **k: reject(p, f) if f & wbits else orig_os(p, f, *a, **k)
    )

    def ro(p: Any, m: str = "r", *a: Any, **k: Any) -> Any:
        return reject(p, m) if any(c in m for c in "wax+") else orig_io(p, m, *a, **k)

    mp.setattr(io, "open", ro)
    mp.setattr(builtins, "open", ro)


@contextmanager
def pure_guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    attempts: list[Any] = []

    def forbid(*a: Any, **kw: Any) -> Any:
        attempts.append((a, kw))
        raise AssertionError("pure check touched a process or write API")

    with monkeypatch.context() as mp:
        _forbid_os_and_procs(mp, forbid, writes=True)
        yield attempts
    assert not attempts


@dataclass(frozen=True)
class Model:
    root: Path
    inputs: runtime.InstalledMutationInputs
    context: dict[str, Any]
    materials: dict[str, Any]
    recorder: Callable[..., Any]
    process_writer: Callable[..., Any]
    material_collector: Callable[..., Any]


def _build_engine_seed(seed_root: Path) -> tuple[Path, Path, dict[str, Any], bytes]:
    prefix, base = seed_root / "e", seed_root / "b"
    site = prefix / "Lib/site-packages/aiflow"
    site.mkdir(parents=True)
    mods = (
        "__init__ policy verifier_service approval gate evidence errors "
        "installed_probe installed_mutations"
    )
    for name in mods.split():
        shutil.copyfile(ROOT / "src/aiflow" / f"{name}.py", site / f"{name}.py")
    (prefix / "Scripts").mkdir()
    base.mkdir()
    for p in (prefix / "Scripts/python.exe", base / "python.exe", base / "python311.dll"):
        p.write_bytes(b"public fixture, not an executable\n")
    mat = {
        "kind": runtime.ACTION_TYPE,
        "version": 1,
        "engine": {"installed": {}, "closure": node._inventory(prefix)},
        "interpreter": {
            "executable": runtime._file(prefix / "Scripts/python.exe"),
            "base_executable": runtime._file(base / "python.exe"),
            "runtime": runtime._file(base / "python311.dll"),
            "prefix": str(prefix),
            "site": str(site.parent),
            "base_prefix": str(base),
            "implementation": "cpython",
            "version": [3, 11, 0],
            "cache_tag": "cpython-311",
        },
        "host_tools": {},
        "probes": runtime._probe_contract(),
        "operators": {},
    }
    return prefix, base, mat, node._canonical(mat)


def _write_action_file(
    root: Path, inputs: runtime.InstalledMutationInputs, *, approved: bool, suffix: str
) -> Path:
    action = {
        "action_type": runtime.ACTION_TYPE,
        "target": TASK,
        "parameter_summary": runtime._summary(inputs),
        "decision_unit_id": "DU-001",
        "classification_input_sha256": inputs.classification_input_sha256,
        "subject_commit": inputs.subject_commit,
        "conditions": ["Synthetic fixture only", suffix],
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "single_use": True,
    }
    path = resolve_task_path(root, TASK, f"action-installed-engine-mutation-{suffix}.json")
    put_json(path, action)
    if approved:
        approve_task(
            root,
            TASK,
            approval_type="action",
            actor="project-owner",
            reason="Logical fixture",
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

        for name, doc in _node_documents().items():
            (root / ".ai/policy" / name).write_text(yaml.safe_dump(doc, sort_keys=False), "utf8")
    (root / ".ai/repository-id").write_text(str(uuid4()) + "\n", "utf8")
    (root / "fixture.py").write_text("value = 1\n", "utf8")
    (root / ".gitignore").write_text(".ai/tasks/*/logs/\n__pycache__/\n", "utf8")
    for args in (
        ("init", "-b", "fixture"),
        ("config", "user.name", "Public Fixture"),
        ("config", "user.email", "fixture@example.invalid"),
        ("add", "."),
        ("commit", "-m", "public synthetic fixture"),
    ):
        fixture_git(root, *args)
    assert (
        start_task(
            root, objective="Closed", allowed_scope=["fixture.py"], forbidden_actions=["push"]
        ).task_id
        == TASK
    )
    facts = json.loads(
        '{"impact_categories":[],"controlled_actions":[],"permission_requirements":["action_approval"],'
        '"reversibility":"reversible","business_direction_count":1,"scope":{"clear":true},'
        '"impact":{"level":"medium"},"protections":{"verified_backup":false,"dry_run":false},'
        '"verification":{"automatic":true,"tools_missing":false},"change_characteristics":'
        '{"mechanical":false,"behavior_changed":true,"code_modified":true,'
        '"interaction_scope":"cross_module","regression_risk":true,"error_detectability":"high"}}'
    ) | {"verification_requirements": _ALL_REQ}
    fp = seed_base / "facts.json"
    put_json(fp, facts)
    record_risk_facts(
        root, TASK, decision_unit_id="DU-001", input_path=fp, actor="fixture-classifier"
    )
    body = "\n\n".join(f"## {h}\n\nRun bounded fixture checks." for h in REQUIRED_SECTIONS.values())
    resolve_task_path(root, TASK, "spec.md").write_text(f"# Public fixture\n\n{body}\n", "utf8")
    freeze_task(root, TASK, actor="fixture-specifier")
    cls = classify_task(root, TASK, actor="fixture-classifier")
    assert cls["effective_route"] == "REVIEW" and cls["effective_verification_level"] == "V2"
    ctx = build_review_context(root, TASK, "design")
    rev = {
        "schema_version": "1.0",
        "review_id": "REV-0001",
        "review_stage": "design",
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "context_sha256": ctx["context_sha256"],
        "outcome": "APPROVE",
        "summary": "Fixture",
        "findings": [],
    }
    record_review(root, TASK, actor="fixture-design-reviewer", input_path=rev)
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


def _build_seed_variant(seed_root: Path, variant: str, mat_bytes: bytes) -> SimpleNamespace:
    vdir = seed_root / f"v-{variant}"
    root, vctx = _create_task_seed_repo(vdir, variant)
    lr_root = vdir / "task-logical-run"
    shutil.copytree(root, lr_root, copy_function=shutil.copyfile)
    _git_refresh(root)
    _git_refresh(lr_root)
    with (
        patch.object(runtime, "_materials", return_value=mat_bytes),
        patch.object(node, "_windows_root", return_value=seed_root / "public-windows-role"),
    ):
        inputs = runtime.prepare_installed_mutations(root, TASK, verifier_actor=ACTOR)
        _write_action_file(lr_root, inputs, approved=True, suffix="fixture")
        run = resolve_task_path(lr_root, TASK, "logs") / ("IMUT-" + "0" * 16)
        use = runtime._consume_action(lr_root, inputs, run.relative_to(lr_root).as_posix())
        run.mkdir()
        put_json(run / "context.json", vctx)
        for index in range(5):
            (run / str(index) / "b").mkdir(parents=True)
            (run / str(index) / "m").mkdir()
        snap = node._root_snapshot(lr_root, TASK, run)
    return SimpleNamespace(
        task_root=root,
        logical_run_task_root=lr_root,
        verifier_context=vctx,
        inputs=inputs,
        action_use=use,
        root_snapshot=snap,
    )


def _verify_seed_bundle_immutability(bundle: SimpleNamespace) -> None:
    assert seed_tree_sha256(bundle.seed_root) == bundle.baseline_digest
    assert hashlib.sha256(POLICY_SOURCE.read_bytes()).hexdigest() == bundle.policy_sha256


def _get_model_seed_bundle(request: pytest.FixtureRequest | None = None) -> SimpleNamespace:
    if not _SEED_BUNDLE_CACHE:
        seed_dir = tempfile.TemporaryDirectory(prefix="mt-", ignore_cleanup_errors=True)
        atexit.register(seed_dir.cleanup)
        seed_root = Path(seed_dir.name)
        prefix, base, mat, mat_bytes = _build_engine_seed(seed_root)
        policy_bytes, policy_seed = POLICY_SOURCE.read_bytes(), seed_root / "policy.py"
        shutil.copyfile(POLICY_SOURCE, policy_seed)
        variants = {v: _build_seed_variant(seed_root, v, mat_bytes) for v in ("default", "node-v2")}
        _SEED_BUNDLE_CACHE.append(
            SimpleNamespace(
                seed_root=seed_root,
                engine_prefix=prefix,
                base_prefix=base,
                material=mat,
                material_bytes=mat_bytes,
                policy_seed=policy_seed,
                policy_bytes=policy_bytes,
                policy_sha256=hashlib.sha256(policy_bytes).hexdigest(),
                variants=variants,
                baseline_digest=seed_tree_sha256(seed_root),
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
            exe = Path(argv[0]).name.casefold() if isinstance(argv, (tuple, list)) and argv else ""
            if exe not in {"git", "git.exe"}:
                no_exec(argv)
            super().__init__(argv, *args, **kwargs)

    _forbid_os_and_procs(monkeypatch, no_exec, writes=False)
    monkeypatch.setattr(subprocess, "Popen", GitOnlyPopen)
    monkeypatch.setattr(runtime, "record_installed_mutations", no_exec)
    return attempts


@pytest.fixture
def model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[Model]:
    bundle = _get_model_seed_bundle(request)
    orig = (runtime.record_installed_mutations, node._process, runtime._materials)
    attempts = _install_no_execution_guards(monkeypatch)
    seed = bundle.variants["node-v2" if getattr(request, "param", None) == "node-v2" else "default"]
    src = seed.logical_run_task_root if "logical_run" in request.fixturenames else seed.task_root
    root = Path(shutil.copytree(src, tmp_path / "task", copy_function=shutil.copyfile))
    _git_refresh(root)
    monkeypatch.setattr(runtime, "_materials", lambda: bundle.material_bytes)
    monkeypatch.setattr(node, "_windows_root", lambda: tmp_path / "public-windows-role")
    yield Model(
        root, seed.inputs, deepcopy(seed.verifier_context), deepcopy(bundle.material), *orig
    )
    assert not attempts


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


@pytest.mark.parametrize("change", "unapproved drift duplicate reuse".split())
def test_authority_rejects_drift_duplicate_and_reuse(model: Model, change: str) -> None:
    if change == "unapproved":
        before = snapshot_tree(model.root)
        assert (
            runtime.prepare_installed_mutations(model.root, TASK, verifier_actor=ACTOR).sha256
            == model.inputs.sha256
            and snapshot_tree(model.root) == before
            and not list(resolve_task_path(model.root, TASK, "logs").glob("installed-action-*"))
        )
        for make in (lambda: None, lambda: action_file(model, approved=False)):
            make()
            _assert_err(
                runtime._select_action, model.root, model.inputs, code="ACTION_APPROVAL_REQUIRED"
            )
        _assert_err(
            model.recorder, model.root, TASK, verifier_actor=ACTOR, expected_inputs_sha256="0" * 64
        )
        return
    if change == "duplicate":
        action_file(model, suffix="first")
        action_file(model, suffix="second")
        _assert_err(
            runtime._select_action, model.root, model.inputs, code="ACTION_APPROVAL_AMBIGUOUS"
        )
        return
    if change == "reuse":
        action_file(model)
        ref = f".ai/tasks/{TASK}/logs/IMUT-{'0' * 16}"
        use = runtime._consume_action(model.root, model.inputs, ref)
        runtime._action_originals(model.root, model.inputs, use, model.root / ref)
        _assert_err(
            runtime._consume_action, model.root, model.inputs, ref, code="ACTION_APPROVAL_USED"
        )
        return
    for actor in ("fixture-implementer", ACTOR):
        if actor == ACTOR:
            (model.root / "fixture.py").write_text("value = 2\n", encoding="utf8")
        before = snapshot_tree(model.root)
        _assert_err(runtime.prepare_installed_mutations, model.root, TASK, verifier_actor=actor)
        assert snapshot_tree(model.root) == before
    _transition_verifying(model.root)
    before = snapshot_tree(model.root)
    _assert_err(runtime.prepare_installed_mutations, model.root, TASK, verifier_actor=ACTOR)
    assert snapshot_tree(model.root) == before


class Interrupted(BaseException):
    """Simulate loss of the transaction owner, without claiming process success."""


@pytest.mark.parametrize("point", ["event", "claim"])
def test_interrupted_and_concurrent_reservations_are_single_use(
    model: Model, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    action_file(model)
    actual_write = node._write_new
    mp_fn = (
        (runtime, "record_task_event", lambda *_a, **_kw: (_ for _ in ()).throw(Interrupted()))
        if point == "event"
        else (
            node,
            "_write_new",
            lambda p, d: (
                (_ for _ in ()).throw(Interrupted())
                if p.name.startswith("installed-action-launch-")
                else actual_write(p, d)
            ),
        )
    )
    with monkeypatch.context() as mp:
        mp.setattr(*mp_fn)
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


@pytest.mark.parametrize("mode", "interrupted root_changed".split())
def test_recorder_failure_retains_spent_action_without_any_probe_execution(
    model: Model, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    action_file(model)
    calls: list[Any] = []

    def rejected_job(argv: tuple[str, ...], **kw: Any) -> processes.NodeProcessResult:
        calls.append((argv, kw))
        assert argv[1:4] == ("-I", "-S", "-B") and kw["timeout_seconds"] == 60
        if mode == "interrupted":
            raise Interrupted()
        if mode == "root_changed":
            (model.root / "fixture.py").write_text("value = 9\n", encoding="utf8")
        return processes.NodeProcessResult(None, False, b"", b"", False, False, "not_started", True)

    monkeypatch.setattr(node, "_process", model.process_writer)
    monkeypatch.setattr(node, "run_node_process", rejected_job)
    kwargs = {"verifier_actor": ACTOR, "expected_inputs_sha256": model.inputs.sha256}
    if mode == "interrupted":
        _assert_err(model.recorder, model.root, TASK, exc=Interrupted, **kwargs)
    else:
        ref = model.recorder(model.root, TASK, **kwargs)
        doc = node._json(model.root / ref.ref)
        comp = node._json(model.root / ref.ref.removesuffix("run.json") / "completion.json")
        assert doc["failure"] == "INSTALLED_MUTATION_ROOT_CHANGED" and comp["reference"] == asdict(
            ref
        )
    assert (
        len(calls) == 1
        and read_task_yaml(model.root, TASK, "task.yaml")["current_state"] == "IMPLEMENTING"
    )
    _assert_err(model.recorder, model.root, TASK, **kwargs)


@pytest.mark.parametrize("probe_id", runtime.PROBE_IDS)
def test_stage_copies_and_fixed_overlay_stop_at_process_boundary(
    model: Model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe_id: str
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(
        node,
        "_process",
        lambda *a, **kw: (calls.append(1), (_ for _ in ()).throw(Interrupted()))[1],
    )
    limits = [node.MAX_ENTRIES, node.MAX_TOTAL_BYTES]
    pair: dict[str, Any] = {"id": probe_id, "overlay": None, "baseline": None, "mutant": None}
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
    rel = "Lib/site-packages/aiflow/" + runtime._TARGETS[probe_id][0]
    before, changed = (
        (tmp_path / "baseline/i" / rel).read_bytes(),
        (tmp_path / "mutant/i" / rel).read_bytes(),
    )
    assert (
        changed == runtime._transformed(probe_id, before) and changed != before and len(calls) == 2
    )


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
        if path != run:
            ident = node._metadata_identity(path)
            rows.append({"path": str(path), "identity": ident})
            if stat.S_ISDIR(ident["mode"]):
                with os.scandir(path) as children:
                    pending.extend(Path(c.path) for c in children)
    rows.sort(key=lambda row: row["path"].encode("utf-8"))
    events, seed_git = deepcopy(seed_snapshot["events"]), Path(seed_snapshot["git_audit"]["git"])
    events[-1] = last_event
    return {
        **deepcopy(seed_snapshot),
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
        "events": events,
        "metadata": rows,
        "git_audit": {
            **seed_snapshot["git_audit"],
            "git": str(git_dir),
            "common": str(git_dir),
            "logs": {
                str(git_dir / Path(p).relative_to(seed_git)): deepcopy(info)
                for p, info in seed_snapshot["git_audit"]["logs"].items()
            },
        },
    }


def _make_logical_run(
    model: Model, use: dict[str, Any], run: Path, snap: dict[str, Any]
) -> LogicalRun:
    doc = {
        "kind": "installed-mutation-run-v1",
        "version": 1,
        "inputs": runtime._input_document(model.inputs),
        "action": use,
        "before": snap,
        "after": snap,
        "pairs": [
            {"id": p, "overlay": None, "baseline": None, "mutant": None} for p in runtime.PROBE_IDS
        ],
        "failure": "FIXTURE_NO_EXECUTION",
    }
    return LogicalRun(model, run / "run.json", rewrite_run(run / "run.json", doc, model.inputs))


@pytest.fixture
def logical_run(model: Model) -> LogicalRun:
    """A closed failure record with no probe reports and no claimed Job execution."""
    seed = next(v for v in _get_model_seed_bundle().variants.values() if v.inputs == model.inputs)
    logs, digest = resolve_task_path(model.root, TASK, "logs"), seed.action_use["digest"]
    run, rec_path, clm_path = (
        logs / ("IMUT-" + "0" * 16),
        logs / f"installed-action-use-{digest}.json",
        logs / f"installed-action-launch-{digest}.json",
    )
    rec_file, claim = runtime._file(rec_path), node._json(clm_path)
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
    return _make_logical_run(
        model, use, run, _rebind_root_snapshot(seed.root_snapshot, model.root, run, last_ev)
    )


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
    put_json(
        path.parent / "completion.json",
        {
            "kind": "installed-mutation-completion-v1",
            "version": 1,
            "inputs_sha256": inputs.sha256,
            "reference": asdict(ref),
            "failure": document["failure"],
        },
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


def stage_node_v2_code_marker(run: LogicalRun, phase: str) -> dict:
    """Real ledger/files, synthetic public evidence; never authorize an execution."""
    from test_node_v2_evidence import public_node_evidence

    from aiflow.contracts import require_valid_contract
    from aiflow.evidence import verification_snapshot_sha256
    from aiflow.policy import load_policy_bundle
    from aiflow.review_service import _context_digest
    from aiflow.state import TRANSITIONS, create_transition_event
    from aiflow.task_service import _persist_event_and_task, read_task_record_strict

    root, directory = run.model.root, resolve_task_path(run.model.root, TASK)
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
    cls, pol_sha, ev = (
        node._json(directory / "classification.json"),
        load_policy_bundle(root).sha256,
        public_node_evidence(root),
    )
    common = {k: rec.task[k] for k in ("repository_id", "branch", "base_commit", "subject_commit")}
    design = node._json(directory / "reviews/REV-0001-r0001.json")
    cls_sha, spec_sha = cls["classification_input_sha256"], rec.task["frozen_spec_sha256"]
    ev.update(
        **common,
        spec_sha256=spec_sha,
        classification_input_sha256=cls_sha,
        verifier_actor=ACTOR,
        verifier_context_sha256=run.model.inputs.verifier_context_sha256,
    )
    ev["reproduce_command"][6] = ACTOR
    ev["review_refs"]["design"] = {k: design[k] for k in ("review_id", "context_sha256")}
    ev["verification_snapshot_sha256"] = verification_snapshot_sha256(ev)
    ctx = {
        "schema_version": "2.0",
        "task_id": TASK,
        "review_stage": "implementation",
        "decision_unit_ids": ["DU-001"],
        **common,
        "spec_sha256": spec_sha,
        "policy_sha256": pol_sha,
        "classification_input_sha256": cls_sha,
        "verification_snapshot_sha256": ev["verification_snapshot_sha256"],
        "content": {},
    }
    ctx["context_sha256"] = _context_digest(ctx)
    instant = datetime.now(timezone.utc).isoformat()
    rev = {
        "schema_version": "1.0",
        "review_id": "REV-0002",
        "revision": 1,
        "task_id": TASK,
        "review_stage": "implementation",
        "reviewer": "fixture-code-reviewer",
        "recorded_at": instant,
        "context_sha256": ctx["context_sha256"],
        "outcome": "APPROVE",
        "summary": "Fixture",
        "findings": [],
    }
    for kind, doc in (("review-context", ctx), ("review-record", rev)):
        require_valid_contract(kind, doc)
    put_json(directory / f"review-contexts/{ctx['context_sha256']}.json", ctx)
    put_json(directory / "reviews/REV-0002-r0001.json", rev)
    rev_ref = {k: rev[k] for k in ("review_id", "revision", "review_stage", "context_sha256")}
    record_task_event(
        root, TASK, event_type="review_recorded", actor=rev["reviewer"], payload=rev_ref
    )
    ev["review_refs"]["implementation"] = {k: rev[k] for k in ("review_id", "context_sha256")}
    require_valid_contract("evidence", ev)
    put_json(directory / "evidence.json", ev)
    approvals, rec = node._json(directory / "approvals.json"), read_task_record_strict(root, TASK)
    cand = {
        **approvals[0],
        "approval_type": "code",
        "approved_at": instant,
        "reason": "Fixture",
        "evidence_sha256": node._sha(node._canonical(ev)),
    }
    event = create_transition_event(
        rec.task,
        target_state="APPROVED_FOR_MERGE",
        event_type="code_approved",
        actor="project-owner",
        sequence=len(rec.events) + 1,
        occurred_at=instant,
        payload={"approval_type": "code", "approvals": [cand], "structured_review": rev_ref},
        satisfied_preconditions={"code_approval_valid"},
    )
    marker = {
        "schema_version": "1.0",
        "task_id": TASK,
        "event": event,
        "task": {**rec.task, "current_state": "APPROVED_FOR_MERGE", "updated_at": instant},
        "approvals": [*approvals, cand],
    }
    put_json(directory / "approval_pending.json", marker)
    if phase in {"ledger_written", "event_applied"}:
        put_json(directory / "approvals.json", marker["approvals"])
    if phase == "event_applied":
        _persist_event_and_task(directory, marker["task"], event)
    return marker


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
@pytest.mark.parametrize("phase", "pending event_applied pre_phase classification".split())
def test_node_v2_pending_code_approval_phases_and_rejections(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    root = logical_run.model.root
    if phase in {"pending", "event_applied"}:
        stage_node_v2_code_marker(logical_run, phase)
        before, cur = snapshot_tree(root), collect(logical_run)
        parser_sentinel(monkeypatch)
        with pure_guard(monkeypatch), pytest.raises(ParserReached):
            runtime.replay_installed_mutations(root, logical_run.reference, current=cur)
        assert snapshot_tree(root) == before
        return
    stage_node_v2_code_marker(logical_run, "pending")
    if phase == "pre_phase":
        path = resolve_task_path(root, TASK, "evidence.json")
        put_json(path, {**node._json(path), "phase": "pre_implementation_review"})
        _assert_err(collect, logical_run, match="Only current Node V2 final code approval")
    else:
        _downgrade_classification_v1(root)
        with pure_guard(monkeypatch):
            _assert_err(
                runtime._require_pending_approval,
                root,
                TASK,
                executing=False,
                node_v2=True,
                match="Only a Node V2 task",
            )


@pytest.mark.parametrize("fault", "prefix digest missing_files allowance post_bytes".split())
def test_pure_reader_and_current_authority_contracts(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    root = logical_run.model.root
    if fault == "prefix":
        before, cur = snapshot_tree(root), collect(logical_run)
        assert (
            type(cur) is runtime.InstalledMutationCurrent
            and cur.inputs.sha256 == logical_run.model.inputs.sha256
        )
        parser_sentinel(monkeypatch)
        with pure_guard(monkeypatch), pytest.raises(ParserReached):
            runtime.replay_installed_mutations(root, logical_run.reference, current=cur)
        assert snapshot_tree(root) == before
        return
    cur, ref = collect(logical_run), logical_run.reference
    if fault == "missing_files":
        doc = node._json(logical_run.path)
        doc["before"]["files"] = doc["after"]["files"] = []
        ref = rewrite_run(logical_run.path, doc, logical_run.model.inputs)
        try:
            cur = collect(logical_run, ref)
        except AiflowError:
            return
    elif fault == "digest":
        ref = replace(ref, sha256="f" * 64)
    elif fault == "allowance":
        cur = replace(cur, allowed_git_paths=(str(root / "fixture.py"),))
    else:
        (root / "fixture.py").write_bytes(b"value = 2\n")
    parser_sentinel(monkeypatch)
    with pure_guard(monkeypatch):
        _assert_rejected_facts(runtime.replay_installed_mutations(root, ref, current=cur))


def test_collector_governance_commit_and_drift_rejections(logical_run: LogicalRun) -> None:
    model = logical_run.model
    approve_task(
        model.root,
        TASK,
        approval_type="action",
        actor="project-owner",
        reason="Append-only fixture approval",
        action_file=resolve_task_path(
            model.root, TASK, "action-installed-engine-mutation-fixture.json"
        ),
    )
    p = f".ai/tasks/{TASK}/"
    for args in (
        ("add", p + "approvals.json", p + "events.jsonl", p + "task.yaml"),
        ("commit", "-m", "append"),
    ):
        fixture_git(model.root, *args)
    assert collect(logical_run).inputs.sha256 == model.inputs.sha256
    for drift in ("tracked", "history"):
        if drift == "tracked":
            (model.root / "fixture.py").write_text("value = 2\n", encoding="utf8")
        else:
            reflog = model.root / ".git/logs/HEAD"
            reflog.write_bytes(reflog.read_bytes()[:-1])
        _assert_err(collect, logical_run)


def test_self_rehashed_historical_bindings_reject_before_untrusted_git_use(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_doc, sent = node._json(logical_run.path), "--untrusted-historical-argument"
    actual_git, unsafe = node._git, []
    monkeypatch.setattr(
        node,
        "_git",
        lambda r, *a: (
            (
                unsafe.append(a),
                _assert_err(
                    lambda: (_ for _ in ()).throw(AssertionError("git")), exc=AssertionError
                ),
            )[0]
            if any(sent in v for v in a)
            else actual_git(r, *a)
        ),
    )
    for fault in ("head_argument", "protected_path_escape", "consume_digest"):
        doc = deepcopy(base_doc)
        for snap in (doc["before"], doc["after"]):
            if fault == "head_argument":
                snap["git"]["head"] = sent
            elif fault == "protected_path_escape":
                snap["files"][0]["path"] = "../foreign.py"
            else:
                snap["events"][-1]["payload"]["action_sha256"] = "0" * 64
        _assert_err(
            collect, logical_run, rewrite_run(logical_run.path, doc, logical_run.model.inputs)
        )
    assert not unsafe


def _write_phase_wire(phase: Path, outer: dict[str, Any], receipt: dict[str, Any]) -> None:
    raw = node._canonical(outer) + b"\n"
    put_json(phase / "report.json", outer)
    for sub in ("raw/stdout.raw", "raw/stdout.log"):
        (phase / sub).write_bytes(
            raw if sub.endswith(".raw") else redact_text(raw.decode()).encode()
        )
    receipt.update(stdout_size=len(raw), stdout_sha256=node._sha(raw))
    put_json(phase / "raw/receipt.json", receipt)


def parser_phase(
    model: Model | dict[str, Any],
    phase: Path,
    probe_id: str,
    *,
    stage: Any = None,
    mutant: bool = False,
) -> tuple[Path, dict[str, Any], dict[str, Any], dict[str, Any]]:
    mats = model.materials if isinstance(model, Model) else model
    if stage is None:
        phase.mkdir()
        closure = node._copy_tree(
            Path(mats["engine"]["closure"]["root"]), phase / "i", mats["engine"]["closure"]
        )
        for name in ("c", "t", "h"):
            (phase / name).mkdir()
        stage = {"closure": closure, "cache": node._inventory(phase / "c"), "receipt": None}
    closure = stage["closure"]
    (phase / "raw").mkdir()
    report: dict[str, Any] = {
        "protocol": "installed-probe-v1",
        "probe_id": probe_id,
        "terminal": "complete",
        "cases": [
            {
                "id": cid,
                **dict.fromkeys(("setup", "call", "teardown"), "passed"),
                "observed": obs,
                "exception": None,
            }
            for cid, obs in mats["probes"]["cases"][probe_id]
        ],
    }
    if mutant:
        anchor = mats["probes"]["anchors"][probe_id]
        report["cases"][-1].update(
            call="failed",
            observed=mats["probes"]["mutant_observations"][probe_id],
            exception={
                "type": "AssertionError",
                "message": "synthetic classifier input only",
                "frames": [
                    {"path": str(phase / "i/Lib/site-packages/aiflow/installed_probe.py"), **anchor}
                ],
            },
        )
    files = {
        i["path"].removeprefix("Lib/site-packages/"): i
        for i in closure["entries"]
        if i["kind"] == "file"
    }
    target = runtime._TARGETS[probe_id][0].removesuffix(".py")
    mods = (
        ("aiflow", "aiflow/__init__.py"),
        ("aiflow.installed_probe", "aiflow/installed_probe.py"),
        (f"aiflow.{target}", f"aiflow/{target}.py"),
    )
    loaded = [
        {"name": n, "path": r, "size": files[r]["size"], "sha256": files[r]["sha256"]}
        for n, r in sorted(mods)
    ]
    interp = mats["interpreter"]
    outer = {
        "kind": "installed-probe-execution-v1",
        "probe": report,
        "loaded": loaded,
        "interpreter": {
            "executable": interp["executable"]["path"],
            "base_executable": interp["base_executable"]["path"],
            **{k: interp[k] for k in ("base_prefix", "implementation", "version", "cache_tag")},
            "isolated": 1,
            "no_site": 1,
            "optimize": 0,
            "dont_write_bytecode": True,
            "debug": True,
            "cache_prefix": str(phase / "c"),
        },
    }
    job = dict.fromkeys(
        (
            "created_suspended assigned initial_membership resumed "
            "job_empty stdout_eof stderr_eof closed"
        ).split(),
        True,
    ) | {"process_id": 100, "creation_time_filetime": 100, "terminate_requested": False}
    receipt = {
        "returncode": int(mutant),
        **dict.fromkeys(
            ("timed_out", "stdout_overflow", "stderr_overflow", "execution_error"), False
        ),
        "cleanup": "confirmed",
        "receipt": job,
        "stdout_sha256": "",
        "stderr_sha256": node._sha(b""),
        "stdout_size": 0,
        "stderr_size": 0,
        "argv": list(runtime._argv(phase, probe_id, mats)),
        "cwd": str(phase),
        "environment_sha256": node._sha(node._canonical(runtime._environment(phase, interp))),
        "timeout_seconds": 60,
        "duration_ms": 1,
    }
    stage["receipt"] = receipt
    for sub in ("raw/stderr.raw", "raw/stderr.log"):
        (phase / sub).write_bytes(b"")
    _write_phase_wire(phase, outer, receipt)
    return phase, stage, mats, report


def make_parser_pair(
    model: Model, run: Path, probe_id: str, monkeypatch: pytest.MonkeyPatch, *, index: int = 0
) -> dict:
    """Stop real copy/AST logic before execution, then write synthetic protocol inputs."""
    (run / str(index)).mkdir(parents=True, exist_ok=True)
    pair: dict[str, Any] = {"id": probe_id, "overlay": None, "baseline": None, "mutant": None}
    limits = [node.MAX_ENTRIES, node.MAX_TOTAL_BYTES]
    with monkeypatch.context() as mp:
        mp.setattr(node, "_process", lambda *_a, **_kw: (_ for _ in ()).throw(Interrupted()))
        for role, name in (("baseline", "b"), ("mutant", "m")):
            phase = run / str(index) / name
            if phase.exists():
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


def test_synthetic_logical_failure_cannot_become_execution_pass(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    model, doc = logical_run.model, node._json(logical_run.path)
    doc["pairs"] = [
        make_parser_pair(model, logical_run.path.parent, pid, monkeypatch, index=i)
        for i, pid in enumerate(runtime.PROBE_IDS)
    ]
    for failure in ("FIXTURE_NO_EXECUTION", "invalid failure marker"):
        doc["failure"] = failure
        ref = rewrite_run(logical_run.path, doc, model.inputs)
        try:
            cur = collect(logical_run, ref)
        except AiflowError:
            assert failure != "FIXTURE_NO_EXECUTION"
            continue
        with pure_guard(monkeypatch):
            facts = runtime.replay_installed_mutations(model.root, ref, current=cur)
        assert not facts.passed and not facts.all_killed
        assert facts.current is (failure == "FIXTURE_NO_EXECUTION")


def test_pair_parser_rejects_substitutions_and_failed_positive_control(
    model: Model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for fault in ("overlay", "baseline_bytes", "failed_control"):
        run = tmp_path / fault
        pair = make_parser_pair(model, run, PROBE, monkeypatch)
        if fault == "overlay":
            pair["overlay"]["after_sha256"] = "0" * 64
        elif fault == "baseline_bytes":
            prefix = run / "0/b/i"
            (prefix / "Lib/site-packages/aiflow/errors.py").write_bytes(b"unrelated = True\n")
            pair["baseline"]["closure"] = node._inventory(prefix)
        else:
            phase = run / "0/b"
            outer = node._json(phase / "report.json")
            outer["probe"]["cases"][0]["observed"] = {"unrelated": True}
            _write_phase_wire(phase, outer, pair["baseline"]["receipt"])
            with pure_guard(monkeypatch):
                assert runtime._pair_originals(run, 0, pair, PROBE, model.materials) == "unverified"
            continue
        with pure_guard(monkeypatch):
            _assert_err(runtime._pair_originals, run, 0, pair, PROBE, model.materials)


def test_layout_parser_accepts_supported_and_rejects_unsupported_parents(
    model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    interp = model.materials["interpreter"]
    facts = {
        "prefix": interp["prefix"],
        "base_prefix": interp["base_prefix"],
        "executable": interp["executable"]["path"],
        "_base_executable": interp["base_executable"]["path"],
        "implementation": SimpleNamespace(name="cpython", cache_tag="cpython-311"),
        "version_info": (3, 11, 0),
        "dont_write_bytecode": True,
        "flags": SimpleNamespace(isolated=0),
    }
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(**facts))
    with pure_guard(monkeypatch):
        assert runtime._interpreter() == interp
    for k, v in (
        ("dont_write_bytecode", False),
        ("prefix", facts["base_prefix"]),
        ("version_info", (3, 12, 0)),
    ):
        monkeypatch.setattr(runtime, "sys", SimpleNamespace(**{**facts, k: v}))
        with pure_guard(monkeypatch):
            _assert_err(runtime._interpreter)


def test_material_collector_binds_distribution_and_rejects_outside_prefix(
    model: Model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiflow import installed_probe

    with pure_guard(monkeypatch):
        _assert_err(
            runtime._input_document, replace(model.inputs, materials=model.inputs.materials + b"\n")
        )
    interp, prefix = model.materials["interpreter"], Path(model.materials["interpreter"]["prefix"])
    installed = {
        "distributions": [{"files": [runtime._file(p) for p in prefix.rglob("*") if p.is_file()]}],
        "startup": {"files": [], "pyvenv_configuration": None},
    }
    site = Path(interp["site"]) / "aiflow"
    monkeypatch.setattr(runtime, "_interpreter", lambda: interp)
    monkeypatch.setattr(runtime, "__file__", str(site / "installed_mutations.py"))
    monkeypatch.setattr(installed_probe, "__file__", str(site / "installed_probe.py"))
    monkeypatch.setattr(node, "_engine", lambda **kw: installed)
    monkeypatch.setattr(node, "_host_tools", lambda **kw: {})
    with pure_guard(monkeypatch):
        assert node._json_bytes(model.material_collector())["engine"][
            "closure"
        ] == runtime._closure(installed, prefix)
    monkeypatch.setattr(runtime, "__file__", str(ROOT / "src/aiflow/installed_mutations.py"))
    outside = tmp_path / "outside.py"
    outside.write_bytes(b"unbound = True\n")
    bad = {"distributions": [{"files": [runtime._file(outside)]}], "startup": installed["startup"]}
    with pure_guard(monkeypatch):
        _assert_err(model.material_collector)
        _assert_err(runtime._closure, bad, prefix)


BOOTSTRAP_MODULES = {
    "contextmanager": (
        "from contextlib import contextmanager\n@contextmanager\ndef guard():\n    yield 'bound'\n"
    ),
    "wrong_plain_filename": (
        "exec(compile(\"def guard():\\n    return 'foreign'\\n\", 'foreign.py', 'exec'))\n"
    ),
}


def test_real_isolated_bootstrap_enforces_bound_function_origin_and_exact_wire(
    tmp_path: Path,
) -> None:
    for case, mod_src in BOOTSTRAP_MODULES.items():
        base = tmp_path / case
        site, cache, temporary, home = base / "site", base / "c", base / "t", base / "h"
        pkg = site / "aiflow"
        for d in (pkg, cache, temporary, home):
            d.mkdir(parents=True)
        (pkg / "__init__.py").write_text("", encoding="utf8")
        (pkg / "guards.py").write_text(mod_src, encoding="utf8")
        (pkg / "installed_probe.py").write_text(
            "from . import guards\ndef run_probe(probe_id):\n"
            "    return dict(protocol='synthetic-bootstrap-only', probe_id=probe_id, "
            "terminal='complete', cases=[dict(id='synthetic-only', setup='passed', "
            "call='passed', teardown='passed', observed={'synthetic': True}, exception=None)])\n",
            encoding="utf8",
        )
        env = {
            "PATH": os.defpath,
            "HOME": str(home),
            "USERPROFILE": str(home),
            **{k: str(temporary) for k in ("TMP", "TEMP", "TMPDIR")},
            **{
                k: os.environ[k] for k in ("SystemRoot", "WINDIR", "SystemDrive") if k in os.environ
            },
        }
        cmd = [
            sys.executable,
            "-I",
            "-S",
            "-B",
            f"-Xpycache_prefix={cache}",
            "-c",
            runtime._BOOTSTRAP,
            str(site),
            PROBE,
            str(cache),
        ]
        res = subprocess.run(cmd, cwd=base, env=env, capture_output=True, timeout=30, check=False)
        if case == "contextmanager":
            names = [r["name"] for r in node._json_bytes(res.stdout)["loaded"]]
            assert res.returncode == 0 and names == [
                "aiflow",
                "aiflow.guards",
                "aiflow.installed_probe",
            ]
        else:
            assert res.returncode != 0 and b"GUARD_CODE_ORIGIN_MISMATCH" in res.stderr


def test_closed_parser_reads_valid_and_rejects_unsafe_protocol(
    model: Model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    faults = [
        None,
        *"unknown_cleanup raw_mismatch stderr loaded_path missing_guard".split(),
        *"wrong_interpreter cache_output".split(),
    ]
    for fault in faults:
        phase, stage, mats, exp_rep = parser_phase(model, tmp_path / (fault or "ok"), PROBE)
        if fault is None:
            with pure_guard(monkeypatch):
                assert runtime._envelope(phase, stage, PROBE, mats) == exp_rep
            continue
        receipt, outer = deepcopy(stage["receipt"]), node._json(phase / "report.json")
        if fault == "raw_mismatch":
            (phase / "raw/stdout.raw").write_bytes(b"{}\n")
        elif fault == "stderr":
            data = b"Traceback (most recent call last):\nRuntimeError: unreported\n"
            for sub, body in (
                ("raw/stderr.raw", data),
                ("raw/stderr.log", redact_text(data.decode()).encode()),
            ):
                (phase / sub).write_bytes(body)
            receipt.update(stderr_size=len(data), stderr_sha256=node._sha(data))
        elif fault == "cache_output":
            (phase / "c/unbound.pyc").write_bytes(b"unbound")
        elif fault == "unknown_cleanup":
            receipt["cleanup"] = "unknown"
        else:
            if fault == "loaded_path":
                outer["loaded"][-1]["path"] = "aiflow/unbound.py"
            elif fault == "missing_guard":
                outer["loaded"].pop()
            elif fault == "wrong_interpreter":
                outer["interpreter"]["isolated"] = 0
            else:
                outer["probe"]["unbound"] = True
            _write_phase_wire(phase, outer, receipt)
        stage["receipt"] = receipt
        put_json(phase / "raw/receipt.json", receipt)
        with pure_guard(monkeypatch):
            _assert_err(runtime._envelope, phase, stage, PROBE, mats)


@pytest.fixture
def copied_policy(tmp_path: Path) -> Iterator[Path]:
    bundle = _get_model_seed_bundle()
    path = tmp_path / "policy.py"
    shutil.copyfile(bundle.policy_seed, path)
    yield path
    assert POLICY_SOURCE.read_bytes() == bundle.policy_bytes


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
    after = ast.parse(copied_policy.read_bytes())
    assert ast.dump(after, include_attributes=False) == ast.dump(expected, include_attributes=False)
    assert _outside_target_dump(after, SYMBOL) == _outside_target_dump(before, SYMBOL)


@pytest.mark.parametrize(
    "shape",
    "missing_comparison missing_symbol changed_extras unknown_id invalid_src".split(),
)
def test_installed_001_and_mutator_rejections(copied_policy: Path, shape: str) -> None:
    if shape in {"unknown_id", "invalid_src"}:
        if shape == "invalid_src":
            copied_policy.write_bytes(b"def broken(")
        _assert_err(
            runtime._mutate,
            "MUT-V2-000" if shape == "unknown_id" else "MUT-V2-001",
            copied_policy,
            exc=ContractError,
        )
        return
    tree = ast.parse(copied_policy.read_bytes())
    fn = _target(tree)
    cmp_node = _comparison(fn, NODE_COMPARISON if shape == "changed_extras" else COMPARISON)
    if shape == "missing_comparison":
        cmp_node.ops = [ast.Eq()]
    elif shape == "missing_symbol":
        fn.name = "_different_policy_symbol"
    else:
        ex = next(
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "node_v2_extras" for t in n.targets)
        )
        ex.value = ast.Tuple(elts=[ast.Constant(value="unsupported")], ctx=ast.Load())
    copied_policy.write_text(ast.unparse(ast.fix_missing_locations(tree)) + "\n", encoding="utf8")
    _assert_err(
        runtime._mutate,
        "MUT-V2-001",
        copied_policy,
        exc=ContractError,
        code="INSTALLED_MUTATION_OPERATOR_INVALID",
    )


def node_archive_framing(run: LogicalRun) -> SimpleNamespace:
    """Schema/byte framing only: the primitive remains FIXTURE_NO_EXECUTION."""
    from test_node_v2_evidence import public_node_evidence

    from aiflow.evidence import prepare_v2_pre_evidence, validate_node_evidence

    inputs, directory = run.model.inputs, run.path.parent
    ev = public_node_evidence(run.model.root)
    impl = ev["review_refs"]["implementation"]
    for key in runtime._TASK_BIND_KEYS:
        ev[key] = getattr(inputs, key)
    ev["decision_unit_ids"] = list(inputs.decision_unit_ids)
    ev["reproduce_command"][6], ev["reproduce_command"][-1] = inputs.verifier_actor, directory.name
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
    archive, current = (
        directory / "evidence.json",
        resolve_task_path(run.model.root, TASK, "evidence.json"),
    )
    for p in (archive, current):
        put_json(p, ev)
    return SimpleNamespace(
        run=run, evidence=ev, original=orig, archive=archive, current=current, implementation=impl
    )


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
def test_node_archive_rejects_corrupt_framing(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiflow.evidence import validate_node_evidence, verification_snapshot_sha256

    case = node_archive_framing(logical_run)
    base_ev = case.evidence
    for fault, message in (
        ("final_role", "pre archive has the wrong role"),
        ("foreign_actor", "foreign task binding"),
        ("current_snapshot", "differs from the current stable snapshot"),
    ):
        ev = deepcopy(base_ev)
        if fault == "final_role":
            ev["phase"], ev["review_refs"]["implementation"] = "final", case.implementation
        elif fault == "foreign_actor":
            ev["verifier_actor"] = ev["reproduce_command"][6] = "foreign-verifier"
        for target_path in (case.archive, case.current):
            doc = deepcopy(ev)
            if fault == "current_snapshot" and target_path == case.current:
                doc["node_binding"]["materials_sha256"] = "a" * 64
            doc["node_binding_sha256"] = node._sha(node._canonical(doc["node_binding"]))
            doc["verification_snapshot_sha256"] = verification_snapshot_sha256(doc)
            validate_node_evidence(doc)
            put_json(target_path, doc)
        with pure_guard(monkeypatch):
            _assert_err(
                runtime._validate_node_pre_archive,
                logical_run.model.root,
                logical_run.reference,
                logical_run.model.inputs,
                logical_run.path.parent,
                match=message,
            )


@pytest.mark.parametrize("model", ["node-v2"], indirect=True)
@pytest.mark.parametrize("fault", "roles empty_node_role approval_inventory".split())
def test_node_run_children_and_pending_snapshot_contracts(
    logical_run: LogicalRun, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    root, run, ref = logical_run.model.root, logical_run.path.parent, logical_run.reference
    if fault == "approval_inventory":
        stage_node_v2_code_marker(logical_run, "ledger_written")
        cur = collect(logical_run)
        snap = node._json_bytes(cur.root_snapshot)
        snap["governance"]["approvals"][-1]["reason"] = "different valid approval text"
        with pure_guard(monkeypatch):
            _assert_rejected_facts(
                runtime.replay_installed_mutations(
                    root, ref, current=replace(cur, root_snapshot=node._canonical(snap))
                )
            )
        return
    if fault == "empty_node_role":
        (run / "node").mkdir()
        cur = collect(logical_run)
        with pure_guard(monkeypatch):
            _assert_rejected_facts(runtime.replay_installed_mutations(root, ref, current=cur))
        return
    (run / "evidence.json").write_bytes(b"{}")
    with pure_guard(monkeypatch):
        _assert_err(
            runtime._validate_run_children, root, ref, match="archive has no owned Node role"
        )
    (run / "evidence.json").unlink()
    (run / "node").mkdir()
    _downgrade_classification_v1(root)
    with pure_guard(monkeypatch):
        _assert_err(runtime._validate_run_children, root, ref, match="Only Node V2 may own")
    (run / "node").rmdir()
    doc = node._json(logical_run.path)
    doc["inputs"]["task_id"] = "TASK-0002"
    bad_ref = rewrite_run(logical_run.path, doc, logical_run.model.inputs)
    comp = node._json(run / "completion.json")
    comp["inputs_sha256"] = node._sha(node._canonical(doc["inputs"]))
    put_json(run / "completion.json", comp)
    with pure_guard(monkeypatch):
        _assert_err(
            runtime._validate_run_children, root, bad_ref, match="belongs to a different task"
        )


def test_mutate_001_windows_cross_api_and_replacement_guards(
    copied_policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_bytes = copied_policy.read_bytes()
    real = copied_policy.lstat()
    birth_ns = 1_700_000_000_000_000_000
    change_ns = birth_ns + 5_000_000

    def mkstat(*, ctime_ns: int, birth: object = "OMIT", **overrides: object) -> SimpleNamespace:
        data: dict[str, object] = {
            "st_mode": stat.S_IFREG | 0o644,
            "st_dev": real.st_dev,
            "st_ino": real.st_ino or 303,
            "st_nlink": 1,
            "st_size": len(original_bytes),
            "st_mtime_ns": real.st_mtime_ns,
            "st_ctime_ns": ctime_ns,
            "st_file_attributes": 0,
        }
        if birth != "OMIT":
            data["st_birthtime_ns"] = birth
        data.update(overrides)
        return SimpleNamespace(**data)

    win_ls = mkstat(ctime_ns=birth_ns, birth=birth_ns)
    win_fs = mkstat(ctime_ns=change_ns, birth=birth_ns)

    # 1. Replacement AFTER source read and BEFORE write handle open -> zero writes to replacement
    replacement_bytes = b"# replaced target must not be overwritten\n"
    orig_read_with_stat = node._read_with_stat

    def read_then_replace(path: Path, **kw: Any) -> tuple[bytes, os.stat_result]:
        data, info = orig_read_with_stat(path, **kw)
        if path == copied_policy:
            replaced = copied_policy.with_name("policy-replaced.py")
            replaced.write_bytes(replacement_bytes)
            replaced.replace(copied_policy)
        return data, info

    with monkeypatch.context() as mp:
        mp.setattr(node, "_read_with_stat", read_then_replace)
        _assert_err(
            runtime._mutate,
            "MUT-V2-001",
            copied_policy,
            exc=ContractError,
            match="Identity changed",
        )
    assert copied_policy.read_bytes() == replacement_bytes

    # Restore original content for remaining checks
    copied_policy.write_bytes(original_bytes)

    # 2. Post-open pre-write path drift -> zero writes
    drifted_ls = mkstat(ctime_ns=birth_ns + 1, birth=birth_ns)
    with monkeypatch.context() as mp:
        mp.setattr(node, "_is_windows", lambda: True)
        mp.setattr(node, "_read_with_stat", lambda _p: (original_bytes, win_ls))
        mp.setattr(runtime.os, "fstat", lambda _fd: win_fs)
        mp.setattr(node, "_safe_info", lambda _p: drifted_ls)
        _assert_err(
            runtime._mutate,
            "MUT-V2-001",
            copied_policy,
            exc=ContractError,
            match="Identity changed",
        )
    assert copied_policy.read_bytes() == original_bytes

    # 3. Stable file on Windows Python 3.12+ (diverging ctime_ns, matching birthtime_ns) succeeds
    with monkeypatch.context() as mp:
        mp.setattr(node, "_is_windows", lambda: True)
        mp.setattr(node, "_read_with_stat", lambda _p: (original_bytes, win_ls))
        mp.setattr(runtime.os, "fstat", lambda _fd: win_fs)
        mp.setattr(node, "_safe_info", lambda _p: win_ls)
        runtime._mutate("MUT-V2-001", copied_policy)
    assert copied_policy.read_bytes() != original_bytes
    assert ast.parse(copied_policy.read_bytes()) is not None
