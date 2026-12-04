"""Exercise both coverage gates with real Git diffs and branch coverage data."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from coverage import Coverage

from tests._support import run_git

CHECKER = Path(__file__).resolve().parents[2] / "tools/ci/check_coverage.py"
DOMAINS = ("src/aiflow",)
MODULES = tuple(f"{d}/{n}" for d in DOMAINS for n in ("same.py", "nested/same.py"))
COLLECT_SCRIPT = """
import runpy, sys
from coverage import Coverage
c = Coverage(data_file=sys.argv[1], config_file=False, branch=True)
c.start()
try:
    for s in sys.argv[2:]:
        runpy.run_path(s)
finally:
    c.stop()
    c.save()
"""


def _env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if k != "PYTHONPATH" and not k.startswith(("COVERAGE_", "COV_CORE_", "GIT_"))
    }


def _commit(repo: Path, message: str) -> str:
    env = _env()
    run_git(repo, "add", ".", env=env)
    run_git(
        repo,
        "-c",
        "user.name=Coverage Tests",
        "-c",
        "user.email=coverage@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        message,
        env=env,
    )
    return run_git(repo, "rev-parse", "HEAD", env=env)


def _repository(tmp_path: Path) -> tuple[Path, Path, str]:
    repo = tmp_path / "r"
    repo.mkdir()
    run_git(repo, "init", "-b", "main", env=_env())
    src = (
        "".join(f"value_{i} = {i}\n" for i in range(40))
        + "\ndef choose(flag):\n    return 1 if flag else 0\n\nchoose(True)\nchoose(False)\n"
    )
    for rel in MODULES:
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src, encoding="utf-8")
    (repo / "pyproject.toml").write_text("[tool.coverage.report]\nomit = ['*']\n", encoding="utf-8")
    base = _commit(repo, "baseline")
    run_dir = tmp_path / "c"
    run_dir.mkdir()
    return repo, run_dir, base


def _collect_and_check(repo: Path, run_dir: Path, base: str) -> subprocess.CompletedProcess[str]:
    targets = [str(repo / rel) for rel in MODULES if (repo / rel).exists()]
    subprocess.run(
        [sys.executable, "-B", "-c", COLLECT_SCRIPT, str(run_dir / ".coverage"), *targets],
        cwd=repo,
        env=_env(),
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return subprocess.run(
        [sys.executable, "-B", str(CHECKER), "--run-dir", str(run_dir), "--base", base],
        cwd=repo,
        env=_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=110,
    )


def _total(repo: Path, run_dir: Path, domains: tuple[str, ...]) -> float:
    cov = Coverage(data_file=str(run_dir / ".coverage"), config_file=False)
    cov.load()
    return cov.report(
        morfs=[str(p) for d in domains for p in (repo / d).rglob("*.py")],
        include=[],
        omit=[],
        file=io.StringIO(),
    )


def _reported(repo: Path, report: Path) -> set[Path]:
    doc = ET.parse(report)
    return {
        (repo / (s.text or "") / el.attrib["filename"]).resolve()
        for s in doc.findall("./sources/source")
        for el in doc.findall(".//class")
    }


@pytest.mark.parametrize("change", ["documentation", "deletion"])
def test_coverage_gates_accept_no_added_measurable_lines(tmp_path: Path, change: str) -> None:
    repo, run_dir, base = _repository(tmp_path)
    if change == "documentation":
        (repo / "README.md").write_text("Documentation only.\n", encoding="utf-8")
    else:
        for d in DOMAINS:
            (repo / d / "nested/same.py").unlink()
    _commit(repo, change)
    res = _collect_and_check(repo, run_dir, base)
    assert res.returncode == 0, res.stdout + res.stderr
    assert run_git(repo, "status", "--porcelain", env=_env()) == ""
    assert _reported(repo, run_dir / "coverage-core.xml") == {
        p.resolve() for p in (repo / "src/aiflow").rglob("*.py")
    }


def test_coverage_gates_map_changed_top_level_and_nested_same_names(tmp_path: Path) -> None:
    repo, run_dir, base = _repository(tmp_path)
    for rel in MODULES:
        p = repo / rel
        p.write_text(p.read_text("utf-8") + "changed = choose(True)\n", encoding="utf-8")
    _commit(repo, "covered changes")
    res = _collect_and_check(repo, run_dir, base)
    assert res.returncode == 0, res.stdout + res.stderr
    assert _reported(repo, run_dir / "coverage-core.xml") == {
        (repo / "src/aiflow" / n).resolve() for n in ("same.py", "nested/same.py")
    }


@pytest.mark.parametrize("with_doc_only", [True, False])
def test_coverage_gates_fail_total_with_unexecuted_source(
    tmp_path: Path, with_doc_only: bool
) -> None:
    repo, run_dir, base = _repository(tmp_path)
    unexec = repo / "src/aiflow/unexecuted.py"
    unexec.write_text("".join(f"missed_{i} = {i}\n" for i in range(25)), encoding="utf-8")
    if with_doc_only:
        base = _commit(repo, "baseline unexecuted")
        (repo / "README.md").write_text("Doc.\n", encoding="utf-8")
        _commit(repo, "doc only")
    else:
        _commit(repo, "add unexecuted")
    res = _collect_and_check(repo, run_dir, base)
    assert _total(repo, run_dir, DOMAINS) < 85 and res.returncode == 1, res.stdout + res.stderr
    assert "total coverage is below 85 percent" in res.stderr
    if with_doc_only:
        assert res.stdout.count("No lines with coverage information in this diff.") == 1
    else:
        assert (
            unexec.resolve() in _reported(repo, run_dir / "coverage-core.xml")
            and "Coverage: 0%" in res.stdout
        )


@pytest.mark.parametrize("relative", MODULES)
def test_coverage_gates_fail_each_changed_file_with_passing_totals(
    tmp_path: Path, relative: str
) -> None:
    repo, run_dir, base = _repository(tmp_path)
    p = repo / relative
    p.write_text(
        p.read_text("utf-8")
        + "\ndef not_called(flag):\n    if flag:\n        return 1\n    return 0\n",
        encoding="utf-8",
    )
    _commit(repo, "add uncovered function")
    res = _collect_and_check(repo, run_dir, base)
    assert _total(repo, run_dir, DOMAINS) >= 85 and res.returncode == 1
    assert (
        "total coverage is below 85 percent" not in res.stderr
        and relative in res.stdout
        and "Coverage: 25%" in res.stdout
    )


@pytest.mark.parametrize("hidden", [".unexecuted.py", ".hidden/unexecuted.py"])
def test_coverage_gates_reject_uncovered_hidden_changes(tmp_path: Path, hidden: str) -> None:
    repo, run_dir, base = _repository(tmp_path)
    rel = f"src/aiflow/{hidden}"
    unexec = repo / rel
    unexec.parent.mkdir(parents=True, exist_ok=True)
    unexec.write_text("".join(f"missed_{i} = {i}\n" for i in range(4)), encoding="utf-8")
    _commit(repo, "add hidden")
    res = _collect_and_check(repo, run_dir, base)
    assert _total(repo, run_dir, DOMAINS) >= 85
    report = run_dir / "coverage-core.xml"
    assert unexec.resolve() in _reported(repo, report)
    lines = next(
        el
        for el in ET.parse(report).findall(".//class")
        if el.attrib["filename"].replace("\\", "/").endswith(rel)
    ).findall("./lines/line")
    assert len(lines) == 4 and {ln.attrib["hits"] for ln in lines} == {"0"}
    assert (
        res.returncode == 1
        and "total coverage is below 85 percent" not in res.stderr
        and rel in res.stdout
        and "Coverage: 0%" in res.stdout
    )
