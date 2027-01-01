"""Unit tests for deterministic Policy-to-Codex permission projection."""

from __future__ import annotations

import ast
import copy
import errno
import json
import os
import stat
import sys
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath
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

    invalid_samples = (
        "",
        " .ai",
        "/abs",
        "C:drive",
        r"a\b",
        "../escape",
        "foo/*",
        "*",
        "?",
        "??",
        "[a]",
    )
    for invalid in invalid_samples:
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

    expected_secret_denies = (
        ".env",
        ".env.*",
        "**/.env",
        "**/.env.*",
        "**/*.env",
        "**/*.pem",
        "**/*.key",
    )
    expected_governed_and_control = (
        ".ai",
        ".ai/policy",
        ".ai/schemas",
        ".codex",
        ".git",
        ".gitattributes",
        ".github",
        ".gitignore",
        "AGENTS.md",
        "CLAUDE.md",
        "MANIFEST.in",
        "pyproject.toml",
        "setup.py",
        "src/aiflow",
        "tools/ci",
        "tools/hooks",
        "uv.lock",
    )

    perms = parsed["permissions"]
    assert set(perms) == set(cp.CODEX_PROFILE_NAMES)
    for prof_name in ("aiflow-workspace", "aiflow-safe-surface", "aiflow-readonly"):
        prof = perms[prof_name]
        assert prof["network"] == {"enabled": False}
        fs = prof["filesystem"]
        assert fs["glob_scan_max_depth"] == 6
        assert fs[":minimal"] == "read"
        assert ":project_roots" not in fs
        ws = fs[":workspace_roots"]
        assert ws[".codex/.aiflow-backups"] == "deny"
        for secret_pat in expected_secret_denies:
            assert ws[secret_pat] == "deny"
    assert cp.check_codex_config_conflicts(text) == ()

    for prof_name in ("aiflow-workspace", "aiflow-safe-surface"):
        ws = perms[prof_name]["filesystem"][":workspace_roots"]
        assert ws["."] == "write"
        for governed_path in expected_governed_and_control:
            assert ws[governed_path] == "read", (prof_name, governed_path)

    assert perms["aiflow-readonly"]["filesystem"][":workspace_roots"]["."] == "read"

    # Representative secret path matches against literal deny patterns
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
        assert any(p.match(pat) for pat in expected_secret_denies), secret
    assert not any(PurePosixPath("README.md").match(pat) for pat in expected_secret_denies)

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
            "default_permissions = []\n",
            "CODEX_DEFAULT_PROFILE_UNDEFINED",
        ),
        (
            "default_permissions = 42\n",
            "CODEX_DEFAULT_PROFILE_UNDEFINED",
        ),
        (
            'default_permissions = ""\n',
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
        (
            'default_permissions = "danger-full-access"\n',
            "CODEX_DANGEROUS_FULL_ACCESS",
        ),
        ("approval_policy = 123", "CODEX_APPROVAL_POLICY_INVALID"),
        ('approval_policy = "unknown"', "CODEX_APPROVAL_POLICY_INVALID"),
        ("approval_policy = {granular={rules=true}}", "CODEX_APPROVAL_POLICY_INVALID"),
        (
            "[approval_policy.granular]\nrules = true\nsandbox_approval = false\n"
            "mcp_elicitations = true\nskill_approval = 1",
            "CODEX_APPROVAL_POLICY_INVALID",
        ),
        ('default_permissions = ":workspace"\npermissions = "bad"', "CODEX_PERMISSIONS_INVALID"),
        (
            'default_permissions = ":workspace"\n[permissions]\n":workspace" = 123',
            "CODEX_PERMISSIONS_INVALID",
        ),
        ('[permissions]\nscalar = "bad"', "CODEX_PERMISSIONS_INVALID"),
        ('[permissions.p]\nfilesystem = "bad"', "CODEX_PERMISSIONS_INVALID"),
        ("[permissions.p]\nnetwork = false", "CODEX_PERMISSIONS_INVALID"),
        ("[permissions.p.network]\nenabled = 1", "CODEX_PERMISSIONS_INVALID"),
        *[
            (f"[permissions.p.filesystem]\n{rule}", "CODEX_PERMISSIONS_INVALID")
            for rule in (
                '":workspace_roots" = 123',
                '":minimal" = false',
                '":workspace_roots"."." = "bogus"',
                '":workspace_roots".sub.child = "read"',
            )
        ],
        *[
            (
                f"[permissions.p.filesystem]\nglob_scan_max_depth = {depth}",
                "CODEX_GLOB_SCAN_MAX_DEPTH_INVALID",
            )
            for depth in ("0", "-1", "true", "1.5", '"6"', str(2**63))
        ],
    ],
)
def test_check_codex_config_conflicts_rules(toml_text: str, expected_code: str) -> None:
    findings = cp.check_codex_config_conflicts(toml_text)
    codes = {f["code"] for f in findings}
    assert expected_code in codes


def test_check_codex_config_conflicts_valid_sections() -> None:
    valid = (
        'approval_policy = "on-request"\n'
        'default_permissions = "p"\n'
        "[permissions.p]\n"
        "[permissions.p.filesystem]\n"
        "glob_scan_max_depth = 12\n"
        '":minimal" = "read"\n'
        '"~/safe" = "read"\n'
        '"/opt/tools" = "read"\n'
        '"C:/tools" = "read"\n'
        '"\\\\\\\\server\\\\share\\\\tools" = "read"\n'
    )
    assert cp.check_codex_config_conflicts(valid) == ()
    fragment = (
        f"[permissions.p.filesystem]\nglob_scan_max_depth = {2**63 - 1}\n"
        '":minimal" = "none"\n'
        '[permissions.p.filesystem.":workspace_roots"]\n'
        '"." = "write"\n"docs" = "read"\n".env" = "deny"\n'
    )
    assert cp.check_codex_config_conflicts(fragment) == ()
    granular = (
        "[approval_policy.granular]\nrules = true\nsandbox_approval = false\n"
        "mcp_elicitations = true\nrequest_permissions = true\nskill_approval = false"
    )
    assert cp.check_codex_config_conflicts(granular) == ()
    assert cp.check_codex_config_conflicts('approval_policy = "on-failure"') == ()

    with pytest.raises(ContractError) as exc:
        cp.check_codex_config_conflicts("not = [valid")
    assert exc.value.code == "CODEX_CONFIG_INVALID_TOML"


def test_codex_check_user_layer_is_explicit_and_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from aiflow.cli import main

    project = tmp_path / "project.toml"
    user = tmp_path / "config.toml"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    user.write_bytes(b'sandbox_mode = "workspace-write"\nmodel = "private-value"\n')
    project.write_bytes(b'default_permissions = ":workspace"\n')
    original = (project.read_bytes(), user.read_bytes())
    args = ["codex", "check", "--config", str(project)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["findings"] == []

    assert main([*args, "--user-config", str(user)]) == 2
    output = capsys.readouterr()
    assert "private-value" not in output.out + output.err
    (finding,) = json.loads(output.out)["findings"]
    assert finding["code"] == "CODEX_CROSS_LAYER_SANDBOX_CONFLICT"
    assert finding["severity"] == "warning"
    assert (project.read_bytes(), user.read_bytes()) == original

    project.write_bytes(b"[sandbox_workspace_write]\nnetwork_access = false\n")
    assert cp.check_codex_config_file(project, user_config=user)["passed"]
    user.write_bytes(b'default_permissions = "private-value"\n')
    assert main([*args, "--user-config", str(user), "--format", "text"]) == 2
    output = capsys.readouterr()
    assert finding["code"] in output.out
    assert "private-value" not in output.out + output.err
    user.write_bytes(b'key = "private-value')
    assert main([*args, "--user-config", str(user)]) == 1
    assert "private-value" not in capsys.readouterr().err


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

    # Simulated non-dir_fd (Windows) error paths: explicitly select fallback mode
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)
    orig_os_read = os.read
    read_calls = 0

    def _big_fd_read(fd: int, n: int) -> bytes:
        nonlocal read_calls
        read_calls += 1
        if read_calls <= 5:
            return b"x" * 65_536
        return orig_os_read(fd, n)

    monkeypatch.setattr(cp.os, "read", _big_fd_read)
    with pytest.raises(ContractError) as big_read_err:
        cp.check_codex_config_file(cfg)
    assert big_read_err.value.code == "CODEX_CONFIG_TOO_LARGE"
    monkeypatch.undo()

    # Real symlink test when supported by OS (always runs on Linux CI)
    real_sym = tmp_path / "sym.toml"
    try:
        real_sym.symlink_to(cfg)
    except OSError:
        pass
    else:
        with pytest.raises(ContractError) as real_sym_err:
            cp.check_codex_config_file(real_sym)
        assert real_sym_err.value.code == "CODEX_CONFIG_SYMLINK_FORBIDDEN"

    # Simulated symlink / reparse point on non-dir_fd path (Windows) and ELOOP on open
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)
    fake_lstat = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0, st_size=10)
    monkeypatch.setattr(Path, "lstat", lambda self: fake_lstat if self == cfg else os.lstat(self))
    with pytest.raises(ContractError) as sym_err:
        cp.check_codex_config_file(cfg)
    assert sym_err.value.code == "CODEX_CONFIG_SYMLINK_FORBIDDEN"
    monkeypatch.undo()

    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)

    def _eloop_open(path: Path, flags: int) -> int:
        raise OSError(errno.ELOOP, "Too many levels of symbolic links")

    monkeypatch.setattr(cp.os, "open", _eloop_open)
    with pytest.raises(ContractError) as eloop_err:
        cp.check_codex_config_file(cfg)
    assert eloop_err.value.code == "CODEX_CONFIG_SYMLINK_FORBIDDEN"
    monkeypatch.undo()

    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)

    def _isdir_open(path: Path, flags: int) -> int:
        raise IsADirectoryError("is a dir")

    monkeypatch.setattr(cp.os, "open", _isdir_open)
    with pytest.raises(ContractError) as isdir_err:
        cp.check_codex_config_file(cfg)
    assert isdir_err.value.code == "CODEX_CONFIG_NOT_FOUND"
    monkeypatch.undo()

    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)

    def _perm_open(path: Path, flags: int) -> int:
        raise PermissionError("denied")

    monkeypatch.setattr(cp.os, "open", _perm_open)
    with pytest.raises(ContractError) as open_err:
        cp.check_codex_config_file(cfg)
    assert open_err.value.code == "CODEX_CONFIG_UNREADABLE"
    monkeypatch.undo()

    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)
    # Simulated OSError on os.read and os.fstat
    monkeypatch.setattr(cp.os, "read", lambda _fd, _n: (_ for _ in ()).throw(OSError("io")))
    with pytest.raises(ContractError) as unread_err:
        cp.check_codex_config_file(cfg)
    assert unread_err.value.code == "CODEX_CONFIG_UNREADABLE"
    monkeypatch.undo()

    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)
    monkeypatch.setattr(cp.os, "fstat", lambda _fd: (_ for _ in ()).throw(OSError("fstat")))
    with pytest.raises(ContractError) as fstat_err:
        cp.check_codex_config_file(cfg)
    assert fstat_err.value.code == "CODEX_CONFIG_UNREADABLE"
    monkeypatch.undo()

    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)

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

    # Concurrent race: competing empty dir created before REAL _claim_output_dir survives
    race_dir = tmp_path / "race-empty"

    def _race_claim(target: Path) -> None:
        os.mkdir(target)
        cp._claim_output_dir(target)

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

    # Interrupt BEFORE claim_dir returns does NOT delete a concurrent creator's directory
    concurrent_dir = tmp_path / "concurrent-interrupt"

    def _interrupt_inside_claim(target: Path) -> None:
        os.mkdir(target)
        raise KeyboardInterrupt("interrupted during claim")

    with pytest.raises(ContractError) as concurrent_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            concurrent_dir,
            config_toml="a = 1\n",
            rules_text="",
            manifest_text="{}\n",
            claim_dir=_interrupt_inside_claim,
        )
    assert concurrent_err.value.code == "CODEX_EXPORT_FAILED"
    assert isinstance(concurrent_err.value.__cause__, KeyboardInterrupt)
    assert concurrent_dir.is_dir()
    assert not list(tmp_path.glob(".aiflow-codex-stage-*"))

    # Interrupt AFTER claimer returns BEFORE claimed_id is assigned (fallback path explicitly)
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)
    pre_id_dir = tmp_path / "interrupt-before-id"
    orig_dir_identity = cp._dir_identity

    def _interrupt_on_identity(path: Path) -> tuple[int, int]:
        if path == pre_id_dir:
            raise KeyboardInterrupt("interrupted before claimed_id")
        return orig_dir_identity(path)

    monkeypatch.setattr(cp, "_dir_identity", _interrupt_on_identity)
    with pytest.raises(ContractError) as pre_id_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            pre_id_dir,
            config_toml="a = 1\n",
            rules_text="",
            manifest_text="{}\n",
        )
    assert pre_id_err.value.code == "CODEX_EXPORT_FAILED"
    assert isinstance(pre_id_err.value.__cause__, KeyboardInterrupt)
    assert not pre_id_dir.exists()
    assert not list(tmp_path.glob(".aiflow-codex-stage-*"))
    monkeypatch.undo()

    # Interrupt AFTER claim succeeds rolls back the newly claimed directory and staging
    int_dir = tmp_path / "interrupt-after-claim"

    def _interrupt_during_publish(src: Path, dst: Path) -> None:
        raise KeyboardInterrupt("simulated interrupt during publish")

    with pytest.raises(ContractError) as int_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            int_dir,
            config_toml="a = 1\n",
            rules_text="",
            manifest_text="{}\n",
            publish_entry=_interrupt_during_publish,
        )
    assert int_err.value.code == "CODEX_EXPORT_FAILED"
    assert isinstance(int_err.value.__cause__, KeyboardInterrupt)
    assert not int_dir.exists()
    assert not list(tmp_path.glob(".aiflow-codex-stage-*"))

    # _raise_export_error returns coded ContractError chaining KeyboardInterrupt when cleanup fails
    ki = KeyboardInterrupt("stop")
    with pytest.raises(ContractError) as ki_exc:
        cp._raise_export_error(ki, ["cleanup failed"])
    assert ki_exc.value.code == "CODEX_EXPORT_FAILED"
    assert "cleanup error: cleanup failed" in ki_exc.value.message
    assert ki_exc.value.__cause__ is ki

    # RF-028: empty cleanup diagnostic still selects CODEX_EXPORT_FAILED and retains __cause__
    ki_empty = KeyboardInterrupt("stop-empty")
    with pytest.raises(ContractError) as ki_empty_exc:
        cp._raise_export_error(ki_empty, [""])
    assert ki_empty_exc.value.code == "CODEX_EXPORT_FAILED"
    assert "cleanup error: cleanup failed" in ki_empty_exc.value.message
    assert ki_empty_exc.value.__cause__ is ki_empty

    # RF-028: end-to-end interrupted write_codex_bundle where cleanup raises OSError()
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)
    ki_e2e = KeyboardInterrupt("interrupt-e2e")
    ki_e2e_dir = tmp_path / "interrupt-empty-oserror"
    orig_rmtree = cp.shutil.rmtree
    monkeypatch.setattr(
        cp.shutil,
        "rmtree",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError()),
    )
    with pytest.raises(ContractError) as ki_e2e_exc:
        cp.write_codex_bundle(
            REPO_ROOT,
            ki_e2e_dir,
            config_toml="a = 1\n",
            rules_text="",
            manifest_text="{}\n",
            publish_entry=lambda _s, _d: (_ for _ in ()).throw(ki_e2e),
        )
    assert ki_e2e_exc.value.code == "CODEX_EXPORT_FAILED"
    assert "cleanup error: OSError" in ki_e2e_exc.value.message
    assert ki_e2e_exc.value.__cause__ is ki_e2e
    monkeypatch.undo()
    if ki_e2e_dir.exists():
        orig_rmtree(ki_e2e_dir)
    for leftover in tmp_path.glob(".aiflow-codex-stage-*"):
        orig_rmtree(leftover)

    # Identity change after claim preserves foreign directory instead of deleting it
    id_dir = tmp_path / "identity-swap"
    moved_away = tmp_path / "identity-moved-away"
    sentinel_file = id_dir / "foreign.txt"

    def _first_move_then_swap(src: Path, dst: Path) -> None:
        os.rename(id_dir, moved_away)
        os.mkdir(id_dir)
        sentinel_file.write_text("keep", encoding="utf-8")
        raise OSError("foreign error")

    with pytest.raises(ContractError) as id_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            id_dir,
            config_toml="a = 1\n",
            rules_text="",
            manifest_text="{}\n",
            publish_entry=_first_move_then_swap,
        )
    assert id_err.value.code == "CODEX_EXPORT_FAILED"
    assert sentinel_file.read_text(encoding="utf-8") == "keep"

    # Rollback test: inject error AFTER first successful move -> wraps as ContractError + cleans up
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

    with pytest.raises(ContractError) as rb_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            rollback_dir,
            config_toml="a = 1\n",
            rules_text="",
            manifest_text="{}\n",
            publish_entry=_fail_second_move,
        )
    assert rb_err.value.code == "CODEX_EXPORT_FAILED"
    assert not rollback_dir.exists()
    assert not list(tmp_path.glob(".aiflow-codex-stage-*"))


def test_posix_dir_fd_and_cleanup_error_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg.toml"
    cfg.write_text('default_permissions = ":workspace"\n', encoding="utf-8")

    # Non-regular FIFO simulated via os.fstat on opened descriptor (both fallback and dir_fd)
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)
    monkeypatch.setattr(
        cp.os,
        "fstat",
        lambda _fd: SimpleNamespace(st_mode=stat.S_IFIFO | 0o600, st_size=0),
    )
    with pytest.raises(ContractError) as fifo_err:
        cp.check_codex_config_file(cfg)
    assert fifo_err.value.code == "CODEX_CONFIG_NOT_FOUND"
    monkeypatch.undo()

    # Simulated POSIX dir_fd config open + ELOOP / FileNotFoundError
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: True)
    opened_calls: list[tuple[str, int | None]] = []
    closed_fds: list[int] = []

    def _fake_fd_open(path: object, flags: int, *, dir_fd: int | None = None) -> int:
        opened_calls.append((str(path), dir_fd))
        return 200 + len(opened_calls)

    monkeypatch.setattr(cp.os, "open", _fake_fd_open)
    monkeypatch.setattr(
        cp.os,
        "fstat",
        lambda _fd: SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_size=34),
    )
    monkeypatch.setattr(
        cp.os,
        "read",
        lambda _fd, _n, state={"done": False}: (
            b""
            if state["done"]
            else (state.__setitem__("done", True) or b'default_permissions = ":workspace"\n')
        ),
    )
    monkeypatch.setattr(cp.os, "close", lambda fd: closed_fds.append(fd))
    res = cp.check_codex_config_file(cfg)
    assert res["passed"] is True
    assert any(fd is not None for _, fd in opened_calls)
    monkeypatch.undo()

    # POSIX dir_fd publication & rollback helpers (FD-pinned staging, publish, and rollback)
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: True)
    orig_mkdir = os.mkdir
    orig_stat = os.stat
    orig_unlink = os.unlink
    orig_rmdir = os.rmdir
    fd_calls: list[str] = []
    renamed: list[str] = []
    unlinked: list[str] = []
    rmdir_calls: list[str] = []
    closed_fds_export: list[int] = []

    def _fake_export_open(
        path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        fd_calls.append(str(path))
        return 300 + len(fd_calls)

    def _fake_export_mkdir(name: object, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        if dir_fd is None:
            orig_mkdir(name, mode)

    uid_val = os.geteuid() if hasattr(os, "geteuid") else 0
    dir_stat = SimpleNamespace(st_dev=1, st_ino=99, st_mode=stat.S_IFDIR | 0o700, st_uid=uid_val)

    def _fake_stat(p: object, *, dir_fd: int | None = None, follow_symlinks: bool = True) -> object:
        if dir_fd is not None:
            return dir_stat
        return orig_stat(p, follow_symlinks=follow_symlinks)  # type: ignore[arg-type]

    def _fake_unlink(p: object, *, dir_fd: int | None = None) -> None:
        if dir_fd is None:
            orig_unlink(p)  # type: ignore[arg-type]
        else:
            unlinked.append(str(p))

    def _fake_rmdir(p: object, *, dir_fd: int | None = None) -> None:
        if dir_fd is None:
            orig_rmdir(p)  # type: ignore[arg-type]
        else:
            rmdir_calls.append(str(p))

    monkeypatch.setattr(cp.os, "open", _fake_export_open)
    monkeypatch.setattr(cp.os, "mkdir", _fake_export_mkdir)
    monkeypatch.setattr(cp.os, "write", lambda _fd, data: len(data))
    monkeypatch.setattr(cp.os, "fstat", lambda _fd: dir_stat)
    monkeypatch.setattr(cp.os, "stat", _fake_stat)
    monkeypatch.setattr(cp.os, "listdir", lambda _fd: [])
    monkeypatch.setattr(
        cp.os,
        "rename",
        lambda src, dst, *, src_dir_fd, dst_dir_fd: renamed.append(str(src)),
    )
    monkeypatch.setattr(cp.os, "unlink", _fake_unlink)
    monkeypatch.setattr(cp.os, "rmdir", _fake_rmdir)
    monkeypatch.setattr(cp.os, "close", lambda fd: closed_fds_export.append(fd))
    out_fd = tmp_path / "fd-export"
    cp.write_codex_bundle(
        REPO_ROOT,
        out_fd,
        config_toml="a = 1\n",
        rules_text="r\n",
        manifest_text="{}\n",
    )
    assert renamed == ["rules", "config.toml", "manifest.json"]

    # Partial staging write (disk-full OSError mid-write) still unlinks created partial file
    unlinked.clear()
    rmdir_calls.clear()
    monkeypatch.setattr(cp.os, "write", lambda _fd, _data: (_ for _ in ()).throw(OSError("ENOSPC")))
    with pytest.raises(ContractError) as disk_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "fd-disk-full",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert disk_err.value.code == "CODEX_EXPORT_FAILED"
    assert "aiflow-permissions.rules" in unlinked
    assert "rules" in rmdir_calls
    monkeypatch.setattr(cp.os, "write", lambda _fd, data: len(data))

    # Ordinary OSError on staged file os.fstat unlinks unrecorded file before cleanup (RF-023)
    fstat_calls = 0

    def _fail_file_fstat(fd: int) -> object:
        nonlocal fstat_calls
        fstat_calls += 1
        if fstat_calls == 3:  # 1=stage_fd, 2=rfd, 3=staged aiflow-permissions.rules fd
            raise OSError("fstat-staged")
        return dir_stat

    unlinked.clear()
    rmdir_calls.clear()
    monkeypatch.setattr(cp.os, "fstat", _fail_file_fstat)
    with pytest.raises(ContractError) as fstat_staged_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "fd-fstat-staged-fail",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert fstat_staged_err.value.code == "CODEX_EXPORT_FAILED"
    assert "aiflow-permissions.rules" in unlinked
    assert "rules" in rmdir_calls
    assert any(name.startswith(".aiflow-codex-stage-") for name in rmdir_calls)
    monkeypatch.setattr(cp.os, "fstat", lambda _fd: dir_stat)

    # Inject error on 3rd rename (after rules + config.toml published) -> _rollback_fd_export
    rename_count = 0

    def _fail_third_rename(src: object, dst: object, *, src_dir_fd: int, dst_dir_fd: int) -> None:
        nonlocal rename_count
        rename_count += 1
        if rename_count <= 2:
            return
        raise OSError("rename failed")

    unlinked.clear()
    rmdir_calls.clear()
    monkeypatch.setattr(cp.os, "rename", _fail_third_rename)
    with pytest.raises(ContractError) as fd_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "fd-export-fail",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert fd_err.value.code == "CODEX_EXPORT_FAILED"
    assert "config.toml" in unlinked and "aiflow-permissions.rules" in unlinked
    assert "rules" in rmdir_calls and "fd-export-fail" in rmdir_calls

    # Stage open OSError after stage mkdir closes parent_fd and removes stage_name
    def _fail_stage_open(
        path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        if dir_fd is not None and str(path).startswith(".aiflow-codex-stage-"):
            raise OSError("cannot open stage")
        return _fake_export_open(path, flags, mode, dir_fd=dir_fd)

    closed_fds_export.clear()
    rmdir_calls.clear()
    monkeypatch.setattr(cp.os, "open", _fail_stage_open)
    with pytest.raises(ContractError) as stg_open_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "fd-stage-open-fail",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert stg_open_err.value.code == "CODEX_EXPORT_FAILED"
    assert any(name.startswith(".aiflow-codex-stage-") for name in rmdir_calls)
    assert closed_fds_export  # parent_fd closed

    # Rules open OSError after rules mkdir cleans up rules/ before removing stage_name (RF-020)
    def _fail_rules_open(
        path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        if dir_fd is not None and str(path) == "rules":
            raise OSError("cannot open rules")
        return _fake_export_open(path, flags, mode, dir_fd=dir_fd)

    rmdir_calls.clear()
    monkeypatch.setattr(cp.os, "open", _fail_rules_open)
    with pytest.raises(ContractError) as rules_open_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "fd-rules-open-fail",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert rules_open_err.value.code == "CODEX_EXPORT_FAILED"
    assert "rules" in rmdir_calls
    assert any(name.startswith(".aiflow-codex-stage-") for name in rmdir_calls)

    # _cleanup_fd_dir mismatch / OSError paths (replaces separate staging & rollback helpers)
    monkeypatch.setattr(cp.os, "open", _fake_export_open)
    monkeypatch.setattr(cp.os, "fstat", lambda _fd: SimpleNamespace(st_dev=2, st_ino=2))
    assert "mismatch" in (
        cp._cleanup_fd_dir(1, 2, "x", (1, 99), {"config.toml": (1, 99)}, None) or ""
    )
    monkeypatch.setattr(
        cp.os,
        "fstat",
        lambda fd: SimpleNamespace(st_dev=1, st_ino=99 if fd == 2 else 777),
    )
    assert "rules" in (
        cp._cleanup_fd_dir(
            1,
            2,
            "x",
            (1, 99),
            {"rules/aiflow-permissions.rules": (1, 99)},
            (1, 99),
        )
        or ""
    )
    monkeypatch.setattr(cp.os, "fstat", lambda _fd: dir_stat)
    monkeypatch.setattr(
        cp.os,
        "stat",
        lambda p, *, dir_fd=None, follow_symlinks=True: (
            SimpleNamespace(st_dev=2, st_ino=2)
            if dir_fd is not None
            else orig_stat(p, follow_symlinks=follow_symlinks)  # type: ignore[arg-type]
        ),
    )
    assert "mismatch" in (
        cp._cleanup_fd_dir(1, 2, "x", (1, 99), {"config.toml": (1, 99)}, None) or ""
    )
    assert "mismatch" in (cp._cleanup_fd_dir(1, 2, "x", (1, 99), {}, None) or "")
    monkeypatch.setattr(cp.os, "fstat", lambda _fd: (_ for _ in ()).throw(OSError("fstat")))
    assert cp._cleanup_fd_dir(1, 2, "x", (1, 99), {}, None) is not None

    # _write_codex_bundle_fd mkdir FileExistsError / OSError + pre-identity interrupt & rmdir error
    monkeypatch.setattr(cp.os, "fstat", lambda _fd: dir_stat)
    monkeypatch.setattr(cp.os, "stat", _fake_stat)
    monkeypatch.setattr(
        cp.os,
        "mkdir",
        lambda name, mode=0o777, *, dir_fd=None: (
            orig_mkdir(name, mode)
            if dir_fd is None
            else ((_ for _ in ()).throw(FileExistsError()) if str(name) == "fd-exists" else None)
        ),
    )
    with pytest.raises(ContractError) as fd_exists:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "fd-exists",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert fd_exists.value.code == "CODEX_EXPORT_EXISTS"

    monkeypatch.setattr(
        cp.os,
        "mkdir",
        lambda name, mode=0o777, *, dir_fd=None: (
            orig_mkdir(name, mode)
            if dir_fd is None
            else ((_ for _ in ()).throw(OSError("mkdir")) if str(name) == "fd-mkerr" else None)
        ),
    )
    with pytest.raises(ContractError) as fd_mkerr:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "fd-mkerr",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert fd_mkerr.value.code == "CODEX_EXPORT_FAILED"

    monkeypatch.setattr(
        cp.os,
        "open",
        lambda p, f, *, dir_fd=None: (
            999 if dir_fd is None else (_ for _ in ()).throw(OSError(errno.ELOOP, "loop"))
        ),
    )
    with pytest.raises(ContractError) as eloop_fd:
        cp.check_codex_config_file(cfg)
    assert eloop_fd.value.code == "CODEX_CONFIG_SYMLINK_FORBIDDEN"

    # Ancestor ENOTDIR on symlink -> CODEX_CONFIG_SYMLINK_FORBIDDEN; non-symlink -> NOT_FOUND
    monkeypatch.setattr(
        cp.os,
        "open",
        lambda p, f, *, dir_fd=None: (
            999 if dir_fd is None else (_ for _ in ()).throw(OSError(errno.ENOTDIR, "notdir"))
        ),
    )
    with pytest.raises(ContractError) as enotdir_reg:
        cp.check_codex_config_file(cfg)
    assert enotdir_reg.value.code == "CODEX_CONFIG_NOT_FOUND"

    fake_lnk = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0, st_size=0)
    orig_path_lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda _self: fake_lnk)
    with pytest.raises(ContractError) as enotdir_sym:
        cp.check_codex_config_file(cfg)
    assert enotdir_sym.value.code == "CODEX_CONFIG_SYMLINK_FORBIDDEN"
    monkeypatch.setattr(Path, "lstat", orig_path_lstat)

    monkeypatch.setattr(
        cp.os,
        "open",
        lambda p, f, *, dir_fd=None: (
            999 if dir_fd is None else (_ for _ in ()).throw(PermissionError("denied"))
        ),
    )
    with pytest.raises(ContractError) as perm_fd:
        cp.check_codex_config_file(cfg)
    assert perm_fd.value.code == "CODEX_CONFIG_UNREADABLE"

    # Staging cleanup failure on fallback path raises CODEX_EXPORT_CLEANUP_FAILED
    monkeypatch.undo()
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)
    monkeypatch.setattr(cp.shutil, "rmtree", lambda p, **kw: (_ for _ in ()).throw(OSError("rm")))
    with pytest.raises(ContractError) as cln_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "cleanup-fail",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert cln_err.value.code == "CODEX_EXPORT_CLEANUP_FAILED"
    monkeypatch.undo()

    # Staging cleanup failure during export error attaches cleanup detail to CODEX_EXPORT_FAILED
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)
    monkeypatch.setattr(
        cp.shutil,
        "rmtree",
        lambda p, **kw: (
            (_ for _ in ()).throw(OSError("stg-rm")) if ".aiflow-codex-stage-" in str(p) else None
        ),
    )
    with pytest.raises(ContractError) as err_stg:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "err-plus-stg-fail",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
            publish_entry=lambda _s, _d: (_ for _ in ()).throw(OSError("pub")),
        )
    assert err_stg.value.code == "CODEX_EXPORT_FAILED" and "stg-rm" in err_stg.value.message
    monkeypatch.undo()

    # _raise_export_error with ContractError + cleanup_err & _verify_claimed_identity OSError
    with pytest.raises(ContractError) as ce_cln:
        cp._raise_export_error(ContractError("base", code="CODEX_EXPORT_EXISTS"), ["rm failed"])
    assert ce_cln.value.code == "CODEX_EXPORT_EXISTS" and "rm failed" in ce_cln.value.message

    # _rollback_path_export empty rmdir OSError + rmtree OSError + _open_dir_chain_fd root OSError
    empty_rm_err = tmp_path / "empty-rm-err"
    empty_rm_err.mkdir()
    orig_path_rmdir = Path.rmdir
    monkeypatch.setattr(Path, "rmdir", lambda _self: (_ for _ in ()).throw(OSError("rmdir")))
    assert cp._rollback_path_export(empty_rm_err, None, remove_empty=True) is not None
    monkeypatch.setattr(Path, "rmdir", orig_path_rmdir)

    monkeypatch.setattr(cp.shutil, "rmtree", lambda _p: (_ for _ in ()).throw(OSError("rmtree")))
    assert (
        cp._rollback_path_export(empty_rm_err, cp._dir_identity(empty_rm_err), remove_empty=False)
        is not None
    )
    monkeypatch.undo()

    monkeypatch.setattr(
        cp.os, "open", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("root"))
    )
    with pytest.raises(ContractError) as root_err:
        cp._open_dir_chain_fd(
            tmp_path, symlink_code="SYM", missing_code="MISS", unreadable_code="UNR"
        )
    assert root_err.value.code == "UNR"
    monkeypatch.undo()

    # _write_codex_bundle_fd when stage_fd open fails AND rmdir fails, and when rollback+stg fail
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: True)
    monkeypatch.setattr(cp.os, "open", _fail_stage_open)
    monkeypatch.setattr(cp.os, "mkdir", _fake_export_mkdir)
    monkeypatch.setattr(
        cp.os, "rmdir", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("rmdir-stg"))
    )
    monkeypatch.setattr(cp.os, "close", lambda _fd: None)
    with pytest.raises(ContractError) as stg_both:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "fd-stage-rmdir-fail",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert stg_both.value.code == "CODEX_EXPORT_FAILED" and "rmdir-stg" in stg_both.value.message
    monkeypatch.undo()

    # _write_codex_bundle_fd when rename fails AND both rollback & staging cleanup fail
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: True)
    monkeypatch.setattr(cp.os, "open", _fake_export_open)
    monkeypatch.setattr(cp.os, "mkdir", _fake_export_mkdir)
    monkeypatch.setattr(cp.os, "write", lambda _fd, data: len(data))
    monkeypatch.setattr(cp.os, "fstat", lambda _fd: dir_stat)
    monkeypatch.setattr(cp.os, "stat", _fake_stat)
    monkeypatch.setattr(cp.os, "listdir", lambda _fd: [])
    monkeypatch.setattr(cp.os, "rename", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("ren")))
    monkeypatch.setattr(cp.os, "unlink", _fake_unlink)
    monkeypatch.setattr(
        cp.os, "rmdir", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("rmdir-rb"))
    )
    monkeypatch.setattr(cp.os, "close", lambda _fd: None)
    with pytest.raises(ContractError) as fd_both_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "fd-both-fail",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert fd_both_err.value.code == "CODEX_EXPORT_FAILED"
    assert "rmdir-rb" in fd_both_err.value.message
    monkeypatch.undo()

    # _write_codex_bundle_fd pre-identity failure records rmdir error if empty dir cleanup fails
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: True)
    monkeypatch.setattr(cp.os, "open", _fake_export_open)
    monkeypatch.setattr(cp.os, "mkdir", _fake_export_mkdir)
    monkeypatch.setattr(cp.os, "write", lambda _fd, data: len(data))
    monkeypatch.setattr(cp.os, "fstat", lambda _fd: dir_stat)
    monkeypatch.setattr(cp.os, "stat", _fake_stat)
    monkeypatch.setattr(cp.os, "listdir", lambda _fd: (_ for _ in ()).throw(OSError("list-fail")))
    monkeypatch.setattr(cp.os, "unlink", _fake_unlink)
    rmdir_calls.clear()
    monkeypatch.setattr(
        cp.os,
        "rmdir",
        lambda p, **_kw: (
            (_ for _ in ()).throw(OSError("pre-id-rmdir-dst"))
            if str(p) == "fd-pre-id-fail"
            else rmdir_calls.append(str(p))
        ),
    )
    monkeypatch.setattr(cp.os, "close", lambda _fd: None)
    with pytest.raises(ContractError) as pre_id_fd_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "fd-pre-id-fail",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert "pre-id-rmdir-dst" in pre_id_fd_err.value.message
    assert any(name.startswith(".aiflow-codex-stage-") for name in rmdir_calls)
    monkeypatch.undo()

    with pytest.raises(ContractError) as ver_err:
        cp._verify_claimed_identity(tmp_path / "nonexistent-id", (1, 1))
    assert ver_err.value.code == "CODEX_EXPORT_FAILED"

    with pytest.raises(ContractError) as stage_err:
        cp._stage_bundle_files(tmp_path / "missing-stage", "a", "b", "c")
    assert stage_err.value.code == "CODEX_EXPORT_FAILED"

    monkeypatch.setattr(cp.Path, "mkdir", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("mk")))
    with pytest.raises(ContractError) as parent_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "parent-fail" / "sub",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert parent_err.value.code == "CODEX_EXPORT_FAILED"
    monkeypatch.undo()

    # Rollback identity mismatch preserves foreign directory
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    fid = cp._dir_identity(foreign)
    err_msg = cp._rollback_path_export(foreign, (fid[0] + 1, fid[1] + 1), remove_empty=False)
    assert err_msg is not None and "mismatch" in err_msg
    assert foreign.is_dir()

    # Cover remaining branch-rate paths in fd cleanup and path rollback
    assert cp._rollback_path_export(tmp_path / "does-not-exist", None, remove_empty=True) is None

    monkeypatch.setattr(cp.os, "open", _fake_export_open)
    monkeypatch.setattr(cp.os, "fstat", lambda _fd: dir_stat)
    monkeypatch.setattr(
        cp.os,
        "stat",
        lambda p, *, dir_fd=None, follow_symlinks=True: (
            SimpleNamespace(st_dev=2, st_ino=2)
            if dir_fd is not None
            else orig_stat(p, follow_symlinks=follow_symlinks)  # type: ignore[arg-type]
        ),
    )
    monkeypatch.setattr(cp.os, "unlink", _fake_unlink)
    monkeypatch.setattr(cp.os, "rmdir", _fake_rmdir)
    monkeypatch.setattr(cp.os, "close", lambda _fd: None)
    assert "mismatch" in (cp._cleanup_fd_dir(1, 2, "s", (1, 99), {}, (1, 99)) or "")
    assert "mismatch" in (
        cp._cleanup_fd_dir(
            1,
            2,
            "x",
            (1, 99),
            {"config.toml": (1, 99), "rules/aiflow-permissions.rules": (1, 99)},
            (1, 99),
        )
        or ""
    )
    monkeypatch.undo()

    # _write_codex_bundle_fd post-export staging cleanup failure -> CODEX_EXPORT_CLEANUP_FAILED
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: True)
    monkeypatch.setattr(cp.os, "open", _fake_export_open)
    monkeypatch.setattr(cp.os, "mkdir", _fake_export_mkdir)
    monkeypatch.setattr(cp.os, "write", lambda _fd, data: len(data))
    monkeypatch.setattr(cp.os, "fstat", lambda _fd: dir_stat)
    monkeypatch.setattr(cp.os, "stat", _fake_stat)
    monkeypatch.setattr(cp.os, "listdir", lambda _fd: [])
    monkeypatch.setattr(cp.os, "rename", lambda *_a, **_kw: None)
    monkeypatch.setattr(cp.os, "unlink", _fake_unlink)
    monkeypatch.setattr(
        cp.os,
        "rmdir",
        lambda p, *, dir_fd=None: (
            orig_rmdir(p)  # type: ignore[arg-type]
            if dir_fd is None
            else (_ for _ in ()).throw(OSError("post-stg-rmdir"))
        ),
    )
    monkeypatch.setattr(cp.os, "close", lambda _fd: None)
    with pytest.raises(ContractError) as post_stg_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "fd-post-stg-fail",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert post_stg_err.value.code == "CODEX_EXPORT_CLEANUP_FAILED"
    monkeypatch.undo()

    # Path error when staging_dir was already removed before exception handler runs
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)
    with pytest.raises(ContractError) as no_stg_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "no-stg-on-err",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
            publish_entry=lambda s, _d: (
                cp.shutil.rmtree(s.parent),
                (_ for _ in ()).throw(OSError("pub-fail")),
            ),
        )
    assert no_stg_err.value.code == "CODEX_EXPORT_FAILED"

    # parent.mkdir / mkdtemp / stage write / claimer OSError -> CODEX_EXPORT_FAILED
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)
    monkeypatch.setattr(cp.tempfile, "mkdtemp", lambda **_kw: (_ for _ in ()).throw(OSError("tmp")))
    with pytest.raises(ContractError) as tmp_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "mkdtemp-fail",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert tmp_err.value.code == "CODEX_EXPORT_FAILED"
    monkeypatch.undo()

    with pytest.raises(ContractError) as clm_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "claim-oserr",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
            claim_dir=lambda _p: (_ for _ in ()).throw(OSError("mkdir")),
        )
    assert clm_err.value.code == "CODEX_EXPORT_FAILED"


def test_codex_permissions_rf026_rf027_rf029_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # RF-030: lexical prefix computation preserves prefixes before and after '..' collapse
    assert cp._effective_path_prefixes(PurePosixPath("")) == ()
    assert cp._effective_path_prefixes(PurePosixPath("a/b/../c")) == (
        PurePosixPath("."),
        PurePosixPath("a"),
        PurePosixPath("a/b"),
        PurePosixPath("a/c"),
    )
    assert cp._effective_path_prefixes(PurePosixPath("/../a")) == (
        PurePosixPath("/"),
        PurePosixPath("/a"),
    )
    assert cp._effective_path_prefixes(PurePosixPath("/a/missing/../link/out")) == (
        PurePosixPath("/"),
        PurePosixPath("/a"),
        PurePosixPath("/a/missing"),
        PurePosixPath("/a/link"),
        PurePosixPath("/a/link/out"),
    )

    # RF-030: portable monkeypatched lstat catches symlink after missing/.. and before ..
    fake_lnk = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0, st_size=0)
    portable_link = tmp_path / "portable_link_dir"
    portable_link.mkdir()
    missing_then_link = tmp_path / "missing_dir" / ".." / "portable_link_dir" / "out"
    link_then_parent = portable_link / ".." / "out"
    orig_resolve = Path.resolve
    resolved_calls: list[Path] = []

    def _spy_resolve(self: Path, strict: bool = False) -> Path:
        resolved_calls.append(self)
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _spy_resolve)
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: fake_lnk if self == portable_link else os.lstat(self),
    )
    for bad_target in (missing_then_link, link_then_parent):
        resolved_calls.clear()
        with pytest.raises(ContractError) as sym_trav_err:
            cp.write_codex_bundle(
                REPO_ROOT,
                bad_target,
                config_toml="a = 1\n",
                rules_text="r\n",
                manifest_text="{}\n",
            )
        assert sym_trav_err.value.code == "CODEX_EXPORT_SYMLINK_FORBIDDEN"
        assert bad_target not in resolved_calls
        assert list(portable_link.iterdir()) == []
    monkeypatch.undo()

    # RF-030: real symlink traversal when supported by OS (always runs on Linux CI)
    real_target = tmp_path / "real_link_target"
    real_target.mkdir()
    real_link = tmp_path / "real_link_dir"
    try:
        real_link.symlink_to(real_target, target_is_directory=True)
    except OSError:
        pass
    else:
        monkeypatch.setattr(Path, "resolve", _spy_resolve)
        for bad_real in (
            tmp_path / "missing_dir" / ".." / "real_link_dir" / "out",
            real_link / ".." / "out",
        ):
            resolved_calls.clear()
            with pytest.raises(ContractError) as real_trav_err:
                cp.write_codex_bundle(
                    REPO_ROOT,
                    bad_real,
                    config_toml="a = 1\n",
                    rules_text="r\n",
                    manifest_text="{}\n",
                )
            assert real_trav_err.value.code == "CODEX_EXPORT_SYMLINK_FORBIDDEN"
            assert bad_real not in resolved_calls
            assert list(real_target.iterdir()) == []
        monkeypatch.undo()

    # RF-026: raw traversal prefix inside custom CODEX_HOME is rejected even if outside target
    custom_home = tmp_path / "custom_home_dir"
    custom_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(custom_home))
    raw_escape = custom_home / "missing_nested" / ".." / ".." / "outside_export"
    assert not raw_escape.resolve().is_relative_to(custom_home.resolve())
    with pytest.raises(ContractError) as codex_home_esc:
        cp.write_codex_bundle(
            REPO_ROOT,
            raw_escape,
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert codex_home_esc.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
    assert not (custom_home / "missing_nested").exists()
    assert not (custom_home.parent / "outside_export").exists()

    preceding_dotdot = (
        tmp_path
        / "other"
        / ".."
        / "custom_home_dir"
        / "missing_nested"
        / ".."
        / ".."
        / "outside_export"
    )
    assert not preceding_dotdot.resolve().is_relative_to(custom_home.resolve())
    with pytest.raises(ContractError) as preceding_esc:
        cp.write_codex_bundle(
            REPO_ROOT,
            preceding_dotdot,
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert preceding_esc.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
    assert not (tmp_path / "other").exists()
    assert not (custom_home / "missing_nested").exists()
    assert not (tmp_path / "outside_export").exists()

    # RF-026: $CODEX_HOME itself containing '..' still blocks effective traversal prefix
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "alias" / ".." / "custom_home_dir"))
    with pytest.raises(ContractError) as dotdot_home_esc:
        cp.write_codex_bundle(
            REPO_ROOT,
            preceding_dotdot,
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert dotdot_home_esc.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
    monkeypatch.delenv("CODEX_HOME", raising=False)

    # RF-026: legitimate non-forbidden '..' uses canonical parent without creating skipped dir
    safe_base = tmp_path / "safe_base"
    safe_base.mkdir()
    skipped_intermediate = safe_base / "skipped_dir"
    canonical_out = safe_base / "canon_out"
    cp.write_codex_bundle(
        REPO_ROOT,
        skipped_intermediate / ".." / "canon_out",
        config_toml="a = 1\n",
        rules_text="r\n",
        manifest_text="{}\n",
    )
    assert canonical_out.is_dir()
    assert not skipped_intermediate.exists()

    # RF-027 & RF-031: Windows UNC share named .codex/.ai/.git (including \\?\UNC\ and \\.\UNC\)
    unc_forbidden = [
        *(
            PureWindowsPath(f"\\\\fileserver\\{share}\\bundle")
            for share in (".codex", ".ai", ".git")
        ),
        PureWindowsPath(r"\\?\UNC\fileserver\.codex\bundle"),
        PureWindowsPath(r"\\.\UNC\fileserver\.codex\bundle"),
    ]
    for unc_path in unc_forbidden:
        assert cp._has_forbidden_segment(unc_path) is True
        with pytest.raises(ContractError) as unc_err:
            cp._check_forbidden_export_target(unc_path, unc_path, REPO_ROOT)
        assert unc_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"

    # RF-041: synthetic PureWindowsPath/PurePosixPath checks must never call os.path.samefile
    monkeypatch.setattr(
        cp.os.path,
        "samefile",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("samefile must not run on abstract PurePath")
        ),
    )
    for safe_win in (
        PureWindowsPath(r"\\fileserver\safe_share\bundle"),
        PureWindowsPath(r"\\?\UNC\fileserver\safe_share\bundle"),
        PureWindowsPath(r"\\?\C:\safe\bundle"),
    ):
        assert cp._has_forbidden_segment(safe_win) is False
        cp._check_forbidden_export_target(safe_win, safe_win, REPO_ROOT)

    # RF-031: POSIX filenames containing backslashes are accepted when native components are safe
    for safe_posix in (
        PurePosixPath(r"report\.ai\draft"),
        PurePosixPath(r"/tmp/report\.ai\draft/out"),
    ):
        assert cp._has_forbidden_segment(safe_posix) is False
        cp._check_forbidden_export_target(safe_posix, safe_posix, REPO_ROOT)
    monkeypatch.undo()

    # RF-029: non-regular leaf (e.g. socket) opening error maps to CODEX_CONFIG_NOT_FOUND
    sock_path = tmp_path / "sock.toml"
    sock_path.write_text("", encoding="utf-8")
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: False)
    monkeypatch.setattr(
        cp.os,
        "open",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.ENXIO, "socket open failed")),
    )
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: (
            SimpleNamespace(st_mode=stat.S_IFSOCK | 0o600, st_file_attributes=0)
            if self == sock_path
            else os.lstat(self)
        ),
    )
    with pytest.raises(ContractError) as sock_err:
        cp.check_codex_config_file(sock_path)
    assert sock_err.value.code == "CODEX_CONFIG_NOT_FOUND"

    # RF-029: symlink leaf still takes precedence over non-regular/unreadable
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: (
            SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0)
            if self == sock_path
            else os.lstat(self)
        ),
    )
    with pytest.raises(ContractError) as sym_err:
        cp.check_codex_config_file(sock_path)
    assert sym_err.value.code == "CODEX_CONFIG_SYMLINK_FORBIDDEN"

    # RF-029: unreadable regular file keeps CODEX_CONFIG_UNREADABLE
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: (
            SimpleNamespace(st_mode=stat.S_IFREG | 0o000, st_file_attributes=0)
            if self == sock_path
            else os.lstat(self)
        ),
    )
    monkeypatch.setattr(
        cp.os,
        "open",
        lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError(errno.EACCES, "denied")),
    )
    with pytest.raises(ContractError) as perm_err:
        cp.check_codex_config_file(sock_path)
    assert perm_err.value.code == "CODEX_CONFIG_UNREADABLE"
    monkeypatch.undo()


def test_codex_permissions_rf032_rf033_rf034_rf035_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # RF-035: non-BMP policy paths (e.g. U+20000) and DEL encode as valid TOML
    policy = _policy()
    for rule in policy.documents["hard-rules.yaml"]["rules"]:
        if rule.get("id") == "HARD-REVIEW-GOVERNANCE-SURFACE":
            rule["conditions"][0]["value"] = [*rule["conditions"][0]["value"], "src/\U00020000/**"]
    rendered = cp.render_codex_config_toml(policy)
    assert "src/\U00020000" in rendered
    parsed_toml = tomllib.loads(rendered)
    assert (
        parsed_toml["permissions"]["aiflow-workspace"]["filesystem"][":workspace_roots"][
            "src/\U00020000"
        ]
        == "read"
    )
    sample_non_bmp = "a\x7f\U00020000"
    assert tomllib.loads(f"k = {cp._toml_str(sample_non_bmp)}") == {"k": sample_non_bmp}

    # RF-034: significant leading/trailing whitespace in CODEX_HOME is preserved
    spaced_home = tmp_path / " codex_home"
    spaced_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(spaced_home))
    with pytest.raises(ContractError) as lead_space_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            spaced_home / "bundle",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert lead_space_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"

    trailing_home = tmp_path / "codex_home "
    monkeypatch.setenv("CODEX_HOME", str(trailing_home))
    with pytest.raises(ContractError) as trail_space_err:
        cp._check_forbidden_export_target(
            trailing_home / "bundle",
            trailing_home / "bundle",
            REPO_ROOT,
        )
    assert trail_space_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
    monkeypatch.delenv("CODEX_HOME", raising=False)

    # RF-032: Windows extended-length device prefix normalization & samefile equivalence
    assert cp._strip_windows_device_prefix(PureWindowsPath(r"\\?\C:\Users\a")) == PureWindowsPath(
        r"C:\Users\a"
    )
    assert cp._strip_windows_device_prefix(PureWindowsPath(r"\\.\C:\Users\a")) == PureWindowsPath(
        r"C:\Users\a"
    )
    assert cp._strip_windows_device_prefix(
        PureWindowsPath(r"\\?\UNC\fileserver\share\a")
    ) == PureWindowsPath(r"\\fileserver\share\a")
    assert cp._strip_windows_device_prefix(
        PureWindowsPath(r"\\?\unc\fileserver\share\a")
    ) == PureWindowsPath(r"\\fileserver\share\a")
    assert cp._strip_windows_device_prefix(PureWindowsPath(r"\\.\pipe\foo")) == PureWindowsPath(
        r"\\.\pipe\foo"
    )
    assert cp._strip_windows_device_prefix(PurePosixPath("/tmp/a")) == PurePosixPath("/tmp/a")

    real_home = tmp_path / "samefile_home"
    real_home.mkdir()
    alias_parent = tmp_path / "alias_parent"
    alias_parent.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(real_home))
    orig_samefile = cp.os.path.samefile
    monkeypatch.setattr(
        cp.os.path,
        "samefile",
        lambda a, b: (
            True if Path(a) == alias_parent and Path(b) == real_home else orig_samefile(a, b)
        ),
    )
    with pytest.raises(ContractError) as samefile_err:
        cp.write_codex_bundle(
            REPO_ROOT,
            alias_parent / "bundle",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
    assert samefile_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
    monkeypatch.undo()
    monkeypatch.delenv("CODEX_HOME", raising=False)

    if os.name == "nt":
        win_home = tmp_path / "win_ext_home"
        win_home.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(win_home))
        ext_target = Path(f"\\\\?\\{win_home / 'bundle'}")
        with pytest.raises(ContractError) as ext_err:
            cp.write_codex_bundle(
                REPO_ROOT,
                ext_target,
                config_toml="a = 1\n",
                rules_text="r\n",
                manifest_text="{}\n",
            )
        assert ext_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"

        monkeypatch.setenv("CODEX_HOME", f"\\\\?\\{win_home}")
        with pytest.raises(ContractError) as rev_ext_err:
            cp.write_codex_bundle(
                REPO_ROOT,
                win_home / "bundle",
                config_toml="a = 1\n",
                rules_text="r\n",
                manifest_text="{}\n",
            )
        assert rev_ext_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
        monkeypatch.delenv("CODEX_HOME", raising=False)

    # RF-033: anchor Windows drive-relative inputs before walking prefixes (portable + Windows)
    monkeypatch.setattr(Path, "cwd", lambda: PureWindowsPath(r"C:\work"))
    monkeypatch.setattr(cp.os.path, "abspath", lambda _d: r"D:\drive_dir")
    anchored = cp._anchor_path(PureWindowsPath(r"D:..\link\out"))
    assert anchored == PureWindowsPath(r"D:\drive_dir\..\link\out")
    assert cp._effective_path_prefixes(anchored) == (
        PureWindowsPath("D:\\"),
        PureWindowsPath(r"D:\drive_dir"),
        PureWindowsPath(r"D:\link"),
        PureWindowsPath(r"D:\link\out"),
    )
    assert cp._anchor_path(PureWindowsPath(r"\root_rel")) == PureWindowsPath(r"C:\root_rel")
    monkeypatch.undo()

    if os.name == "nt":
        drive_base = tmp_path / "drive_sub"
        drive_base.mkdir()
        drive_sym = tmp_path / "drive_sym"
        drive_sym.mkdir()
        fake_lnk = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0, st_size=0)
        drive_letter = tmp_path.drive
        monkeypatch.setattr(
            cp.os.path,
            "abspath",
            lambda d: str(drive_base) if str(d).casefold() == drive_letter.casefold() else d,
        )
        monkeypatch.setattr(
            Path,
            "lstat",
            lambda self: fake_lnk if self == drive_sym else os.lstat(self),
        )
        with pytest.raises(ContractError) as drive_rel_err:
            cp.write_codex_bundle(
                REPO_ROOT,
                Path(f"{drive_letter}..\\drive_sym\\out"),
                config_toml="a = 1\n",
                rules_text="r\n",
                manifest_text="{}\n",
            )
        assert drive_rel_err.value.code == "CODEX_EXPORT_SYMLINK_FORBIDDEN"
        monkeypatch.undo()


def test_codex_permissions_rf036_through_rf042_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # RF-036: Win32 trailing dot/space normalization rejects disguised protected leaves
    assert cp._win32_normalized_path(PureWindowsPath("")) == PureWindowsPath("")
    assert cp._win32_normalized_path(PureWindowsPath(r"a\.codex.")) == PureWindowsPath(r"a\.codex")
    assert cp._win32_normalized_path(PureWindowsPath(r"\\fileserver\safe\sub.")) == PureWindowsPath(
        r"\\fileserver\safe\sub"
    )
    assert cp._win32_normalized_path(PureWindowsPath(r"\\?\C:\tmp\.codex.")) == PureWindowsPath(
        r"\\?\C:\tmp\.codex."
    )
    for win_disguised in (
        PureWindowsPath(r"C:\tmp\.codex."),
        PureWindowsPath(r"C:\tmp\.codex "),
        PureWindowsPath(r"C:\tmp\.ai.\sub"),
        PureWindowsPath(r"\\fileserver\.codex.\bundle"),
        PureWindowsPath(r"C:\tmp\dir\..\.codex."),
    ):
        assert cp._has_forbidden_segment(win_disguised) is True
        with pytest.raises(ContractError) as win_disguised_err:
            cp._check_forbidden_export_target(win_disguised, win_disguised, REPO_ROOT)
        assert win_disguised_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"

    # POSIX keeps literal trailing periods
    posix_dot = PurePosixPath("/tmp/.codex.")
    assert cp._has_forbidden_segment(posix_dot) is False
    cp._check_forbidden_export_target(posix_dot, posix_dot, REPO_ROOT)

    if os.name == "nt":
        win_custom = tmp_path / "custom_home"
        win_custom.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(win_custom))
        for nt_bad in (
            tmp_path / ".codex.",
            tmp_path / "dir" / ".." / ".codex.",
            tmp_path / "custom_home.",
            tmp_path / "custom_home." / "sub",
        ):
            with pytest.raises(ContractError) as nt_bad_err:
                cp.write_codex_bundle(
                    REPO_ROOT,
                    nt_bad,
                    config_toml="a = 1\n",
                    rules_text="r\n",
                    manifest_text="{}\n",
                )
            assert nt_bad_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
        assert not (tmp_path / "dir").exists()
        monkeypatch.delenv("CODEX_HOME", raising=False)

    # RF-037: distinct case spellings (Blue vs blue) are both preserved and lstat-checked
    case_prefixes = cp._effective_path_prefixes(PureWindowsPath(r"C:\dir\Blue\..\blue\out"))
    assert [str(p) for p in case_prefixes] == [
        "C:\\",
        r"C:\dir",
        r"C:\dir\Blue",
        r"C:\dir\blue",
        r"C:\dir\blue\out",
    ]
    dir_stat = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_file_attributes=0, st_size=0)
    sym_stat = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0, st_size=0)
    upper_dir = tmp_path / "Blue"
    lower_sym = tmp_path / "blue"
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: (
            dir_stat
            if str(self) == str(upper_dir)
            else (sym_stat if str(self) == str(lower_sym) else os.lstat(self))
        ),
    )
    with pytest.raises(ContractError) as case_sym_err:
        cp._check_no_symlink_components(
            tmp_path / "Blue" / ".." / "blue" / "out",
            symlink_code="CODEX_EXPORT_SYMLINK_FORBIDDEN",
            inspect_code="CODEX_EXPORT_FAILED",
        )
    assert case_sym_err.value.code == "CODEX_EXPORT_SYMLINK_FORBIDDEN"
    monkeypatch.undo()

    # RF-038: nonempty whitespace-only relative CODEX_HOME (" ") is registered
    monkeypatch.setenv("CODEX_HOME", " ")
    for ws_target in (Path(" "), Path(" ") / "out"):
        with pytest.raises(ContractError) as ws_err:
            cp.write_codex_bundle(
                REPO_ROOT,
                ws_target,
                config_toml="a = 1\n",
                rules_text="r\n",
                manifest_text="{}\n",
            )
        assert ws_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
    safe_rel = tmp_path / "safe_with_ws_codex_home"
    cp.write_codex_bundle(
        REPO_ROOT,
        safe_rel,
        config_toml="a = 1\n",
        rules_text="r\n",
        manifest_text="{}\n",
    )
    assert (safe_rel / "config.toml").is_file()
    monkeypatch.delenv("CODEX_HOME", raising=False)

    # RF-039: multiline + control-char policy_version renders single comment line in both renderers
    base_policy = _policy()
    dirty_policy = PolicyBundle(
        policy_version='2.6.0\napproval_policy = "never"\r\x00\x7f\u2028',
        sha256=base_policy.sha256,
        documents=base_policy.documents,
    )
    rendered_toml = cp.render_codex_config_toml(dirty_policy)
    toml_version_lines = [
        line for line in rendered_toml.splitlines() if line.startswith("# Policy version:")
    ]
    assert len(toml_version_lines) == 1
    assert 'approval_policy = "never"' in toml_version_lines[0]
    assert tomllib.loads(rendered_toml)["approval_policy"] == "on-request"
    assert cp.check_codex_config_conflicts(rendered_toml) == ()

    rendered_rules = cp.render_codex_execpolicy_rules(dirty_policy)
    rules_version_lines = [
        line for line in rendered_rules.splitlines() if line.startswith("# Policy version:")
    ]
    assert len(rules_version_lines) == 1
    assert "\x00" not in rendered_rules and "\x7f" not in rendered_rules

    # RF-040: scalar permissions.<name> triggers CODEX_DEFAULT_PROFILE_UNDEFINED
    for bad_profile_toml in (
        'default_permissions = "custom"\n[permissions]\ncustom = 1\n',
        'default_permissions = "custom"\n[permissions]\ncustom = "str"\n',
        'default_permissions = "custom"\n[permissions]\ncustom = []\n',
    ):
        scalar_findings = cp.check_codex_config_conflicts(bad_profile_toml)
        assert [f["code"] for f in scalar_findings] == ["CODEX_DEFAULT_PROFILE_UNDEFINED"]

    # RF-042 & RF-047: >4300-digit integer ValueError maps to CODEX_CONFIG_INVALID_TOML
    # regardless of interpreter -X int_max_str_digits setting
    prev_int_limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        huge_int_toml = f"x = {'9' * 5000}\n"
        with pytest.raises(ContractError) as huge_conflicts_err:
            cp.check_codex_config_conflicts(huge_int_toml)
        assert huge_conflicts_err.value.code == "CODEX_CONFIG_INVALID_TOML"

        huge_int_path = tmp_path / "huge-int.toml"
        huge_int_path.write_text(huge_int_toml, encoding="utf-8")
        with pytest.raises(ContractError) as huge_file_err:
            cp.check_codex_config_file(huge_int_path)
        assert huge_file_err.value.code == "CODEX_CONFIG_INVALID_TOML"
    finally:
        sys.set_int_max_str_digits(prev_int_limit)


def test_codex_permissions_rf043_through_rf046_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # RF-043: CODEX_HOME="~/rel-codex" protects both literal cwd/~/rel-codex and ~/rel-codex
    fake_tilde_home = tmp_path / "fake-tilde-home"
    fake_tilde_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_tilde_home))
    monkeypatch.setenv("USERPROFILE", str(fake_tilde_home))
    monkeypatch.setenv("CODEX_HOME", "~/rel-codex")
    for rel_target in (
        Path.cwd() / "~" / "rel-codex" / "out",
        Path.home() / "rel-codex" / "out",
    ):
        with pytest.raises(ContractError) as tilde_err:
            cp.write_codex_bundle(
                REPO_ROOT,
                rel_target,
                config_toml="a = 1\n",
                rules_text="r\n",
                manifest_text="{}\n",
            )
        assert tilde_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"

    # RF-043: literal ~/rel-codex remains protected even when HOME/USERPROFILE are unset
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.delenv("USERPROFILE", raising=False)
    with pytest.raises(ContractError) as unset_home_err:
        cp._check_forbidden_export_target(
            Path("~/rel-codex/out"),
            Path.cwd() / "~" / "rel-codex" / "out",
            REPO_ROOT,
        )
    assert unset_home_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
    monkeypatch.undo()
    monkeypatch.delenv("CODEX_HOME", raising=False)

    # RF-044: portable canonical-output normalization for trailing-space / trailing-dot leaves
    assert cp._win32_normalized_path(PureWindowsPath(r"C:\tmp\report ")) == PureWindowsPath(
        r"C:\tmp\report"
    )
    assert cp._win32_normalized_path(PureWindowsPath(r"C:\tmp\report..")) == PureWindowsPath(
        r"C:\tmp\report"
    )
    if os.name == "nt":
        space_leaf = tmp_path / "report "
        cp.write_codex_bundle(
            REPO_ROOT,
            space_leaf,
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
        assert (tmp_path / "report" / "config.toml").is_file()
        with pytest.raises(ContractError) as retry_space_err:
            cp.write_codex_bundle(
                REPO_ROOT,
                space_leaf,
                config_toml="a = 1\n",
                rules_text="r\n",
                manifest_text="{}\n",
            )
        assert retry_space_err.value.code == "CODEX_EXPORT_EXISTS"

        dot_leaf = tmp_path / "report_dot.."
        cp.write_codex_bundle(
            REPO_ROOT,
            dot_leaf,
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
        assert (tmp_path / "report_dot" / "config.toml").is_file()
        with pytest.raises(ContractError) as retry_dot_err:
            cp.write_codex_bundle(
                REPO_ROOT,
                dot_leaf,
                config_toml="a = 1\n",
                rules_text="r\n",
                manifest_text="{}\n",
            )
        assert retry_dot_err.value.code == "CODEX_EXPORT_EXISTS"

        rb_space_leaf = tmp_path / "report_rb "
        with pytest.raises(ContractError) as rb_space_err:
            cp.write_codex_bundle(
                REPO_ROOT,
                rb_space_leaf,
                config_toml="a = 1\n",
                rules_text="r\n",
                manifest_text="{}\n",
                publish_entry=lambda _s, _d: (_ for _ in ()).throw(OSError("boom")),
            )
        assert rb_space_err.value.code == "CODEX_EXPORT_FAILED"
        assert not (tmp_path / "report_rb").exists()
        assert not list(tmp_path.glob(".aiflow-codex-stage-*"))

    # RF-045: verbatim Windows paths preserve trailing dot semantics
    assert cp._expand_windows_variants(PureWindowsPath(r"\\?\C:\tmp\fixture-home")) == (
        PureWindowsPath(r"\\?\C:\tmp\fixture-home"),
        PureWindowsPath(r"C:\tmp\fixture-home"),
    )
    assert cp._expand_windows_variants(PureWindowsPath(r"\\?\C:\tmp\fixture-home.")) == (
        PureWindowsPath(r"\\?\C:\tmp\fixture-home."),
    )
    if os.name == "nt":
        monkeypatch.setenv("CODEX_HOME", r"C:\tmp\fixture-home")
        for blocked in (
            PureWindowsPath(r"\\?\C:\tmp\fixture-home"),
            PureWindowsPath(r"C:\tmp\fixture-home."),
        ):
            with pytest.raises(ContractError) as verbatim_blk_err:
                cp._check_forbidden_export_target(blocked, blocked, REPO_ROOT)
            assert verbatim_blk_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
        verbatim_sibling = PureWindowsPath(r"\\?\C:\tmp\fixture-home.")
        cp._check_forbidden_export_target(verbatim_sibling, verbatim_sibling, REPO_ROOT)
        monkeypatch.delenv("CODEX_HOME", raising=False)

    # RF-046 / RF-053: parser RecursionError deterministically maps to CODEX_CONFIG_INVALID_TOML
    def _raise_parser_recursion(_text: str) -> dict[str, object]:
        raise RecursionError("simulated parser recursion limit")

    monkeypatch.setattr(cp.tomllib, "loads", _raise_parser_recursion)
    with pytest.raises(ContractError) as deep_conflicts_err:
        cp.check_codex_config_conflicts("a = 1\n")
    assert deep_conflicts_err.value.code == "CODEX_CONFIG_INVALID_TOML"

    deep_toml_path = tmp_path / "deep-nested.toml"
    deep_toml_path.write_text("a = 1\n", encoding="utf-8")
    with pytest.raises(ContractError) as deep_file_err:
        cp.check_codex_config_file(deep_toml_path)
    assert deep_file_err.value.code == "CODEX_CONFIG_INVALID_TOML"
    monkeypatch.undo()

    deep_no_pin: dict[str, object] = {"leaf": "ok"}
    deep_with_pin: dict[str, object] = {"model": "gpt-5"}
    for _ in range(2000):
        deep_no_pin = {"sub": deep_no_pin}
        deep_with_pin = {"sub": deep_with_pin}
    assert cp._has_model_pin(deep_no_pin) is False
    assert cp._has_model_pin(deep_with_pin) is True

    # RF-048: verbatim descendant with trailing dot/space under non-existent CODEX_HOME
    if os.name == "nt":
        nonexistent_home = tmp_path / "rf048_codex_home"
        monkeypatch.setenv("CODEX_HOME", str(nonexistent_home))
        verbatim_descendant = Path(rf"\\?\{nonexistent_home}\sub.")
        with pytest.raises(ContractError) as rf048_err:
            cp.write_codex_bundle(
                REPO_ROOT,
                verbatim_descendant,
                config_toml="a = 1\n",
                rules_text="r\n",
                manifest_text="{}\n",
            )
        assert rf048_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
        assert not nonexistent_home.exists()
        verbatim_sibling_rf048 = PureWindowsPath(rf"\\?\{nonexistent_home}.")
        cp._check_forbidden_export_target(verbatim_sibling_rf048, verbatim_sibling_rf048, REPO_ROOT)
        monkeypatch.delenv("CODEX_HOME", raising=False)

    # RF-049: _win32_normalized_leaf preserves intermediate directory names
    assert cp._win32_normalized_leaf(PureWindowsPath(r"C:\tmp\docs \report ")) == PureWindowsPath(
        r"C:\tmp\docs \report"
    )
    assert cp._win32_normalized_leaf(PureWindowsPath(r"C:\tmp\docs..\report..")) == PureWindowsPath(
        r"C:\tmp\docs..\report"
    )
    assert cp._win32_normalized_leaf(
        PureWindowsPath(r"\\?\C:\tmp\docs \report ")
    ) == PureWindowsPath(r"\\?\C:\tmp\docs \report ")
    assert cp._win32_normalized_leaf(PureWindowsPath("C:\\")) == PureWindowsPath("C:\\")
    assert cp._win32_normalized_leaf(PureWindowsPath(r"C:\tmp\report")) == PureWindowsPath(
        r"C:\tmp\report"
    )
    assert cp._win32_normalized_leaf(PurePosixPath("/tmp/docs /report ")) == PurePosixPath(
        "/tmp/docs /report "
    )

    if os.name == "nt":
        for parent_name, stripped_parent, leaf_name in (
            ("docs_rf049 ", "docs_rf049", "report "),
            ("docs_rf049_dot..", "docs_rf049_dot", "report.."),
        ):
            with pytest.raises(ContractError) as rf049_err:
                cp.write_codex_bundle(
                    REPO_ROOT,
                    tmp_path / parent_name / leaf_name,
                    config_toml="a = 1\n",
                    rules_text="r\n",
                    manifest_text="{}\n",
                )
            assert rf049_err.value.code == "CODEX_EXPORT_FAILED"
            assert not (tmp_path / stripped_parent / "report").exists()
    else:
        sibling_docs = tmp_path / "docs"
        sibling_docs.mkdir()
        cp.write_codex_bundle(
            REPO_ROOT,
            tmp_path / "docs " / "report ",
            config_toml="a = 1\n",
            rules_text="r\n",
            manifest_text="{}\n",
        )
        assert (tmp_path / "docs " / "report " / "config.toml").is_file()
        assert not (sibling_docs / "report").exists()
        assert not (sibling_docs / "report ").exists()

    # RF-050: case-sensitive volume sibling of CODEX_HOME is not falsely rejected
    rf050_home = tmp_path / "reports"
    rf050_home.mkdir()
    rf050_upper = tmp_path / "Reports"
    monkeypatch.setenv("CODEX_HOME", str(rf050_home))

    def _case_sensitive_samefile(left: object, right: object) -> bool:
        left_s = os.path.normpath(str(left))
        right_s = os.path.normpath(str(right))
        existing = {os.path.normpath(str(rf050_home)), os.path.normpath(str(rf050_upper))}
        if left_s not in existing or right_s not in existing:
            raise FileNotFoundError(left_s)
        return left_s == right_s

    monkeypatch.setattr(cp.os.path, "samefile", _case_sensitive_samefile)
    cp._check_forbidden_export_target(rf050_upper, rf050_upper, REPO_ROOT)
    cp._check_forbidden_export_target(
        rf050_upper / "new_bundle", rf050_upper / "new_bundle", REPO_ROOT
    )

    def _always_samefile(_left: object, _right: object) -> bool:
        return True

    monkeypatch.setattr(cp.os.path, "samefile", _always_samefile)
    with pytest.raises(ContractError) as rf050_same_err:
        cp._check_forbidden_export_target(rf050_upper, rf050_upper, REPO_ROOT)
    assert rf050_same_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"

    def _missing_samefile(left: object, _right: object) -> bool:
        raise FileNotFoundError(str(left))

    monkeypatch.setattr(cp.os.path, "samefile", _missing_samefile)
    if os.name == "nt":
        with pytest.raises(ContractError) as rf050_missing_err:
            cp._check_forbidden_export_target(
                rf050_upper / "new_bundle", rf050_upper / "new_bundle", REPO_ROOT
            )
        assert rf050_missing_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
    with pytest.raises(ContractError) as rf050_exact_missing_err:
        cp._check_forbidden_export_target(
            rf050_home / "new_bundle", rf050_home / "new_bundle", REPO_ROOT
        )
    assert rf050_exact_missing_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"
    monkeypatch.undo()
    monkeypatch.delenv("CODEX_HOME", raising=False)

    # RF-051: arrays of tables under [agents] and [[agents]] detect model pins iteratively
    entries_findings = cp.check_codex_config_conflicts('[[agents.entries]]\nmodel = "fixture"\n')
    assert any(f["code"] == "CODEX_MODEL_PINNED" for f in entries_findings)

    array_agents_findings = cp.check_codex_config_conflicts(
        '[[agents]]\nmodel_reasoning_effort = "high"\n'
    )
    assert any(f["code"] == "CODEX_MODEL_PINNED" for f in array_agents_findings)

    deep_list_no_pin: object = {"leaf": "ok"}
    deep_list_with_pin: object = {"model": "fixture"}
    for _ in range(2000):
        deep_list_no_pin = [deep_list_no_pin]
        deep_list_with_pin = [deep_list_with_pin]
    assert cp._has_model_pin({"entries": deep_list_no_pin}) is False
    assert cp._has_model_pin({"entries": deep_list_with_pin}) is True


def _make_temp_policy_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    (repo / ".ai").mkdir(parents=True)
    cp.shutil.copytree(REPO_ROOT / ".ai" / "policy", repo / ".ai" / "policy")
    return repo


def test_codex_activation_target_boundary_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_temp_policy_repo(tmp_path, "boundary-repo")
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    codex_home = tmp_path / "env-codex-home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    for bad_target in (
        fake_home / ".codex",
        codex_home,
        codex_home / "sub",
        repo / ".ai",
        repo / ".git",
        tmp_path / "outside" / ".codex",
        repo / ".codex-sibling",
        repo / ".codex" / "nested",
    ):
        with pytest.raises(ContractError) as err:
            cp.plan_codex_activation(repo, target_dir=bad_target)
        assert err.value.code == "CODEX_ACTIVATION_TARGET_FORBIDDEN", bad_target

    # CODEX_HOME pointing directly at repo/.codex is also rejected
    monkeypatch.setenv("CODEX_HOME", str(repo / ".codex"))
    with pytest.raises(ContractError) as same_env_err:
        cp.plan_codex_activation(repo)
    assert same_env_err.value.code == "CODEX_ACTIVATION_TARGET_FORBIDDEN"
    monkeypatch.delenv("CODEX_HOME", raising=False)

    # Non-directory .codex file is rejected
    codex_file = repo / ".codex"
    codex_file.write_text("not a dir", encoding="utf-8")
    with pytest.raises(ContractError) as file_err:
        cp.plan_codex_activation(repo)
    assert file_err.value.code == "CODEX_ACTIVATION_TARGET_FORBIDDEN"
    codex_file.unlink()

    # Symlink / reparse point on .codex or managed config.toml is rejected
    codex_dir = repo / ".codex"
    codex_dir.mkdir()
    fake_lnk = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0, st_size=0)
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: fake_lnk if self == codex_dir else os.lstat(self),
    )
    with pytest.raises(ContractError) as sym_dir_err:
        cp.plan_codex_activation(repo)
    assert sym_dir_err.value.code == "CODEX_ACTIVATION_TARGET_FORBIDDEN"
    monkeypatch.undo()

    cfg_path = codex_dir / "config.toml"
    cfg_path.write_text('web_search = "cached"\n', encoding="utf-8")
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: fake_lnk if self == cfg_path else os.lstat(self),
    )
    with pytest.raises(ContractError) as sym_cfg_err:
        cp.plan_codex_activation(repo)
    assert sym_cfg_err.value.code == "CODEX_ACTIVATION_TARGET_FORBIDDEN"
    monkeypatch.undo()
    cfg_path.unlink()

    # Windows verbatim path and trailing dot are rejected
    if os.name == "nt":
        for win_bad in (Path(rf"\\?\{codex_dir}"), Path(f"{codex_dir}.")):
            with pytest.raises(ContractError) as win_err:
                cp.plan_codex_activation(repo, target_dir=win_bad)
            assert win_err.value.code == "CODEX_ACTIVATION_TARGET_FORBIDDEN"

    # Simulated POSIX dir_fd verification path
    monkeypatch.setattr(cp, "_supports_dir_fd_ops", lambda: True)
    closed: list[int] = []
    monkeypatch.setattr(cp, "_open_dir_chain_fd", lambda *_a, **_kw: 444)
    monkeypatch.setattr(cp.os, "close", lambda fd: closed.append(fd))
    assert cp._resolve_activation_target(repo, None) == codex_dir.resolve()
    assert closed == [444]
    monkeypatch.undo()

    # render_codex_bundle remains prepared_only_not_activated and forbids .codex
    dry_bundle = cp.render_codex_bundle(repo, dry_run=True)
    assert dry_bundle["activation_status"] == "prepared_only_not_activated"
    with pytest.raises(ContractError) as exp_err:
        cp.render_codex_bundle(repo, dry_run=False, output_dir=repo / ".codex" / "sub")
    assert exp_err.value.code == "CODEX_EXPORT_TARGET_FORBIDDEN"


def test_codex_activation_toml_safe_split_blocks_and_conflicts(tmp_path: Path) -> None:
    repo = _make_temp_policy_repo(tmp_path, "merge-repo")
    codex_dir = repo / ".codex"
    codex_dir.mkdir()
    cfg = codex_dir / "config.toml"

    # 1. User root keys + multiline string with bracket + user tables keep exact scope
    user_cfg = (
        "# User header comment\n"
        'web_search = "cached"\n'
        'note = """\n'
        "[not_a_table]\n"
        '"""\n'
        'escaped = "quote \\" [also_not_table]"\n'
        "\n"
        "[features]\n"
        "shell_snapshot = true\n"
        "\n"
        "[[custom_entries]]\n"
        'name = "keep-me"\n'
    )
    cfg.write_text(user_cfg, encoding="utf-8")

    applied = cp.apply_codex_activation(repo, dry_run=False)
    assert applied["activation_status"] == "activated_repo_local"
    merged_text = cfg.read_text(encoding="utf-8")
    parsed = tomllib.loads(merged_text)
    assert parsed["web_search"] == "cached"
    assert "[not_a_table]" in parsed["note"]
    assert parsed["approval_policy"] == "on-request"
    assert parsed["default_permissions"] == "aiflow-workspace"
    assert parsed["features"] == {"shell_snapshot": True}
    assert parsed["custom_entries"] == [{"name": "keep-me"}]
    assert "aiflow-workspace" in parsed["permissions"]
    assert merged_text.index(cp._ROOT_BLOCK_END) < merged_text.index("[features]")
    assert merged_text.index("[features]") < merged_text.index(cp._PERMISSIONS_BLOCK_BEGIN)

    # Updating existing managed blocks in place switches default_profile cleanly
    updated = cp.apply_codex_activation(repo, default_profile="aiflow-readonly", dry_run=False)
    assert updated["changed"] is True
    assert (
        tomllib.loads(cfg.read_text(encoding="utf-8"))["default_permissions"] == "aiflow-readonly"
    )

    # 2. Only user root keys (no tables)
    cp.rollback_codex_activation(repo, dry_run=False)
    cfg.write_text('web_search = "cached"\n', encoding="utf-8")
    plan_root_only = cp.plan_codex_activation(repo)
    assert plan_root_only["changed"] is True
    cp.apply_codex_activation(repo, dry_run=False)
    assert tomllib.loads(cfg.read_text(encoding="utf-8"))["web_search"] == "cached"

    # 3. Only user tables (no root keys)
    cp.rollback_codex_activation(repo, dry_run=False)
    cfg.write_text("[features]\nshell_snapshot = true\n", encoding="utf-8")
    cp.apply_codex_activation(repo, dry_run=False)
    tbl_only = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert tbl_only["features"] == {"shell_snapshot": True}
    assert tbl_only["default_permissions"] == "aiflow-workspace"

    # 4. Corrupted managed markers -> CODEX_MANAGED_BLOCK_CORRUPTED (zero writes)
    cp.rollback_codex_activation(repo, dry_run=False)
    corrupted_samples = (
        f'{cp._ROOT_BLOCK_BEGIN}\nweb_search = "cached"\n',
        f"{cp._ROOT_BLOCK_END}\n",
        f"{cp._ROOT_BLOCK_BEGIN}\n{cp._ROOT_BLOCK_BEGIN}\n{cp._ROOT_BLOCK_END}\n",
        f"{cp._ROOT_BLOCK_END}\n{cp._ROOT_BLOCK_BEGIN}\n",
        f"{cp._PERMISSIONS_BLOCK_BEGIN}\n{cp._PERMISSIONS_BLOCK_END}\n"
        f"{cp._ROOT_BLOCK_BEGIN}\n{cp._ROOT_BLOCK_END}\n",
        f"x = 1 {cp._ROOT_BLOCK_BEGIN}\n",
        f"[features]\na = 1\n{cp._ROOT_BLOCK_BEGIN}\n{cp._ROOT_BLOCK_END}\n",
    )
    for bad_markers in corrupted_samples:
        cfg.write_text(bad_markers, encoding="utf-8")
        before_bytes = cfg.read_bytes()
        with pytest.raises(ContractError) as m_err:
            cp.apply_codex_activation(repo, dry_run=False)
        assert m_err.value.code == "CODEX_MANAGED_BLOCK_CORRUPTED"
        assert cfg.read_bytes() == before_bytes

    # 5. Preflight conflict (model pin) & post-merge conflicts (duplicate key, legacy sandbox)
    conflict_samples = (
        'model = "gpt-5"\n',
        'approval_policy = "on-request"\n',
        'sandbox_mode = "workspace-write"\n',
    )
    for bad_cfg in conflict_samples:
        cfg.write_text(bad_cfg, encoding="utf-8")
        before_bytes = cfg.read_bytes()
        with pytest.raises(ContractError) as c_err:
            cp.apply_codex_activation(repo, dry_run=False)
        assert c_err.value.code == "CODEX_CONFIG_CONFLICT"
        assert cfg.read_bytes() == before_bytes


def test_codex_activation_plan_apply_idempotent_and_interrupt_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_temp_policy_repo(tmp_path, "apply-repo")
    codex_dir = repo / ".codex"

    # Dry-run plan performs zero writes
    plan = cp.plan_codex_activation(repo)
    assert plan["dry_run"] is True
    assert plan["activation_status"] == "activation_planned"
    assert plan["changed"] is True
    assert plan["policy_sha256"]
    assert plan["unified_diff"]["config.toml"]
    assert plan["unified_diff"]["rules/aiflow-permissions.rules"]
    assert not codex_dir.exists()

    # apply_codex_activation defaults to dry_run=True (zero writes)
    dry_apply = cp.apply_codex_activation(repo)
    assert dry_apply["activation_status"] == "activation_planned"
    assert not codex_dir.exists()

    # Apply writes managed files, backup, and receipt; no leftover staging files
    applied = cp.apply_codex_activation(repo, dry_run=False)
    assert applied["dry_run"] is False
    assert applied["activation_status"] == "activated_repo_local"
    assert (codex_dir / "config.toml").is_file()
    activated_cfg = tomllib.loads((codex_dir / "config.toml").read_text(encoding="utf-8"))
    for prof_name in cp.CODEX_PROFILE_NAMES:
        ws_entries = activated_cfg["permissions"][prof_name]["filesystem"][":workspace_roots"]
        assert ws_entries[".codex/.aiflow-backups"] == "deny"
    rules_path = codex_dir / "rules" / "aiflow-permissions.rules"
    assert rules_path.is_file()
    assert 'decision = "allow"' not in rules_path.read_text(encoding="utf-8")
    receipt_path = codex_dir / ".aiflow-activation-receipt.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["activation_status"] == "activated_repo_local"
    assert receipt["pre_image_sha256"]["config.toml"] is None
    assert receipt["post_image_sha256"]["config.toml"] is not None
    assert not list(codex_dir.glob(".aiflow-stage-*"))
    assert not list((codex_dir / "rules").glob(".aiflow-stage-*"))

    # Second plan and second apply are strictly idempotent (zero writes)
    plan2 = cp.plan_codex_activation(repo)
    assert plan2["activation_status"] == "already_activated"
    assert plan2["changed"] is False

    receipt_bytes_before = receipt_path.read_bytes()
    backups_before = sorted((codex_dir / ".aiflow-backups").iterdir())
    applied2 = cp.apply_codex_activation(repo, dry_run=False)
    assert applied2["activation_status"] == "already_activated"
    assert applied2["changed"] is False
    assert receipt_path.read_bytes() == receipt_bytes_before
    assert sorted((codex_dir / ".aiflow-backups").iterdir()) == backups_before

    # Simulated mid-apply KeyboardInterrupt restores pre-existing config.toml and cleans staging
    repo2 = _make_temp_policy_repo(tmp_path, "interrupt-repo")
    codex2 = repo2 / ".codex"
    codex2.mkdir()
    orig_cfg = 'web_search = "cached"\n'
    (codex2 / "config.toml").write_text(orig_cfg, encoding="utf-8")

    orig_publish = cp._publish_staged_entry
    publish_calls = 0

    def _interrupt_on_rules(src: Path, dst: Path) -> None:
        nonlocal publish_calls
        publish_calls += 1
        if dst.name == "aiflow-permissions.rules" and ".aiflow-backups" not in str(dst):
            raise KeyboardInterrupt("simulated ctrl-c mid-apply")
        orig_publish(src, dst)

    monkeypatch.setattr(cp, "_publish_staged_entry", _interrupt_on_rules)
    with pytest.raises(ContractError) as int_err:
        cp.apply_codex_activation(repo2, dry_run=False)
    assert int_err.value.code == "CODEX_ACTIVATION_FAILED"
    assert isinstance(int_err.value.__cause__, KeyboardInterrupt)
    assert (codex2 / "config.toml").read_text(encoding="utf-8") == orig_cfg
    assert not (codex2 / "rules" / "aiflow-permissions.rules").exists()
    assert not (codex2 / ".aiflow-activation-receipt.json").exists()
    assert not list(codex2.glob(".aiflow-stage-*"))
    assert not list((codex2 / "rules").glob(".aiflow-stage-*"))
    monkeypatch.undo()


def test_codex_activation_rollback_lifecycle_and_safety_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_temp_policy_repo(tmp_path, "rollback-repo")
    codex_dir = repo / ".codex"

    # Missing receipt -> CODEX_ACTIVATION_RECEIPT_NOT_FOUND
    with pytest.raises(ContractError) as missing_err:
        cp.rollback_codex_activation(repo, dry_run=False)
    assert missing_err.value.code == "CODEX_ACTIVATION_RECEIPT_NOT_FOUND"

    # Activate over existing user config.toml
    codex_dir.mkdir()
    orig_user_cfg = 'web_search = "cached"\n\n[features]\nshell_snapshot = true\n'
    (codex_dir / "config.toml").write_text(orig_user_cfg, encoding="utf-8")
    applied = cp.apply_codex_activation(repo, dry_run=False)
    assert applied["activation_status"] == "activated_repo_local"

    # Rollback dry-run performs zero writes
    rb_plan = cp.rollback_codex_activation(repo, dry_run=True)
    assert rb_plan["activation_status"] == "rollback_planned"
    assert rb_plan["changed"] is True
    assert rb_plan["restored_files"] == {
        "config.toml": "restore",
        "rules/aiflow-permissions.rules": "remove",
    }
    assert (codex_dir / "rules" / "aiflow-permissions.rules").is_file()

    # Rollback apply restores exact pre-image and marks receipt rolled_back
    rb_done = cp.rollback_codex_activation(repo, dry_run=False)
    assert rb_done["activation_status"] == "rolled_back"
    assert rb_done["changed"] is True
    assert (codex_dir / "config.toml").read_text(encoding="utf-8") == orig_user_cfg
    assert not (codex_dir / "rules" / "aiflow-permissions.rules").exists()
    receipt_path = codex_dir / ".aiflow-activation-receipt.json"
    receipt_before_noop = receipt_path.read_bytes()
    assert json.loads(receipt_before_noop)["activation_status"] == "rolled_back"

    # Second rollback is an idempotent zero-write no-op
    rb_noop = cp.rollback_codex_activation(repo, dry_run=False)
    assert rb_noop["activation_status"] == "rolled_back"
    assert rb_noop["changed"] is False
    assert receipt_path.read_bytes() == receipt_before_noop

    # Rollback when no pre-existing files existed removes both managed files
    repo_fresh = _make_temp_policy_repo(tmp_path, "rollback-fresh")
    cp.apply_codex_activation(repo_fresh, dry_run=False)
    rb_fresh = cp.rollback_codex_activation(repo_fresh, dry_run=False)
    assert rb_fresh["activation_status"] == "rolled_back"
    assert not (repo_fresh / ".codex" / "config.toml").exists()
    assert not (repo_fresh / ".codex" / "rules" / "aiflow-permissions.rules").exists()

    # Drift detection: editing config.toml or deleting rules file -> CODEX_ROLLBACK_DRIFT_DETECTED
    cp.apply_codex_activation(repo, dry_run=False)
    drifted_text = (codex_dir / "config.toml").read_text(encoding="utf-8") + "\n# manual edit\n"
    (codex_dir / "config.toml").write_text(drifted_text, encoding="utf-8")
    with pytest.raises(ContractError) as drift_err:
        cp.rollback_codex_activation(repo, dry_run=False)
    assert drift_err.value.code == "CODEX_ROLLBACK_DRIFT_DETECTED"
    assert (codex_dir / "config.toml").read_text(encoding="utf-8") == drifted_text

    # Re-activate clean repo to test missing managed file drift and backup tampering
    repo_b = _make_temp_policy_repo(tmp_path, "rollback-backup")
    codex_b = repo_b / ".codex"
    codex_b.mkdir()
    (codex_b / "config.toml").write_text('web_search = "cached"\n', encoding="utf-8")
    act_b = cp.apply_codex_activation(repo_b, dry_run=False)
    backup_cfg = codex_b / act_b["backup_dir"] / "config.toml"
    saved_backup = backup_cfg.read_bytes()

    # Tampered backup -> CODEX_ROLLBACK_BACKUP_CORRUPTED (zero overwrite)
    backup_cfg.write_text('web_search = "tampered"\n', encoding="utf-8")
    with pytest.raises(ContractError) as corrupt_err:
        cp.rollback_codex_activation(repo_b, dry_run=False)
    assert corrupt_err.value.code == "CODEX_ROLLBACK_BACKUP_CORRUPTED"

    # Missing backup file -> CODEX_ROLLBACK_BACKUP_CORRUPTED
    backup_cfg.unlink()
    with pytest.raises(ContractError) as missing_bak_err:
        cp.rollback_codex_activation(repo_b, dry_run=False)
    assert missing_bak_err.value.code == "CODEX_ROLLBACK_BACKUP_CORRUPTED"
    backup_cfg.write_bytes(saved_backup)

    # Missing managed file on disk -> CODEX_ROLLBACK_DRIFT_DETECTED
    rules_b = codex_b / "rules" / "aiflow-permissions.rules"
    saved_rules = rules_b.read_bytes()
    rules_b.unlink()
    with pytest.raises(ContractError) as missing_file_drift:
        cp.rollback_codex_activation(repo_b, dry_run=False)
    assert missing_file_drift.value.code == "CODEX_ROLLBACK_DRIFT_DETECTED"
    rules_b.write_bytes(saved_rules)

    # Mid-rollback failure cleans up staging and raises CODEX_ACTIVATION_FAILED
    monkeypatch.setattr(
        cp,
        "_publish_staged_entry",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("replace-fail")),
    )
    with pytest.raises(ContractError) as rb_fail_err:
        cp.rollback_codex_activation(repo_b, dry_run=False)
    assert rb_fail_err.value.code == "CODEX_ACTIVATION_FAILED"
    assert not list(codex_b.glob(".aiflow-stage-*"))
    monkeypatch.undo()

    # Malformed receipt JSON -> CODEX_ROLLBACK_BACKUP_CORRUPTED
    (codex_b / ".aiflow-activation-receipt.json").write_text("{bad json", encoding="utf-8")
    with pytest.raises(ContractError) as bad_json_err:
        cp.rollback_codex_activation(repo_b, dry_run=False)
    assert bad_json_err.value.code == "CODEX_ROLLBACK_BACKUP_CORRUPTED"


@pytest.mark.parametrize("existing", [False, True])
def test_codex_switches_keep_first_snapshot(tmp_path: Path, existing: bool) -> None:
    repo = _make_temp_policy_repo(tmp_path)
    root = repo / ".codex"
    config = root / "config.toml"
    rules = root / "rules/aiflow-permissions.rules"
    if existing:
        rules.parent.mkdir(parents=True)
        config.write_bytes(b'# User\r\nweb_search = "cached"\r\n')
        rules.write_bytes(b"\xff\r\n")
    first = cp.apply_codex_activation(repo, dry_run=False)
    backup = root / first["backup_dir"]
    meta = (backup / "backup-meta.json").read_bytes()
    for profile in ("aiflow-readonly", "aiflow-safe-surface", "aiflow-workspace"):
        changed = cp.apply_codex_activation(repo, default_profile=profile, dry_run=False)
        assert changed["activation_id"] == first["activation_id"]
        assert changed["backup_dir"] == first["backup_dir"]
        assert (backup / "backup-meta.json").read_bytes() == meta
        parsed = tomllib.loads(config.read_text(encoding="utf-8"))
        assert parsed["default_permissions"] == profile
        assert parsed["permissions"][profile]["filesystem"]["glob_scan_max_depth"] == 6
    assert cp.rollback_codex_activation(repo, dry_run=False)["changed"]
    assert not cp.rollback_codex_activation(repo, dry_run=False)["changed"]
    if existing:
        assert config.read_bytes() == b'# User\r\nweb_search = "cached"\r\n'
        assert rules.read_bytes() == b"\xff\r\n"
    else:
        assert not config.exists() and not rules.exists()


def test_codex_rollback_allows_legacy_managed_bytes_beyond_input_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_temp_policy_repo(tmp_path)
    root = repo / ".codex"
    root.mkdir()
    config = root / "config.toml"
    original = b"#" * cp.MAX_CONFIG_FILE_BYTES
    config.write_bytes(original)
    with pytest.raises(ContractError) as too_big:
        cp.apply_codex_activation(repo, dry_run=False)
    assert too_big.value.code == "CODEX_CONFIG_TOO_LARGE"
    assert config.read_bytes() == original

    # Reconstruct a legacy receipt that binds an over-limit managed file.
    config.write_bytes(b"# user\n")
    first = cp.apply_codex_activation(repo, dry_run=False)
    receipt = Path(first["receipt_path"])
    legacy = original + b"\n" + config.read_bytes()
    config.write_bytes(legacy)
    data = json.loads(receipt.read_bytes())
    data["post_image_sha256"]["config.toml"] = cp._sha256_bytes(legacy)
    receipt.write_text(json.dumps(data), encoding="utf-8")
    for check in (
        lambda: cp.check_codex_config_file(config),
        lambda: cp.plan_codex_activation(repo),
    ):
        with pytest.raises(ContractError) as limited:
            check()
        assert limited.value.code == "CODEX_CONFIG_TOO_LARGE"
    assert cp.rollback_codex_activation(repo)["changed"]
    publish = cp._publish_staged_entry

    def interrupt(src: Path, dst: Path) -> None:
        if dst == receipt:
            raise OSError("receipt failure")
        publish(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(cp, "_publish_staged_entry", interrupt)
        with pytest.raises(ContractError) as failure:
            cp.rollback_codex_activation(repo, dry_run=False)
        assert failure.value.code == "CODEX_ACTIVATION_FAILED"
    assert config.read_bytes() == legacy
    assert cp.rollback_codex_activation(repo, dry_run=False)["changed"]
    assert config.read_bytes() == b"# user\n"


def test_codex_switch_and_rollback_reject_unverified_snapshots(tmp_path: Path) -> None:
    repo = _make_temp_policy_repo(tmp_path)
    root = repo / ".codex"
    root.mkdir()
    config = root / "config.toml"
    config.write_bytes(b"")
    first = cp.apply_codex_activation(repo, dry_run=False)
    receipt = Path(first["receipt_path"])
    backup = root / first["backup_dir"]
    meta = backup / "backup-meta.json"
    rules = "rules/aiflow-permissions.rules"
    corrupt = "CODEX_ROLLBACK_BACKUP_CORRUPTED"
    drift = "CODEX_ROLLBACK_DRIFT_DETECTED"

    def snapshot() -> dict[Path, bytes]:
        return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def reject(code: str) -> None:
        before = snapshot()
        for dry_run in (True, False):
            with pytest.raises(ContractError) as switch:
                cp.apply_codex_activation(repo, default_profile="aiflow-readonly", dry_run=dry_run)
            assert switch.value.code == code
            with pytest.raises(ContractError) as rollback:
                cp.rollback_codex_activation(repo, dry_run=dry_run)
            assert rollback.value.code == code
            assert snapshot() == before

    original = receipt.read_bytes()
    for field, rel in (("pre_image_sha256", "config.toml"), ("post_image_sha256", rules)):
        data = json.loads(original)
        del data[field][rel]
        receipt.write_text(json.dumps(data), encoding="utf-8")
        reject(corrupt)
    data = json.loads(original)
    data["pre_image_sha256"]["config.toml"] = None
    receipt.write_text(json.dumps(data), encoding="utf-8")
    reject(corrupt)
    receipt.write_bytes(original)
    original_meta = meta.read_bytes()
    meta.unlink()
    reject(corrupt)
    meta.write_bytes(b"[]")
    reject(corrupt)
    meta.write_bytes(original_meta)
    (backup / rules).parent.mkdir()
    (backup / rules).write_bytes(b"unexpected")
    reject(corrupt)
    (backup / rules).unlink()
    (root / rules).unlink()
    reject(drift)
    config.write_bytes(b"# manual edit\n")
    reject(drift)


@pytest.mark.parametrize(
    ("operation", "target"),
    [("switch", "receipt"), ("rollback", "rules"), ("rollback", "receipt")],
)
def test_codex_publication_failure_compensates_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, target: str
) -> None:
    repo = _make_temp_policy_repo(tmp_path)
    root = repo / ".codex"
    config = root / "config.toml"
    rules = root / "rules/aiflow-permissions.rules"
    if target == "rules":
        rules.parent.mkdir(parents=True)
        rules.write_bytes(b"original rules\r\n")
    first = cp.apply_codex_activation(repo, dry_run=False)
    receipt = Path(first["receipt_path"])
    paths = (config, rules, receipt)
    before = [path.read_bytes() for path in paths]
    publish = cp._publish_staged_entry
    fail_at = rules if target == "rules" else receipt
    fired = False

    def fail_once(src: Path, dst: Path) -> None:
        nonlocal fired
        publish(src, dst)
        if dst == fail_at and not fired:
            fired = True
            raise OSError("failure immediately after replace")

    def run() -> None:
        if operation == "switch":
            cp.apply_codex_activation(repo, default_profile="aiflow-readonly", dry_run=False)
        else:
            cp.rollback_codex_activation(repo, dry_run=False)

    monkeypatch.setattr(cp, "_publish_staged_entry", fail_once)
    with pytest.raises(ContractError) as exc:
        run()
    assert exc.value.code == "CODEX_ACTIVATION_FAILED"
    assert [path.read_bytes() for path in paths] == before
    assert not list(root.rglob(".aiflow-stage-*"))
    run()
    if operation == "switch":
        assert json.loads(receipt.read_bytes())["default_profile"] == "aiflow-readonly"
        cp.rollback_codex_activation(repo, dry_run=False)
    assert not config.exists()
    if target == "rules":
        assert rules.read_bytes() == b"original rules\r\n"
    else:
        assert not rules.exists()


def test_codex_compensation_preserves_unrelated_edit_and_reports_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_temp_policy_repo(tmp_path)
    root = repo / ".codex"
    first = cp.apply_codex_activation(repo, dry_run=False)
    config = root / "config.toml"
    receipt = Path(first["receipt_path"])
    before = receipt.read_bytes()

    def interrupt(src: Path, dst: Path) -> None:
        if dst == receipt:
            config.write_bytes(b"# unrelated edit\n")
        raise OSError("replace failed")

    monkeypatch.setattr(cp, "_publish_staged_entry", interrupt)
    with pytest.raises(ContractError) as exc:
        cp.rollback_codex_activation(repo, dry_run=False)
    assert exc.value.details["backup_dir"] == first["backup_dir"]
    assert set(exc.value.details["unrestored_files"]) == set(cp._MANAGED_ACTIVATION_FILES)
    assert config.read_bytes() == b"# unrelated edit\n"
    assert receipt.read_bytes() == before
    assert not list(root.rglob(".aiflow-stage-*"))
