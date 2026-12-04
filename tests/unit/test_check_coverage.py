"""Independent coverage gates, fixed commands, and fail-closed inputs."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from coverage import Coverage, CoverageData

from tools.ci import check_coverage as checker

BASE = "a" * 40


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repository"
    path = repo / "src/aiflow/example.py"
    path.parent.mkdir(parents=True)
    path.write_text("value = 1\n", encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / ".coverage").write_bytes(b"fixture")
    cov = Mock()
    cov.get_data.return_value.measured_files.return_value = {str(path.resolve())}
    cov.get_data.return_value.has_arcs.return_value = True
    cov.report.side_effect = [100.0]
    factory = Mock(return_value=cov)
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(checker, "Coverage", factory)
    monkeypatch.setattr(checker.subprocess, "run", run)
    monkeypatch.chdir(repo)
    return repo, run_dir, cov, factory, run


def test_fixed_domain_includes_unmeasured_nested_files_and_resolves_relative(setup) -> None:
    repo, run_dir, cov, factory, run = setup
    unmeasured = repo / "src/aiflow/nested/unimported.py"
    unmeasured.parent.mkdir()
    unmeasured.write_text("not_executed = 1\n", encoding="utf-8")

    assert checker.check_coverage(repo, run_dir, BASE) == 0
    factory.assert_called_once_with(data_file=str(run_dir / ".coverage"), config_file=False)
    cov.load.assert_called_once_with()
    assert checker.DOMAINS == (("core", "src/aiflow"),)
    expected = sorted(str(p.resolve()) for p in (repo / "src/aiflow").rglob("*.py"))
    kw = {"morfs": expected, "include": [], "omit": [], "ignore_errors": False}
    assert cov.report.call_args_list[0].kwargs == kw
    xml = run_dir / "coverage-core.xml"
    assert cov.xml_report.call_args_list[0].kwargs == {**kw, "outfile": str(xml)}
    assert run.call_args_list[0].args == (
        [
            sys.executable,
            "-m",
            "diff_cover.diff_cover_tool",
            str(xml),
            "--compare-branch",
            BASE,
            "--fail-under=90",
        ],
    )
    assert run.call_args_list[0].kwargs == {
        "cwd": repo.resolve(),
        "shell": False,
        "check": False,
        "timeout": 45,
    }

    cov.report.side_effect = [100.0]
    cov.get_data.return_value.measured_files.return_value = {"src/aiflow/example.py"}
    assert checker.check_coverage(repo, run_dir, BASE) == 0


@pytest.mark.parametrize(
    "total,rc,expected",
    [
        (85.0, 0, 0),
        (84.9999999, 0, 1),
        (float("nan"), 0, 1),
        (float("inf"), 0, 1),
        (100.0, 1, 1),
        (100.0, 2, 1),
    ],
)
def test_thresholds_and_diff_rc_fail_closed(setup, total: float, rc: int, expected: int) -> None:
    repo, run_dir, cov, _, run = setup
    cov.report.side_effect = [total]
    run.side_effect = [subprocess.CompletedProcess([], rc)]
    assert checker.check_coverage(repo, run_dir, BASE) == expected
    assert cov.report.call_count == run.call_count == 1


@pytest.mark.parametrize("base", ["main", "a" * 39, "A" * 40, "g" * 40, "--help", ""])
def test_non_commit_base_rejected(setup, base: str) -> None:
    repo, run_dir, _, factory, run = setup
    with pytest.raises(ValueError, match="complete lowercase Git commit SHA"):
        checker.check_coverage(repo, run_dir, base)
    factory.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize("missing", ["directory", "database"])
def test_missing_database_fails(setup, missing: str) -> None:
    repo, run_dir, _, factory, run = setup
    (run_dir / ".coverage").unlink()
    if missing == "directory":
        run_dir.rmdir()
    with pytest.raises(ValueError, match="database is missing"):
        checker.check_coverage(repo, run_dir, BASE)
    factory.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize(
    ("kind", "pattern"),
    [
        ("empty", "branch coverage|no measured source"),
        ("statement_only", "branch coverage"),
        ("unmeasured_core", "no measured source"),
        ("no_inventory", "inventory is empty"),
    ],
)
def test_invalid_measurements_and_inventory_fail(setup, kind: str, pattern: str) -> None:
    repo, run_dir, cov, _, run = setup
    data = cov.get_data.return_value
    if kind == "empty":
        data.measured_files.return_value = set()
    elif kind == "statement_only":
        data.has_arcs.return_value = False
    elif kind == "unmeasured_core":
        data.measured_files.return_value = {str(repo / "tests/example_test.py")}
    else:
        (repo / "src/aiflow/example.py").unlink()
    with pytest.raises(ValueError, match=pattern):
        checker.check_coverage(repo, run_dir, BASE)
    cov.report.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize(
    ("attr", "exc"),
    [
        ("load", ValueError("invalid database")),
        ("report", OSError("unreadable")),
        ("xml_report", OSError("report unavailable")),
        ("run_fn", FileNotFoundError("tool unavailable")),
        ("run_fn", subprocess.TimeoutExpired("diff-cover", 45)),
        ("report", RuntimeError("unexpected")),
    ],
)
def test_cli_fails_closed_on_errors(setup, capsys, attr: str, exc: BaseException) -> None:
    _, run_dir, cov, _, run = setup
    setattr(run if attr == "run_fn" else getattr(cov, attr), "side_effect", exc)
    assert checker.main(["--run-dir", str(run_dir), "--base", BASE]) == 1
    assert "Coverage check failed:" in capsys.readouterr().err


def test_wrong_cwd_and_threshold_override(setup, monkeypatch) -> None:
    repo, run_dir, _, factory, _ = setup
    monkeypatch.chdir(repo.parent)
    with pytest.raises(ValueError, match="repository root"):
        checker.check_coverage(repo, run_dir, BASE)
    factory.assert_not_called()
    monkeypatch.chdir(repo)

    with pytest.raises(SystemExit) as err:
        checker.main(["--run-dir", str(run_dir), "--base", BASE, "--fail-under", "0"])
    assert err.value.code == 2


@pytest.mark.parametrize("kind", ["invalid", "statement_only"])
def test_real_database_rejection_preserves_input(setup, monkeypatch, capsys, kind: str) -> None:
    repo, run_dir, _, _, run = setup
    data_file = run_dir / ".coverage"
    if kind == "statement_only":
        data_file.unlink()
        data = CoverageData(basename=str(data_file))
        data.add_lines({str(repo / "src/aiflow/example.py"): {1}})
        data.write()
    original = data_file.read_bytes()
    monkeypatch.setattr(checker, "Coverage", Coverage)
    assert checker.main(["--run-dir", str(run_dir), "--base", BASE]) == 1
    assert "Coverage check failed:" in capsys.readouterr().err
    assert data_file.read_bytes() == original and not list(run_dir.glob("*.xml"))
    run.assert_not_called()
