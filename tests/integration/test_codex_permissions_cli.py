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


def test_codex_activate_and_rollback_cli_end_to_end(
    tmp_path: Path,
) -> None:
    import sys

    repo = tmp_path / "cli-activate-repo"
    (repo / ".ai").mkdir(parents=True)
    shutil.copytree(REPO_ROOT / ".ai" / "policy", repo / ".ai" / "policy")
    shutil.copytree(REPO_ROOT / ".ai" / "schemas", repo / ".ai" / "schemas")
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True, text=True)
    shutil.copyfile(REPO_ROOT / ".gitignore", repo / ".gitignore")

    def git_lines(*args: str) -> list[str]:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            text=True,
            capture_output=True,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.splitlines()

    def _run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "aiflow", *args],
            cwd=repo,
            env=dict(os.environ, PYTHONUTF8="1"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    # 1. Default dry-run activate (JSON & text) performs zero writes
    dry = _run("codex", "activate", "--format", "json")
    assert dry.returncode == 0, dry.stderr
    dry_payload = json.loads(dry.stdout)
    assert dry_payload["activation_status"] == "activation_planned"
    assert dry_payload["changed"] is True
    assert dry_payload["dry_run"] is True
    assert not (repo / ".codex").exists()

    dry_txt = _run("codex", "activate", "--format", "text")
    assert dry_txt.returncode == 0, dry_txt.stderr
    assert "activation_planned" in dry_txt.stdout
    assert not (repo / ".codex").exists()

    # 2. Apply creates repo-local .codex managed files and receipt
    applied = _run("codex", "activate", "--apply", "--format", "json")
    assert applied.returncode == 0, applied.stderr
    applied_payload = json.loads(applied.stdout)
    assert applied_payload["activation_status"] == "activated_repo_local"
    assert (repo / ".codex" / "config.toml").is_file()
    assert (repo / ".codex" / "rules" / "aiflow-permissions.rules").is_file()
    assert (repo / ".codex" / ".aiflow-activation-receipt.json").is_file()
    status = ("status", "--porcelain", "--untracked-files=all", "--", ".codex")
    assert git_lines(*status) == [
        "?? .codex/config.toml",
        "?? .codex/rules/aiflow-permissions.rules",
    ]
    receipt = ".codex/.aiflow-activation-receipt.json"
    backup = f".codex/{applied_payload['backup_dir']}/backup-meta.json"
    assert (repo / backup).is_file()
    matches = git_lines("check-ignore", "-v", "--", receipt, backup)
    assert [line.split(":", 2)[::2] for line in matches] == [
        [".gitignore", f"/{receipt}\t{receipt}"],
        [".gitignore", f"/.codex/.aiflow-backups/\t{backup}"],
    ]

    # 3. Idempotent second apply is zero-write no-op
    applied2 = _run("codex", "activate", "--apply", "--format", "json")
    assert applied2.returncode == 0, applied2.stderr
    applied2_payload = json.loads(applied2.stdout)
    assert applied2_payload["activation_status"] == "already_activated"
    assert applied2_payload["changed"] is False

    # 4. Forbidden target rejected with CODEX_ACTIVATION_TARGET_FORBIDDEN
    forb = _run(
        "codex",
        "activate",
        "--target-dir",
        str(tmp_path / "outside" / ".codex"),
    )
    assert forb.returncode == 1
    assert json.loads(forb.stderr)["code"] == "CODEX_ACTIVATION_TARGET_FORBIDDEN"

    # 5. Rollback dry-run & apply
    rb_dry = _run("codex", "rollback", "--format", "text")
    assert rb_dry.returncode == 0, rb_dry.stderr
    assert "rollback_planned" in rb_dry.stdout
    assert (repo / ".codex" / "config.toml").is_file()

    rb_apply = _run("codex", "rollback", "--apply", "--format", "json")
    assert rb_apply.returncode == 0, rb_apply.stderr
    assert json.loads(rb_apply.stdout)["activation_status"] == "rolled_back"
    assert not (repo / ".codex" / "config.toml").exists()
    assert not (repo / ".codex" / "rules" / "aiflow-permissions.rules").exists()
    assert git_lines(*status) == []

    # 6. Idempotent second rollback
    rb_noop = _run("codex", "rollback", "--apply", "--format", "json")
    assert rb_noop.returncode == 0, rb_noop.stderr
    rb_noop_payload = json.loads(rb_noop.stdout)
    assert rb_noop_payload["activation_status"] == "rolled_back"
    assert rb_noop_payload["changed"] is False

    # 7. Drift detection rejects rollback
    assert _run("codex", "activate", "--apply").returncode == 0
    cfg = repo / ".codex" / "config.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")
    drifted = _run("codex", "rollback", "--apply")
    assert drifted.returncode == 1
    assert json.loads(drifted.stderr)["code"] == "CODEX_ROLLBACK_DRIFT_DETECTED"
