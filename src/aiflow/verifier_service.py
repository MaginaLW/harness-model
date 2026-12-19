"""Immutable, minimal verification context construction and validation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiflow import scope
from aiflow.contracts import require_valid_contract
from aiflow.errors import AiflowError, ContractError, StorageError
from aiflow.freshness import current_classification_input_digest
from aiflow.policy import load_policy_bundle
from aiflow.specification import specification_digest
from aiflow.storage import atomic_write_json, read_task_json
from aiflow.task_service import read_task_record_strict

if TYPE_CHECKING:
    from aiflow.node_execution import NodeEvidenceFacts

_GIT_ENV_OVERRIDES = {
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_NO_LAZY_FETCH": "1",
}
_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_IMPL_EVENTS = frozenset({"implementation_started", "implementation_retried"})
_ACCEPT_HEAD = re.compile(r"^##[ \t]+验收条件[ \t]*$", re.MULTILINE)
_HEAD = re.compile(r"^##[ \t]+.+?[ \t]*$", re.MULTILINE)


def _chk(ok: bool, msg: str, code: str) -> None:
    if not ok:
        raise ContractError(msg, code=code)


def read_spec_digest(
    root: Path, task_id: str, *, code: str, exc_cls: type[AiflowError] = ContractError
) -> tuple[str, str]:
    """Read task spec.md and compute its SHA-256 digest, raising exc_cls on failure."""
    try:
        spec_path = scope.validate_task_governance_path(
            root, task_id, "spec.md", allow_missing=False, require_single_link=True, code=code
        )
        spec = spec_path.read_text(encoding="utf-8")
    except (ContractError, OSError, UnicodeError) as err:
        raise exc_cls(f"Specification unreadable: {code}", code=code) from err
    return spec, specification_digest(spec)


def base_freshness(
    task: Mapping[str, object],
    policy_sha: str,
    spec_sha: str,
    in_sha: object,
    **extra: object,
) -> dict[str, object]:
    """Assemble the common freshness fact dictionary for classification/evidence checks."""
    out: dict[str, object] = {
        "task_id": task.get("task_id"),
        "repository_id": task.get("repository_id"),
        "branch": task.get("branch"),
        "base_commit": task.get("base_commit"),
        "subject_commit": task.get("subject_commit"),
        "policy_sha256": policy_sha,
        "spec_sha256": spec_sha,
        "classification_input_sha256": in_sha,
    }
    out.update(extra)
    return out


def node_recheck_fields(
    root: Path, task_id: str, ev: Mapping[str, object]
) -> tuple[NodeEvidenceFacts, dict[str, object]]:
    """Recheck Node local evidence and return both facts and freshness keys."""
    from aiflow.node_execution import recheck_node_evidence

    nf = recheck_node_evidence(root, task_id, ev)
    fields: dict[str, object] = {
        "node_policy": True,
        "node_evidence_current": nf.current,
        "node_evidence_passed": nf.passed,
        "node_evidence_sha256": nf.evidence_sha256,
        "node_materials_sha256": nf.materials_sha256,
    }
    return nf, fields


def canonical_json(value: Mapping[str, object]) -> str:
    """Return the canonical JSON representation used for context identities."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def context_sha256(context: Mapping[str, object]) -> str:
    """Hash all context facts except its self-referential digest field."""
    raw = canonical_json({k: v for k, v in context.items() if k != "context_sha256"})
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_verifier_context(context: Mapping[str, object]) -> None:
    """Require a valid contract whose digest is bound to its exact content."""
    require_valid_contract("verifier-context", context)
    ok = context.get("context_sha256") == context_sha256(context)
    _chk(ok, "Verifier context digest is invalid", "VERIFIER_CONTEXT_HASH_INVALID")


def current_implementer_actor(events: Sequence[Mapping[str, object]]) -> str:
    """Return the actor of the current implementation cycle, or reject it."""
    for ev in reversed(events):
        if ev.get("event_type") not in _IMPL_EVENTS:
            continue
        act = ev.get("actor")
        if isinstance(act, str) and act.strip():
            return act.strip()
        break
    raise ContractError(
        "Current implementation cycle has no actor", code="VERIFIER_IMPLEMENTER_MISSING"
    )


def validate_verifier_actor(implementer_actor: str, verifier_actor: str) -> tuple[str, str]:
    """Normalize task-local role labels and enforce their independence."""
    implementer = implementer_actor.strip() if isinstance(implementer_actor, str) else ""
    verifier = verifier_actor.strip() if isinstance(verifier_actor, str) else ""
    _chk(bool(implementer), "Implementer actor is required", "VERIFIER_IMPLEMENTER_MISSING")
    _chk(bool(verifier), "Verifier actor is required", "VERIFIER_ACTOR_REQUIRED")
    if implementer == verifier:
        raise ContractError(
            "Verifier actor must differ from implementer actor",
            code="VERIFIER_ACTOR_NOT_INDEPENDENT",
        )
    return implementer, verifier


def _diff_summary(root: Path, base: str, subject: str) -> tuple[list[str], dict[str, int]]:
    _chk(
        isinstance(base, str)
        and _COMMIT_SHA_RE.fullmatch(base) is not None
        and isinstance(subject, str)
        and _COMMIT_SHA_RE.fullmatch(subject) is not None,
        "Verifier diff commit is invalid",
        "VERIFIER_CONTEXT_DIFF_INVALID",
    )
    cmd = [
        "git",
        "diff",
        "--numstat",
        "-z",
        "--no-renames",
        "--ignore-submodules=none",
        "--format=",
        base,
        subject,
        "--",
    ]
    try:
        res = subprocess.run(
            cmd,
            cwd=root,
            capture_output=True,
            check=False,
            timeout=10,
            env={**os.environ, **_GIT_ENV_OVERRIDES},
        )
    except subprocess.TimeoutExpired as err:
        raise ContractError(
            "Verifier diff timed out", code="VERIFIER_CONTEXT_DIFF_TIMEOUT"
        ) from err
    except OSError as err:
        raise ContractError("Verifier diff failed", code="VERIFIER_CONTEXT_DIFF_FAILED") from err
    _chk(res.returncode == 0, "Verifier diff summary failed", "VERIFIER_CONTEXT_DIFF_FAILED")
    if not res.stdout:
        return [], {"files": 0, "additions": 0, "deletions": 0, "binary_files": 0}
    _chk(res.stdout.endswith(b"\x00"), "Verifier diff invalid", "VERIFIER_CONTEXT_DIFF_INVALID")
    try:
        records = res.stdout[:-1].decode("utf-8").split("\0")
    except UnicodeDecodeError as err:
        raise ContractError("Verifier diff invalid", code="VERIFIER_CONTEXT_DIFF_INVALID") from err
    paths: list[str] = []
    adds = dels = bins = 0
    for rec in records:
        _chk(bool(rec), "Diff invalid", "VERIFIER_CONTEXT_DIFF_INVALID")
        parts = rec.split("\t", maxsplit=2)
        _chk(
            len(parts) == 3 and bool(parts[2]) and "\\" not in parts[2],
            "Diff invalid",
            "VERIFIER_CONTEXT_DIFF_INVALID",
        )
        try:
            norm = scope.normalize_repository_path(parts[2])
        except ContractError as err:
            raise ContractError("Diff invalid", code="VERIFIER_CONTEXT_DIFF_INVALID") from err
        if parts[:2] == ["-", "-"]:
            bins += 1
        else:
            try:
                adds, dels = adds + int(parts[0]), dels + int(parts[1])
            except ValueError as err:
                raise ContractError("Diff invalid", code="VERIFIER_CONTEXT_DIFF_INVALID") from err
        paths.append(norm)
    paths.sort()
    return paths, {"files": len(paths), "additions": adds, "deletions": dels, "binary_files": bins}


def _acceptance_conditions(frozen_spec: str, task: Mapping[str, object]) -> list[str]:
    if (h := _ACCEPT_HEAD.search(frozen_spec)) is not None:
        nxt = _HEAD.search(frozen_spec, h.end())
        body = frozen_spec[h.end() : nxt.start() if nxt else len(frozen_spec)]
        if conds := [ln.strip().lstrip("-* ").strip() for ln in body.splitlines() if ln.strip()]:
            return list(dict.fromkeys(conds))
    units = task.get("decision_units")
    conds = [
        m.strip()
        for u in (units if isinstance(units, list) else ())
        if isinstance(u, Mapping) and isinstance(u.get("verification_methods"), list)
        for m in u["verification_methods"]
        if isinstance(m, str) and m.strip()
    ]
    return list(dict.fromkeys(conds)) or [
        "Meet the frozen task specification acceptance conditions"
    ]


def build_verifier_context(repository_root: Path, task_id: str) -> dict[str, Any]:
    """Build the minimal immutable context from current, governed task facts."""
    root = repository_root.resolve()
    scope.validate_task_governance_directory(root, task_id)
    for name in ("task.yaml", "events.jsonl", "task.yaml.next", "classification.json"):
        scope.validate_task_governance_path(
            root, task_id, name, allow_missing=True, require_single_link=True
        )
    rec = read_task_record_strict(root, task_id)
    task = rec.task
    current_implementer_actor(rec.events)
    cls = read_task_json(root, task_id, "classification.json", contract_name="classification")
    _chk(isinstance(cls, Mapping), "Bad cls", "VERIFIER_CONTEXT_CLASSIFICATION_INVALID")
    assert isinstance(cls, Mapping)
    units = task.get("decision_units")
    ok_u = isinstance(units, list) and all(isinstance(u, Mapping) for u in units)
    _chk(ok_u, "Task decision units invalid", "VERIFIER_CONTEXT_INVALID")
    assert isinstance(units, list)
    dig, _sync = current_classification_input_digest(task, units, cls, rec.events)
    pol = load_policy_bundle(root)
    ok_cls = (
        cls.get("classification_input_sha256") == dig and cls.get("policy_sha256") == pol.sha256
    )
    _chk(ok_cls, "Classification is stale", "VERIFIER_CONTEXT_CLASSIFICATION_STALE")
    spec, spec_sha = read_spec_digest(
        root, task_id, code="VERIFIER_CONTEXT_SPEC_READ_FAILED", exc_cls=StorageError
    )
    _chk(
        task.get("frozen_spec_sha256") == spec_sha,
        "Frozen spec stale",
        "VERIFIER_CONTEXT_SPEC_STALE",
    )
    fields = ("repository_id", "branch", "base_commit", "subject_commit", "goal")
    allowed_scope = task.get("allowed_scope")
    ok_meta = all(isinstance(task.get(f), str) and str(task[f]).strip() for f in fields)
    ok_sc = isinstance(allowed_scope, list) and all(isinstance(p, str) and p for p in allowed_scope)
    _chk(ok_meta and ok_sc, "Verifier context facts invalid", "VERIFIER_CONTEXT_INVALID")
    assert isinstance(allowed_scope, list)
    uids = [str(u["decision_unit_id"]) for u in units if isinstance(u.get("decision_unit_id"), str)]
    paths, totals = _diff_summary(root, str(task["base_commit"]), str(task["subject_commit"]))
    nv2 = pol.policy_version == "3.2.0"
    lims = (
        [
            "Node V2 requires the complete fixed product suite, exact coverage originals, "
            "five installed mutation pairs and same-verifier finalization.",
            "Node CI and real-target application require separate acceptance.",
        ]
        if nv2
        else ["Acceptance, integration, and targeted mutation execution are owned by Chapter 11."]
    )
    repro = ["python", "-m", "aiflow", "verify", task_id, "--actor", "<verifier>"]
    if nv2:
        repro.extend(
            ["--node-materials", "<materials-sha256>", "--installed-mutations", "<IMUT-id>"]
        )
    ctx: dict[str, Any] = {
        "schema_version": "1.0",
        "task_id": task_id,
        "decision_unit_ids": uids,
        "repository_id": task["repository_id"],
        "branch": task["branch"],
        "base_commit": task["base_commit"],
        "subject_commit": task["subject_commit"],
        "spec_sha256": spec_sha,
        "policy_sha256": pol.sha256,
        "classification_input_sha256": dig,
        "content": {
            "goal": task["goal"],
            "frozen_spec": spec,
            "code_map": {"allowed_scope": sorted(allowed_scope), "changed_paths": paths},
            "diff_summary": totals,
            "acceptance_conditions": _acceptance_conditions(spec, task),
            "known_limitations": lims,
            "reproduce_command": repro,
        },
    }
    ctx["context_sha256"] = context_sha256(ctx)
    validate_verifier_context(ctx)
    return ctx


def _ctx_rel(digest: str) -> Path:
    return Path("verifier-contexts") / f"{digest}.json"


def save_verifier_context(
    repository_root: Path, task_id: str, context: Mapping[str, object]
) -> Path:
    """Store a context once; never replace a digest-addressed artifact."""
    root = repository_root.resolve()
    scope.validate_task_governance_directory(root, task_id)
    validate_verifier_context(context)
    _chk(context.get("task_id") == task_id, "Context mismatch", "VERIFIER_CONTEXT_MISMATCH")
    digest = str(context["context_sha256"])
    _chk(
        _SHA256_RE.fullmatch(digest) is not None,
        "Verifier context is invalid",
        "VERIFIER_CONTEXT_INVALID",
    )
    scope.validate_task_governance_path(
        root,
        task_id,
        "verifier-contexts",
        allow_missing=True,
        expect_dir=True,
        code="VERIFIER_CONTEXT_INVALID",
    )
    path = scope.validate_task_governance_path(
        root,
        task_id,
        "verifier-contexts",
        f"{digest}.json",
        allow_missing=True,
        require_single_link=True,
        code="VERIFIER_CONTEXT_INVALID",
    )
    rel = _ctx_rel(digest)
    if path.exists():
        ex = read_task_json(root, task_id, rel, contract_name="verifier-context")
        ok = isinstance(ex, Mapping) and dict(ex) == dict(context)
        _chk(ok, "Verifier context is immutable", "VERIFIER_CONTEXT_IMMUTABLE")
        assert isinstance(ex, Mapping)
        validate_verifier_context(ex)
        return path
    atomic_write_json(path, dict(context))
    return path


def load_verifier_context(repository_root: Path, task_id: str, digest: str) -> dict[str, Any]:
    """Load one digest-addressed context and enforce filename/content agreement."""
    root = repository_root.resolve()
    scope.validate_task_governance_directory(root, task_id)
    _chk(
        isinstance(digest, str) and _SHA256_RE.fullmatch(digest) is not None,
        "Verifier context is invalid",
        "VERIFIER_CONTEXT_INVALID",
    )
    scope.validate_task_governance_path(
        root,
        task_id,
        "verifier-contexts",
        f"{digest}.json",
        allow_missing=True,
        require_single_link=True,
        code="VERIFIER_CONTEXT_INVALID",
    )
    rel = _ctx_rel(digest)
    val = read_task_json(root, task_id, rel, contract_name="verifier-context")
    _chk(isinstance(val, dict), "Verifier context is invalid", "VERIFIER_CONTEXT_INVALID")
    assert isinstance(val, dict)
    validate_verifier_context(val)
    ok = val.get("task_id") == task_id and val.get("context_sha256") == digest
    _chk(ok, "Verifier context mismatch", "VERIFIER_CONTEXT_MISMATCH")
    return val


def validate_verifier_context_current(
    context: Mapping[str, object], current_context: Mapping[str, object]
) -> None:
    """Reject a valid context when any current binding or minimal content is stale."""
    validate_verifier_context(context)
    validate_verifier_context(current_context)
    ok = context_sha256(context) == context_sha256(current_context)
    _chk(ok, "Verifier context is stale", "VERIFIER_CONTEXT_STALE")
