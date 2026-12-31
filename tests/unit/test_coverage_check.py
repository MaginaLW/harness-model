"""Unit tests for reusable portable Python branch and diff coverage checks."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from coverage import Coverage, CoverageData

from aiflow import coverage_check

BASE = "a" * 40


def _setup_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source_rel: str = "src/sample_pkg",
    report: str = '<coverage branches-covered="0" branches-valid="0"/>',
) -> tuple[Path, Path, Mock, Mock, Mock]:
    repo = tmp_path / "repository"
    path = repo / source_rel / "module.py"
    path.parent.mkdir(parents=True)
    path.write_text("value = 1\n", encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / ".coverage").write_bytes(b"fixture")
    cov = Mock()
    cov.get_data.return_value.measured_files.return_value = {str(path.resolve())}
    cov.get_data.return_value.has_arcs.return_value = True
    cov.report.side_effect = [100.0]
    cov.xml_report.side_effect = lambda *, outfile, **_: Path(outfile).write_text(
        report, encoding="utf-8"
    )
    monkeypatch.chdir(repo)
    return (
        repo,
        run_dir,
        cov,
        Mock(return_value=cov),
        Mock(return_value=subprocess.CompletedProcess([], 0)),
    )


def _chk(
    repo: Path,
    run_dir: Path,
    base: str,
    factory: Mock,
    run: Mock,
    domains: tuple[tuple[str, str], ...] = (("target", "src/sample_pkg"),),
) -> int:
    return coverage_check.check_coverage(
        repo, run_dir, base, domains=domains, coverage_factory=factory, run_subprocess=run
    )


def test_validate_source_domain_and_lazy_import() -> None:
    for src in ("src/aiflow", "src/sample_pkg", "pkg", ".hidden_src"):
        assert coverage_check.validate_source_domain(src) == src
    for bad in (
        "",
        "/src/aiflow",
        "src/aiflow/",
        ".",
        "../src",
        "src/../pkg",
        r"src\pkg",
        "C:/src/pkg",
        "src pkg",
        "src\x00pkg",
    ):
        with pytest.raises(ValueError):
            coverage_check.validate_source_domain(bad)
    code = (
        "import sys; sys.modules['coverage'] = None; import aiflow.coverage_check as m; "
        "assert m.validate_source_domain('src/pkg') == 'src/pkg'"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
    assert (
        subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        ).returncode
        == 0
    )


@pytest.mark.parametrize(
    "total,diff_rc,expected", [(85.0, 0, 0), (84.99, 0, 1), (float("nan"), 0, 1), (95.0, 1, 1)]
)
def test_check_coverage_thresholds_and_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, total: float, diff_rc: int, expected: int
) -> None:
    repo, run_dir, cov, factory, run = _setup_repo(tmp_path, monkeypatch)
    cov.report.side_effect = [total]
    run.side_effect = [subprocess.CompletedProcess([], diff_rc)]
    assert _chk(repo, run_dir, BASE, factory, run) == expected
    if expected == 0:
        assert cov.xml_report.call_args_list[0].kwargs["outfile"] == str(
            run_dir.resolve() / "coverage-target.xml"
        )


@pytest.mark.parametrize(
    "covered,valid,expected", [(0, 0, 0), (17, 20, 0), (84999, 100000, 1), (0, 2, 1)]
)
def test_branch_floor_uses_exact_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, covered: int, valid: int, expected: int
) -> None:
    report = f'<coverage branches-covered="{covered}" branches-valid="{valid}" branch-rate="0.85"/>'
    repo, run_dir, _, factory, run = _setup_repo(tmp_path, monkeypatch, report=report)
    assert _chk(repo, run_dir, BASE, factory, run) == expected
    run.assert_called_once()


@pytest.mark.parametrize(
    "report",
    [
        "<coverage",
        '<other branches-covered="2" branches-valid="2"/>',
        '<coverage branches-covered="0"/>',
        '<coverage branches-valid="0"/>',
        '<coverage branches-covered="-1" branches-valid="2"/>',
        '<coverage branches-covered="1" branches-valid="1.0"/>',
        '<coverage branches-covered="０" branches-valid="0"/>',
        '<coverage branches-covered="1" branches-valid="0"/>',
    ],
)
def test_invalid_branch_report_blocks_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, run_dir, _, factory, run = _setup_repo(tmp_path, monkeypatch, report=report)
    monkeypatch.setattr("coverage.Coverage", factory)
    monkeypatch.setattr(subprocess, "run", run)
    args = ["--run-dir", str(run_dir), "--base", BASE, "--source", "src/sample_pkg"]
    assert coverage_check.main(args) == 1
    assert "Coverage check failed:" in capsys.readouterr().err
    run.assert_not_called()


def test_branch_failure_is_per_domain_and_keeps_checking_diffs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, run_dir, cov, factory, run = _setup_repo(tmp_path, monkeypatch)
    other = repo / "src/other/module.py"
    other.parent.mkdir()
    other.write_text("value = 2\n", encoding="utf-8")
    cov.get_data.return_value.measured_files.return_value.add(str(other))
    cov.report.side_effect = [99.0, 100.0]

    def write_report(*, outfile: str, **_: object) -> None:
        covered, valid = (1, 2) if Path(outfile).name == "coverage-first.xml" else (100, 100)
        Path(outfile).write_text(
            f'<coverage branches-covered="{covered}" branches-valid="{valid}"/>', encoding="utf-8"
        )

    cov.xml_report.side_effect = write_report
    domains = (("first", "src/sample_pkg"), ("second", "src/other"))
    assert _chk(repo, run_dir, BASE, factory, run, domains) == 1
    assert capsys.readouterr().err.splitlines() == [
        "first: branch coverage is below 85 percent (1/2)"
    ]
    assert [Path(call.args[0][3]).name for call in run.call_args_list] == [
        "coverage-first.xml",
        "coverage-second.xml",
    ]


def test_check_coverage_rejects_invalid_inputs_and_measurements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, run_dir, cov, factory, run = _setup_repo(tmp_path, monkeypatch)
    for base in ("main", "a" * 39, "A" * 40, ""):
        with pytest.raises(ValueError, match="complete lowercase Git commit SHA"):
            _chk(repo, run_dir, base, factory, run)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="repository root"):
        _chk(repo, run_dir, BASE, factory, run)
    monkeypatch.chdir(repo)

    for domains, msg in [
        ((), "at least one"),
        ((("../escape", "src/sample_pkg"),), "domain name is invalid"),
        ((("t", "src/a"), ("t", "src/b")), "duplicate coverage domain"),
    ]:
        with pytest.raises(ValueError, match=msg):
            _chk(repo, run_dir, BASE, factory, run, domains=domains)

    data = cov.get_data.return_value
    for fn, msg in [
        (lambda: setattr(data.has_arcs, "return_value", False), "branch coverage"),
        (
            lambda: (
                setattr(data.has_arcs, "return_value", True),
                setattr(data.measured_files, "return_value", set()),
            ),
            "branch coverage",
        ),
        (
            lambda: setattr(
                data.measured_files, "return_value", {str((repo / "tests/test_other.py").resolve())}
            ),
            "no measured source files",
        ),
        (lambda: (repo / "src/sample_pkg/module.py").unlink(), "inventory is empty"),
    ]:
        fn()
        with pytest.raises(ValueError, match=msg):
            _chk(repo, run_dir, BASE, factory, run)

    (run_dir / ".coverage").unlink()
    with pytest.raises(ValueError, match="database is missing"):
        _chk(repo, run_dir, BASE, factory, run)

    r2, rd2, _, _, _ = _setup_repo(tmp_path / "nonbranch", monkeypatch, source_rel="src/aiflow")
    df = rd2 / ".coverage"
    df.unlink()
    d2 = CoverageData(basename=str(df))
    d2.add_lines({str(r2 / "src/aiflow/module.py"): {1}})
    d2.write()
    assert (
        coverage_check.main(["--run-dir", str(rd2), "--base", BASE]) == 1
        and "Coverage check failed:" in capsys.readouterr().err
    )


def test_check_coverage_real_branch_database_and_cli_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repository"
    for name, body in [
        ("src/pkg_a", "def f(x: bool) -> int:\n    return 1 if x else 0\n"),
        ("src/pkg_b", "def g(x: bool) -> int:\n    return 2 if x else 3\n"),
    ]:
        (repo / name).mkdir(parents=True)
        (repo / name / "__init__.py").write_text(body, encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    cov = Coverage(data_file=str(run_dir / ".coverage"), config_file=False, branch=True)
    cov.start()
    for p, fn in [(repo / "src/pkg_a/__init__.py", "f"), (repo / "src/pkg_b/__init__.py", "g")]:
        ns: dict[str, object] = {}
        exec(compile(p.read_text("utf-8"), str(p), "exec"), ns)
        ns[fn](True)  # type: ignore[operator]
        ns[fn](False)  # type: ignore[operator]
    cov.stop()
    cov.save()

    monkeypatch.chdir(repo)
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    assert (
        coverage_check.main(
            [
                "--run-dir",
                str(run_dir),
                "--base",
                BASE,
                "--source",
                "src/pkg_a",
                "--source",
                "src/pkg_b",
                "--source",
                "src/pkg_a",
            ]
        )
        == 0
    )
    assert (
        (run_dir / "coverage-target-1.xml").is_file()
        and (run_dir / "coverage-target-2.xml").is_file()
        and run.call_count == 2
    )
    assert (
        coverage_check.main(["--run-dir", str(run_dir), "--base", BASE, "--source", "src/pkg_a"])
        == 0
    )
    assert (run_dir / "coverage-target.xml").is_file() and run.call_count == 3

    with pytest.raises(SystemExit) as err:
        coverage_check.main(["--run-dir", str(run_dir), "--base", BASE, "--fail-under", "0"])
    assert err.value.code == 2
    assert (
        coverage_check.main(["--run-dir", str(run_dir), "--base", BASE, "--source", "../outside"])
        == 1
    )
    assert "Coverage check failed:" in capsys.readouterr().err
