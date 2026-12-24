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

from aiflow import approval as _ap
from aiflow import mutation_materials as _mm
from aiflow import mutation_protocol as _mp
from aiflow import mutation_runner as _mr
from aiflow.approval import (
    APPROVAL_MARKER,
    ApprovalContext,
    canonical_action_sha256,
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
    loaded_engine_matches,
    material_file_matches,
    subject_materials,
)
from aiflow.mutation_process import ProcessLifecycle, preflight_mutation_runtime
from aiflow.mutation_runner import (
    MutationProbe,
    MutationRun,
    _issue_runner_authorization,
    assert_no_checkout_filters,
    mutation_bytes,
    run_targeted_mutations,
)
from aiflow.policy import load_policy_bundle
from aiflow.specification import specification_digest
from aiflow.storage import read_task_json, resolve_task_path, task_root
from aiflow.task_service import read_task_record_strict, record_task_event

_RECORD_ID = re.compile(r"^MUTRUN-\d{8}T\d{6}Z-[0-9a-f]{16}$")
_SHA256, _COMMIT = re.compile(r"^[0-9a-f]{64}$"), re.compile(r"^[0-9a-f]{40}$")
_EVIDENCE_REF = re.compile(
    r"^\.ai/tasks/(?P<task_id>TASK-[0-9]{4,})/logs/"
    r"(?P<record_id>MUTRUN-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{16})/targeted-mutation/evidence\.json$"
)
_MANIFEST_REF = CANONICAL_MANIFEST_PATH.as_posix()
_MAX_ARTIFACT_BYTES, _MAX_LOG_BYTES = 131072, 65536
_SRC_MODS = (
    "__init__ mutation_evidence mutation_manifest mutation_materials mutation_process "
    "mutation_protocol mutation_reporter mutation_runner process_runner"
)
_REQUIRED_MATERIALS = frozenset(
    {
        *(f"src/aiflow/{n}.py" for n in _SRC_MODS.split()),
        "tests/conftest.py",
        "tests/integration/test_begin_close_commands.py",
        "tests/fixtures/contracts/valid/evidence-v2.json",
        "pyproject.toml",
        "uv.lock",
    }
)
_V2_MUTATION_ACTION_GLOB, _V2_MUTATION_ACTION_TYPE = (
    "action-v2-targeted-mutation-*.json",
    "targeted_mutation_v2",
)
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
_ISSUE_FIELDS = (
    "action_sha256 receipt_path action_path decision_unit_id spec_sha256 policy_sha256 "
    "base_commit classification_input_sha256"
).split()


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
    evidence_ref: str | None = None
    mutation_evidence_sha256: str | None = None
    manifest_ref: str | None = None
    results: tuple[Mapping[str, object], ...] = ()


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
_canonical_bytes = _mm.canonical_json_bytes
_sha256_bytes = _mm.sha256_bytes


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
    except (OSError, ValueError) as err:
        raise _error("JSON invalid", "MUTATION_EVIDENCE_LOG_INVALID") from err


def _parse_json(data: bytes) -> dict[str, Any]:
    try:
        val = json.loads(data.decode("utf-8", "strict"), object_pairs_hook=_mm.unique_json_object)
    except (ValueError, RecursionError) as err:
        raise _error("JSON invalid", "MUTATION_EVIDENCE_LOG_INVALID") from err
    _req(isinstance(val, dict), "MUTATION_EVIDENCE_LOG_INVALID")
    assert isinstance(val, dict)
    return val


def _read_json(path: Path) -> dict[str, Any]:
    return _parse_json(_bounded_bytes(path, _MAX_ARTIFACT_BYTES))


def _read_hashed_log(path: Path, expected_sha256: object) -> dict[str, Any]:
    """Hash and parse the same bounded byte snapshot, avoiding check/read races."""
    data = _bounded_bytes(path, _MAX_LOG_BYTES)
    ok = isinstance(expected_sha256, str) and _sha256_bytes(data) == expected_sha256
    _req(ok, "MUTATION_EVIDENCE_LOG_INVALID")
    return _parse_json(data)


def _source_sha256(path: Path) -> str:
    try:
        return _sha256_bytes(_bounded_bytes(path, _MAX_LOG_BYTES))
    except ContractError as err:
        raise _error("Input unreadable", "MUTATION_EVIDENCE_INPUT_MISMATCH") from err


def _relative_path(value: str, *, root: Path) -> Path:
    p = Path(value)
    if _mm.has_bad_relative_parts(value) or p.is_absolute() or PureWindowsPath(value).is_absolute():
        raise _error("Invalid path", "MUTATION_EVIDENCE_PATH_INVALID")
    lex = root.resolve()
    cur = lex
    for part in p.parts:
        cur = cur / part
        if cur.is_symlink() or (cur.exists() and _mm.is_link_or_reparse_point(cur)):
            raise _error("Path escapes root", "MUTATION_EVIDENCE_PATH_ESCAPE")
    cand = (lex / p).resolve()
    try:
        cand.relative_to(lex)
    except ValueError as err:
        raise _error("Path escapes root", "MUTATION_EVIDENCE_PATH_ESCAPE") from err
    return cand


def _log_ref(tid: str, rid: str, mid: str) -> str:
    return f".ai/tasks/{tid}/logs/{rid}/targeted-mutation/logs/{mid}.json"


def _derive_outcome(
    p: MutationProbe, r: MutationRun, decl: MutationDeclaration, mats: Mapping[str, bytes]
) -> str:
    if (
        r.reason_code is not None
        or not r.main_tree_unchanged
        or p.reason_code is not None
        or p.timed_out
    ):
        return "unverified"
    try:
        orig, b_rep, m_rep = mats[decl.target], p.baseline_report, p.mutant_report
        bc, mc, blc, mlc = (
            p.baseline_exit_code,
            p.mutant_exit_code,
            p.baseline_lifecycle,
            p.mutant_lifecycle,
        )
        if not (
            isinstance(b_rep, bytes)
            and isinstance(m_rep, bytes)
            and type(bc) is int
            and type(mc) is int
        ):
            return "unverified"
        if (
            blc is None
            or mlc is None
            or not blc.matches_observation(b_rep, bc)
            or not mlc.matches_observation(m_rep, mc)
        ):
            return "unverified"
        orig.decode("utf-8", "strict")
        if b"\r" in orig or b"\x00" in orig:
            return "unverified"
        matched = [
            d
            for d in (orig, orig.replace(b"\n", b"\r\n"))
            if _sha256_bytes(d) == p.baseline_target_sha256
        ]
        if not matched:
            return "unverified"
        b_sha, m_sha = _sha256_bytes(matched[0]), _sha256_bytes(mutation_bytes(decl, matched[0]))
        if p.mutant_target_sha256 != m_sha:
            return "unverified"
        mid = p.mutation_id
        bp, mp = _mp.parse_report(b_rep, mid, b_sha), _mp.parse_report(m_rep, mid, m_sha)
        if (
            _mp.classify_report(
                bp, mutation_id=mid, target_sha256=b_sha, exit_code=bc, baseline=True
            )
            != "passed"
        ):
            return "unverified"
        out = _mp.classify_report(
            mp, mutation_id=mid, target_sha256=m_sha, exit_code=mc, baseline=False
        )
        return out if out in {"killed", "survived"} else "unverified"
    except (KeyError, ValueError, TypeError, UnicodeError, _mr.MutationRunError):
        return "unverified"


def _safe_report(data: bytes | None, mutation_id: str, digest: str | None) -> str | None:
    """Persist only reports accepted by the closed protocol, never arbitrary output."""
    if data is None or digest is None:
        return None
    try:
        _mp.parse_report(data, mutation_id, digest)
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
    except (ValueError, binascii.Error) as err:
        raise _error("Report invalid", "MUTATION_EVIDENCE_LOG_INVALID") from err
    _req(
        len(data) <= 16384 and base64.b64encode(data).decode("ascii") == value,
        "MUTATION_EVIDENCE_LOG_INVALID",
    )
    return data


def _decode_lifecycle(value: object) -> ProcessLifecycle | None:
    if value is None:
        return None
    names = {f.name for f in fields(ProcessLifecycle)}
    lc = _mm.require_closed_dict(
        value, names, lambda: _error("Lifecycle invalid", "MUTATION_EVIDENCE_LOG_INVALID")
    )
    if (
        _mm.bad_fields(
            lc,
            bools=names - {"returncode", "report_sha256"},
            patterns=((("report_sha256",), _SHA256),),
        )
        or type(lc["returncode"]) is not int
    ):
        raise _error("Lifecycle invalid", "MUTATION_EVIDENCE_LOG_INVALID")
    return ProcessLifecycle(**lc)


def _validate_bindings(
    root: Path, tid: str, sub: str
) -> tuple[dict[str, Any], dict[str, Any], str]:
    try:
        rec = read_task_record_strict(root, tid)
    except Exception as err:
        raise _error("Bindings stale", "MUTATION_EVIDENCE_BINDING_STALE") from err
    t = rec.task
    _req(
        t.get("subject_commit") == sub and _COMMIT.fullmatch(sub) is not None,
        "MUTATION_EVIDENCE_SUBJECT_INVALID",
    )
    scope = t.get("allowed_scope")
    if (
        not isinstance(scope, list)
        or not all(isinstance(p, str) for p in scope)
        or _mm.bad_fields(t, strs=("repository_id", "branch", "base_commit"))
    ):
        raise _error("Bindings stale", "MUTATION_EVIDENCE_BINDING_STALE")
    base = str(t["base_commit"])
    try:
        bind = VerificationGitBinding(str(t["repository_id"]), str(t["branch"]), base, sub)
        g = evaluate_verification_git_context(
            root, task_id=tid, allowed_scope=tuple(scope), binding=bind, mode="final"
        )
    except (AiflowError, OSError, UnicodeError) as err:
        raise _error("Subject unresolved", "MUTATION_EVIDENCE_SUBJECT_INVALID") from err
    git_ok = (
        g.gate_eligible
        and g.subject_commit == sub
        and g.committed_scope.passed
        and g.attestation_scope.passed
        and g.worktree_scope.passed
        and commits_are_ancestral(
            root, base_commit=base, subject_commit=sub, head_commit=g.attestation_head
        )
    )
    _req(git_ok, "MUTATION_EVIDENCE_BINDING_STALE")
    try:
        spec = resolve_task_path(root, tid, "spec.md").read_text(encoding="utf-8")
        cls = read_task_json(root, tid, "classification.json", contract_name="classification")
        bundle = load_policy_bundle(root)
        in_dig, synced = current_classification_input_digest(
            t, t.get("decision_units", []), cls if isinstance(cls, Mapping) else {}, rec.events
        )
    except (AiflowError, OSError, UnicodeError, KeyError, TypeError, ValueError) as err:
        raise _error("Bindings stale", "MUTATION_EVIDENCE_BINDING_STALE") from err
    _req(
        isinstance(cls, dict) and t.get("frozen_spec_sha256") == specification_digest(spec),
        "MUTATION_EVIDENCE_BINDING_STALE",
    )
    assert isinstance(cls, dict)
    ok = (
        cls.get("base_commit") == base
        and cls.get("policy_sha256") == bundle.sha256
        and cls.get("classification_input_sha256") == in_dig
        and (cls.get("subject_commit") == sub or synced)
        and not _mm.bad_fields(cls, patterns=((("classification_input_sha256",), _SHA256),))
    )
    _req(ok, "MUTATION_EVIDENCE_BINDING_STALE")
    return t, cls, bundle.sha256


def _action_approvals(root: Path, tid: str) -> tuple[Mapping[str, object], ...]:
    val = read_task_json(root, tid, "approvals.json")
    _req(isinstance(val, list), "ACTION_APPROVAL_INVALID")
    assert isinstance(val, list)
    for item in val:
        _req(isinstance(item, dict), "ACTION_APPROVAL_INVALID")
        try:
            require_valid_contract("approval", item)
        except ContractError as err:
            raise _action_error("Approval invalid", "ACTION_APPROVAL_INVALID") from err
    return tuple(val)


def _is_consumed_action_event(ev: Mapping[str, Any]) -> bool:
    p = ev.get("payload")
    return (
        ev.get("event_type") == "approval_recorded"
        and isinstance(p, Mapping)
        and p.get("approval_type") == "action"
        and p.get("action_status") == "consumed"
    )


def _used_action_digests(root: Path, tid: str) -> Mapping[str, tuple[str, int, int]]:
    """Return action digests and receipt identities from append-only task history."""
    try:
        rec = read_task_record_strict(root, tid)
    except AiflowError as err:
        raise _action_error("History invalid", "ACTION_APPROVAL_INVALID") from err
    used: dict[str, tuple[str, int, int]] = {}
    for ev in rec.events:
        if not _is_consumed_action_event(ev):
            continue
        p = ev["payload"]
        d = p.get("action_sha256")
        bad = _mm.bad_fields(
            p,
            ints=("receipt_device", "receipt_inode"),
            strs=("receipt_ref",),
            patterns=((("action_sha256",), _SHA256),),
        )
        _req(not bad and d not in used, "ACTION_APPROVAL_INVALID")
        assert isinstance(d, str)
        used[d] = (str(p["receipt_ref"]), int(p["receipt_device"]), int(p["receipt_inode"]))
    return used


def _require_no_pending_approval(root: Path, tid: str) -> None:
    try:
        (resolve_task_path(root, tid) / APPROVAL_MARKER).lstat()
    except FileNotFoundError:
        return
    except OSError as err:
        raise _action_error("Pending approval check failed", "ACTION_APPROVAL_PENDING") from err
    raise _action_error("Approval pending", "ACTION_APPROVAL_PENDING")


def _flock(fd: int, lock: bool) -> None:
    if os.name == "nt":
        msvcrt = importlib.import_module("msvcrt")
        os.lseek(fd, 0, os.SEEK_SET)
        getattr(msvcrt, "locking")(fd, getattr(msvcrt, "LK_LOCK" if lock else "LK_UNLCK"), 1)
        return
    fcntl = importlib.import_module("fcntl")
    fcntl.flock(fd, fcntl.LOCK_EX if lock else fcntl.LOCK_UN)


def _lock_descriptor(descriptor: int) -> None:
    _flock(descriptor, True)


def _unlock_descriptor(descriptor: int) -> None:
    _flock(descriptor, False)


@contextmanager
def _locked_action_consumption(root: Path, tid: str) -> Iterator[None]:
    """Serialize the check-and-record reservation for one task across processes."""
    fd: int | None = None
    locked = False
    try:
        with _ACTION_CONSUMPTION_THREAD_LOCK:
            d = resolve_task_path(root, tid, "logs")
            d.mkdir(exist_ok=True)
            fd = os.open(d / "action-consumption.lock", os.O_CREAT | os.O_RDWR, 0o600)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
                os.fsync(fd)
            _lock_descriptor(fd)
            locked = True
            yield
    except OSError as err:
        raise _action_error("Lock failed", "ACTION_RECEIPT_WRITE_FAILED") from err
    finally:
        if fd is not None:
            try:
                if locked:
                    _unlock_descriptor(fd)
            finally:
                os.close(fd)


def _require_action_task_facts(
    root: Path, tid: str, sub: str, task: Mapping[str, object], cls: Mapping[str, object]
) -> Mapping[str, Mapping[str, object]]:
    _req(task.get("current_state") == "VERIFYING", "ACTION_STATE_INVALID")
    _req(task.get("subject_commit") == sub, "ACTION_SUBJECT_MISMATCH")
    _req(cls.get("effective_verification_level") == "V2", "ACTION_LEVEL_INVALID")
    prefix = f".ai/tasks/{tid}/"
    _req(
        not any(
            p != prefix[:-1] and not p.startswith(prefix)
            for p in collect_git_context(root).dirty_paths
        ),
        "ACTION_BINDING_STALE",
    )
    return {str(u["decision_unit_id"]): u for u in parse_decision_units(task)}


def _approval_ctx(
    tid: str, uid: str, task: Mapping[str, object], p_sha: str, sub: str, dig: str | None = None
) -> ApprovalContext:
    return ApprovalContext(
        tid,
        uid,
        str(task["current_state"]),
        str(task["frozen_spec_sha256"]),
        p_sha,
        str(task["base_commit"]),
        sub,
        dig,
    )


def _require_current_spec_approvals(
    tid: str,
    task: Mapping[str, object],
    cls: Mapping[str, object],
    approvals: tuple[Mapping[str, object], ...],
    *,
    policy_sha256: str,
) -> None:
    entries = cls.get("classifications")
    for e in entries if isinstance(entries, list) else ():
        if isinstance(e, Mapping) and e.get("route") == "REVIEW":
            ctx = _approval_ctx(
                tid, str(e["decision_unit_id"]), task, policy_sha256, str(task["subject_commit"])
            )
            _req(
                _ap.matching_approval(approvals, approval_type="spec", context=ctx) is not None,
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
    act: Mapping[str, object],
    tid: str,
    cls_sha: object,
    units: Mapping[str, Mapping[str, object]],
    exp_uid: str | None = None,
) -> bool:
    uid = act.get("decision_unit_id")
    return (
        isinstance(uid, str)
        and (exp_uid is None or uid == exp_uid)
        and _unit_supports_targeted_mutation(units.get(uid))
        and act.get("classification_input_sha256") == cls_sha
        and act.get("action_type") == _V2_MUTATION_ACTION_TYPE
        and act.get("target") == tid
    )


def _normalized_current_action(
    path: Path,
    root: Path,
    tid: str,
    sub: str,
    cls_sha: str,
    units: Mapping[str, Mapping[str, object]],
) -> tuple[Mapping[str, object], str]:
    _req(
        path.parent == resolve_task_path(root, tid) and not path.is_symlink(), "ACTION_FILE_INVALID"
    )
    raw = read_task_json(root, tid, path.name)
    _req(isinstance(raw, Mapping), "ACTION_FILE_INVALID")
    assert isinstance(raw, Mapping)
    act = validate_action_file(raw, subject_commit=sub, now=_utc_text())
    _req(_action_matches_bindings(act, tid, cls_sha, units), "ACTION_FILE_INVALID")
    return act, str(act["decision_unit_id"])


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
    except OSError as err:
        raise _action_error("Action inventory unavailable", "ACTION_FILE_INVALID") from err
    approved: list[tuple[str, Path, Mapping[str, object], Mapping[str, object]]] = []
    spent = stale_cls = False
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
        except ContractError as err:
            if err.code == "ACTION_APPROVAL_EXPIRED":
                continue
            raise
        dig = canonical_action_sha256(action)
        app = _ap.matching_approval(approvals, approval_type="action", context=context_for(action))
        if app is None:
            continue
        if dig in used or any(os.path.lexists(m) for m in markers_for(dig)):
            spent = True
        else:
            approved.append((dig, path, action, app))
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
    tid: str,
    sub: str,
    task: Mapping[str, object],
    cls: Mapping[str, object],
    p_sha: str,
) -> tuple[str, Mapping[str, object], Path, str]:
    units = _require_action_task_facts(root, tid, sub, task, cls)
    _require_current_spec_approvals(
        tid, task, cls, _action_approvals(root, tid), policy_sha256=p_sha
    )
    c_sha = cls.get("classification_input_sha256")
    _req(
        isinstance(c_sha, str) and _SHA256.fullmatch(c_sha) is not None,
        "ACTION_CLASSIFICATION_MISMATCH",
    )
    assert isinstance(c_sha, str)
    dig, path, act, _ = select_task_action(
        root,
        tid,
        sub,
        _V2_MUTATION_ACTION_GLOB,
        read_raw=lambda p: read_task_json(root, tid, p.name),
        normalize=lambda p: _normalized_current_action(p, root, tid, sub, c_sha, units)[0],
        context_for=lambda a: _approval_ctx(
            tid, str(a["decision_unit_id"]), task, p_sha, sub, canonical_action_sha256(a)
        ),
        markers_for=lambda d: (resolve_task_path(root, tid, f"action-use-{d}.md"),),
        expected_classification_sha256=c_sha,
    )
    return dig, act, path, str(act["decision_unit_id"])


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
    vals = (
        tid,
        uid,
        _V2_MUTATION_ACTION_TYPE,
        dig,
        sub,
        c_sha,
        s_sha,
        p_sha,
        b_sha,
        exp,
        "true",
        "false",
    )
    names = (*_RECEIPT_UNIQUE_NAMES[:10], "Approval consumed", "Reusable")
    return tuple(f"- {k}: `{v}`" for k, v in zip(names, vals, strict=True))


def _write_exclusive(path: Path, content: str) -> os.stat_result:
    try:
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            return os.fstat(stream.fileno())
    except FileExistsError as err:
        raise _action_error("Action approval used", "ACTION_APPROVAL_USED") from err
    except OSError as err:
        raise _action_error("Action file write failed", "ACTION_RECEIPT_WRITE_FAILED") from err


def _consume_targeted_mutation_action(
    root: Path,
    tid: str,
    sub: str,
    task: Mapping[str, object],
    cls: Mapping[str, object],
    p_sha: str,
    *,
    check_inputs: Callable[[], None] | None = None,
) -> MutationActionUse:
    _current_targeted_mutation_action(root, tid, sub, task, cls, p_sha)
    if check_inputs is not None:
        check_inputs()
    with _locked_action_consumption(root, tid):
        if check_inputs is not None:
            check_inputs()
        dig, act, a_path, uid = _current_targeted_mutation_action(root, tid, sub, task, cls, p_sha)
        receipt = resolve_task_path(root, tid, f"action-use-{dig}.md")
        c_sha, s_sha, b_sha = (
            cls["classification_input_sha256"],
            task["frozen_spec_sha256"],
            task["base_commit"],
        )
        binds = _receipt_binding_lines(
            tid, uid, dig, sub, c_sha, s_sha, p_sha, b_sha, act["expires_at"]
        )
        body = [
            f"# {tid} V2 targeted mutation action use",
            "",
            *binds[:9],
            "- Status: `started`",
            f"- Started at: `{_utc_text()}`",
            *binds[9:],
            "",
            "Creation of this receipt precedes the fixed runner invocation. Launch, failure, "
            "or interruption consumes the approval; no retry or deletion is authorized.",
            "",
        ]
        st = _write_exclusive(receipt, "\n".join(body))
        try:
            payload = dict(
                approval_type="action",
                action_status="consumed",
                action_sha256=dig,
                decision_unit_id=uid,
                subject_commit=sub,
                classification_input_sha256=c_sha,
                receipt_ref=receipt.relative_to(root).as_posix(),
                receipt_device=st.st_dev,
                receipt_inode=st.st_ino,
            )
            record_task_event(
                root,
                tid,
                event_type="approval_recorded",
                actor="aiflow-targeted-mutation-recorder",
                payload=payload,
            )
        except AiflowError as err:
            raise _action_error("Event write failed", "ACTION_RECEIPT_WRITE_FAILED") from err
    return MutationActionUse(
        dig, receipt, a_path, uid, str(s_sha), p_sha, str(b_sha), str(c_sha), st.st_dev, st.st_ino
    )


def _revalidate_targeted_mutation_action(
    root: Path, tid: str, sub: str, use: MutationActionUse
) -> tuple[dict[str, Any], dict[str, Any], str]:
    _require_no_pending_approval(root, tid)
    task, cls, p_sha = _validate_bindings(root, tid, sub)
    units = _require_action_task_facts(root, tid, sub, task, cls)
    try:
        st, ref = (
            use.receipt_path.stat(follow_symlinks=False),
            use.receipt_path.relative_to(root).as_posix(),
        )
    except (OSError, ValueError) as err:
        raise _action_error("Action changed", "ACTION_BINDING_STALE") from err
    consumed = _used_action_digests(root, tid).get(use.action_sha256)
    ok_bind = (
        task.get("frozen_spec_sha256") == use.spec_sha256
        and task.get("base_commit") == use.base_commit
        and p_sha == use.policy_sha256
        and cls.get("classification_input_sha256") == use.classification_input_sha256
        and stat.S_ISREG(st.st_mode)
        and (st.st_dev, st.st_ino) == (use.receipt_device, use.receipt_inode)
        and consumed == (ref, use.receipt_device, use.receipt_inode)
    )
    _req(ok_bind, "ACTION_BINDING_STALE")
    act, uid = _normalized_current_action(
        use.action_path, root, tid, sub, use.classification_input_sha256, units
    )
    _req(
        uid == use.decision_unit_id and canonical_action_sha256(act) == use.action_sha256,
        "ACTION_BINDING_STALE",
    )
    approvals = _action_approvals(root, tid)
    _require_current_spec_approvals(tid, task, cls, approvals, policy_sha256=p_sha)
    _req(
        _ap.matching_approval(
            approvals,
            approval_type="action",
            context=_approval_ctx(tid, uid, task, use.policy_sha256, sub, use.action_sha256),
        )
        is not None,
        "ACTION_APPROVAL_INVALID",
    )
    return task, cls, p_sha


def _complete_targeted_mutation_action(
    action_use: MutationActionUse, artifact: MutationEvidenceArtifact
) -> None:
    content = (
        f"\n## Result\n\n- Status: `recorded`\n- Evidence ref: `{artifact.evidence_ref}`\n"
        f"- Canonical mutation-evidence SHA-256: `{artifact.mutation_evidence_sha256}`\n"
        f"- Recorded at: `{_utc_text()}`\n"
    )
    fd: int | None = None
    try:
        fd = os.open(
            action_use.receipt_path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        )
        d_st, p_st = os.fstat(fd), action_use.receipt_path.stat(follow_symlinks=False)
        exp_id = (action_use.receipt_device, action_use.receipt_inode)
        if any(not stat.S_ISREG(s.st_mode) or (s.st_dev, s.st_ino) != exp_id for s in (d_st, p_st)):
            raise OSError("receipt identity changed")
        with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as stream:
            fd = None
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as err:
        raise _action_error("Receipt append failed", "ACTION_RECEIPT_WRITE_FAILED") from err
    finally:
        if fd is not None:
            os.close(fd)


def _launch_claim(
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
    payload = _launch_claim(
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
    except OSError as err:
        raise _action_error("Launch claim failed", "ACTION_RECEIPT_WRITE_FAILED") from err
    _write_exclusive(
        claim_dir / f"action-launch-{action_sha256}.json",
        json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n",
    )


def _reserve_record_root(root: Path, task_id: str, now: datetime) -> tuple[str, Path]:
    try:
        if (task_root(root) / task_id / "logs").is_symlink():
            raise _error("Log root invalid", "MUTATION_EVIDENCE_PATH_INVALID")
        logs = resolve_task_path(root, task_id, "logs")
    except AiflowError as err:
        code = (
            "MUTATION_EVIDENCE_PATH_INVALID"
            if err.code == "MUTATION_EVIDENCE_PATH_INVALID"
            else "MUTATION_EVIDENCE_PATH_ESCAPE"
        )
        raise _error("Log root escapes task", code) from err
    try:
        logs.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        raise _error("Log root prepare failed", "MUTATION_EVIDENCE_ID_FAILED") from err
    _req(not logs.is_symlink(), "MUTATION_EVIDENCE_PATH_INVALID")
    _req(now.tzinfo is not None and now.utcoffset() is not None, "MUTATION_EVIDENCE_ID_FAILED")
    try:
        stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    except (OverflowError, ValueError) as err:
        raise _error("Clock invalid", "MUTATION_EVIDENCE_ID_FAILED") from err
    for _ in range(3):
        rid = f"MUTRUN-{stamp}-{_nonce_hex()}"
        _req(_RECORD_ID.fullmatch(rid) is not None, "MUTATION_EVIDENCE_ID_FAILED")
        target = logs / rid
        try:
            target.mkdir(exist_ok=False)
        except FileExistsError:
            continue
        except OSError as err:
            raise _error("Record reserve failed", "MUTATION_EVIDENCE_ID_FAILED") from err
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
            if os.name == "nt":
                # Windows rename refuses replacement even when hard links are unavailable.
                os.rename(temp, path)
                temp = None  # A new file at the old name no longer belongs to us.
            else:
                os.link(temp, path)
        except FileExistsError as err:
            raise _error("Target exists", "MUTATION_EVIDENCE_IMMUTABLE_CONFLICT") from err
    except (OSError, TypeError, ValueError) as err:
        raise _error("Write failed", "MUTATION_EVIDENCE_WRITE_FAILED") from err
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def _load_manifest(root: Path) -> MutationManifest:
    try:
        return load_mutation_manifest(root)
    except (OSError, UnicodeError, ContractError, ValueError) as err:
        raise _error("Manifest invalid", "MUTATION_EVIDENCE_INPUT_MISMATCH") from err


def _record_time_matches(record_id: str, generated_at: object) -> bool:
    if not isinstance(generated_at, str) or _RECORD_ID.fullmatch(record_id) is None:
        return False
    d, t = record_id[7:15], record_id[16:22]
    return generated_at == f"{d[:4]}-{d[4:6]}-{d[6:8]}T{t[:2]}:{t[2:4]}:{t[4:6]}Z"


def _validate_run(manifest: MutationManifest, run: MutationRun, subject: str) -> None:
    ok = (
        isinstance(run, MutationRun)
        and all(isinstance(p, MutationProbe) for p in getattr(run, "probes", ()))
        and run.manifest_id == manifest.manifest_id
        and run.subject_commit == subject
        and len(run.probes) == len(manifest.mutations)
        and tuple(p.mutation_id for p in run.probes)
        == tuple(m.mutation_id for m in manifest.mutations)
    )
    _req(ok, "MUTATION_EVIDENCE_INPUT_MISMATCH")


def _declaration_dict(declaration: MutationDeclaration) -> dict[str, object]:
    return {key: getattr(declaration, key) for key in _DECL_KEYS}


def _evidence_bindings(
    tid: str, t: Mapping[str, Any], cls: Mapping[str, Any], p_sha: str
) -> dict[str, object]:
    return dict(
        task_id=tid,
        repository_id=t["repository_id"],
        branch=t["branch"],
        base_commit=t["base_commit"],
        spec_sha256=t["frozen_spec_sha256"],
        policy_sha256=p_sha,
        classification_input_sha256=cls["classification_input_sha256"],
    )


def _validate_evidence_contract(value: object) -> None:
    try:
        require_valid_contract("mutation-evidence", value)
    except ContractValidationError:
        raise
    except KeyError as err:
        raise _error("Evidence semantics invalid", "MUTATION_EVIDENCE_SEMANTICS_INVALID") from err


def _opt_sha(value: object) -> str | None:
    return value if isinstance(value, str) and _SHA256.fullmatch(value) else None


def _manifest_bindings(
    manifest: MutationManifest, manifest_sha: str, runner_sha: str
) -> dict[str, object]:
    return {
        "manifest_id": manifest.manifest_id,
        "manifest_ref": _MANIFEST_REF,
        "manifest_sha256": manifest_sha,
        "runner_source_sha256": runner_sha,
    }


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
    _req(_mm.materials_sha256(mats) == subject_materials_sha256, "MUTATION_EVIDENCE_INPUT_MISMATCH")
    ev_dir, log_dir = record_root / "targeted-mutation", record_root / "targeted-mutation/logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as err:
        raise _error("Target exists", "MUTATION_EVIDENCE_IMMUTABLE_CONFLICT") from err
    except OSError as err:
        raise _error("Write failed", "MUTATION_EVIDENCE_WRITE_FAILED") from err
    results, log_refs, r_root = [], [], root.resolve()
    for decl, p in zip(manifest.mutations, run.probes, strict=True):
        outcome = _derive_outcome(p, run, decl, mats)
        for code in (p.reason_code, run.reason_code):
            _req(
                code is None
                or (isinstance(code, str) and bool(re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code))),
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
        for lk in ("baseline_lifecycle", "mutant_lifecycle"):
            _decode_lifecycle(log[lk])
        _req(set(log) == _V2_LOG_KEYS, "MUTATION_EVIDENCE_LOG_INVALID")
        lp = log_dir / f"{p.mutation_id}.json"
        _write_new_json(lp, log)
        lref = lp.relative_to(r_root).as_posix()
        log_refs.append(lref)
        results.append({**common, "log_ref": lref, "log_sha256": _source_sha256(lp)})
    ev: dict[str, object] = {
        "schema_version": "2.0",
        "subject_materials_sha256": subject_materials_sha256,
        "record_id": record_id,
        "subject_commit": subject_commit,
        **_evidence_bindings(task_id, task, classification, policy_sha),
        **_manifest_bindings(manifest, manifest_sha, runner_sha),
        "generated_at": gen_at,
        "main_tree_unchanged": run.main_tree_unchanged,
        "run_reason_code": run.reason_code,
        "results": results,
        "uncovered_mutation_ids": [r["mutation_id"] for r in results if r["outcome"] != "killed"],
    }
    ev["mutation_evidence_sha256"] = _sha256_bytes(_canonical_bytes(ev))
    _validate_evidence_contract(ev)
    ep = ev_dir / "evidence.json"
    _write_new_json(ep, ev)
    return MutationEvidenceArtifact(
        record_id,
        ep.relative_to(r_root).as_posix(),
        str(ev["mutation_evidence_sha256"]),
        tuple(log_refs),
    )


def _reviewed_materials_match(materials: Mapping[str, bytes]) -> bool:
    return _REQUIRED_MATERIALS.issubset(materials) and all(
        name in materials and _sha256_bytes(materials[name]) == digest
        for name, digest in _mp.REVIEWED_INPUT_SHA256.items()
    )


def _preflight_targeted_mutation(
    root: Path, subject: str, materials: Mapping[str, bytes], exercise_runtime: bool
) -> None:
    """Reject unsupported runtime or engine identity before consuming authorization."""
    try:
        ok = (
            sys.platform == "win32"
            and sys.version_info[:2] == (3, 11)
            and metadata.version("pytest") == "9.1.1"
            and _reviewed_materials_match(materials)
            and all(material_file_matches(root, n, c) for n, c in materials.items())
            and loaded_engine_matches(root, materials)
        )
        if not ok:
            raise ValueError("unsupported runtime or source")
        with tempfile.TemporaryDirectory(prefix="aiflow-mutation-hooks-") as hooks:
            assert_no_checkout_filters(root, Path(hooks), subject, tuple(sorted(materials)))
            if exercise_runtime:
                preflight_mutation_runtime(root, _mr.detector_environment(root, Path(hooks)))
    except (OSError, ValueError, _mr.MutationRunError, metadata.PackageNotFoundError) as err:
        raise _error("Preflight failed", "MUTATION_EVIDENCE_INPUT_MISMATCH") from err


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
                _mm.materials_sha256(mats),
            )
        except KeyError as err:
            raise _error("Materials incomplete", "MUTATION_EVIDENCE_INPUT_MISMATCH") from err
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
        root, task_id, subject_commit, **{f: getattr(use, f) for f in _ISSUE_FIELDS}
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
        raw_tree = _mm.read_material_git(
            root, "ls-tree", "-l", "-z", "--full-tree", head, "--", ref
        )
        meta, name = raw_tree.removesuffix(b"\0").split(b"\t")
        mode, itype, oid, size = meta.split()
        bad = (
            name != ref.encode("utf-8")
            or mode not in {b"100644", b"100755"}
            or itype != b"blob"
            or int(size) != len(canon)
            or not re.fullmatch(rb"[a-f0-9]{40}", oid)
        )
        if bad:
            raise ValueError("not regular blob")
        orig = _mm.read_material_git(root, "cat-file", "blob", oid.decode("ascii"))
        if orig != canon:
            raise ValueError("blob differs")
    except (ContractError, UnicodeError, ValueError) as err:
        raise _error("Evidence log invalid", "MUTATION_EVIDENCE_LOG_INVALID") from err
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


def _parse_evidence_ref(root: Path, tid: str, ref: str) -> tuple[str, Path]:
    m = _EVIDENCE_REF.fullmatch(ref)
    _req(m is not None and m.group("task_id") == tid, "MUTATION_EVIDENCE_PATH_INVALID")
    assert m is not None
    return m.group("record_id"), _relative_path(ref, root=root)


def _verify_envelope_header(
    tid: str, rid: str, val: Mapping[str, Any], *, expected_version: str
) -> None:
    _validate_evidence_contract(val)
    if expected_version == "2.0":
        _req(val.get("schema_version") == "2.0", "MUTATION_EVIDENCE_INPUT_MISMATCH")
    digest = val.get("mutation_evidence_sha256")
    unsigned = {k: v for k, v in val.items() if k != "mutation_evidence_sha256"}
    ok = (
        val.get("schema_version") == expected_version
        and isinstance(digest, str)
        and digest == _sha256_bytes(_canonical_bytes(unsigned))
    )
    _req(ok, "MUTATION_EVIDENCE_DIGEST_INVALID")
    if expected_version == "1.0":
        _req(
            val.get("task_id") == tid
            and val.get("record_id") == rid
            and _record_time_matches(rid, val.get("generated_at")),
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
    val = _read_json(ev_path)
    _verify_envelope_header(task_id, rid, val, expected_version="1.0")
    outcomes, exit_codes, head = [], [], None
    for res in val["results"]:
        mid, log_ref = res["mutation_id"], _log_ref(task_id, rid, res["mutation_id"])
        _req(res["log_ref"] == log_ref, "MUTATION_EVIDENCE_LOG_INVALID")
        path = _relative_path(log_ref, root=root)
        if not path.is_file():
            return HistoricalMutationEvidence(rid, "unknown", ())
        raw = _bounded_bytes(path, _MAX_LOG_BYTES)
        if _sha256_bytes(raw) != res["log_sha256"]:
            if head is None:
                try:
                    head = (
                        _mm.read_material_git(root, "rev-parse", "--verify", "HEAD^{commit}")
                        .decode("ascii")
                        .strip()
                    )
                    if _COMMIT.fullmatch(head) is None:
                        raise ValueError("invalid HEAD")
                except (ContractError, UnicodeError, ValueError) as err:
                    raise _error("Evidence log invalid", "MUTATION_EVIDENCE_LOG_INVALID") from err
            raw = _historical_git_log(root, head, log_ref, raw, res["log_sha256"])
        _req(_parse_json(raw) == _expected_log_base(res, val), "MUTATION_EVIDENCE_LOG_INVALID")
        bc, mc = res["baseline_exit_code"], res["mutant_exit_code"]
        ok = (
            val["run_reason_code"] is None
            and val["main_tree_unchanged"] is True
            and res["reason_code"] is None
            and res["timed_out"] is False
            and bc == 0
            and mc in (0, 1)
        )
        out = ("killed" if mc == 1 else "survived") if ok else "unverified"
        _req(out == res["outcome"], "MUTATION_EVIDENCE_SEMANTICS_INVALID")
        outcomes.append((mid, out))
        exit_codes.append((mid, bc, mc))
    _req(
        [i[0] for i in outcomes] == [f"MUT-V2-{i:03d}" for i in range(1, 6)]
        and val["uncovered_mutation_ids"] == [m for m, o in outcomes if o != "killed"],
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


def _vreq(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def _find_action_for_digest(
    action_paths: tuple[Path, ...], dig: str, sub: str, occurred_at: str
) -> Mapping[str, object]:
    actions = []
    for ap in action_paths:
        _vreq(not ap.is_symlink(), "linked action")
        try:
            act = validate_action_file(_read_json(ap), subject_commit=sub, now=occurred_at)
        except ContractError:
            continue
        if canonical_action_sha256(act) == dig:
            actions.append(act)
    _vreq(len(actions) == 1, "invalid action binding")
    return actions[0]


def _has_recorded_approval(
    approvals: tuple[Mapping[str, object], ...],
    prefix: Iterable[Mapping[str, Any]],
    act: Mapping[str, object],
    ctx: ApprovalContext,
    occurred_at: str,
    ev_t: datetime,
) -> bool:
    for a in approvals:
        if (
            a.get("approval_type") == "action"
            and a.get("expires_at") == act.get("expires_at")
            and _ap.approval_is_current(a, ctx, now=occurred_at)
            and _timestamp(a.get("approved_at")) <= ev_t
        ):
            for x in prefix:
                pl = x.get("payload")
                if (
                    x.get("event_type") == "approval_recorded"
                    and isinstance(pl, Mapping)
                    and pl.get("approval_type") == "action"
                    and isinstance(pl.get("approvals"), list)
                    and a in pl["approvals"]
                ):
                    return True
    return False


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
    try:
        rec = read_task_record_strict(root, task_id)
        consumed, approvals = _used_action_digests(root, task_id), _action_approvals(root, task_id)
        units = {str(u["decision_unit_id"]): u for u in parse_decision_units(task)}
        action_paths = tuple(
            sorted(resolve_task_path(root, task_id).glob(_V2_MUTATION_ACTION_GLOB))
        )
        matched, sub, c_sha = 0, str(art["subject_commit"]), art.get("classification_input_sha256")
        exp_ref = f"- Evidence ref: `{ev_ref}`"
        exp_dig = f"- Canonical mutation-evidence SHA-256: `{art['mutation_evidence_sha256']}`"
        for idx, ev in enumerate(rec.events):
            if not _is_consumed_action_event(ev):
                continue
            p = ev["payload"]
            dig, uid = p.get("action_sha256"), p.get("decision_unit_id")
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
            _vreq(
                isinstance(uid, str)
                and _unit_supports_targeted_mutation(units.get(uid))
                and p.get("subject_commit") == sub
                and p.get("classification_input_sha256") == c_sha,
                "invalid consumption binding",
            )
            assert isinstance(uid, str)
            occurred_at, ev_t = str(ev["occurred_at"]), _timestamp(ev.get("occurred_at"))
            act = _find_action_for_digest(action_paths, dig, sub, occurred_at)
            _vreq(
                _action_matches_bindings(
                    act, task_id, cls.get("classification_input_sha256"), units, uid
                ),
                "invalid action binding",
            )
            _vreq(
                _has_recorded_approval(
                    approvals,
                    rec.events[:idx],
                    act,
                    _approval_ctx(task_id, uid, task, p_sha, sub, dig),
                    occurred_at,
                    ev_t,
                ),
                "action approval missing",
            )
            binds = _receipt_binding_lines(
                task_id,
                uid,
                dig,
                sub,
                c_sha,
                art["spec_sha256"],
                p_sha,
                art["base_commit"],
                act["expires_at"],
            )
            ok_lines = (
                not any(
                    lines.count(line) != 1
                    for line in (*binds, "- Status: `started`", "- Status: `recorded`", "## Result")
                )
                and not any(
                    sum(line.startswith(f"- {n}:") for line in lines) != 1
                    for n in _RECEIPT_UNIQUE_NAMES
                )
                and sum(line.startswith("- Status:") for line in lines) == 2
                and sum(line.startswith("## Result") for line in lines) == 1
                and lines.index("- Status: `started`")
                < lines.index("## Result")
                < lines.index("- Status: `recorded`")
                < lines.index(exp_ref)
            )
            _vreq(ok_lines, "ambiguous receipt")
            started, completed, generated = (
                _receipt_time(lines, "- Started at"),
                _receipt_time(lines, "- Recorded at"),
                _timestamp(art.get("generated_at")),
            )
            c_path = _relative_path(f".ai/tasks/{task_id}/logs/action-launch-{dig}.json", root=root)
            _vreq(c_path.is_file(), "launch claim missing")
            claim = _read_json(c_path)
            claimed = _timestamp(claim.get("claimed_at"))
            exp_claim = _launch_claim(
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
                and started
                <= ev_t
                <= generated
                <= claimed
                <= completed
                < _timestamp(act["expires_at"]),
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
    ) as err:
        raise _error("Action evidence invalid", "MUTATION_EVIDENCE_BINDING_STALE") from err


def _req_bindings(actual: Mapping[str, object], expected: Mapping[str, object], code: str) -> None:
    for k, exp in expected.items():
        _req(actual.get(k) == exp, code)


def load_targeted_mutation_evidence(
    repository_root: Path, task_id: str, evidence_ref: str
) -> Mapping[str, object]:
    """Fail closed while loading one immutable current evidence artifact."""
    root = Path(repository_root).resolve()
    rid, path = _parse_evidence_ref(root, task_id, evidence_ref)
    val = _read_json(path)
    _verify_envelope_header(task_id, rid, val, expected_version="2.0")
    task, cls, p_sha = _validate_bindings(root, task_id, str(val.get("subject_commit", "")))
    _req_bindings(
        val, _evidence_bindings(task_id, task, cls, p_sha), "MUTATION_EVIDENCE_BINDING_STALE"
    )
    _req(
        val.get("record_id") == rid and _record_time_matches(rid, val.get("generated_at")),
        "MUTATION_EVIDENCE_PATH_INVALID",
    )
    _verify_recorded_action(root, task_id, evidence_ref, val, task, cls, p_sha)
    manifest, mats = _load_manifest(root), subject_materials(root, str(val["subject_commit"]))
    ok_mats = (
        _reviewed_materials_match(mats)
        and val.get("subject_materials_sha256") == _mm.materials_sha256(mats)
        and loaded_engine_matches(root, mats)
    )
    _req(ok_mats, "MUTATION_EVIDENCE_INPUT_MISMATCH")
    for rel in [*(n for n in mats if n.startswith("src/aiflow/")), _MANIFEST_REF]:
        try:
            if not material_file_matches(root, rel, mats[rel]):
                raise ValueError
        except (OSError, KeyError, ValueError) as err:
            raise _error("Implementation drift", "MUTATION_EVIDENCE_INPUT_MISMATCH") from err
    _req_bindings(
        val,
        _manifest_bindings(
            manifest,
            _sha256_bytes(mats[_MANIFEST_REF]),
            _sha256_bytes(mats["src/aiflow/mutation_runner.py"]),
        ),
        "MUTATION_EVIDENCE_INPUT_MISMATCH",
    )
    results = val.get("results")
    ok_res = (
        isinstance(results, list)
        and len(results) == len(manifest.mutations)
        and tuple(i.get("mutation_id") if isinstance(i, Mapping) else None for i in results)
        == tuple(m.mutation_id for m in manifest.mutations)
    )
    _req(ok_res, "MUTATION_EVIDENCE_INPUT_MISMATCH")
    assert isinstance(results, list)
    uncovered: list[str] = []
    for decl, res in zip(manifest.mutations, results, strict=True):
        _req(isinstance(res, dict), "MUTATION_EVIDENCE_INPUT_MISMATCH")
        assert isinstance(res, dict)
        _req_bindings(res, _declaration_dict(decl), "MUTATION_EVIDENCE_INPUT_MISMATCH")
        log_ref = res.get("log_ref")
        _req(
            isinstance(log_ref, str) and log_ref == _log_ref(task_id, rid, decl.mutation_id),
            "MUTATION_EVIDENCE_LOG_INVALID",
        )
        assert isinstance(log_ref, str)
        l_path = _relative_path(log_ref, root=root)
        _req(not l_path.is_symlink() and l_path.is_file(), "MUTATION_EVIDENCE_LOG_INVALID")
        log = _read_hashed_log(l_path, res.get("log_sha256"))
        _req(set(log) == _V2_LOG_KEYS, "MUTATION_EVIDENCE_LOG_INVALID")
        _req_bindings(log, _expected_log_base(res, val), "MUTATION_EVIDENCE_LOG_INVALID")
        _req(
            all(
                _opt_sha(log[n]) == log[n]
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
                    _mp.parse_report(rep, decl.mutation_id, dig)
                except (TypeError, ValueError) as err:
                    raise _error("Report invalid", "MUTATION_EVIDENCE_LOG_INVALID") from err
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


_fact = TargetedMutationFacts


def consume_targeted_mutation_evidence(
    repository_root: Path,
    task_id: str,
    evidence: Mapping[str, object],
    *,
    recorded_artifact: MutationEvidenceArtifact | None = None,
) -> TargetedMutationFacts:
    """Return fail-closed V2 mutation facts from a current immutable artifact."""
    proj: list[object] | None = None
    if recorded_artifact is not None:
        if evidence:
            return _fact(False, "MUTATION_EVIDENCE_PROJECTION_INVALID")
        ev_ref, dig, man_ref = (
            recorded_artifact.evidence_ref,
            recorded_artifact.mutation_evidence_sha256,
            None,
        )
    else:
        mut = evidence.get("targeted_mutation")
        r_ref = mut.get("evidence_ref") if isinstance(mut, Mapping) else None
        r_dig = mut.get("mutation_evidence_sha256") if isinstance(mut, Mapping) else None
        if not isinstance(mut, Mapping) or not isinstance(r_ref, str) or not isinstance(r_dig, str):
            return _fact(False, "MUTATION_EVIDENCE_MISSING")
        man_ref, r_proj = mut.get("manifest_ref"), mut.get("results")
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
    if len(exp) != len(a_res) or (proj is not None and (man_ref != a_man or tuple(proj) != exp)):
        return _fact(
            False,
            "MUTATION_EVIDENCE_PROJECTION_INVALID",
            ev_ref,
            dig,
            a_man if len(exp) != len(a_res) else man_ref,
        )
    if art.get("uncovered_mutation_ids") != [] or any(i.get("outcome") != "killed" for i in exp):
        return _fact(False, "MUTATION_EVIDENCE_NOT_KILLED", ev_ref, dig, a_man, exp)
    return _fact(True, None, ev_ref, dig, a_man, exp)
