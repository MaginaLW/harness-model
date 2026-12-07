"""Unit tests for deterministic Policy-to-Codex permission projection."""

from __future__ import annotations

import ast
import copy
import json
import os
import stat
import tomllib
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from aiflow import codex_permissions as cp
from aiflow.errors import ContractError
from aiflow.policy import PolicyBundle, load_policy_bundle

REPO_ROOT = Path(__file__).resolve().parents[2]


def _policy() -> PolicyBundle:
    return load_policy_bundle(REPO_ROOT)


def test_extract_governed_readonly_paths_normalizes_and_validates() -> None:
    policy = _policy()
    paths = cp.extract_governed_readonly_paths(policy)
    assert ".git" in paths
    assert ".codex" in paths
    assert ".ai" in paths
    assert "src/aiflow" in paths
    assert "AGENTS.md" in paths
    assert not any(p.endswith("/**") for p in paths)

    bad_missing = copy.deepcopy(policy)
    bad_missing.documents["hard-rules.yaml"]["rules"] = []
    with pytest.raises(ContractError) as exc:
        cp.extract_governed_readonly_paths(bad_missing)
    assert exc.value.code == "CODEX_POLICY_PATH_INVALID"

    for invalid in ("", " .ai", "/abs", "C:drive", r"a\b", "../escape", "foo/*", "*"):
        bad = copy.deepcopy(policy)
        for rule in bad.documents["hard-rules.yaml"]["rules"]:
            if rule.get("id") == "HARD-REVIEW-GOVERNANCE-SURFACE":
                rule["conditions"][0]["value"] = [invalid]
        with pytest.raises(ContractError) as err:
            cp.extract_governed_readonly_paths(bad)
        assert err.value.code == "CODEX_POLICY_PATH_INVALID"


def test_render_codex_config_toml_profiles_and_secret_denies() -> None:
    policy = _policy()
    text = cp.render_codex_config_toml(policy)
    assert "\r\n" not in text
    parsed = tomllib.loads(text)
    assert parsed["approval_policy"] == "on-request"
    assert parsed["default_permissions"] == "aiflow-workspace"
    assert "sandbox_mode" not in parsed
    assert "sandbox_workspace_write" not in parsed
    assert "model" not in parsed
    assert "model_reasoning_effort" not in parsed

    perms = parsed["permissions"]
    assert set(perms) == set(cp.CODEX_PROFILE_NAMES)
    for prof_name in cp.CODEX_PROFILE_NAMES:
        prof = perms[prof_name]
        assert prof["network"] == {"enabled": False}
        fs = prof["filesystem"]
        assert fs[":minimal"] == "read"
        assert ":project_roots" not in fs
        ws = fs[":workspace_roots"]
        for secret_pat in cp._SECRET_DENY_PATTERNS:
            assert ws[secret_pat] == "deny"

    assert perms["aiflow-workspace"]["filesystem"][":workspace_roots"]["."] == "write"
    assert perms["aiflow-workspace"]["filesystem"][":workspace_roots"][".ai/policy"] == "read"
    assert perms["aiflow-safe-surface"]["filesystem"][":workspace_roots"]["."] == "write"
    assert perms["aiflow-safe-surface"]["filesystem"][":workspace_roots"]["src/aiflow"] == "read"
    assert perms["aiflow-readonly"]["filesystem"][":workspace_roots"]["."] == "read"

    # Representative secret path matches against _SECRET_DENY_PATTERNS
    sample_secrets = (
        ".env",
        ".env.local",
        "sub/.env",
        "sub/.env.prod",
        "secrets/app.env",
        "certs/server.pem",
        "keys/private.key",
    )
    for secret in sample_secrets:
        p = PurePosixPath(secret)
        assert any(p.match(pat) for pat in cp._SECRET_DENY_PATTERNS), secret
    assert not any(PurePosixPath("README.md").match(pat) for pat in cp._SECRET_DENY_PATTERNS)

    with pytest.raises(ContractError) as exc:
        cp.render_codex_config_toml(policy, default_profile="unknown")
    assert exc.value.code == "CODEX_PROFILE_INVALID"


def test_render_codex_config_toml_detects_internal_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = _policy()
    monkeypatch.setattr(
        cp,
        "check_codex_config_conflicts",
        lambda _txt: ({"code": "X", "severity": "high", "message": "bad"},),
    )
    with pytest.raises(ContractError) as exc:
        cp.render_codex_config_toml(policy)
    assert exc.value.code == "CODEX_RENDER_INVALID"


def test_render_codex_execpolicy_rules_ast_and_actions() -> None:
    policy = _policy()
    rules_text = cp.render_codex_execpolicy_rules(policy)
    assert 'decision = "allow"' not in rules_text
    tree = ast.parse(rules_text)
    calls = [node.value for node in tree.body if isinstance(node, ast.Expr)]
    assert len(calls) >= 10
    seen_decisions: set[str] = set()
    for call in calls:
        assert isinstance(call, ast.Call)
        assert isinstance(call.func, ast.Name) and call.func.id == "prefix_rule"
        kw = {k.arg: ast.literal_eval(k.value) for k in call.keywords if k.arg is not None}
        assert kw["decision"] in {"prompt", "forbidden"}
        seen_decisions.add(kw["decision"])
        assert isinstance(kw["match"], list) and kw["match"]
        assert isinstance(kw["not_match"], list) and kw["not_match"]
        assert "PERMISSION-DENY-AUTO-" in kw["justification"]
    assert seen_decisions == {"prompt", "forbidden"}
    for perm_rule in policy.documents["permissions.yaml"]["rules"]:
        assert perm_rule["id"] in rules_text

    bad = copy.deepcopy(policy)
    bad.documents["permissions.yaml"]["rules"][0]["action"] = "unsupported_action"
    with pytest.raises(ContractError) as exc:
        cp.render_codex_execpolicy_rules(bad)
    assert exc.value.code == "CODEX_PERMISSION_ACTION_UNSUPPORTED"


@pytest.mark.parametrize(
    ("toml_text", "expected_code"),
    [
        (
            'sandbox_mode = "workspace-write"\ndefault_permissions = ":workspace"\n',
            "CODEX_LEGACY_SANDBOX_CONFLICT",
        ),
        (
            'model = "gpt-6.2-sol"\ndefault_permissions = ":workspace"\n',
            "CODEX_MODEL_PINNED",
        ),
        (
            'default_permissions = ":workspace"\n'
            '[agents.worker]\nmodel_reasoning_effort = "high"\n',
            "CODEX_MODEL_PINNED",
        ),
        (
            'default_permissions = "missing-profile"\n[permissions.other]\n',
            "CODEX_DEFAULT_PROFILE_UNDEFINED",
        ),
        (
            'default_permissions = "p"\n[permissions.p.filesystem]\n":project_roots" = "read"\n',
            "CODEX_DEPRECATED_PROJECT_ROOTS_KEY",
        ),
        (
            'default_permissions = "p"\n[permissions.p.filesystem]\n"src/aiflow" = "read"\n',
            "CODEX_RELATIVE_PATH_OUTSIDE_WORKSPACE_ROOTS",
        ),
        (
            'approval_policy = "never"\ndefault_permissions = ":danger-full-access"\n',
            "CODEX_DANGEROUS_FULL_ACCESS",
        ),
    ],
)
def test_check_codex_config_conflicts_rules(toml_text: str, expected_code: str) -> None:
    findings = cp.check_codex_config_conflicts(toml_text)
    codes = {f["code"] for f in findings}
    assert expected_code in codes


def test_check_codex_config_conflicts_valid_and_non_mapping_sections() -> None:
    valid = (
        'approval_policy = "on-request"\n'
        'default_permissions = "p"\n'
        "[permissions.p]\n"
        "invalid = true\n"
        "[permissions.p.filesystem]\n"
        '":minimal" = "read"\n'
        '"~/safe" = "read"\n'
        '"/opt/tools" = "read"\n'
        "[permissions.ignored]\n"
        'filesystem = "not-a-table"\n'
        "[permissions]\n"
        'scalar = "skip"\n'
    )
    assert cp.check_codex_config_conflicts(valid) == ()

    with pytest.raises(ContractError) as exc:
        cp.check_codex_config_conflicts("not = [valid")
    assert exc.value.code == "CODEX_CONFIG_INVALID_TOML"


def test_check_codex_config_file_error_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.toml"
    with pytest.raises(ContractError) as missing:
        cp.check_codex_config_file(cfg)
    assert missing.value.code == "CODEX_CONFIG_NOT_FOUND"

    d = tmp_path / "dir.toml"
    d.mkdir()
    with pytest.raises(ContractError) as non_reg:
        cp.check_codex_config_file(d)
    assert non_reg.value.code == "CODEX_CONFIG_NOT_FOUND"

    cfg.write_text('default_permissions = ":workspace"\n', encoding="utf-8")
    ok = cp.check_codex_config_file(cfg)
    assert ok["passed"] is True
    assert ok["findings"] == []

    bad_utf8 = tmp_path / "bad-utf8.toml"
    bad_utf8.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ContractError) as utf_err:
        cp.check_codex_config_file(bad_utf8)
    assert utf_err.value.code == "CODEX_CONFIG_INVALID_UTF8"

    big = tmp_path / "big.toml"
    big.write_bytes(b"a" * (cp.MAX_CONFIG_FILE_BYTES + 1))
    with pytest.raises(ContractError) as big_err:
        cp.check_codex_config_file(big)
    assert big_err.value.code == "CODEX_CONFIG_TOO_LARGE"

    # Simulated read_bytes oversize even if lstat reported smaller
    orig_read_bytes = Path.read_bytes

    def _big_read(self: Path) -> bytes:
        if self == cfg:
            return b"x" * (cp.MAX_CONFIG_FILE_BYTES + 1)
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _big_read)
    with pytest.raises(ContractError) as big_read_err:
        cp.check_codex_config_file(cfg)
    assert big_read_err.value.code == "CODEX_CONFIG_TOO_LARGE"
    monkeypatch.undo()

    # Simulated symlink / reparse point
    fake_lstat = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0, st_size=10)
    monkeypatch.setattr(Path, "lstat", lambda self: fake_lstat if self == cfg else os.lstat(self))
    with pytest.raises(ContractError) as sym_err:
        cp.check_codex_config_file(cfg)
    assert sym_err.value.code == "CODEX_CONFIG_SYMLINK_FORBIDDEN"
    monkeypatch.undo()

    # Simulated OSError on read_bytes and lstat
    def _fail_read(self: Path) -> bytes:
        raise OSError("denied")

    monkeypatch.setattr(Path, "read_bytes", _fail_read)
    with pytest.raises(ContractError) as unread_err:
        cp.check_codex_config_file(cfg)
    assert unread_err.value.code == "CODEX_CONFIG_UNREADABLE"
    monkeypatch.undo()

    def _fail_lstat(self: Path) -> os.stat_result:
        if self == cfg:
            raise OSError("perm")
        return os.lstat(self)

    monkeypatch.setattr(Path, "lstat", _fail_lstat)
    with pytest.raises(ContractError) as lstat_err:
        cp.check_codex_config_file(cfg)
    assert lstat_err.value.code == "CODEX_CONFIG_UNREADABLE"


def test_render_and_write_codex_bundle_guards_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dry = cp.render_codex_bundle(REPO_ROOT, dry_run=True)
    assert dry["activation_status"] == "prepared_only_not_activated"
    assert set(dry["files"]) == {"config.toml", "rules/aiflow-permissions.rules", "manifest.json"}
    manifest_loaded = json.loads(dry["files"]["manifest.json"])
    assert manifest_loaded["activation_status"] == "prepared_only_not_activated"

    with pytest.raises(ContractError) as req_dir:
        cp.render_codex_bundle(REPO_ROOT, dry_run=False, output_dir=None)
    assert req_dir.value.code == "CODEX_EXPORT_TARGET_REQUIRED"

    # Successful export
    out = tmp_path / "exported"
    cp.render_codex_bundle(REPO_ROOT, dry_run=False, output_dir=out)
    assert (out / "config.toml").is_file()
    assert (out / "rules" / "aiflow-permissions.rules").is_file()
    assert (out / "manifest.json").is_file()
    assert b"\r\n" not in (out / "config.toml").read_bytes()

    # Existing output_dir rejected
    with pytest.raises(ContractError) as exists_err:
        cp.render_codex_bundle(REPO_ROOT, dry_run=False, output_dir=out)
    assert exists_err.value.code == "CODEX_EXPORT_EXISTS"

    # Forbidden targets across projects and CODEX_HOME (works even if HOME is unset)
    fake_home = tmp_path / "fake-home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    for bad_dir in (
        REPO_ROOT / ".codex" / "sub",
        tmp_path / "other-project" / ".codex",
        tmp_path / "other-project" / ".ai" / "bundle",
        tmp_path / "other-project" / ".git" / "hooks",
        Path.home() / ".codex" / "prep",
    ):
        with pytest.raises(ContractError) as forb_err:
            cp.render_codex_bundle(REPO_ROOT, dry_run=False, output_dir=bad_dir)
        assert forb_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"

    # Also verify export succeeds cleanly when HOME/USERPROFILE are unset (sanitized env)
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.delenv("USERPROFILE", raising=False)
    no_home_out = tmp_path / "exported-no-home"
    cp.render_codex_bundle(REPO_ROOT, dry_run=False, output_dir=no_home_out)
    assert (no_home_out / "config.toml").is_file()

    codex_home_dir = tmp_path / "custom-codex-home"
    monkeypatch.setenv("CODEX_HOME", str(codex_home_dir))
    with pytest.raises(ContractError) as env_err:
        cp.render_codex_bundle(REPO_ROOT, dry_run=False, output_dir=codex_home_dir / "bundle")
    assert env_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
    monkeypatch.delenv("CODEX_HOME", raising=False)

    # Leaf symlink precedence: CODEX_EXPORT_SYMLINK_FORBIDDEN wins over CODEX_EXPORT_EXISTS
    leaf_link = tmp_path / "leaf-link"
    leaf_link.mkdir()
    fake_lnk = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0, st_size=0)
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: fake_lnk if self == leaf_link else os.lstat(self),
    )
    with pytest.raises(ContractError) as leaf_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            leaf_link,
            config_toml="a = 1\n",
            rules_text="",
            manifest_text="{}\n",
        )
    assert leaf_err.value.code == "CODEX_EXPORT_SYMLINK_FORBIDDEN"
    monkeypatch.undo()

    # Ancestor symlink / reparse point before resolution
    anc_parent = tmp_path / "anc-link"
    anc_parent.mkdir()
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: fake_lnk if self == anc_parent else os.lstat(self),
    )
    with pytest.raises(ContractError) as anc_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            anc_parent / "child",
            config_toml="a = 1\n",
            rules_text="",
            manifest_text="{}\n",
        )
    assert anc_err.value.code == "CODEX_EXPORT_SYMLINK_FORBIDDEN"
    monkeypatch.undo()

    # Concurrent race: real empty dir created before os.mkdir survives + CODEX_EXPORT_EXISTS
    race_dir = tmp_path / "race-empty"

    def _race_claim(target: Path) -> None:
        os.mkdir(target)  # simulate concurrent creator making real empty dir
        os.mkdir(target)  # actual claim fails with FileExistsError

    with pytest.raises(ContractError) as race_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            race_dir,
            config_toml="a = 1\n",
            rules_text="",
            manifest_text="{}\n",
            claim_dir=_race_claim,
        )
    assert race_err.value.code == "CODEX_EXPORT_EXISTS"
    assert race_dir.is_dir() and list(race_dir.iterdir()) == []
    assert not list(tmp_path.glob(".aiflow-codex-stage-*"))

    # Rollback test: inject error AFTER first successful move into claimed output_dir
    rollback_dir = tmp_path / "rollback-target"
    moves = 0

    def _fail_second_move(src: Path, dst: Path) -> None:
        nonlocal moves
        moves += 1
        if moves == 1:
            os.replace(src, dst)
            assert dst.exists()
            return
        raise OSError("simulated mid-publication failure")

    with pytest.raises(OSError, match="simulated mid-publication failure"):
        cp.write_codex_bundle(
            REPO_ROOT,
            rollback_dir,
            config_toml="a = 1\n",
            rules_text="",
            manifest_text="{}\n",
            publish_entry=_fail_second_move,
        )
    assert not rollback_dir.exists()
    assert not list(tmp_path.glob(".aiflow-codex-stage-*"))
