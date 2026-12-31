"""Exercise coverage gates with real Git diffs and branch coverage data."""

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
COLLECT_SCRIPT = (
    "import runpy, sys\nfrom coverage import Coverage\n"
    "c = Coverage(data_file=sys.argv[1], config_file=False, branch=True)\nc.start()\n"
    "try:\n for s in sys.argv[2:]: runpy.run_path(s)\n"
    "finally:\n c.stop()\n c.save()\n"
)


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
    repo.mkdir(parents=True)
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
    assert res.returncode == 0 and run_git(repo, "status", "--porcelain", env=_env()) == ""
    assert _reported(repo, run_dir / "coverage-core.xml") == {
        p.resolve() for p in (repo / "src/aiflow").rglob("*.py")
    }


@pytest.mark.parametrize("flag,hits,expected", [(True, 1, 1), (False, 2, 0)])
def test_branch_gate_when_total_and_diff_pass(
    tmp_path: Path, flag: bool, hits: int, expected: int
) -> None:
    repo, run_dir, _ = _repository(tmp_path)
    module = repo / MODULES[0]
    source = "def choose(flag):\n    if flag:\n        return 1\n    return 0\n\nchoose(True)\n"
    module.write_text(source, encoding="utf-8")
    base = _commit(repo, "define two branch exits before the diff")
    module.write_text(source + f"observed = choose({flag})\n", encoding="utf-8")
    _commit(repo, "execute the added line")

    core = _collect_and_check(repo, run_dir, base)
    portable = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "aiflow.coverage_check",
            "--run-dir",
            str(run_dir),
            "--base",
            base,
            "--source",
            DOMAINS[0],
        ],
        cwd=repo,
        env={**_env(), "PYTHONPATH": str(CHECKER.parents[2] / "src")},
        capture_output=True,
        text=True,
        check=False,
        timeout=110,
    )
    for name, result in (("core", core), ("target", portable)):
        counts = ET.parse(run_dir / f"coverage-{name}.xml").getroot().attrib
        assert (int(counts["branches-covered"]), int(counts["branches-valid"])) == (hits, 2)
        assert (int(counts["lines-covered"]) + hits) / (int(counts["lines-valid"]) + 2) >= 0.85
        assert MODULES[0] in result.stdout and "Coverage: 100%" in result.stdout
        assert result.returncode == expected, result.stderr
        if expected:
            assert f"{name}: branch coverage is below 85 percent (1/2)" in result.stderr
    assert run_git(repo, "status", "--porcelain", env=_env()) == ""


def test_coverage_gates_map_changed_and_fail_thresholds(tmp_path: Path) -> None:
    repo, run_dir, base = _repository(tmp_path)
    for rel in MODULES:
        p = repo / rel
        p.write_text(p.read_text("utf-8") + "changed = choose(True)\n", encoding="utf-8")
    _commit(repo, "covered changes")
    assert _collect_and_check(repo, run_dir, base).returncode == 0

    repo2, run_dir2, _ = _repository(tmp_path / "low-total")
    (repo2 / "src/aiflow/unexecuted.py").write_text(
        "".join(f"missed_{i} = {i}\n" for i in range(25)), encoding="utf-8"
    )
    base2 = _commit(repo2, "add unexecuted")
    assert _collect_and_check(repo2, run_dir2, base2).returncode == 1

    cov = Coverage(data_file=str(run_dir2 / ".coverage"), config_file=False)
    cov.load()
    assert (
        cov.report(
            morfs=[str(p) for p in (repo2 / "src/aiflow").rglob("*.py")],
            include=[],
            omit=[],
            file=io.StringIO(),
        )
        < 85
    )

    repo3, run_dir3, base3 = _repository(tmp_path / "diff-fail")
    p3 = repo3 / MODULES[1]
    p3.write_text(
        p3.read_text("utf-8") + "\ndef not_called(flag):\n    return 1 if flag else 0\n",
        encoding="utf-8",
    )
    _commit(repo3, "add uncovered function")
    res3 = _collect_and_check(repo3, run_dir3, base3)
    assert (
        res3.returncode == 1
        and "total coverage is below 85 percent" not in res3.stderr
        and MODULES[1] in res3.stdout
    )

    repo4, run_dir4, base4 = _repository(tmp_path / "hidden-fail")
    unexec = repo4 / "src/aiflow/.hidden/unexecuted.py"
    unexec.parent.mkdir(parents=True)
    unexec.write_text("".join(f"missed_{i} = {i}\n" for i in range(4)), encoding="utf-8")
    _commit(repo4, "add hidden")
    res4 = _collect_and_check(repo4, run_dir4, base4)
    assert (
        res4.returncode == 1
        and unexec.resolve() in _reported(repo4, run_dir4 / "coverage-core.xml")
        and "Coverage: 0%" in res4.stdout
    )
