"""Offline end-to-end CLI tests for `aiflow codex render|check`."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_codex_render_dry_run_and_export_check_roundtrip(
    run_aiflow: Callable[..., subprocess.CompletedProcess[str]],
    tmp_path: Path,
) -> None:
    dry = run_aiflow("codex", "render", "--dry-run", "--format", "json")
    assert dry.returncode == 0, dry.stderr
    payload = json.loads(dry.stdout)
    assert payload["activation_status"] == "prepared_only_not_activated"
    assert payload["dry_run"] is True
    assert set(payload["files"]) == {
        "config.toml",
        "rules/aiflow-permissions.rules",
        "manifest.json",
    }

    dry_txt = run_aiflow("codex", "render", "--dry-run", "--format", "text")
    assert dry_txt.returncode == 0
    assert "prepared_only_not_activated" in dry_txt.stdout

    out_dir = tmp_path / "codex-prep"
    exported = run_aiflow("codex", "render", "--output-dir", str(out_dir))
    assert exported.returncode == 0, exported.stderr

    chk = run_aiflow("codex", "check", "--config", str(out_dir / "config.toml"))
    assert chk.returncode == 0, chk.stderr
    chk_payload = json.loads(chk.stdout)
    assert chk_payload["passed"] is True
    assert chk_payload["findings"] == []

    chk_txt = run_aiflow(
        "codex", "check", "--config", str(out_dir / "config.toml"), "--format", "text"
    )
    assert chk_txt.returncode == 0
    assert "PASS" in chk_txt.stdout


def test_codex_check_rejects_conflicts_and_error_inputs(
    run_aiflow: Callable[..., subprocess.CompletedProcess[str]],
    tmp_path: Path,
) -> None:
    bad_cfg = tmp_path / "conflict.toml"
    bad_cfg.write_text(
        'sandbox_mode = "workspace-write"\n'
        'default_permissions = "missing"\n'
        'model = "gpt-6.2-sol"\n',
        encoding="utf-8",
    )
    res = run_aiflow("codex", "check", "--config", str(bad_cfg))
    assert res.returncode == 2
    payload = json.loads(res.stdout)
    assert payload["passed"] is False
    codes = {item["code"] for item in payload["findings"]}
    assert {
        "CODEX_LEGACY_SANDBOX_CONFLICT",
        "CODEX_DEFAULT_PROFILE_UNDEFINED",
        "CODEX_MODEL_PINNED",
    } <= codes

    res_txt = run_aiflow("codex", "check", "--config", str(bad_cfg), "--format", "text")
    assert res_txt.returncode == 2
    assert "FAIL" in res_txt.stdout

    missing = run_aiflow("codex", "check", "--config", str(tmp_path / "missing.toml"))
    assert missing.returncode == 1
    assert json.loads(missing.stderr)["code"] == "CODEX_CONFIG_NOT_FOUND"

    forbidden = run_aiflow("codex", "render", "--output-dir", str(REPO_ROOT / ".codex" / "prep"))
    assert forbidden.returncode == 1
    assert json.loads(forbidden.stderr)["code"] == "CODEX_EXPORT_TARGET_FORBIDDEN"


def test_codex_binary_offline_execpolicy_and_strict_config_contracts(
    run_aiflow: Callable[..., subprocess.CompletedProcess[str]],
    tmp_path: Path,
) -> None:
    codex_bin = shutil.which("codex")
    if codex_bin is None:
        pytest.skip("codex CLI not available on PATH")

    out_dir = tmp_path / "codex-bundle"
    rendered = run_aiflow("codex", "render", "--output-dir", str(out_dir))
    assert rendered.returncode == 0, rendered.stderr
    rules_path = out_dir / "rules" / "aiflow-permissions.rules"

    expected_cases: list[tuple[list[str], str | None, bool]] = [
        (["git", "push", "origin", "codex/feat"], "prompt", True),
        (["git", "push", "--force", "origin", "main"], "forbidden", True),
        (["git", "merge", "feature"], "prompt", True),
        (["gh", "pr", "merge", "123"], "prompt", True),
        (["gh", "release", "create", "v1.0.0"], "forbidden", True),
        (["twine", "upload", "dist/*"], "forbidden", True),
        (["npm", "publish"], "forbidden", True),
        (["rm", "-rf", "tmp"], "forbidden", True),
        (["git", "reset", "--hard"], "forbidden", True),
        (["git", "clean", "-fd"], "forbidden", True),
        (["git", "branch", "-D", "feat"], "forbidden", True),
        (["git", "tag", "-d", "v1"], "forbidden", True),
        (["gh", "auth", "token"], "forbidden", True),
        (["printenv"], "forbidden", True),
        (["curl", "https://example.com"], "prompt", True),
        (["wget", "https://example.com"], "prompt", True),
        (["git", "status", "--short"], None, False),
    ]
    for tokens, expected_decision, expect_match in expected_cases:
        proc = subprocess.run(
            [
                codex_bin,
                "execpolicy",
                "check",
                "--pretty",
                "--rules",
                str(rules_path),
                "--",
                *tokens,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=15,
        )
        assert proc.returncode == 0, (tokens, proc.stderr)
        data = json.loads(proc.stdout)
        if expect_match:
            assert data["decision"] == expected_decision, (tokens, data)
            assert len(data["matchedRules"]) >= 1, (tokens, data)
        else:
            assert data["matchedRules"] == [], (tokens, data)

    # Offline strict-config validation in isolated temporary CODEX_HOME with empty stdin
    codex_home = tmp_path / "isolated-codex-home"
    codex_home.mkdir()
    shutil.copy2(out_dir / "config.toml", codex_home / "config.toml")
    env = dict(os.environ, CODEX_HOME=str(codex_home))
    ok_exec = subprocess.run(
        [codex_bin, "exec", "--strict-config", "--skip-git-repo-check"],
        cwd=tmp_path,
        env=env,
        input="",
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=20,
    )
    assert "No prompt provided via stdin." in ok_exec.stderr, ok_exec.stderr

    # Invalid control config fails strict-config validation before prompt check
    bad_home = tmp_path / "bad-codex-home"
    bad_home.mkdir()
    (bad_home / "config.toml").write_text("approval_policy = 123\n", encoding="utf-8")
    bad_env = dict(os.environ, CODEX_HOME=str(bad_home))
    bad_exec = subprocess.run(
        [codex_bin, "exec", "--strict-config", "--skip-git-repo-check"],
        cwd=tmp_path,
        env=bad_env,
        input="",
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=20,
    )
    assert bad_exec.returncode != 0
    assert "No prompt provided via stdin." not in bad_exec.stderr
