"""Synthetic public contracts for the closed Node 3.1/3.2 profiles."""

from __future__ import annotations

import atexit
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from _support import run_git
from node_helpers import (
    ROOT,
    apply_ops,
    assert_checkout_module,
    build_public_node_evidence,
    forbid_calls,
    init_git_repo,
    make_process_receipt,
    node_policy_documents,
    observe_errors,
    rebind_evidence,
    write_review_files,
    write_tree,
)
from node_helpers import canonical_sha256 as _evidence_hash
from node_helpers import set_nested as _replace_evidence_value_base

import aiflow
import aiflow.node_verification as node
import aiflow.verification_service as verification_service
from aiflow.errors import AiflowError
from aiflow.evidence import validate_node_evidence
from aiflow.node_execution import _engine as _transaction_engine
from aiflow.node_execution import _source as _transaction_source
from aiflow.policy import POLICY_FILES, load_policy_bundle
from aiflow.verification import (
    V0_CHECK_IDS,
    V1_CHECK_IDS,
    V2_CHECK_IDS,
    VerificationContext,
    parse_verification_plan,
)
from aiflow.verification_level import determine_verification_level

assert_checkout_module(node, "src/aiflow/node_verification.py")

LOW_RISK = {
    "mechanical": True,
    "behavior_changed": False,
    "code_modified": False,
    "interaction_scope": "local",
    "regression_risk": False,
    "error_detectability": "high",
}
SOURCE = "src/local/example.ts"
_NATIVE_OWNERSHIP_UNIT_BYTES = {
    "scripts/windows-owned-launcher.cs": b"// public synthetic CS role, never compiled\n",
    "src/local/ownership/windows-native.ts": b"export const syntheticProducer = true;\n",
}


def _init_git(root: Path) -> None:
    init_git_repo(root)


@contextmanager
def _baseline_root_and_checkout_guard(runtime, monkeypatch, *, guard_when_empty: bool = False):
    """Hold real baseline root/checkout invariants constant across synthetic process loops."""
    check_root, checkout_files = runtime._check_root, runtime._checkout_files
    captured: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    checkout_captured: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    checkout_baseline: list[dict[str, object]] = []

    def check_baseline(*args, **kwargs):
        arguments = deepcopy((args, kwargs))
        check_root(*args, **kwargs) if not captured else assert_eq(
            arguments, captured[0], "Baseline root guard inputs changed"
        )
        captured.append(arguments)

    def checkout_snapshot(*args, **kwargs):
        arguments = deepcopy((args, kwargs))
        if not checkout_captured:
            checkout_baseline.append(deepcopy(checkout_files(*args, **kwargs)))
        else:
            assert arguments == checkout_captured[0], "Baseline checkout inputs changed"
        checkout_captured.append(arguments)
        return deepcopy(checkout_baseline[0])

    with monkeypatch.context() as mp:
        mp.setattr(runtime, "_check_root", check_baseline)
        mp.setattr(runtime, "_checkout_files", checkout_snapshot)
        yield captured, checkout_captured, checkout_baseline
        if captured or not guard_when_empty:
            assert captured and checkout_captured
            check_root(*captured[0][0], **captured[0][1])
            assert (
                checkout_files(*checkout_captured[0][0], **checkout_captured[0][1])
                == checkout_baseline[0]
            )


def assert_eq(actual: object, expected: object, msg: str) -> None:
    assert actual == expected, msg


@pytest.fixture
def tmp_path(tmp_path_factory: pytest.TempPathFactory, request) -> Path:
    prefix = (
        "n-" + request.param + "-" if getattr(request, "param", None) == "native-owned" else "n"
    )
    return tmp_path_factory.mktemp(prefix)


def _build_node_policy_seed_bytes() -> tuple[tuple[str, bytes], ...]:
    documents = node_policy_documents(1)
    return tuple(
        (name, yaml.safe_dump(documents[name], sort_keys=False).encode("utf-8"))
        for name in POLICY_FILES
    )


@pytest.fixture(scope="module")
def node_policy_seed_bytes() -> tuple[tuple[str, bytes], ...]:
    return _build_node_policy_seed_bytes()


@pytest.fixture
def node_policy_directory(
    tmp_path: Path, node_policy_seed_bytes: tuple[tuple[str, bytes], ...]
) -> Path:
    directory = tmp_path / "node-policy"
    directory.mkdir(parents=True, exist_ok=True)
    for name, data in node_policy_seed_bytes:
        (directory / name).write_bytes(data)
    return directory


def test_closed_profile_and_ci_contracts(
    tmp_path: Path, node_policy_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = load_policy_bundle(tmp_path, policy_directory=node_policy_directory)
    for level in ("V0", "V1", "V2"):
        unit = {"decision_unit_id": "DU-001", "change_characteristics": deepcopy(LOW_RISK)}
        if level == "V1":
            unit["change_characteristics"].update(code_modified=True, mechanical=False)
        elif level == "V2":
            unit["verification_requirements"] = {"targeted_mutation_required": True}
        decision = determine_verification_level(unit, policy)
        assert decision.level == level and bool(decision.blocking_reasons) is (level == "V2")

    orig = (node_policy_directory / "verification-levels.yaml").read_bytes()
    for mut in (
        lambda d: d["levels"][1]["checks"][-2].__setitem__("threshold", 84),
        lambda d: d["levels"][1]["checks"][-1].__setitem__("threshold", 89),
        lambda d: d["profile"].__setitem__("revision", 2),
        lambda d: d["levels"][1]["checks"].pop(),
        lambda d: d["levels"][1]["checks"][3].__setitem__("command", ["arbitrary-shell"]),
        lambda d: d["levels"][1]["checks"][3].__setitem__(
            "environment", {"NODE_OPTIONS": "--import=unreviewed"}
        ),
    ):
        doc = yaml.safe_load(orig)
        mut(doc)
        (node_policy_directory / "verification-levels.yaml").write_text(
            yaml.safe_dump(doc, sort_keys=False), encoding="utf-8"
        )
        with pytest.raises(AiflowError):
            load_policy_bundle(tmp_path, policy_directory=node_policy_directory)
    (node_policy_directory / "verification-levels.yaml").write_bytes(orig)

    shutil.copytree(node_policy_directory, tmp_path / ".ai/policy")
    forbid_calls(
        monkeypatch,
        (verification_service, "load_task_record"),
        (verification_service, "read_task_record_strict"),
        (verification_service, "_execute_plan"),
    )
    for options in ({}, {"finalize": True}, {"abandon": True}):
        with pytest.raises(AiflowError) as caught:
            verification_service.verify_task(tmp_path, "TASK-0001", ci=True, **options)
        assert caught.value.code == "VERIFY_NODE_CI_UNSUPPORTED"

    py_policy = load_policy_bundle(ROOT)
    digest = py_policy.sha256
    ctx = VerificationContext(ROOT, "TASK-0001", "a" * 40, "b" * 40, sys.executable, "node-test")
    for level, expected in (("V0", V0_CHECK_IDS), ("V1", V1_CHECK_IDS), ("V2", V2_CHECK_IDS)):
        plan = parse_verification_plan(py_policy, ctx, level=level, tool_available=lambda _a: True)
        assert tuple(c.check_id for c in plan.checks) == expected
        if level != "V0":
            chk = next(i for i in plan.checks if i.check_id == "diff_coverage")
            assert chk.threshold == 90 and any("tools/ci/check_coverage.py" in p for p in chk.argv)
    assert load_policy_bundle(ROOT).sha256 == digest


def source(lines: int) -> bytes:
    return "".join(f"export const value{i} = {i};\n" for i in range(lines)).encode()


def report(path: str, hits: list[int]) -> dict:
    return {
        "path": path,
        "statementMap": {
            str(i): {"start": {"line": i + 1, "column": 0}, "end": {"line": i + 1, "column": 24}}
            for i in range(len(hits))
        },
        "s": {str(i): count for i, count in enumerate(hits)},
        "fnMap": {},
        "f": {},
        "branchMap": {},
        "b": {},
    }


def _cov(
    reports: dict,
    *,
    sources: dict | None = None,
    expected: dict | None = None,
    changed: dict | None = None,
    deleted: tuple[str, ...] = (),
) -> dict[str, object]:
    return node.validate_node_line_coverage(
        reports,
        tracked_sources={SOURCE: source(1)} if sources is None else sources,
        expected_executable_lines={SOURCE: [1]} if expected is None else expected,
        changed_lines={} if changed is None else changed,
        deleted_sources=deleted,
    )


def _coverage_with_auxiliary_range(role: str) -> tuple[dict, dict]:
    data = report(SOURCE, [1])
    loc = {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": None}}
    if role == "statement":
        data["statementMap"]["0"] = loc
    elif role.startswith("fn_"):
        data["fnMap"] = {"0": {role.removeprefix("fn_"): loc}}
    elif role == "branch_loc":
        data["branchMap"] = {"0": {"loc": loc}}
    else:
        data["branchMap"] = {"0": {"locations": [loc]}}
    return data, loc


def test_coverage_boundaries_utf16_auxiliary_and_mapping_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def validate(hits: list[int], changed: list[int]) -> None:
        _cov(
            {SOURCE: report(SOURCE, hits)},
            sources={SOURCE: source(len(hits))},
            expected={SOURCE: list(range(1, len(hits) + 1))},
            changed={SOURCE: changed},
        )

    validate([1] * 85 + [0] * 15, [1, 2, 3, 4, 5, 6, 7, 8, 9, 86])
    for cov, tot in ((84, 100), (8499, 10000)):
        with pytest.raises(AiflowError):
            validate([1] * cov + [0] * (tot - cov), [1])
    for cov, tot in ((8, 9), (8999, 10000)):
        with pytest.raises(AiflowError):
            validate([1] * cov + [0] * (tot - cov), list(range(1, tot + 1)))

    same = report(SOURCE, [0, 1])
    same["statementMap"]["1"].update(start={"line": 1, "column": 25}, end={"line": 1, "column": 49})
    _cov(
        {SOURCE: same},
        sources={SOURCE: b"export const value0 = 0; export const value1 = 1;\n"},
        changed={SOURCE: [1]},
    )

    for nl in ("\n", "\r\n"):
        u16 = report(SOURCE, [0, 1])
        u16["statementMap"] = {
            "0": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 25}},
            "1": {"start": {"line": 1, "column": 26}, "end": {"line": 1, "column": 49}},
        }
        contents = ('export const face = "😀"; export const value = 1;' + nl).encode("utf-8")
        _cov({SOURCE: u16}, sources={SOURCE: contents}, changed={SOURCE: [1]})
        for variant in ("split_surrogate", "past_content", "utf8_byte_column"):
            bad = report(SOURCE, [1])
            bad["statementMap"]["0"]["end"]["column"] = (
                49 if variant == "split_surrogate" else (50 if variant == "past_content" else 51)
            )
            if variant == "split_surrogate":
                bad["statementMap"]["0"]["start"]["column"] = 22
            with pytest.raises(AiflowError):
                _cov({SOURCE: bad}, sources={SOURCE: contents}, changed={SOURCE: [1]})

    with pytest.raises(AiflowError):
        _cov({SOURCE: report(SOURCE, [1])}, sources={SOURCE: b'export const value = "\xff";\r\n'})

    roles = ("statement", "fn_decl", "fn_loc", "branch_loc", "branch_locations")
    for role in roles:
        for nl in ("\n", "\r\n"):
            contents = ('export const face = "😀";' + nl).encode()
            data, loc = _coverage_with_auxiliary_range(role)
            data["statementMap"]["0"]["end"]["column"] = 25
            loc["end"]["column"], loc["start"]["column"] = None, 25
            original = deepcopy(data)
            res = _cov({SOURCE: data}, sources={SOURCE: contents}, changed={SOURCE: [1]})
            assert res["total"] == {"covered": 1, "executable": 1, "threshold": 85}
            assert (
                res["changed"]
                == {"covered": 1, "executable": 1, "threshold": 90, "applicability": "applicable"}
                and data == original
            )

        for field, val in (
            ("start_column", None),
            ("end_line", None),
            ("end_line", True),
            ("end_line", 1.0),
            ("end_line", 0),
            ("end_line", 999),
            ("end_column", False),
            ("end_column", 24.0),
            ("end_column", float("inf")),
            ("end_column", float("nan")),
            ("end_column", "Infinity"),
            ("end_column", -1),
        ):
            data, loc = _coverage_with_auxiliary_range(role)
            pos, coord = field.split("_")
            loc[pos][coord] = val
            with pytest.raises(AiflowError) as caught:
                _cov({SOURCE: data})
            assert caught.value.code == "NODE_COVERAGE_INVALID"

        data, loc = _coverage_with_auxiliary_range(role)
        loc["start"]["line"] = 2
        with pytest.raises(AiflowError):
            _cov({SOURCE: data}, sources={SOURCE: source(2)})

    for map_name in ("fnMap", "branchMap"):
        for nesting in ("direct", "unknown", "list", "shared_object"):
            data, loc = _coverage_with_auxiliary_range(
                "fn_loc" if map_name == "fnMap" else "branch_loc"
            )
            unk = deepcopy(loc)
            if nesting == "direct":
                data[map_name]["0"] = unk
            else:
                data[map_name]["0"]["unknown"] = (
                    unk if nesting == "unknown" else ([unk] if nesting == "list" else loc)
                )
            with pytest.raises(AiflowError):
                _cov({SOURCE: data})

    unused = "src/local/unimported.ts"
    for missing_rep in (False, True):
        reps = {SOURCE: report(SOURCE, [1])}
        if not missing_rep:
            reps[unused] = report(unused, [0] * 99)
        with pytest.raises(AiflowError):
            _cov(
                reps,
                sources={SOURCE: source(1), unused: source(99)},
                expected={SOURCE: [1], unused: list(range(1, 100))},
                changed={SOURCE: [1]},
            )

    for variant in (
        "missing_statement",
        "out_of_source",
        "unknown_statement",
        "negative",
        "bool",
        "wrong_path",
    ):
        data = report(SOURCE, [1])
        if variant == "missing_statement":
            data["statementMap"] = {}
        elif variant == "out_of_source":
            data["statementMap"]["0"]["start"]["line"] = 999
        elif variant == "unknown_statement":
            data["s"]["unknown"] = 1
        elif variant == "negative":
            data["s"]["0"] = -1
        elif variant == "bool":
            data["s"]["0"] = True
        else:
            data["path"] = "../outside.ts"
        with pytest.raises(AiflowError):
            _cov({SOURCE: data})

    for p in ("scripts/build.mjs", "scripts/native.ps1", "scripts/owner.cs"):
        with pytest.raises(AiflowError):
            _cov({SOURCE: report(SOURCE, [1])}, changed={p: [1]})

    _cov({SOURCE: report(SOURCE, [1])}, deleted=("src/local/deleted.ts",))
    with pytest.raises(AiflowError):
        _cov({})

    for contents, exp, hits in (
        (source(3), [1, 2, 3], [1, 1]),
        (source(2) + b"export type Example = number;\n", [1, 2], [1, 1, 1]),
    ):
        with pytest.raises(AiflowError):
            _cov({SOURCE: report(SOURCE, hits)}, sources={SOURCE: contents}, expected={SOURCE: exp})

    other = "src/local/other.ts"
    with pytest.raises(AiflowError):
        _cov(
            {SOURCE: report(SOURCE, [1]), other: report(other, [1])},
            sources={SOURCE: source(1), other: source(1)},
        )
    with pytest.raises(TypeError):
        node.validate_node_line_coverage(
            {SOURCE: report(SOURCE, [1])},
            tracked_sources={SOURCE: source(1)},
            changed_lines={},
            deleted_sources=(),
        )

    for lines_v, hits in (
        ([1, 1], [1]),
        ([2, 1], [1, 1]),
        ([True], [1]),
        ([1.0], [1]),
        ([0], [1]),
        ([-1], [1]),
        ([999], [1]),
    ):
        with pytest.raises(AiflowError):
            _cov(
                {SOURCE: report(SOURCE, hits)},
                sources={SOURCE: source(len(hits))},
                expected={SOURCE: lines_v},
            )

    _cov(
        {SOURCE: report(SOURCE, [])},
        sources={SOURCE: b"export type Example = number;\n"},
        expected={SOURCE: []},
        changed={SOURCE: [1]},
    )
    for reps, exp in (
        ({SOURCE: report(SOURCE, [])}, {}),
        ({}, {SOURCE: []}),
        ({SOURCE: report(SOURCE, [])}, {SOURCE: [1]}),
    ):
        with pytest.raises(AiflowError):
            _cov(reps, sources={SOURCE: b"export type Example = number;\n"}, expected=exp)

    for partial in (False, True):
        with pytest.raises(AiflowError):
            validate_node_evidence(
                {
                    "schema_version": "3.1",
                    "mode": "local",
                    "conclusion": "passed",
                    "verification_level": "V1",
                    "partial": partial,
                    "checks": [
                        {"check_id": "ts_total_lines", "required": True, "status": "passed"}
                    ],
                },
                require_passed=True,
            )

    with monkeypatch.context() as mp:
        mp.setattr(node, "monotonic", lambda: 2.0)
        cache, sr = (
            {1: {0, 1}},
            {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": None}},
        )
        for args in (
            lambda: node._position(sr["end"], ["x"], cache, 1.0, allow_line_end=True),
            lambda: node._auxiliary_source_map({"0": {"decl": sr}}, "fnMap", ["x"], cache, 1.0),
            lambda: node._auxiliary_source_map({"0": {"loc": sr}}, "branchMap", ["x"], cache, 1.0),
        ):
            with pytest.raises(AiflowError) as caught:
                args()
            assert caught.value.code == "NODE_COVERAGE_TIMEOUT"

    with monkeypatch.context() as mp:
        clock = SimpleNamespace(now=0.0)
        mp.setattr(node, "monotonic", lambda: clock.now)

        class TimedEntries(dict):
            def items(self):
                yield "0", {}
                clock.now = 2.0
                yield "1", {}

        with pytest.raises(AiflowError) as caught:
            node._auxiliary_source_map(TimedEntries(), "fnMap", ["x"], {1: {0, 1}}, 1.0)
        assert caught.value.code == "NODE_COVERAGE_TIMEOUT"


@pytest.fixture
def node_public_evidence(tmp_path: Path, node_policy_directory: Path):
    return lambda level="V1": build_public_node_evidence(
        tmp_path, level=level, revision=1, policy_directory=node_policy_directory
    )


def _replace_evidence_value(evidence, path, value):
    _replace_evidence_value_base(evidence, path, value)
    if path[0] == "node_binding":
        evidence["node_binding_sha256"] = _evidence_hash(evidence["node_binding"])


def test_public_evidence_contracts_mutations_prefixes_and_schemas(
    node_public_evidence, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aiflow.evidence as module
    from aiflow.contracts import require_valid_contract

    for level in ("V0", "V1"):
        ev = node_public_evidence(level)
        before = deepcopy(ev)
        validate_node_evidence(ev, require_passed=True)
        require_valid_contract("evidence", ev)
        assert ev == before and sum(len(r["executions"]) for r in ev["checks"]) == (
            8 if level == "V0" else 10
        )

    base_v1 = node_public_evidence("V1")
    mutations = [
        (("schema_version",), "3.0"),
        (("mode",), "ci"),
        (("verification_level",), "V2"),
        (("conclusion",), "provisional"),
        (("task_id",), "TASK-../1"),
        (("decision_unit_ids",), []),
        (("decision_unit_ids",), ["DU-001", "DU-001"]),
        (("decision_unit_ids",), [1]),
        (("repository_id",), "bad"),
        (("generated_at",), "2026-10-31"),
        (("generated_at",), "2026-10-31T00:00:00"),
        (("generated_at",), "2026-99-99T00:00:00Z"),
        (("branch",), "bad\nbranch"),
        (("branch",), "\ud800"),
        (("base_commit",), "A" * 40),
        (("subject_commit",), 1),
        (("policy_sha256",), "x" * 64),
        (("node_binding_sha256",), "0" * 64),
        (("node_binding", "profile", "revision"), True),
        (("node_binding", "profile", "revision"), 1.0),
        (("node_binding", "profile", "id"), "arbitrary"),
        (("node_binding", "subject_tree"), "x" * 40),
        (("node_binding", "materials_sha256"), "A" * 64),
        (("node_binding", "execution_contract_sha256"), "0" * 64),
        (("node_binding", "prepared", "size"), True),
        (("node_binding", "prepared", "size"), 1.0),
        (("node_binding", "prepared", "size"), 0),
        (("node_binding", "prepared", "size"), 65537),
        (("node_binding", "prepared", "ref"), "https://example.com/prepared.json"),
        (("node_binding", "run", "ref"), "logs/../node/run.json"),
        (("node_binding", "run", "ref"), "logs/CON/node/run.json"),
        (("node_binding", "run", "ref"), "logs/alias./node/run.json"),
        (("node_binding", "run", "size"), 16777217),
        (("node_binding", "run", "sha256"), "not-a-digest"),
        (("reproduce_command",), ["/private/python", "-m", "aiflow"]),
        (("reproduce_command", 6), "../actor"),
        (("reproduce_command", 6), "bad\nactor"),
        (("unverified_scenarios",), ["fabricated"]),
        (("checks", 0, "required"), 1),
        (("checks", 0, "status"), "unknown"),
        (("checks", 0, "check_id"), "smoke"),
        (("checks", 0, "executions"), []),
        (("checks", 0, "executions", 0, "execution_id"), "EXEC-002"),
        (("checks", 0, "executions", 0, "argv_template"), ["arbitrary"]),
        (("checks", 0, "executions", 0, "argv_template"), [True]),
        (("checks", 0, "executions", 0, "cwd_role"), "isolated"),
        (("checks", 0, "executions", 0, "timeout_seconds"), 30.0),
        (("checks", 0, "executions", 0, "timeout_seconds"), True),
        (("checks", 0, "executions", 0, "timeout_seconds"), 31),
        (("checks", 0, "executions", 0, "returncode"), False),
        (("checks", 0, "executions", 0, "returncode"), 0.0),
        (("checks", 0, "executions", 0, "returncode"), -1),
        (("checks", 0, "executions", 0, "returncode"), None),
        (("checks", 0, "executions", 0, "duration_ms"), 0.0),
        (("checks", 0, "executions", 0, "duration_ms"), -1),
        (("checks", 0, "executions", 0, "timed_out"), 0),
        (("checks", 0, "executions", 0, "stdout_overflow"), 0),
        (("checks", 0, "executions", 0, "stderr_overflow"), 0),
        (("checks", 0, "executions", 0, "execution_error"), 0),
        (("checks", 0, "executions", 0, "cleanup"), "maybe"),
        (("checks", 0, "executions", 0, "stdout", "bytes"), True),
        (("checks", 0, "executions", 0, "stdout", "bytes"), 0.0),
        (("checks", 0, "executions", 0, "stdout", "bytes"), 1048577),
        (("checks", 0, "executions", 0, "stdout", "sha256"), "0" * 64),
        (
            ("checks", 0, "executions", 0, "stdout", "raw_ref"),
            "logs/other/node/raw/EXEC-001/stdout.raw",
        ),
        (
            ("checks", 0, "executions", 0, "stderr", "log_ref"),
            "logs/node-evidence/node/raw/EXEC-001/stdout.log",
        ),
        (("node_binding", "coverage", "scope_files"), 0),
        (("node_binding", "coverage", "scope_files"), True),
        (("node_binding", "coverage", "scope_files"), 2.0),
        (("node_binding", "coverage", "method"), "invented"),
        (("node_binding", "coverage", "total", "threshold"), 84),
        (("node_binding", "coverage", "total", "threshold"), 85.0),
        (("node_binding", "coverage", "total", "executable"), 0),
        (("node_binding", "coverage", "total", "covered"), 101),
        (("node_binding", "coverage", "total", "covered"), 84),
        (("node_binding", "coverage", "changed", "covered"), 8),
        (("node_binding", "coverage", "changed", "executable"), 101),
        (("node_binding", "coverage", "changed", "applicability"), "not_applicable"),
        (("node_binding", "coverage"), None),
    ]
    for path, val in mutations:
        ev = deepcopy(base_v1)
        _replace_evidence_value(ev, path, val)
        with pytest.raises(AiflowError):
            validate_node_evidence(ev)

    for path in (
        (),
        ("node_binding",),
        ("node_binding", "profile"),
        ("node_binding", "coverage"),
        ("checks", 0),
        ("checks", 0, "executions", 0),
        ("checks", 0, "executions", 0, "stdout"),
    ):
        ev = deepcopy(base_v1)
        t = ev
        for k in path:
            t = t[k]
        t["unknown"] = True
        with pytest.raises(AiflowError):
            validate_node_evidence(ev)

    for prefix in (0, 1, 5, 6, 8, 9, 10):
        ev, rem = deepcopy(base_v1), prefix
        for chk in ev["checks"]:
            exp = len(chk["executions"])
            chk["executions"] = chk["executions"][:rem]
            rem = max(0, rem - exp)
            chk["status"] = "passed" if exp and len(chk["executions"]) == exp else "unverified"
        ev["node_binding"]["coverage"] = None
        if prefix == 10:
            ev["checks"][6]["status"] = "failed"
        ev["unverified_scenarios"] = [
            r["check_id"] for r in ev["checks"] if r["status"] == "unverified"
        ]
        ev["conclusion"] = "failed"
        ev["node_binding_sha256"] = _evidence_hash(ev["node_binding"])
        validate_node_evidence(ev)
        with pytest.raises(AiflowError, match="not passed"):
            validate_node_evidence(ev, require_passed=True)

    for mut in (
        lambda e: e["checks"][0]["executions"][0].__setitem__("returncode", 7),
        lambda e: e["checks"][0]["executions"][0].update(cleanup="unknown", execution_error=True),
        lambda e: e["checks"][0]["executions"][0].__setitem__("timed_out", True),
        lambda e: (
            e["checks"][0]["executions"][0].__setitem__("stdout_overflow", True)
            or e["checks"][0]["executions"][0]["stdout"].update(bytes=1048576, sha256="a" * 64)
        ),
        lambda e: e["checks"][0]["executions"][0].update(
            cleanup="not_started", returncode=None, execution_error=True
        ),
    ):
        ev = deepcopy(base_v1)
        mut(ev)
        ev["checks"][0]["status"] = "failed"
        for chk in ev["checks"][1:]:
            chk.update(executions=[], status="unverified")
        ev["node_binding"]["coverage"] = None
        ev["unverified_scenarios"] = [r["check_id"] for r in ev["checks"][1:]]
        ev["conclusion"] = "failed"
        rebind_evidence(ev)
        validate_node_evidence(ev)
        ev["checks"][1]["executions"] = deepcopy(base_v1["checks"][1]["executions"])
        with pytest.raises(AiflowError):
            validate_node_evidence(ev)

    na = deepcopy(base_v1)
    na["node_binding"]["coverage"]["changed"].update(
        covered=0, executable=0, applicability="not_applicable"
    )
    na["node_binding_sha256"] = _evidence_hash(na["node_binding"])
    validate_node_evidence(na, require_passed=True)

    with monkeypatch.context() as mp:
        forbid_calls(
            mp,
            (module, "require_valid_contract"),
            (Path, "open"),
            (verification_service, "verify_task"),
        )
        validate_node_evidence(deepcopy(base_v1), require_passed=True)

    dest, arch = tmp_path / "node-evidence.json", tmp_path / "node-archive.json"
    module.save_evidence(dest, deepcopy(base_v1), archive_path=arch)
    assert json.loads(dest.read_text()) == json.loads(arch.read_text()) == base_v1
    with monkeypatch.context() as mp:
        forbid_calls(mp, (module, "atomic_write_json"))
        bad = deepcopy(base_v1)
        _replace_evidence_value(bad, ("node_binding", "profile", "revision"), 1.0)
        with pytest.raises(AiflowError):
            module.save_evidence(dest, bad, archive_path=arch)

    for base_lvl, mut in (
        ("V1", lambda e: e.__setitem__("arbitrary", True)),
        ("V1", lambda e: e.__setitem__("phase", "final")),
        ("V1", lambda e: e["node_binding"].__setitem__("arbitrary", True)),
        ("V1", lambda e: e["checks"][0].__setitem__("category", "contract")),
        ("V1", lambda e: e["checks"].pop()),
        ("V1", lambda e: e["checks"].append(deepcopy(e["checks"][0]))),
        (
            "V0",
            lambda e: e["node_binding"].__setitem__(
                "coverage", deepcopy(base_v1["node_binding"]["coverage"])
            ),
        ),
    ):
        ev = node_public_evidence("V0") if base_lvl == "V0" else deepcopy(base_v1)
        mut(ev)
        with pytest.raises(AiflowError):
            require_valid_contract("evidence", ev)


def _setup_synthetic_engine(root: Path, mp: pytest.MonkeyPatch):
    import aiflow.node_execution as runtime

    site = root / "site-packages"
    for mod in ("sitecustomize", "usercustomize"):
        mp.delitem(sys.modules, mod, raising=False)
    mp.setattr(
        runtime,
        "_engine_site_facts",
        lambda: {
            "prefix": str(site.parent),
            "base_prefix": str(site.parent),
            "site_roots": [str(site)],
            "active_site_roots": [str(site)],
            "enable_user_site": False,
        },
        raising=False,
    )
    names = {
        "aiflow": "aiflow",
        "PyYAML": "yaml",
        "jsonschema": "jsonschema",
        "attrs": "attrs",
        "referencing": "referencing",
        "jsonschema-specifications": "jsonschema_specifications",
        "rpds-py": "rpds",
        "typing_extensions": "typing_extensions",
    }
    dists, mods = {}, {}
    for name, module in names.items():
        rel = Path(module) / "__init__.py"
        p = site / rel
        p.parent.mkdir(parents=True)
        p.write_bytes(b"# controlled unit fixture; never imported\n")
        dists[name] = SimpleNamespace(
            files=[rel],
            metadata={"Name": name},
            version="1.0",
            locate_file=lambda v, b=site: b / v,
            read_text=lambda _n: None,
        )
        mods[module] = SimpleNamespace(__file__=str(p), __spec__=SimpleNamespace(origin=str(p)))
    orig_dist, orig_imp = runtime.importlib.metadata.distribution, runtime.importlib.import_module
    mp.setattr(
        runtime.importlib.metadata,
        "distribution",
        lambda n: (
            (_ for _ in ()).throw(runtime.importlib.metadata.PackageNotFoundError(n))
            if n in dists and dists[n] is None
            else (dists[n] if n in dists else orig_dist(n))
        ),
    )
    mp.setattr(runtime.importlib, "import_module", lambda n: mods[n] if n in mods else orig_imp(n))
    mp.setattr(aiflow, "__file__", str(site / "aiflow/__init__.py"))
    return runtime, site, dists, mods


@pytest.fixture
def synthetic_installed_engine(tmp_path, monkeypatch):
    return _setup_synthetic_engine(tmp_path, monkeypatch)


def test_ordinary_engine_and_startup_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import site as std_site

    import aiflow.node_execution as rt

    facts_now = rt._engine_site_facts()
    assert set(facts_now) == {
        "prefix",
        "base_prefix",
        "site_roots",
        "active_site_roots",
        "enable_user_site",
    }
    assert facts_now["prefix"] == str(Path(sys.prefix).absolute()) and facts_now[
        "base_prefix"
    ] == str(Path(sys.base_prefix).absolute())
    assert facts_now["enable_user_site"] is std_site.ENABLE_USER_SITE and facts_now[
        "site_roots"
    ] == [str(Path(v).absolute()) for v in std_site.getsitepackages()]

    for idx, (mut, msg) in enumerate(
        (
            (
                ("write", "s", "aiflow/unexpected.py", b"unrecorded installation bytes"),
                "unrecorded file",
            ),
            (
                (
                    "write",
                    "s",
                    "aiflow/__pycache__/unexpected.pyc",
                    b"unrecorded installation bytes",
                ),
                "unrecorded file",
            ),
            (
                (
                    "attr",
                    "d",
                    "aiflow",
                    "read_text",
                    lambda _e: lambda _n: '{"dir_info":{"editable":true}}',
                ),
                "",
            ),
            (("set", "d", "PyYAML", None), ""),
            (("attr", "d", "PyYAML", "files", []), ""),
            (("attr", "m", "yaml", "__file__", lambda e: str(e["s"] / "outside.py")), ""),
            (("attr", "m", "yaml", "__spec__", None), ""),
            (
                ("attr", "aiflow", "__file__", lambda e: str(e["s"] / "jsonschema/__init__.py")),
                "does not belong",
            ),
            (
                (
                    ("set", "d", "typing_extensions", None),
                    (
                        "attr",
                        "aiflow",
                        "__file__",
                        lambda e: str(e["s"] / "jsonschema/__init__.py"),
                    ),
                ),
                "does not belong",
            ),
            (lambda _e: [1, 4096], "Combined material inventory"),
            (lambda _e: [4096, 1], "Combined material inventory"),
        )
    ):
        with monkeypatch.context() as mp:
            runtime, site, dists, mods = _setup_synthetic_engine(tmp_path / f"eng-{idx}", mp)
            res = apply_ops({"s": site, "d": dists, "m": mods, "aiflow": aiflow}, mut)
            with pytest.raises(AiflowError) as caught:
                runtime._engine(budget=res if isinstance(res, list) else None)
            if msg:
                assert msg in str(caught.value)

    def setup_setuptools(root: Path, mp: pytest.MonkeyPatch):
        runtime, site, dists, mods = _setup_synthetic_engine(root, mp)
        data = runtime._DISTUTILS_PTH + b"\n"
        hook = site / "distutils-precedence.pth"
        hook.write_bytes(data)
        record = runtime.importlib.metadata.PackagePath(hook.name)
        record.hash = SimpleNamespace(
            mode="sha256",
            value=base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("="),
        )
        record.size = len(data)
        files: list[Any] = [record]
        for mod in ("setuptools", "_distutils_hack"):
            rel = Path(mod) / "__init__.py"
            p = site / rel
            p.parent.mkdir()
            p.write_bytes(b"# controlled startup dependency; never imported\n")
            files.append(rel)
            mods[mod] = SimpleNamespace(__file__=str(p), __spec__=SimpleNamespace(origin=str(p)))
        dist = SimpleNamespace(
            files=files,
            metadata={"Name": "setuptools"},
            version="1.0",
            locate_file=lambda v, s=site: s / v,
            read_text=lambda _n: None,
        )
        dists["setuptools"] = dist
        return runtime, site, dist, mods, record, hook

    for nl in (b"\n", b"\r\n"):
        with monkeypatch.context() as mp:
            runtime, site, _d, _m, record, hook = setup_setuptools(tmp_path / f"st-{len(nl)}", mp)
            data = runtime._DISTUTILS_PTH + nl
            hook.write_bytes(data)
            record.hash.value = (
                base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            )
            record.size = len(data)
            budget = [1000, 1024 * 1024]
            startup = runtime._engine_startup(site, budget)
            assert (
                startup["setuptools"] is True
                and len(startup["files"]) == 1
                and startup["files"][0]["sha256"] == hashlib.sha256(data).hexdigest()
                and startup["files"][0]["identity"] == runtime._identity(hook.lstat())
                and budget == [998, 1024 * 1024 - len(data)]
            )
            inv = runtime._engine()
            assert (
                inv["startup"]["setuptools"] is True
                and inv["distributions"][-1]["name"] == "setuptools"
                and {Path(r["path"]).parent.name for r in inv["distributions"][-1]["files"]}
                >= {"setuptools", "_distutils_hack"}
            )

    for idx, mut in enumerate(
        (
            lambda e: e["hk"].write_bytes(e["hk"].read_bytes().replace(b"local", b"wrong")),
            lambda e: e["hk"].write_bytes(e["hk"].read_bytes() + b"import unbound_startup_code\n"),
            lambda e: e["hk"].rename(e["hk"].with_name("unbound.pth")),
            ("attr", "d", "files", lambda e: e["d"].files[1:]),
            ("attr", "r", "hash", None),
            ("attr", "r", "hash", "mode", "md5"),
            ("attr", "r", "hash", "value", "unbound"),
            ("attr", "r", "size", True),
            ("attr", "r", "size", lambda e: float(e["r"].size)),
            ("attr", "r", "size", lambda e: e["r"].size + 1),
            (
                "attr",
                "d",
                "locate_file",
                lambda e: lambda v, st=e["s"]: st.parent / "other-installation" / v,
            ),
            lambda e: e["mp"].setitem(sys.modules, "sitecustomize", SimpleNamespace()),
            (
                "write",
                "s",
                "__pycache__/sitecustomize.cpython-311.pyc",
                b"unbound bytecode, never executed",
            ),
            ("write", "s", "setuptools/unbound.pyc", b"unrecorded"),
            ("write", "s", "_distutils_hack/unbound.py", b"unrecorded"),
            ("attr", "m", "_distutils_hack", "__file__", lambda e: str(e["s"] / "unbound.py")),
            lambda _e: [0, 1024 * 1024],
            lambda _e: [1000, 1],
        )
    ):
        with monkeypatch.context() as mp:
            runtime, site, dist, mods, record, hook = setup_setuptools(tmp_path / f"sm-{idx}", mp)
            res = apply_ops(
                {"mp": mp, "s": site, "d": dist, "m": mods, "r": record, "hk": hook}, mut
            )
            with pytest.raises(AiflowError):
                runtime._engine(budget=res if isinstance(res, list) else None)

    with monkeypatch.context() as mp:
        runtime, site, _d, _m = _setup_synthetic_engine(tmp_path / "sf", mp)
        base_facts = runtime._engine_site_facts()
        for field, val in (
            ("prefix", "relative"),
            ("prefix", None),
            ("enable_user_site", True),
            ("enable_user_site", None),
            ("enable_user_site", 0),
            ("site_roots", []),
            ("site_roots", ()),
            ("site_roots", ["relative"]),
            ("site_roots", [1]),
            ("active_site_roots", "unbound"),
            ("active_site_roots", ["relative"]),
        ):
            f = deepcopy(base_facts)
            f[field] = val
            mp.setattr(runtime, "_engine_site_facts", lambda fl=f: fl)
            with pytest.raises(AiflowError):
                runtime._engine_startup(site, [1000, 1024 * 1024])

    for idx, mut in enumerate(
        (
            lambda _mp, _s, p, f: f["site_roots"].append(str(p / "outside-installation")),
            lambda _mp, _s, p, f: f["active_site_roots"].append(str(p / "outside-installation")),
            lambda _mp, s, _p, f: f["site_roots"].append(str(s)),
            lambda mp, _s, _p, _f: mp.setitem(sys.modules, "usercustomize", SimpleNamespace()),
            *(
                lambda _mp, _s, p, f, fn=fn: (
                    f["site_roots"].append(str(p))
                    or (p / fn).write_bytes(runtime._DISTUTILS_PTH + b"\n")
                )
                for fn in ("unbound.pth", "sitecustomize.py", "distutils-precedence.pth")
            ),
        )
    ):
        with monkeypatch.context() as mp:
            runtime, site, _d, _m = _setup_synthetic_engine(tmp_path / f"sr-{idx}", mp)
            f = runtime._engine_site_facts()
            mut(mp, site, site.parent, f)
            mp.setattr(runtime, "_engine_site_facts", lambda fl=f: fl)
            with pytest.raises(AiflowError):
                runtime._engine_startup(site, [1000, 1024 * 1024])

    with monkeypatch.context() as mp:
        runtime, site, _d, _m = _setup_synthetic_engine(tmp_path / "pyvenv", mp)
        cfg = site.parent / "pyvenv.cfg"
        for bad_cfg in (
            b"include-system-site-packages=true\n",
            b"home=controlled\n",
            b"include-system-site-packages=false\ninclude-system-site-packages=false\n",
            b"\xff",
        ):
            cfg.write_bytes(bad_cfg)
            with pytest.raises(AiflowError):
                runtime._engine_startup(site, [1000, 1024 * 1024])
        cfg.unlink()
        absent = runtime._engine()
        assert absent["startup"]["pyvenv_configuration"] is None
        first = b"include-system-site-packages=false\nhome=controlled-a\n"
        cfg.write_bytes(first)
        initial = runtime._engine()
        assert (
            initial["startup"]["pyvenv_configuration"]["sha256"]
            == hashlib.sha256(first).hexdigest()
        )
        cfg.write_bytes(b"include-system-site-packages=false\nhome=controlled-b\n")
        changed = runtime._engine()
        assert (
            runtime._canonical(changed) != runtime._canonical(initial) != runtime._canonical(absent)
        )
        cfg.unlink()
        removed = runtime._engine()
        assert removed["startup"]["pyvenv_configuration"] is None and runtime._canonical(
            removed
        ) != runtime._canonical(changed)


def _negative_process_original(runtime, directory, argv, cwd, environment, stdout):
    receipt = make_process_receipt(argv, cwd, environment, stdout)
    write_tree(
        directory,
        {
            "stdout.raw": stdout,
            "stdout.log": stdout,
            "stderr.raw": b"",
            "stderr.log": b"",
            "receipt.json": runtime._canonical(receipt),
        },
    )
    return receipt


_NEGATIVE_MATERIAL_PAYLOAD_SEED_CACHE: list[Path] = []


def _get_negative_material_payload_seed() -> Path:
    if _NEGATIVE_MATERIAL_PAYLOAD_SEED_CACHE:
        return _NEGATIVE_MATERIAL_PAYLOAD_SEED_CACHE[0]
    import aiflow.node_execution as runtime

    seed_dir = tempfile.TemporaryDirectory(
        prefix="aiflow-neg-mat-seed-", ignore_cleanup_errors=True
    )
    atexit.register(seed_dir.cleanup)
    payload = Path(seed_dir.name) / "preparation"
    node_root = payload / "node"
    npm_root = node_root / "node_modules/npm"
    (npm_root / "bin").mkdir(parents=True)
    (npm_root / "package.json").write_bytes(
        runtime._canonical({"name": "npm", "version": runtime.VERSIONS["npm"]})
    )
    pe = bytearray(128)
    pe[:2], pe[60:64], pe[64:68], pe[68:70], pe[88:90] = (
        b"MZ",
        (64).to_bytes(4, "little"),
        b"PE\0\0",
        (0x8664).to_bytes(2, "little"),
        (0x20B).to_bytes(2, "little"),
    )
    (node_root / "node.exe").write_bytes(pe)
    for p in (node_root / "npm.cmd", npm_root / "bin/npm.cmd", npm_root / "bin/npm-cli.js"):
        p.write_bytes(b"fixed synthetic fixture bytes")
    deps = payload / "dependencies/node_modules"
    for name, ver in (
        ("vitest", runtime.VERSIONS["vitest"]),
        ("@vitest/coverage-v8", runtime.VERSIONS["vitest"]),
        ("vite", runtime.VERSIONS["vite"]),
    ):
        folder = deps / name
        folder.mkdir(parents=True)
        (folder / "package.json").write_bytes(runtime._canonical({"name": name, "version": ver}))
    _NEGATIVE_MATERIAL_PAYLOAD_SEED_CACHE.append(payload)
    return payload


def _build_negative_materials(root: Path, monkeypatch: pytest.MonkeyPatch):
    import aiflow.node_execution as runtime

    payload = root / ".ai/tasks/TASK-0001/logs/node-payload/preparation"
    payload.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_get_negative_material_payload_seed(), payload)
    node_root = payload / "node"
    npm_root = node_root / "node_modules/npm"
    package = {"name": "npm", "version": runtime.VERSIONS["npm"]}
    deps = payload / "dependencies/node_modules"
    packages = {
        "node_modules/" + n: {
            "version": v,
            "resolved": "https://registry.npmjs.org/synthetic/-/synthetic.tgz",
            "integrity": "sha512-synthetic",
        }
        for n, v in (
            ("vitest", runtime.VERSIONS["vitest"]),
            ("@vitest/coverage-v8", runtime.VERSIONS["vitest"]),
            ("vite", runtime.VERSIONS["vite"]),
        )
    }
    source, engine, host = (
        {"files": [], "subject": "synthetic"},
        {"distributions": []},
        {"git": {"path": str(root / "Git/cmd/git.exe")}},
    )
    monkeypatch.setattr(runtime, "_source", lambda *_a, **_kw: source)
    monkeypatch.setattr(
        runtime, "_source_contract", lambda *_a, **_kw: ({}, {"packages": packages})
    )
    monkeypatch.setattr(runtime, "_engine", lambda **_kw: engine)
    monkeypatch.setattr(runtime, "_host_tools", lambda **_kw: host)
    inventory = runtime._inventory(node_root)
    manifests = {
        "source.json": deepcopy(source),
        "node.json": {"runtime": inventory, "selected": "node.exe"},
        "npm.json": {
            "runtime_sha256": runtime._sha(runtime._canonical(inventory)),
            "entry": "node_modules/npm/bin/npm-cli.js",
            "shim": "npm.cmd",
            "package": package,
        },
        "dependencies.json": runtime._inventory(deps),
        "engine.json": deepcopy(engine),
        "host-tools.json": deepcopy(host),
        "preflight.json": {},
    }
    prepared = {
        "payload": {"path": str(payload)},
        "binding": {"subject_commit": "b" * 40, "profile": runtime.PROFILE},
    }
    preflight_root = payload.parent.parent / "node-preflight-preparation"
    environment = runtime._environment(
        node_root / "node.exe", payload / "dependencies", preflight_root, Path(host["git"]["path"])
    )
    for name, argv, expected in (
        ("node", (str(node_root / "node.exe"), "--version"), "v" + runtime.VERSIONS["node"]),
        (
            "npm",
            (str(node_root / "node.exe"), str(npm_root / "bin/npm-cli.js"), "--version"),
            runtime.VERSIONS["npm"],
        ),
    ):
        d = preflight_root / name
        rec = _negative_process_original(
            runtime, d, argv, payload, environment, expected.encode() + b"\n"
        )
        manifests["preflight.json"][name] = {
            "directory": str(d),
            "receipt": rec,
            "expected": expected,
        }
    return runtime, payload, prepared, manifests


@pytest.fixture
def negative_material_originals(tmp_path, monkeypatch):
    return _build_negative_materials(tmp_path, monkeypatch)


def test_material_recheck_governance_advancement_and_bounded_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, node_policy_directory, node_public_evidence
) -> None:
    import aiflow.approval as approval
    import aiflow.node_execution as runtime
    from aiflow.process_runner import NodeProcessResult

    def _set_raw_v(e: dict[str, Any]) -> None:
        (e["pd"] / "stdout.raw").write_bytes(b"v0.0.0\n")
        (e["pd"] / "stdout.log").write_bytes(b"v0.0.0\n")
        e["rec"].update(stdout_size=7, stdout_sha256=e["rt"]._sha(b"v0.0.0\n"))

    def _node_rt(e: dict[str, Any], fn: Any) -> None:
        m = e["m"]
        fn(m["node.json"]["runtime"]["entries"])
        m["npm.json"]["runtime_sha256"] = runtime._sha(
            runtime._canonical(m["node.json"]["runtime"])
        )

    def _rewrite_npm_pkg(e: dict[str, Any], field: str, val: str) -> None:
        pkg = e["m"]["npm.json"]["package"]
        pkg[field] = val
        (e["p"] / "node/node_modules/npm/package.json").write_bytes(e["rt"]._canonical(pkg))

    mat_muts = (
        (("mkdir", "p", "unowned"), None, None),
        (("set", "pr", "payload", "path", lambda e: str(e["p"] / "node")), None, None),
        (("mkdir", "p", "dependencies/unowned"), None, None),
        (("set", "m", "node.json", "selected", "other.exe"), None, None),
        (("set", "m", "node.json", "extra", True), None, None),
        (("set", "m", "node.json", "runtime", "root", lambda e: str(e["p"])), None, None),
        (("set", "m", "dependencies.json", "root", lambda e: str(e["p"])), None, None),
        (("set", "m", "npm.json", "extra", True), None, None),
        (("set", "m", "npm.json", "runtime_sha256", "0" * 64), None, None),
        (("set", "m", "npm.json", "entry", "../outside"), None, None),
        (("set", "m", "npm.json", "shim", "../outside"), None, None),
        ((lambda e: _rewrite_npm_pkg(e, "name", "wrong")), None, None),
        ((lambda e: _rewrite_npm_pkg(e, "version", "wrong")), None, None),
        (("set", "m", "npm.json", "package", {"name": "other", "version": "0"}), None, None),
        (("write", "p", "node/npm.cmd", b"different shim"), None, None),
        (
            (lambda e: _node_rt(e, lambda x: x.append({"path": "outside.exe", "kind": "file"}))),
            None,
            None,
        ),
        (
            (
                lambda e: _node_rt(
                    e,
                    lambda x: e["m"]["node.json"]["runtime"].__setitem__(
                        "entries", [r for r in x if r["path"] != "node.exe"]
                    ),
                )
            ),
            None,
            None,
        ),
        (("corrupt", "p", "node/node.exe"), "NODE_MATERIALS_DRIFT", None),
        (
            ("write", "p", "dependencies/node_modules/vite/unknown.js", b"extra dependency file"),
            "NODE_MATERIALS_DRIFT",
            None,
        ),
        (("set", "m", "source.json", "extra", True), "NODE_MATERIALS_DRIFT", None),
        (("set", "m", "engine.json", "extra", True), "NODE_ENGINE_DRIFT", None),
        (("set", "m", "host-tools.json", "extra", True), "NODE_MATERIALS_DRIFT", None),
        (("pop", "m", "preflight.json", "npm"), None, None),
        (("set", "m", "preflight.json", "other", {}), None, None),
        (("set", "m", "preflight.json", "node", "directory", lambda e: str(e["p"])), None, None),
        (("set", "m", "preflight.json", "node", "expected", "0"), None, None),
        (("set", "rec", "timeout_seconds", True), None, None),
        (("set", "rec", "timeout_seconds", 30.0), None, None),
        (("set", "m", "preflight.json", "node", "extra", True), None, None),
        (("set", "rec", "argv", ["unbound.exe"]), None, None),
        (("set", "rec", "cwd", lambda e: str(e["p"] / "node")), None, None),
        (("set", "rec", "environment_sha256", "0" * 64), None, None),
        (("set", "rec", "returncode", False), None, None),
        (("set", "rec", "stdout_size", lambda e: float(e["rec"]["stdout_size"])), None, None),
        (("set", "rec", "stdout_size", -1), None, None),
        (("set", "rec", "duration_ms", -1), None, None),
        (("set", "rec", "timed_out", 0), None, None),
        (("set", "rec", "receipt", "stdout_eof", False), None, None),
        (("set", "rec", "receipt", "process_id", True), None, None),
        (("set", "rec", "receipt", "creation_time_filetime", 0), None, None),
        ((lambda e: e["rec"].update(cleanup="unknown", execution_error=True)), None, None),
        (("unlink", "pd", "stdout.raw"), "NODE_MATERIALS_INVALID", "missing or unreadable"),
        (("write", "pd", "stdout.raw", b"replaced"), None, None),
        (("write", "pd", "stdout.log", b"rewritten display"), None, "display log differs"),
        ((_set_raw_v), None, "preflight version changed"),
    )
    for idx, (mut, code, msg) in enumerate(mat_muts):
        with monkeypatch.context() as mp:
            rt, payload, prepared, manifests = _build_negative_materials(tmp_path / f"mr-{idx}", mp)
            np = manifests["preflight.json"]["node"]
            receipt, probe_dir = np["receipt"], Path(np["directory"])
            apply_ops(
                {
                    "rt": rt,
                    "p": payload,
                    "pr": prepared,
                    "m": manifests,
                    "rec": receipt,
                    "pd": probe_dir,
                },
                mut,
            )
            (probe_dir / "receipt.json").write_bytes(rt._canonical(receipt))
            with pytest.raises((AiflowError, FileNotFoundError)) as caught:
                rt._check_materials(payload.parents[5], prepared, manifests)
            assert isinstance(caught.value, AiflowError)
            if code:
                assert caught.value.code == code
            if msg:
                assert msg in str(caught.value)

    # Unrecorded site startup hooks invalidate bound engine
    for hook in ("unit-injected.pth", "sitecustomize.py", "sitecustomize/__init__.py"):
        with monkeypatch.context() as mp:
            rt_e, site, _d, _m = _setup_synthetic_engine(
                tmp_path / f"sh-e-{hook.replace('/', '_')}", mp
            )
            _rt_m, payload, prepared, manifests = _build_negative_materials(
                tmp_path / f"sh-m-{hook.replace('/', '_')}", mp
            )
            manifests["engine.json"] = _transaction_engine()
            mp.setattr(rt_e, "_engine", _transaction_engine)
            hp = site / hook
            hp.parent.mkdir(exist_ok=True)
            hp.write_bytes(b"# unrecorded startup input, never executed\n")
            with pytest.raises(AiflowError):
                rt_e._check_materials(payload.parents[5], prepared, manifests)

    # Governance audit paths & mutations
    gov_approval = json.loads((ROOT / "tests/fixtures/contracts/valid/approval.json").read_text())
    gov_muts = (
        None,
        ("set", "ev", 0, "payload", "review_id", "../outside"),
        ("set", "ev", 0, "payload", "context_sha256", "not-a-digest"),
        ("set", "ev", 0, "payload", "revision", True),
        ("set", "ev", 0, "payload", "revision", 1.0),
        ("set", "ev", 0, "payload", "revision", 0),
        ("pop", "ev", 0, "payload", "review_stage"),
        ("set", "ev", 0, "payload", "review_stage", "implementation"),
        (("set", "rv", "task_id", "TASK-0002"), ("save", "rv", "rp")),
        (("set", "rv", "review_id", "REV-0002"), ("save", "rv", "rp")),
        (("set", "rv", "revision", 2), ("save", "rv", "rp")),
        (("set", "rv", "context_sha256", "0" * 64), ("save", "rv", "rp")),
        (("set", "ctx", "task_id", "TASK-0002"), ("save", "ctx", "cp")),
        (("set", "ctx", "content", {"changed": True}), ("save", "ctx", "cp")),
        ("write", "tk", "approvals.json", b"{}"),
        ("write", "tk", "approvals.json", b"[{}]"),
        ("unlink", "tk", "reviews/REV-0001-r0001.json"),
        ("unlink", "cp_dir", "ctx.json"),
    )
    for idx, mut in enumerate(gov_muts):
        task = tmp_path / f"gov-{idx}" / ".ai/tasks/TASK-0001"
        ctx, rev, rp, cp, ev0 = write_review_files(task)
        ev0.pop("actor", None)
        (task / "approvals.json").write_bytes(runtime._canonical([gov_approval]))
        events = [ev0]
        if mut is None:
            (task / "reviews/unrelated.json").write_bytes(b"unknown file must remain protected")
            snap = runtime._governance_snapshot(task.parents[2], "TASK-0001", events)
            prefix = ".ai/tasks/TASK-0001/"
            assert set(snap["immutable"]) == {
                prefix + "reviews/" + rp.name,
                prefix + "review-contexts/" + cp.name,
            }
            assert (
                prefix + "reviews/unrelated.json" not in snap["paths"]
                and len(snap["approvals"]) == 1
            )
            assert all(
                snap["immutable"][str(p.relative_to(task.parents[2])).replace("\\", "/")]
                == runtime._sha(p.read_bytes())
                for p in (rp, cp)
            )
            continue
        apply_ops(
            {
                "tk": task,
                "ev": events,
                "rv": rev,
                "ctx": ctx,
                "rp": rp,
                "cp": cp,
                "cp_dir": cp.parent,
            },
            ("unlink", "cp_dir", cp.name) if mut == ("unlink", "cp_dir", "ctx.json") else mut,
        )
        with pytest.raises((AiflowError, FileNotFoundError)):
            runtime._governance_snapshot(task.parents[2], "TASK-0001", events)

    # Bounded read identity checks
    for boundary in ("open", "read", "final", "grew"):
        with monkeypatch.context() as mp:
            p = tmp_path / f"br-{boundary}.bin"
            p.write_bytes(b"data")
            orig_id, count = runtime._identity, 0

            def identity(info, b=boundary):
                nonlocal count
                count += 1
                res = orig_id(info)
                if count == {"open": 1, "read": 3, "final": 5}.get(b):
                    res["inode"] += 1
                return res

            if boundary == "grew":
                orig_fstat = runtime.os.fstat

                def fstat(desc, pth=p, of=orig_fstat):
                    nonlocal count
                    info = of(desc)
                    count += 1
                    if count == 1:
                        with pth.open("ab") as s:
                            s.write(b"growth beyond initial size")
                    return info

                mp.setattr(runtime.os, "fstat", fstat)
            else:
                mp.setattr(runtime, "_identity", identity)
            with pytest.raises(AiflowError):
                runtime._read(p, limit=4)

    # Actual process wrapper retains failed observations
    with monkeypatch.context() as mp:
        mp.setattr(
            runtime,
            "run_node_process",
            lambda *_a, **_kw: NodeProcessResult(
                None,
                True,
                b"token=unit-secret\n",
                b"failed",
                False,
                False,
                "unknown",
                True,
                {"job_empty": False},
            ),
        )
        out = tmp_path / "failed-process"
        rec = runtime._process(
            (sys.executable, "-I", "-c", "never launched"),
            cwd=tmp_path,
            environment={},
            timeout=1,
            output=out,
        )
        assert (
            not runtime._successful(rec)
            and rec["cleanup"] == "unknown"
            and rec["timed_out"] is True
        )
        assert (
            rec["receipt"] == {"job_empty": False}
            and (out / "stdout.raw").read_bytes() == b"token=unit-secret\n"
        )
        assert (
            b"unit-secret" not in (out / "stdout.log").read_bytes()
            and runtime._json(out / "receipt.json") == rec
        )

    # Approval reuses trusted policy while still rechecking node evidence
    bundle = load_policy_bundle(tmp_path, policy_directory=node_policy_directory)
    for current, passed in ((False, False), (True, False), (False, True)):
        with monkeypatch.context() as mp:
            asub = tmp_path / f"ap-{current}-{passed}"
            ev_p = asub / ".ai/tasks/TASK-0001/evidence.json"
            ev_p.parent.mkdir(parents=True)
            ev = node_public_evidence()
            ev_p.write_text(json.dumps(ev), encoding="utf8")
            calls = []
            forbid_calls(mp, (approval, "load_policy_bundle"))
            mp.setattr(
                runtime,
                "recheck_node_evidence",
                lambda r, t, v, cl=calls, c=current, p=passed: (
                    cl.append((r, t, v))
                    or SimpleNamespace(current=c, passed=p, evidence_sha256="c" * 64)
                ),
            )
            assert approval._evidence(
                asub,
                "TASK-0001",
                task={},
                classification={},
                spec_sha256="d" * 64,
                policy=bundle,
                review_ids=set(),
                events=[],
                policy_checks=[],
            ) == (False, "c" * 64, ev)
            assert calls == [(asub, "TASK-0001", ev)]


@pytest.fixture(scope="module")
def _governance_advancement_seed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    import aiflow.node_execution as runtime

    seed = tmp_path_factory.mktemp("governance-advancement-seed")
    _init_git(seed)
    task = seed / ".ai/tasks/TASK-0001"
    task.mkdir(parents=True)
    (task / "approvals.json").write_bytes(b"[]")
    (seed / "protected.txt").write_bytes(b"protected input\n")
    run_git(seed, "add", ".")
    run_git(seed, "commit", "--quiet", "-m", "Synthetic baseline")
    return seed, runtime._sha((seed / "protected.txt").read_bytes())


def test_governance_advancement_append_and_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _governance_advancement_seed: tuple[Path, str]
) -> None:
    import aiflow.node_execution as runtime

    seed, protected_sha256 = _governance_advancement_seed

    def setup(sub: Path, mp: pytest.MonkeyPatch):
        shutil.copytree(seed, sub, dirs_exist_ok=True)
        before = {
            "identity": runtime._identity(sub.lstat()),
            "files": [{"path": "protected.txt", "sha256": protected_sha256}],
            "task": {"task_id": "TASK-0001"},
            "git": runtime._git_state(sub),
            "metadata": [],
            "git_audit": runtime._git_audit_inputs(sub),
            "events": [{"event_type": "verification_passed", "payload": {}}],
            "governance": {
                "paths": [".ai/tasks/TASK-0001/approvals.json"],
                "immutable": {"review": "a" * 64},
                "approvals": [{"bound": "original"}],
            },
        }
        after = deepcopy(before)
        mp.setattr(runtime, "_root_snapshot", lambda *_a, af=after: af)
        return sub, sub / ".ai/tasks/TASK-0001", before, after

    with monkeypatch.context() as mp:
        root, task, before, after = setup(tmp_path / "append", mp)
        (task / "approvals.json").write_bytes(b"[{},{}]")
        run_git(root, "add", ".ai/tasks/TASK-0001/approvals.json")
        run_git(root, "commit", "--quiet", "-m", "Synthetic governance append")
        after["git"], after["git_audit"] = runtime._git_state(root), runtime._git_audit_inputs(root)
        after["events"].extend([{"event_type": "code_approved"}, {"event_type": "review_recorded"}])
        after["governance"]["approvals"].append({"bound": "appended"})
        after["governance"]["immutable"]["new-review"] = "b" * 64
        runtime._check_root(root, "TASK-0001", before)
        assert (root / "protected.txt").read_bytes() == b"protected input\n"

    def _git_bad(r: Path, diverge: bool, commit: bool) -> None:
        if diverge:
            run_git(r, "checkout", "--orphan", "synthetic-divergent")
        (r / "protected.txt").write_bytes(b"changed input\n")
        run_git(r, "add", "protected.txt")
        if commit:
            run_git(r, "commit", "--quiet", "-m", "Synthetic forbidden advancement")

    for idx, mut in enumerate(
        (
            lambda _r, a: a["identity"].__setitem__("inode", a["identity"]["inode"] + 1),
            lambda _r, a: a["files"][0].__setitem__("sha256", "0" * 64),
            lambda _r, a: a["task"].__setitem__("subject_commit", "new-subject"),
            lambda _r, a: a["governance"]["immutable"].__setitem__("review", "0" * 64),
            lambda _r, a: a["governance"]["approvals"][0].__setitem__("bound", "rewritten"),
            lambda _r, a: a["events"][0].__setitem__("payload", {"rewritten": True}),
            lambda _r, a: a["events"].append({"event_type": "task_started"}),
            lambda r, a: _git_bad(r, False, True) or a.__setitem__("git", runtime._git_state(r)),
            lambda r, a: _git_bad(r, False, False) or a.__setitem__("git", runtime._git_state(r)),
            lambda r, a: _git_bad(r, True, True) or a.__setitem__("git", runtime._git_state(r)),
        )
    ):
        with monkeypatch.context() as mp:
            root, _t, before, after = setup(tmp_path / f"rej-{idx}", mp)
            mut(root, after)
            with pytest.raises(AiflowError):
                runtime._check_root(root, "TASK-0001", before)


@pytest.mark.parametrize(
    "fault",
    [
        "npm_unknown",
        "npm_version",
        "runtime_drift",
        "json_limit",
        "selector_limit",
        "publish_write",
    ],
)
def test_preparation_late_failure_never_publishes_a_usable_selection(
    negative_material_originals, monkeypatch, fault
) -> None:
    runtime, old_payload, _prepared, _manifests = negative_material_originals
    payload = old_payload.with_name("late-preparation")
    old_payload.rename(payload)
    root = payload.parents[5]
    monkeypatch.setattr(
        runtime,
        "_binding",
        lambda *_a: ({"subject_commit": "b" * 40, "profile": runtime.PROFILE}, None),
    )
    calls: list[str] = []

    def process(argv, *, cwd, environment, timeout, output):
        calls.append(output.name)
        data = (
            "v" + runtime.VERSIONS["node"] if output.name == "node" else runtime.VERSIONS["npm"]
        ).encode() + b"\n"
        if fault == "npm_version" and output.name == "npm":
            data = b"0.0.0\n"
        receipt = _negative_process_original(runtime, output, argv, cwd, environment, data)
        if fault == "npm_unknown" and output.name == "npm":
            receipt.update(returncode=None, cleanup="unknown", execution_error=True)
            (output / "receipt.json").write_bytes(runtime._canonical(receipt))
        if fault == "runtime_drift" and output.name == "npm":
            exe = payload / "node/node.exe"
            exe.write_bytes(exe.read_bytes() + b"changed after preflight")
        return receipt

    monkeypatch.setattr(runtime, "_process", process)
    if fault in {"json_limit", "selector_limit"}:
        monkeypatch.setattr(
            runtime, "MAX_JSON_BYTES" if fault == "json_limit" else "MAX_PREPARED_BYTES", 1
        )
    elif fault == "publish_write":
        write = runtime._write_new
        monkeypatch.setattr(
            runtime,
            "_write_new",
            lambda p, d: (
                (_ for _ in ()).throw(OSError("controlled publication failure"))
                if p.name == "prepared.json"
                else write(p, d)
            ),
        )
    with pytest.raises((AiflowError, OSError)):
        runtime.prepare_node_materials(root, "TASK-0001", payload_root=payload)
    assert calls == ["node", "npm"]
    preflight = payload.parent.parent / "node-preflight-late-preparation"
    assert all((preflight / name / "receipt.json").is_file() for name in calls)
    assert not list((payload.parent.parent / "node-prepared").glob("*/prepared.json"))
    assert (payload / "node/node.exe").is_file()
    if fault == "publish_write":
        assert list((payload.parent.parent / "node-prepared").glob("*/source.json"))


_NEGATIVE_TRANSACTION_GIT_SEEDS: dict[tuple[int, bool], tuple[Path, str, str, dict[str, Any]]] = {}


def _get_negative_transaction_git_seed(
    revision: int, native_sources: bool
) -> tuple[Path, str, str, dict[str, Any]]:
    key = (revision, native_sources)
    if key in _NEGATIVE_TRANSACTION_GIT_SEEDS:
        return _NEGATIVE_TRANSACTION_GIT_SEEDS[key]
    import aiflow.node_execution as runtime

    seed_dir = tempfile.TemporaryDirectory(
        prefix=f"aiflow-neg-tx-seed-r{revision}-", ignore_cleanup_errors=True
    )
    atexit.register(seed_dir.cleanup)
    root = Path(seed_dir.name)
    policy_dir = root / ".ai/policy"
    policy_dir.mkdir(parents=True)
    if revision == 2:
        for name, doc in node_policy_documents().items():
            (policy_dir / name).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    else:
        for name, data in _build_node_policy_seed_bytes():
            (policy_dir / name).write_bytes(data)
    task_dir = root / ".ai/tasks/TASK-0001"
    task_dir.mkdir(parents=True)
    (task_dir / "approvals.json").write_bytes(b"[]")
    (task_dir / "spec.md").write_text(
        "# Controlled negative transaction specification\n", encoding="utf-8"
    )
    (root / ".ai/repository-id").write_text(
        "11111111-2222-3333-4444-555555555555", encoding="utf-8"
    )
    (root / ".gitignore").write_bytes(b"/.ai/tasks/*/logs/\n")
    (root / "src/local").mkdir(parents=True)
    source_file = root / "src/local/example.ts"
    source_file.write_bytes(b"export const value = 0;\n")
    (root / "tsconfig.json").write_bytes(
        runtime._canonical(
            {
                "compilerOptions": {
                    "outDir": "dist",
                    "rootDir": "src/local",
                    "sourceMap": True,
                    "declaration": True,
                    "declarationMap": True,
                }
            }
        )
    )
    if native_sources:
        for name, data in _NATIVE_OWNERSHIP_UNIT_BYTES.items():
            p = root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
    _init_git(root)
    run_git(root, "checkout", "-b", "codex/synthetic-transaction")
    run_git(root, "add", ".")
    run_git(root, "commit", "--quiet", "-m", "Synthetic transaction baseline")
    base = run_git(root, "rev-parse", "HEAD")
    source_file.write_bytes(b"export const value = 1;\n")
    run_git(root, "add", "src/local/example.ts")
    run_git(root, "commit", "--quiet", "-m", "Synthetic transaction subject")
    subject = run_git(root, "rev-parse", "HEAD")
    _NEGATIVE_TRANSACTION_GIT_SEEDS[key] = (root, base, subject, _transaction_source(root, subject))
    return _NEGATIVE_TRANSACTION_GIT_SEEDS[key]


@pytest.fixture
def negative_node_transaction(
    negative_material_originals, node_policy_directory, monkeypatch, request
):
    import aiflow.node_execution as runtime
    import aiflow.storage as storage
    import aiflow.task_service as task_service
    from aiflow.decision_units import classification_input_digest, parse_decision_units
    from aiflow.evidence import EvidenceFacts
    from aiflow.specification import specification_digest

    _runtime, payload, _prepared, manifests = negative_material_originals
    root = payload.parents[5]
    revision, native_sources = getattr(request, "param", (1, False))
    seed_root, base, subject, seed_source = _get_negative_transaction_git_seed(
        revision, native_sources
    )
    shutil.copytree(seed_root, root, dirs_exist_ok=True)
    task_dir = root / ".ai/tasks/TASK-0001"
    bundle = load_policy_bundle(root)
    spec_sha256 = specification_digest((task_dir / "spec.md").read_text(encoding="utf-8"))
    if native_sources:
        monkeypatch.setattr(
            runtime,
            "NATIVE_OWNERSHIP_INPUTS",
            {name: runtime._sha(data) for name, data in _NATIVE_OWNERSHIP_UNIT_BYTES.items()},
        )
    manifests["source.json"] = deepcopy(seed_source)
    manifests["host-tools.json"] = {
        "python": {"path": sys.executable},
        "git": {"path": shutil.which("git") or manifests["host-tools.json"]["git"]["path"]},
    }
    binding = {
        "task_id": "TASK-0001",
        "repository_id": "11111111-2222-3333-4444-555555555555",
        "branch": "codex/synthetic-transaction",
        "base_commit": base,
        "subject_commit": subject,
        "subject_tree": seed_source["subject_tree"],
        "spec_sha256": spec_sha256,
        "policy_sha256": bundle.sha256,
        "classification_input_sha256": "a" * 64,
        "profile": runtime.PROFILE if revision == 1 else runtime.PROFILE_V2,
    }
    monkeypatch.setattr(runtime, "_source", lambda *_a, **_kw: manifests["source.json"])
    monkeypatch.setattr(runtime, "_engine", lambda **_kw: manifests["engine.json"])
    monkeypatch.setattr(runtime, "_host_tools", lambda **_kw: manifests["host-tools.json"])
    unit = json.loads((ROOT / "tests/fixtures/contracts/valid/decision-unit.json").read_text())
    record = SimpleNamespace(
        task={
            **binding,
            "decision_units": [unit],
            "goal": "Controlled failure transaction",
            "allowed_scope": ["src/local/example.ts"],
            "forbidden_actions": [],
            "frozen_spec_sha256": spec_sha256,
            "current_state": "VERIFYING",
        },
        events=[],
    )
    binding["classification_input_sha256"] = classification_input_digest(
        record.task, parse_decision_units(record.task)
    )
    monkeypatch.setattr(task_service, "read_task_record_strict", lambda *_a: record)
    settings: dict[str, Any] = {
        "level": "V0",
        "fault": "last_nonzero",
        "material_checks": 0,
        "calls": [],
    }
    orig_read_task_json = storage.read_task_json
    monkeypatch.setattr(
        storage,
        "read_task_json",
        lambda r, t, n, **kw: (
            {
                "effective_verification_level": settings["level"],
                "classifications": [{"verification_level": settings["level"]}],
                "subject_commit": subject,
                "policy_sha256": bundle.sha256,
                "classification_input_sha256": binding["classification_input_sha256"],
            }
            if n == "classification.json"
            else orig_read_task_json(r, t, n, **kw)
        ),
    )

    def material_check(*_a):
        settings["material_checks"] += 1
        if settings["fault"] == "late_materials" and settings["material_checks"] == 2:
            raise runtime._error("Controlled final material drift", "UNIT_MATERIALS_DRIFT")

    monkeypatch.setattr(runtime, "_check_materials", material_check)
    encoded = {n: runtime._canonical(manifests[n]) for n in runtime.MANIFEST_NAMES}
    prepared = {
        "schema_version": "1.0",
        "kind": "aiflow-node-prepared-3.1" if revision == 1 else "aiflow-node-prepared-3.2",
        "binding": binding,
        "payload": {"path": str(payload), "identity": runtime._identity(payload.lstat())},
        "manifests": [
            {"name": n, "size": len(d), "sha256": runtime._sha(d)} for n, d in encoded.items()
        ],
        "versions": runtime.VERSIONS,
        "semantic_contract_sha256": runtime._semantic_digest(binding),
    }
    prepared_data = runtime._canonical(prepared)
    selector = runtime._sha(prepared_data)
    selected = task_dir / "logs/node-prepared" / selector
    selected.mkdir(parents=True)
    for n, d in {**encoded, "prepared.json": prepared_data}.items():
        (selected / n).write_bytes(d)

    def process(argv, *, cwd, environment, timeout, output):
        name = output.name
        settings["calls"].append(name)
        if name.startswith("setup-"):
            completed = subprocess.run(
                argv, cwd=cwd, env=environment, capture_output=True, timeout=30
            )
            assert completed.returncode == 0, completed.stderr.decode(errors="replace")
        if name == "EXEC-004":
            for rel in runtime._dist_paths(cwd, manifests["source.json"]):
                p = cwd / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"synthetic build bytes for a failing transaction\n")
        receipt = _negative_process_original(
            runtime, output, argv, cwd, environment, b"negative transaction process seam\n"
        )
        receipt["timeout_seconds"] = timeout
        fault = settings["fault"]
        if fault == "clone_unknown" and name == "setup-clone":
            receipt.update(returncode=None, cleanup="unknown", execution_error=True)
        elif fault == "checkout_nonzero" and name == "setup-checkout":
            receipt["returncode"] = 17
        elif fault.startswith("collision_") and name == "setup-checkout":
            (cwd / fault.removeprefix("collision_")).mkdir()
        elif fault == "checkout_source" and name == "setup-checkout":
            (cwd / "src/local/example.ts").write_bytes(b"changed before source binding\n")
        elif fault == "json_limit_final" and name == "EXEC-008":
            monkeypatch.setattr(runtime, "MAX_JSON_BYTES", 1)
        if fault == "last_nonzero" and name == "EXEC-008":
            receipt["returncode"] = 17
        elif (fault == "unknown" and name == "EXEC-004") or (
            fault == "helper_unknown" and name == "EXEC-010"
        ):
            receipt.update(returncode=None, cleanup="unknown", execution_error=True)
        elif fault == "source_drift" and name == "EXEC-005":
            (cwd / "src/local/example.ts").write_bytes(b"changed protected checkout input\n")
        (output / "receipt.json").write_bytes(runtime._canonical(receipt))
        return receipt

    monkeypatch.setattr(runtime, "_process", process)

    def execute(fault="last_nonzero", level="V0"):
        settings.update(level=level, fault=fault, material_checks=0, calls=[])
        run_id = "n" if revision == 2 else "unit-negative-" + fault.replace("_", "-")
        run = task_dir / "logs" / run_id
        facts = EvidenceFacts(
            "TASK-0001",
            ("DU-001",),
            binding["repository_id"],
            binding["branch"],
            base,
            subject,
            binding["spec_sha256"],
            bundle.sha256,
            binding["classification_input_sha256"],
            level,
            "local",
            run_id,
            run,
            "2026-10-31T00:00:00Z",
            (
                "python",
                "-m",
                "aiflow",
                "verify",
                "TASK-0001",
                "--actor",
                "synthetic-agent",
                "--node-materials",
                selector,
            ),
        )
        evidence = runtime.execute_node_verification(
            root,
            "TASK-0001",
            material_sha256=selector,
            context=VerificationContext(root, "TASK-0001", base, subject, sys.executable, run_id),
            bundle=bundle,
            facts=facts,
        )
        assert evidence["conclusion"] == "failed"
        return evidence, run / "node"

    return runtime, root, settings, execute


@pytest.mark.parametrize(
    ("fault", "level", "prefix"),
    [
        ("last_nonzero", "V0", 8),
        ("unknown", "V0", 4),
        ("helper_unknown", "V1", 10),
        ("source_drift", "V0", 5),
        ("late_materials", "V0", 8),
        ("missing_coverage", "V1", 10),
    ],
)
def test_negative_transaction_preserves_prefix_and_never_runs_after_failure(
    negative_node_transaction, fault, level, prefix
) -> None:
    runtime, _root, settings, execute = negative_node_transaction
    evidence, node_dir = execute(fault, level)
    validate_node_evidence(evidence)
    with pytest.raises(AiflowError):
        validate_node_evidence(evidence, require_passed=True)
    expected_ids = [f"EXEC-{i:03d}" for i in range(1, prefix + 1)]
    assert settings["calls"] == ["setup-clone", "setup-checkout", *expected_ids]
    original = runtime._json(node_dir / "run.json")
    assert [r["execution_id"] for r in original["executions"]] == expected_ids
    assert (
        all((node_dir / "raw" / name / "receipt.json").is_file() for name in expected_ids)
        and evidence["node_binding"]["coverage"] is None
    )
    if level == "V1":
        assert evidence["checks"][-2]["status"] == evidence["checks"][-1]["status"] == "unverified"
    if fault in {"unknown", "helper_unknown"}:
        assert original["executions"][-1]["receipt"]["cleanup"] == "unknown"


@pytest.mark.parametrize(
    ("fault", "calls"),
    [
        ("clone_unknown", ["setup-clone"]),
        ("checkout_nonzero", ["setup-clone", "setup-checkout"]),
        ("collision_node_modules", ["setup-clone", "setup-checkout"]),
        ("collision_dist", ["setup-clone", "setup-checkout"]),
        ("collision_.runtime", ["setup-clone", "setup-checkout"]),
        ("checkout_source", ["setup-clone", "setup-checkout"]),
        (
            "json_limit_final",
            ["setup-clone", "setup-checkout", *[f"EXEC-{i:03d}" for i in range(1, 9)]],
        ),
    ],
)
def test_transaction_setup_and_publication_faults_keep_originals_without_continuation(
    negative_node_transaction, fault, calls
) -> None:
    _rt, root, settings, execute = negative_node_transaction
    with pytest.raises(AiflowError):
        execute(fault)
    run = root / ".ai/tasks/TASK-0001/logs" / ("unit-negative-" + fault.replace("_", "-")) / "node"
    assert settings["calls"] == calls and not (run / "run.json").exists()
    assert all((run / "raw" / name / "receipt.json").is_file() for name in calls)


@pytest.fixture
def readonly_negative_node_transaction(negative_node_transaction, monkeypatch):
    runtime, root, settings, execute = negative_node_transaction
    with _baseline_root_and_checkout_guard(runtime, monkeypatch, guard_when_empty=True) as (
        captured,
        checkout_captured,
        _,
    ):
        evidence, node_dir = execute("late_materials", "V0")
        assert (
            settings["level"] == "V0"
            and settings["fault"] == "late_materials"
            and len(captured) == 9
            and len(checkout_captured) == 9
        )
    assert settings["material_checks"] == 2 and settings["calls"] == [
        "setup-clone",
        "setup-checkout",
    ] + [f"EXEC-{i:03d}" for i in range(1, 9)]
    original = runtime._json(node_dir / "run.json")
    assert (
        len(original["executions"]) == 8
        and all(runtime._successful(r["receipt"]) for r in original["executions"])
        and evidence["conclusion"] == "failed"
    )
    settings["fault"] = "read_only_recheck"
    return runtime, root, settings, evidence, node_dir


def test_failed_transaction_cannot_be_consumed_after_readonly_original_recheck(
    readonly_negative_node_transaction, monkeypatch
) -> None:
    runtime, root, settings, base_evidence, node_dir = readonly_negative_node_transaction
    raw8 = node_dir / "raw/EXEC-008/stdout.raw"
    dist_js = node_dir / "checkout/dist/example.js"
    orig_raw8, orig_dist_js = raw8.read_bytes(), dist_js.read_bytes()
    run_path = node_dir / "run.json"
    orig_run, orig_npmrc = run_path.read_bytes(), (node_dir / "user.npmrc").read_bytes()
    orig_rec1 = (node_dir / "raw/EXEC-001/receipt.json").read_bytes()

    for fault in ("derived_results", "run_hash"):
        ev = deepcopy(base_evidence)
        if fault == "run_hash":
            ev["node_binding"]["run"]["sha256"] = "0" * 64
            ev["node_binding_sha256"] = runtime._sha(runtime._canonical(ev["node_binding"]))
        witnessed, orig_checks = [], runtime._checks
        with monkeypatch.context() as mp:
            mp.setattr(runtime, "_checks", lambda *a: witnessed.append(True) or orig_checks(*a))
            before_calls, data = tuple(settings["calls"]), run_path.read_bytes()
            res = runtime.recheck_node_evidence(root, "TASK-0001", ev)
            assert not res.current and not res.passed and res.reason_codes
            assert tuple(settings["calls"]) == before_calls and run_path.read_bytes() == data
            assert bool(witnessed) is (fault == "derived_results")

    def _dep_bytes(doc: dict) -> Path:
        deps = Path(doc["inputs"]["dependencies"]["root"])
        extra = deps / "vitest/unbound.js"
        extra.write_bytes(b"new bytes outside prepared inventory")
        doc["inputs"]["dependencies"] = runtime._inventory(deps)
        return extra

    def _build_dist_fault(doc: dict) -> None:
        init = doc["outputs"].setdefault("build_dist", deepcopy(doc["outputs"]["dist"]))
        assert set(doc["outputs"]) == {"build_dist", "dist", "fixtures"}
        next(i for i in init["entries"] if i["kind"] == "file")["sha256"] = "0" * 64

    faults = (
        ("decision_units", False, 0, ("set", "ev", "decision_unit_ids", ["DU-002"])),
        ("spec_binding", False, 0, ("set", "ev", "spec_sha256", "0" * 64)),
        (
            "prepared_size",
            False,
            0,
            ("set", "b", "prepared", "size", lambda e: e["b"]["prepared"]["size"] + 1),
        ),
        (
            "prepared_selector",
            False,
            0,
            lambda e: (
                e["b"]["prepared"].update(
                    sha256="0" * 64, ref=f"logs/node-prepared/{'0' * 64}/prepared.json"
                )
                or e["ev"]["reproduce_command"].__setitem__(-1, "0" * 64)
            ),
        ),
        ("run_size", False, 0, ("set", "b", "run", "size", lambda e: e["b"]["run"]["size"] + 1)),
        ("run_extra", True, 0, ("set", "d", "unbound", True)),
        ("run_version", True, 0, ("set", "d", "schema_version", "3.0")),
        ("run_kind", True, 0, ("set", "d", "kind", "unbound")),
        ("run_prepared", True, 0, ("set", "d", "prepared_sha256", "0" * 64)),
        ("run_binding", True, 0, ("set", "d", "binding", "subject_tree", "0" * 40)),
        ("run_noncanonical", True, 0, None),
        (
            "environment",
            True,
            0,
            (
                ("set", "d", "environment", "PATH", "unbound path"),
                (
                    "set",
                    "b",
                    "environment_sha256",
                    lambda e: runtime._sha(runtime._canonical(e["d"]["environment"])),
                ),
            ),
        ),
        ("npm_config", True, 0, ("write", "nd", "user.npmrc", b"script-shell=unbound\n")),
        ("input_roles", True, 0, ("set", "d", "inputs", "unbound", {})),
        ("input_source", True, 0, ("set", "d", "inputs", "source", "files", 0, "sha256", "0" * 64)),
        ("input_runtime", True, 0, ("set", "d", "inputs", "runtime", "root", str(root))),
        ("dependency_role", True, 0, ("set", "d", "inputs", "dependencies", "root", str(root))),
        (
            "dependency_inventory",
            True,
            0,
            ("set", "d", "inputs", "dependencies", "entries", -1, "sha256", "0" * 64),
        ),
        ("material_digest", True, 0, ("set", "b", "materials_sha256", "0" * 64)),
        ("semantic_digest", True, 0, ("set", "b", "semantic_contract_sha256", "0" * 64)),
        ("root_roles", True, 0, ("set", "d", "roots", "unbound", {})),
        (
            "checkout_binding",
            True,
            0,
            ("set", "d", "roots", "checkout", "files", 0, "sha256", "0" * 64),
        ),
        ("execution_type", True, 2, ("set", "d", "executions", {})),
        (
            "execution_extra",
            True,
            2,
            lambda e: e["d"]["executions"].append(deepcopy(e["d"]["executions"][-1])),
        ),
        ("execution_order", True, 2, ("set", "d", "executions", 0, "execution_id", "EXEC-002")),
        (
            "execution_deadline",
            True,
            3,
            (
                ("set", "d", "executions", 0, "receipt", "timeout_seconds", 31),
                (
                    "write",
                    "nd",
                    "raw/EXEC-001/receipt.json",
                    lambda e: runtime._canonical(e["d"]["executions"][0]["receipt"]),
                ),
            ),
        ),
        ("execution_missing", True, 9, lambda e: e["d"]["executions"].pop()),
        ("output_roles", True, 10, ("pop", "d", "outputs", "fixtures")),
        (
            "dist_binding",
            True,
            10,
            ("set", "d", "outputs", "dist", "entries", 0, "sha256", "0" * 64),
        ),
        ("build_dist_content", True, 10, lambda e: _build_dist_fault(e["d"])),
        ("raw_stream", False, 10, lambda _e: raw8.write_bytes(b"tampered original stream")),
        (
            "dist_output",
            False,
            10,
            lambda _e: dist_js.write_bytes(b"tampered declared build output"),
        ),
        ("dependency_bytes", True, 0, lambda e: _dep_bytes(e["d"])),
    )
    for fault, touched_doc, expected_receipts, mutate in faults:
        ev = deepcopy(base_evidence)
        binding, document = ev["node_binding"], json.loads(orig_run)
        res_mut = apply_ops({"ev": ev, "b": binding, "d": document, "nd": node_dir}, mutate)
        extra_dep_file = res_mut if fault == "dependency_bytes" else None
        if touched_doc:
            raw = runtime._canonical(document) + (b"\n" if fault == "run_noncanonical" else b"")
            run_path.write_bytes(raw)
            binding["run"].update(size=len(raw), sha256=runtime._sha(raw))
        ev["node_binding_sha256"] = runtime._sha(runtime._canonical(binding))
        witnessed, validated_receipts = [], []
        validate_receipt, orig_checks = runtime._validate_receipt, runtime._checks
        with monkeypatch.context() as mp:
            mp.setattr(
                runtime,
                "_validate_receipt",
                lambda d, *a, vr=validated_receipts, fn=validate_receipt, **kw: (
                    vr.append(d.name) or fn(d, *a, **kw)
                ),
            )
            mp.setattr(
                runtime, "_checks", lambda *a, w=witnessed, fn=orig_checks: w.append(True) or fn(*a)
            )
            rejected_errors = observe_errors(mp, runtime) if fault == "build_dist_content" else []
            calls, orig_bytes = tuple(settings["calls"]), run_path.read_bytes()
            res = runtime.recheck_node_evidence(root, "TASK-0001", ev)
            assert (
                not res.current
                and not res.passed
                and res.reason_codes
                and run_path.read_bytes() == orig_bytes
            )
            if fault == "build_dist_content":
                expected_err = (
                    ("NODE_OUTPUT_INVALID", "Initial and final Node output content differs")
                    if "dist_rebuild" in runtime.SEMANTIC_CONTRACT
                    else ("NODE_MATERIALS_INVALID", "Node run output inventory is incomplete")
                )
                assert rejected_errors == [expected_err]
            assert not witnessed
            assert (
                len(validated_receipts) == expected_receipts
                and tuple(settings["calls"]) == calls
                and run_path.is_file()
            )
        if fault == "raw_stream":
            raw8.write_bytes(orig_raw8)
        elif fault == "dist_output":
            dist_js.write_bytes(orig_dist_js)
        elif fault == "npm_config":
            (node_dir / "user.npmrc").write_bytes(orig_npmrc)
        elif fault == "execution_deadline":
            (node_dir / "raw/EXEC-001/receipt.json").write_bytes(orig_rec1)
        elif extra_dep_file is not None:
            extra_dep_file.unlink()
        if touched_doc:
            run_path.write_bytes(orig_run)


@pytest.fixture(scope="module")
def _source_contract_git_seeds(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path, dict[str, Any]]:
    import aiflow.node_execution as runtime

    empty_repo = tmp_path_factory.mktemp("source-contract-empty-git")
    _init_git(empty_repo)
    baseline_repo = tmp_path_factory.mktemp("source-contract-baseline-git")
    shutil.copytree(empty_repo, baseline_repo, dirs_exist_ok=True)
    package = {
        "scripts": {
            n: "controlled unit fixture"
            for n in ("build", "check", "typecheck", "docs:check", "clean")
        }
    }
    package["scripts"]["test"] = runtime.SEMANTIC_CONTRACT["test_script"]
    for name, data in {
        "package.json": runtime._canonical(package),
        "package-lock.json": runtime._canonical({"lockfileVersion": 3}),
        "tsconfig.json": b"{}",
        "tsconfig.tests.json": b"{}",
        "vitest.config.ts": b"export default {};\n",
        "agent-commands.json": b"{}",
    }.items():
        (baseline_repo / name).write_bytes(data)
    run_git(baseline_repo, "add", ".")
    run_git(baseline_repo, "commit", "--quiet", "-m", "Controlled invalid source contract")
    return (
        empty_repo,
        baseline_repo,
        _transaction_source(baseline_repo, run_git(baseline_repo, "rev-parse", "HEAD")),
    )


def test_source_contract_rejects_real_git_execution_input_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _source_contract_git_seeds: tuple[Path, Path, dict[str, Any]],
) -> None:
    import aiflow.node_execution as runtime

    empty_repo, baseline_repo, baseline_source = _source_contract_git_seeds
    for idx, mut in enumerate(
        (
            lambda mp, sub: run_git(sub, "config", "core.hooksPath", "unit-undeclared"),
            lambda mp, sub: run_git(sub, "config", "include.path", "unit-undeclared"),
            lambda mp, sub: run_git(sub, "config", "diff.external", "unit-undeclared"),
            lambda mp, sub: mp.setenv("NODE_OPTIONS", "--require=unreviewed"),
        )
    ):
        with monkeypatch.context() as mp:
            mp.delenv("NODE_OPTIONS", raising=False)
            sub = tmp_path / f"gitcfg-{idx}"
            shutil.copytree(baseline_repo, sub, dirs_exist_ok=True)
            mut(mp, sub)
            forbid_calls(mp, (runtime, "_process"))
            with pytest.raises(AiflowError):
                runtime._source_contract(sub, deepcopy(baseline_source))
            assert not (sub / ".ai/tasks/TASK-0001/logs").exists()

    for idx, mut in enumerate(
        (
            lambda f, p, lk: f.__setitem__(".gitattributes", b"* filter=unit-undeclared\n"),
            lambda f, p, lk: f.__setitem__(".gitattributes", b"* working-tree-encoding=UTF-8\n"),
            lambda f, p, lk: f.__setitem__(".gitattributes", b"* ident\n"),
            lambda f, p, lk: f.pop("agent-commands.json"),
            lambda f, p, lk: f.__setitem__("scripts/.npmrc", b"script-shell=unreviewed\n"),
            lambda f, p, lk: p["scripts"].pop("clean"),
            lambda f, p, lk: p["scripts"].__setitem__("build", True),
            lambda f, p, lk: p["scripts"].__setitem__("test", "vitest run --cache"),
            lambda f, p, lk: p.__setitem__("config", {"script-shell": "unreviewed"}),
            lambda f, p, lk: p.__setitem__("config", []),
            lambda f, p, lk: p.__setitem__("config", None),
            lambda f, p, lk: p.__setitem__("config", True),
            lambda f, p, lk: lk.__setitem__("lockfileVersion", True),
            lambda f, p, lk: lk.__setitem__("lockfileVersion", 3.0),
            lambda f, p, lk: lk.__setitem__("lockfileVersion", 2),
            lambda f, p, lk: [],
            lambda f, p, lk: None,
            lambda f, p, lk: True,
        )
    ):
        with monkeypatch.context() as mp:
            mp.delenv("NODE_OPTIONS", raising=False)
            sub = tmp_path / f"sc-{idx}"
            shutil.copytree(empty_repo, sub, dirs_exist_ok=True)
            pkg: Any = {
                "scripts": {
                    n: "controlled unit fixture"
                    for n in ("build", "check", "typecheck", "docs:check", "clean")
                }
            }
            pkg["scripts"]["test"] = runtime.SEMANTIC_CONTRACT["test_script"]
            lock: Any = {"lockfileVersion": 3}
            files = {
                "tsconfig.json": b"{}",
                "tsconfig.tests.json": b"{}",
                "vitest.config.ts": b"export default {};\n",
                "agent-commands.json": b"{}",
            }
            ret = mut(files, pkg, lock)
            if idx >= 15:
                pkg = ret if idx < 18 else pkg
            files["package.json"], files["package-lock.json"] = (
                runtime._canonical(pkg),
                runtime._canonical(lock),
            )
            write_tree(sub, files)
            run_git(sub, "add", ".")
            run_git(sub, "commit", "--quiet", "-m", "Controlled invalid source contract")
            source_d = _transaction_source(sub, run_git(sub, "rev-parse", "HEAD"))
            forbid_calls(mp, (runtime, "_process"))
            with pytest.raises(AiflowError):
                runtime._source_contract(sub, source_d)
            assert not (sub / ".ai/tasks/TASK-0001/logs").exists()
    for root_lk in ([], None, True):
        with monkeypatch.context() as mp:
            mp.delenv("NODE_OPTIONS", raising=False)
            sub = tmp_path / f"lk-{type(root_lk).__name__}"
            shutil.copytree(empty_repo, sub, dirs_exist_ok=True)
            pkg = {
                "scripts": {
                    **{
                        n: "controlled unit fixture"
                        for n in ("build", "check", "typecheck", "docs:check", "clean")
                    },
                    "test": runtime.SEMANTIC_CONTRACT["test_script"],
                }
            }
            write_tree(
                sub,
                {
                    "package.json": runtime._canonical(pkg),
                    "package-lock.json": runtime._canonical(root_lk),
                    "tsconfig.json": b"{}",
                    "tsconfig.tests.json": b"{}",
                    "vitest.config.ts": b"export default {};\n",
                    "agent-commands.json": b"{}",
                },
            )
            run_git(sub, "add", ".")
            run_git(sub, "commit", "--quiet", "-m", "Controlled invalid lock root")
            source_d = _transaction_source(sub, run_git(sub, "rev-parse", "HEAD"))
            forbid_calls(mp, (runtime, "_process"))
            with pytest.raises(AiflowError):
                runtime._source_contract(sub, source_d)


def _make_native_ownership_case(root_base: Path, mp: pytest.MonkeyPatch):
    import aiflow.node_execution as runtime

    root, temporary = root_base / "checkout", root_base / "tmp"
    root.mkdir(parents=True)
    temporary.mkdir()
    rows, pins = [], {}
    for name, data in _NATIVE_OWNERSHIP_UNIT_BYTES.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        pins[name] = hashlib.sha256(data).hexdigest()
        rows.append(
            {
                "path": name,
                "size": len(data),
                "sha256": pins[name],
                "blob": hashlib.sha1(
                    b"blob " + str(len(data)).encode("ascii") + b"\0" + data
                ).hexdigest(),
            }
        )
    mp.setattr(runtime, "NATIVE_OWNERSHIP_INPUTS", pins)
    attempts = forbid_calls(
        mp,
        (runtime, "_process"),
        (runtime, "_write_new"),
        message="Native output must be read only",
    )
    return SimpleNamespace(
        runtime=runtime,
        root=root,
        temporary=temporary,
        source={"files": rows},
        pins=pins,
        cs_sha=pins["scripts/windows-owned-launcher.cs"],
        attempts=attempts,
    )


def native_ownership_cache(case, executable=b"synthetic executable bytes; never executed\n"):
    directory = case.root / ".runtime/native-ownership"
    directory.mkdir(parents=True)
    binary = directory / f"own-{case.cs_sha}.exe"
    binary.write_bytes(executable)
    sidecar = binary.with_name(binary.name + ".json")
    sidecar.write_bytes(
        b'{"sourceHash":"'
        + case.cs_sha.encode("ascii")
        + b'","executableHash":"'
        + hashlib.sha256(executable).hexdigest().encode("ascii")
        + b'"}\n'
    )
    return directory, binary, sidecar


def test_native_ownership_roles_cache_sidecar_and_output_exemptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aiflow.node_execution as rt

    assert rt.NATIVE_OWNERSHIP_DIRECTORY == ".runtime/native-ownership"
    assert rt.NATIVE_OWNERSHIP_INPUTS == {
        "scripts/windows-owned-launcher.cs": (
            "7972a55b7a45bd00e557eae709d228c69f04f460c8057614ea820bf18da4b8f3"
        ),
        "src/local/ownership/windows-native.ts": (
            "438e19b624334a59e8346f767b5a16eaffa01b811b3b9a4238a94e038f394007"
        ),
    }

    with monkeypatch.context() as mp:
        case = _make_native_ownership_case(tmp_path / "absent", mp)
        for row in case.source["files"]:
            (case.root / row["path"]).unlink()
        case.source["files"] = []
        assert case.runtime._native_ownership_applicable(case.root, case.source) is False
        assert case.runtime._native_ownership_inventory(case.root, case.source) is None
        assert set(case.runtime._fixtures(case.root, case.temporary, case.source, revision=2)) == {
            "temporary"
        }
        native_ownership_cache(case)
        for fn in (
            lambda: case.runtime._native_ownership_inventory(case.root, case.source),
            lambda: case.runtime._fixtures(case.root, case.temporary, case.source, revision=2),
        ):
            with pytest.raises(AiflowError):
                fn()
        assert not case.attempts

    for idx, mut in enumerate(
        (
            (("unlink", "ts_p"), ("set", "c", "source", "files", lambda e: [e["cs"]])),
            (("unlink", "p"), ("set", "c", "source", "files", lambda e: [e["ts"]])),
            (("unlink", "ts_p"), ("set", "c", "source", "files", [])),
            (("unlink", "p"), ("set", "c", "source", "files", [])),
            ("set", "cs", "sha256", "0" * 64),
            ("write", "p", b"changed source bytes"),
            ("set", "cs", "size", lambda e: e["cs"]["size"] + 1),
            ("unlink", "p"),
            lambda e: os.link(e["p"], e["c"].root.parent / "source-alias"),
            lambda e: e["p"].unlink() or e["p"].mkdir(),
            ("set", "cs", "path", lambda e: e["cs"]["path"].upper()),
        )
    ):
        with monkeypatch.context() as mp:
            case = _make_native_ownership_case(tmp_path / f"src-{idx}", mp)
            cs, ts = case.source["files"]
            apply_ops(
                {
                    "c": case,
                    "cs": cs,
                    "ts": ts,
                    "p": case.root / cs["path"],
                    "ts_p": case.root / ts["path"],
                },
                mut,
            )
            with pytest.raises(AiflowError):
                case.runtime._native_ownership_applicable(case.root, case.source)
            assert not case.attempts and not (case.root / ".runtime").exists()

    with monkeypatch.context() as mp:
        case = _make_native_ownership_case(tmp_path / "complete", mp)
        assert case.runtime._native_ownership_applicable(case.root, case.source) is True
        with pytest.raises(AiflowError):
            case.runtime._native_ownership_inventory(case.root, case.source)
        d, b, s = native_ownership_cache(case)
        inv = case.runtime._native_ownership_inventory(case.root, case.source)
        assert inv == case.runtime._inventory(d) and {r["path"] for r in inv["entries"]} == {
            b.name,
            s.name,
        }
        assert inv["total_bytes"] == b.stat().st_size + s.stat().st_size and not case.attempts

    for idx, mut in enumerate(
        (
            lambda c, raw, doc: raw.replace(
                b"{", b'{"sourceHash":"' + c.cs_sha.encode() + b'",', 1
            ),
            lambda c, raw, doc: raw.replace(b"{", b'{"executableHash":"' + b"0" * 64 + b'",', 1),
            lambda c, raw, doc: doc.pop("sourceHash") and None,
            lambda c, raw, doc: doc.pop("executableHash") and None,
            lambda c, raw, doc: doc.__setitem__("authority", True),
            lambda c, raw, doc: doc.__setitem__("sourceHash", 1),
            lambda c, raw, doc: doc.__setitem__("executableHash", 1),
            lambda c, raw, doc: raw.replace(b'"' + c.cs_sha.encode() + b'"', b"NaN"),
            lambda c, raw, doc: doc.__setitem__("sourceHash", "0" * 64),
            lambda c, raw, doc: doc.__setitem__("executableHash", "0" * 64),
            lambda c, raw, doc: doc.__setitem__("sourceHash", doc["sourceHash"].upper()),
            lambda c, raw, doc: b"\xff" + raw,
            lambda c, raw, doc: b"\xef\xbb\xbf" + raw,
            lambda c, raw, doc: raw.replace(b"\n", b"\r\n"),
            lambda c, raw, doc: raw[:-1],
            lambda c, raw, doc: raw + b"\n",
            lambda c, raw, doc: dict(reversed(list(doc.items()))),
            lambda c, raw, doc: json.dumps(doc, indent=2).encode() + b"\n",
            lambda c, raw, doc: [doc],
        )
    ):
        with monkeypatch.context() as mp:
            case = _make_native_ownership_case(tmp_path / f"sc-{idx}", mp)
            _d, _b, sidecar = native_ownership_cache(case)
            raw = sidecar.read_bytes()
            doc = json.loads(raw)
            res = mut(case, raw, doc)
            if isinstance(res, bytes):
                raw = res
            else:
                raw = (
                    json.dumps(res if res is not None else doc, separators=(",", ":")).encode()
                    + b"\n"
                )
            sidecar.write_bytes(raw)
            with pytest.raises(AiflowError):
                case.runtime._native_ownership_inventory(case.root, case.source)
            assert sidecar.read_bytes() == raw and not case.attempts

    for idx, mut in enumerate(
        (
            lambda c, d, b, s: b.unlink(),
            lambda c, d, b, s: s.unlink(),
            lambda c, d, b, s: (d / "build-temporary.exe").write_bytes(b"temporary"),
            lambda c, d, b, s: (d / "neighbor").mkdir(),
            lambda c, d, b, s: b.rename(d / f"own-{'0' * 64}.exe"),
            lambda c, d, b, s: os.link(b, c.root.parent / "binary-alias"),
            lambda c, d, b, s: (
                b.rename(d / "hop") and None or (d / "hop").rename(d / b.name.upper())
            ),
            lambda c, d, b, s: (
                s.rename(d / "hop") and None or (d / "hop").rename(d / s.name.upper())
            ),
        )
    ):
        with monkeypatch.context() as mp:
            case = _make_native_ownership_case(tmp_path / f"cm-{idx}", mp)
            d, b, s = native_ownership_cache(case)
            mut(case, d, b, s)
            with pytest.raises(AiflowError):
                case.runtime._native_ownership_inventory(case.root, case.source)
            assert not case.attempts

    for role in (".runtime", "native-ownership"):
        with monkeypatch.context() as mp:
            case = _make_native_ownership_case(tmp_path / f"dir-{role}", mp)
            d, _b, _s = native_ownership_cache(case)
            p = d.parent if role == ".runtime" else d
            hop, renamed = (
                p.with_name("case-hop"),
                p.with_name({".runtime": ".Runtime", "native-ownership": "Native-Ownership"}[role]),
            )
            p.rename(hop)
            hop.rename(renamed)
            assert renamed.name in {e.name for e in renamed.parent.iterdir()}
            with pytest.raises(AiflowError):
                case.runtime._native_ownership_inventory(case.root, case.source)
            assert not case.attempts

    for fault in ("bytes_and_sidecar", "same_bytes_new_identity", "membership"):
        with monkeypatch.context() as mp:
            case = _make_native_ownership_case(tmp_path / f"seal-{fault}", mp)
            d, b, s = native_ownership_cache(case)
            sealed = case.runtime._native_ownership_inventory(case.root, case.source)
            if fault == "bytes_and_sidecar":
                data = b"different synthetic executable, still never executed\n"
                b.write_bytes(data)
                doc = json.loads(s.read_bytes())
                doc["executableHash"] = hashlib.sha256(data).hexdigest()
                s.write_bytes(json.dumps(doc, separators=(",", ":")).encode() + b"\n")
            elif fault == "same_bytes_new_identity":
                rep = case.root.parent / "replacement"
                rep.write_bytes(b.read_bytes())
                os.replace(rep, b)
            else:
                (d / "unknown").write_bytes(b"new membership")
            with pytest.raises(AiflowError):
                case.runtime._unchanged(sealed)
            assert not case.attempts

    for rev in (1, 2):
        for neighbor in (False, True):
            with monkeypatch.context() as mp:
                case = _make_native_ownership_case(tmp_path / f"ex-{rev}-{neighbor}", mp)
                native_ownership_cache(case)
                fixtures = case.runtime._fixtures(
                    case.root, case.temporary, case.source, revision=rev
                )
                if rev == 2:
                    assert fixtures["native_ownership"] == case.runtime._native_ownership_inventory(
                        case.root, case.source
                    )
                else:
                    assert "native_ownership" not in fixtures
                for d in ("node_modules", "dist"):
                    (case.root / d).mkdir()
                if neighbor:
                    (case.root / ".runtime/unreviewed-neighbor").mkdir()
                args = (
                    case.root,
                    case.source,
                    case.runtime._inventory(case.root / "dist"),
                    case.runtime._inventory(case.root / "node_modules"),
                    fixtures,
                )
                if rev == 1 or neighbor:
                    with pytest.raises(AiflowError):
                        case.runtime._output_check(*args, revision=rev)
                else:
                    case.runtime._output_check(*args, revision=rev)
                assert not case.attempts

    with monkeypatch.context() as mp:
        case = _make_native_ownership_case(tmp_path / "forged-inv", mp)
        d, _b, _s = native_ownership_cache(case)
        forged = {
            "native_ownership": case.runtime._inventory(d),
            "temporary": case.runtime._inventory(case.temporary),
        }
        for row in case.source["files"]:
            (case.root / row["path"]).unlink()
        case.source["files"] = []
        for dn in ("node_modules", "dist"):
            (case.root / dn).mkdir()
        with pytest.raises(AiflowError):
            case.runtime._output_check(
                case.root,
                case.source,
                case.runtime._inventory(case.root / "dist"),
                case.runtime._inventory(case.root / "node_modules"),
                forged,
                revision=2,
            )
        assert not case.attempts

    for fault in ("half", "unsupported", "unsafe"):
        with monkeypatch.context() as mp:
            case = _make_native_ownership_case(tmp_path / f"prep-{fault}", mp)
            payload = case.root / ".ai/tasks/TASK-0001/logs/node-payload/unit-preparation"
            (payload / "node").mkdir(parents=True)
            (payload / "dependencies/node_modules").mkdir(parents=True)
            if fault == "half":
                (case.root / case.source["files"][1]["path"]).unlink()
                case.source["files"].pop()
            elif fault == "unsupported":
                case.source["files"][0]["sha256"] = "0" * 64
            else:
                os.link(
                    case.root / case.source["files"][0]["path"],
                    case.root.parent / "unsafe-source-alias",
                )
            mp.setattr(
                case.runtime,
                "_binding",
                lambda *_a: (
                    {
                        "subject_commit": "a" * 40,
                        "profile": {"id": "agent-bridge-node", "revision": 2},
                    },
                    None,
                ),
            )
            mp.setattr(case.runtime, "_source", lambda *_a, s=case.source, **_kw: s)
            mp.setattr(case.runtime, "_git", case.runtime._process)
            with pytest.raises(AiflowError):
                case.runtime.prepare_node_materials(case.root, "TASK-0001", payload_root=payload)
            assert not case.attempts and {e.name for e in payload.parents[1].iterdir()} == {
                "node-payload"
            }


@pytest.mark.parametrize("target", ["source", "cache", "executable", "sidecar"])
def test_native_ownership_reparse_roles_are_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    case = _make_native_ownership_case(tmp_path, monkeypatch)
    d, b, s = native_ownership_cache(case)
    p = {
        "source": case.root / "scripts/windows-owned-launcher.cs",
        "cache": d,
        "executable": b,
        "sidecar": s,
    }[target]
    owned = case.root.parent / ("owned-link-" + target)
    p.rename(owned)
    try:
        p.symlink_to(owned, target_is_directory=target == "cache")
    except OSError as error:
        pytest.skip(f"Host does not allow the owned synthetic symlink: {error.errno}")
    with pytest.raises(AiflowError):
        case.runtime._native_ownership_inventory(case.root, case.source)
    assert not case.attempts


@pytest.fixture
def native_ownership_transaction(negative_node_transaction, monkeypatch):
    runtime, root, settings, execute = negative_node_transaction
    process, inventory = runtime._process, runtime._native_ownership_inventory
    events, sealed = [], []
    cs_sha = runtime.NATIVE_OWNERSHIP_INPUTS["scripts/windows-owned-launcher.cs"]

    def observe_inventory(checkout, source):
        observed = inventory(checkout, source)
        events.append(("inventory", settings["calls"][-1]))
        sealed.append(deepcopy(observed))
        return observed

    def controlled_process(argv, *, cwd, environment, timeout, output):
        events.append(("process", output.name))
        receipt = process(argv, cwd=cwd, environment=environment, timeout=timeout, output=output)
        fault = settings["native_fault"]
        if fault == "not_reached" and output.name == "EXEC-004":
            native_ownership_cache(
                SimpleNamespace(root=output.parent.parent / "checkout", cs_sha=cs_sha)
            )[2].unlink()
        if tuple(argv[-2:]) == ("run", "check"):
            if fault != "missing_cache":
                sidecar = native_ownership_cache(SimpleNamespace(root=cwd, cs_sha=cs_sha))[2]
                if fault == "partial_cache":
                    sidecar.unlink()
            if fault in {"check_failed", "check_unknown", "check_bad_eof"}:
                receipt["returncode"] = 19
                if fault == "check_unknown":
                    receipt.update(cleanup="unknown", execution_error=True)
                elif fault == "check_bad_eof":
                    receipt["returncode"] = 0
                    receipt["receipt"]["stdout_eof"] = False
                (output / "receipt.json").write_bytes(runtime._canonical(receipt))
        if (
            (fault == "later_drift" and output.name == "EXEC-006")
            or (fault == "coverage_drift" and output.name == "EXEC-009")
            or (
                fault == "last_drift"
                and output.name == {"V0": "EXEC-008", "V1": "EXEC-010"}[settings["level"]]
            )
        ):
            binary = next(
                (output.parent.parent / "checkout/.runtime/native-ownership").glob("*.exe")
            )
            sidecar = binary.with_name(binary.name + ".json")
            binary.write_bytes(b"self-consistent replacement after first seal\n")
            doc = json.loads(sidecar.read_bytes())
            doc["executableHash"] = runtime._sha(binary.read_bytes())
            sidecar.write_bytes(json.dumps(doc, separators=(",", ":")).encode() + b"\n")
        return receipt

    monkeypatch.setattr(runtime, "_process", controlled_process)
    monkeypatch.setattr(runtime, "_native_ownership_inventory", observe_inventory)
    monkeypatch.setattr(runtime, "_coverage", lambda *_a, **_kw: None)

    def guarded_execute(*args, **kwargs):
        with _baseline_root_and_checkout_guard(runtime, monkeypatch):
            return execute(*args, **kwargs)

    return SimpleNamespace(
        runtime=runtime,
        root=root,
        settings=settings,
        execute=guarded_execute,
        events=events,
        sealed=sealed,
    )


@pytest.mark.parametrize("negative_node_transaction", [(2, True)], indirect=True)
@pytest.mark.parametrize("tmp_path", ["native-owned"], indirect=True)
@pytest.mark.parametrize("level", ["V0", "V1"])
@pytest.mark.parametrize(
    "fault",
    [
        "valid",
        "missing_cache",
        "partial_cache",
        "check_failed",
        "check_unknown",
        "check_bad_eof",
        "later_drift",
        "last_drift",
    ],
)
def test_native_ownership_transaction_seals_only_successful_check_and_never_reselects(
    native_ownership_transaction, level, fault
) -> None:
    case = native_ownership_transaction
    case.settings["native_fault"] = fault
    evidence, directory = case.execute("late_materials", level)
    document, calls = case.runtime._json(directory / "run.json"), case.settings["calls"]
    assert evidence["conclusion"] == "failed" and calls[:7] == ["setup-clone", "setup-checkout"] + [
        f"EXEC-{i:03d}" for i in range(1, 6)
    ]
    if fault in {
        "missing_cache",
        "partial_cache",
        "check_failed",
        "check_unknown",
        "check_bad_eof",
    }:
        assert (
            calls[-1] == "EXEC-005"
            and document["outputs"].get("fixtures") is None
            and case.sealed == []
        )
        if fault in {"check_failed", "check_unknown"}:
            assert document["executions"][-1]["receipt"]["returncode"] == 19
        elif fault == "check_bad_eof":
            r = document["executions"][-1]["receipt"]
            assert r["returncode"] == 0 and r["receipt"]["stdout_eof"] is False
        cache = directory / "checkout/.runtime/native-ownership"
        assert (len(list(cache.iterdir())) if cache.exists() else 0) == {
            "missing_cache": 0,
            "partial_cache": 1,
        }.get(fault, 2)
    else:
        first = case.events.index(("inventory", "EXEC-005"))
        assert case.events[first - 1 : first + 3] == [
            ("process", "EXEC-005"),
            ("inventory", "EXEC-005"),
            ("inventory", "EXEC-005"),
            ("process", "EXEC-006"),
        ]
        if fault == "later_drift":
            assert calls[-1] == "EXEC-006" and document["outputs"].get("fixtures") is None
        elif fault == "last_drift":
            assert (
                calls[-1] == {"V0": "EXEC-008", "V1": "EXEC-010"}[level]
                and document["outputs"].get("fixtures") is None
            )
        else:
            assert (
                document["outputs"]["fixtures"]["native_ownership"] == case.sealed[0]
                and all(i == case.sealed[0] for i in case.sealed)
                and calls[-1] == {"V0": "EXEC-008", "V1": "EXEC-010"}[level]
            )


@pytest.mark.parametrize("negative_node_transaction", [(2, True)], indirect=True)
@pytest.mark.parametrize("tmp_path", ["native-owned"], indirect=True)
def test_native_ownership_seal_survives_second_suite_and_is_checked_before_coverage_helper(
    native_ownership_transaction,
) -> None:
    case = native_ownership_transaction
    case.settings["native_fault"] = "coverage_drift"
    evidence, directory = case.execute("late_materials", "V1")
    assert (
        evidence["conclusion"] == "failed"
        and case.settings["calls"][-1] == "EXEC-009"
        and "EXEC-010" not in case.settings["calls"]
    )
    assert case.runtime._json(directory / "run.json")["outputs"].get("fixtures") is None


@pytest.mark.parametrize("negative_node_transaction", [(2, True)], indirect=True)
@pytest.mark.parametrize("tmp_path", ["native-owned"], indirect=True)
@pytest.mark.parametrize("level", ["V0", "V1"])
def test_native_ownership_unreached_check_retains_partial_failure_without_inventing_a_seal(
    native_ownership_transaction, level
) -> None:
    case = native_ownership_transaction
    case.settings["native_fault"] = "not_reached"
    evidence, directory = case.execute("unknown", level)
    cache = directory / "checkout/.runtime/native-ownership"
    doc = case.runtime._json(directory / "run.json")
    assert (
        evidence["conclusion"] == "failed"
        and case.settings["calls"][-1] == "EXEC-004"
        and case.sealed == []
        and len(list(cache.iterdir())) == 1
    )
    assert doc["outputs"].get("fixtures") is None and any(
        r["path"].startswith("checkout/.runtime/native-ownership/own-")
        and r["path"].endswith(".exe")
        for r in doc["outputs"]["node_inventory"]
    )


@pytest.mark.parametrize("negative_node_transaction", [(2, False)], indirect=True)
@pytest.mark.parametrize("tmp_path", ["native-owned"], indirect=True)
@pytest.mark.parametrize("level", ["V0", "V1"])
@pytest.mark.parametrize("cache_present", [False, True])
def test_native_ownership_absent_source_loop_seals_none_and_forbids_a_cache(
    native_ownership_transaction, level, cache_present
) -> None:
    case = native_ownership_transaction
    case.settings["native_fault"] = "forbidden_cache" if cache_present else "missing_cache"
    evidence, directory = case.execute("late_materials", level)
    doc = case.runtime._json(directory / "run.json")
    assert evidence["conclusion"] == "failed"
    if cache_present:
        assert (
            case.settings["calls"][-1] == "EXEC-005"
            and case.sealed == []
            and doc["outputs"].get("fixtures") is None
        )
        assert len(list((directory / "checkout/.runtime/native-ownership").iterdir())) == 2
    else:
        assert (
            case.settings["calls"][-1] == {"V0": "EXEC-008", "V1": "EXEC-010"}[level]
            and len(case.sealed) > 1
            and all(i is None for i in case.sealed)
        )
        assert (
            "native_ownership" not in doc["outputs"]["fixtures"]
            and not (directory / "checkout/.runtime/native-ownership").exists()
        )


@pytest.mark.parametrize("negative_node_transaction", [(2, True)], indirect=True)
@pytest.mark.parametrize("tmp_path", ["native-owned"], indirect=True)
@pytest.mark.parametrize(
    "fault", ["untouched", "exe_and_sidecar", "caller_inventory", "failed_check"]
)
def test_native_ownership_readonly_recheck_uses_real_files_receipts_and_sealed_roles(
    native_ownership_transaction, monkeypatch, fault
) -> None:
    case = native_ownership_transaction
    case.settings["native_fault"] = "valid"
    evidence, directory = case.execute("late_materials", "V0")
    document = case.runtime._json(directory / "run.json")
    assert document["outputs"]["fixtures"]["native_ownership"] == case.sealed[0]
    if fault == "exe_and_sidecar":
        binary = next((directory / "checkout/.runtime/native-ownership").glob("*.exe"))
        sidecar = binary.with_name(binary.name + ".json")
        binary.write_bytes(b"changed executable with a self-consistent sidecar\n")
        content = json.loads(sidecar.read_bytes())
        content["executableHash"] = case.runtime._sha(binary.read_bytes())
        sidecar.write_bytes(json.dumps(content, separators=(",", ":")).encode() + b"\n")
    elif fault == "caller_inventory":
        foreign = directory / "home/caller-declared-cache"
        foreign.mkdir()
        document["outputs"]["fixtures"]["native_ownership"] = case.runtime._inventory(foreign)
    elif fault == "failed_check":
        receipt = document["executions"][4]["receipt"]
        receipt["returncode"] = 19
        (directory / "raw/EXEC-005/receipt.json").write_bytes(case.runtime._canonical(receipt))
    binding, bundle = case.runtime._binding(case.root, "TASK-0001")
    _p, manifests = case.runtime._load_prepared(
        case.root, "TASK-0001", document["prepared_sha256"], binding
    )
    context = case.runtime._context(
        case.root, "TASK-0001", directory.parent.name, binding, manifests
    )
    plan = parse_verification_plan(bundle, context, level="V0", tool_available=lambda _a: True)
    document["outputs"]["node_inventory"] = case.runtime._node_inventory(directory, "V0", plan)
    raw = case.runtime._canonical(document)
    (directory / "run.json").write_bytes(raw)
    evidence["node_binding"]["run"].update(size=len(raw), sha256=case.runtime._sha(raw))
    evidence["node_binding_sha256"] = case.runtime._sha(
        case.runtime._canonical(evidence["node_binding"])
    )
    original_output_check, output_calls = case.runtime._output_check, []
    monkeypatch.setattr(
        case.runtime,
        "_output_check",
        lambda *a, **kw: output_calls.append(True) or original_output_check(*a, **kw),
    )
    errors = observe_errors(monkeypatch, case.runtime)
    forbid_calls(
        monkeypatch,
        (case.runtime, "_process"),
        (case.runtime, "_write_new"),
        message="Read-only replay wrote",
    )
    before = case.runtime._inventory(directory)
    res = case.runtime.recheck_node_evidence(case.root, "TASK-0001", evidence)
    assert not res.passed and res.reason_codes and case.runtime._inventory(directory) == before
    if fault == "failed_check":
        assert (
            not output_calls
            and ("NODE_PROCESS_FAILED", "Process did not finish with verified cleanup") in errors
        )
    else:
        assert output_calls and (
            fault not in {"exe_and_sidecar", "caller_inventory"}
            or any("fixture originals differ" in m for _c, m in errors)
        )
