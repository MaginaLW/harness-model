"""Regression tests for the root aiflow command."""

from __future__ import annotations

import argparse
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
    assert "--finalize" in vhelp.stdout and ver.stdout == "aiflow 0.6.2\n"
    assert version("aiflow") == aiflow.__version__ == "0.6.2"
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


def test_add_specs_preserves_colons_in_help_and_rejects_unknown_tokens() -> None:
    parser = argparse.ArgumentParser(prog="sample")
    cli._add_specs(parser, ("--sample:m=VAL:h=see also: foo:bar",))
    action = next(a for a in parser._actions if "--sample" in a.option_strings)
    assert action.metavar == "VAL" and action.help == "see also: foo:bar"

    for invalid in ("--bad:unknown", "--legacy:^+"):
        with pytest.raises(ValueError, match="Unsupported CLI argument spec token"):
            cli._add_specs(argparse.ArgumentParser(prog="bad"), (invalid,))


def test_all_subcommand_arguments_have_help_and_init_resolve_discoverability(
    run_aiflow: Callable[..., subprocess.CompletedProcess[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _walk(parser: argparse.ArgumentParser, prefix: str = "aiflow") -> list[str]:
        missing: list[str] = []
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, subparser in action.choices.items():
                    missing.extend(_walk(subparser, f"{prefix} {name}"))
                continue
            if action.dest == "help" or action.help is argparse.SUPPRESS:
                continue
            if not isinstance(action.help, str) or not action.help.strip():
                missing.append(f"{prefix}:{action.dest}")
        return missing

    assert _walk(cli.build_parser()) == []

    monkeypatch.setenv("COLUMNS", "80")
    root_help = run_aiflow("--help")
    init_help = run_aiflow("init", "--help")
    monkeypatch.setenv("COLUMNS", "120")
    review_help = run_aiflow("review", "--help")
    start_help = run_aiflow("start", "--help")
    begin_help = run_aiflow("begin", "--help")
    verify_help = run_aiflow("verify", "--help")
    install_help = run_aiflow("init", "install", "--help")
    uninstall_help = run_aiflow("init", "uninstall", "--help")
    render_help = run_aiflow("codex", "render", "--help")
    activate_help = run_aiflow("codex", "activate", "--help")
    rollback_help = run_aiflow("codex", "rollback", "--help")

    for res in (
        root_help,
        init_help,
        review_help,
        start_help,
        begin_help,
        verify_help,
        install_help,
        uninstall_help,
        render_help,
        activate_help,
        rollback_help,
    ):
        assert res.returncode == 0

    recommended = ("install", "upgrade", "uninstall")
    plumbing = ("inspect", "preview", "migration-plan", "apply", "render-python-policy")
    rec_positions = [init_help.stdout.index(f"    {name}") for name in recommended]
    plumb_positions = [init_help.stdout.index(f"    {name}") for name in plumbing]
    assert max(rec_positions) < min(plumb_positions)

    norm_root = " ".join(root_help.stdout.split())
    norm_review = " ".join(review_help.stdout.split())
    norm_start = " ".join(start_help.stdout.split())
    norm_begin = " ".join(begin_help.stdout.split())
    norm_verify = " ".join(verify_help.stdout.split())
    norm_install = " ".join(install_help.stdout.split())
    norm_uninstall = " ".join(uninstall_help.stdout.split())
    norm_render = " ".join(render_help.stdout.split())
    norm_activate = " ".join(activate_help.stdout.split())
    norm_rollback = " ".join(rollback_help.stdout.split())

    assert "use 'review resolve' for review findings" in norm_root
    assert "finding-resolution revision to a structured review" in norm_review
    assert (
        "complete an interrupted task creation from its creation marker" in norm_start
        and "rejects already created tasks" in norm_start
        and "conflicts with --objective, --allow, and --forbid-action" in norm_start
        and "repeatable" in norm_start
    )
    assert "required when retrying a FAILED task" in norm_begin
    assert (
        "Exit code 0 means the command completed" in norm_verify
        and "recording FAILED without creating or updating evidence.json on --abandon"
        in norm_verify
        and "records FAILED without updating evidence.json" in norm_verify
        and "check the reported conclusion or run 'aiflow gate' for pass/reject exit status"
        in norm_verify
        and "finalize passed V2 verification evidence after an implementation review" in norm_verify
        and "required for --abandon; ignored otherwise" in norm_verify
        and "used only with --ci" in norm_verify
        and "expected V2 verifier when supplied with --ci" in norm_verify
        and (
            "on V2 tasks, a provisional result also requires selecting and passing "
            "targeted_mutation or the task moves to FAILED"
        )
        in norm_verify
        and "repeatable" in norm_verify
    )
    assert "default writes files" in norm_install
    assert (
        "retain .ai/tasks and .ai/mutations history" in norm_uninstall
        and "delete .ai/tasks and .ai/mutations history" in norm_uninstall
    )
    assert "default writes files" in norm_render
    assert "default is dry-run preview" in norm_activate
    assert "default is dry-run preview" in norm_rollback
