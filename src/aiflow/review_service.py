"""Immutable structured REVIEW contexts, records, and finding resolutions."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from aiflow import policy, scope, specification, state, storage
from aiflow.contracts import require_valid_contract
from aiflow.errors import ContractError
from aiflow.freshness import current_classification_input_digest
from aiflow.storage import (
    atomic_write_json,
    canonical_sha256,
    read_task_dict,
    read_task_json,
)
from aiflow.task_service import read_task_record_strict, record_task_event

ReviewStage = Literal["design", "implementation"]
_APPROVABLE = frozenset({"APPROVE", "APPROVE_WITH_CONDITIONS"})
_BLOCKING = frozenset({"critical", "high"})
_GIT_TIMEOUT_SECONDS = 10
_GIT_ENV_OVERRIDES = {
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_NO_LAZY_FETCH": "1",
}
_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
_REVIEW_ID_RE = re.compile(r"REV-[0-9]{4,}")
_FINDING_ID_RE = re.compile(r"RF-[0-9]{3,}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_IMMUTABLE_RECORD_FIELDS = (
    "schema_version",
    "review_id",
    "task_id",
    "review_stage",
    "reviewer",
    "context_sha256",
    "outcome",
    "summary",
)


@dataclass(frozen=True)
class ReviewResult:
    """The immutable files and event written for a review operation."""

    context: Mapping[str, Any]
    record: Mapping[str, Any]
    event_recorded: bool


@dataclass(frozen=True)
class ReviewAssessment:
    """A current structured review suitable for a stage-specific approval."""

    context: Mapping[str, Any]
    record: Mapping[str, Any]


@dataclass(frozen=True)
class _ReviewEventState:
    bindings: dict[str, tuple[ReviewStage, str]]
    latest_rev: dict[str, int]
    resolutions: dict[str, dict[int, str]]
    resolved_findings: dict[str, dict[str, int]]
    latest_recorded_by_stage: dict[ReviewStage, str]


def _need(cond: bool, msg: str, code: str) -> None:
    if not cond:
        raise ContractError(msg, code=code)


def _valid_review_id(value: object) -> bool:
    return isinstance(value, str) and _REVIEW_ID_RE.fullmatch(value) is not None


def _valid_finding_id(value: object) -> bool:
    return isinstance(value, str) and _FINDING_ID_RE.fullmatch(value) is not None


def _valid_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def _preflight_ledger_files(root: Path, tid: str, *, allow_missing_ledger: bool) -> None:
    scope.validate_task_governance_directory(root, tid)
    for name in ("task.yaml", "events.jsonl"):
        scope.validate_task_governance_path(
            root, tid, name, allow_missing=allow_missing_ledger, require_single_link=True
        )
    scope.validate_task_governance_path(
        root, tid, "task.yaml.next", allow_missing=True, require_single_link=True
    )


def _context_digest(context: Mapping[str, object]) -> str:
    try:
        return canonical_sha256({k: v for k, v in context.items() if k != "context_sha256"})
    except UnicodeEncodeError as exc:
        raise ContractError("Unreadable review context", code="REVIEW_STORAGE_INVALID") from exc


def _stage(stage: str) -> ReviewStage:
    _need(stage in {"design", "implementation"}, "Review stage is invalid", "REVIEW_STAGE_INVALID")
    return stage  # type: ignore[return-value]


def _committed_diff_summary(root: Path, base_commit: str, subject_commit: str) -> dict[str, object]:
    """Return deterministic committed-path and numstat facts without patch content."""
    _need(
        isinstance(base_commit, str)
        and _COMMIT_SHA_RE.fullmatch(base_commit) is not None
        and isinstance(subject_commit, str)
        and _COMMIT_SHA_RE.fullmatch(subject_commit) is not None,
        "Invalid diff commit",
        "REVIEW_DIFF_INVALID",
    )
    args = (
        "diff",
        "--numstat",
        "-z",
        "--no-renames",
        "--ignore-submodules=none",
        "--format=",
        base_commit,
        subject_commit,
        "--",
    )
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
            env={**os.environ, **_GIT_ENV_OVERRIDES},
        )
    except subprocess.TimeoutExpired as error:
        raise ContractError("Diff timeout", code="REVIEW_DIFF_TIMEOUT") from error
    except OSError as error:
        raise ContractError("Diff failed", code="REVIEW_DIFF_FAILED") from error
    _need(res.returncode == 0, "Could not summarize review diff", "REVIEW_DIFF_FAILED")
    if not res.stdout:
        return {
            "changed_paths": [],
            "files": [],
            "totals": {"files": 0, "additions": 0, "deletions": 0},
        }
    _need(res.stdout.endswith(b"\x00"), "Invalid diff output", "REVIEW_DIFF_INVALID")
    try:
        records = res.stdout[:-1].decode("utf-8").split("\0")
    except UnicodeDecodeError as error:
        raise ContractError("Diff not UTF-8", code="REVIEW_DIFF_INVALID") from error
    files: list[dict[str, object]] = []
    tot_a = tot_d = 0
    for rec in records:
        _need(bool(rec), "Invalid diff line", "REVIEW_DIFF_INVALID")
        parts = rec.split("\t", maxsplit=2)
        _need(
            len(parts) == 3 and bool(parts[2]) and "\\" not in parts[2],
            "Invalid diff line",
            "REVIEW_DIFF_INVALID",
        )
        a_s, d_s, raw_path = parts
        try:
            norm_path = scope.normalize_repository_path(raw_path)
        except ContractError as error:
            raise ContractError("Invalid diff path", code="REVIEW_DIFF_INVALID") from error
        binary = a_s == "-" and d_s == "-"
        if binary:
            a_n: int | None = None
            d_n: int | None = None
        else:
            try:
                a_n, d_n = int(a_s), int(d_s)
            except ValueError as error:
                raise ContractError("Invalid diff counts", code="REVIEW_DIFF_INVALID") from error
            tot_a, tot_d = tot_a + a_n, tot_d + d_n
        files.append({"path": norm_path, "additions": a_n, "deletions": d_n, "binary": binary})
    files.sort(key=lambda i: str(i["path"]))
    return {
        "changed_paths": [str(i["path"]) for i in files],
        "files": files,
        "totals": {"files": len(files), "additions": tot_a, "deletions": tot_d},
    }


def _verification_summary(ev: Mapping[str, object]) -> dict[str, object]:
    checks = ev.get("checks")
    req = (
        sorted(
            (
                {"check_id": c.get("check_id"), "status": c.get("status")}
                for c in checks
                if isinstance(c, Mapping) and c.get("required") is True
            ),
            key=lambda i: str(i["check_id"]),
        )
        if isinstance(checks, list)
        else []
    )
    return {
        "verification_level": ev.get("verification_level"),
        "required_checks": req,
        "unverified_scenarios": ev.get("unverified_scenarios"),
        "reproduce_command": ev.get("reproduce_command"),
    }


def _inspect_review_events(
    events: Sequence[Mapping[str, object]], *, code: str = "REVIEW_RECORD_INVALID"
) -> _ReviewEventState:
    bindings: dict[str, tuple[ReviewStage, str]] = {}
    latest_rev: dict[str, int] = {}
    resolutions: dict[str, dict[int, str]] = {}
    resolved_findings: dict[str, dict[str, int]] = {}
    latest_recorded_by_stage: dict[ReviewStage, str] = {}
    for ev in events:
        kind = ev.get("event_type")
        if kind not in {"review_recorded", "review_finding_resolved"}:
            continue
        pl = ev.get("payload")
        _need(isinstance(pl, Mapping), "Review event payload is invalid", code)
        assert isinstance(pl, Mapping)
        rid, rev = pl.get("review_id"), pl.get("revision")
        _need(
            _valid_review_id(rid) and type(rev) is int and rev >= 1, "Review event is invalid", code
        )
        assert isinstance(rid, str) and isinstance(rev, int)
        if kind == "review_recorded":
            stg, digest = pl.get("review_stage"), pl.get("context_sha256")
            _need(
                rev == 1
                and isinstance(stg, str)
                and stg in {"design", "implementation"}
                and _valid_sha256(digest)
                and rid not in bindings,
                "Review recorded event is invalid",
                code,
            )
            assert isinstance(stg, str) and isinstance(digest, str)
            stage_val: ReviewStage = stg  # type: ignore[assignment]
            bindings[rid] = (stage_val, digest)
            latest_rev[rid] = 1
            resolutions[rid] = {}
            resolved_findings[rid] = {}
            latest_recorded_by_stage[stage_val] = rid
        else:
            fid = pl.get("finding_id")
            _need(rid in bindings, "Review finding resolved before review recorded", code)
            _need(
                rev == latest_rev[rid] + 1 and rev >= 2,
                "Review resolution revision is not contiguous",
                code,
            )
            _need(_valid_finding_id(fid), "Review finding ID is invalid", code)
            assert isinstance(fid, str)
            _need(
                fid not in resolved_findings[rid],
                "Review finding already resolved in event log",
                code,
            )
            latest_rev[rid] = rev
            resolutions[rid][rev] = fid
            resolved_findings[rid][fid] = rev
    return _ReviewEventState(
        bindings=bindings,
        latest_rev=latest_rev,
        resolutions=resolutions,
        resolved_findings=resolved_findings,
        latest_recorded_by_stage=latest_recorded_by_stage,
    )


def latest_review_event_from_log(
    events: Sequence[Mapping[str, object]], stage: str, *, strict_code: str | None = None
) -> tuple[str, int] | None:
    """Resolve the latest review ID/revision for ``stage`` from event history."""
    ev_state = _inspect_review_events(events, code=strict_code or "REVIEW_RECORD_INVALID")
    if stage not in {"design", "implementation"}:
        return None
    stage_key: ReviewStage = stage  # type: ignore[assignment]
    rid = ev_state.latest_recorded_by_stage.get(stage_key)
    if rid is None:
        return None
    return (rid, ev_state.latest_rev[rid])


def build_review_context(repository_root: Path, task_id: str, stage: str) -> Mapping[str, Any]:
    """Build a deterministic minimal context bound to current governed facts."""
    rev_stage, root, tid = _stage(stage), repository_root.resolve(), task_id
    _preflight_ledger_files(root, tid, allow_missing_ledger=True)
    scope.validate_task_governance_path(
        root, tid, "classification.json", allow_missing=True, require_single_link=True
    )
    scope.validate_task_governance_path(
        root, tid, "spec.md", allow_missing=False, require_single_link=True
    )
    if rev_stage == "implementation":
        scope.validate_task_governance_path(
            root, tid, "evidence.json", allow_missing=True, require_single_link=True
        )
    rec = read_task_record_strict(root, tid)
    task = rec.task
    cls = read_task_dict(
        root,
        tid,
        "classification.json",
        contract_name="classification",
        code="REVIEW_CLASSIFICATION_INVALID",
    )
    pol, node_pol = policy.load_trusted_policy(root)
    spec_sha = specification.specification_digest(
        storage.read_spec_text(root, tid, code="REVIEW_SPEC_READ_FAILED")
    )
    units = task.get("decision_units")
    if not isinstance(units, list):
        raise ContractError("Invalid decision units", code="REVIEW_CONTEXT_INVALID")
    uids = [str(u.get("decision_unit_id")) for u in units if isinstance(u, Mapping)]
    digest, _ = current_classification_input_digest(task, units, cls, rec.events)
    decisions = [
        {k: u.get(k) for k in ("decision_unit_id", "goal", "impact_scope", "planned_actions")}
        for u in units
        if isinstance(u, Mapping)
    ]
    content: dict[str, object] = {
        "goal": task.get("goal"),
        "allowed_scope": task.get("allowed_scope"),
        "decision_units": decisions,
        "route": cls.get("effective_route"),
        "verification_level": cls.get("effective_verification_level"),
    }
    ctx: dict[str, Any] = {
        "schema_version": "1.0",
        "review_stage": rev_stage,
        "task_id": tid,
        "decision_unit_ids": uids,
        **{k: task.get(k) for k in ("repository_id", "branch", "base_commit")},
        "spec_sha256": spec_sha,
        "policy_sha256": pol.sha256,
        "classification_input_sha256": digest,
        "content": content,
    }
    if rev_stage == "implementation":
        from aiflow import evidence as ev_mod

        subj, base = task.get("subject_commit"), task.get("base_commit")
        if not isinstance(subj, str):
            raise ContractError("Subject required", code="REVIEW_SUBJECT_MISSING")
        ev = read_task_json(root, tid, "evidence.json", contract_name="evidence")
        if not isinstance(ev, dict) or ev.get("conclusion") != "passed":
            raise ContractError("Passed evidence required", code="REVIEW_EVIDENCE_INVALID")
        ctx["subject_commit"] = subj
        if node_pol:
            from aiflow.node_execution import recheck_node_evidence

            nfacts = recheck_node_evidence(root, tid, ev)
            _need(
                nfacts.current and nfacts.passed,
                "Current Node evidence required",
                "REVIEW_EVIDENCE_INVALID",
            )
            is_v2 = ev.get("schema_version") == "3.2" and ev.get("verification_level") == "V2"
        else:
            is_v2 = ev.get("schema_version") == "2.0"
        if is_v2:
            try:
                ev_mod.validate_v2_snapshot(ev)
            except ContractError as error:
                raise ContractError(
                    "Current V2 evidence required", code="REVIEW_EVIDENCE_INVALID"
                ) from error
            snap = ev.get("verification_snapshot_sha256")
            _need(isinstance(snap, str), "V2 snapshot required", "REVIEW_EVIDENCE_INVALID")
            ctx.update(schema_version="2.0", verification_snapshot_sha256=snap)
        else:
            ctx["evidence_sha256"] = nfacts.evidence_sha256 if node_pol else canonical_sha256(ev)
        if not isinstance(base, str):
            raise ContractError("Base commit required", code="REVIEW_BASE_MISSING")
        content["diff_summary"] = _committed_diff_summary(root, base, subj)
        vsum = _verification_summary(ev)
        if node_pol:
            vsum.update(
                materials_sha256=nfacts.materials_sha256,
                node_binding_sha256=ev.get("node_binding_sha256"),
            )
        content["verification_summary"] = vsum
    ctx["context_sha256"] = _context_digest(ctx)
    require_valid_contract("review-context", ctx)
    return ctx


def validate_review_context(context: Mapping[str, object]) -> None:
    """Validate a structured context and its canonical hash."""
    _need(
        _valid_sha256(context.get("context_sha256")),
        "Invalid context hash",
        "REVIEW_RECORD_INVALID",
    )
    require_valid_contract("review-context", context)
    _need(
        context.get("context_sha256") == _context_digest(context),
        "Invalid context hash",
        "REVIEW_CONTEXT_HASH_INVALID",
    )


def _validate_findings(rec: Mapping[str, object]) -> None:
    fs = rec.get("findings")
    if not isinstance(fs, list):
        return
    ids: list[str] = []
    for f in fs:
        if isinstance(f, Mapping):
            fid = f.get("finding_id")
            _need(_valid_finding_id(fid), "Invalid finding ID", "REVIEW_RECORD_INVALID")
            assert isinstance(fid, str)
            ids.append(fid)
    _need(len(ids) == len(set(ids)), "Duplicate finding IDs", "REVIEW_FINDING_DUPLICATE")
    if rec.get("outcome") in _APPROVABLE:
        unres = any(
            isinstance(f, Mapping)
            and f.get("severity") in _BLOCKING
            and f.get("status") != "resolved"
            for f in fs
        )
        _need(not unres, "Unresolved high-severity findings", "REVIEW_FINDING_UNRESOLVED")


def validate_review_record(record: Mapping[str, object], context: Mapping[str, object]) -> None:
    """Validate immutable record shape, stage/task binding, and its context reference."""
    validate_review_context(context)
    _need(_valid_review_id(record.get("review_id")), "Invalid review ID", "REVIEW_RECORD_INVALID")
    _need(
        _valid_sha256(record.get("context_sha256")),
        "Invalid context hash",
        "REVIEW_RECORD_INVALID",
    )
    fs = record.get("findings")
    if isinstance(fs, list):
        for f in fs:
            if isinstance(f, Mapping):
                _need(
                    _valid_finding_id(f.get("finding_id")),
                    "Invalid finding ID",
                    "REVIEW_RECORD_INVALID",
                )
    require_valid_contract("review-record", record)
    _need(
        all(record.get(k) == context.get(k) for k in ("task_id", "review_stage", "context_sha256")),
        "Review context mismatch",
        "REVIEW_CONTEXT_MISMATCH",
    )
    _validate_findings(record)


def review_is_approvable(record: Mapping[str, object]) -> bool:
    """Return whether the reviewed conclusion can support an approval."""
    try:
        _validate_findings(record)
    except ContractError:
        return False
    return record.get("outcome") in _APPROVABLE


def _record_path(root: Path, tid: str, rid: str, rev: int) -> Path:
    _need(
        _valid_review_id(rid) and type(rev) is int and rev >= 1,
        "Invalid review ID",
        "REVIEW_RECORD_INVALID",
    )
    return scope.validate_task_governance_path(
        root, tid, "reviews", f"{rid}-r{rev:04d}.json", allow_missing=True, require_single_link=True
    )


def _list_directory_names(directory: Path) -> list[str]:
    try:
        with os.scandir(directory) as entries:
            return [entry.name for entry in entries]
    except OSError as exc:
        raise ContractError(
            "Could not enumerate review directory",
            code="REVIEW_STORAGE_INVALID",
        ) from exc


def _list_matching_files(directory: Path, pattern: str) -> list[Path]:
    pat_folded = pattern.casefold()
    matched = [
        directory / name
        for name in _list_directory_names(directory)
        if fnmatch.fnmatchcase(name.casefold(), pat_folded)
    ]
    return sorted(matched)


def _assert_no_case_alias(directory: Path, expected_name: str, *, message: str, code: str) -> None:
    if not directory.is_dir():
        return
    target_folded = expected_name.casefold()
    for name in _list_directory_names(directory):
        if name.casefold() == target_folded and name != expected_name:
            raise ContractError(message, code=code)


def _canonical_bytes_strict(value: Mapping[str, object], *, code: str) -> bytes:
    try:
        return storage.canonical_json_bytes(dict(value))
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ContractError("Unreadable review", code=code) from exc


def _preflight_immutable_target(
    path: Path,
    value: Mapping[str, object],
    *,
    expected_name: str | None = None,
    validate_context: bool = False,
) -> bool:
    target_name = expected_name or path.name
    _assert_no_case_alias(
        path.parent,
        target_name,
        message="Invalid context filename" if validate_context else "Invalid review filename",
        code="REVIEW_CONTEXT_HASH_INVALID" if validate_context else "REVIEW_RECORD_INVALID",
    )
    expected_bytes = _canonical_bytes_strict(
        value,
        code="REVIEW_CONTEXT_INVALID" if validate_context else "REVIEW_RECORD_INVALID",
    )
    if path.is_file():
        try:
            existing = storage.read_json_object(
                path, message="Unreadable review", code="REVIEW_STORAGE_INVALID"
            )
        except ValueError as exc:
            raise ContractError("Unreadable review", code="REVIEW_STORAGE_INVALID") from exc
        existing_bytes = _canonical_bytes_strict(existing, code="REVIEW_STORAGE_INVALID")
        if validate_context:
            validate_review_context(existing)
        _need(
            existing_bytes == expected_bytes,
            "Immutable review conflict",
            "REVIEW_IMMUTABLE_CONFLICT",
        )
        return True
    return False


def _ensure_review_event(
    root: Path,
    tid: str,
    et: str,
    actor: str,
    rid: str,
    rev: int,
    *,
    fid: str | None = None,
    **extra: object,
) -> bool:
    exists = any(
        ev.get("event_type") == et
        and isinstance(pl := ev.get("payload"), Mapping)
        and pl.get("review_id") == rid
        and pl.get("revision") == rev
        and (fid is None or pl.get("finding_id") == fid)
        for ev in read_task_record_strict(root, tid).events
    )
    if exists:
        return False
    ev_pl: dict[str, object] = {"review_id": rid, "revision": rev, **extra}
    if fid is not None:
        ev_pl["finding_id"] = fid
    record_task_event(root, tid, event_type=et, actor=actor, payload=ev_pl)
    return True


def _load_rev_file(root: Path, tid: str, path: Path) -> tuple[dict[str, Any], str, int]:
    scope.validate_task_governance_path(
        root, tid, "reviews", path.name, allow_missing=False, require_single_link=True
    )
    try:
        val = read_task_dict(
            root,
            tid,
            Path("reviews") / path.name,
            contract_name="review-record",
            code="REVIEW_RECORD_INVALID",
        )
    except ValueError as exc:
        raise ContractError("Unreadable review", code="REVIEW_STORAGE_INVALID") from exc
    _canonical_bytes_strict(val, code="REVIEW_STORAGE_INVALID")
    _need(val.get("task_id") == tid, "Review task mismatch", "REVIEW_RECORD_INVALID")
    rid, rev = val.get("review_id"), val.get("revision")
    _need(
        _valid_review_id(rid) and type(rev) is int and rev >= 1,
        "Invalid review record",
        "REVIEW_RECORD_INVALID",
    )
    assert isinstance(rid, str) and isinstance(rev, int)
    _need(path.name == f"{rid}-r{rev:04d}.json", "Invalid review filename", "REVIEW_RECORD_INVALID")
    return val, rid, rev


def _read_ctx(
    root: Path, tid: str, digest: object, code: str = "REVIEW_CONTEXT_MISMATCH"
) -> dict[str, Any]:
    _need(_valid_sha256(digest), "Invalid review context", code)
    assert isinstance(digest, str)
    expected_name = f"{digest}.json"
    ctx_path = scope.validate_task_governance_path(
        root,
        tid,
        "review-contexts",
        expected_name,
        allow_missing=True,
        require_single_link=True,
    )
    _assert_no_case_alias(
        ctx_path.parent,
        expected_name,
        message="Invalid context filename",
        code="REVIEW_CONTEXT_HASH_INVALID",
    )
    _need(ctx_path.is_file(), "Missing review context", code)
    try:
        val = read_task_dict(
            root,
            tid,
            Path("review-contexts") / expected_name,
            contract_name="review-context",
            code=code,
        )
    except ValueError as exc:
        raise ContractError("Unreadable review", code="REVIEW_STORAGE_INVALID") from exc
    _canonical_bytes_strict(val, code="REVIEW_STORAGE_INVALID")
    return val


def _load_review_revisions(root: Path, tid: str, review_id: str) -> list[dict[str, Any]]:
    _need(_valid_review_id(review_id), "Invalid review ID", "REVIEW_RECORD_INVALID")
    rev_dir = scope.validate_task_governance_path(
        root, tid, "reviews", allow_missing=True, expect_dir=True
    )
    if not rev_dir.is_dir():
        return []
    recs: list[dict[str, Any]] = []
    for p in _list_matching_files(rev_dir, f"{review_id}-r*.json"):
        val, rid, _ = _load_rev_file(root, tid, p)
        _need(rid == review_id, "Invalid review filename", "REVIEW_RECORD_INVALID")
        recs.append(val)
    return recs


def _validate_review_chain(
    recs: Sequence[Mapping[str, Any]],
    ctx: Mapping[str, object],
    *,
    expected_binding: tuple[ReviewStage, str] | None = None,
) -> tuple[dict[str, Any], dict[int, str]]:
    _need(bool(recs), "Review chain is empty", "REVIEW_RECORD_INVALID")
    ordered = sorted(
        recs, key=lambda r: int(r["revision"]) if type(r.get("revision")) is int else -1
    )
    for idx, rec in enumerate(ordered, start=1):
        _need(
            type(rec.get("revision")) is int and rec["revision"] == idx,
            "Review revision chain is not contiguous",
            "REVIEW_RECORD_INVALID",
        )
        validate_review_record(rec, ctx)
    r1 = ordered[0]
    if expected_binding is not None:
        exp_stage, exp_digest = expected_binding
        _need(
            r1.get("review_stage") == exp_stage and r1.get("context_sha256") == exp_digest,
            "Review context mismatch",
            "REVIEW_CONTEXT_MISMATCH",
        )
    resolved_by_rev: dict[int, str] = {}
    for prev_r, curr_r in zip(ordered, ordered[1:], strict=False):
        rev_num = int(curr_r["revision"])
        for field in _IMMUTABLE_RECORD_FIELDS:
            _need(
                curr_r.get(field) == r1.get(field),
                "Immutable review field changed across revisions",
                "REVIEW_RECORD_INVALID",
            )
        prev_fs, curr_fs = prev_r.get("findings"), curr_r.get("findings")
        _need(
            isinstance(prev_fs, list)
            and isinstance(curr_fs, list)
            and len(prev_fs) == len(curr_fs),
            "Review findings list changed across revisions",
            "REVIEW_RECORD_INVALID",
        )
        assert isinstance(prev_fs, list) and isinstance(curr_fs, list)
        transitions: list[str] = []
        for pf, cf in zip(prev_fs, curr_fs, strict=True):
            if pf == cf:
                continue
            pf_base = {k: v for k, v in pf.items() if k not in {"status", "resolution"}}
            cf_base = {k: v for k, v in cf.items() if k not in {"status", "resolution"}}
            ok_transition = (
                pf.get("status") == "open"
                and cf.get("status") == "resolved"
                and pf_base == cf_base
                and isinstance(cf.get("resolution"), Mapping)
            )
            _need(
                ok_transition,
                "Invalid finding transition across revisions",
                "REVIEW_RECORD_INVALID",
            )
            transitions.append(str(cf["finding_id"]))
        _need(
            len(transitions) == 1,
            "Revision must resolve exactly one finding",
            "REVIEW_RECORD_INVALID",
        )
        resolved_by_rev[rev_num] = transitions[0]
    return dict(ordered[-1]), resolved_by_rev


def _verify_recorded_reviews_against_disk(
    root: Path,
    tid: str,
    ev_state: _ReviewEventState,
    *,
    defer_resolution_mismatch_for: str | None = None,
) -> None:
    scope.validate_task_governance_path(root, tid, "reviews", allow_missing=True, expect_dir=True)
    scope.validate_task_governance_path(
        root, tid, "review-contexts", allow_missing=True, expect_dir=True
    )
    for rid, (ev_stage, ev_digest) in ev_state.bindings.items():
        recs = _load_review_revisions(root, tid, rid)
        _need(bool(recs), "Recorded review r1 is missing", "REVIEW_RECORD_INVALID")
        saved_ctx = _read_ctx(root, tid, ev_digest, code="REVIEW_CONTEXT_MISMATCH")
        validate_review_context(saved_ctx)
        _need(
            saved_ctx.get("review_stage") == ev_stage
            and saved_ctx.get("context_sha256") == ev_digest,
            "Review context mismatch",
            "REVIEW_CONTEXT_MISMATCH",
        )
        latest_rec, resolved_by_rev = _validate_review_chain(
            recs, saved_ctx, expected_binding=(ev_stage, ev_digest)
        )
        logged_latest = ev_state.latest_rev[rid]
        disk_latest = int(latest_rec["revision"])
        _need(
            disk_latest >= logged_latest,
            "Review revision state mismatch",
            "REVIEW_RECORD_INVALID",
        )
        if rid != defer_resolution_mismatch_for:
            _need(
                all(
                    resolved_by_rev.get(rev_num) == fid
                    for rev_num, fid in ev_state.resolutions[rid].items()
                ),
                "Review revision state mismatch",
                "REVIEW_RECORD_INVALID",
            )


def _pending_unregistered_reviews(
    root: Path, tid: str, ev_state: _ReviewEventState
) -> tuple[dict[ReviewStage, dict[str, dict[str, Any]]], set[ReviewStage]]:
    pending: dict[ReviewStage, dict[str, dict[str, Any]]] = {"design": {}, "implementation": {}}
    unlogged_registered_stages: set[ReviewStage] = set()
    rev_dir = scope.validate_task_governance_path(
        root, tid, "reviews", allow_missing=True, expect_dir=True
    )
    if not rev_dir.is_dir():
        return pending, unlogged_registered_stages
    for p in _list_matching_files(rev_dir, "REV-*-r*.json"):
        val, rid, rev = _load_rev_file(root, tid, p)
        if rid in ev_state.bindings:
            ev_stage, _ = ev_state.bindings[rid]
            if rev > ev_state.latest_rev[rid]:
                unlogged_registered_stages.add(ev_stage)
            continue
        _need(rev == 1, "Unregistered review revision is not initial", "REVIEW_IMMUTABLE_CONFLICT")
        r_stage = _stage(str(val.get("review_stage")))
        _need(
            rid not in pending[r_stage],
            "Duplicate unregistered review",
            "REVIEW_IMMUTABLE_CONFLICT",
        )
        saved_ctx = _read_ctx(root, tid, val.get("context_sha256"), code="REVIEW_CONTEXT_MISMATCH")
        validate_review_record(val, saved_ctx)
        pending[r_stage][rid] = val
    return pending, unlogged_registered_stages


def record_review(
    repository_root: Path, task_id: str, *, input_path: Path | Mapping[str, object], actor: str
) -> ReviewResult:
    """Persist an immutable structured review record; exact replay is idempotent."""
    n_act, root, tid = actor.strip(), repository_root.resolve(), task_id
    _need(bool(n_act), "Review actor is required", "REVIEW_ACTOR_INVALID")
    _preflight_ledger_files(root, tid, allow_missing_ledger=False)
    if isinstance(input_path, Path):
        try:
            cand = storage.read_json_object(
                input_path,
                message="Invalid review input",
                code="REVIEW_INPUT_INVALID",
                error_cls=ContractError,
            )
        except ValueError as exc:
            raise ContractError("Invalid review input", code="REVIEW_INPUT_INVALID") from exc
    else:
        cand = dict(input_path)
    _need(isinstance(cand, dict), "Invalid review input", "REVIEW_INPUT_INVALID")
    _need(_valid_review_id(cand.get("review_id")), "Invalid review ID", "REVIEW_RECORD_INVALID")
    cand_fs = cand.get("findings")
    if isinstance(cand_fs, list):
        for f in cand_fs:
            if isinstance(f, Mapping):
                _need(
                    _valid_finding_id(f.get("finding_id")),
                    "Invalid finding ID",
                    "REVIEW_RECORD_INVALID",
                )
    stage = _stage(str(cand.get("review_stage")))
    ctx = dict(build_review_context(root, tid, stage))
    _need(
        _valid_sha256(cand.get("context_sha256")), "Invalid context hash", "REVIEW_RECORD_INVALID"
    )
    _need(
        cand.get("context_sha256") == ctx["context_sha256"],
        "Context hash mismatch",
        "REVIEW_CONTEXT_MISMATCH",
    )
    _need(cand.get("task_id") in (None, tid), "Task mismatch", "REVIEW_CONTEXT_MISMATCH")
    _need(cand.get("reviewer") in (None, n_act), "Actor mismatch", "REVIEW_ACTOR_INVALID")
    cand.update(task_id=tid, reviewer=n_act)
    cand.setdefault("schema_version", "1.0")
    cand.setdefault("revision", 1)
    _need(
        type(cand["revision"]) is int and cand["revision"] == 1,
        "Initial revision must be 1",
        "REVIEW_REVISION_INVALID",
    )
    validate_review_record(cand, ctx)
    rid, rev = str(cand["review_id"]), 1
    ctx_digest = str(ctx["context_sha256"])
    task_rec = read_task_record_strict(root, tid)
    ev_state = _inspect_review_events(task_rec.events, code="REVIEW_RECORD_INVALID")
    scope.validate_task_governance_path(
        root, tid, "review-contexts", allow_missing=True, expect_dir=True
    )
    scope.validate_task_governance_path(root, tid, "reviews", allow_missing=True, expect_dir=True)
    ctx_path = scope.validate_task_governance_path(
        root,
        tid,
        "review-contexts",
        f"{ctx_digest}.json",
        allow_missing=True,
        require_single_link=True,
    )
    rev_path = _record_path(root, tid, rid, rev)
    ctx_exists = _preflight_immutable_target(
        ctx_path, ctx, expected_name=f"{ctx_digest}.json", validate_context=True
    )
    rev_exists = _preflight_immutable_target(rev_path, cand, expected_name=f"{rid}-r{rev:04d}.json")
    if rid in ev_state.bindings:
        ev_stage, ev_digest = ev_state.bindings[rid]
        _need(
            ev_stage == stage and ev_digest == ctx_digest and ctx_exists and rev_exists,
            "Immutable review conflict",
            "REVIEW_IMMUTABLE_CONFLICT",
        )
    _verify_recorded_reviews_against_disk(root, tid, ev_state)
    pending, unlogged_registered_stages = _pending_unregistered_reviews(root, tid, ev_state)
    _need(
        not any(p_rid != rid for p_rid in pending[stage]),
        "Pending unregistered review blocks new review",
        "REVIEW_IMMUTABLE_CONFLICT",
    )
    _need(
        stage not in unlogged_registered_stages,
        "Unlogged review revision blocks new review",
        "REVIEW_IMMUTABLE_CONFLICT",
    )
    if not ctx_exists:
        atomic_write_json(ctx_path, ctx)
    if not rev_exists:
        atomic_write_json(rev_path, cand)
    if rid in ev_state.bindings:
        return ReviewResult(ctx, cand, False)
    ev_rec = _ensure_review_event(
        root,
        tid,
        "review_recorded",
        actor,
        rid,
        rev,
        review_stage=stage,
        context_sha256=ctx_digest,
    )
    return ReviewResult(ctx, cand, ev_rec)


def list_review_records(
    repository_root: Path, task_id: str, *, stage: str | None = None
) -> tuple[Mapping[str, Any], ...]:
    """Return validated latest immutable revisions, optionally for one stage."""
    sel_stage = _stage(stage) if stage is not None else None
    root, tid = repository_root.resolve(), task_id
    scope.validate_task_governance_directory(root, tid)
    rev_dir = scope.validate_task_governance_path(
        root, tid, "reviews", allow_missing=True, expect_dir=True
    )
    if not rev_dir.is_dir():
        return ()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for p in _list_matching_files(rev_dir, "REV-*-r*.json"):
        val, rid, _ = _load_rev_file(root, tid, p)
        grouped.setdefault(rid, []).append(val)
    result: list[Mapping[str, Any]] = []
    for rid in sorted(grouped):
        recs = grouped[rid]
        if sel_stage is not None and all(r.get("review_stage") != sel_stage for r in recs):
            continue
        r_first = min(recs, key=lambda r: int(r["revision"]))
        ctx = _read_ctx(root, tid, r_first.get("context_sha256"))
        latest_rec, _ = _validate_review_chain(recs, ctx)
        if sel_stage is not None and latest_rec.get("review_stage") != sel_stage:
            continue
        result.append(latest_rec)
    return tuple(result)


def validate_review_artifacts(repository_root: Path, task_id: str) -> None:
    """Validate every immutable context and record, including historical revisions."""
    root, tid = repository_root.resolve(), task_id
    scope.validate_task_governance_directory(root, tid)
    contexts: dict[str, dict[str, Any]] = {}
    ctx_dir = scope.validate_task_governance_path(
        root, tid, "review-contexts", allow_missing=True, expect_dir=True
    )
    if ctx_dir.is_dir():
        for p in _list_matching_files(ctx_dir, "*.json"):
            val = _read_ctx(root, tid, p.stem, code="REVIEW_CONTEXT_INVALID")
            validate_review_context(val)
            d = str(val["context_sha256"])
            _need(p.name == f"{d}.json", "Invalid context filename", "REVIEW_CONTEXT_HASH_INVALID")
            contexts[d] = val
    rev_dir = scope.validate_task_governance_path(
        root, tid, "reviews", allow_missing=True, expect_dir=True
    )
    if rev_dir.is_dir():
        grouped: dict[str, list[dict[str, Any]]] = {}
        for p in _list_matching_files(rev_dir, "*.json"):
            val, rid, _ = _load_rev_file(root, tid, p)
            grouped.setdefault(rid, []).append(val)
        for rid in sorted(grouped):
            recs = grouped[rid]
            for val in recs:
                if str(val["context_sha256"]) not in contexts:
                    raise ContractError("Missing review context", code="REVIEW_CONTEXT_MISMATCH")
            r_first = min(recs, key=lambda r: int(r["revision"]))
            _validate_review_chain(recs, contexts[str(r_first["context_sha256"])])


def resolve_review_finding(
    repository_root: Path, task_id: str, *, review_id: str, finding_id: str, reason: str, actor: str
) -> ReviewResult:
    """Append a revision resolving one open finding without changing history."""
    n_act, n_rsn, root, tid = actor.strip(), reason.strip(), repository_root.resolve(), task_id
    _need(bool(n_act and n_rsn), "Invalid resolution", "REVIEW_RESOLUTION_INVALID")
    _need(_valid_review_id(review_id), "Invalid review ID", "REVIEW_RECORD_INVALID")
    _need(_valid_finding_id(finding_id), "Invalid finding ID", "REVIEW_RECORD_INVALID")
    _preflight_ledger_files(root, tid, allow_missing_ledger=False)
    task_rec = read_task_record_strict(root, tid)
    ev_state = _inspect_review_events(task_rec.events, code="REVIEW_RECORD_INVALID")
    _verify_recorded_reviews_against_disk(
        root, tid, ev_state, defer_resolution_mismatch_for=review_id
    )
    pending, _ = _pending_unregistered_reviews(root, tid, ev_state)
    _need(
        review_id in ev_state.bindings,
        "Review is not recorded in event log",
        "REVIEW_CONTEXT_MISMATCH",
    )
    rec_stage, rec_digest = ev_state.bindings[review_id]
    _need(
        not pending[rec_stage],
        "Pending unregistered review blocks finding resolution",
        "REVIEW_IMMUTABLE_CONFLICT",
    )
    recs = _load_review_revisions(root, tid, review_id)
    _need(bool(recs), "Missing review record", "REVIEW_RECORD_MISSING")
    ctx = _read_ctx(root, tid, rec_digest, code="REVIEW_CONTEXT_MISMATCH")
    prev, resolved_by_rev = _validate_review_chain(
        recs, ctx, expected_binding=(rec_stage, rec_digest)
    )
    cand = json.loads(json.dumps(prev))
    cand["revision"], cand["recorded_at"] = int(prev["revision"]) + 1, state.utc_timestamp()
    changed = False
    for f in cand["findings"]:
        if f["finding_id"] != finding_id:
            continue
        if f["status"] == "resolved":
            res = f.get("resolution")
            same = (
                isinstance(res, dict) and res.get("reason") == n_rsn and res.get("actor") == n_act
            )
            _need(same, "Finding already resolved", "REVIEW_FINDING_RESOLVED")
            resolved_rev = next(
                (rv for rv, fid in resolved_by_rev.items() if fid == finding_id), None
            )
            if resolved_rev is None:
                _need(
                    all(
                        resolved_by_rev.get(rv) == f_id
                        for rv, f_id in ev_state.resolutions[review_id].items()
                    ),
                    "Review revision state mismatch",
                    "REVIEW_RECORD_INVALID",
                )
                return ReviewResult(ctx, prev, False)
            if finding_id in ev_state.resolved_findings[review_id]:
                _need(
                    ev_state.resolved_findings[review_id][finding_id] == resolved_rev,
                    "Immutable review conflict",
                    "REVIEW_IMMUTABLE_CONFLICT",
                )
                _need(
                    all(
                        resolved_by_rev.get(rv) == f_id
                        for rv, f_id in ev_state.resolutions[review_id].items()
                    ),
                    "Review revision state mismatch",
                    "REVIEW_RECORD_INVALID",
                )
                return ReviewResult(ctx, prev, False)
            _need(
                ev_state.latest_recorded_by_stage.get(rec_stage) == review_id,
                "Review record is stale",
                "REVIEW_RECORD_STALE",
            )
            earlier = {rv: fid for rv, fid in resolved_by_rev.items() if rv < resolved_rev}
            tail_ok = (
                resolved_rev == int(prev["revision"])
                and ev_state.latest_rev[review_id] == resolved_rev - 1
                and ev_state.resolutions[review_id] == earlier
            )
            _need(tail_ok, "Immutable review conflict", "REVIEW_IMMUTABLE_CONFLICT")
            ev_rec = _ensure_review_event(
                root,
                tid,
                "review_finding_resolved",
                actor,
                review_id,
                resolved_rev,
                fid=finding_id,
            )
            return ReviewResult(ctx, prev, ev_rec)
        f["status"] = "resolved"
        f["resolution"] = {"reason": n_rsn, "actor": n_act, "resolved_at": cand["recorded_at"]}
        changed = True
    _need(changed, "Finding missing", "REVIEW_FINDING_MISSING")
    _need(
        ev_state.latest_recorded_by_stage.get(rec_stage) == review_id,
        "Review record is stale",
        "REVIEW_RECORD_STALE",
    )
    _need(
        ev_state.latest_rev[review_id] == int(prev["revision"])
        and ev_state.resolutions[review_id] == resolved_by_rev,
        "Immutable review conflict",
        "REVIEW_IMMUTABLE_CONFLICT",
    )
    validate_review_record(cand, ctx)
    rev_num = int(cand["revision"])
    next_path = _record_path(root, tid, review_id, rev_num)
    if not _preflight_immutable_target(
        next_path, cand, expected_name=f"{review_id}-r{rev_num:04d}.json"
    ):
        atomic_write_json(next_path, cand)
    _ensure_review_event(
        root, tid, "review_finding_resolved", actor, review_id, rev_num, fid=finding_id
    )
    return ReviewResult(ctx, cand, True)


def latest_review_assessment(
    repository_root: Path,
    task_id: str,
    stage: str,
    decision_unit_ids: Sequence[str] | None = None,
    evidence_sha256: str | None = None,
    verification_snapshot_sha256: str | None = None,
) -> ReviewAssessment:
    """Return the latest current, approvable review for one stage or raise a stable error."""
    rev_stage, root, tid = _stage(stage), repository_root.resolve(), task_id
    _preflight_ledger_files(root, tid, allow_missing_ledger=True)
    expected = build_review_context(root, tid, rev_stage)
    task_rec = read_task_record_strict(root, tid)
    ev_state = _inspect_review_events(task_rec.events, code="REVIEW_RECORD_INVALID")
    _verify_recorded_reviews_against_disk(root, tid, ev_state)
    pending, _ = _pending_unregistered_reviews(root, tid, ev_state)
    _need(
        not pending[rev_stage],
        "Pending unregistered review blocks assessment",
        "REVIEW_IMMUTABLE_CONFLICT",
    )
    ev_ref = latest_review_event_from_log(
        task_rec.events, rev_stage, strict_code="REVIEW_RECORD_INVALID"
    )
    if ev_ref is None:
        raise ContractError("Current review missing", code="REVIEW_RECORD_MISSING")
    sel_rid, sel_rev = ev_ref
    _, rec_digest = ev_state.bindings[sel_rid]
    sel_recs = _load_review_revisions(root, tid, sel_rid)
    _need(bool(sel_recs), "Current review missing", "REVIEW_RECORD_MISSING")
    saved_ctx = _read_ctx(root, tid, rec_digest, code="REVIEW_CONTEXT_MISMATCH")
    validate_review_context(saved_ctx)
    selected, resolved_by_rev = _validate_review_chain(
        sel_recs, saved_ctx, expected_binding=(rev_stage, rec_digest)
    )
    _need(
        selected["revision"] == sel_rev and resolved_by_rev == ev_state.resolutions[sel_rid],
        "Review revision state mismatch",
        "REVIEW_RECORD_INVALID",
    )
    cur_ids = set(decision_unit_ids or expected["decision_unit_ids"])
    fresh_ok = (
        selected.get("context_sha256") == expected["context_sha256"]
        and cur_ids.issubset(set(expected["decision_unit_ids"]))
        and (evidence_sha256 is None or expected.get("evidence_sha256") == evidence_sha256)
        and (
            verification_snapshot_sha256 is None
            or expected.get("verification_snapshot_sha256") == verification_snapshot_sha256
        )
    )
    _need(fresh_ok, "Review record is stale", "REVIEW_RECORD_STALE")
    _need(
        _canonical_bytes_strict(saved_ctx, code="REVIEW_STORAGE_INVALID")
        == _canonical_bytes_strict(expected, code="REVIEW_STORAGE_INVALID"),
        "Review context mismatch",
        "REVIEW_CONTEXT_MISMATCH",
    )
    validate_review_record(selected, expected)
    _need(review_is_approvable(selected), "Outcome not approvable", "REVIEW_OUTCOME_NOT_APPROVABLE")
    return ReviewAssessment(expected, selected)
