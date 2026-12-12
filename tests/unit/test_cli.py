"""Regression tests for the root aiflow command."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from importlib.metadata import metadata, version
from pathlib import Path

import pytest

import aiflow
from aiflow import cli


def test_help_version_metadata_and_retired_args(
    run_aiflow: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    root = run_aiflow("--help")
    ver = run_aiflow("--version")
    vhelp = run_aiflow("verify", "--help")
    assert root.returncode == ver.returncode == vhelp.returncode == 0
    assert "Auditable AI code collaboration CLI" in root.stdout and "observe" in root.stdout
    assert "external-review" not in root.stdout and "--pytest-temp-root" not in vhelp.stdout
    assert "--finalize" in vhelp.stdout and ver.stdout == "aiflow 0.6.0\n"
    assert version("aiflow") == aiflow.__version__ == "0.6.0"
    meta = metadata("aiflow")
    assert meta["License-Expression"] == "MIT" and meta.get_all("License-File") == ["LICENSE"]


@pytest.mark.parametrize(
    "arguments",
    [
        ("--definitely-unknown",),
        ("external-review",),
        ("verify", "TASK-0001", "--pytest-temp-root", "x"),
    ],
)
def test_unknown_or_retired_arguments_use_argparse_error_contract(
    run_aiflow: Callable[..., subprocess.CompletedProcess[str]], arguments: tuple[str, ...]
) -> None:
    res = run_aiflow(*arguments)
    assert res.returncode == 2 and "usage:" in res.stderr and "error:" in res.stderr
    assert "Traceback" not in res.stdout + res.stderr


def test_help_grouping_lifecycle_order_and_init_subcommand_descriptions(
    run_aiflow: Callable[..., subprocess.CompletedProcess[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    root = run_aiflow("--help")
    init = run_aiflow("init", "--help")
    assert root.returncode == init.returncode == 0
    assert 0 <= root.stdout.find("classify") < root.stdout.find("close")
    for band in ("Lifecycle", "Review & Governance", "Read-Only Inspect", "Cross-Repo Init"):
        assert band in root.stdout
    init_lines = init.stdout.splitlines()
    for subcmd, expected_desc in (
        ("inspect", "inspect repo layout and existing .ai/ state"),
        ("preview", "render a read-only initialization preview plan"),
        ("migration-plan", "plan migration from unmanaged .ai/ files"),
        ("apply", "apply a reviewed preview and policy-review pair"),
        ("render-python-policy", "render portable Python coverage/CI policy files"),
        ("install", "one-step install of .ai/, AGENTS, CI (recommended)"),
        ("upgrade", "non-destructively upgrade .ai/ files (recommended)"),
        ("uninstall", "cleanly remove managed aiflow setup (recommended)"),
    ):
        assert any(expected_desc in line for line in init_lines), (subcmd, init.stdout)
        if subcmd != "render-python-policy":
            assert any(subcmd in line and expected_desc in line for line in init_lines), (
                subcmd,
                init.stdout,
            )


def test_codex_help_lists_render_and_check_and_epilog(
    run_aiflow: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    root = run_aiflow("--help")
    codex_help = run_aiflow("codex", "--help")
    assert root.returncode == codex_help.returncode == 0
    assert "Codex Prep" in root.stdout
    assert "codex (render, check, activate, rollback)" in root.stdout
    assert "render" in codex_help.stdout
    assert "check" in codex_help.stdout
    assert "activate" in codex_help.stdout
    assert "rollback" in codex_help.stdout


def test_codex_cli_dispatch_in_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import shutil

    repo_root = Path(__file__).resolve().parents[2]
    monkeypatch.chdir(repo_root)

    assert cli.main(["codex", "render", "--dry-run", "--format", "json"]) == 0
    dry_json = json.loads(capsys.readouterr().out)
    assert dry_json["activation_status"] == "prepared_only_not_activated"

    assert cli.main(["codex", "render", "--dry-run", "--format", "text"]) == 0
    assert "prepared_only_not_activated" in capsys.readouterr().out

    out_dir = tmp_path / "inproc-bundle"
    assert cli.main(["codex", "render", "--output-dir", str(out_dir)]) == 0
    capsys.readouterr()

    assert cli.main(["codex", "check", "--config", str(out_dir / "config.toml")]) == 0
    assert json.loads(capsys.readouterr().out)["passed"] is True

    assert (
        cli.main(["codex", "check", "--config", str(out_dir / "config.toml"), "--format", "text"])
        == 0
    )
    assert "PASS" in capsys.readouterr().out

    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text('sandbox_mode = "workspace-write"\ndefault_permissions = ":workspace"\n')
    assert cli.main(["codex", "check", "--config", str(bad_cfg), "--format", "text"]) == 2
    assert "FAIL" in capsys.readouterr().out

    # In-process activate & rollback against an isolated temporary repo
    temp_repo = tmp_path / "inproc-codex-repo"
    (temp_repo / ".ai").mkdir(parents=True)
    shutil.copytree(repo_root / ".ai" / "policy", temp_repo / ".ai" / "policy")
    shutil.copytree(repo_root / ".ai" / "schemas", temp_repo / ".ai" / "schemas")
    subprocess.run(["git", "init", str(temp_repo)], check=True, capture_output=True, text=True)
    monkeypatch.chdir(temp_repo)

    assert cli.main(["codex", "activate", "--format", "text"]) == 0
    assert "activation_planned" in capsys.readouterr().out

    assert cli.main(["codex", "activate", "--apply", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["activation_status"] == "activated_repo_local"

    assert cli.main(["codex", "rollback", "--format", "text"]) == 0
    assert "rollback_planned" in capsys.readouterr().out

    assert cli.main(["codex", "rollback", "--apply", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["activation_status"] == "rolled_back"
