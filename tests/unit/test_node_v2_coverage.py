"""Portable, synthetic data tests for Node revision-2 coverage and product contracts."""

from __future__ import annotations

import hashlib
from copy import deepcopy
from pathlib import Path

import pytest
from node_helpers import PRODUCT_CASES, expect_error

import aiflow.node_verification as node
from aiflow.errors import AiflowError

SOURCE = "src/local/run.ts"
METHOD = "vitest-4.1.10-istanbul-vite-8.2.1-oxc-es2024-zero-hit-ts-ast-wire-v2"
ACCEPTANCE_FILE = "tests/local/personal-dot-integration.test.ts"
INTEGRATION_FILE = "tests/local/weixin-shared-integration.test.ts"
ACCEPTANCE_ANCESTOR = "personal dot authenticated MCP + unified WeChat host (offline)"


def loc(line: int, start: int, end: int | None) -> dict:
    return {"start": {"line": line, "column": start}, "end": {"line": line, "column": end}}


def cat(files: dict) -> dict:
    return {
        "kind": "independent-istanbul-zero-hit-domain-v1",
        "producer": "@vitest/coverage-istanbul@4.1.10",
        "transform": "vite@8.2.1-oxc-es2024",
        "typescript_parser": "@babel/parser@7.29.12",
        "files": files,
    }


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def coverage_fixture() -> tuple[dict, dict, dict]:
    sources = {SOURCE: b"export function run(enabled: boolean) {\n  if (enabled) execute();\n}\n"}
    parent, locs = loc(2, 2, 25), [loc(2, 15, 25), {"start": {}, "end": {}}]
    reports = {
        SOURCE: {
            "path": SOURCE,
            "statementMap": {"0": deepcopy(parent)},
            "fnMap": {
                "0": {
                    "name": "run",
                    "decl": loc(1, 16, 19),
                    "loc": {"start": {"line": 1, "column": 0}, "end": {"line": 3, "column": 1}},
                }
            },
            "branchMap": {
                "0": {"loc": deepcopy(parent), "locations": deepcopy(locs), "type": "if"}
            },
            "s": {"0": 1},
            "f": {"0": 1},
            "b": {"0": [1, 0]},
        }
    }
    expected = cat(
        {
            SOURCE: {
                "sha256": sha(sources[SOURCE]),
                "lines": [2],
                "implicit_else": [
                    {
                        "parent": deepcopy(parent),
                        "locations": deepcopy(locs),
                        "type": "if",
                        "ast_start": {"line": 2, "column": 2},
                        "ast_end": {"line": 2, "column": 25},
                    }
                ],
            }
        }
    )
    return reports, sources, expected


def calc(reports: dict, sources: dict, expected: dict, **kw: object) -> dict:
    return node.validate_node_istanbul_line_coverage(
        reports,
        tracked_sources=sources,
        changed_lines=kw.get("changed_lines", {SOURCE: [2]}),
        deleted_sources=kw.get("deleted_sources", ()),
        catalog=expected,
    )


def linear_fixture(hits: int) -> tuple[dict, dict, dict]:
    src = "".join(f"export const value{i} = {i};\n" for i in range(20)).encode()
    rep = {
        "path": SOURCE,
        "statementMap": {
            str(i): loc(i + 1, 0, len(line)) for i, line in enumerate(src.decode().splitlines())
        },
        "fnMap": {},
        "branchMap": {},
        "s": {str(i): int(i < hits) for i in range(20)},
        "f": {},
        "b": {},
    }
    return (
        {SOURCE: rep},
        {SOURCE: src},
        cat({SOURCE: {"sha256": sha(src), "lines": list(range(1, 21)), "implicit_else": []}}),
    )


def test_revision2_implicit_else_wire_conventions_and_revision1_contrast() -> None:
    reports, sources, expected = coverage_fixture()
    original = deepcopy((reports, sources, expected))
    assert calc(reports, sources, expected) == {
        "scope_files": 1,
        "total": {"covered": 1, "executable": 1, "threshold": 85},
        "changed": {"covered": 1, "executable": 1, "threshold": 90, "applicability": "applicable"},
        "method": METHOD,
    }
    assert (reports, sources, expected) == original
    for null_end in (False, True):
        r, s, e = coverage_fixture()
        end = None if null_end else 26
        if not null_end:
            s[SOURCE] = s[SOURCE].replace(b"execute();\n", b"execute(); \n")
            e["files"][SOURCE]["sha256"] = sha(s[SOURCE])
        r[SOURCE]["branchMap"]["0"]["loc"]["end"]["column"] = end
        e["files"][SOURCE]["implicit_else"][0]["parent"]["end"]["column"] = end
        assert calc(r, s, e)["total"]["covered"] == 1
    args = dict(
        tracked_sources=sources,
        changed_lines={SOURCE: [2]},
        deleted_sources=(),
        expected_executable_lines={SOURCE: [2]},
    )
    ordinary = deepcopy(reports)
    ordinary[SOURCE]["branchMap"]["0"]["locations"][1] = loc(2, 15, 25)
    assert node.validate_node_line_coverage(ordinary, **args)["total"]["covered"] == 1
    with pytest.raises(AiflowError):
        node.validate_node_line_coverage(reports, **args)


def test_counters_statement_identifiers_sparse_remapping_and_max_safe_hits() -> None:
    for counter in ("s", "b"):
        for invalid in (-1, True):
            r, s, e = coverage_fixture()
            r[SOURCE][counter]["0"] = [1, invalid] if counter == "b" else invalid
            expect_error(calc, r, s, e)
    for identity in ("00", "-1", True):
        r, s, e = coverage_fixture()
        r[SOURCE]["statementMap"] = {identity: r[SOURCE]["statementMap"]["0"]}
        r[SOURCE]["s"] = {identity: 1}
        expect_error(calc, r, s, e)
    r, s, e = coverage_fixture()
    for m, c in (("statementMap", "s"), ("fnMap", "f"), ("branchMap", "b")):
        r[SOURCE][m], r[SOURCE][c] = {"17": r[SOURCE][m]["0"]}, {"17": r[SOURCE][c]["0"]}
    assert calc(r, s, e)["total"]["executable"] == 1
    r, s, e = coverage_fixture()
    r[SOURCE]["s"]["0"] = r[SOURCE]["f"]["0"] = 2**53 - 1
    r[SOURCE]["b"]["0"] = [2**53 - 1, 0]
    assert calc(r, s, e)["total"]["covered"] == 1


def _ignore_src(s: dict, row: dict) -> None:
    s[SOURCE] = b"// istanbul ignore next\n" + s[SOURCE]
    row["sha256"] = sha(s[SOURCE])


COVERAGE_FAULTS = (
    lambda r, s, e, rep, row, kw: rep.__setitem__("all", True),
    lambda r, s, e, rep, row, kw: rep.__setitem__("path", "src/local/other.ts"),
    lambda r, s, e, rep, row, kw: rep.__setitem__("s", {}),
    lambda r, s, e, rep, row, kw: rep["b"].__setitem__("0", [1]),
    lambda r, s, e, rep, row, kw: rep["fnMap"]["0"].__setitem__("name", True),
    lambda r, s, e, rep, row, kw: rep["branchMap"]["0"].__setitem__("type", "caller-defined"),
    lambda r, s, e, rep, row, kw: row.__setitem__("implicit_else", []),
    lambda r, s, e, rep, row, kw: e.__setitem__("producer", "@vitest/coverage-v8@4.1.10"),
    lambda r, s, e, rep, row, kw: row.__setitem__("sha256", "0" * 64),
    lambda r, s, e, rep, row, kw: kw.__setitem__("deleted_sources", [SOURCE]),
    lambda r, s, e, rep, row, kw: _ignore_src(s, row),
    lambda r, s, e, rep, row, kw: row.update(
        empty_domain={"kind": "named_source_reexports_only_v1", "statements": 2},
        lines=[],
        implicit_else=[],
    ),
)


def test_coverage_rejects_incomplete_raw_maps_auxiliary_roles_and_unproved_sentinels() -> None:
    for mutate in COVERAGE_FAULTS:
        r, s, e = coverage_fixture()
        kw: dict[str, object] = {}
        mutate(r, s, e, r[SOURCE], e["files"][SOURCE], kw)
        expect_error(calc, r, s, e, **kw)


def test_empty_domain_certificate_acceptance_and_rejections() -> None:
    empty = "src/local/lease.ts"
    for present in (False, True):
        r, s, e = coverage_fixture()
        s[empty] = b'export { value } from "./run.js";\nexport type { Token } from "./run.js";\n'
        e["files"][empty] = {
            "sha256": sha(s[empty]),
            "lines": [],
            "implicit_else": [],
            "empty_domain": {"kind": "named_source_reexports_only_v1", "statements": 2},
        }
        if present:
            r[empty] = {
                "path": empty,
                **dict.fromkeys(("statementMap", "fnMap", "branchMap", "s", "f", "b"), {}),
            }
        res = calc(r, s, e)
        assert res["scope_files"] == 2 and res["total"]["executable"] == 1
    for mutate in (
        lambda row, cert: row.pop("empty_domain"),
        lambda row, cert: cert.__setitem__("kind", "arbitrary_empty_file"),
        lambda row, cert: cert.__setitem__("statements", 0),
    ):
        r, s, e = coverage_fixture()
        r.clear()
        cert = {"kind": "named_source_reexports_only_v1", "statements": 2}
        e["files"][SOURCE].update(lines=[], implicit_else=[], empty_domain=cert)
        mutate(e["files"][SOURCE], cert)
        with pytest.raises(AiflowError):
            calc(r, s, e)


def test_thresholds_unicode_branches_trivia_diff_utf8_and_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, s, e = linear_fixture(17)
    res = calc(r, s, e, changed_lines={SOURCE: [*range(1, 10), 18]})
    assert res["total"] == {"covered": 17, "executable": 20, "threshold": 85}
    assert res["changed"]["covered"] == 9
    for hits, chg, code in (
        (16, [], "NODE_TOTAL_COVERAGE_LOW"),
        (18, [*range(1, 9), 19, 20], "NODE_DIFF_COVERAGE_LOW"),
    ):
        r, s, e = linear_fixture(hits)
        expect_error(calc, r, s, e, changed_lines={SOURCE: chg}, code=code)
    r, s, e = coverage_fixture()
    res_na = calc(
        r,
        s,
        e,
        changed_lines={SOURCE: [1], "src/local/removed.ts": [1]},
        deleted_sources=["src/local/removed.ts"],
    )
    assert res_na["changed"] == {
        "covered": 0,
        "executable": 0,
        "threshold": 90,
        "applicability": "not_applicable",
    }
    expect_error(calc, r, s, e, changed_lines={"src/local/runtime.js": [1]})
    r, s, e = linear_fixture(20)
    s[SOURCE] = s[SOURCE].replace(b"value0 = 0", 'value0 = "😀"'.encode())
    e["files"][SOURCE]["sha256"] = sha(s[SOURCE])
    line = s[SOURCE].decode().splitlines()[0]
    off = len(line[: line.index("😀")].encode("utf-16-le")) // 2
    r[SOURCE]["statementMap"]["0"] = loc(1, off + 1, off + 2)
    expect_error(calc, r, s, e, changed_lines={})
    r[SOURCE]["statementMap"]["0"] = loc(1, 0, len(line.encode("utf-16-le")) // 2)
    assert calc(r, s, e, changed_lines={SOURCE: [1]})["total"]["covered"] == 20
    src = b"if (enabled) one(); else two();\n"
    sp = loc(1, 0, len(src.rstrip(b"\n")))
    rep = {
        "path": SOURCE,
        "statementMap": {"0": deepcopy(sp)},
        "fnMap": {},
        "branchMap": {
            "0": {"loc": deepcopy(sp), "locations": [deepcopy(sp), deepcopy(sp)], "type": "if"}
        },
        "s": {"0": 1},
        "f": {},
        "b": {"0": [1, 0]},
    }
    c = cat({SOURCE: {"sha256": sha(src), "lines": [1], "implicit_else": []}})
    assert (
        calc({SOURCE: rep}, {SOURCE: src}, c, changed_lines={SOURCE: [1]})["total"]["covered"] == 1
    )
    r, s, e = coverage_fixture()
    s[SOURCE] = s[SOURCE].replace(b"execute();\n", b"execute();x\n")
    e["files"][SOURCE]["sha256"] = sha(s[SOURCE])
    r[SOURCE]["branchMap"]["0"]["loc"]["end"]["column"] = e["files"][SOURCE]["implicit_else"][0][
        "parent"
    ]["end"]["column"] = 26
    expect_error(calc, r, s, e)
    for bad_chg in ([2, 2], [0], [True]):
        r, s, e = coverage_fixture()
        expect_error(calc, r, s, e, changed_lines={SOURCE: bad_chg})
    r, s, e = coverage_fixture()
    s[SOURCE] = b"\xff\xfe\n"
    e["files"][SOURCE]["sha256"] = sha(s[SOURCE])
    expect_error(calc, r, s, e)
    r, s, e = coverage_fixture()
    monkeypatch.setattr(node, "monotonic", iter((0.0, 31.0)).__next__)
    expect_error(calc, r, s, e, code="NODE_COVERAGE_TIMEOUT")


def assertion(ancestor: str, title: str) -> dict:
    return {
        "ancestorTitles": [ancestor],
        "duration": 0.125,
        "failureMessages": [],
        "fullName": ancestor + " " + title,
        "meta": {},
        "status": "passed",
        "tags": [],
        "title": title,
    }


def product_fixture(tmp_path: Path) -> tuple[dict, dict, dict, Path]:
    root = tmp_path / "checkout"
    tests = {
        ACCEPTANCE_FILE: b"// synthetic acceptance manifest bytes\n",
        INTEGRATION_FILE: b"// synthetic integration manifest bytes\n",
    }
    cov, _, _ = coverage_fixture()
    files = [
        {
            "assertionResults": [assertion(a, t) for _, f, a, t in node.PRODUCT_TESTS if f == n],
            "endTime": 2.75,
            "message": "",
            "name": str(root / n),
            "startTime": 1.25,
            "status": "passed",
        }
        for n in tests
    ]
    snap = {
        **dict.fromkeys(
            (
                "added filesAdded filesRemoved filesUnmatched filesUpdated "
                "matched total unchecked unmatched updated"
            ).split(),
            0,
        ),
        "didUpdate": False,
        "failure": False,
        "filesRemovedList": [],
        "uncheckedKeysByFile": [],
    }
    rep = {
        **dict.fromkeys(
            (
                "numFailedTestSuites numFailedTests numPendingTestSuites "
                "numPendingTests numTodoTests"
            ).split(),
            0,
        ),
        **dict.fromkeys("numPassedTestSuites numTotalTestSuites".split(), 4),
        **dict.fromkeys("numPassedTests numTotalTests".split(), 5),
        "coverageMap": deepcopy(cov),
        "snapshot": snap,
        "startTime": 0.5,
        "success": True,
        "testResults": files,
    }
    return rep, tests, cov, root


def prod(report: dict, tests: dict, coverage: dict, root: Path) -> dict:
    return node.validate_node_product_tests(
        report, execution_root=root, tracked_tests=tests, expected_coverage=coverage
    )


def test_product_report_acceptance_and_wire_invariants(tmp_path: Path) -> None:
    rep, tests, cov, root = product_fixture(tmp_path)
    orig = deepcopy((rep, tests, cov))
    res = prod(rep, tests, cov, root)
    assert (res["acceptance"], res["integration"]) == (
        PRODUCT_CASES["acceptance"],
        PRODUCT_CASES["integration"],
    )
    assert res["file_count"] == 2 and res["assertion_count"] == 5 and res["suite_count"] == 4
    assert len(res["inventory_sha256"]) == 64
    changed = deepcopy(tests)
    changed[ACCEPTANCE_FILE] += b"// different bound source\n"
    assert prod(rep, changed, cov, root)["inventory_sha256"] != res["inventory_sha256"]
    assert (rep, tests, cov) == orig
    r2, t2, c2, rt2 = product_fixture(tmp_path)
    r2["testResults"][0]["assertionResults"].extend(
        [assertion("synthetic unit tests", "parameterized example") for _ in range(3)]
    )
    r2["numPassedTests"] = r2["numTotalTests"] = 8
    assert prod(r2, t2, c2, rt2)["assertion_count"] == 8
    r3, t3, c3, rt3 = product_fixture(tmp_path)
    lc = assertion("", "parameter " + "x" * 4096)
    lc.update(ancestorTitles=["", "unit"], fullName=" unit parameter " + "x" * 4096)
    r3["testResults"][0]["assertionResults"].append(lc)
    r3["numTotalTests"] = r3["numPassedTests"] = 6
    r3["snapshot"]["matched"] = r3["snapshot"]["total"] = 2
    assert prod(r3, t3, c3, rt3)["assertion_count"] == 6


PRODUCT_FAULTS = (
    lambda rep, tests, rt, f, c: (
        f["assertionResults"].pop(0) and rep.update(numPassedTests=4, numTotalTests=4)
    ),
    lambda rep, tests, rt, f, c: c.update(
        ancestorTitles=["unrelated product"], fullName="unrelated product " + c["title"]
    ),
    lambda rep, tests, rt, f, c: (
        tests.__setitem__("tests/local/renamed.test.ts", tests.pop(ACCEPTANCE_FILE))
        or f.__setitem__("name", str(rt / "tests/local/renamed.test.ts"))
    ),
    lambda rep, tests, rt, f, c: rep["testResults"].pop(),
    lambda rep, tests, rt, f, c: f.__setitem__("status", "failed"),
    lambda rep, tests, rt, f, c: rep["coverageMap"][SOURCE]["s"].__setitem__("0", True),
    lambda rep, tests, rt, f, c: c.__setitem__("meta", {"override": True}),
    lambda rep, tests, rt, f, c: rep["snapshot"].__setitem__("didUpdate", True),
)


def test_product_parser_rejects_report_identity_status_and_shape_failures(tmp_path: Path) -> None:
    for mutate in PRODUCT_FAULTS:
        rep, tests, cov, root = product_fixture(tmp_path)
        f = rep["testResults"][0]
        mutate(rep, tests, root, f, f["assertionResults"][0])
        expect_error(prod, rep, tests, cov, root)


def test_product_status_counters_timings_split_and_boolean_type_guards(tmp_path: Path) -> None:
    bad_mutations = [
        lambda r: r["testResults"][0]["assertionResults"][0].__setitem__(
            "ancestorTitles", ACCEPTANCE_ANCESTOR.split(" ", 1)
        ),
        lambda r: r.__setitem__("success", 1),
        lambda r: r["snapshot"].__setitem__("failure", 0),
        lambda r: r["testResults"][0]["assertionResults"][0].__setitem__("status", "failed"),
        lambda r: r.__setitem__("numFailedTestSuites", 1),
        *(lambda r, v=v: r.__setitem__("numTotalTests", v) for v in (True, -1)),
        *(lambda r, v=v: r.__setitem__("startTime", v) for v in (-1, True)),
    ]
    for mutate in bad_mutations:
        r, t, c, rt = product_fixture(tmp_path)
        mutate(r)
        expect_error(prod, r, t, c, rt)
