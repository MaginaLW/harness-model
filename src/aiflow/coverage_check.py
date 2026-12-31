"""Reusable branch and diff coverage gate for AI Flow Python verification."""

from __future__ import annotations

import argparse
import math
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

DEFAULT_DOMAINS: tuple[tuple[str, str], ...] = (("core", "src/aiflow"),)
_MIN_COVERAGE = 85
_BASE_SHA_RE = re.compile(r"[0-9a-f]{40}")
_DOMAIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def _req(ok: bool, msg: str) -> None:
    if not ok:
        raise ValueError(msg)


def validate_source_domain(source: str) -> str:
    """Validate a clean repository-relative POSIX directory path."""
    ok_f = (
        isinstance(source, str)
        and bool(source)
        and not source.startswith("/")
        and not source.endswith("/")
    )
    _req(ok_f, "source domain must be a non-empty relative POSIX path")
    bad_ch = (
        "\\" in source
        or ":" in source
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in source)
    )
    _req(not bad_ch, "source domain contains invalid characters")
    segs = source.split("/")
    _req(
        not any(s in {"", ".", ".."} for s in segs), "source domain contains invalid path segments"
    )
    return source


def _validate_domains(domains: Sequence[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    _req(bool(domains), "at least one coverage domain is required")
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for name, rel in domains:
        _req(_DOMAIN_RE.fullmatch(name) is not None, f"{name}: coverage domain name is invalid")
        _req(name not in seen, f"{name}: duplicate coverage domain name")
        seen.add(name)
        out.append((name, validate_source_domain(rel)))
    return tuple(out)


def _branch_counts(xml: Path, name: str) -> tuple[int, int]:
    """Use exact domain counts because coverage.py rounds the XML branch-rate."""
    root = ET.parse(xml).getroot()
    _req(root.tag == "coverage", f"{name}: expected a coverage report")
    covered = root.get("branches-covered", "")
    valid = root.get("branches-valid", "")
    _req(
        all(re.fullmatch(r"[0-9]+", value) for value in (covered, valid)),
        f"{name}: missing or invalid branch counts",
    )
    hits, possible = int(covered), int(valid)
    _req(hits <= possible, f"{name}: covered branches exceed valid branches")
    return hits, possible


def check_coverage(
    repository: Path,
    run_dir: Path,
    base: str,
    *,
    domains: Sequence[tuple[str, str]] = DEFAULT_DOMAINS,
    coverage_factory: Callable[..., Any] | None = None,
    run_subprocess: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> int:
    """Enforce total, branch and changed-line coverage independently per domain."""
    _req(
        _BASE_SHA_RE.fullmatch(base) is not None, "base must be a complete lowercase Git commit SHA"
    )
    validated = _validate_domains(domains)
    repo, rdir = repository.resolve(), run_dir.resolve()
    _req(Path.cwd().resolve() == repo, "coverage checks must run from the repository root")
    data_file = rdir / ".coverage"
    _req(rdir.is_dir() and data_file.is_file(), "coverage database is missing")
    if coverage_factory is None:
        from coverage import Coverage

        coverage_factory = Coverage
    run_sub = run_subprocess or subprocess.run
    cov = coverage_factory(data_file=str(data_file), config_file=False)
    cov.load()
    data = cov.get_data()
    measured = {(repo / fn).resolve() for fn in data.measured_files()}
    _req(bool(measured) and data.has_arcs(), "nonempty branch coverage data is required")
    inventories: dict[str, list[str]] = {}
    for name, rel in validated:
        dom = (repo / rel).resolve()
        _req(dom != repo and dom.is_relative_to(repo), f"{name}: source domain escapes repository")
        files = sorted(p.resolve() for p in dom.rglob("*.py") if p.is_file())
        ok_i = bool(files) and all(p.is_relative_to(dom) and p.is_relative_to(repo) for p in files)
        _req(ok_i, f"{name}: source inventory is empty or escapes its domain")
        _req(bool(measured.intersection(files)), f"{name}: no measured source files")
        inventories[name] = [str(p) for p in files]
    failed = False
    for name, _ in validated:
        print(f"Coverage domain: {name}", flush=True)
        total = cov.report(morfs=inventories[name], include=[], omit=[], ignore_errors=False)
        if not math.isfinite(total) or total < _MIN_COVERAGE:
            print(f"{name}: total coverage is below {_MIN_COVERAGE} percent", file=sys.stderr)
            failed = True
        xml = rdir / f"coverage-{name}.xml"
        _req(xml.resolve().parent == rdir, "coverage report path escapes the run directory")
        cov.xml_report(
            morfs=inventories[name], outfile=str(xml), include=[], omit=[], ignore_errors=False
        )
        covered, valid = _branch_counts(xml, name)
        # A branch-enabled domain with no possible branches (0/0) satisfies this check.
        if covered * 100 < valid * _MIN_COVERAGE:
            print(
                f"{name}: branch coverage is below {_MIN_COVERAGE} percent ({covered}/{valid})",
                file=sys.stderr,
            )
            failed = True
        cmd = [
            sys.executable,
            "-m",
            "diff_cover.diff_cover_tool",
            str(xml),
            "--compare-branch",
            base,
            "--fail-under=90",
        ]
        failed = (
            run_sub(cmd, cwd=repo, shell=False, check=False, timeout=45).returncode != 0 or failed
        )
    return int(failed)


def _domains_from_sources(sources: Sequence[str] | None) -> tuple[tuple[str, str], ...]:
    if not sources:
        return DEFAULT_DOMAINS
    uniq = tuple(dict.fromkeys(validate_source_domain(s) for s in sources))
    return (
        (("target", uniq[0]),)
        if len(uniq) == 1
        else tuple((f"target-{i}", s) for i, s in enumerate(uniq, 1))
    )


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument("--base", required=True)
    p.add_argument("--source", action="append", default=[])
    args = p.parse_args(argv)
    try:
        return check_coverage(
            Path.cwd().resolve(),
            args.run_dir,
            args.base,
            domains=_domains_from_sources(args.source),
        )
    except Exception as err:
        print(f"Coverage check failed: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
