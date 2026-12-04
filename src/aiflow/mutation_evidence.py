"""Persist and replay the closed Chapter 11.4 mutation-evidence record."""

from __future__ import annotations

import base64
import binascii
import importlib
import json
import os
import re
import secrets
import stat
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path, PureWindowsPath
from threading import Lock
from typing import Any, cast

from aiflow.approval import (
    APPROVAL_MARKER,
    ApprovalContext,
    approval_is_current,
    canonical_action_sha256,
    matching_approval,
    validate_action_file,
)
from aiflow.contracts import ContractValidationError, require_valid_contract
from aiflow.decision_units import parse_decision_units
from aiflow.errors import AiflowError, ContractError
from aiflow.freshness import current_classification_input_digest
from aiflow.git_context import (
    VerificationGitBinding,
    collect_git_context,
    commits_are_ancestral,
    evaluate_verification_git_context,
)
from aiflow.mutation_manifest import (
    CANONICAL_MANIFEST_PATH,
    MutationDeclaration,
    MutationManifest,
    load_mutation_manifest,
)
from aiflow.mutation_materials import (
    bad_fields,
    canonical_json_bytes,
    has_bad_relative_parts,
    is_link_or_reparse_point,
    loaded_engine_matches,
    material_file_matches,
    materials_sha256,
    read_material_git,
    require_closed_dict,
    sha256_bytes,
    subject_materials,
    unique_json_object,
)
from aiflow.mutation_process import ProcessLifecycle, preflight_mutation_runtime
from aiflow.mutation_protocol import REVIEWED_INPUT_SHA256, classify_report, parse_report
from aiflow.mutation_runner import (
    MutationProbe,
    MutationRun,
    MutationRunError,
    _issue_runner_authorization,
    assert_no_checkout_filters,
    detector_environment,
    mutation_bytes,
    run_targeted_mutations,
)
from aiflow.policy import load_policy_bundle
from aiflow.specification import specification_digest
from aiflow.storage import read_task_json, resolve_task_path, task_root
from aiflow.task_service import read_task_record_strict, record_task_event

_RECORD_ID = re.compile(r"^MUTRUN-\d{8}T\d{6}Z-[0-9a-f]{16}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_EVIDENCE_REF = re.compile(
    r"^\.ai/tasks/(?P<task_id>TASK-[0-9]{4,})/logs/"
    r"(?P<record_id>MUTRUN-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{16})/targeted-mutation/evidence\.json$"
)
_MANIFEST_REF = CANONICAL_MANIFEST_PATH.as_posix()
_MAX_ARTIFACT_BYTES = 131072
_MAX_LOG_BYTES = 65536
_REQUIRED_MATERIALS = frozenset(
    {
        *(
            f"src/aiflow/{n}.py"
            for n in (
                "__init__",
                "mutation_evidence",
                "mutation_manifest",
                "mutation_materials",
                "mutation_process",
                "mutation_protocol",
                "mutation_reporter",
                "mutation_runner",
                "process_runner",
            )
        ),
        "tests/conftest.py",
        "tests/integration/test_begin_close_commands.py",
        "tests/fixtures/contracts/valid/evidence-v2.json",
        "pyproject.toml",
        "uv.lock",
    }
)
_V2_MUTATION_ACTION_GLOB = "action-v2-targeted-mutation-*.json"
_V2_MUTATION_ACTION_TYPE = "targeted_mutation_v2"
_ACTION_CONSUMPTION_THREAD_LOCK = Lock()
_DECL_KEYS = (
    "mutation_id",
    "safeguard_id",
    "target",
    "target_symbol",
    "operator",
    "expected_detector",
    "expected_outcome",
)
_LOG_KEYS = frozenset(
    (
        *_DECL_KEYS,
        *"baseline_exit_code mutant_exit_code timed_out duration_ms reason_code "
        "outcome run_reason_code main_tree_unchanged".split(),
    )
)
_V2_LOG_KEYS = _LOG_KEYS | set(
    "baseline_report mutant_report baseline_target_sha256 mutant_target_sha256 "
    "baseline_lifecycle mutant_lifecycle".split()
)
_RECEIPT_UNIQUE_NAMES = (
    "Task|Decision unit|Action type|Action SHA-256|Subject commit|Classification input SHA-256|"
    "Spec SHA-256|Policy SHA-256|Base commit|Expires at|Approval consumed|Reusable|Evidence ref|"
    "Canonical mutation-evidence SHA-256|Started at|Recorded at"
).split("|")


@dataclass(frozen=True)
class MutationEvidenceArtifact:
    record_id: str
    evidence_ref: str
    mutation_evidence_sha256: str
    log_refs: tuple[str, ...]


@dataclass(frozen=True)
class TargetedMutationFacts:
    """Closed V2 facts derived exclusively from one public-loader replay."""

    passed: bool
    reason_code: str | None
    evidence_ref: str | None
    mutation_evidence_sha256: str | None
    manifest_ref: str | None
    results: tuple[Mapping[str, object], ...]


@dataclass(frozen=True)
class HistoricalMutationEvidence:
    """Legacy exit-only observations; never a current attribution or gate fact."""

    record_id: str
    integrity: str
    exit_outcomes: tuple[tuple[str, str], ...]
    exit_codes: tuple[tuple[str, int | None, int | None], ...] = ()


@dataclass(frozen=True)
class MutationActionUse:
    """One consumed mutation action and the bindings rechecked before launch."""

    action_sha256: str
    receipt_path: Path
    action_path: Path
    decision_unit_id: str
    spec_sha256: str
    policy_sha256: str
    base_commit: str
    classification_input_sha256: str
    receipt_device: int
    receipt_inode: int


def _error(message: str, code: str) -> ContractError:
    return ContractError(message, code=code)


_action_error = _error
_canonical_bytes = canonical_json_bytes
_sha256_bytes = sha256_bytes


def _req(cond: bool, code: str, msg: str = "Mutation evidence invalid") -> None:
    if not cond:
        raise ContractError(msg, code=code)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _nonce_hex() -> str:
    return secrets.token_hex(8)


def _utc_text() -> str:
    return _utc_now().isoformat(timespec="seconds").replace("+00:00", "Z")


def _bounded_bytes(path: Path, limit: int) -> bytes:
    try:
        with path.open("rb") as source:
            data = source.read(limit + 1)
        if len(data) > limit:
            raise ValueError("JSON exceeds bound")
        return data
    except (OSError, ValueError) as error:
        raise _error("JSON invalid", "MUTATION_EVIDENCE_LOG_INVALID") from error


def _parse_json(data: bytes) -> dict[str, Any]:
    try:
        val = json.loads(data.decode("utf-8", "strict"), object_pairs_hook=unique_json_object)
    except (ValueError, RecursionError) as error:
        raise _error("JSON invalid", "MUTATION_EVIDENCE_LOG_INVALID") from error
    _req(isinstance(val, dict), "MUTATION_EVIDENCE_LOG_INVALID")
    assert isinstance(val, dict)
    return val


def _read_json(path: Path) -> dict[str, Any]:
    return _parse_json(_bounded_bytes(path, _MAX_ARTIFACT_BYTES))


def _read_hashed_log(path: Path, expected_sha256: object) -> dict[str, Any]:
    """Hash and parse the same bounded byte snapshot, avoiding check/read races."""
    data = _bounded_bytes(path, _MAX_LOG_BYTES)
    _req(
        isinstance(expected_sha256, str) and _sha256_bytes(data) == expected_sha256,
        "MUTATION_EVIDENCE_LOG_INVALID",
    )
    return _parse_json(data)


def _source_sha256(path: Path) -> str:
    try:
        return _sha256_bytes(_bounded_bytes(path, _MAX_LOG_BYTES))
    except ContractError as error:
        raise _error("Input unreadable", "MUTATION_EVIDENCE_INPUT_MISMATCH") from error


def _relative_path(value: str, *, root: Path) -> Path:
    path = Path(value)
    if has_bad_relative_parts(value) or path.is_absolute() or PureWindowsPath(value).is_absolute():
        raise _error("Invalid path", "MUTATION_EVIDENCE_PATH_INVALID")
    lex_root = root.resolve()
    cur = lex_root
    for part in path.parts:
        cur = cur / part
        if cur.is_symlink() or (cur.exists() and is_link_or_reparse_point(cur)):
            raise _error("Path escapes root", "MUTATION_EVIDENCE_PATH_ESCAPE")
    cand = (lex_root / path).resolve()
    try:
        cand.relative_to(lex_root)
    except ValueError as error:
        raise _error("Path escapes root", "MUTATION_EVIDENCE_PATH_ESCAPE") from error
    return cand


def _derive_outcome(
    probe: MutationProbe,
    run: MutationRun,
    decl: MutationDeclaration,
    materials: Mapping[str, bytes],
) -> str:
    if (
        run.reason_code is not None
        or run.main_tree_unchanged is not True
        or probe.reason_code is not None
        or probe.timed_out is not False
    ):
        return "unverified"
    try:
        orig, b_rep, m_rep = materials[decl.target], probe.baseline_report, probe.mutant_report
        b_c, m_c = probe.baseline_exit_code, probe.mutant_exit_code
        b_lc, m_lc = probe.baseline_lifecycle, probe.mutant_lifecycle
        if (
            not isinstance(b_rep, bytes)
            or not isinstance(m_rep, bytes)
            or type(b_c) is not int
            or type(m_c) is not int
            or b_lc is None
            or m_lc is None
            or not b_lc.matches_observation(b_rep, b_c)
            or not m_lc.matches_observation(m_rep, m_c)
        ):
            return "unverified"
        orig.decode("utf-8", "strict")
        if b"\r" in orig or b"\x00" in orig:
            return "unverified"
        matching = [
            d
            for d in (orig, orig.replace(b"\n", b"\r\n"))
            if _sha256_bytes(d) == probe.baseline_target_sha256
        ]
        if not matching:
            return "unverified"
        b_sha = _sha256_bytes(matching[0])
        m_sha = _sha256_bytes(mutation_bytes(decl, matching[0]))
        if probe.mutant_target_sha256 != m_sha:
            return "unverified"
        b_p = parse_report(b_rep, probe.mutation_id, b_sha)
        m_p = parse_report(m_rep, probe.mutation_id, m_sha)
        if (
            classify_report(
                b_p,
                mutation_id=probe.mutation_id,
                target_sha256=b_sha,
                exit_code=b_c,
                baseline=True,
            )
            != "passed"
        ):
            return "unverified"
        out = classify_report(
            m_p, mutation_id=probe.mutation_id, target_sha256=m_sha, exit_code=m_c, baseline=False
        )
        return out if out in {"killed", "survived"} else "unverified"
    except (KeyError, ValueError, TypeError, UnicodeError, MutationRunError):
        return "unverified"


def _safe_report(data: bytes | None, mutation_id: str, digest: str | None) -> str | None:
    """Persist only reports accepted by the closed protocol, never arbitrary output."""
    if data is None or digest is None:
        return None
    try:
        parse_report(data, mutation_id, digest)
    except (TypeError, ValueError):
        return None
    return base64.b64encode(data).decode("ascii")


def _decode_report(value: object) -> bytes | None:
    if value is None:
        return None
    _req(isinstance(value, str) and len(value) <= 21848, "MUTATION_EVIDENCE_LOG_INVALID")
    assert isinstance(value, str)
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as error:
        raise _error("Report invalid", "MUTATION_EVIDENCE_LOG_INVALID") from error
    _req(
        len(data) <= 16384 and base64.b64encode(data).decode("ascii") == value,
        "MUTATION_EVIDENCE_LOG_INVALID",
    )
    return data


def _decode_lifecycle(value: object) -> ProcessLifecycle | None:
    if value is None:
        return None
    names = {f.name for f in fields(ProcessLifecycle)}
    lc = require_closed_dict(
        value, names, lambda: _error("Lifecycle invalid", "MUTATION_EVIDENCE_LOG_INVALID")
    )
    bad = bad_fields(
        lc, bools=names - {"returncode", "report_sha256"}, patterns=((("report_sha256",), _SHA256),)
    )
    if bad or type(lc["returncode"]) is not int:
        raise _error("Lifecycle invalid", "MUTATION_EVIDENCE_LOG_INVALID")
    return ProcessLifecycle(**lc)


def _validate_bindings(
    root: Path, task_id: str, subject: str
) -> tuple[dict[str, Any], dict[str, Any], str]:
    try:
        record = read_task_record_strict(root, task_id)
    except Exception as error:
        raise _error("Bindings stale", "MUTATION_EVIDENCE_BINDING_STALE") from error
    t = record.task
    _req(
        t.get("subject_commit") == subject and _COMMIT.fullmatch(subject) is not None,
        "MUTATION_EVIDENCE_SUBJECT_INVALID",
    )
    scope = t.get("allowed_scope")
    if (
        not isinstance(scope, list)
        or not all(isinstance(p, str) for p in scope)
        or bad_fields(t, strs=("repository_id", "branch", "base_commit"))
    ):
        raise _error("Bindings stale", "MUTATION_EVIDENCE_BINDING_STALE")
    try:
        bind = VerificationGitBinding(
            str(t["repository_id"]), str(t["branch"]), str(t["base_commit"]), subject
        )
        g = evaluate_verification_git_context(
            root, task_id=task_id, allowed_scope=tuple(scope), binding=bind, mode="final"
        )
    except (AiflowError, OSError, UnicodeError) as error:
        raise _error("Subject unresolved", "MUTATION_EVIDENCE_SUBJECT_INVALID") from error
    git_ok = (
        g.gate_eligible
        and g.subject_commit == subject
        and g.committed_scope.passed
        and g.attestation_scope.passed
        and g.worktree_scope.passed
    )
    _req(
        git_ok
        and commits_are_ancestral(
            root,
            base_commit=str(t["base_commit"]),
            subject_commit=subject,
            head_commit=g.attestation_head,
        ),
        "MUTATION_EVIDENCE_BINDING_STALE",
    )
    try:
        spec = resolve_task_path(root, task_id, "spec.md").read_text(encoding="utf-8")
        cls = read_task_json(root, task_id, "classification.json", contract_name="classification")
        bundle = load_policy_bundle(root)
        in_dig, synced = current_classification_input_digest(
            t, t.get("decision_units", []), cls if isinstance(cls, Mapping) else {}, record.events
        )
    except (AiflowError, OSError, UnicodeError, KeyError, TypeError, ValueError) as error:
        raise _error("Bindings stale", "MUTATION_EVIDENCE_BINDING_STALE") from error
    _req(
        isinstance(cls, dict) and t.get("frozen_spec_sha256") == specification_digest(spec),
        "MUTATION_EVIDENCE_BINDING_STALE",
    )
    assert isinstance(cls, dict)
    _req(
        cls.get("base_commit") == t.get("base_commit")
        and cls.get("policy_sha256") == bundle.sha256
        and cls.get("classification_input_sha256") == in_dig
        and (cls.get("subject_commit") == subject or synced)
        and not bad_fields(cls, patterns=((("classification_input_sha256",), _SHA256),)),
        "MUTATION_EVIDENCE_BINDING_STALE",
    )
    return t, cls, bundle.sha256


def _action_approvals(root: Path, task_id: str) -> tuple[Mapping[str, object], ...]:
    value = read_task_json(root, task_id, "approvals.json")
    _req(isinstance(value, list), "ACTION_APPROVAL_INVALID")
    assert isinstance(value, list)
    for item in value:
        _req(isinstance(item, dict), "ACTION_APPROVAL_INVALID")
        try:
            require_valid_contract("approval", item)
        except ContractError as error:
            raise _action_error("Approval invalid", "ACTION_APPROVAL_INVALID") from error
    return tuple(value)


def _is_consumed_action_event(event: Mapping[str, Any]) -> bool:
    p = event.get("payload")
    return (
        event.get("event_type") == "approval_recorded"
        and isinstance(p, Mapping)
        and p.get("approval_type") == "action"
        and p.get("action_status") == "consumed"
    )


def _used_action_digests(root: Path, task_id: str) -> Mapping[str, tuple[str, int, int]]:
    """Return action digests and receipt identities from append-only task history."""
    try:
        record = read_task_record_strict(root, task_id)
    except AiflowError as error:
        raise _action_error("History invalid", "ACTION_APPROVAL_INVALID") from error
    consumed: dict[str, tuple[str, int, int]] = {}
    for event in record.events:
        if not _is_consumed_action_event(event):
            continue
        p = event["payload"]
        d = p.get("action_sha256")
        bad = bad_fields(
            p,
            ints=("receipt_device", "receipt_inode"),
            strs=("receipt_ref",),
            patterns=((("action_sha256",), _SHA256),),
        )
        _req(not bad and d not in consumed, "ACTION_APPROVAL_INVALID")
        assert isinstance(d, str)
        consumed[d] = (str(p["receipt_ref"]), int(p["receipt_device"]), int(p["receipt_inode"]))
    return consumed


def _require_no_pending_approval(root: Path, task_id: str) -> None:
    try:
        (resolve_task_path(root, task_id) / APPROVAL_MARKER).lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise _action_error("Pending approval check failed", "ACTION_APPROVAL_PENDING") from error
    raise _action_error("Approval pending", "ACTION_APPROVAL_PENDING")


def _flock(descriptor: int, lock: bool) -> None:
    if os.name == "nt":
        msvcrt = importlib.import_module("msvcrt")
        os.lseek(descriptor, 0, os.SEEK_SET)
        mode = getattr(msvcrt, "LK_LOCK" if lock else "LK_UNLCK")
        getattr(msvcrt, "locking")(descriptor, mode, 1)
        return
    fcntl = importlib.import_module("fcntl")
    fcntl.flock(descriptor, fcntl.LOCK_EX if lock else fcntl.LOCK_UN)


def _lock_descriptor(descriptor: int) -> None:
    _flock(descriptor, True)


def _unlock_descriptor(descriptor: int) -> None:
    _flock(descriptor, False)


@contextmanager
def _locked_action_consumption(root: Path, task_id: str) -> Iterator[None]:
    """Serialize the check-and-record reservation for one task across processes."""
    descriptor: int | None = None
    locked = False
    try:
        with _ACTION_CONSUMPTION_THREAD_LOCK:
            lock_dir = resolve_task_path(root, task_id, "logs")
            lock_dir.mkdir(exist_ok=True)
            descriptor = os.open(
                lock_dir / "action-consumption.lock", os.O_CREAT | os.O_RDWR, 0o600
            )
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
                os.fsync(descriptor)
            _lock_descriptor(descriptor)
            locked = True
            yield
    except OSError as error:
        raise _action_error("Lock failed", "ACTION_RECEIPT_WRITE_FAILED") from error
    finally:
        if descriptor is not None:
            try:
                if locked:
                    _unlock_descriptor(descriptor)
            finally:
                os.close(descriptor)


def _require_action_task_facts(
    root: Path, task_id: str, subject: str, task: Mapping[str, object], cls: Mapping[str, object]
) -> Mapping[str, Mapping[str, object]]:
    _req(task.get("current_state") == "VERIFYING", "ACTION_STATE_INVALID")
    _req(task.get("subject_commit") == subject, "ACTION_SUBJECT_MISMATCH")
    _req(cls.get("effective_verification_level") == "V2", "ACTION_LEVEL_INVALID")
    prefix = f".ai/tasks/{task_id}/"
    dirty = any(
        p != prefix[:-1] and not p.startswith(prefix) for p in collect_git_context(root).dirty_paths
    )
    _req(not dirty, "ACTION_BINDING_STALE")
    return {str(u["decision_unit_id"]): u for u in parse_decision_units(task)}


def _approval_ctx(
    task_id: str,
    unit_id: str,
    task: Mapping[str, object],
    policy_sha: str,
    subject: str,
    digest: str | None = None,
) -> ApprovalContext:
    return ApprovalContext(
        task_id,
        unit_id,
        str(task["current_state"]),
        str(task["frozen_spec_sha256"]),
        policy_sha,
        str(task["base_commit"]),
        subject,
        digest,
    )


def _require_current_spec_approvals(
    task_id: str,
    task: Mapping[str, object],
    cls: Mapping[str, object],
    approvals: tuple[Mapping[str, object], ...],
    *,
    policy_sha256: str,
) -> None:
    entries = cls.get("classifications")
    for entry in entries if isinstance(entries, list) else ():
        if isinstance(entry, Mapping) and entry.get("route") == "REVIEW":
            ctx = _approval_ctx(
                task_id,
                str(entry["decision_unit_id"]),
                task,
                policy_sha256,
                str(task["subject_commit"]),
            )
            _req(
                matching_approval(approvals, approval_type="spec", context=ctx) is not None,
                "ACTION_APPROVAL_INVALID",
            )


def _unit_supports_targeted_mutation(unit: Mapping[str, object] | None) -> bool:
    if unit is None:
        return False
    perms, verif = unit.get("permission_requirements"), unit.get("verification_requirements")
    return (
        isinstance(perms, list)
        and "action_approval" in perms
        and isinstance(verif, Mapping)
        and verif.get("targeted_mutation_required") is True
    )


def _action_matches_bindings(
    action: Mapping[str, object],
    task_id: str,
    cls_sha: object,
    units: Mapping[str, Mapping[str, object]],
    expected_unit_id: str | None = None,
) -> bool:
    uid = action.get("decision_unit_id")
    return (
        isinstance(uid, str)
        and (expected_unit_id is None or uid == expected_unit_id)
        and _unit_supports_targeted_mutation(units.get(uid))
        and action.get("classification_input_sha256") == cls_sha
        and action.get("action_type") == _V2_MUTATION_ACTION_TYPE
        and action.get("target") == task_id
    )


def _normalized_current_action(
    path: Path,
    root: Path,
    task_id: str,
    subject: str,
    cls_sha: str,
    units: Mapping[str, Mapping[str, object]],
) -> tuple[Mapping[str, object], str]:
    _req(
        path.parent == resolve_task_path(root, task_id) and not path.is_symlink(),
        "ACTION_FILE_INVALID",
    )
    raw = read_task_json(root, task_id, path.name)
    _req(isinstance(raw, Mapping), "ACTION_FILE_INVALID")
    assert isinstance(raw, Mapping)
    action = validate_action_file(raw, subject_commit=subject, now=_utc_text())
    _req(_action_matches_bindings(action, task_id, cls_sha, units), "ACTION_FILE_INVALID")
    return action, str(action["decision_unit_id"])


def select_task_action(
    root: Path,
    task_id: str,
    subject_commit: str,
    glob_pattern: str,
    *,
    read_raw: Callable[[Path], object],
    normalize: Callable[[Path], Mapping[str, object]],
    context_for: Callable[[Mapping[str, object]], ApprovalContext],
    markers_for: Callable[[str], Iterable[Path]],
    expected_classification_sha256: str | None = None,
) -> tuple[str, Path, Mapping[str, object], Mapping[str, object]]:
    """Select the unique unconsumed approved action matching current bindings."""
    _require_no_pending_approval(root, task_id)
    approvals, used = _action_approvals(root, task_id), _used_action_digests(root, task_id)
    try:
        paths = tuple(sorted(resolve_task_path(root, task_id).glob(glob_pattern)))
    except OSError as error:
        raise _action_error("Action inventory unavailable", "ACTION_FILE_INVALID") from error
    approved: list[tuple[str, Path, Mapping[str, object], Mapping[str, object]]] = []
    spent, stale_cls = False, False
    for path in paths:
        raw = read_raw(path)
        _req(
            isinstance(raw, Mapping) and isinstance(raw.get("subject_commit"), str),
            "ACTION_FILE_INVALID",
        )
        assert isinstance(raw, Mapping)
        if raw["subject_commit"] != subject_commit:
            continue
        if (
            expected_classification_sha256 is not None
            and raw.get("classification_input_sha256") != expected_classification_sha256
        ):
            stale_cls = True
            continue
        try:
            action = normalize(path)
        except ContractError as error:
            if error.code == "ACTION_APPROVAL_EXPIRED":
                continue
            raise
        digest = canonical_action_sha256(action)
        approval = matching_approval(approvals, approval_type="action", context=context_for(action))
        if approval is None:
            continue
        if digest in used or any(os.path.lexists(m) for m in markers_for(digest)):
            spent = True
        else:
            approved.append((digest, path, action, approval))
    _req(len(approved) <= 1, "ACTION_APPROVAL_AMBIGUOUS")
    if not approved:
        code = (
            "ACTION_APPROVAL_USED"
            if spent
            else ("ACTION_CLASSIFICATION_MISMATCH" if stale_cls else "ACTION_APPROVAL_REQUIRED")
        )
        raise _action_error("Action approval missing or stale", code)
    return approved[0]


def _current_targeted_mutation_action(
    root: Path,
    task_id: str,
    subject: str,
    task: Mapping[str, object],
    cls: Mapping[str, object],
    policy_sha: str,
) -> tuple[str, Mapping[str, object], Path, str]:
    units = _require_action_task_facts(root, task_id, subject, task, cls)
    _require_current_spec_approvals(
        task_id, task, cls, _action_approvals(root, task_id), policy_sha256=policy_sha
    )
    c_sha = cls.get("classification_input_sha256")
    _req(
        isinstance(c_sha, str) and _SHA256.fullmatch(c_sha) is not None,
        "ACTION_CLASSIFICATION_MISMATCH",
    )
    assert isinstance(c_sha, str)
    digest, path, action, _app = select_task_action(
        root,
        task_id,
        subject,
        _V2_MUTATION_ACTION_GLOB,
        read_raw=lambda p: read_task_json(root, task_id, p.name),
        normalize=lambda p: _normalized_current_action(p, root, task_id, subject, c_sha, units)[0],
        context_for=lambda a: _approval_ctx(
            task_id,
            str(a["decision_unit_id"]),
            task,
            policy_sha,
            subject,
            canonical_action_sha256(a),
        ),
        markers_for=lambda d: (resolve_task_path(root, task_id, f"action-use-{d}.md"),),
        expected_classification_sha256=c_sha,
    )
    return digest, action, path, str(action["decision_unit_id"])


def _receipt_binding_lines(
    tid: str,
    uid: str,
    dig: str,
    sub: str,
    c_sha: object,
    s_sha: object,
    p_sha: str,
    b_sha: object,
    exp: object,
) -> tuple[str, ...]:
    rows = (
        ("Task", tid),
        ("Decision unit", uid),
        ("Action type", _V2_MUTATION_ACTION_TYPE),
        ("Action SHA-256", dig),
        ("Subject commit", sub),
        ("Classification input SHA-256", c_sha),
        ("Spec SHA-256", s_sha),
        ("Policy SHA-256", p_sha),
        ("Base commit", b_sha),
        ("Expires at", exp),
        ("Approval consumed", "true"),
        ("Reusable", "false"),
    )
    return tuple(f"- {k}: `{v}`" for k, v in rows)


def _launch_claim_payload(
    tid: str, dig: str, sub: str, ref: str, dev: int, ino: int, at: str
) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "task_id": tid,
        "action_sha256": dig,
        "subject_commit": sub,
        "receipt_ref": ref,
        "receipt_device": dev,
        "receipt_inode": ino,
        "claimed_at": at,
        "single_use": True,
    }


def _consume_targeted_mutation_action(
    root: Path,
    task_id: str,
    sub: str,
    task: Mapping[str, object],
    cls: Mapping[str, object],
    policy_sha: str,
    *,
    check_inputs: Callable[[], None] | None = None,
) -> MutationActionUse:
    _current_targeted_mutation_action(root, task_id, sub, task, cls, policy_sha)
    if check_inputs is not None:
        check_inputs()
    with _locked_action_consumption(root, task_id):
        if check_inputs is not None:
            check_inputs()
        dig, act, a_path, uid = _current_targeted_mutation_action(
            root, task_id, sub, task, cls, policy_sha
        )
        receipt = resolve_task_path(root, task_id, f"action-use-{dig}.md")
        c_sha, s_sha, b_sha = (
            cls["classification_input_sha256"],
            task["frozen_spec_sha256"],
            task["base_commit"],
        )
        binds = _receipt_binding_lines(
            task_id, uid, dig, sub, c_sha, s_sha, policy_sha, b_sha, act["expires_at"]
        )
        tail = (
            "Creation of this receipt precedes the fixed runner invocation. Launch, failure, "
            "or interruption consumes the approval; no retry or deletion is authorized."
        )
        content = "\n".join(
            [
                f"# {task_id} V2 targeted mutation action use",
                "",
                *binds[:9],
                "- Status: `started`",
                f"- Started at: `{_utc_text()}`",
                *binds[9:],
                "",
                tail,
                "",
            ]
        )
        try:
            with receipt.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
                st = os.fstat(stream.fileno())
        except FileExistsError as error:
            raise _action_error("Action approval used", "ACTION_APPROVAL_USED") from error
        except OSError as error:
            raise _action_error("Receipt write failed", "ACTION_RECEIPT_WRITE_FAILED") from error
        try:
            payload = {
                "approval_type": "action",
                "action_status": "consumed",
                "action_sha256": dig,
                "decision_unit_id": uid,
                "subject_commit": sub,
                "classification_input_sha256": c_sha,
                "receipt_ref": receipt.relative_to(root).as_posix(),
                "receipt_device": st.st_dev,
                "receipt_inode": st.st_ino,
            }
            record_task_event(
                root,
                task_id,
                event_type="approval_recorded",
                actor="aiflow-targeted-mutation-recorder",
                payload=payload,
            )
        except AiflowError as error:
            raise _action_error("Event write failed", "ACTION_RECEIPT_WRITE_FAILED") from error
    return MutationActionUse(
        dig,
        receipt,
        a_path,
        uid,
        str(s_sha),
        policy_sha,
        str(b_sha),
        str(c_sha),
        st.st_dev,
        st.st_ino,
    )


def _revalidate_targeted_mutation_action(
    root: Path, task_id: str, sub: str, use: MutationActionUse
) -> tuple[dict[str, Any], dict[str, Any], str]:
    _require_no_pending_approval(root, task_id)
    task, cls, p_sha = _validate_bindings(root, task_id, sub)
    units = _require_action_task_facts(root, task_id, sub, task, cls)
    try:
        st, ref = (
            use.receipt_path.stat(follow_symlinks=False),
            use.receipt_path.relative_to(root).as_posix(),
        )
    except (OSError, ValueError) as error:
        raise _action_error("Action changed", "ACTION_BINDING_STALE") from error
    consumed = _used_action_digests(root, task_id).get(use.action_sha256)
    _req(
        task.get("frozen_spec_sha256") == use.spec_sha256
        and task.get("base_commit") == use.base_commit
        and p_sha == use.policy_sha256
        and cls.get("classification_input_sha256") == use.classification_input_sha256
        and stat.S_ISREG(st.st_mode)
        and (st.st_dev, st.st_ino) == (use.receipt_device, use.receipt_inode)
        and consumed == (ref, use.receipt_device, use.receipt_inode),
        "ACTION_BINDING_STALE",
    )
    action, uid = _normalized_current_action(
        use.action_path, root, task_id, sub, use.classification_input_sha256, units
    )
    _req(
        uid == use.decision_unit_id and canonical_action_sha256(action) == use.action_sha256,
        "ACTION_BINDING_STALE",
    )
    approvals = _action_approvals(root, task_id)
    _require_current_spec_approvals(task_id, task, cls, approvals, policy_sha256=p_sha)
    ctx = _approval_ctx(task_id, uid, task, use.policy_sha256, sub, use.action_sha256)
    _req(
        matching_approval(approvals, approval_type="action", context=ctx) is not None,
        "ACTION_APPROVAL_INVALID",
    )
    return task, cls, p_sha


def _complete_targeted_mutation_action(
    action_use: MutationActionUse, artifact: MutationEvidenceArtifact
) -> None:
    content = (
        "\n## Result\n\n- Status: `recorded`\n"
        f"- Evidence ref: `{artifact.evidence_ref}`\n"
        f"- Canonical mutation-evidence SHA-256: `{artifact.mutation_evidence_sha256}`\n"
        f"- Recorded at: `{_utc_text()}`\n"
    )
    descriptor: int | None = None
    try:
        descriptor = os.open(
            action_use.receipt_path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        )
        d_stat, p_stat = os.fstat(descriptor), action_use.receipt_path.stat(follow_symlinks=False)
        bad_id = any(
            not stat.S_ISREG(s.st_mode)
            or (s.st_dev, s.st_ino) != (action_use.receipt_device, action_use.receipt_inode)
            for s in (d_stat, p_stat)
        )
        if bad_id:
            raise OSError("receipt identity changed")
        with os.fdopen(descriptor, "a", encoding="utf-8", newline="\n") as stream:
            descriptor = None
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as error:
        raise _action_error("Receipt append failed", "ACTION_RECEIPT_WRITE_FAILED") from error
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _authorize_targeted_mutation_runner_launch(
    repository_root: Path,
    task_id: str,
    subject_commit: str,
    *,
    action_sha256: str,
    receipt_path: Path,
    action_path: Path,
    decision_unit_id: str,
    spec_sha256: str,
    policy_sha256: str,
    base_commit: str,
    classification_input_sha256: str,
    receipt_device: int,
    receipt_inode: int,
) -> None:
    """Independently replay authority and reserve the sole runner launch."""
    root = Path(repository_root).resolve()
    _req(
        receipt_path == resolve_task_path(root, task_id, f"action-use-{action_sha256}.md")
        and action_path.parent == resolve_task_path(root, task_id),
        "ACTION_BINDING_STALE",
    )
    use = MutationActionUse(
        action_sha256,
        receipt_path,
        action_path,
        decision_unit_id,
        spec_sha256,
        policy_sha256,
        base_commit,
        classification_input_sha256,
        receipt_device,
        receipt_inode,
    )
    _revalidate_targeted_mutation_action(root, task_id, subject_commit, use)
    claim_dir = resolve_task_path(root, task_id, "logs")
    claim = claim_dir / f"action-launch-{action_sha256}.json"
    payload = _launch_claim_payload(
        task_id,
        action_sha256,
        subject_commit,
        receipt_path.relative_to(root).as_posix(),
        receipt_device,
        receipt_inode,
        _utc_text(),
    )
    try:
        claim_dir.mkdir(exist_ok=True)
        with claim.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as error:
        raise _action_error("Launch already claimed", "ACTION_APPROVAL_USED") from error
    except OSError as error:
        raise _action_error("Launch claim failed", "ACTION_RECEIPT_WRITE_FAILED") from error


def _reserve_record_root(root: Path, task_id: str, now: datetime) -> tuple[str, Path]:
    try:
        if (task_root(root) / task_id / "logs").is_symlink():
            raise _error("Log root invalid", "MUTATION_EVIDENCE_PATH_INVALID")
        logs = resolve_task_path(root, task_id, "logs")
    except AiflowError as error:
        raise _error(
            "Log root escapes task",
            error.code
            if error.code == "MUTATION_EVIDENCE_PATH_INVALID"
            else "MUTATION_EVIDENCE_PATH_ESCAPE",
        ) from error
    try:
        logs.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise _error("Log root prepare failed", "MUTATION_EVIDENCE_ID_FAILED") from error
    _req(not logs.is_symlink(), "MUTATION_EVIDENCE_PATH_INVALID")
    _req(now.tzinfo is not None and now.utcoffset() is not None, "MUTATION_EVIDENCE_ID_FAILED")
    try:
        stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    except (OverflowError, ValueError) as error:
        raise _error("Clock invalid", "MUTATION_EVIDENCE_ID_FAILED") from error
    for _ in range(3):
        rid = f"MUTRUN-{stamp}-{_nonce_hex()}"
        _req(_RECORD_ID.fullmatch(rid) is not None, "MUTATION_EVIDENCE_ID_FAILED")
        target = logs / rid
        try:
            target.mkdir(exist_ok=False)
        except FileExistsError:
            continue
        except OSError as error:
            raise _error("Record reserve failed", "MUTATION_EVIDENCE_ID_FAILED") from error
        _req(
            not target.is_symlink() and target.resolve().parent == logs.resolve(),
            "MUTATION_EVIDENCE_PATH_ESCAPE",
        )
        return rid, target
    raise _error("Record already exists", "MUTATION_EVIDENCE_IMMUTABLE_CONFLICT")


def _write_new_json(path: Path, value: Mapping[str, object]) -> None:
    """Create one JSON file without replacing a historical artifact."""
    temp: Path | None = None
    try:
        payload = (
            json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8") + b"\n"
        )
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        temp = Path(name)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp, path)
        except FileExistsError as error:
            raise _error("Target exists", "MUTATION_EVIDENCE_IMMUTABLE_CONFLICT") from error
    except (OSError, TypeError, ValueError) as error:
        raise _error("Write failed", "MUTATION_EVIDENCE_WRITE_FAILED") from error
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def _load_manifest(root: Path) -> MutationManifest:
    try:
        return load_mutation_manifest(root)
    except (OSError, UnicodeError, ContractError, ValueError) as error:
        raise _error("Manifest invalid", "MUTATION_EVIDENCE_INPUT_MISMATCH") from error


def _record_time_matches(record_id: str, generated_at: object) -> bool:
    if not isinstance(generated_at, str) or _RECORD_ID.fullmatch(record_id) is None:
        return False
    d, t = record_id[7:15], record_id[16:22]
    return generated_at == f"{d[:4]}-{d[4:6]}-{d[6:8]}T{t[:2]}:{t[2:4]}:{t[4:6]}Z"


def _validate_run(manifest: MutationManifest, run: MutationRun, subject: str) -> None:
    _req(
        isinstance(run, MutationRun)
        and all(isinstance(p, MutationProbe) for p in getattr(run, "probes", ()))
        and run.manifest_id == manifest.manifest_id
        and run.subject_commit == subject
        and len(run.probes) == len(manifest.mutations)
        and tuple(p.mutation_id for p in run.probes)
        == tuple(m.mutation_id for m in manifest.mutations),
        "MUTATION_EVIDENCE_INPUT_MISMATCH",
    )


def _declaration_dict(declaration: MutationDeclaration) -> dict[str, object]:
    return {key: getattr(declaration, key) for key in _DECL_KEYS}


def _evidence_bindings(
    task_id: str, task: Mapping[str, Any], cls: Mapping[str, Any], policy_sha: str
) -> dict[str, object]:
    return {
        "task_id": task_id,
        "repository_id": task["repository_id"],
        "branch": task["branch"],
        "base_commit": task["base_commit"],
        "spec_sha256": task["frozen_spec_sha256"],
        "policy_sha256": policy_sha,
        "classification_input_sha256": cls["classification_input_sha256"],
    }


def _manifest_bindings(manifest: MutationManifest, mats: Mapping[str, bytes]) -> dict[str, object]:
    return {
        "manifest_id": manifest.manifest_id,
        "manifest_ref": _MANIFEST_REF,
        "manifest_sha256": _sha256_bytes(mats[_MANIFEST_REF]),
        "runner_source_sha256": _sha256_bytes(mats["src/aiflow/mutation_runner.py"]),
    }


def _validate_evidence_contract(value: object) -> None:
    try:
        require_valid_contract("mutation-evidence", value)
    except ContractValidationError:
        raise
    except KeyError as error:
        raise _error("Evidence semantics invalid", "MUTATION_EVIDENCE_SEMANTICS_INVALID") from error


def _opt_sha(value: object) -> str | None:
    return value if isinstance(value, str) and _SHA256.fullmatch(value) else None


def _make_artifact(
    root: Path,
    task_id: str,
    subject_commit: str,
    *,
    run: MutationRun,
    now: datetime,
    record_id: str,
    record_root: Path,
    task: Mapping[str, Any],
    classification: Mapping[str, Any],
    policy_sha: str,
    manifest: MutationManifest,
    manifest_sha: str,
    runner_sha: str,
    subject_materials_sha256: str,
) -> MutationEvidenceArtifact:
    _req(now.tzinfo is not None and now.utcoffset() is not None, "MUTATION_EVIDENCE_ID_FAILED")
    gen_at = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    exp_root = _relative_path(f".ai/tasks/{task_id}/logs/{record_id}", root=root)
    _req(
        _record_time_matches(record_id, gen_at)
        and record_root.is_dir()
        and not record_root.is_symlink()
        and record_root.resolve() == exp_root,
        "MUTATION_EVIDENCE_PATH_INVALID",
    )
    _validate_run(manifest, run, subject_commit)
    mats = subject_materials(root, subject_commit)
    _req(materials_sha256(mats) == subject_materials_sha256, "MUTATION_EVIDENCE_INPUT_MISMATCH")
    ev_dir, log_dir = record_root / "targeted-mutation", record_root / "targeted-mutation/logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as error:
        raise _error("Target exists", "MUTATION_EVIDENCE_IMMUTABLE_CONFLICT") from error
    except OSError as error:
        raise _error("Write failed", "MUTATION_EVIDENCE_WRITE_FAILED") from error
    results, log_refs, r_root = [], [], root.resolve()
    for decl, p in zip(manifest.mutations, run.probes, strict=True):
        outcome = _derive_outcome(p, run, decl, mats)
        for code in (p.reason_code, run.reason_code):
            _req(
                code is None
                or (
                    isinstance(code, str)
                    and re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code) is not None
                ),
                "MUTATION_EVIDENCE_INPUT_MISMATCH",
            )
        common: dict[str, object] = {
            **_declaration_dict(decl),
            "baseline_exit_code": p.baseline_exit_code,
            "mutant_exit_code": p.mutant_exit_code,
            "timed_out": p.timed_out,
            "duration_ms": p.duration_ms,
            "reason_code": p.reason_code,
            "outcome": outcome,
        }
        log: dict[str, object] = {
            **common,
            "run_reason_code": run.reason_code,
            "main_tree_unchanged": run.main_tree_unchanged,
            "baseline_report": _safe_report(
                p.baseline_report, p.mutation_id, p.baseline_target_sha256
            ),
            "mutant_report": _safe_report(p.mutant_report, p.mutation_id, p.mutant_target_sha256),
            "baseline_target_sha256": _opt_sha(p.baseline_target_sha256),
            "mutant_target_sha256": _opt_sha(p.mutant_target_sha256),
            "baseline_lifecycle": asdict(p.baseline_lifecycle) if p.baseline_lifecycle else None,
            "mutant_lifecycle": asdict(p.mutant_lifecycle) if p.mutant_lifecycle else None,
        }
        _decode_lifecycle(log["baseline_lifecycle"])
        _decode_lifecycle(log["mutant_lifecycle"])
        _req(set(log) == _V2_LOG_KEYS, "MUTATION_EVIDENCE_LOG_INVALID")
        log_path = log_dir / f"{p.mutation_id}.json"
        _write_new_json(log_path, log)
        log_ref = log_path.relative_to(r_root).as_posix()
        log_refs.append(log_ref)
        results.append({**common, "log_ref": log_ref, "log_sha256": _source_sha256(log_path)})
    evidence: dict[str, object] = {
        "schema_version": "2.0",
        "subject_materials_sha256": subject_materials_sha256,
        "record_id": record_id,
        "subject_commit": subject_commit,
        **_evidence_bindings(task_id, task, classification, policy_sha),
        "manifest_id": manifest.manifest_id,
        "manifest_ref": _MANIFEST_REF,
        "manifest_sha256": manifest_sha,
        "runner_source_sha256": runner_sha,
        "generated_at": gen_at,
        "main_tree_unchanged": run.main_tree_unchanged,
        "run_reason_code": run.reason_code,
        "results": results,
        "uncovered_mutation_ids": [r["mutation_id"] for r in results if r["outcome"] != "killed"],
    }
    evidence["mutation_evidence_sha256"] = _sha256_bytes(_canonical_bytes(evidence))
    _validate_evidence_contract(evidence)
    ev_path = ev_dir / "evidence.json"
    _write_new_json(ev_path, evidence)
    return MutationEvidenceArtifact(
        record_id,
        ev_path.relative_to(r_root).as_posix(),
        str(evidence["mutation_evidence_sha256"]),
        tuple(log_refs),
    )


def _reviewed_materials_match(materials: Mapping[str, bytes]) -> bool:
    return _REQUIRED_MATERIALS.issubset(materials) and all(
        name in materials and _sha256_bytes(materials[name]) == digest
        for name, digest in REVIEWED_INPUT_SHA256.items()
    )


def _preflight_targeted_mutation(
    root: Path, subject: str, materials: Mapping[str, bytes], exercise_runtime: bool
) -> None:
    """Reject unsupported runtime or engine identity before consuming authorization."""
    try:
        if (
            sys.platform != "win32"
            or sys.version_info[:2] != (3, 11)
            or metadata.version("pytest") != "9.1.1"
            or not _reviewed_materials_match(materials)
            or not all(material_file_matches(root, n, c) for n, c in materials.items())
            or not loaded_engine_matches(root, materials)
        ):
            raise ValueError("unsupported runtime or source")
        with tempfile.TemporaryDirectory(prefix="aiflow-mutation-hooks-") as hooks:
            assert_no_checkout_filters(root, Path(hooks), subject, tuple(sorted(materials)))
            if exercise_runtime:
                preflight_mutation_runtime(root, detector_environment(root, Path(hooks)))
    except (OSError, ValueError, MutationRunError, metadata.PackageNotFoundError) as error:
        raise _error("Preflight failed", "MUTATION_EVIDENCE_INPUT_MISMATCH") from error


def record_targeted_mutation_evidence(
    repository_root: Path, task_id: str, subject_commit: str
) -> MutationEvidenceArtifact:
    """Run the fixed runner once and persist a new immutable evidence record."""
    root = Path(repository_root).resolve()
    task, cls, policy_sha = _validate_bindings(root, task_id, subject_commit)
    prepared: tuple[MutationManifest, str, str, str] | None = None

    def check_inputs() -> None:
        nonlocal prepared
        _req(
            _validate_bindings(root, task_id, subject_commit) == (task, cls, policy_sha),
            "MUTATION_EVIDENCE_BINDING_STALE",
        )
        manifest, mats = _load_manifest(root), subject_materials(root, subject_commit)
        try:
            cur = (
                manifest,
                _sha256_bytes(mats[_MANIFEST_REF]),
                _sha256_bytes(mats["src/aiflow/mutation_runner.py"]),
                materials_sha256(mats),
            )
        except KeyError as error:
            raise _error("Materials incomplete", "MUTATION_EVIDENCE_INPUT_MISMATCH") from error
        _req(prepared is None or cur == prepared, "MUTATION_EVIDENCE_INPUT_MISMATCH")
        _preflight_targeted_mutation(root, subject_commit, mats, prepared is not None)
        prepared = cur

    use = _consume_targeted_mutation_action(
        root, task_id, subject_commit, task, cls, policy_sha, check_inputs=check_inputs
    )
    task, cls, policy_sha = _revalidate_targeted_mutation_action(root, task_id, subject_commit, use)
    assert prepared is not None
    manifest, man_sha, run_sha, mat_sha = prepared
    now = _utc_now()
    rid, r_root = _reserve_record_root(root, task_id, now)
    task, cls, policy_sha = _revalidate_targeted_mutation_action(root, task_id, subject_commit, use)
    auth = _issue_runner_authorization(
        root,
        task_id,
        subject_commit,
        action_sha256=use.action_sha256,
        receipt_path=use.receipt_path,
        action_path=use.action_path,
        decision_unit_id=use.decision_unit_id,
        spec_sha256=use.spec_sha256,
        policy_sha256=use.policy_sha256,
        base_commit=use.base_commit,
        classification_input_sha256=use.classification_input_sha256,
    )
    run = run_targeted_mutations(root, subject_commit, authorization=auth)
    art = _make_artifact(
        root,
        task_id,
        subject_commit,
        run=run,
        now=now,
        record_id=rid,
        record_root=r_root,
        task=task,
        classification=cls,
        policy_sha=policy_sha,
        manifest=manifest,
        manifest_sha=man_sha,
        runner_sha=run_sha,
        subject_materials_sha256=mat_sha,
    )
    _complete_targeted_mutation_action(use, art)
    return art


def _historical_git_log(root: Path, head: str, ref: str, checkout: bytes, digest: str) -> bytes:
    """Read the exact retained blob when Git expanded its LF bytes in this checkout."""
    canon = checkout.replace(b"\r\n", b"\n")
    _req(
        b"\r" not in canon
        and checkout == canon.replace(b"\n", b"\r\n")
        and _sha256_bytes(canon) == digest,
        "MUTATION_EVIDENCE_LOG_INVALID",
    )
    try:
        meta, name = (
            read_material_git(root, "ls-tree", "-l", "-z", "--full-tree", head, "--", ref)
            .removesuffix(b"\0")
            .split(b"\t")
        )
        mode, itype, oid, size = meta.split()
        if (
            name != ref.encode("utf-8")
            or mode not in {b"100644", b"100755"}
            or itype != b"blob"
            or int(size) != len(canon)
            or re.fullmatch(rb"[a-f0-9]{40}", oid) is None
        ):
            raise ValueError("not regular blob")
        orig = read_material_git(root, "cat-file", "blob", oid.decode("ascii"))
        if orig != canon:
            raise ValueError("blob differs")
    except (ContractError, UnicodeError, ValueError) as error:
        raise _error("Evidence log invalid", "MUTATION_EVIDENCE_LOG_INVALID") from error
    return orig


def _expected_log_base(result: Mapping[str, Any], value: Mapping[str, Any]) -> dict[str, object]:
    base: dict[str, object] = {
        k: result.get(k) for k in _LOG_KEYS if k not in {"run_reason_code", "main_tree_unchanged"}
    }
    base["run_reason_code"], base["main_tree_unchanged"] = (
        value.get("run_reason_code"),
        value.get("main_tree_unchanged"),
    )
    return base


def _parse_evidence_ref(root: Path, task_id: str, evidence_ref: str) -> tuple[str, Path]:
    m = _EVIDENCE_REF.fullmatch(evidence_ref)
    _req(m is not None and m.group("task_id") == task_id, "MUTATION_EVIDENCE_PATH_INVALID")
    assert m is not None
    return m.group("record_id"), _relative_path(evidence_ref, root=root)


def _verify_envelope_header(
    task_id: str, record_id: str, value: Mapping[str, Any], *, expected_version: str
) -> None:
    _validate_evidence_contract(value)
    if expected_version == "2.0":
        _req(value.get("schema_version") == "2.0", "MUTATION_EVIDENCE_INPUT_MISMATCH")
    digest = value.get("mutation_evidence_sha256")
    unsigned = {k: v for k, v in value.items() if k != "mutation_evidence_sha256"}
    _req(
        value.get("schema_version") == expected_version
        and isinstance(digest, str)
        and digest == _sha256_bytes(_canonical_bytes(unsigned)),
        "MUTATION_EVIDENCE_DIGEST_INVALID",
    )
    if expected_version == "1.0":
        _req(
            value.get("task_id") == task_id
            and value.get("record_id") == record_id
            and _record_time_matches(record_id, value.get("generated_at")),
            "MUTATION_EVIDENCE_PATH_INVALID",
        )


def read_historical_mutation_evidence(
    repository_root: Path, task_id: str, evidence_ref: str
) -> HistoricalMutationEvidence:
    """Read v1 exit observations without granting current attribution."""
    root = Path(repository_root).resolve()
    rid, ev_path = _parse_evidence_ref(root, task_id, evidence_ref)
    if not ev_path.exists():
        return HistoricalMutationEvidence(rid, "unknown", ())
    value = _read_json(ev_path)
    _verify_envelope_header(task_id, rid, value, expected_version="1.0")
    outcomes, exit_codes, head = [], [], None
    for res in value["results"]:
        mid = res["mutation_id"]
        log_ref = f".ai/tasks/{task_id}/logs/{rid}/targeted-mutation/logs/{mid}.json"
        _req(res["log_ref"] == log_ref, "MUTATION_EVIDENCE_LOG_INVALID")
        path = _relative_path(log_ref, root=root)
        if not path.is_file():
            return HistoricalMutationEvidence(rid, "unknown", ())
        raw = _bounded_bytes(path, _MAX_LOG_BYTES)
        if _sha256_bytes(raw) != res["log_sha256"]:
            if head is None:
                try:
                    head = (
                        read_material_git(root, "rev-parse", "--verify", "HEAD^{commit}")
                        .decode("ascii")
                        .strip()
                    )
                    if _COMMIT.fullmatch(head) is None:
                        raise ValueError("invalid HEAD")
                except (ContractError, UnicodeError, ValueError) as error:
                    raise _error("Evidence log invalid", "MUTATION_EVIDENCE_LOG_INVALID") from error
            raw = _historical_git_log(root, head, log_ref, raw, res["log_sha256"])
        _req(_parse_json(raw) == _expected_log_base(res, value), "MUTATION_EVIDENCE_LOG_INVALID")
        b_c, m_c = res["baseline_exit_code"], res["mutant_exit_code"]
        ok = (
            value["run_reason_code"] is None
            and value["main_tree_unchanged"] is True
            and res["reason_code"] is None
            and res["timed_out"] is False
            and b_c == 0
            and m_c in (0, 1)
        )
        out = ("killed" if m_c == 1 else "survived") if ok else "unverified"
        _req(out == res["outcome"], "MUTATION_EVIDENCE_SEMANTICS_INVALID")
        outcomes.append((mid, out))
        exit_codes.append((mid, b_c, m_c))
    _req(
        [i[0] for i in outcomes] == [f"MUT-V2-{i:03d}" for i in range(1, 6)]
        and value["uncovered_mutation_ids"] == [m for m, o in outcomes if o != "killed"],
        "MUTATION_EVIDENCE_SEMANTICS_INVALID",
    )
    return HistoricalMutationEvidence(rid, "unknown", tuple(outcomes), tuple(exit_codes))


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("missing timestamp")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timestamp lacks timezone")
    return result.astimezone(timezone.utc)


def _receipt_time(lines: list[str], label: str) -> datetime:
    matches = [
        line[len(label) + 3 : -1]
        for line in lines
        if line.startswith(label + ": `") and line.endswith("`")
    ]
    if len(matches) != 1:
        raise ValueError("invalid receipt time")
    return _timestamp(matches[0])


def _verify_recorded_action(
    root: Path,
    task_id: str,
    ev_ref: str,
    art: Mapping[str, object],
    task: Mapping[str, object],
    cls: Mapping[str, object],
    p_sha: str,
) -> None:
    """Replay the sole consumed approval and receipt that names this artifact."""

    def _vreq(cond: bool, msg: str) -> None:
        if not cond:
            raise ValueError(msg)

    try:
        rec = read_task_record_strict(root, task_id)
        consumed, approvals = _used_action_digests(root, task_id), _action_approvals(root, task_id)
        units = {str(u["decision_unit_id"]): u for u in parse_decision_units(task)}
        action_paths = tuple(
            sorted(resolve_task_path(root, task_id).glob(_V2_MUTATION_ACTION_GLOB))
        )
        matched = 0
        exp_ref, exp_dig = (
            f"- Evidence ref: `{ev_ref}`",
            f"- Canonical mutation-evidence SHA-256: `{art['mutation_evidence_sha256']}`",
        )
        sub, c_sha = str(art["subject_commit"]), art.get("classification_input_sha256")
        for idx, ev in enumerate(rec.events):
            if not _is_consumed_action_event(ev):
                continue
            p = ev["payload"]
            dig = p.get("action_sha256")
            _vreq(isinstance(dig, str) and dig in consumed, "invalid consumption event")
            assert isinstance(dig, str)
            r_ref = f".ai/tasks/{task_id}/action-use-{dig}.md"
            _vreq(consumed[dig][0] == r_ref, "invalid receipt ref")
            receipt = _relative_path(r_ref, root=root)
            if not receipt.is_file():
                continue
            lines = _bounded_bytes(receipt, _MAX_LOG_BYTES).decode("utf-8", "strict").splitlines()
            if exp_ref not in lines and exp_dig not in lines:
                continue
            _vreq(lines.count(exp_ref) == 1 and lines.count(exp_dig) == 1, "conflicting receipt")
            matched += 1
            uid = p.get("decision_unit_id")
            _vreq(
                isinstance(uid, str)
                and _unit_supports_targeted_mutation(units.get(uid))
                and p.get("subject_commit") == sub
                and p.get("classification_input_sha256") == c_sha,
                "invalid consumption binding",
            )
            assert isinstance(uid, str)
            ev_t = _timestamp(ev.get("occurred_at"))
            actions = []
            for ap in action_paths:
                _vreq(not ap.is_symlink(), "linked action")
                try:
                    act = validate_action_file(
                        _read_json(ap), subject_commit=sub, now=str(ev["occurred_at"])
                    )
                except ContractError:
                    continue
                if canonical_action_sha256(act) == dig:
                    actions.append(act)
            _vreq(
                len(actions) == 1
                and _action_matches_bindings(
                    actions[0], task_id, cls.get("classification_input_sha256"), units, uid
                ),
                "invalid action binding",
            )
            act, ctx = actions[0], _approval_ctx(task_id, uid, task, p_sha, sub, dig)
            app_ok = any(
                a.get("approval_type") == "action"
                and a.get("expires_at") == act.get("expires_at")
                and approval_is_current(a, ctx, now=str(ev["occurred_at"]))
                and _timestamp(a.get("approved_at")) <= ev_t
                and any(
                    x.get("event_type") == "approval_recorded"
                    and isinstance(x.get("payload"), Mapping)
                    and x["payload"].get("approval_type") == "action"
                    and isinstance(x["payload"].get("approvals"), list)
                    and a in x["payload"]["approvals"]
                    for x in rec.events[:idx]
                )
                for a in approvals
            )
            _vreq(app_ok, "action approval missing")
            exp_lines = (
                *_receipt_binding_lines(
                    task_id,
                    uid,
                    dig,
                    sub,
                    c_sha,
                    art["spec_sha256"],
                    p_sha,
                    art["base_commit"],
                    act["expires_at"],
                ),
                "- Status: `started`",
                "- Status: `recorded`",
                "## Result",
            )
            _vreq(
                not any(lines.count(line) != 1 for line in exp_lines)
                and not any(
                    sum(line.startswith(f"- {n}:") for line in lines) != 1
                    for n in _RECEIPT_UNIQUE_NAMES
                )
                and sum(line.startswith("- Status:") for line in lines) == 2
                and sum(line.startswith("## Result") for line in lines) == 1
                and lines.index("- Status: `started`")
                < lines.index("## Result")
                < lines.index("- Status: `recorded`")
                < lines.index(exp_ref),
                "ambiguous receipt",
            )
            started, completed, generated = (
                _receipt_time(lines, "- Started at"),
                _receipt_time(lines, "- Recorded at"),
                _timestamp(art.get("generated_at")),
            )
            c_path = _relative_path(f".ai/tasks/{task_id}/logs/action-launch-{dig}.json", root=root)
            _vreq(c_path.is_file(), "launch claim missing")
            claim = _read_json(c_path)
            claimed = _timestamp(claim.get("claimed_at"))
            exp_claim = _launch_claim_payload(
                task_id,
                dig,
                sub,
                r_ref,
                consumed[dig][1],
                consumed[dig][2],
                claimed.strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            _vreq(
                _canonical_bytes(claim) == _canonical_bytes(exp_claim)
                and started <= ev_t <= generated <= claimed <= completed
                and claimed < _timestamp(act["expires_at"]),
                "invalid launch claim",
            )
        _vreq(matched == 1, "receipt not unique")
    except (
        AiflowError,
        OSError,
        UnicodeError,
        ValueError,
        OverflowError,
        KeyError,
        TypeError,
    ) as error:
        raise _error("Action evidence invalid", "MUTATION_EVIDENCE_BINDING_STALE") from error


def load_targeted_mutation_evidence(
    repository_root: Path, task_id: str, evidence_ref: str
) -> Mapping[str, object]:
    """Fail closed while loading one immutable current evidence artifact."""
    root = Path(repository_root).resolve()
    rid, path = _parse_evidence_ref(root, task_id, evidence_ref)
    val = _read_json(path)
    _verify_envelope_header(task_id, rid, val, expected_version="2.0")
    task, cls, p_sha = _validate_bindings(root, task_id, str(val.get("subject_commit", "")))
    for k, exp in _evidence_bindings(task_id, task, cls, p_sha).items():
        _req(val.get(k) == exp, "MUTATION_EVIDENCE_BINDING_STALE")
    _req(
        val.get("record_id") == rid and _record_time_matches(rid, val.get("generated_at")),
        "MUTATION_EVIDENCE_PATH_INVALID",
    )
    _verify_recorded_action(root, task_id, evidence_ref, val, task, cls, p_sha)
    manifest, mats = _load_manifest(root), subject_materials(root, str(val["subject_commit"]))
    _req(
        _reviewed_materials_match(mats)
        and val.get("subject_materials_sha256") == materials_sha256(mats)
        and loaded_engine_matches(root, mats),
        "MUTATION_EVIDENCE_INPUT_MISMATCH",
    )
    for rel in (n for n in mats if n.startswith("src/aiflow/")):
        try:
            if not material_file_matches(root, rel, mats[rel]):
                raise ValueError
        except (OSError, KeyError, ValueError) as error:
            raise _error("Implementation drift", "MUTATION_EVIDENCE_INPUT_MISMATCH") from error
    for k, exp in _manifest_bindings(manifest, mats).items():
        _req(val.get(k) == exp, "MUTATION_EVIDENCE_INPUT_MISMATCH")
    _req(
        material_file_matches(root, _MANIFEST_REF, mats[_MANIFEST_REF]),
        "MUTATION_EVIDENCE_INPUT_MISMATCH",
    )
    results = val.get("results")
    _req(
        isinstance(results, list)
        and len(results) == len(manifest.mutations)
        and tuple(i.get("mutation_id") if isinstance(i, Mapping) else None for i in results)
        == tuple(m.mutation_id for m in manifest.mutations),
        "MUTATION_EVIDENCE_INPUT_MISMATCH",
    )
    assert isinstance(results, list)
    uncovered: list[str] = []
    for decl, res in zip(manifest.mutations, results, strict=True):
        _req(
            isinstance(res, dict)
            and all(res.get(k) == exp for k, exp in _declaration_dict(decl).items()),
            "MUTATION_EVIDENCE_INPUT_MISMATCH",
        )
        log_ref = res.get("log_ref")
        _req(
            isinstance(log_ref, str)
            and log_ref
            == f".ai/tasks/{task_id}/logs/{rid}/targeted-mutation/logs/{decl.mutation_id}.json",
            "MUTATION_EVIDENCE_LOG_INVALID",
        )
        assert isinstance(log_ref, str)
        l_path = _relative_path(log_ref, root=root)
        _req(not l_path.is_symlink() and l_path.is_file(), "MUTATION_EVIDENCE_LOG_INVALID")
        log = _read_hashed_log(l_path, res.get("log_sha256"))
        _req(
            set(log) == _V2_LOG_KEYS
            and all(log.get(k) == v for k, v in _expected_log_base(res, val).items())
            and all(
                log[n] is None
                or (isinstance(log[n], str) and _SHA256.fullmatch(log[n]) is not None)
                for n in ("baseline_target_sha256", "mutant_target_sha256")
            ),
            "MUTATION_EVIDENCE_LOG_INVALID",
        )
        b_rep, m_rep = _decode_report(log["baseline_report"]), _decode_report(log["mutant_report"])
        for rep, dig in (
            (b_rep, log["baseline_target_sha256"]),
            (m_rep, log["mutant_target_sha256"]),
        ):
            if rep is not None:
                try:
                    parse_report(rep, decl.mutation_id, dig)
                except (TypeError, ValueError) as error:
                    raise _error("Report invalid", "MUTATION_EVIDENCE_LOG_INVALID") from error
        to, dur = res.get("timed_out"), res.get("duration_ms")
        _req(isinstance(to, bool) and isinstance(dur, int), "MUTATION_EVIDENCE_SEMANTICS_INVALID")
        assert isinstance(to, bool) and isinstance(dur, int)
        probe = MutationProbe(
            decl.mutation_id,
            cast(int | None, res.get("baseline_exit_code")),
            cast(int | None, res.get("mutant_exit_code")),
            to,
            dur,
            cast(str | None, res.get("reason_code")),
            b_rep,
            m_rep,
            log["baseline_target_sha256"],
            log["mutant_target_sha256"],
            _decode_lifecycle(log["baseline_lifecycle"]),
            _decode_lifecycle(log["mutant_lifecycle"]),
        )
        run = MutationRun(
            manifest.manifest_id,
            str(val["subject_commit"]),
            (),
            bool(val["main_tree_unchanged"]),
            val.get("run_reason_code"),
        )
        _req(
            res.get("outcome") == _derive_outcome(probe, run, decl, mats),
            "MUTATION_EVIDENCE_SEMANTICS_INVALID",
        )
        if res.get("outcome") != "killed":
            uncovered.append(decl.mutation_id)
    _req(val.get("uncovered_mutation_ids") == uncovered, "MUTATION_EVIDENCE_SEMANTICS_INVALID")
    return val


def _fact(
    passed: bool,
    reason: str | None,
    ref: str | None = None,
    dig: str | None = None,
    man: str | None = None,
    res: tuple[Mapping[str, object], ...] = (),
) -> TargetedMutationFacts:
    return TargetedMutationFacts(passed, reason, ref, dig, man, res)


def consume_targeted_mutation_evidence(
    repository_root: Path,
    task_id: str,
    evidence: Mapping[str, object],
    *,
    recorded_artifact: MutationEvidenceArtifact | None = None,
) -> TargetedMutationFacts:
    """Return fail-closed V2 mutation facts from a current immutable artifact."""
    proj: list[object] | None
    if recorded_artifact is not None:
        if evidence:
            return _fact(False, "MUTATION_EVIDENCE_PROJECTION_INVALID")
        ev_ref, dig, man_ref, proj = (
            recorded_artifact.evidence_ref,
            recorded_artifact.mutation_evidence_sha256,
            None,
            None,
        )
    else:
        mut = evidence.get("targeted_mutation")
        if not isinstance(mut, Mapping):
            return _fact(False, "MUTATION_EVIDENCE_MISSING")
        r_ref, r_dig, man_ref, r_proj = (
            mut.get("evidence_ref"),
            mut.get("mutation_evidence_sha256"),
            mut.get("manifest_ref"),
            mut.get("results"),
        )
        if not isinstance(r_ref, str) or not isinstance(r_dig, str):
            return _fact(False, "MUTATION_EVIDENCE_MISSING")
        ev_ref, dig = r_ref, r_dig
        if not isinstance(man_ref, str) or not isinstance(r_proj, list):
            return _fact(False, "MUTATION_EVIDENCE_PROJECTION_INVALID", ev_ref, dig, None)
        proj = r_proj
    try:
        art = load_targeted_mutation_evidence(repository_root, task_id, ev_ref)
    except ContractError:
        return _fact(False, "MUTATION_EVIDENCE_INVALID", ev_ref, dig, man_ref)
    a_dig, a_man, a_res = (
        art.get("mutation_evidence_sha256"),
        art.get("manifest_ref"),
        art.get("results"),
    )
    if dig != a_dig or not isinstance(a_man, str) or not isinstance(a_res, list):
        return _fact(False, "MUTATION_EVIDENCE_PROJECTION_INVALID", ev_ref, dig, man_ref)
    exp = tuple(
        {
            "mutation_id": i.get("mutation_id"),
            "outcome": i.get("outcome"),
            "log_ref": i.get("log_ref"),
        }
        for i in a_res
        if isinstance(i, Mapping)
    )
    if len(exp) != len(a_res):
        return _fact(False, "MUTATION_EVIDENCE_PROJECTION_INVALID", ev_ref, dig, a_man)
    if proj is not None and (man_ref != a_man or tuple(proj) != exp):
        return _fact(False, "MUTATION_EVIDENCE_PROJECTION_INVALID", ev_ref, dig, man_ref)
    if art.get("uncovered_mutation_ids") != [] or any(i.get("outcome") != "killed" for i in exp):
        return _fact(False, "MUTATION_EVIDENCE_NOT_KILLED", ev_ref, dig, a_man, exp)
    return _fact(True, None, ev_ref, dig, a_man, exp)
