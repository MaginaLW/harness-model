"""Unit tests for deterministic Policy-to-Codex permission projection."""

from __future__ import annotations

import ast
import copy
import errno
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
        assert fs[":minimal"] == "read"
        assert ":project_roots" not in fs
        ws = fs[":workspace_roots"]
        for secret_pat in expected_secret_denies:
            assert ws[secret_pat] == "deny"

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
        '"C:/tools" = "read"\n'
        '"\\\\\\\\server\\\\share\\\\tools" = "read"\n'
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

    # Simulated bounded fd read oversize even if fstat size was small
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

    # Simulated symlink / reparse point via lstat and ELOOP
    fake_lstat = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0, st_size=10)
    monkeypatch.setattr(Path, "lstat", lambda self: fake_lstat if self == cfg else os.lstat(self))
    with pytest.raises(ContractError) as sym_err:
        cp.check_codex_config_file(cfg)
    assert sym_err.value.code == "CODEX_CONFIG_SYMLINK_FORBIDDEN"
    monkeypatch.undo()

    def _eloop_open(path: Path, flags: int) -> int:
        raise OSError(errno.ELOOP, "Too many levels of symbolic links")

    monkeypatch.setattr(cp.os, "open", _eloop_open)
    with pytest.raises(ContractError) as eloop_err:
        cp.check_codex_config_file(cfg)
    assert eloop_err.value.code == "CODEX_CONFIG_SYMLINK_FORBIDDEN"
    monkeypatch.undo()

    def _isdir_open(path: Path, flags: int) -> int:
        raise IsADirectoryError("is a dir")

    monkeypatch.setattr(cp.os, "open", _isdir_open)
    with pytest.raises(ContractError) as isdir_err:
        cp.check_codex_config_file(cfg)
    assert isdir_err.value.code == "CODEX_CONFIG_NOT_FOUND"
    monkeypatch.undo()

    def _perm_open(path: Path, flags: int) -> int:
        raise PermissionError("denied")

    monkeypatch.setattr(cp.os, "open", _perm_open)
    with pytest.raises(ContractError) as open_err:
        cp.check_codex_config_file(cfg)
    assert open_err.value.code == "CODEX_CONFIG_UNREADABLE"
    monkeypatch.undo()

    # Simulated OSError on os.read and os.fstat
    monkeypatch.setattr(cp.os, "read", lambda _fd, _n: (_ for _ in ()).throw(OSError("io")))
    with pytest.raises(ContractError) as unread_err:
        cp.check_codex_config_file(cfg)
    assert unread_err.value.code == "CODEX_CONFIG_UNREADABLE"
    monkeypatch.undo()

    monkeypatch.setattr(cp.os, "fstat", lambda _fd: (_ for _ in ()).throw(OSError("fstat")))
    with pytest.raises(ContractError) as fstat_err:
        cp.check_codex_config_file(cfg)
    assert fstat_err.value.code == "CODEX_CONFIG_UNREADABLE"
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

    # Interrupt immediately after mkdir succeeds before claimed is recorded
    int_dir = tmp_path / "interrupt-after-mkdir"

    def _interrupt_after_mkdir(target: Path) -> None:
        cp._claim_output_dir(target)
        raise KeyboardInterrupt("simulated interrupt")

    with pytest.raises(KeyboardInterrupt):
        cp.write_codex_bundle(
            REPO_ROOT,
            int_dir,
            config_toml="a = 1\n",
            rules_text="",
            manifest_text="{}\n",
            claim_dir=_interrupt_after_mkdir,
        )
    assert not int_dir.exists()
    assert not list(tmp_path.glob(".aiflow-codex-stage-*"))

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


def test_publish_with_fds_and_rollback_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = tmp_path / "stage"
    (stage / "rules").mkdir(parents=True)
    (stage / "config.toml").write_text("a = 1\n", encoding="utf-8")
    (stage / "manifest.json").write_text("{}\n", encoding="utf-8")
    dst = tmp_path / "dst"
    dst.mkdir()
    claimed_id = cp._dir_identity(dst)

    monkeypatch.setattr(cp, "_supports_dir_fd_replace", lambda: True)
    opened: list[int] = []
    replaced: list[tuple[str, int, int]] = []
    closed: list[int] = []

    def _fake_open(path: Path, flags: int) -> int:
        fd = 100 + len(opened)
        opened.append(fd)
        return fd

    monkeypatch.setattr(cp.os, "open", _fake_open)
    monkeypatch.setattr(
        cp.os,
        "fstat",
        lambda _fd: SimpleNamespace(st_dev=claimed_id[0], st_ino=claimed_id[1]),
    )
    monkeypatch.setattr(
        cp.os,
        "replace",
        lambda src, dst_name, *, src_dir_fd, dst_dir_fd: replaced.append(
            (str(src), src_dir_fd, dst_dir_fd)
        ),
    )
    monkeypatch.setattr(cp.os, "close", lambda fd: closed.append(fd))
    cp._publish_with_fds(stage, dst, claimed_id, None)
    assert [item[0] for item in replaced] == ["rules", "config.toml", "manifest.json"]
    assert closed == [101, 100]
    monkeypatch.undo()

    # _rollback_claimed_dir preserves foreign directory when identity mismatches
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    err_msg = cp._rollback_claimed_dir(foreign, (claimed_id[0] + 1, claimed_id[1] + 1))
    assert err_msg is not None and "mismatch" in err_msg
    assert foreign.is_dir()

    # _rollback_claimed_dir reports rmdir OSError when claimed_id is None
    non_empty = tmp_path / "non-empty"
    non_empty.mkdir()
    (non_empty / "keep.txt").write_text("x", encoding="utf-8")
    assert cp._rollback_claimed_dir(non_empty, None) is not None
