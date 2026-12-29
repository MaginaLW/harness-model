"""Pure assembly and atomic persistence of verification evidence."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast
from uuid import UUID

from aiflow.contracts import require_valid_contract
from aiflow.errors import ContractError
from aiflow.process_runner import ProcessResult
from aiflow.storage import atomic_write_json
from aiflow.verification import VerificationCheck, build_node_plan_items

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_HEX64, _HEX40 = r"[0-9a-f]{64}", r"[0-9a-f]{40}"
V2_PRE_IMPLEMENTATION_REVIEW, V2_FINAL = "pre_implementation_review", "final"
_NODE_TOP = frozenset(
    "schema_version task_id decision_unit_ids repository_id branch base_commit subject_commit "
    "spec_sha256 policy_sha256 classification_input_sha256 verification_level mode checks "
    "unverified_scenarios conclusion generated_at reproduce_command node_binding "
    "node_binding_sha256".split()
)
_NODE_BINDING = frozenset(
    "profile subject_tree prepared run materials_sha256 semantic_contract_sha256 "
    "execution_contract_sha256 environment_sha256 coverage".split()
)
_NODE_EXEC = frozenset(
    "execution_id argv_template cwd_role timeout_seconds returncode timed_out duration_ms "
    "stdout stderr stdout_overflow stderr_overflow cleanup execution_error".split()
)
_NODE_V8_METHOD = "vite-8.2.1-oxc-es2024-ast-v8-to-istanbul-zero-hit-v1"
_NODE_IST_METHOD = "vitest-4.1.10-istanbul-vite-8.2.1-oxc-es2024-zero-hit-ts-ast-wire-v2"
_WIN_DEV = frozenset(
    ("con", "prn", "aux", "nul", *(f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10)))
)


@dataclass(frozen=True)
class EvidenceFacts:
    """Version, run, and authority facts supplied by the verification orchestrator."""

    task_id: str
    decision_unit_ids: tuple[str, ...]
    repository_id: str
    branch: str
    base_commit: str
    subject_commit: str
    spec_sha256: str
    policy_sha256: str
    classification_input_sha256: str
    verification_level: Literal["V0", "V1", "V2"]
    mode: Literal["local", "ci"]
    run_id: str
    run_dir: Path
    generated_at: str
    reproduce_command: tuple[str, ...]
    attestation_head: str | None = None
    attestation_governance_only: bool | None = None


def _ereq(ok: bool, code: str) -> None:
    if not ok:
        raise ContractError(f"Evidence error: {code}", code=code)


def _sha_json(val: object, *, allow_nan: bool = True) -> str:
    raw = json.dumps(
        val, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=allow_nan
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _log_ref(facts: EvidenceFacts, ref: str) -> str:
    cand = PurePosixPath(ref.replace("\\", "/"))
    ok_c = bool(ref) and not cand.is_absolute() and ".." not in cand.parts
    _ereq(ok_c and cand.parts[:1] != ("logs",) and len(cand.parts) == 1, "EVIDENCE_LOG_REF_INVALID")
    rdir = facts.run_dir.resolve()
    _ereq(
        _RUN_ID_RE.fullmatch(facts.run_id) is not None and rdir.name == facts.run_id,
        "EVIDENCE_RUN_ID_INVALID",
    )
    p = (rdir / cand.name).resolve()
    _ereq(p.parent == rdir and p.is_file(), "EVIDENCE_LOG_REF_INVALID")
    return f"logs/{facts.run_id}/{cand.as_posix()}"


def _version_complete(f: EvidenceFacts) -> bool:
    vals = (
        f.task_id,
        f.repository_id,
        f.branch,
        f.base_commit,
        f.subject_commit,
        f.spec_sha256,
        f.policy_sha256,
        f.classification_input_sha256,
        f.run_id,
        f.generated_at,
    )
    ci_ok = f.mode != "ci" or (bool(f.attestation_head) and f.attestation_governance_only is True)
    return bool(f.decision_unit_ids and f.reproduce_command) and all(vals) and ci_ok


def decide_evidence_conclusion(
    checks: Sequence[Mapping[str, object]], *, provisional: bool, version_complete: bool
) -> Literal["passed", "failed", "provisional"]:
    """Return the sole overall conclusion: cleanup uncertainty and required failures win."""
    if any(c.get("reason_code") == "RUNNER_CLEANUP_UNCONFIRMED" for c in checks):
        return "failed"
    if not version_complete or not checks or not any(c.get("required") is True for c in checks):
        return "failed"
    if any(c.get("required") is True and c.get("status") != "passed" for c in checks):
        return "failed"
    return "provisional" if provisional else "passed"


def _clone(value: Mapping[str, object]) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(json.dumps(dict(value))))


def verification_snapshot_sha256(evidence: Mapping[str, object]) -> str:
    """Hash the V2 verification facts that must survive review finalization."""
    ok_v2 = (
        evidence.get("schema_version") in {"2.0", "3.2"}
        and evidence.get("verification_level") == "V2"
    )
    _ereq(ok_v2, "EVIDENCE_SNAPSHOT_INVALID")
    proj = _clone(evidence)
    proj.pop("phase", None)
    proj.pop("verification_snapshot_sha256", None)
    refs = proj.get("review_refs")
    _ereq(isinstance(refs, dict), "EVIDENCE_SNAPSHOT_INVALID")
    assert isinstance(refs, dict)
    refs.pop("implementation", None)
    return _sha_json(proj)


def validate_v2_snapshot(evidence: Mapping[str, object]) -> None:
    """Reject a V2 artifact whose declared stable verification projection changed."""
    snapshot = evidence.get("verification_snapshot_sha256")
    if not isinstance(snapshot, str) or snapshot != verification_snapshot_sha256(evidence):
        raise ContractError("V2 verification snapshot is stale", code="EVIDENCE_SNAPSHOT_STALE")


def prepare_v2_pre_evidence(evidence: Mapping[str, object]) -> dict[str, object]:
    """Create schema-valid V2 evidence before an implementation review exists."""
    cand = _clone(evidence)
    ok_v2 = cand.get("schema_version") in {"2.0", "3.2"} and cand.get("verification_level") == "V2"
    _ereq(ok_v2, "EVIDENCE_V2_PHASE_INVALID")
    refs = cand.get("review_refs")
    _ereq(isinstance(refs, dict), "EVIDENCE_V2_PHASE_INVALID")
    assert isinstance(refs, dict)
    refs.pop("implementation", None)
    cand["phase"] = V2_PRE_IMPLEMENTATION_REVIEW
    cand["verification_snapshot_sha256"] = verification_snapshot_sha256(cand)
    require_valid_contract("evidence", cand)
    return cast(dict[str, object], cand)


def finalize_v2_evidence(
    evidence: Mapping[str, object], implementation_review: Mapping[str, object]
) -> dict[str, object]:
    """Append the implementation review without changing V2 verification facts."""
    cand = _clone(evidence)
    _ereq(cand.get("phase") == V2_PRE_IMPLEMENTATION_REVIEW, "EVIDENCE_V2_PHASE_INVALID")
    _ereq(cand.get("conclusion") == "passed", "EVIDENCE_V2_NOT_PASSED")
    validate_v2_snapshot(cand)
    rid, csha = implementation_review.get("review_id"), implementation_review.get("context_sha256")
    _ereq(isinstance(rid, str) and isinstance(csha, str), "EVIDENCE_REVIEW_REF_INVALID")
    refs = cand.get("review_refs")
    _ereq(isinstance(refs, dict), "EVIDENCE_REVIEW_REF_INVALID")
    assert isinstance(refs, dict) and isinstance(rid, str) and isinstance(csha, str)
    refs["implementation"] = {"review_id": rid, "context_sha256": csha}
    cand["phase"] = V2_FINAL
    validate_v2_snapshot(cand)
    require_valid_contract("evidence", cand)
    return cast(dict[str, object], cand)


def _check_entry(
    facts: EvidenceFacts,
    chk: VerificationCheck,
    res: ProcessResult | None,
    ver: str,
    unv: set[str],
    miss: bool,
) -> dict[str, object]:
    rcode: str | None
    if res is None:
        status, ec, tout, dur, oref, eref = "unverified", None, False, 0, None, None
        summary = "required tool unavailable" if miss else "result unavailable"
        rcode = "VERIFICATION_TOOL_MISSING" if miss else "VERIFICATION_NO_RESULT"
        unv.add(f"check:{chk.check_id}:result-unavailable")
    else:
        unconfirmed = res.reason_code == "RUNNER_CLEANUP_UNCONFIRMED"
        bad = (
            unconfirmed
            or res.timed_out
            or res.returncode is None
            or res.returncode != 0
            or res.conclusion == "failed"
        )
        status, ec, tout, dur = (
            "failed" if bad else "passed",
            None if unconfirmed else res.returncode,
            res.timed_out,
            res.duration_ms,
        )
        summary, rcode = res.command_summary, res.reason_code
        if rcode == "RUNNER_LOG_WRITE_FAILED":
            oref = eref = None
        else:
            oref = _log_ref(facts, res.stdout_log_ref) if res.stdout_log_ref else None
            eref = _log_ref(facts, res.stderr_log_ref) if res.stderr_log_ref else None
            if status == "failed" and (not res.stdout_log_ref or not res.stderr_log_ref):
                unv.add(f"check:{chk.check_id}:RUNNER_LOG_WRITE_FAILED")
        if status == "failed" and rcode is None:
            rcode = (
                "RUNNER_TIMEOUT"
                if res.timed_out
                else "RUNNER_NO_RESULT"
                if res.returncode is None
                else "RUNNER_NONZERO"
                if res.returncode != 0
                else "VERIFICATION_FAILED"
            )
    if not ver or (not chk.required and status != "passed"):
        status = "unverified"
        unv.add(
            f"check:{chk.check_id}:{'tool-version-unavailable' if not ver else (rcode or 'failed')}"
        )
    return {
        "check_id": chk.check_id,
        "category": chk.check_id,
        "status": status,
        "reason_code": rcode,
        "required": chk.required,
        "exit_code": ec,
        "timed_out": tout,
        "duration_ms": dur,
        "stdout_log_ref": oref,
        "stderr_log_ref": eref,
        "command_summary": summary,
        "tool_version": ver or "unavailable",
    }


def build_evidence(
    facts: EvidenceFacts,
    checks: Sequence[VerificationCheck],
    results: Sequence[ProcessResult],
    *,
    tool_versions: Mapping[str, str],
    unverified_scenarios: Sequence[str] = (),
    provisional: bool = False,
) -> dict[str, object]:
    """Combine supplied runner facts into complete evidence without running any command."""
    by_id, cids = {r.check_id: r for r in results}, {c.check_id for c in checks}
    _ereq(
        len(by_id) == len(results) and all(r.check_id in cids for r in results),
        "EVIDENCE_RESULTS_INVALID",
    )
    unv = {i.strip() for i in unverified_scenarios if i.strip()}
    entries = [
        _check_entry(
            facts,
            c,
            by_id.get(c.check_id),
            tool_versions.get(c.check_id, ""),
            unv,
            f"VERIFICATION_TOOL_MISSING:{c.check_id}" in unverified_scenarios,
        )
        for c in checks
    ]
    conc = decide_evidence_conclusion(
        entries, provisional=provisional, version_complete=_version_complete(facts)
    )
    ev: dict[str, object] = {
        "schema_version": "1.0",
        "task_id": facts.task_id,
        "decision_unit_ids": list(facts.decision_unit_ids),
        "repository_id": facts.repository_id,
        "branch": facts.branch,
        "base_commit": facts.base_commit,
        "subject_commit": facts.subject_commit,
        "spec_sha256": facts.spec_sha256,
        "policy_sha256": facts.policy_sha256,
        "classification_input_sha256": facts.classification_input_sha256,
        "verification_level": facts.verification_level,
        "mode": facts.mode,
        "checks": entries,
        "unverified_scenarios": sorted(unv),
        "conclusion": conc,
        "generated_at": facts.generated_at,
        "reproduce_command": list(facts.reproduce_command),
    }
    if facts.mode == "ci":
        ev["attestation_head"], ev["attestation_governance_only"] = (
            facts.attestation_head,
            facts.attestation_governance_only,
        )
    require_valid_contract("evidence", ev)
    return ev


def save_evidence(
    path: Path, evidence: Mapping[str, object], *, archive_path: Path | None = None
) -> None:
    """Persist an optional per-run copy, then atomically replace current evidence."""
    if evidence.get("schema_version") in {"3.1", "3.2"}:
        validate_node_evidence(evidence)
    require_valid_contract("evidence", evidence)
    if archive_path is not None:
        atomic_write_json(archive_path, evidence)
    atomic_write_json(path, evidence)


def _node_invalid() -> ContractError:
    return ContractError("Node evidence contract is invalid", code="NODE_EVIDENCE_INVALID")


def _ncheck(ok: bool) -> None:
    if not ok:
        raise _node_invalid()


def _node_object(value: object, fields: frozenset[str] | set[str]) -> dict[str, Any]:
    _ncheck(isinstance(value, dict) and set(value) == fields)
    return cast(dict[str, Any], value)


def _node_text(value: object, pattern: str = r"[^\x00-\x1f\x7f]+") -> str:
    _ncheck(type(value) is str and re.fullmatch(pattern, value) is not None)
    assert isinstance(value, str)
    try:
        value.encode("utf-8")
    except UnicodeError as err:
        raise _node_invalid() from err
    return value


def _node_hex(obj: Mapping[str, object], keys: str, pattern: str) -> None:
    for k in keys.split():
        _node_text(obj[k], pattern)


def _node_int(value: object, *, minimum: int = 0, maximum: int | None = None) -> int:
    _ncheck(type(value) is int and value >= minimum and (maximum is None or value <= maximum))
    assert isinstance(value, int)
    return value


def _node_ref(
    value: object, *, max_size: int = 16 * 1024 * 1024, ref: str | None = None
) -> dict[str, Any]:
    item = _node_object(value, {"ref", "size", "sha256"})
    _node_int(item["size"], minimum=1, maximum=max_size)
    _node_text(item["sha256"], _HEX64)
    _ncheck(ref is None or item["ref"] == ref)
    return item


def _node_digest(value: object) -> str:
    return _sha_json(value, allow_nan=False)


def _node_evidence_plan(level: str, *, revision: int = 1) -> dict[str, object]:
    """The fixed public role contract; no Policy, materials, or executable is consulted."""
    _ncheck(
        type(revision) is int
        and revision in {1, 2}
        and level in (("V0", "V1", "V2") if revision == 2 else ("V0", "V1"))
    )
    toks = {
        "py": "P",
        "node": "N",
        "npm": "M",
        "ucfg": "U",
        "gcfg": "C",
        "git": "G",
        "task": "T",
        "base": "B",
        "subj": "S",
        "cov": "R",
        "vcfg": "{node_source_config}",
        "vrep": "{node_product_report}",
        "eval": "{node_map_script}",
        "man": "{node_source_manifest}",
        "emap": "{node_expected_map}",
    }
    defs, raw_ex = build_node_plan_items(level, revision == 2, toks)
    chks = [
        {"check_id": c, "required": True, "timeout_seconds": to, "threshold": t}
        for c, to, _c, _r, _p, t in defs
    ]
    exs = [
        {
            "execution_id": e,
            "argv_template": list(a),
            "cwd_role": r,
            "timeout_seconds": to,
            "check_ids": list(cids),
        }
        for e, a, r, to, cids in raw_ex
    ]
    return {"level": level, "checks": chks, "executions": exs}


def _node_coverage(value: object, *, revision: int = 1) -> dict[str, Any]:
    cov = _node_object(value, {"scope_files", "total", "changed", "method"})
    _node_int(cov["scope_files"], minimum=1, maximum=20_000)
    _ncheck(cov["method"] == (_NODE_IST_METHOD if revision == 2 else _NODE_V8_METHOD))
    for key, thr in (("total", 85), ("changed", 90)):
        c = _node_object(
            cov[key],
            {"covered", "executable", "threshold"}
            | ({"applicability"} if key == "changed" else set()),
        )
        denom = _node_int(c["executable"], minimum=1 if key == "total" else 0)
        _node_int(c["covered"], maximum=denom)
        _ncheck(_node_int(c["threshold"]) == thr)
        _ncheck(
            key != "changed" or c["applicability"] == ("applicable" if denom else "not_applicable")
        )
    ok_sub = (
        cov["changed"]["executable"] <= cov["total"]["executable"]
        and cov["changed"]["covered"] <= cov["total"]["covered"]
    )
    _ncheck(ok_sub)
    return cov


def _node_execution(value: object, fixed: Mapping[str, object], *, run_id: str) -> bool:
    ex = _node_object(value, _NODE_EXEC)
    _ncheck(all(_node_text(ex[k]) == fixed[k] for k in ("execution_id", "cwd_role")))
    argv = ex["argv_template"]
    _ncheck(
        type(argv) is list and all(type(a) is str for a in argv) and argv == fixed["argv_template"]
    )
    _ncheck(_node_int(ex["timeout_seconds"], minimum=1) == fixed["timeout_seconds"])
    if ex["returncode"] is not None:
        _node_int(ex["returncode"], maximum=0xFFFFFFFF)
    _node_int(ex["duration_ms"])
    _ncheck(
        all(
            type(ex[k]) is bool
            for k in ("timed_out", "stdout_overflow", "stderr_overflow", "execution_error")
        )
    )
    _ncheck(
        ex["cleanup"] in ("confirmed", "unknown", "not_started")
        and not (ex["cleanup"] == "confirmed" and ex["returncode"] is None)
    )
    empty_sha = hashlib.sha256(b"").hexdigest()
    for name in ("stdout", "stderr"):
        st = _node_object(ex[name], {"bytes", "sha256", "raw_ref", "log_ref"})
        sz = _node_int(st["bytes"], maximum=1024 * 1024)
        _node_text(st["sha256"], _HEX64)
        pfx = f"logs/{run_id}/node/raw/{fixed['execution_id']}/{name}"
        _ncheck(st["raw_ref"] == pfx + ".raw" and st["log_ref"] == pfx + ".log")
        _ncheck(not (sz == 0 and st["sha256"] != empty_sha))
        _ncheck(not (ex[f"{name}_overflow"] and sz != 1024 * 1024))
    return (
        ex["returncode"] == 0
        and ex["timed_out"] is False
        and not ex["stdout_overflow"]
        and not ex["stderr_overflow"]
        and ex["cleanup"] == "confirmed"
        and ex["execution_error"] is False
    )


def _node_installed_projection(value: object, *, task_id: str, run_id: str) -> dict[str, Any]:
    inst = _node_object(value, {"reference", "inputs_sha256", "results"})
    _ncheck(re.fullmatch(r"IMUT-[0-9a-f]{16}", run_id) is not None)
    _node_ref(inst["reference"], ref=f".ai/tasks/{task_id}/logs/{run_id}/run.json")
    _node_text(inst["inputs_sha256"], _HEX64)
    res = inst["results"]
    _ncheck(type(res) is list and len(res) == 5)
    for i, r in enumerate(cast(list[object], res), 1):
        _ncheck(
            type(r) is list
            and len(r) == 2
            and r[0] == f"MUT-V2-{i:03d}"
            and r[1] in ("killed", "survived", "unverified")
        )
    return inst


def _node_product_projection(value: object, *, run_id: str) -> dict[str, Any] | None:
    if value is None:
        return None
    from aiflow.node_verification import PRODUCT_TESTS

    prod = _node_object(value, {"report", "inventory_sha256", "acceptance", "integration"})
    _node_ref(prod["report"], ref=f"logs/{run_id}/node/vitest.json")
    _node_text(prod["inventory_sha256"], _HEX64)
    for cat in ("acceptance", "integration"):
        exp = [{"file": p, "full_name": f"{a} {t}"} for k, p, a, t in PRODUCT_TESTS if k == cat]
        _ncheck(_node_digest(prod[cat]) == _node_digest(exp))
    return prod


def _validate_node_checks(
    checks: object,
    plan: dict[str, object],
    lifecycle: bool,
    run_id: str,
    installed: dict[str, Any] | None,
    product: dict[str, Any] | None,
    cov: dict[str, Any] | None,
) -> bool:
    f_checks = cast(list[dict[str, object]], plan["checks"])
    f_execs = cast(list[dict[str, object]], plan["executions"])
    _ncheck(type(checks) is list and len(checks) == len(f_checks))
    incomplete, stopped, all_ok = False, False, True
    seen: dict[str, tuple[object, bool]] = {}
    for val, fc in zip(cast(list[object], checks), f_checks, strict=True):
        chk = _node_object(val, {"check_id", "required", "status", "executions"})
        cid, st = chk["check_id"], chk["status"]
        _ncheck(
            cid == fc["check_id"]
            and chk["required"] is True
            and st in ("passed", "failed", "unverified")
        )
        fixed = [r for r in f_execs if cid in cast(list[str], r["check_ids"])]
        actual = chk["executions"]
        _ncheck(type(actual) is list and len(actual) <= len(fixed))
        ok = True
        for ex, tmpl in zip(cast(list[object], actual), fixed, strict=False):
            eid = str(tmpl["execution_id"])
            if lifecycle and eid in seen:
                _ncheck(_node_digest(ex) == _node_digest(seen[eid][0]))
                ok = seen[eid][1]
            else:
                _ncheck(not (incomplete or stopped))
                ok = _node_execution(ex, tmpl, run_id=run_id)
                seen[eid], stopped = (ex, ok), not ok
        complete = len(actual) == len(fixed)
        if fixed:
            incomplete |= not complete
            all_ok &= complete and ok
            _ncheck(not (not complete and st != "unverified"))
            _ncheck(not (complete and not ok and st != "failed"))
            _ncheck(not (st == "passed" and not (complete and ok)))
        elif actual:
            raise _node_invalid()
        elif st == "passed":
            if lifecycle and cid in ("targeted_mutation", "independent_verifier"):
                _ncheck(
                    installed is not None
                    and not any(r[1] != "killed" for r in installed["results"])
                )
            else:
                _ncheck(cov is not None and all_ok)
        _ncheck(
            not (
                lifecycle
                and st == "passed"
                and cid in ("acceptance", "integration")
                and product is None
            )
        )
        if st == "passed" and cid in ("ts_total_lines", "ts_diff_lines"):
            assert cov is not None
            cnt = cov["total" if cid == "ts_total_lines" else "changed"]
            _ncheck(cnt["covered"] * 100 >= cnt["executable"] * cnt["threshold"])
        _ncheck(not (cid == "ts_coverage" and st == "passed" and cov is None))
    return all_ok


def validate_node_evidence(evidence: Mapping[str, object], *, require_passed: bool = False) -> None:
    """Check the closed Node public versions, without I/O or runtime replay."""
    _ncheck(isinstance(evidence, Mapping))
    rev = 2 if evidence.get("schema_version") == "3.2" else 1
    lifecycle = rev == 2 and evidence.get("verification_level") == "V2"
    lc_keys = {
        "phase",
        "verifier_actor",
        "verifier_context_sha256",
        "verification_snapshot_sha256",
        "review_refs",
        "installed_mutation",
    }
    _ncheck(set(evidence) == _NODE_TOP | (lc_keys if lifecycle else set()))
    lvls = ("V0", "V1", "V2") if rev == 2 else ("V0", "V1")
    _ncheck(type(require_passed) is bool and evidence["schema_version"] in ("3.1", "3.2"))
    _ncheck(
        evidence["mode"] == "local"
        and evidence["verification_level"] in lvls
        and evidence["conclusion"] in ("passed", "failed")
    )
    task_id = _node_text(evidence["task_id"], r"TASK-[0-9]{4,}")
    units = evidence["decision_unit_ids"]
    _ncheck(type(units) is list and bool(units) and len(units) == len(set(units)))
    for u in cast(list[object], units):
        _node_text(u, r"DU-[0-9]{3,}")
    repo_id, gen = _node_text(evidence["repository_id"]), _node_text(evidence["generated_at"])
    try:
        dt_ok = "T" in gen and datetime.fromisoformat(gen.replace("Z", "+00:00")).tzinfo is not None
        _ncheck(str(UUID(repo_id)) == repo_id and dt_ok)
    except ValueError as err:
        raise _node_invalid() from err
    _node_text(evidence["branch"])
    _node_hex(evidence, "base_commit subject_commit", _HEX40)
    _node_hex(
        evidence,
        "spec_sha256 policy_sha256 classification_input_sha256 node_binding_sha256",
        _HEX64,
    )
    binding = _node_object(
        evidence["node_binding"], _NODE_BINDING | ({"product_tests"} if lifecycle else set())
    )
    prof = _node_object(binding["profile"], {"id", "revision"})
    _ncheck(prof["id"] == "agent-bridge-node" and _node_int(prof["revision"]) == rev)
    _node_text(binding["subject_tree"], _HEX40)
    _node_hex(
        binding,
        "materials_sha256 semantic_contract_sha256 execution_contract_sha256 environment_sha256",
        _HEX64,
    )
    prep = _node_ref(binding["prepared"], max_size=64 * 1024)
    _ncheck(prep["ref"] == f"logs/node-prepared/{prep['sha256']}/prepared.json")
    run_id = _node_text(
        _node_ref(binding["run"])["ref"], r"logs/[A-Za-z0-9][A-Za-z0-9_.-]*/node/run\.json"
    ).split("/")[1]
    _ncheck(
        not (
            run_id.endswith(".") or len(run_id) > 255 or run_id.split(".")[0].casefold() in _WIN_DEV
        )
    )
    repro = evidence["reproduce_command"]
    sfx = [
        "--node-materials",
        prep["sha256"],
        *(("--installed-mutations", run_id) if lifecycle else ()),
    ]
    ok_rep = (
        type(repro) is list
        and len(repro) == 7 + len(sfx)
        and repro[:6] == ["python", "-m", "aiflow", "verify", task_id, "--actor"]
    )
    _ncheck(ok_rep and cast(list[object], repro)[7:] == sfx)
    actor = _node_text(cast(list[object], repro)[6], r"[A-Za-z0-9][A-Za-z0-9_.@-]*")
    installed = product = None
    if lifecycle:
        installed = _node_installed_projection(
            evidence["installed_mutation"], task_id=task_id, run_id=run_id
        )
        product = _node_product_projection(binding["product_tests"], run_id=run_id)
        _ncheck(
            evidence["phase"] in (V2_PRE_IMPLEMENTATION_REVIEW, V2_FINAL)
            and _node_text(evidence["verifier_actor"]) == actor
        )
        _node_text(evidence["verifier_context_sha256"], _HEX64)
        exp_refs = {"design", "implementation"} if evidence["phase"] == V2_FINAL else {"design"}
        for ref in _node_object(evidence["review_refs"], exp_refs).values():
            it = _node_object(ref, {"review_id", "context_sha256"})
            _node_text(it["review_id"], r"REV-[0-9]{4,}")
            _node_text(it["context_sha256"], _HEX64)
        validate_v2_snapshot(evidence)
    level = _node_text(evidence["verification_level"])
    cov = (
        _node_coverage(binding["coverage"], revision=rev)
        if binding["coverage"] is not None
        else None
    )
    _ncheck(cov is None or level in ("V1", "V2"))
    plan = _node_evidence_plan(level, revision=rev)
    _ncheck(binding["execution_contract_sha256"] == _node_digest(plan))
    checks = evidence["checks"]
    all_ok = _validate_node_checks(checks, plan, lifecycle, run_id, installed, product, cov)
    unv_cids = [
        c["check_id"] for c in cast(list[dict[str, object]], checks) if c["status"] == "unverified"
    ]
    _ncheck(evidence["unverified_scenarios"] == unv_cids)
    passed = all(c["status"] == "passed" for c in cast(list[dict[str, object]], checks))
    _ncheck(
        evidence["conclusion"] == ("passed" if passed else "failed")
        and not (cov is not None and not all_ok)
    )
    _ncheck(not (passed and (not all_ok or (level in ("V1", "V2") and cov is None))))
    _ncheck(evidence["node_binding_sha256"] == _node_digest(binding))
    if require_passed and not passed:
        raise ContractError("Node evidence has not passed", code="NODE_EVIDENCE_NOT_PASSED")
