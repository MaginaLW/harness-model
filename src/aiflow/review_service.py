"""Immutable structured REVIEW contexts, records, and finding resolutions."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from aiflow import contracts, errors, freshness, policy, specification, state, storage, task_service
from aiflow.storage import canonical_sha256
from aiflow.task_service import record_task_event

ReviewStage = Literal["design", "implementation"]
_APPROVABLE = frozenset({"APPROVE", "APPROVE_WITH_CONDITIONS"})
_BLOCKING = frozenset({"critical", "high"})
_GIT_TIMEOUT_SECONDS = 10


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


def _need(cond: bool, msg: str, code: str) -> None:
    if not cond:
        raise errors.ContractError(msg, code=code)


def _context_digest(context: Mapping[str, object]) -> str:
    return canonical_sha256({k: v for k, v in context.items() if k != "context_sha256"})


def _stage(stage: str) -> ReviewStage:
    _need(stage in {"design", "implementation"}, "Review stage is invalid", "REVIEW_STAGE_INVALID")
    return stage  # type: ignore[return-value]


def _committed_diff_summary(root: Path, base_commit: str, subject_commit: str) -> dict[str, object]:
    """Return deterministic committed-path and numstat facts without patch content."""
    args = ("diff", "--numstat", "--no-renames", "--format=", base_commit, subject_commit, "--")
    try:
        res = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, check=False, timeout=_GIT_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired as error:
        raise errors.ContractError("Diff timeout", code="REVIEW_DIFF_TIMEOUT") from error
    except OSError as error:
        raise errors.ContractError("Diff failed", code="REVIEW_DIFF_FAILED") from error
    _need(res.returncode == 0, "Could not summarize review diff", "REVIEW_DIFF_FAILED")
    try:
        output = res.stdout.decode("utf-8")
    except UnicodeDecodeError as error:
        raise errors.ContractError("Diff not UTF-8", code="REVIEW_DIFF_INVALID") from error
    files: list[dict[str, object]] = []
    tot_a, tot_d = 0, 0
    for line in output.splitlines():
        parts = line.split("\t", maxsplit=2)
        _need(len(parts) == 3 and bool(parts[2]), "Invalid diff line", "REVIEW_DIFF_INVALID")
        a_s, d_s, p = parts
        binary = a_s == "-" and d_s == "-"
        if binary:
            a_n: int | None = None
            d_n: int | None = None
        else:
            try:
                a_n, d_n = int(a_s), int(d_s)
            except ValueError as error:
                raise errors.ContractError(
                    "Invalid diff counts", code="REVIEW_DIFF_INVALID"
                ) from error
            tot_a, tot_d = tot_a + a_n, tot_d + d_n
        files.append(
            {"path": p.replace("\\", "/"), "additions": a_n, "deletions": d_n, "binary": binary}
        )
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


def latest_review_event_from_log(
    events: Sequence[Mapping[str, object]], stage: str, *, strict_code: str | None = None
) -> tuple[str, int] | None:
    """Resolve the latest review ID/revision for ``stage`` from event history."""
    stages: dict[str, str] = {}
    revs: dict[str, int] = {}
    regs: list[tuple[str, int]] = []
    for ev in events:
        kind = ev.get("event_type")
        if kind not in {"review_recorded", "review_finding_resolved"}:
            continue
        pl = ev.get("payload")
        ok = (
            isinstance(pl, Mapping)
            and isinstance(pl.get("review_id"), str)
            and type(pl.get("revision")) is int
        )
        if not ok:
            if strict_code:
                raise errors.ContractError("Node code marker is stale", code=strict_code)
            continue
        assert isinstance(pl, Mapping)
        rid, rev = str(pl["review_id"]), int(pl["revision"])
        if strict_code:
            _need(
                re.fullmatch(r"REV-\d{4,}", rid) is not None and rev >= 1,
                "Node code marker is stale",
                strict_code,
            )
        if kind == "review_recorded":
            stg = pl.get("review_stage")
            if strict_code:
                _need(
                    isinstance(stg, str) and stg in {"design", "implementation"},
                    "Node code marker is stale",
                    strict_code,
                )
            if isinstance(stg, str):
                stages[rid] = stg
        elif strict_code:
            _need(rid in stages, "Node code marker is stale", strict_code)
        revs[rid] = max(revs.get(rid, 0), rev)
        regs.append((rid, rev))
    return next(
        (e for e in reversed(regs) if stages.get(e[0]) == stage and e[1] == revs[e[0]]), None
    )


def build_review_context(repository_root: Path, task_id: str, stage: str) -> Mapping[str, Any]:
    """Build a deterministic minimal context bound to current governed facts."""
    rev_stage, root, tid = _stage(stage), repository_root.resolve(), task_id
    rec = task_service.read_task_record_strict(root, tid)
    task = rec.task
    cls = storage.read_task_dict(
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
    _need(isinstance(units, list), "Invalid decision units", "REVIEW_CONTEXT_INVALID")
    assert isinstance(units, list)
    uids = [str(u.get("decision_unit_id")) for u in units if isinstance(u, Mapping)]
    digest, _ = freshness.current_classification_input_digest(task, units, cls, rec.events)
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
        "repository_id": task.get("repository_id"),
        "branch": task.get("branch"),
        "base_commit": task.get("base_commit"),
        "spec_sha256": spec_sha,
        "policy_sha256": pol.sha256,
        "classification_input_sha256": digest,
        "content": content,
    }
    if rev_stage == "implementation":
        from aiflow import evidence as ev_mod

        subj = task.get("subject_commit")
        _need(isinstance(subj, str), "Subject required", "REVIEW_SUBJECT_MISSING")
        assert isinstance(subj, str)
        ev = storage.read_task_json(root, tid, "evidence.json", contract_name="evidence")
        _need(
            isinstance(ev, dict) and ev.get("conclusion") == "passed",
            "Passed evidence required",
            "REVIEW_EVIDENCE_INVALID",
        )
        assert isinstance(ev, dict)
        ctx["subject_commit"] = subj
        if node_pol:
            from aiflow.node_execution import recheck_node_evidence

            nfacts = recheck_node_evidence(root, tid, ev)
            _need(
                nfacts.current and nfacts.passed,
                "Current Node evidence required",
                "REVIEW_EVIDENCE_INVALID",
            )
            if ev.get("schema_version") == "3.2" and ev.get("verification_level") == "V2":
                ev_mod.validate_v2_snapshot(ev)
                ctx.update(
                    schema_version="2.0",
                    verification_snapshot_sha256=ev["verification_snapshot_sha256"],
                )
            else:
                ctx["evidence_sha256"] = nfacts.evidence_sha256
        elif ev.get("schema_version") == "2.0":
            try:
                ev_mod.validate_v2_snapshot(ev)
            except errors.ContractError as error:
                raise errors.ContractError(
                    "Current V2 evidence required", code="REVIEW_EVIDENCE_INVALID"
                ) from error
            snap = ev.get("verification_snapshot_sha256")
            _need(isinstance(snap, str), "V2 snapshot required", "REVIEW_EVIDENCE_INVALID")
            ctx.update(schema_version="2.0", verification_snapshot_sha256=snap)
        else:
            ctx["evidence_sha256"] = canonical_sha256(ev)
        base = task.get("base_commit")
        _need(isinstance(base, str), "Base commit required", "REVIEW_BASE_MISSING")
        assert isinstance(base, str)
        content["diff_summary"] = _committed_diff_summary(root, base, subj)
        vsum = _verification_summary(ev)
        if node_pol:
            vsum.update(
                materials_sha256=nfacts.materials_sha256,
                node_binding_sha256=ev.get("node_binding_sha256"),
            )
        content["verification_summary"] = vsum
    ctx["context_sha256"] = _context_digest(ctx)
    contracts.require_valid_contract("review-context", ctx)
    return ctx


def validate_review_context(context: Mapping[str, object]) -> None:
    """Validate a structured context and its canonical hash."""
    contracts.require_valid_contract("review-context", context)
    _need(
        context.get("context_sha256") == _context_digest(context),
        "Invalid context hash",
        "REVIEW_CONTEXT_HASH_INVALID",
    )


def _validate_findings(rec: Mapping[str, object]) -> None:
    fs = rec.get("findings")
    if not isinstance(fs, list):
        return
    ids = [f.get("finding_id") for f in fs if isinstance(f, Mapping)]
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
    contracts.require_valid_contract("review-record", record)
    same = record.get("task_id") == context.get("task_id") and record.get(
        "review_stage"
    ) == context.get("review_stage")
    _need(same, "Review task/stage mismatch", "REVIEW_CONTEXT_MISMATCH")
    _need(
        record.get("context_sha256") == context.get("context_sha256"),
        "Context hash mismatch",
        "REVIEW_CONTEXT_MISMATCH",
    )
    _validate_findings(record)


def review_is_approvable(record: Mapping[str, object]) -> bool:
    """Return whether the reviewed conclusion can support an approval."""
    try:
        _validate_findings(record)
    except errors.ContractError:
        return False
    return record.get("outcome") in _APPROVABLE


def _record_path(root: Path, tid: str, rid: str, rev: int) -> Path:
    return storage.resolve_task_path(root, tid, Path("reviews") / f"{rid}-r{rev:04d}.json")


def _write_immutable(path: Path, value: Mapping[str, object]) -> bool:
    if path.is_file():
        existing = storage.read_json_object(
            path, message="Unreadable review", code="REVIEW_STORAGE_INVALID"
        )
        _need(existing == dict(value), "Immutable review conflict", "REVIEW_IMMUTABLE_CONFLICT")
        return False
    storage.atomic_write_json(path, value)
    return True


def _review_event_exists(
    root: Path, tid: str, *, et: str, rid: str, rev: int, fid: str | None = None
) -> bool:
    for ev in task_service.read_task_record_strict(root, tid).events:
        pl = ev.get("payload")
        hit = (
            ev.get("event_type") == et
            and isinstance(pl, Mapping)
            and pl.get("review_id") == rid
            and pl.get("revision") == rev
            and (fid is None or pl.get("finding_id") == fid)
        )
        if hit:
            return True
    return False


def record_review(
    repository_root: Path, task_id: str, *, input_path: Path | Mapping[str, object], actor: str
) -> ReviewResult:
    """Persist an immutable structured review record; exact replay is idempotent."""
    n_act, root, tid = actor.strip(), repository_root.resolve(), task_id
    _need(bool(n_act), "Review actor is required", "REVIEW_ACTOR_INVALID")
    cand = (
        storage.read_json_object(
            input_path,
            message="Invalid review input",
            code="REVIEW_INPUT_INVALID",
            error_cls=errors.ContractError,
        )
        if isinstance(input_path, Path)
        else dict(input_path)
    )
    _need(isinstance(cand, dict), "Invalid review input", "REVIEW_INPUT_INVALID")
    stage = cand.get("review_stage")
    ctx = dict(build_review_context(root, tid, str(stage)))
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
    _need(cand["revision"] == 1, "Initial revision must be 1", "REVIEW_REVISION_INVALID")
    validate_review_record(cand, ctx)
    rid, rev = str(cand["review_id"]), 1
    c_chg = _write_immutable(
        storage.resolve_task_path(
            root, tid, Path("review-contexts") / f"{ctx['context_sha256']}.json"
        ),
        ctx,
    )
    r_chg = _write_immutable(_record_path(root, tid, rid, rev), cand)
    ev_rec = False
    if (
        c_chg
        or r_chg
        or not _review_event_exists(root, tid, et="review_recorded", rid=rid, rev=rev)
    ):
        record_task_event(
            root,
            tid,
            event_type="review_recorded",
            actor=actor,
            payload={
                "review_id": rid,
                "revision": rev,
                "review_stage": stage,
                "context_sha256": ctx["context_sha256"],
            },
        )
        ev_rec = True
    return ReviewResult(ctx, cand, ev_rec)


def _load_rev_file(root: Path, tid: str, path: Path) -> tuple[dict[str, Any], str, int]:
    val = storage.read_task_dict(
        root,
        tid,
        Path("reviews") / path.name,
        contract_name="review-record",
        code="REVIEW_RECORD_INVALID",
    )
    rid, rev = str(val["review_id"]), int(val["revision"])
    _need(path.name == f"{rid}-r{rev:04d}.json", "Invalid review filename", "REVIEW_RECORD_INVALID")
    return val, rid, rev


def _read_ctx(root: Path, tid: str, digest: object) -> dict[str, Any]:
    _need(isinstance(digest, str), "Invalid review context", "REVIEW_CONTEXT_MISMATCH")
    return storage.read_task_dict(
        root,
        tid,
        Path("review-contexts") / f"{digest}.json",
        contract_name="review-context",
        code="REVIEW_CONTEXT_MISMATCH",
    )


def list_review_records(
    repository_root: Path, task_id: str, *, stage: str | None = None
) -> tuple[Mapping[str, Any], ...]:
    """Return validated latest immutable revisions, optionally for one stage."""
    sel_stage, root, tid = (
        _stage(stage) if stage is not None else None,
        repository_root.resolve(),
        task_id,
    )
    rev_dir = storage.resolve_task_path(root, tid, "reviews")
    if not rev_dir.is_dir():
        return ()
    latest: dict[str, dict[str, Any]] = {}
    for p in sorted(rev_dir.glob("REV-*-r*.json")):
        val, rid, rev = _load_rev_file(root, tid, p)
        if rid not in latest or rev > int(latest[rid].get("revision", 0)):
            latest[rid] = val
    result: list[Mapping[str, Any]] = []
    for val in sorted(latest.values(), key=lambda i: str(i.get("review_id"))):
        if sel_stage is not None and val.get("review_stage") != sel_stage:
            continue
        validate_review_record(val, _read_ctx(root, tid, val.get("context_sha256")))
        result.append(val)
    return tuple(result)


def validate_review_artifacts(repository_root: Path, task_id: str) -> None:
    """Validate every immutable context and record, including historical revisions."""
    root, tid = repository_root.resolve(), task_id
    contexts: dict[str, dict[str, Any]] = {}
    ctx_dir = storage.resolve_task_path(root, tid, "review-contexts")
    if ctx_dir.is_dir():
        for p in sorted(ctx_dir.glob("*.json")):
            val = storage.read_task_dict(
                root,
                tid,
                Path("review-contexts") / p.name,
                contract_name="review-context",
                code="REVIEW_CONTEXT_INVALID",
            )
            validate_review_context(val)
            d = str(val["context_sha256"])
            _need(p.name == f"{d}.json", "Invalid context filename", "REVIEW_CONTEXT_HASH_INVALID")
            contexts[d] = val
    rev_dir = storage.resolve_task_path(root, tid, "reviews")
    if not rev_dir.is_dir():
        return
    for p in sorted(rev_dir.glob("*.json")):
        val, _, _ = _load_rev_file(root, tid, p)
        ctx = contexts.get(str(val["context_sha256"]))
        _need(ctx is not None, "Missing review context", "REVIEW_CONTEXT_MISMATCH")
        assert ctx is not None
        validate_review_record(val, ctx)


def resolve_review_finding(
    repository_root: Path, task_id: str, *, review_id: str, finding_id: str, reason: str, actor: str
) -> ReviewResult:
    """Append a revision resolving one open finding without changing history."""
    n_act, n_rsn, root, tid = actor.strip(), reason.strip(), repository_root.resolve(), task_id
    _need(bool(n_act and n_rsn), "Invalid resolution", "REVIEW_RESOLUTION_INVALID")
    rev_dir = storage.resolve_task_path(root, tid, "reviews")
    recs = [
        v
        for p in (rev_dir.glob(f"{review_id}-r*.json") if rev_dir.is_dir() else ())
        if isinstance(v := json.loads(p.read_text(encoding="utf-8")), dict)
    ]
    _need(bool(recs), "Missing review record", "REVIEW_RECORD_MISSING")
    prev = max(recs, key=lambda v: int(v.get("revision", 0)))
    ctx = _read_ctx(root, tid, prev.get("context_sha256"))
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
            prev_rev = int(prev["revision"])
            ev_rec = not _review_event_exists(
                root, tid, et="review_finding_resolved", rid=review_id, rev=prev_rev, fid=finding_id
            )
            if ev_rec:
                record_task_event(
                    root,
                    tid,
                    event_type="review_finding_resolved",
                    actor=actor,
                    payload={
                        "review_id": review_id,
                        "revision": prev_rev,
                        "finding_id": finding_id,
                    },
                )
            return ReviewResult(ctx, prev, ev_rec)
        f["status"], f["resolution"] = (
            "resolved",
            {"reason": n_rsn, "actor": n_act, "resolved_at": cand["recorded_at"]},
        )
        changed = True
    _need(changed, "Finding missing", "REVIEW_FINDING_MISSING")
    validate_review_record(cand, ctx)
    _write_immutable(_record_path(root, tid, review_id, int(cand["revision"])), cand)
    record_task_event(
        root,
        tid,
        event_type="review_finding_resolved",
        actor=actor,
        payload={"review_id": review_id, "revision": cand["revision"], "finding_id": finding_id},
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
    expected = build_review_context(root, tid, rev_stage)
    rev_dir = storage.resolve_task_path(root, tid, "reviews")
    cands = [
        v
        for p in (rev_dir.glob("REV-*-r*.json") if rev_dir.is_dir() else ())
        if isinstance(v := json.loads(p.read_text(encoding="utf-8")), dict)
        and v.get("review_stage") == rev_stage
    ]
    _need(bool(cands), "Current review missing", "REVIEW_RECORD_MISSING")
    latest_by_id: dict[str, dict[str, Any]] = {}
    for rec in cands:
        rid = str(rec.get("review_id"))
        if int(rec.get("revision", 0)) > int(latest_by_id.get(rid, {}).get("revision", 0)):
            latest_by_id[rid] = rec
    by_rev = {
        (str(v.get("review_id")), int(v.get("revision", 0))): v for v in latest_by_id.values()
    }
    ev_ref = latest_review_event_from_log(
        task_service.read_task_record_strict(root, tid).events, rev_stage
    )
    selected = by_rev.get(ev_ref) if ev_ref is not None else None
    _need(selected is not None, "Current review missing", "REVIEW_RECORD_MISSING")
    assert selected is not None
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
    validate_review_record(selected, expected)
    _need(review_is_approvable(selected), "Outcome not approvable", "REVIEW_OUTCOME_NOT_APPROVABLE")
    return ReviewAssessment(expected, selected)
