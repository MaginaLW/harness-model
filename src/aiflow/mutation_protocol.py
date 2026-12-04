"""Closed, bounded detector reports and fail-closed outcome derivation."""

from __future__ import annotations

import json
import re
from typing import Any

MAX_REPORT_BYTES = 16 * 1024
EARLY_STOP_EXIT_CODE = 3
PYTHON_VERSION = "3.11"
PYTEST_VERSION = "9.1.1"
REVIEWED_INPUT_SHA256 = {
    ".ai/mutations/phase-02-critical-manifest.json": (
        "1dac9624e5a221784d56dc189e5bb225662334b550238b13ecf7587c96d277c0"
    ),
    "tests/unit/test_policy.py": (
        "32292a52c992fa5827bc5c2e446b37ce41751c0175d57237fab45b6c30a5fb9b"
    ),
    "tests/integration/test_verify_command.py": (
        "51857857dda18bd293e7ebf1487dd6997ac87864481e6c1ecd1c46bb0198e755"
    ),
    "tests/integration/test_mutation_manifest_contract.py": (
        "353656eb2dc585c76751a5eebd7ee5654723949ecff1b621f9b9a217e2f516d9"
    ),
    "tests/unit/test_evidence.py": (
        "d27687837225257ac2ae89c89f5eae267f40d31a046d32d0099283b8a54005a8"
    ),
}
STATES = frozenset("passed failed skipped xfailed xpassed".split())
EXCEPTIONS = frozenset("policy_error assertion_error pytest_failed unknown".split())
ANCHORS = frozenset(
    "policy_valid actor_unexpected approval_assert gate_assert snapshot_raises unknown".split()
)
SEMANTICS = frozenset(
    "policy_check_reference_invalid actor_sentinel missing_contract_error none unknown".split()
)
CASES = {
    "MUT-V2-001": ("only",),
    "MUT-V2-002": ("blank", "same_actor"),
    "MUT-V2-003": ("only",),
    "MUT-V2-004": ("only",),
    "MUT-V2-005": ("only",),
}
SIGNATURES = {
    "MUT-V2-001": ("only", "policy_error", "policy_valid", "policy_check_reference_invalid"),
    "MUT-V2-002": ("same_actor", "assertion_error", "actor_unexpected", "actor_sentinel"),
    "MUT-V2-003": ("only", "assertion_error", "approval_assert", "none"),
    "MUT-V2-004": ("only", "assertion_error", "gate_assert", "none"),
    "MUT-V2-005": ("only", "pytest_failed", "snapshot_raises", "missing_contract_error"),
}
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_REPORT_KEYS = frozenset(
    "protocol mutation_id python pytest platform cases imports complete".split()
)
_CASE_KEYS = frozenset("case setup call teardown failure".split())
_FAILURE_LIMITS = (("exception", EXCEPTIONS), ("anchor", ANCHORS), ("semantic", SEMANTICS))


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate report key")
        result[key] = value
    return result


def encode_report(report: object) -> bytes:
    """Encode the sole accepted deterministic wire representation."""
    try:
        data = json.dumps(report, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode(
            "ascii"
        )
    except (TypeError, ValueError, UnicodeError) as error:
        raise ValueError("invalid report") from error
    if len(data) > MAX_REPORT_BYTES:
        raise ValueError("report is too large")
    return data


def _require_dict(value: object, keys: frozenset[str], message: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(message)
    return value


def parse_report(data: bytes, mutation_id: str, target_sha256: str) -> dict[str, Any]:
    """Parse a canonical, complete report without accepting arbitrary fields."""
    if (
        not isinstance(data, bytes)
        or len(data) > MAX_REPORT_BYTES
        or not isinstance(mutation_id, str)
        or mutation_id not in CASES
        or not isinstance(target_sha256, str)
        or _DIGEST.fullmatch(target_sha256) is None
    ):
        raise ValueError("invalid report input")
    try:
        raw = json.loads(data.decode("ascii"), object_pairs_hook=_unique)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("invalid report JSON") from error
    if encode_report(raw) != data:
        raise ValueError("noncanonical report")
    val = _require_dict(raw, _REPORT_KEYS, "invalid report fields")
    header = (val["protocol"], val["mutation_id"], val["python"], val["pytest"], val["platform"])
    if (
        header != ("1.0", mutation_id, PYTHON_VERSION, PYTEST_VERSION, "windows")
        or val["complete"] is not True
    ):
        raise ValueError("invalid report identity")
    imp = _require_dict(
        val["imports"], frozenset(("target_sha256", "reference_ok")), "invalid report import facts"
    )
    if imp["target_sha256"] != target_sha256 or type(imp["reference_ok"]) is not bool:
        raise ValueError("invalid report import facts")
    cases = val["cases"]
    if not isinstance(cases, list) or len(cases) != len(CASES[mutation_id]):
        raise ValueError("invalid report case count")
    for raw_case, expected in zip(cases, CASES[mutation_id], strict=True):
        case = _require_dict(raw_case, _CASE_KEYS, "invalid report case")
        if case["case"] != expected or any(
            not isinstance(case[p], str) or case[p] not in STATES
            for p in ("setup", "call", "teardown")
        ):
            raise ValueError("invalid report phase")
        failure = case["failure"]
        if case["call"] == "failed":
            parsed = _require_dict(
                failure, frozenset(k for k, _ in _FAILURE_LIMITS), "invalid report failure"
            )
            if any(
                not isinstance(parsed[k], str) or parsed[k] not in allowed
                for k, allowed in _FAILURE_LIMITS
            ):
                raise ValueError("invalid report failure")
        elif failure is not None:
            raise ValueError("unexpected report failure")
    return val


def classify_report(
    report: dict[str, Any], *, mutation_id: str, target_sha256: str, exit_code: int, baseline: bool
) -> str:
    """Revalidate structured facts and derive only a supported result."""
    if type(exit_code) is not int or type(baseline) is not bool:
        return "unverified"
    try:
        value = parse_report(encode_report(report), mutation_id, target_sha256)
    except (ValueError, TypeError, RecursionError):
        return "unverified"
    if value["imports"]["reference_ok"] is not True:
        return "unverified"
    cases = value["cases"]
    if all(case[p] == "passed" for case in cases for p in ("setup", "call", "teardown")):
        return ("passed" if baseline else "survived") if exit_code == 0 else "unverified"
    if baseline or exit_code != 1:
        return "unverified"
    exp_case, exc, anchor, semantic = SIGNATURES[mutation_id]
    exp_fail = {"exception": exc, "anchor": anchor, "semantic": semantic}
    for case in cases:
        if case["setup"] != "passed" or case["teardown"] != "passed":
            return "unverified"
        if case["case"] == exp_case:
            if case["call"] != "failed" or case["failure"] != exp_fail:
                return "unverified"
        elif case["call"] != "passed":
            return "unverified"
    return "killed"
