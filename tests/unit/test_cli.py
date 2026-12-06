"""Regression tests for the root aiflow command."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from importlib.metadata import metadata, version

import pytest

import aiflow


def test_help_version_metadata_and_retired_args(
    run_aiflow: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    root = run_aiflow("--help")
    ver = run_aiflow("--version")
    vhelp = run_aiflow("verify", "--help")
    assert root.returncode == ver.returncode == vhelp.returncode == 0
    assert "Auditable AI code collaboration CLI" in root.stdout and "observe" in root.stdout
    assert "external-review" not in root.stdout and "--pytest-temp-root" not in vhelp.stdout
    assert "--finalize" in vhelp.stdout and ver.stdout == "aiflow 0.5.1\n"
    assert version("aiflow") == aiflow.__version__ == "0.5.1"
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
) -> None:
    root = run_aiflow("--help")
    init = run_aiflow("init", "--help")
    assert root.returncode == init.returncode == 0
    assert 0 <= root.stdout.find("classify") < root.stdout.find("close")
    for band in ("Lifecycle", "Review & Governance", "Read-Only Inspect", "Cross-Repo Init"):
        assert band in root.stdout
    for subcmd, expected_fragment in (
        ("inspect", "inspect target repository layout"),
        ("preview", "read-only initialization preview"),
        ("migration-plan", "migration from unmanaged"),
        ("apply", "reviewed preview and policy-review"),
        ("render-python-policy", "portable Python coverage"),
        ("install", "one-step install"),
        ("upgrade", "non-destructively upgrade"),
        ("uninstall", "cleanly remove managed"),
    ):
        assert subcmd in init.stdout and expected_fragment in init.stdout
