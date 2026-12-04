"""Closed installed-engine mutation recording and pure-file replay.

The trusted caller obtains current Git authority before replay. These internal
APIs do not enable Node V2, grant authority, or replace native mutation evidence.
"""

from __future__ import annotations

import ast
import ctypes
import importlib.machinery
import os
import re
import secrets
import stat
import sys
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from aiflow import mutation_evidence as native
from aiflow import mutation_materials as mats
from aiflow import mutation_runner as operators
from aiflow import node_execution as node
from aiflow.approval import (
    ApprovalContext,
    approval_is_current,
    canonical_action_sha256,
    logical_identity,
    parse_utc_iso,
    validate_action_file,
)
from aiflow.contracts import require_valid_contract
from aiflow.decision_units import parse_decision_units
from aiflow.errors import AiflowError, ContractError
from aiflow.freshness import current_classification_input_digest
from aiflow.git_context import collect_git_context
from aiflow.mutation_manifest import MutationDeclaration
from aiflow.node_verification import validate_canonical_path, validate_ordered_paths
from aiflow.policy import is_node_policy, is_node_policy_candidate, load_policy_bundle
from aiflow.specification import specification_digest
from aiflow.state import replay_events
from aiflow.storage import read_task_json, resolve_task_path
from aiflow.task_service import read_task_record_strict, record_task_event
from aiflow.verifier_service import (
    build_verifier_context,
    context_sha256,
    current_implementer_actor,
    validate_verifier_actor,
    validate_verifier_context,
)

ACTION_TYPE = "installed_engine_mutation_v1"
PROBE_IDS = tuple(f"MUT-V2-{number:03d}" for number in range(1, 6))
_TARGETS = {
    "MUT-V2-001": ("policy.py", "_validate_cross_file", "drop_targeted_mutation_required_check"),
    "MUT-V2-002": ("verifier_service.py", "validate_verifier_actor", "allow_same_verifier_actor"),
    "MUT-V2-003": ("approval.py", "_v2_evidence_current", "allow_nonpassing_required_check"),
    "MUT-V2-004": ("gate.py", "_v2_gate_facts", "accept_non_killed_mutation"),
    "MUT-V2-005": ("evidence.py", "validate_v2_snapshot", "ignore_snapshot_mismatch"),
}
_RUN_REF = re.compile(r"\.ai/tasks/(TASK-[0-9]{4,})/logs/IMUT-[0-9a-f]{16}/run\.json\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
_TIMEOUT = 60
_ALLOWED_NAMESPACES = frozenset(
    "aiflow yaml _yaml jsonschema attrs attr referencing jsonschema_specifications "
    "rpds typing_extensions setuptools _distutils_hack".split()
)
_LIFECYCLE_TRUE = tuple(
    "created_suspended assigned initial_membership resumed "
    "job_empty stdout_eof stderr_eof closed".split()
)
_ADVANCE_EVENTS = frozenset(
    "verification_passed evidence_generated final_review_required merge_approved_automatically "
    "code_approved merge_recorded review_recorded approval_recorded review_finding_resolved".split()
)


@dataclass(frozen=True)
class InstalledMutationInputs:
    repository_id: str
    task_id: str
    decision_unit_ids: tuple[str, ...]
    branch: str
    base_commit: str
    subject_commit: str
    subject_tree: str
    spec_sha256: str
    policy_sha256: str
    classification_input_sha256: str
    implementer_actor: str
    verifier_actor: str
    verifier_context_sha256: str
    materials: bytes

    @property
    def sha256(self) -> str:
        return node._sha(node._canonical(_input_document(self)))


@dataclass(frozen=True)
class InstalledMutationReference:
    ref: str
    size: int
    sha256: str


@dataclass(frozen=True)
class InstalledMutationCurrent:
    inputs: InstalledMutationInputs
    reference: InstalledMutationReference
    root_snapshot: bytes
    allowed_git_paths: tuple[str, ...]


@dataclass(frozen=True)
class InstalledMutationFacts:
    current: bool
    all_killed: bool
    results: tuple[tuple[str, str], ...]
    reason_codes: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return self.current and self.all_killed


def _error(message: str, code: str = "INSTALLED_MUTATION_INVALID") -> ContractError:
    return ContractError(message, code=code)


def _ok(
    cond: bool, msg: str = "Installed mutation invalid", code: str = "INSTALLED_MUTATION_INVALID"
) -> None:
    if not cond:
        raise _error(msg, code)


def _eq(
    a: object,
    b: object,
    msg: str = "Installed mutation mismatch",
    code: str = "INSTALLED_MUTATION_INVALID",
) -> None:
    _ok(node._canonical(a) == node._canonical(b), msg, code)


def _closed(value: object, keys: str | Iterable[str]) -> dict[str, Any]:
    key_set = keys.split() if isinstance(keys, str) else keys
    return mats.require_closed_dict(value, key_set, lambda: _error("Invalid closed shape"))


def _check(m: Mapping[str, Any], msg: str, **kw: Any) -> None:
    if mats.bad_fields(m, **kw):
        raise _error(msg)


def _input_document(inputs: InstalledMutationInputs) -> dict[str, Any]:
    _ok(
        type(inputs) is InstalledMutationInputs
        and type(inputs.materials) is bytes
        and len(inputs.materials) <= node.MAX_JSON_BYTES,
        "Invalid inputs",
    )
    value = asdict(inputs)
    materials = _closed(
        node._json_bytes(inputs.materials),
        "kind version engine interpreter host_tools probes operators",
    )
    _ok(
        node._canonical(materials) == inputs.materials
        and materials["kind"] == ACTION_TYPE
        and type(materials["version"]) is int
        and materials["version"] == 1,
        "Noncanonical materials",
    )
    value["materials"] = materials
    _check(
        value,
        "Invalid input bindings",
        strs=("repository_id", "branch", "implementer_actor", "verifier_actor"),
        patterns=(
            (("base_commit", "subject_commit", "subject_tree"), _COMMIT_RE),
            (
                (
                    "spec_sha256",
                    "policy_sha256",
                    "classification_input_sha256",
                    "verifier_context_sha256",
                ),
                _SHA,
            ),
        ),
    )
    _ok(
        bool(re.fullmatch(r"TASK-[0-9]{4,}", inputs.task_id) and inputs.decision_unit_ids),
        "Invalid task",
    )
    _ok(
        type(inputs.decision_unit_ids) is tuple
        and len(set(inputs.decision_unit_ids)) == len(inputs.decision_unit_ids)
        and all(re.fullmatch(r"DU-[0-9]{3,}", u) for u in inputs.decision_unit_ids),
        "Invalid decision units",
    )
    validate_verifier_actor(inputs.implementer_actor, inputs.verifier_actor)
    return value


def _decl_for(mutation_id: str) -> MutationDeclaration:
    fn, sym, op = _TARGETS[mutation_id]
    return MutationDeclaration(
        mutation_id, mutation_id, "src/aiflow/" + fn, sym, op, "aiflow.installed_probe", "killed"
    )


def _transformed(mutation_id: str, original: bytes) -> bytes:
    if mutation_id not in _TARGETS:
        raise _error("Unknown installed mutation", "INSTALLED_MUTATION_UNKNOWN")
    filename, symbol, _op = _TARGETS[mutation_id]
    if mutation_id != "MUT-V2-001":
        try:
            return operators.mutation_bytes(_decl_for(mutation_id), original)
        except (operators._RunFailure, UnicodeError) as error:
            raise _error(
                "Operator precondition failed", "INSTALLED_MUTATION_OPERATOR_INVALID"
            ) from error
    try:
        tree = ast.parse(original.decode("utf8"), filename=filename)
        fns = [i for i in tree.body if isinstance(i, ast.FunctionDef) and i.name == symbol]
        if len(fns) != 1:
            raise ValueError("missing or ambiguous symbol")
        fn, outside, kept = (
            fns[0],
            operators._outside_target_dump(tree, symbol),
            ("acceptance", "integration", "independent_verifier"),
        )
        for ename, cmp_src in (
            ("extras", "tuple(check['id'] for check in v2_checks[len(v1_checks):]) != extras"),
            (
                "node_v2_extras",
                "tuple(check['id'] for check in node_v2_checks[len(NODE_V1_CHECKS):]) "
                "!= node_v2_extras",
            ),
        ):
            assigns = [
                i
                for i in ast.walk(fn)
                if isinstance(i, ast.Assign)
                and len(i.targets) == 1
                and isinstance(i.targets[0], ast.Name)
                and i.targets[0].id == ename
            ]
            if len(assigns) != 1 or ast.literal_eval(assigns[0].value) != (
                "acceptance",
                "integration",
                "targeted_mutation",
                "independent_verifier",
            ):
                raise ValueError("unknown complete extras")
            exp_cmp = ast.dump(ast.parse(cmp_src, mode="eval").body, include_attributes=False)
            cmps = [
                i
                for i in ast.walk(fn)
                if isinstance(i, ast.Compare) and ast.dump(i, include_attributes=False) == exp_cmp
            ]
            if len(cmps) != 1:
                raise ValueError("missing or ambiguous comparison")
            cmps[0].ops = [ast.NotIn()]
            cmps[0].comparators = [
                ast.Tuple(
                    elts=[
                        ast.Name(id=ename, ctx=ast.Load()),
                        ast.Tuple(elts=[ast.Constant(value=v) for v in kept], ctx=ast.Load()),
                    ],
                    ctx=ast.Load(),
                )
            ]
        if operators._outside_target_dump(tree, symbol) != outside:
            raise ValueError("unknown operator shape")
        res = (ast.unparse(ast.fix_missing_locations(tree)) + "\n").encode("utf8")
        compile(res, filename, "exec")
        return res
    except (ValueError, TypeError, SyntaxError, UnicodeError, RecursionError) as error:
        raise _error(
            "Operator precondition failed", "INSTALLED_MUTATION_OPERATOR_INVALID"
        ) from error


def _mutate(mutation_id: str, path: Path) -> None:
    if mutation_id not in _TARGETS:
        raise _error("Unknown installed mutation", "INSTALLED_MUTATION_UNKNOWN")
    filename = _TARGETS[mutation_id][0]
    _ok(
        isinstance(path, Path) and path.name == filename,
        "Wrong target",
        "INSTALLED_MUTATION_OPERATOR_INVALID",
    )
    expected = _transformed(mutation_id, node.read_material_bytes(path))
    if mutation_id != "MUT-V2-001":
        try:
            operators._apply_mutation(_decl_for(mutation_id), path)
        except (operators._RunFailure, OSError) as error:
            raise _error("Operator failed", "INSTALLED_MUTATION_OPERATOR_INVALID") from error
        _ok(node.read_material_bytes(path) == expected, "Native operator differs")
        return
    before = node._safe_info(path)
    with path.open("r+b") as stream:
        _ok(node._identity(os.fstat(stream.fileno())) == node._identity(before), "Identity changed")
        stream.write(expected)
        stream.truncate()
        stream.flush()
        os.fsync(stream.fileno())


def _file(path: Path) -> dict[str, Any]:
    data = node.read_material_bytes(path)
    return {
        "path": str(path),
        "size": len(data),
        "sha256": node._sha(data),
        "identity": node._identity(node._safe_info(path)),
    }


def _check_file_match(row: Mapping[str, Any], path: Path, *, os_role: str | None = None) -> None:
    data = node.read_material_bytes(path, os_role=os_role)
    _eq(
        (len(data), node._sha(data), node._identity(node._safe_info(path, os_role=os_role))),
        (row["size"], row["sha256"], row["identity"]),
        "Original changed",
        "INSTALLED_MUTATION_MATERIAL_STALE",
    )


def _probe_contract() -> dict[str, Any]:
    from aiflow import installed_probe

    path = Path(installed_probe.__file__).absolute()
    tree = ast.parse(node.read_material_bytes(path))
    anchors = {}
    for pid in PROBE_IDS:
        name = installed_probe.ASSERTION_ANCHORS[pid]
        fns = [i for i in tree.body if isinstance(i, ast.FunctionDef) and i.name == name]
        _ok(len(fns) == 1, "Ambiguous anchor function")
        asserts = [i for i in ast.walk(fns[0]) if isinstance(i, ast.Assert)]
        _ok(len(asserts) == 1, "Ambiguous assertion")
        anchors[pid] = {"function": name, "line": asserts[0].lineno}
    return {
        "protocol": installed_probe.PROTOCOL,
        "source": _file(path),
        "cases": installed_probe.CASE_SPECS,
        "mutant_observations": installed_probe.MUTANT_OBSERVATIONS,
        "anchors": anchors,
    }


def _interpreter() -> dict[str, Any]:
    _ok(
        os.name == "nt"
        and ctypes.sizeof(ctypes.c_void_p) == 8
        and sys.implementation.name == "cpython"
        and sys.version_info[:2] == (3, 11)
        and __debug__
        and sys.dont_write_bytecode,
        "Unsupported host",
        "INSTALLED_MUTATION_HOST_UNSUPPORTED",
    )
    prefix, base = Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()
    exe, base_exe = (
        Path(sys.executable).resolve(),
        Path(getattr(sys, "_base_executable", "")).resolve(),
    )
    site = prefix / "Lib/site-packages"
    _ok(
        prefix != base
        and exe == prefix / "Scripts/python.exe"
        and site.is_dir()
        and base_exe == base / "python.exe",
        "Unsupported layout",
    )
    return {
        "executable": _file(exe),
        "base_executable": _file(base_exe),
        "runtime": _file(base / "python311.dll"),
        "prefix": str(prefix),
        "site": str(site),
        "base_prefix": str(base),
        "implementation": sys.implementation.name,
        "version": list(sys.version_info[:3]),
        "cache_tag": sys.implementation.cache_tag,
    }


def _closure(engine: Mapping[str, Any], prefix: Path) -> dict[str, Any]:
    files: dict[str, dict[str, Any]] = {}
    for row in [r for d in engine["distributions"] for r in d["files"]] + list(
        engine["startup"]["files"]
    ):
        files[row["path"]] = row
    if engine["startup"]["pyvenv_configuration"] is not None:
        cfg = engine["startup"]["pyvenv_configuration"]
        files[cfg["path"]] = cfg
    rows: dict[str, dict[str, Any]] = {}
    for absolute, row in files.items():
        path = Path(absolute).resolve(strict=True)
        try:
            rel = validate_canonical_path(path.relative_to(prefix).as_posix())
        except ValueError as error:
            raise _error("Installed file escapes environment") from error
        _ok(
            rel.startswith(("Lib/site-packages/", "Scripts/")) or rel == "pyvenv.cfg",
            "Unsupported file role",
        )
        rows[rel] = {
            "path": rel,
            "kind": "file",
            **{k: row[k] for k in ("size", "sha256", "identity")},
        }
        parent = Path(rel).parent
        while str(parent) != ".":
            name = parent.as_posix()
            rows[name] = {
                "path": name,
                "kind": "directory",
                "identity": node._identity(node._safe_info(prefix / parent, directory=True)),
            }
            parent = parent.parent
    ordered = sorted(rows.values(), key=lambda i: i["path"].encode("utf8"))
    _ok(len(ordered) <= node.MAX_ENTRIES, "Entry budget exceeded")
    total = sum(i["size"] for i in ordered if i["kind"] == "file")
    _ok(total <= node.MAX_TOTAL_BYTES, "Byte budget exceeded")
    return {
        "root": str(prefix),
        "identity": node._identity(node._safe_info(prefix, directory=True)),
        "entries": ordered,
        "total_bytes": total,
    }


def _materials() -> bytes:
    interpreter = _interpreter()
    budget = [node.MAX_ENTRIES, node.MAX_TOTAL_BYTES]
    for role in ("executable", "base_executable", "runtime"):
        node._take_budget(budget, interpreter[role]["size"])
    engine, probes, inst = node._engine(budget=budget), _probe_contract(), Path(interpreter["site"])
    _ok(
        Path(probes["source"]["path"]) == inst / "aiflow/installed_probe.py"
        and Path(__file__).absolute() == inst / "aiflow/installed_mutations.py",
        "Modules outside ordinary distribution",
    )
    return node._canonical(
        {
            "kind": ACTION_TYPE,
            "version": 1,
            "engine": {
                "installed": engine,
                "closure": _closure(engine, Path(interpreter["prefix"])),
            },
            "interpreter": interpreter,
            "host_tools": node._host_tools(budget=budget),
            "probes": probes,
            "operators": {
                "declarations": _TARGETS,
                "source": _file(Path(__file__).absolute()),
                "native_source": _file(Path(operators.__file__).absolute()),
                "bootstrap_sha256": node._sha(_BOOTSTRAP.encode()),
            },
        }
    )


def _node_v2_policy(root: Path) -> bool:
    bundle = load_policy_bundle(root)
    return (
        is_node_policy_candidate(bundle.documents)
        and bundle.policy_version == "3.2.0"
        and is_node_policy(bundle)
    )


def _check_node_ev(ev: object, msg: str, *, phase: str | None = None) -> dict[str, Any]:
    _ok(
        isinstance(ev, dict)
        and ev.get("schema_version") == "3.2"
        and ev.get("verification_level") == "V2"
        and ev.get("mode") == "local"
        and (phase is None or ev.get("phase") == phase),
        msg,
    )
    assert isinstance(ev, dict)
    return ev


def _require_node_v2_cls(root: Path, task_id: str, msg: str) -> None:
    cls = read_task_json(root, task_id, "classification.json", contract_name="classification")
    _ok(isinstance(cls, Mapping) and cls.get("effective_verification_level") == "V2", msg)


def _require_pending_approval(root: Path, task_id: str, *, executing: bool, node_v2: bool) -> None:
    """Only read-only Node V2 replay admits the existing valid code marker."""
    if executing or not node_v2:
        native._require_no_pending_approval(root, task_id)
        return
    marker = resolve_task_path(root, task_id) / "approval_pending.json"
    try:
        marker.lstat()
    except FileNotFoundError:
        return
    node._safe_info(marker)
    ev = _check_node_ev(
        node.read_material_json(resolve_task_path(root, task_id) / "evidence.json"),
        "Only current Node V2 final code approval may be pending",
        phase="final",
    )
    from aiflow.evidence import validate_v2_snapshot

    validate_v2_snapshot(ev)
    _require_node_v2_cls(root, task_id, "Only a Node V2 task may have this pending code approval")
    node._governance_snapshot(root, task_id, read_task_record_strict(root, task_id).events)


def _task_binding_tuple(
    task: Mapping[str, Any],
    policy_sha: str,
    cls_digest: str,
    unit_ids: tuple[str, ...],
    implementer: str,
) -> tuple[object, ...]:
    return (
        str(task["repository_id"]),
        str(task["branch"]),
        str(task["base_commit"]),
        str(task["subject_commit"]),
        str(task["frozen_spec_sha256"]),
        policy_sha,
        cls_digest,
        unit_ids,
        implementer,
    )


def _authority(
    root: Path, task_id: str, verifier_actor: str, *, executing: bool = True
) -> tuple[InstalledMutationInputs, dict[str, Any], dict[str, Any]]:
    _ok(
        sys.dont_write_bytecode,
        "Bytecode writes disabled required",
        "INSTALLED_MUTATION_HOST_UNSUPPORTED",
    )
    node._ancestors(root)
    record = read_task_record_strict(root, task_id)
    task, cls, policy_sha = native._validate_bindings(
        root, task_id, str(record.task["subject_commit"])
    )
    bundle = load_policy_bundle(root)
    node_v2 = (
        is_node_policy_candidate(bundle.documents)
        and bundle.policy_version == "3.2.0"
        and is_node_policy(bundle)
    )
    _ok(
        (not executing or task["current_state"] == "IMPLEMENTING")
        and cls.get("effective_verification_level") == "V2"
        and (not is_node_policy_candidate(bundle.documents) or node_v2),
        "Unsupported task state or level",
    )
    _require_pending_approval(root, task_id, executing=executing, node_v2=node_v2)
    approvals = native._action_approvals(root, task_id)
    native._require_current_spec_approvals(task_id, task, cls, approvals, policy_sha256=policy_sha)
    units = parse_decision_units(task)
    _ok(any(native._unit_supports_targeted_mutation(u) for u in units), "Missing action facts")
    prefix = f".ai/tasks/{task_id}/"
    _ok(
        not any(
            p != prefix[:-1] and not p.startswith(prefix)
            for p in collect_git_context(root).dirty_paths
        ),
        "Worktree not governance-only",
    )
    implementer, verifier = validate_verifier_actor(
        current_implementer_actor(record.events), verifier_actor
    )
    verifier_context = build_verifier_context(root, task_id)
    result = InstalledMutationInputs(
        str(task["repository_id"]),
        task_id,
        tuple(str(u["decision_unit_id"]) for u in units),
        str(task["branch"]),
        str(task["base_commit"]),
        str(task["subject_commit"]),
        node._git(root, "rev-parse", str(task["subject_commit"]) + "^{tree}").decode().strip(),
        str(task["frozen_spec_sha256"]),
        policy_sha,
        str(cls["classification_input_sha256"]),
        implementer,
        verifier,
        context_sha256(verifier_context),
        _materials(),
    )
    _input_document(result)
    return result, task, verifier_context


def prepare_installed_mutations(
    root: Path, task_id: str, *, verifier_actor: str
) -> InstalledMutationInputs:
    """Collect authority-side live facts; no action consumption, run or process probe."""
    return _authority(Path(root).absolute(), task_id, verifier_actor)[0]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _summary(inputs: InstalledMutationInputs) -> str:
    return node._canonical({"kind": ACTION_TYPE, "inputs_sha256": inputs.sha256}).decode()


def _approval_context(
    inputs: InstalledMutationInputs, unit: str, digest: str | None = None
) -> ApprovalContext:
    return ApprovalContext(
        inputs.task_id,
        unit,
        "IMPLEMENTING",
        inputs.spec_sha256,
        inputs.policy_sha256,
        inputs.base_commit,
        inputs.subject_commit,
        digest,
    )


def _normalize_action(
    root: Path, path: Path, inputs: InstalledMutationInputs, *, now: str
) -> Mapping[str, object]:
    action = validate_action_file(
        node.read_material_json(path), subject_commit=inputs.subject_commit, now=now
    )
    units = {
        str(u["decision_unit_id"]): u
        for u in parse_decision_units(read_task_record_strict(root, inputs.task_id).task)
    }
    _ok(
        action.get("action_type") == ACTION_TYPE
        and action.get("target") == inputs.task_id
        and action.get("parameter_summary") == _summary(inputs)
        and action.get("classification_input_sha256") == inputs.classification_input_sha256
        and native._unit_supports_targeted_mutation(units.get(str(action.get("decision_unit_id")))),
        "Action binding mismatch",
        "ACTION_BINDING_STALE",
    )
    return action


def _action_marker(task_dir: Path, role: str, digest: str) -> Path:
    return task_dir / "logs" / f"installed-action-{role}-{digest}.json"


def _select_action(
    root: Path, inputs: InstalledMutationInputs
) -> tuple[Path, Mapping[str, object], Mapping[str, object]]:
    task_dir = resolve_task_path(root, inputs.task_id)
    _dig, path, action, approval = native.select_task_action(
        root,
        inputs.task_id,
        inputs.subject_commit,
        "action-installed-engine-mutation-*.json",
        read_raw=node.read_material_json,
        normalize=lambda p: _normalize_action(root, p, inputs, now=_now()),
        context_for=lambda act: _approval_context(
            inputs, str(act["decision_unit_id"]), canonical_action_sha256(act)
        ),
        markers_for=lambda d: (
            _action_marker(task_dir, "use", d),
            _action_marker(task_dir, "launch", d),
        ),
    )
    return path, action, approval


def _action_doc(inputs: InstalledMutationInputs, digest: str, **extra: object) -> dict[str, Any]:
    return {
        "kind": ACTION_TYPE,
        "version": 1,
        "task_id": inputs.task_id,
        "inputs_sha256": inputs.sha256,
        "action_sha256": digest,
        "single_use": True,
        **extra,
    }


def _use_doc(
    inputs: InstalledMutationInputs, digest: str, action_ref: str, unit_id: object, ts: str
) -> dict[str, Any]:
    return _action_doc(
        inputs, digest, action_ref=action_ref, decision_unit_id=unit_id, created_at=ts
    )


def _claim_doc(
    inputs: InstalledMutationInputs,
    digest: str,
    receipt_ref: str,
    identity: Mapping[str, Any],
    run_ref: str,
    ts: str,
) -> dict[str, Any]:
    return _action_doc(
        inputs,
        digest,
        receipt_ref=receipt_ref,
        receipt_identity=identity,
        run_ref=run_ref,
        claimed_at=ts,
    )


def _consume_action(root: Path, inputs: InstalledMutationInputs, run_ref: str) -> dict[str, Any]:
    _select_action(root, inputs)
    with native._locked_action_consumption(root, inputs.task_id):
        fresh = prepare_installed_mutations(
            root, inputs.task_id, verifier_actor=inputs.verifier_actor
        )
        _ok(fresh.sha256 == inputs.sha256, "Inputs changed before consumption")
        path, action, approval = _select_action(root, inputs)
        digest = canonical_action_sha256(action)
        task_dir = resolve_task_path(root, inputs.task_id)
        receipt, claim = (
            _action_marker(task_dir, "use", digest),
            _action_marker(task_dir, "launch", digest),
        )
        action_ref, receipt_ref, ts = (
            path.relative_to(root).as_posix(),
            receipt.relative_to(root).as_posix(),
            _now(),
        )
        node._write_new(
            receipt,
            node._canonical(_use_doc(inputs, digest, action_ref, action["decision_unit_id"], ts)),
        )
        identity = node._identity(node._safe_info(receipt))
        record_task_event(
            root,
            inputs.task_id,
            event_type="approval_recorded",
            actor="aiflow-installed-mutations",
            payload={
                "approval_type": "action",
                "action_status": "consumed",
                "action_sha256": digest,
                "receipt_ref": receipt_ref,
                "receipt_device": identity["device"],
                "receipt_inode": identity["inode"],
                "kind": ACTION_TYPE,
                "inputs_sha256": inputs.sha256,
            },
        )
        node._write_new(
            claim, node._canonical(_claim_doc(inputs, digest, receipt_ref, identity, run_ref, ts))
        )
        return {
            "digest": digest,
            "action_ref": action_ref,
            "approval_sha256": node._sha(node._canonical(approval)),
            "receipt": _file(receipt),
            "claim": _file(claim),
            "decision_unit_id": str(action["decision_unit_id"]),
        }


_BOOTSTRAP = r"""
import contextlib,hashlib,json,sys
from pathlib import Path
from types import FunctionType
def _cm():
    yield
_cm_code=contextlib.contextmanager(_cm).__code__
def _guard_origin(value,ns,path,name):
    if Path(value.__code__.co_filename).absolute()==path:return True
    wrapped,closure=getattr(value,'__wrapped__',None),value.__closure__
    if (value.__code__ is not _cm_code or value.__globals__ is not vars(contextlib)
        or value.__code__.co_freevars!=('func',) or closure is None
        or len(closure)!=1 or not isinstance(wrapped,FunctionType)):return False
    try:orig=closure[0].cell_contents
    except ValueError:return False
    return (orig is wrapped and wrapped.__module__==name and wrapped.__globals__ is ns
        and bool(wrapped.__code__.co_flags & 0x20)
        and Path(wrapped.__code__.co_filename).absolute()==path)
site,probe_id,cache=Path(sys.argv[1]),sys.argv[2],Path(sys.argv[3])
assert __debug__ and sys.implementation.name=='cpython'
assert sys.flags.isolated==1 and sys.flags.no_site==1 and sys.flags.optimize==0
assert sys.dont_write_bytecode and Path(sys.pycache_prefix)==cache
sys.path.insert(0,str(site))
from aiflow.installed_probe import run_probe
report=run_probe(probe_id)
loaded,roots=[],{'aiflow','yaml','_yaml','jsonschema','attrs','attr','referencing',
    'jsonschema_specifications','rpds','typing_extensions','setuptools','_distutils_hack'}
for name,module in sorted(tuple(sys.modules.items())):
    if name.split('.',1)[0] not in roots:continue
    spec=getattr(module,'__spec__',None)
    origin,filename=getattr(spec,'origin',None),getattr(module,'__file__',None)
    if filename is None:
        if getattr(spec,'submodule_search_locations',None) is None:
            raise RuntimeError('MISSING_MODULE_ORIGIN')
        continue
    path=Path(filename).absolute()
    if origin!=filename:raise RuntimeError('MODULE_ORIGIN_MISMATCH')
    if (name=='aiflow' or name.startswith('aiflow.')) and any(
        isinstance(v,FunctionType) and v.__module__==name
        and not _guard_origin(v,vars(module),path,name) for v in vars(module).values()):
        raise RuntimeError('GUARD_CODE_ORIGIN_MISMATCH')
    data=path.read_bytes()
    loaded.append({'name':name,'path':path.relative_to(site).as_posix(),
        'size':len(data),'sha256':hashlib.sha256(data).hexdigest()})
facts={'executable':sys.executable,'base_executable':sys._base_executable,
    'base_prefix':sys.base_prefix,'implementation':sys.implementation.name,
    'version':list(sys.version_info[:3]),'cache_tag':sys.implementation.cache_tag,
    'isolated':sys.flags.isolated,'no_site':sys.flags.no_site,'optimize':sys.flags.optimize,
    'dont_write_bytecode':sys.dont_write_bytecode,'debug':__debug__,
    'cache_prefix':sys.pycache_prefix}
env={'kind':'installed-probe-execution-v1','probe':report,'loaded':loaded,'interpreter':facts}
sys.stdout.buffer.write((json.dumps(env,ensure_ascii=False,sort_keys=True,
    separators=(',',':'),allow_nan=False)+'\n').encode('utf-8'))
sys.stdout.buffer.flush()
ok=all(c['setup']==c['call']==c['teardown']=='passed' for c in report['cases'])
raise SystemExit(0 if ok else 1)
"""


def _environment(phase: Path, interpreter: Mapping[str, Any]) -> dict[str, str]:
    system, home, tmp = node._windows_root(), str(phase / "h"), str(phase / "t")
    return {
        "SystemRoot": str(system),
        "COMSPEC": str(system / "System32/cmd.exe"),
        "PATH": os.pathsep.join(
            (str(Path(interpreter["base_executable"]["path"]).parent), str(system / "System32"))
        ),
        "HOME": home,
        "USERPROFILE": home,
        "APPDATA": home,
        "LOCALAPPDATA": home,
        "TMPDIR": tmp,
        "TEMP": tmp,
        "TMP": tmp,
    }


def _argv(phase: Path, probe_id: str, materials: Mapping[str, Any]) -> tuple[str, ...]:
    return (
        str(materials["interpreter"]["executable"]["path"]),
        "-I",
        "-S",
        "-B",
        "-X",
        "pycache_prefix=" + str(phase / "c"),
        "-c",
        _BOOTSTRAP,
        str(phase / "i/Lib/site-packages"),
        probe_id,
        str(phase / "c"),
    )


def _retained_file(row: object, *, os_role: str | None = None) -> None:
    item = _closed(row, "path size sha256 identity")
    _check_file_match(item, Path(item["path"]), os_role=os_role)


def _current_materials(inputs: InstalledMutationInputs) -> dict[str, Any]:
    material = _input_document(inputs)["materials"]
    _ok(
        _materials() == inputs.materials,
        "Installed materials differ",
        "INSTALLED_MUTATION_MATERIAL_STALE",
    )
    return cast(dict[str, Any], material)


def _receipt(
    phase: Path, stage: Mapping[str, Any], probe_id: str, materials: Mapping[str, Any]
) -> dict[str, Any]:
    receipt = _closed(
        node.read_material_json(phase / "raw/receipt.json"),
        "returncode timed_out stdout_overflow stderr_overflow cleanup execution_error receipt "
        "stdout_sha256 stderr_sha256 stdout_size stderr_size argv cwd environment_sha256 "
        "timeout_seconds duration_ms",
    )
    _eq(receipt, stage["receipt"], "Receipt differs from original")
    _ok(
        type(receipt["returncode"]) is int and receipt["returncode"] in (0, 1),
        "Unsupported exit",
        "INSTALLED_MUTATION_PROCESS_INVALID",
    )
    _ok(
        node._successful({**receipt, "returncode": 0}),
        "Unverified cleanup",
        "INSTALLED_MUTATION_PROCESS_INVALID",
    )
    _check(
        receipt,
        "Invalid receipt field type",
        bools=("timed_out", "stdout_overflow", "stderr_overflow", "execution_error"),
        ints=("stdout_size", "stderr_size", "duration_ms", "timeout_seconds"),
    )
    obs = _closed(
        receipt["receipt"],
        ("process_id", "creation_time_filetime", "terminate_requested", *_LIFECYCLE_TRUE),
    )
    _ok(
        all(type(obs[k]) is int and obs[k] > 0 for k in ("process_id", "creation_time_filetime"))
        and all(obs[k] is True for k in _LIFECYCLE_TRUE)
        and obs["terminate_requested"] is False,
        "Incomplete Job ownership",
        "INSTALLED_MUTATION_PROCESS_INVALID",
    )
    _ok(
        receipt["argv"] == list(_argv(phase, probe_id, materials))
        and receipt["cwd"] == str(phase)
        and receipt["timeout_seconds"] == _TIMEOUT
        and receipt["environment_sha256"]
        == node._sha(node._canonical(_environment(phase, materials["interpreter"]))),
        "Process roles differ",
    )
    from aiflow.redaction import redact_text

    for s in ("stdout", "stderr"):
        data = node.read_material_bytes(phase / "raw" / f"{s}.raw", limit=1024 * 1024)
        _ok(
            receipt[s + "_size"] == len(data)
            and receipt[s + "_sha256"] == node._sha(data)
            and node.read_material_bytes(phase / "raw" / f"{s}.log", limit=1024 * 1024)
            == redact_text(data.decode("utf8", errors="replace")).encode(),
            "Raw stream changed",
        )
    _ok(receipt["stderr_size"] == 0, "Stderr must be empty")
    return receipt


def _envelope(
    phase: Path, stage: Mapping[str, Any], probe_id: str, materials: Mapping[str, Any]
) -> dict[str, Any]:
    _closed(stage, "closure cache receipt")
    closure, cache = node._inventory(phase / "i"), node._inventory(phase / "c")
    _eq(closure, stage["closure"], "Installed copy changed")
    _ok(
        not cache["entries"] and node._canonical(cache) == node._canonical(stage["cache"]),
        "Bytecode cache not isolated",
    )
    receipt = _receipt(phase, stage, probe_id, materials)
    data = node.read_material_bytes(phase / "raw/stdout.raw", limit=1024 * 1024)
    report = _closed(node._json_bytes(data), "kind probe loaded interpreter")
    _ok(
        report["kind"] == "installed-probe-execution-v1"
        and data == node._canonical(report) + b"\n"
        and node.read_material_bytes(phase / "report.json", limit=1024 * 1024)
        == node._canonical(report),
        "Noncanonical report",
    )
    interp = materials["interpreter"]
    _eq(
        report["interpreter"],
        {
            "executable": interp["executable"]["path"],
            "base_executable": interp["base_executable"]["path"],
            "base_prefix": interp["base_prefix"],
            "implementation": interp["implementation"],
            "version": interp["version"],
            "cache_tag": interp["cache_tag"],
            "isolated": 1,
            "no_site": 1,
            "optimize": 0,
            "dont_write_bytecode": True,
            "debug": True,
            "cache_prefix": str(phase / "c"),
        },
        "Interpreter mismatch",
    )
    files = {
        i["path"].removeprefix("Lib/site-packages/"): i
        for i in closure["entries"]
        if i["kind"] == "file" and i["path"].startswith("Lib/site-packages/")
    }
    loaded = report["loaded"]
    _ok(
        isinstance(loaded, list) and bool(loaded) and len(loaded) <= node.MAX_ENTRIES,
        "Invalid loaded list",
    )
    names = []
    for mod in loaded:
        _closed(mod, "name path size sha256")
        rel = validate_canonical_path(mod["path"])
        orig = files.get(rel)
        _ok(
            isinstance(mod["name"], str)
            and bool(_NAME_RE.fullmatch(mod["name"]))
            and orig is not None
            and node._canonical({k: mod[k] for k in ("size", "sha256")})
            == node._canonical({k: orig[k] for k in ("size", "sha256")}),
            "Unbound loaded module",
        )
        _ok(mod["name"].split(".", 1)[0] in _ALLOWED_NAMESPACES, "Unknown namespace")
        stem = mod["name"].replace(".", "/")
        _ok(
            rel
            in (
                {stem + ".py", stem + "/__init__.py"}
                | {stem + s for s in importlib.machinery.EXTENSION_SUFFIXES}
            ),
            "Module name/path mismatch",
        )
        names.append(mod["name"])
    _ok(
        names == sorted(set(names))
        and {
            "aiflow",
            "aiflow.installed_probe",
            "aiflow." + _TARGETS[probe_id][0].removesuffix(".py"),
        }.issubset(names),
        "Guard not loaded",
    )
    probe = _closed(report["probe"], "protocol probe_id cases terminal")
    _ok(
        probe["protocol"] == materials["probes"]["protocol"]
        and probe["probe_id"] == probe_id
        and probe["terminal"] == "complete",
        "Probe header mismatch",
    )
    cases, exp_cases = probe["cases"], materials["probes"]["cases"][probe_id]
    _ok(isinstance(cases, list) and len(cases) == len(exp_cases), "Case count mismatch")
    for case, (cid, _obs) in zip(cases, exp_cases, strict=True):
        _closed(case, "id setup call teardown observed exception")
        _ok(
            case["id"] == cid
            and all(
                case[r] in {"passed", "failed", "not_run"} for r in ("setup", "call", "teardown")
            ),
            "Invalid case phase",
        )
        if case["exception"] is not None:
            exc = _closed(case["exception"], "type message frames")
            _ok(
                isinstance(exc["type"], str)
                and isinstance(exc["message"], str)
                and isinstance(exc["frames"], list)
                and 1 <= len(exc["frames"]) <= 64,
                "Invalid exception",
            )
            for frame in exc["frames"]:
                _closed(frame, "path line function")
                _check(frame, "Invalid frame", pos_ints=("line",), strs=("path", "function"))
    _ok(
        receipt["returncode"]
        == int(any(c[r] != "passed" for c in cases for r in ("setup", "call", "teardown"))),
        "Exit and report disagree",
    )
    allowed_files = (
        {"i/" + i["path"] for i in closure["entries"] if i["kind"] == "file"}
        | {"report.json"}
        | {
            f"raw/{n}"
            for n in ("receipt.json", "stdout.raw", "stderr.raw", "stdout.log", "stderr.log")
        }
    )
    allowed_dirs = {"i/" + i["path"] for i in closure["entries"] if i["kind"] == "directory"} | {
        "i",
        "c",
        "h",
        "t",
        "raw",
    }
    for item in node._inventory(phase)["entries"]:
        _ok(
            item["path"] in (allowed_files if item["kind"] == "file" else allowed_dirs),
            "Undeclared output",
        )
    return probe


def _baseline_passes(
    report: Mapping[str, Any], probe_id: str, materials: Mapping[str, Any]
) -> bool:
    return all(
        c["setup"] == c["call"] == c["teardown"] == "passed"
        and c["exception"] is None
        and node._canonical(c["observed"]) == node._canonical(obs)
        for c, (_cid, obs) in zip(
            report["cases"], materials["probes"]["cases"][probe_id], strict=True
        )
    )


def _derive_mutant(
    report: Mapping[str, Any], probe_id: str, phase: Path, materials: Mapping[str, Any]
) -> str:
    if _baseline_passes(report, probe_id, materials):
        return "survived"
    expected = materials["probes"]["cases"][probe_id]
    for case, (_cid, obs) in zip(report["cases"][:-1], expected[:-1], strict=True):
        if (
            case["setup"] != "passed"
            or case["call"] != "passed"
            or case["teardown"] != "passed"
            or case["exception"] is not None
            or node._canonical(case["observed"]) != node._canonical(obs)
        ):
            return "unverified"
    case = report["cases"][-1]
    exc, anchor = case["exception"], materials["probes"]["anchors"][probe_id]
    if (
        case["setup"] != "passed"
        or case["call"] != "failed"
        or case["teardown"] != "passed"
        or node._canonical(case["observed"])
        != node._canonical(materials["probes"]["mutant_observations"][probe_id])
        or not isinstance(exc, dict)
        or exc["type"] != "AssertionError"
        or exc["frames"][-1]
        != {
            "path": str(phase / "i/Lib/site-packages/aiflow/installed_probe.py"),
            "line": anchor["line"],
            "function": anchor["function"],
        }
    ):
        return "unverified"
    return "killed"


def _run_stage(
    phase: Path,
    pair: dict[str, Any],
    role: str,
    probe_id: str,
    materials: Mapping[str, Any],
    budget: list[int],
) -> None:
    phase.mkdir()
    source = materials["engine"]["closure"]
    for row in source["entries"]:
        node._take_budget(budget, row.get("size", 0))
    stage: dict[str, Any] = {
        "closure": node._copy_tree(Path(source["root"]), phase / "i", source),
        "cache": None,
        "receipt": None,
    }
    pair[role] = stage
    if role == "mutant":
        rel = "Lib/site-packages/aiflow/" + _TARGETS[probe_id][0]
        target = phase / "i" / rel
        original = node.read_material_bytes(target)
        _mutate(probe_id, target)
        pair["overlay"] = {
            "path": rel,
            "before_sha256": node._sha(original),
            "after_sha256": node._sha(node.read_material_bytes(target)),
        }
        stage["closure"] = node._inventory(phase / "i")
    for name in ("c", "t", "h"):
        (phase / name).mkdir()
    stage["cache"] = node._inventory(phase / "c")
    stage["receipt"] = node._process(
        _argv(phase, probe_id, materials),
        cwd=phase,
        environment=_environment(phase, materials["interpreter"]),
        timeout=_TIMEOUT,
        output=phase / "raw",
    )
    parsed = node._json_bytes(node.read_material_bytes(phase / "raw/stdout.raw", limit=1024 * 1024))
    node._write_new(phase / "report.json", node._canonical(parsed))
    _envelope(phase, stage, probe_id, materials)


def _pure_task(root: Path, inputs: InstalledMutationInputs) -> None:
    record = read_task_record_strict(root, inputs.task_id)
    task = record.task
    cls = read_task_json(
        root, inputs.task_id, "classification.json", contract_name="classification"
    )
    _ok(isinstance(cls, Mapping), "Invalid classification")
    assert isinstance(cls, Mapping)
    digest, _sync = current_classification_input_digest(
        task, task["decision_units"], cls, record.events
    )
    actual = _task_binding_tuple(
        task,
        load_policy_bundle(root).sha256,
        digest,
        tuple(str(u["decision_unit_id"]) for u in parse_decision_units(task)),
        current_implementer_actor(record.events),
    )
    expected = (
        inputs.repository_id,
        inputs.branch,
        inputs.base_commit,
        inputs.subject_commit,
        inputs.spec_sha256,
        inputs.policy_sha256,
        inputs.classification_input_sha256,
        inputs.decision_unit_ids,
        inputs.implementer_actor,
    )
    _ok(
        actual == expected
        and cls.get("effective_verification_level") == "V2"
        and cls.get("policy_sha256") == inputs.policy_sha256
        and cls.get("classification_input_sha256") == inputs.classification_input_sha256
        and specification_digest(
            resolve_task_path(root, inputs.task_id, "spec.md").read_text(encoding="utf8")
        )
        == inputs.spec_sha256,
        "Task facts stale",
    )


def _action_originals(
    root: Path, inputs: InstalledMutationInputs, original: object, run: Path
) -> None:
    action = _closed(original, "digest action_ref approval_sha256 receipt claim decision_unit_id")
    digest = action["digest"]
    _check(action, "Invalid action digest", patterns=((("digest",), _SHA),))
    task_dir = resolve_task_path(root, inputs.task_id)
    receipt_path, claim_path = (
        _action_marker(task_dir, "use", digest),
        _action_marker(task_dir, "launch", digest),
    )
    _ok(
        action["receipt"]["path"] == str(receipt_path)
        and action["claim"]["path"] == str(claim_path),
        "Wrong action roles",
    )
    _retained_file(action["receipt"])
    _retained_file(action["claim"])
    claim = _closed(
        node.read_material_json(claim_path),
        "kind version task_id action_sha256 inputs_sha256 "
        "receipt_ref receipt_identity run_ref claimed_at single_use",
    )
    receipt_ref = receipt_path.relative_to(root).as_posix()
    _eq(
        claim,
        _claim_doc(
            inputs,
            digest,
            receipt_ref,
            action["receipt"]["identity"],
            run.relative_to(root).as_posix(),
            claim["claimed_at"],
        ),
        "Launch claim differs",
    )
    path = root / validate_canonical_path(action["action_ref"])
    _ok(
        path.parent == task_dir
        and path.name.startswith("action-installed-engine-mutation-")
        and path.suffix == ".json",
        "Action outside namespace",
    )
    norm = _normalize_action(root, path, inputs, now=claim["claimed_at"])
    unit = str(norm["decision_unit_id"])
    _ok(
        canonical_action_sha256(norm) == digest and unit == action["decision_unit_id"],
        "Action bytes changed",
    )
    _eq(
        node.read_material_json(receipt_path),
        _use_doc(inputs, digest, action["action_ref"], unit, claim["claimed_at"]),
        "Consumption receipt differs",
    )
    identity = action["receipt"]["identity"]
    _ok(
        native._used_action_digests(root, inputs.task_id).get(digest)
        == (receipt_ref, identity["device"], identity["inode"]),
        "Missing ledger event",
    )
    selected = [
        a
        for a in native._action_approvals(root, inputs.task_id)
        if node._sha(node._canonical(a)) == action["approval_sha256"]
    ]
    _ok(
        len(selected) == 1
        and approval_is_current(
            selected[0], _approval_context(inputs, unit, digest), now=claim["claimed_at"]
        )
        and parse_utc_iso(cast(str, selected[0]["approved_at"]))
        <= parse_utc_iso(claim["claimed_at"]),
        "Action approval missing or stale",
    )


def _pair_originals(
    run: Path, index: int, pair: object, probe_id: str, materials: Mapping[str, Any]
) -> str:
    value = _closed(pair, "id overlay baseline mutant")
    _ok(
        value["id"] == probe_id and value["baseline"] is not None and value["mutant"] is not None,
        "Incomplete pair",
    )
    original = materials["engine"]["closure"]
    baseline, mutant = value["baseline"]["closure"], value["mutant"]["closure"]
    b, m = run / str(index) / "b", run / str(index) / "m"
    _ok(baseline["root"] == str(b / "i") and mutant["root"] == str(m / "i"), "Wrong copy role")
    _eq(node._content(baseline), node._content(original), "Baseline copy differs")
    rel = "Lib/site-packages/aiflow/" + _TARGETS[probe_id][0]
    source = node.read_material_bytes(b / "i" / rel)
    transformed = _transformed(probe_id, source)
    overlay = {
        "path": rel,
        "before_sha256": node._sha(source),
        "after_sha256": node._sha(transformed),
    }
    _ok(
        node._canonical(value["overlay"]) == node._canonical(overlay)
        and node.read_material_bytes(m / "i" / rel) == transformed,
        "Overlay differs",
    )
    expected = [
        {**r, "size": len(transformed), "sha256": node._sha(transformed)}
        if r["path"] == rel
        else dict(r)
        for r in node._content(baseline)
    ]
    _eq(node._content(mutant), expected, "Undeclared mutant change")
    orig_ids = {
        (r["identity"]["device"], r["identity"]["inode"])
        for r in original["entries"]
        if r["kind"] == "file"
    }
    for inv in (baseline, mutant):
        _ok(
            not any(
                (r["identity"]["device"], r["identity"]["inode"]) in orig_ids
                for r in inv["entries"]
                if r["kind"] == "file"
            ),
            "Shared inode",
        )
    b_rep, m_rep = (
        _envelope(b, value["baseline"], probe_id, materials),
        _envelope(m, value["mutant"], probe_id, materials),
    )
    return (
        _derive_mutant(m_rep, probe_id, m, materials)
        if _baseline_passes(b_rep, probe_id, materials)
        else "unverified"
    )


def record_installed_mutations(
    root: Path, task_id: str, *, verifier_actor: str, expected_inputs_sha256: str
) -> InstalledMutationReference:
    """Consume one current local action and retain one immutable closed run."""
    root = Path(root).absolute()
    inputs, _task, context = _authority(root, task_id, verifier_actor)
    _ok(
        isinstance(expected_inputs_sha256, str)
        and bool(_SHA.fullmatch(expected_inputs_sha256))
        and inputs.sha256 == expected_inputs_sha256,
        "Preparation changed",
    )
    run = resolve_task_path(root, task_id, "logs") / ("IMUT-" + secrets.token_hex(8))
    action = _consume_action(root, inputs, run.relative_to(root).as_posix())
    run.mkdir()
    before = node._root_snapshot(root, task_id, run)
    node._write_new(run / "context.json", node._canonical(context))
    materials = _input_document(inputs)["materials"]
    pairs: list[dict[str, Any]] = [
        {"id": pid, "overlay": None, "baseline": None, "mutant": None} for pid in PROBE_IDS
    ]
    failure, budget = None, [node.MAX_ENTRIES, node.MAX_TOTAL_BYTES]
    try:
        for index, pid in enumerate(PROBE_IDS):
            _action_originals(root, inputs, action, run)
            (run / str(index)).mkdir()
            pair = pairs[index]
            _run_stage(run / str(index) / "b", pair, "baseline", pid, materials, budget)
            _ok(
                _baseline_passes(
                    _envelope(run / str(index) / "b", pair["baseline"], pid, materials),
                    pid,
                    materials,
                ),
                "Baseline failed",
                "INSTALLED_MUTATION_BASELINE_INVALID",
            )
            _run_stage(run / str(index) / "m", pair, "mutant", pid, materials, budget)
            _pair_originals(run, index, pair, pid, materials)
        _current_materials(inputs)
    except (AiflowError, OSError, ValueError, TypeError, KeyError) as error:
        failure = (
            error.code if isinstance(error, AiflowError) else "INSTALLED_MUTATION_EXECUTION_INVALID"
        )
    after = node._root_snapshot(root, task_id, run)
    if node._canonical(after) != node._canonical(before):
        failure = "INSTALLED_MUTATION_ROOT_CHANGED"
    raw = node._canonical(
        {
            "kind": "installed-mutation-run-v1",
            "version": 1,
            "inputs": _input_document(inputs),
            "action": action,
            "before": before,
            "after": after,
            "pairs": pairs,
            "failure": failure,
        }
    )
    _ok(len(raw) <= node.MAX_JSON_BYTES, "Run exceeds budget")
    node._write_new(run / "run.json", raw)
    ref = InstalledMutationReference(
        (run / "run.json").relative_to(root).as_posix(), len(raw), node._sha(raw)
    )
    node._write_new(
        run / "completion.json",
        node._canonical(
            {
                "kind": "installed-mutation-completion-v1",
                "version": 1,
                "inputs_sha256": inputs.sha256,
                "reference": asdict(ref),
                "failure": failure,
            }
        ),
    )
    return ref


def _reference_path(root: Path, reference: InstalledMutationReference) -> Path:
    _ok(
        type(reference) is InstalledMutationReference
        and type(reference.size) is int
        and 0 < reference.size <= node.MAX_JSON_BYTES
        and isinstance(reference.sha256, str)
        and bool(_SHA.fullmatch(reference.sha256))
        and isinstance(reference.ref, str)
        and bool(_RUN_REF.fullmatch(reference.ref)),
        "Invalid reference",
    )
    return root / validate_canonical_path(reference.ref)


def _run_original(root: Path, reference: InstalledMutationReference) -> dict[str, Any]:
    path = _reference_path(root, reference)
    raw = node.read_material_bytes(path, limit=node.MAX_JSON_BYTES)
    _ok(len(raw) == reference.size and node._sha(raw) == reference.sha256, "Run digest differs")
    doc = _closed(node._json_bytes(raw), "kind version inputs action before after pairs failure")
    _ok(
        raw == node._canonical(doc)
        and doc["kind"] == "installed-mutation-run-v1"
        and doc["version"] == 1
        and type(doc["version"]) is int,
        "Invalid run protocol",
    )
    _eq(
        node.read_material_json(path.parent / "completion.json"),
        {
            "kind": "installed-mutation-completion-v1",
            "version": 1,
            "inputs_sha256": node._sha(node._canonical(doc["inputs"])),
            "reference": asdict(reference),
            "failure": doc["failure"],
        },
        "Completion differs",
    )
    return doc


def _validate_node_pre_archive(
    root: Path, reference: InstalledMutationReference, inputs: InstalledMutationInputs, run: Path
) -> None:
    from aiflow.evidence import validate_node_evidence, validate_v2_snapshot

    raw = node.read_material_bytes(run / "evidence.json", limit=node.MAX_JSON_BYTES)
    parsed = node._json_bytes(raw)
    validate_node_evidence(parsed)
    validate_v2_snapshot(parsed)
    ev = _check_node_ev(
        parsed, "Installed Node pre archive has the wrong role", phase="pre_implementation_review"
    )
    _ok(raw == node._canonical(ev), "Installed Node pre archive has the wrong role")
    for k in (
        "task_id repository_id branch base_commit subject_commit spec_sha256 "
        "policy_sha256 classification_input_sha256 verifier_actor verifier_context_sha256"
    ).split():
        _ok(ev[k] == getattr(inputs, k), "Installed Node pre archive has a foreign task binding")
    _ok(
        tuple(ev["decision_unit_ids"]) == inputs.decision_unit_ids,
        "Installed Node pre archive has foreign decision units",
    )
    exp_mut = {
        "reference": asdict(reference),
        "inputs_sha256": inputs.sha256,
        "results": [[p, "killed"] for p in PROBE_IDS],
    }
    _eq(
        ev["installed_mutation"],
        exp_mut,
        "Installed Node pre archive has a foreign mutation original",
    )
    compact = ev["node_binding"]
    run_ref, orig = (
        compact["run"],
        node.read_material_bytes(run / "node/run.json", limit=node.MAX_JSON_BYTES),
    )
    _ok(
        compact["subject_tree"] == inputs.subject_tree
        and run_ref["ref"] == f"logs/{run.name}/node/run.json"
        and run_ref["size"] == len(orig)
        and run_ref["sha256"] == node._sha(orig),
        "Installed Node pre archive has a foreign Node run",
    )
    node_run = node._json_bytes(orig)
    _ok(
        isinstance(node_run, dict)
        and node_run.get("kind") == "aiflow-node-run-3.2"
        and node._canonical(node_run.get("installed_mutation")) == node._canonical(exp_mut),
        "Installed Node run does not bind this exact mutation original",
    )
    current = node.read_material_json(resolve_task_path(root, inputs.task_id) / "evidence.json")
    validate_node_evidence(current)
    validate_v2_snapshot(current)
    cur_ev = _check_node_ev(
        current, "Installed Node pre archive differs from the current stable snapshot"
    )
    _ok(
        cur_ev.get("verification_snapshot_sha256") == ev["verification_snapshot_sha256"],
        "Installed Node pre archive differs from the current stable snapshot",
    )


def _validate_run_children(root: Path, reference: InstalledMutationReference) -> None:
    """Validate the one owned run's roles; Node replay owns its Node subtree."""
    root = Path(root).absolute()
    run = _reference_path(root, reference).parent
    doc = _run_original(root, reference)
    value = dict(_closed(doc["inputs"], InstalledMutationInputs.__dataclass_fields__))
    units = value["decision_unit_ids"]
    _ok(isinstance(units, list), "Installed original decision units are invalid")
    assert isinstance(units, list)
    value["decision_unit_ids"], value["materials"] = (
        tuple(units),
        node._canonical(value["materials"]),
    )
    inputs = InstalledMutationInputs(**value)
    _input_document(inputs)
    _ok(
        inputs.task_id == reference.ref.split("/")[2],
        "Installed original belongs to a different task",
    )
    children = {c.name for c in run.iterdir()}
    expected = {"context.json", "run.json", "completion.json", *(str(i) for i in range(5))}
    if children.intersection({"node", "evidence.json"}) and _node_v2_policy(root):
        _require_node_v2_cls(
            root, inputs.task_id, "Only Node V2 may own additional installed run roles"
        )
        if "node" in children:
            node._safe_info(run / "node", directory=True)
            expected.add("node")
        if "evidence.json" in children:
            _ok("node" in children, "Installed Node archive has no owned Node role")
            _validate_node_pre_archive(root, reference, inputs, run)
            expected.add("evidence.json")
    _ok(children == expected, "Installed run contains missing or undeclared outputs")
    for name in ("context.json", "run.json", "completion.json"):
        node._safe_info(run / name)
    for idx in range(5):
        pair = run / str(idx)
        node._safe_info(pair, directory=True)
        _ok(
            {c.name for c in pair.iterdir()} == {"b", "m"},
            "Installed pair contains missing or undeclared phases",
        )
        for phase in ("b", "m"):
            node._safe_info(pair / phase, directory=True)


def _absolute(value: object) -> Path:
    _ok(isinstance(value, str), "Invalid path")
    assert isinstance(value, str)
    path = Path(value)
    _ok(
        path.is_absolute() and str(path) == value and ".." not in path.parts,
        "Path not canonical absolute",
    )
    return path


def _snapshot_identity(value: object, *, metadata: bool = False) -> dict[str, Any]:
    keys = {"device", "inode", "nlink", "size", "mtime_ns", "ctime_ns", "mode", "attributes"} | (
        {"change_time_ns"} if metadata else set()
    )
    ident = _closed(value, keys)
    _ok(
        all(type(i) is int for i in ident.values())
        and all(ident[k] >= 0 for k in ("device", "inode", "size", "attributes"))
        and ident["nlink"] >= 1
        and (stat.S_ISREG(ident["mode"]) or stat.S_ISDIR(ident["mode"])),
        "Invalid root identity",
    )
    return ident


def _snapshot(
    value: object, root: Path, inputs: InstalledMutationInputs, *, current: bool = False
) -> dict[str, Any]:
    snap = _closed(value, "identity git files task events governance metadata git_audit")
    _snapshot_identity(snap["identity"])
    git = _closed(snap["git"], "head tree index_sha256 git_directory")
    _check(
        git,
        "Invalid Git identity",
        patterns=((("head", "tree"), _COMMIT_RE), (("index_sha256",), _SHA)),
    )
    git_dir = _absolute(git["git_directory"])
    audit = _closed(snap["git_audit"], "git common ref logs")
    common = _absolute(audit["common"])
    _ok(
        _absolute(audit["git"]) == git_dir and audit["ref"] == "refs/heads/" + inputs.branch,
        "Git roles differ",
    )
    validate_canonical_path(audit["ref"])
    for row in _closed(
        audit["logs"], {str(git_dir / "logs/HEAD"), str(common / "logs" / audit["ref"])}
    ).values():
        row = _closed(row, "size sha256")
        _ok(
            type(row["size"]) is int
            and 0 <= row["size"] <= node.MAX_JSON_BYTES
            and isinstance(row["sha256"], str)
            and bool(_SHA.fullmatch(row["sha256"])),
            "Invalid reflog prefix",
        )
    files = snap["files"]
    _ok(isinstance(files, list) and len(files) <= node.MAX_ENTRIES, "Invalid protected inventory")
    for row in files:
        row = _closed(row, "path size sha256 identity")
        validate_canonical_path(row["path"])
        _snapshot_identity(row["identity"])
        _ok(
            type(row["size"]) is int
            and 0 <= row["size"] <= node.MAX_FILE_BYTES
            and isinstance(row["sha256"], str)
            and bool(_SHA.fullmatch(row["sha256"])),
            "Invalid protected file",
        )
    validate_ordered_paths([r["path"] for r in files])
    meta = snap["metadata"]
    _ok(isinstance(meta, list) and 0 < len(meta) <= node.MAX_ENTRIES, "Invalid metadata")
    paths = []
    for row in meta:
        row = _closed(row, "path identity")
        p = _absolute(row["path"])
        _ok(any(p.is_relative_to(par) for par in (root, git_dir, common)), "Metadata outside roots")
        _snapshot_identity(row["identity"], metadata=True)
        paths.append(row["path"])
    _ok(
        paths == sorted(set(paths), key=lambda p: p.encode("utf8"))
        and len({p.casefold() for p in paths}) == len(paths)
        and str(root) in paths,
        "Invalid metadata membership",
    )
    gov = _closed(snap["governance"], "paths immutable approvals")
    reg = validate_ordered_paths(gov["paths"])
    prefix = f".ai/tasks/{inputs.task_id}/"
    _ok(
        not any(not p.startswith(prefix) for p in reg) and isinstance(gov["immutable"], dict),
        "Invalid governance roles",
    )
    for p, dig in gov["immutable"].items():
        _ok(
            p in reg and isinstance(dig, str) and bool(_SHA.fullmatch(dig)),
            "Invalid immutable review",
        )
    _ok(isinstance(gov["approvals"], list), "Invalid approval list")
    for app in gov["approvals"]:
        require_valid_contract("approval", app)
    _ok(isinstance(snap["task"], dict) and isinstance(snap["events"], list), "Invalid task history")
    replay_events(snap["events"], task_id=inputs.task_id)
    approvals, identities = [], set()
    for ev in snap["events"]:
        if ev["event_type"] not in {"spec_approved", "code_approved", "approval_recorded"}:
            continue
        payload = ev["payload"]
        if "approvals" not in payload and ev["event_type"] == "approval_recorded":
            continue
        additions = payload.get("approvals")
        _ok(isinstance(additions, list), "Invalid approval event")
        for app in additions:
            require_valid_contract("approval", app)
            ident = logical_identity(app)
            if ident not in identities:
                identities.add(ident)
                approvals.append(app)
    if node._canonical(approvals) != node._canonical(gov["approvals"]):
        marker = resolve_task_path(root, inputs.task_id) / "approval_pending.json"
        _ok(current and marker.exists() and _node_v2_policy(root), "Approval inventory differs")
        _require_pending_approval(root, inputs.task_id, executing=False, node_v2=True)
        rec = read_task_record_strict(root, inputs.task_id)
        live = node._governance_snapshot(root, inputs.task_id, rec.events)
        _ok(
            node._canonical(snap["events"]) == node._canonical(rec.events)
            and node._canonical(gov) == node._canonical(live),
            "Current pending approval inventory is not the exact validated live state",
        )
    return snap


def _root_transition(
    root: Path,
    inputs: InstalledMutationInputs,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    allowed_git: tuple[str, ...],
    run: Path,
    action: Mapping[str, Any],
) -> None:
    consumed, ident = before["events"][-1], action["receipt"]["identity"]
    exp_consumed = {
        "approval_type": "action",
        "action_status": "consumed",
        "action_sha256": action["digest"],
        "receipt_ref": Path(action["receipt"]["path"]).relative_to(root).as_posix(),
        "receipt_device": ident["device"],
        "receipt_inode": ident["inode"],
        "kind": ACTION_TYPE,
        "inputs_sha256": inputs.sha256,
    }
    _ok(
        consumed["event_type"] == "approval_recorded"
        and consumed["actor"] == "aiflow-installed-mutations"
        and consumed["from_state"] == "IMPLEMENTING"
        and consumed["to_state"] == "IMPLEMENTING"
        and node._canonical(consumed["payload"]) == node._canonical(exp_consumed),
        "Snapshot does not end at consumption",
    )
    _ok(
        before["git"]["head"] != after["git"]["head"]
        or (
            before["git"]["tree"] == after["git"]["tree"]
            and node._canonical(before["git_audit"]) == node._canonical(after["git_audit"])
        ),
        "Inconsistent Git facts",
    )
    for k in ("identity", "files", "task"):
        _eq(before[k], after[k], "Protected root changed")
    old, new = before["governance"], after["governance"]
    for p, d in old["immutable"].items():
        _ok(new["immutable"].get(p) == d, "Review original changed")
    _eq(new["approvals"][: len(old["approvals"])], old["approvals"], "Approval history rewritten")
    events, prefix = after["events"], before["events"]
    _eq(events[: len(prefix)], prefix, "Event history rewritten")
    for ev in events[len(prefix) :]:
        if ev["event_type"] == "verification_started":
            _ok(
                ev["from_state"] == "IMPLEMENTING"
                and ev["to_state"] == "VERIFYING"
                and ev["actor"] == inputs.verifier_actor
                and ev["payload"] == {},
                "Wrong verifier transition",
            )
        else:
            _ok(ev["event_type"] in _ADVANCE_EVENTS, "Unexpected advancement")
    marker = resolve_task_path(root, inputs.task_id) / "approval_pending.json"
    hist = (
        node._governance_snapshot(root, inputs.task_id, prefix, include_pending=False)
        if marker.exists() and _node_v2_policy(root)
        else node._governance_snapshot(root, inputs.task_id, prefix)
    )
    _ok(
        all(node._canonical(old[k]) == node._canonical(hist[k]) for k in ("paths", "immutable")),
        "Review inventory incomplete",
    )
    allowed = {root / p for p in new["paths"]} | {Path(p) for p in allowed_git} | {run}
    node._check_root_metadata(before["metadata"], after["metadata"], allowed)


def _complete_current_root(
    root: Path, inputs: InstalledMutationInputs, snapshot: Mapping[str, Any], run: Path
) -> None:
    """Reread complete physical membership using already authority-bound roots."""
    roots = [root]
    for value in (snapshot["git_audit"]["git"], snapshot["git_audit"]["common"]):
        directory = Path(value)
        if not any(directory.is_relative_to(parent) for parent in roots):
            roots = [parent for parent in roots if not parent.is_relative_to(directory)] + [
                directory
            ]
    pending: list[Path] = list(roots)
    rows: list[dict[str, Any]] = []
    while pending:
        path = pending.pop()
        if path == run:
            continue
        _ok(len(rows) < node.MAX_ENTRIES, "Metadata budget exceeded")
        ident = node._metadata_identity(path)
        rows.append({"path": str(path), "identity": ident})
        if stat.S_ISDIR(ident["mode"]):
            with os.scandir(path) as children:
                pending.extend(Path(c.path) for c in children)
            _ok(node._metadata_identity(path) == ident, "Directory changed during enumeration")
    rows.sort(key=lambda r: str(r["path"]).encode("utf8"))
    _ok(
        node._canonical(rows) == node._canonical(snapshot["metadata"])
        and node._identity(node._safe_info(root, directory=True)) == snapshot["identity"],
        "Root metadata changed",
    )
    for row in snapshot["files"]:
        _check_file_match(row, root / row["path"])
    rec = read_task_record_strict(root, inputs.task_id)
    task = {k: v for k, v in rec.task.items() if k not in {"current_state", "updated_at"}}
    gov = node._governance_snapshot(root, inputs.task_id, rec.events)
    _ok(
        all(
            node._canonical(a) == node._canonical(snapshot[k])
            for k, a in (("task", task), ("events", list(rec.events)), ("governance", gov))
        ),
        "Task facts changed",
    )


def _verified_before(
    doc: Mapping[str, Any], root: Path, inputs: InstalledMutationInputs
) -> dict[str, Any]:
    before = _snapshot(doc["before"], root, inputs)
    _snapshot(doc["after"], root, inputs)
    _eq(before, doc["after"], "Mutation changed original root")
    return before


def collect_installed_mutation_current(
    root: Path, reference: InstalledMutationReference, *, verifier_actor: str
) -> InstalledMutationCurrent:
    """Collect exact-reference live authority without consuming, recovery or writes."""
    root = Path(root).absolute()
    doc, path = _run_original(root, reference), _reference_path(root, reference)
    inputs, _t, _c = _authority(root, path.parents[2].name, verifier_actor, executing=False)
    _eq(doc["inputs"], _input_document(inputs), "Current binding differs")
    before = _verified_before(doc, root, inputs)
    current = _snapshot(
        node._root_snapshot(root, path.parents[2].name, path.parent), root, inputs, current=True
    )
    _ok(
        all(before["git_audit"][k] == current["git_audit"][k] for k in ("git", "common", "ref"))
        and before["git"]["git_directory"] == current["git"]["git_directory"],
        "Git administration moved",
    )
    old_head, head = before["git"]["head"], current["git"]["head"]
    _ok(
        node._git(root, "rev-parse", old_head + "^{tree}").decode("utf8").strip()
        == before["git"]["tree"],
        "HEAD tree differs",
    )
    if old_head != head:
        node._git(root, "merge-base", "--is-ancestor", old_head, head)
    for args in (
        ("diff", "--name-only", "-z", old_head, head, "--"),
        ("diff", "--name-only", "-z", "--cached", head, "--"),
    ):
        _ok(
            not any(
                p and p not in current["governance"]["paths"]
                for p in node._git(root, *args).decode("utf8").split("\0")
            ),
            "Git changed non-governance path",
        )
    allowed = tuple(sorted(str(p) for p in node._git_audit_delta(root, before, current)))
    _action_originals(root, inputs, doc["action"], path.parent)
    _root_transition(root, inputs, before, current, allowed, path.parent, doc["action"])
    return InstalledMutationCurrent(inputs, reference, node._canonical(current), allowed)


def replay_installed_mutations(
    root: Path, reference: InstalledMutationReference, *, current: InstalledMutationCurrent
) -> InstalledMutationFacts:
    """Read originals only; the collector establishes exact-reference live authority."""
    results: tuple[tuple[str, str], ...] = ()
    try:
        root = Path(root).absolute()
        path = _reference_path(root, reference)
        _ok(
            type(current) is InstalledMutationCurrent and current.reference == reference,
            "Wrong current reference",
        )
        inputs = current.inputs
        _input_document(inputs)
        _ok(
            reference.ref.split("/")[2] == inputs.task_id
            and type(current.root_snapshot) is bytes
            and len(current.root_snapshot) <= node.MAX_JSON_BYTES,
            "Invalid task or snapshot",
        )
        actual = _snapshot(node._json_bytes(current.root_snapshot), root, inputs, current=True)
        _ok(
            node._canonical(actual) == current.root_snapshot
            and type(current.allowed_git_paths) is tuple
            and current.allowed_git_paths == tuple(sorted(set(current.allowed_git_paths))),
            "Noncanonical current authority",
        )
        git_roots = (
            _absolute(actual["git_audit"]["git"]),
            _absolute(actual["git_audit"]["common"]),
        )
        for val in current.allowed_git_paths:
            allowed = _absolute(val)
            _ok(
                any(allowed != d and allowed.is_relative_to(d) for d in git_roots),
                "Git path outside role",
            )
            if allowed.exists():
                node._safe_info(allowed)
        doc = _run_original(root, reference)
        _eq(doc["inputs"], _input_document(inputs), "Current binding differs")
        before = _verified_before(doc, root, inputs)
        _pure_task(root, inputs)
        _require_pending_approval(
            root,
            inputs.task_id,
            executing=False,
            node_v2=_node_v2_policy(root)
            if (resolve_task_path(root, inputs.task_id) / "approval_pending.json").exists()
            else False,
        )
        materials = _current_materials(inputs)
        ctx = node.read_material_json(path.parent / "context.json")
        validate_verifier_context(ctx)
        _ok(context_sha256(ctx) == inputs.verifier_context_sha256, "Verifier context differs")
        _action_originals(root, inputs, doc["action"], path.parent)
        _complete_current_root(root, inputs, actual, path.parent)
        _root_transition(
            root, inputs, before, actual, current.allowed_git_paths, path.parent, doc["action"]
        )
        _validate_run_children(root, reference)
        pairs = doc["pairs"]
        _ok(isinstance(pairs, list) and len(pairs) == len(PROBE_IDS), "Incomplete probe pairs")
        results = tuple(
            (pid, _pair_originals(path.parent, idx, pair, pid, materials))
            for idx, (pid, pair) in enumerate(zip(PROBE_IDS, pairs, strict=True))
        )
        failure = doc["failure"]
        _ok(
            failure is None
            or (isinstance(failure, str) and bool(re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", failure))),
            "Invalid failure marker",
        )
        all_killed = failure is None and all(o == "killed" for _p, o in results)
        return InstalledMutationFacts(
            True, all_killed, results, () if all_killed else ("INSTALLED_MUTATION_NOT_KILLED",)
        )
    except (AiflowError, OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        return InstalledMutationFacts(
            False,
            False,
            results,
            (error.code if isinstance(error, AiflowError) else "INSTALLED_MUTATION_INVALID",),
        )
