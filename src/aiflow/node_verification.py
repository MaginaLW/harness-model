"""Pure validation of the Node V0 build-output and coverage contracts."""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from bisect import bisect_left
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from time import monotonic
from typing import Any, cast

from aiflow.errors import ContractError

MAX_PATHS = 65_536
MAX_PATH_BYTES = 1_024
MAX_PATH_SEGMENTS = 64
COVERAGE_METHOD = "vite-8.2.1-oxc-es2024-ast-v8-to-istanbul-zero-hit-v1"
COVERAGE_ISTANBUL_METHOD = "vitest-4.1.10-istanbul-vite-8.2.1-oxc-es2024-zero-hit-ts-ast-wire-v2"
_MAX_HITS = 2**53 - 1
_MAX_JSON = 16 * 1024 * 1024
_WIN_DEV = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"{p}{n}" for p in ("com", "lpt") for n in "123456789¹²³"}
)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_DEC_ID = re.compile(r"0|[1-9][0-9]{0,15}\Z")
_ZERO_LOC = b'{"end":{},"start":{}}'
_BRANCH_TYPES = frozenset({"if", "binary-expr", "cond-expr", "default-arg", "switch"})
_VITEST_ZERO = (
    "numFailedTestSuites numFailedTests numPendingTestSuites numPendingTests numTodoTests".split()
)
_VITEST_REPORT_FIELDS = {
    *(
        "coverageMap numPassedTestSuites numPassedTests numTotalTestSuites numTotalTests "
        "snapshot startTime success testResults"
    ).split(),
    *_VITEST_ZERO,
}
_SNAP_ZERO = (
    "added filesAdded filesRemoved filesUnmatched filesUpdated unchecked unmatched updated".split()
)
_SNAP_FIELDS = {
    *"didUpdate failure filesRemovedList matched total uncheckedKeysByFile".split(),
    *_SNAP_ZERO,
}
_FILE_FIELDS = set("assertionResults endTime message name startTime status".split())
_CASE_FIELDS = set(
    "ancestorTitles duration failureMessages fullName meta status tags title".split()
)
_P1 = "tests/local/personal-dot-integration.test.ts"
_A1 = "personal dot authenticated MCP + unified WeChat host (offline)"
_P2 = "tests/local/weixin-shared-integration.test.ts"
_A2 = "synthetic Weixin, HTTP and shared runtime integration"
PRODUCT_TESTS = (
    (
        "acceptance",
        _P1,
        _A1,
        "persists duplicate input once, publishes one event, executes original text once "
        "and replies to the saved conversation once",
    ),
    (
        "acceptance",
        _P1,
        _A1,
        "rejects unauthenticated event calls, foreign targets and direct submissions "
        "before any dispatch",
    ),
    (
        "integration",
        _P2,
        _A2,
        "persists a polled task contract and returns its terminal result "
        "through the same shared host",
    ),
    (
        "integration",
        _P2,
        _A2,
        "runs the isolated shared host with durable duplicate and uncertain reply handling",
    ),
    (
        "integration",
        _P2,
        _A2,
        "shares route-bound tasks, reads, stop and client lifetime with a second client",
    ),
)


def _invalid(message: str) -> ContractError:
    return ContractError(message, code="NODE_OUTPUT_INVALID")


def _coverage_invalid(message: str) -> ContractError:
    return ContractError(message, code="NODE_COVERAGE_INVALID")


def _expect_map(
    value: object,
    fields: set[str],
    message: str = "Istanbul input has unknown or missing fields",
    *,
    code: str = "NODE_COVERAGE_INVALID",
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != fields:
        raise ContractError(message, code=code)
    return cast(dict[str, Any], value)


def _path(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise _invalid("Node output path must be a canonical relative file path")
    if len(value) > MAX_PATH_BYTES:
        raise _invalid("Node path exceeds the size limit")
    try:
        encoded = value.encode("utf-8")
    except UnicodeError as error:
        raise _invalid("Node output path is not valid UTF-8") from error
    if len(encoded) > MAX_PATH_BYTES:
        raise _invalid("Node path exceeds the size limit")
    if unicodedata.normalize("NFC", value) != value:
        raise _invalid("Node output path must be a canonical relative file path")
    segments = value.split("/")
    if len(segments) > MAX_PATH_SEGMENTS:
        raise _invalid("Node path exceeds the segment limit")
    if any(
        not s
        or s in {".", ".."}
        or s[-1] in {".", " "}
        or any(unicodedata.category(c) == "Cc" or c in '\\:*?"<>|' for c in s)
        or s.split(".", 1)[0].rstrip(" ").casefold() in _WIN_DEV
        for s in segments
    ):
        raise _invalid("Node output path must be a canonical relative file path")
    return value


def _ordered_paths(paths: object) -> tuple[str, ...]:
    if not isinstance(paths, (tuple, list)):
        raise _invalid("Node output paths must be an array")
    if len(paths) > MAX_PATHS:
        raise _invalid("Node path list exceeds the item limit")
    result = tuple(_path(item) for item in paths)
    if result != tuple(sorted(set(result), key=lambda p: p.encode("utf-8"))):
        raise _invalid("Node output paths must be UTF-8 sorted and unique")
    folded = [p.casefold() for p in result]
    folded_set = set(folded)
    if len(folded_set) != len(folded):
        raise _invalid("Node output paths contain case aliases")
    for p in folded:
        segs = p.split("/")
        if any("/".join(segs[:i]) in folded_set for i in range(1, len(segs))):
            raise _invalid("Node output paths cannot contain one another")
    return result


validate_canonical_path = _path
validate_ordered_paths = _ordered_paths


def _sorted_scope_paths(paths: Iterable[str]) -> tuple[str, ...]:
    return _ordered_paths(sorted((_path(p) for p in paths), key=lambda p: p.encode("utf-8")))


def _projection(value: object) -> dict[str, tuple[str, str]]:
    if not isinstance(value, (list, tuple)) or len(value) > MAX_PATHS:
        raise _invalid("Node state projection must be a bounded array")
    result: dict[str, tuple[str, str]] = {}
    paths: list[str] = []
    for entry in value:
        row = _expect_map(
            entry,
            {"path", "git_status", "sha256"},
            "Node state projection entry is invalid",
            code="NODE_OUTPUT_INVALID",
        )
        path, status, digest = _path(row["path"]), row["git_status"], row["sha256"]
        if status not in ("tracked", "untracked", "ignored") or not isinstance(digest, str):
            raise _invalid("Node state projection contains unknown state")
        if not _SHA256.fullmatch(digest):
            raise _invalid("Node state projection has an invalid digest")
        paths.append(path)
        result[path] = (status, digest)
    _ordered_paths(paths)
    return result


def validate_node_v0_output_delta(
    before: Sequence[Mapping[str, object]],
    after: Sequence[Mapping[str, object]],
    outputs: Sequence[str],
    *,
    protected_paths: Sequence[str],
    reserved_paths: Sequence[str],
) -> None:
    """Validate full before/after projections against declared exact output files."""
    declared = _ordered_paths(outputs)
    if any(seg.casefold() == ".git" for p in declared for seg in p.split("/")):
        raise _invalid("Node output cannot occupy a Git administration path")
    protected, reserved = _ordered_paths(protected_paths), _ordered_paths(reserved_paths)
    before_state, after_state = _projection(before), _projection(after)
    aliases: dict[str, str] = {}
    for p in {*declared, *protected, *reserved, *before_state, *after_state}:
        if aliases.setdefault(p.casefold(), p) != p:
            raise _invalid("Node paths contain case aliases")
    restricted = sorted({p.casefold() for p in (*protected, *reserved)})
    restricted_set = set(restricted)
    for out in declared:
        folded = out.casefold()
        segs = folded.split("/")
        pos = bisect_left(restricted, folded + "/")
        if any("/".join(segs[:i]) in restricted_set for i in range(1, len(segs) + 1)) or (
            pos < len(restricted) and restricted[pos].startswith(folded + "/")
        ):
            raise _invalid("Node output conflicts with a protected path")
    declared_set, protected_set = set(declared), set(protected)
    if any(before_state.get(p) is None or before_state[p] != after_state.get(p) for p in protected):
        raise _invalid("Node protected files must exist and remain unchanged")
    for p in set(before_state) | set(after_state):
        if p not in declared_set and p not in protected_set:
            raise _invalid("Node state contains an undeclared path")
        old, new = before_state.get(p), after_state.get(p)
        if old is not None and new is None:
            raise _invalid("Node state contains a deleted file")
        if (
            p not in protected_set
            and new is not None
            and (new[0] not in ("untracked", "ignored") or (old is not None and old[0] != new[0]))
        ):
            raise _invalid("Node output has an invalid Git status")


def _source_lines(contents: object) -> list[str]:
    if not isinstance(contents, bytes):
        raise _coverage_invalid("Coverage source must be bound UTF-8 bytes")
    try:
        text = contents.decode("utf-8", errors="strict")
    except UnicodeError as error:
        raise _coverage_invalid("Coverage source is not valid UTF-8") from error
    if re.search(r"(?:istanbul|v8|c8)\s+ignore", text, re.IGNORECASE):
        raise _coverage_invalid("Production coverage ignore directives are forbidden")
    return re.split(r"\r\n|[\r\n\u2028\u2029]", text)


def _sorted_positive_ints(
    value: object, max_items: int, max_val: int | None, msg_seq: str, msg_val: str, msg_ord: str
) -> tuple[int, ...]:
    if not isinstance(value, (list, tuple)) or len(value) > max_items:
        raise _coverage_invalid(msg_seq)
    result: list[int] = []
    for n in value:
        if type(n) is not int or n < 1 or (max_val is not None and n > max_val):
            raise _coverage_invalid(msg_val)
        if result and n <= result[-1]:
            raise _coverage_invalid(msg_ord)
        result.append(n)
    return tuple(result)


def _line_numbers(value: object, lines: list[str]) -> tuple[int, ...]:
    return _sorted_positive_ints(
        value,
        len(lines),
        len(lines),
        "Executable lines must be a bounded ordered array",
        "Executable line is outside the source",
        "Executable lines must be sorted and unique",
    )


def _check_deadline(deadline: float) -> None:
    if monotonic() > deadline:
        raise ContractError(
            "TypeScript coverage calculation timed out", code="NODE_COVERAGE_TIMEOUT"
        )


def _position(
    value: object,
    lines: list[str],
    boundaries_cache: dict[int, set[int]],
    deadline: float,
    *,
    allow_line_end: bool = False,
) -> tuple[int, int]:
    _check_deadline(deadline)
    coord = _expect_map(value, {"line", "column"}, "Statement coordinate is invalid")
    line, column = coord["line"], coord["column"]
    if (
        type(line) is not int
        or not 1 <= line <= len(lines)
        or (type(column) is not int and not (allow_line_end and column is None))
    ):
        raise _coverage_invalid("Statement coordinate is outside the source")
    boundaries = boundaries_cache.get(line)
    if boundaries is None:
        boundaries, offset = {0}, 0
        for index, character in enumerate(lines[line - 1]):
            if index % 4096 == 0:
                _check_deadline(deadline)
            offset += 2 if ord(character) > 0xFFFF else 1
            boundaries.add(offset)
        boundaries_cache[line] = boundaries
    # The bound converter's Infinity end marker is serialized as JSON null.
    if column is None:
        column = max(boundaries)
    if column not in boundaries:
        raise _coverage_invalid("Statement column splits a character or exceeds source content")
    return line, column


def _source_range(
    value: object, lines: list[str], boundaries_cache: dict[int, set[int]], deadline: float
) -> tuple[int, int]:
    span = _expect_map(value, {"start", "end"}, "Coverage source range is invalid")
    start = _position(span["start"], lines, boundaries_cache, deadline)
    end = _position(span["end"], lines, boundaries_cache, deadline, allow_line_end=True)
    if end < start:
        raise _coverage_invalid("Coverage source range is reversed")
    return start


def _auxiliary_source_map(
    value: object,
    name: str,
    lines: list[str],
    boundaries_cache: dict[int, set[int]],
    deadline: float,
) -> None:
    if not isinstance(value, Mapping):
        raise _coverage_invalid("Coverage auxiliary source map is invalid")
    allowed_ends: set[tuple[object, ...]] = set()
    for identity, entry in value.items():
        _check_deadline(deadline)
        if not isinstance(identity, str) or not isinstance(entry, Mapping):
            raise _coverage_invalid("Coverage auxiliary source entry is invalid")
        for role in ("decl", "loc") if name == "fnMap" else ("loc",):
            if role in entry:
                _source_range(entry[role], lines, boundaries_cache, deadline)
                allowed_ends.add((identity, role, "end"))
        if name == "branchMap" and "locations" in entry:
            if not isinstance(entry["locations"], list):
                raise _coverage_invalid("Coverage branch locations are invalid")
            for idx, location in enumerate(entry["locations"]):
                _source_range(location, lines, boundaries_cache, deadline)
                allowed_ends.add((identity, "locations", idx, "end"))
    pending: list[tuple[object, tuple[object, ...]]] = [(e, (k,)) for k, e in value.items()]
    while pending:
        _check_deadline(deadline)
        entry, path = pending.pop()
        if isinstance(entry, Mapping):
            if "line" in entry and "column" in entry:
                _position(
                    entry, lines, boundaries_cache, deadline, allow_line_end=path in allowed_ends
                )
            elif "line" in entry and (
                type(entry["line"]) is not int or not 1 <= entry["line"] <= len(lines)
            ):
                raise _coverage_invalid("Coverage auxiliary source line is invalid")
            pending.extend((child, (*path, key)) for key, child in entry.items())
        elif isinstance(entry, list):
            pending.extend((child, (*path, idx)) for idx, child in enumerate(entry))
        elif entry is None and path[:-1] not in allowed_ends:
            raise _coverage_invalid("Coverage auxiliary null is not a source range end")


def _prepare_coverage_scope(
    reports: Mapping[str, object],
    tracked_sources: Mapping[str, bytes],
    changed_lines: Mapping[str, Sequence[int]],
    deleted_sources: Sequence[str],
    extra_mapping: object,
) -> tuple[tuple[str, ...], dict[str, tuple[int, ...]]]:
    mappings = (reports, tracked_sources, changed_lines, extra_mapping)
    if not all(isinstance(v, Mapping) for v in mappings):
        raise _coverage_invalid("Coverage inputs must be complete mappings")
    if any(len(cast(Mapping[object, object], v)) > MAX_PATHS for v in mappings):
        raise _coverage_invalid("Coverage inventory exceeds the item limit")
    source_paths = _sorted_scope_paths(tracked_sources)
    if any(not p.startswith("src/local/") or not p.endswith(".ts") for p in source_paths):
        raise _coverage_invalid("Coverage scope is restricted to production local TypeScript")
    deleted = _ordered_paths(deleted_sources)
    if set(deleted) & set(source_paths):
        raise _coverage_invalid("A deleted source is still in the subject inventory")
    changed: dict[str, tuple[int, ...]] = {}
    msg = "Changed lines must be sorted unique positive integers"
    for path, numbers in changed_lines.items():
        _path(path)
        parsed = _sorted_positive_ints(numbers, MAX_PATHS, None, msg, msg, msg)
        if path in tracked_sources:
            changed[path] = _line_numbers(parsed, _source_lines(tracked_sources[path]))
        elif path not in deleted and re.search(r"\.(?:[cm]?[jt]sx?|ps1|cs)$", path, re.IGNORECASE):
            if not path.startswith("tests/local/") or not path.endswith(".ts"):
                raise _coverage_invalid("Changed production execution input is not covered")
    return source_paths, changed


def _finalize_coverage_totals(
    scope_files: int, totals: Sequence[int], method: str
) -> dict[str, object]:
    total, covered, diff_total, diff_covered = totals
    if total and covered * 100 < total * 85:
        raise ContractError(
            "Total TypeScript line coverage is below 85%", code="NODE_TOTAL_COVERAGE_LOW"
        )
    if diff_total and diff_covered * 100 < diff_total * 90:
        raise ContractError(
            "Changed TypeScript line coverage is below 90%", code="NODE_DIFF_COVERAGE_LOW"
        )
    return {
        "scope_files": scope_files,
        "total": {"covered": covered, "executable": total, "threshold": 85},
        "changed": {
            "covered": diff_covered,
            "executable": diff_total,
            "threshold": 90,
            "applicability": "applicable" if diff_total else "not_applicable",
        },
        "method": method,
    }


def _accumulate_line_hits(
    statements: Mapping[str, object],
    hits: Mapping[str, object],
    lines: list[str],
    boundaries: dict[int, set[int]],
    deadline: float,
    expected: tuple[int, ...],
    changed_lines: tuple[int, ...],
    mismatch_message: str,
    *,
    strict_keys: bool = False,
) -> tuple[int, int, int, int]:
    line_hits: dict[int, int] = {}
    for identity, statement in statements.items():
        _check_deadline(deadline)
        if strict_keys and (not isinstance(identity, str) or not isinstance(statement, Mapping)):
            raise _coverage_invalid("Coverage statement is invalid")
        start = _source_range(statement, lines, boundaries, deadline)
        line_hits[start[0]] = max(line_hits.get(start[0], 0), _hit(hits[identity]))
    if set(line_hits) != set(expected):
        raise _coverage_invalid(mismatch_message)
    candidates = set(changed_lines) & set(expected)
    return (
        len(expected),
        sum(c > 0 for c in line_hits.values()),
        len(candidates),
        sum(line_hits[line] > 0 for line in candidates),
    )


def validate_node_line_coverage(
    reports: Mapping[str, object],
    *,
    tracked_sources: Mapping[str, bytes],
    changed_lines: Mapping[str, Sequence[int]],
    deleted_sources: Sequence[str],
    expected_executable_lines: Mapping[str, Sequence[int]],
) -> dict[str, object]:
    """Recompute Istanbul line coverage from complete, independently bound maps."""
    deadline = monotonic() + 30
    source_paths, changed = _prepare_coverage_scope(
        reports, tracked_sources, changed_lines, deleted_sources, expected_executable_lines
    )
    if set(reports) != set(source_paths) or set(expected_executable_lines) != set(source_paths):
        raise _coverage_invalid("Coverage and executable maps must include every tracked source")
    totals = [0, 0, 0, 0]
    for path in source_paths:
        _check_deadline(deadline)
        lines, boundaries = _source_lines(tracked_sources[path]), cast(dict[int, set[int]], {})
        expected = _line_numbers(expected_executable_lines[path], lines)
        report = reports[path]
        if not isinstance(report, Mapping) or report.get("path") != path:
            raise _coverage_invalid("Coverage source identity is invalid")
        for name in ("f", "b"):
            aux = report.get(name, {})
            if not isinstance(aux, Mapping):
                raise _coverage_invalid("Coverage auxiliary counters are invalid")
            for value in aux.values():
                counts = value if name == "b" else [value]
                if not isinstance(counts, list) or any(
                    type(c) is not int or not 0 <= c <= _MAX_HITS for c in counts
                ):
                    raise _coverage_invalid("Coverage auxiliary hit count is invalid")
        for name in ("fnMap", "branchMap"):
            _auxiliary_source_map(report.get(name, {}), name, lines, boundaries, deadline)
        statement_map, hits = report.get("statementMap"), report.get("s")
        if not isinstance(statement_map, Mapping) or not isinstance(hits, Mapping):
            raise _coverage_invalid("Coverage statement map is missing")
        if set(statement_map) != set(hits) or len(statement_map) > 1_000_000:
            raise _coverage_invalid("Coverage statement identities do not match")
        delta = _accumulate_line_hits(
            statement_map,
            hits,
            lines,
            boundaries,
            deadline,
            expected,
            changed.get(path, ()),
            "Coverage executable lines differ from the independent map",
            strict_keys=True,
        )
        totals = [a + b for a, b in zip(totals, delta)]
    _check_deadline(deadline)
    return _finalize_coverage_totals(len(source_paths), totals, COVERAGE_METHOD)


def _node_json(value: object) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (ValueError, TypeError, UnicodeError) as error:
        raise _coverage_invalid("Node input is not finite canonical JSON") from error


def _hit(value: object) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_HITS:
        raise _coverage_invalid("Istanbul count is not a bounded nonnegative integer")
    return value


def _istanbul_ids(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping) or len(value) > 1_000_000:
        raise _coverage_invalid("Istanbul map is missing or exceeds its item limit")
    for identity in value:
        if (
            not isinstance(identity, str)
            or not _DEC_ID.fullmatch(identity)
            or int(identity) > _MAX_HITS
        ):
            raise _coverage_invalid("Istanbul map identity is not canonical decimal")
    return cast(dict[str, Any], value)


def _implicit_else_key(
    item: object, lines: list[str], boundaries: dict[int, set[int]], deadline: float
) -> bytes:
    cert = _expect_map(item, {"parent", "locations", "type", "ast_start", "ast_end"})
    locations = cert["locations"]
    if (
        cert["type"] != "if"
        or not isinstance(locations, list)
        or len(locations) != 2
        or _node_json(locations[1]) != _ZERO_LOC
    ):
        raise _coverage_invalid("Implicit-else catalog has an invalid slot or type")
    _source_range(cert["parent"], lines, boundaries, deadline)
    _source_range(locations[0], lines, boundaries, deadline)
    start = _position(cert["ast_start"], lines, boundaries, deadline)
    end = _position(cert["ast_end"], lines, boundaries, deadline)
    parent = cert["parent"]
    if (
        _node_json(parent["start"]) != _node_json(cert["ast_start"])
        or parent["end"]["line"] != end[0]
        or end < start
    ):
        raise _coverage_invalid("Implicit-else original AST span differs")
    column = parent["end"]["column"]
    if column is not None and column != end[1]:
        text = lines[end[0] - 1].encode("utf-16-le")
        if column != end[1] + 1 or text[end[1] * 2 : column * 2] != b" \x00":
            raise _coverage_invalid("Implicit-else mapped end is not proved trivia")
    return _node_json({k: cert[k] for k in ("parent", "locations", "type")})


def validate_node_istanbul_line_coverage(
    reports: Mapping[str, object],
    *,
    tracked_sources: Mapping[str, bytes],
    changed_lines: Mapping[str, Sequence[int]],
    deleted_sources: Sequence[str],
    catalog: Mapping[str, object],
) -> dict[str, object]:
    """Validate the rev2 wire protocol against an independently produced domain."""
    deadline = monotonic() + 30
    if len(_node_json(reports)) > _MAX_JSON or len(_node_json(catalog)) > _MAX_JSON:
        raise _coverage_invalid("Istanbul JSON exceeds its byte limit")
    domain = _expect_map(catalog, {"kind", "producer", "transform", "typescript_parser", "files"})
    if (
        domain["kind"] != "independent-istanbul-zero-hit-domain-v1"
        or domain["producer"] != "@vitest/coverage-istanbul@4.1.10"
        or domain["transform"] != "vite@8.2.1-oxc-es2024"
        or domain["typescript_parser"] != "@babel/parser@7.29.12"
    ):
        raise _coverage_invalid("Independent Istanbul catalog contract is invalid")
    sources, changed = _prepare_coverage_scope(
        reports, tracked_sources, changed_lines, deleted_sources, domain["files"]
    )
    if set(domain["files"]) != set(sources) or not set(reports).issubset(sources):
        raise _coverage_invalid("Istanbul source inventories disagree")
    totals = [0, 0, 0, 0]
    for path in sources:
        _check_deadline(deadline)
        data = tracked_sources[path]
        lines, boundaries = _source_lines(data), cast(dict[int, set[int]], {})
        entry = domain["files"][path]
        if not isinstance(entry, Mapping):
            raise _coverage_invalid("Independent Istanbul source entry is invalid")
        empty = "empty_domain" in entry
        row = _expect_map(
            entry, {"sha256", "lines", "implicit_else"} | ({"empty_domain"} if empty else set())
        )
        if row["sha256"] != hashlib.sha256(data).hexdigest():
            raise _coverage_invalid("Independent Istanbul source bytes differ")
        expected, tuples = _line_numbers(row["lines"], lines), row["implicit_else"]
        if not isinstance(tuples, list) or len(tuples) > 1_000_000:
            raise _coverage_invalid("Implicit-else catalog must be a bounded array")
        allowed: set[bytes] = set()
        for item in tuples:
            key = _implicit_else_key(item, lines, boundaries, deadline)
            if key in allowed:
                raise _coverage_invalid("Implicit-else catalog contains a duplicate tuple")
            allowed.add(key)
        if empty:
            proof = _expect_map(row["empty_domain"], {"kind", "statements"})
            if (
                proof["kind"] != "named_source_reexports_only_v1"
                or type(proof["statements"]) is not int
                or not 0 < proof["statements"] <= MAX_PATHS
                or expected
                or tuples
            ):
                raise _coverage_invalid("Empty Istanbul source certificate is invalid")
        if path not in reports:
            if not empty:
                raise _coverage_invalid("Executable Istanbul source report is missing")
            continue
        report = _expect_map(reports[path], set("path statementMap fnMap branchMap s f b".split()))
        if report["path"] != path:
            raise _coverage_invalid("Istanbul source report identity differs")
        statements, hits = _istanbul_ids(report["statementMap"]), _istanbul_ids(report["s"])
        functions, function_hits = _istanbul_ids(report["fnMap"]), _istanbul_ids(report["f"])
        branches, branch_hits = _istanbul_ids(report["branchMap"]), _istanbul_ids(report["b"])
        if any(
            set(a) != set(b)
            for a, b in ((statements, hits), (functions, function_hits), (branches, branch_hits))
        ):
            raise _coverage_invalid("Istanbul counter and source-map identities disagree")
        if empty and any((statements, hits, functions, function_hits, branches, branch_hits)):
            raise _coverage_invalid("An empty source has executable Istanbul maps")
        for identity, raw_fn in functions.items():
            fn = _expect_map(raw_fn, {"decl", "loc", "name"})
            if not isinstance(fn["name"], str) or len(fn["name"]) > _MAX_JSON:
                raise _coverage_invalid("Istanbul function name is invalid")
            _source_range(fn["decl"], lines, boundaries, deadline)
            _source_range(fn["loc"], lines, boundaries, deadline)
            _hit(function_hits[identity])
        consumed: set[bytes] = set()
        for identity, raw_br in branches.items():
            br = _expect_map(raw_br, {"loc", "locations", "type"})
            locations, counts = br["locations"], branch_hits[identity]
            if (
                not isinstance(br["type"], str)
                or br["type"] not in _BRANCH_TYPES
                or not isinstance(locations, list)
                or not locations
                or not isinstance(counts, list)
                or len(counts) != len(locations)
                or len(counts) > 1_000_000
            ):
                raise _coverage_invalid(
                    "Istanbul branch type, locations or counter arity is invalid"
                )
            _source_range(br["loc"], lines, boundaries, deadline)
            for idx, location in enumerate(locations):
                _hit(counts[idx])
                if _node_json(location) == _ZERO_LOC:
                    key = _node_json(
                        {"parent": br["loc"], "locations": locations, "type": br["type"]}
                    )
                    if idx != 1 or key not in allowed or key in consumed:
                        raise _coverage_invalid("Istanbul implicit else is not uniquely certified")
                    consumed.add(key)
                else:
                    _source_range(location, lines, boundaries, deadline)
        if consumed != allowed:
            raise _coverage_invalid("Istanbul implicit-else catalog is incomplete or unused")
        delta = _accumulate_line_hits(
            statements,
            hits,
            lines,
            boundaries,
            deadline,
            expected,
            changed.get(path, ()),
            "Istanbul executable lines differ from the independent domain",
        )
        totals = [a + b for a, b in zip(totals, delta)]
    return _finalize_coverage_totals(len(sources), totals, COVERAGE_ISTANBUL_METHOD)


def _vitest_timing(number: object) -> float:
    if type(number) not in (int, float):
        raise _coverage_invalid("Vitest timing is not finite and nonnegative")
    try:
        value = float(cast(Any, number))
    except OverflowError as error:
        raise _coverage_invalid("Vitest timing exceeds its finite range") from error
    if not math.isfinite(value) or value < 0:
        raise _coverage_invalid("Vitest timing is not finite and nonnegative")
    return value


def validate_node_product_tests(
    report: Mapping[str, object],
    *,
    execution_root: Path,
    tracked_tests: Mapping[str, bytes],
    expected_coverage: Mapping[str, object],
) -> dict[str, object]:
    """Read the fixed full Vitest JSON protocol; process provenance is separate."""
    if len(_node_json(report)) > _MAX_JSON:
        raise _coverage_invalid("Vitest JSON exceeds its byte limit")
    value = _expect_map(report, _VITEST_REPORT_FIELDS)
    if value["success"] is not True or _node_json(value["coverageMap"]) != _node_json(
        expected_coverage
    ):
        raise _coverage_invalid("Vitest report failed or its same-run coverage differs")
    for name in _VITEST_REPORT_FIELDS:
        if name.startswith("num"):
            _hit(value[name])
    if (
        any(value[n] != 0 for n in _VITEST_ZERO)
        or not 0 < value["numTotalTestSuites"] == value["numPassedTestSuites"]
    ):
        raise _coverage_invalid("Vitest reports incomplete or failed suites/tests")
    _vitest_timing(value["startTime"])
    snapshot = _expect_map(value["snapshot"], _SNAP_FIELDS)
    for name, number in snapshot.items():
        if name not in {"didUpdate", "failure", "filesRemovedList", "uncheckedKeysByFile"}:
            _hit(number)
    if (
        snapshot["didUpdate"] is not False
        or snapshot["failure"] is not False
        or snapshot["filesRemovedList"] != []
        or snapshot["uncheckedKeysByFile"] != []
        or snapshot["matched"] != snapshot["total"]
        or any(snapshot[n] != 0 for n in _SNAP_ZERO)
    ):
        raise _coverage_invalid("Vitest snapshot results are incomplete or modified")
    paths = _sorted_scope_paths(tracked_tests)
    if any(not p.startswith("tests/local/") or not p.endswith(".test.ts") for p in paths):
        raise _coverage_invalid("Vitest expected test inventory is outside the fixed full suite")
    for path in paths:
        if not isinstance(tracked_tests[path], bytes):
            raise _coverage_invalid("Vitest test inventory requires bound source bytes")
    inventory = [{"file": p, "sha256": hashlib.sha256(tracked_tests[p]).hexdigest()} for p in paths]
    files = value["testResults"]
    if not isinstance(files, list) or not files or len(files) > MAX_PATHS:
        raise _coverage_invalid("Vitest file inventory is missing or too large")
    product_ancestors = {(f, a + " " + t): a for _, f, a, t in PRODUCT_TESTS}
    selected, found, assertion_count = dict.fromkeys(product_ancestors, 0), set(), 0
    for raw_file in files:
        file = _expect_map(raw_file, _FILE_FIELDS)
        if not isinstance(file["name"], str):
            raise _coverage_invalid("Vitest file name is invalid")
        absolute = Path(file["name"])
        if not absolute.is_absolute() or not absolute.is_relative_to(execution_root):
            raise _coverage_invalid("Vitest report contains a foreign file")
        path = _path(absolute.relative_to(execution_root).as_posix())
        if path not in tracked_tests or path in found:
            raise _coverage_invalid("Vitest report contains an unknown or duplicate file")
        found.add(path)
        if (
            file["status"] != "passed"
            or file["message"] != ""
            or _vitest_timing(file["endTime"]) < _vitest_timing(file["startTime"])
        ):
            raise _coverage_invalid("Vitest file did not completely pass")
        assertions = file["assertionResults"]
        if not isinstance(assertions, list) or len(assertions) > 1_000_000:
            raise _coverage_invalid("Vitest assertion inventory is invalid")
        for raw_case in assertions:
            case = _expect_map(raw_case, _CASE_FIELDS)
            ancestors, title = case["ancestorTitles"], case["title"]
            if (
                not isinstance(ancestors, list)
                or len(ancestors) > MAX_PATHS
                or not all(isinstance(t, str) and len(t) <= _MAX_JSON for t in ancestors)
                or not isinstance(title, str)
                or not title
                or len(title) > _MAX_JSON
                or case["fullName"] != " ".join([*ancestors, title])
                or case["status"] != "passed"
                or case["failureMessages"] != []
                or not isinstance(case["meta"], dict)
                or case["meta"] != {}
                or case["tags"] != []
            ):
                raise _coverage_invalid("Vitest assertion is malformed or did not pass")
            _vitest_timing(case["duration"])
            selector = (path, case["fullName"])
            if selector in selected:
                selected[selector] += 1
                if ancestors != [product_ancestors[selector]]:
                    raise _coverage_invalid("Vitest product tuple has a different ancestry")
            assertion_count += 1
            if assertion_count > 1_000_000:
                raise _coverage_invalid("Vitest assertion inventory exceeds its bound")
    if (
        found != set(paths)
        or any(c != 1 for c in selected.values())
        or value["numPassedTests"] != value["numTotalTests"]
        or value["numTotalTests"] != assertion_count
    ):
        raise _coverage_invalid("Vitest full suite or selected product inventory is incomplete")
    return {
        "inventory_sha256": hashlib.sha256(
            _node_json({"tests": inventory, "products": PRODUCT_TESTS})
        ).hexdigest(),
        **{
            kind: [
                {"file": f, "full_name": a + " " + t} for c, f, a, t in PRODUCT_TESTS if c == kind
            ]
            for kind in ("acceptance", "integration")
        },
        "file_count": len(files),
        "assertion_count": assertion_count,
        "suite_count": value["numTotalTestSuites"],
    }
