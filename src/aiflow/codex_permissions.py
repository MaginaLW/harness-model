"""Deterministic projection from AI Flow Policy to Codex Custom Permissions."""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import tempfile
import tomllib
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiflow.errors import ContractError
from aiflow.policy import PolicyBundle, load_policy_bundle
from aiflow.storage import is_reparse_or_symlink

CODEX_PROFILE_NAMES = ("aiflow-workspace", "aiflow-safe-surface", "aiflow-readonly")
DEFAULT_CODEX_PROFILE = "aiflow-workspace"
MAX_CONFIG_FILE_BYTES = 262_144

_CONTROL_PLANE_READONLY_PATHS = (
    ".git",
    ".codex",
    ".ai/policy",
    ".ai/schemas",
    ".github",
    "AGENTS.md",
    "CLAUDE.md",
)
_SECRET_DENY_PATTERNS = (
    ".env",
    ".env.*",
    "**/.env",
    "**/.env.*",
    "**/*.env",
    "**/*.pem",
    "**/*.key",
)
_BUILTIN_CODEX_PROFILES = frozenset({":read-only", ":workspace", ":danger-full-access"})
_FORBIDDEN_EXPORT_SEGMENTS = frozenset({".codex", ".ai", ".git"})
_WILDCARD_CHARS = frozenset({"*", "?", "["})


@dataclass(frozen=True)
class _ExecRuleTemplate:
    pattern: tuple[str | tuple[str, ...], ...]
    decision: str
    reason: str
    match: tuple[tuple[str, ...], ...]
    not_match: tuple[tuple[str, ...], ...]


_ACTION_RULE_SPECS: dict[str, tuple[_ExecRuleTemplate, ...]] = {
    "push": (
        _ExecRuleTemplate(
            pattern=(
                "git",
                "push",
                ("--force", "-f", "--force-with-lease", "--mirror", "--delete"),
            ),
            decision="forbidden",
            reason="Destructive or force git push is forbidden automatically.",
            match=(("git", "push", "--force", "origin", "main"), ("git", "push", "-f")),
            not_match=(("git", "push", "origin", "codex/feat"), ("git", "status", "--short")),
        ),
        _ExecRuleTemplate(
            pattern=("git", "push"),
            decision="prompt",
            reason="Pushing commits requires standing or explicit action approval.",
            match=(("git", "push", "origin", "codex/feat"),),
            not_match=(("git", "status", "--short"), ("git", "fetch", "origin")),
        ),
    ),
    "merge": (
        _ExecRuleTemplate(
            pattern=("git", "merge"),
            decision="prompt",
            reason="Merging branches requires standing or explicit action approval.",
            match=(("git", "merge", "feature"),),
            not_match=(("git", "status", "--short"),),
        ),
        _ExecRuleTemplate(
            pattern=("gh", "pr", "merge"),
            decision="prompt",
            reason="Merging pull requests requires standing or explicit action approval.",
            match=(("gh", "pr", "merge", "123"),),
            not_match=(("gh", "pr", "view", "123"), ("git", "status", "--short")),
        ),
    ),
    "deploy": (
        _ExecRuleTemplate(
            pattern=("gh", "release", ("create", "delete", "upload")),
            decision="forbidden",
            reason="Publishing or modifying releases requires explicit action approval.",
            match=(("gh", "release", "create", "v1.0.0"),),
            not_match=(("gh", "release", "list"), ("git", "status", "--short")),
        ),
        _ExecRuleTemplate(
            pattern=("twine", "upload"),
            decision="forbidden",
            reason="Package deployment requires explicit action approval.",
            match=(("twine", "upload", "dist/*"),),
            not_match=(("twine", "check", "dist/*"), ("git", "status", "--short")),
        ),
        _ExecRuleTemplate(
            pattern=("npm", "publish"),
            decision="forbidden",
            reason="Package publication requires explicit action approval.",
            match=(("npm", "publish"),),
            not_match=(("npm", "test"), ("git", "status", "--short")),
        ),
    ),
    "delete": (
        _ExecRuleTemplate(
            pattern=("rm", ("-rf", "-fr", "-r")),
            decision="forbidden",
            reason="Recursive deletion is forbidden automatically.",
            match=(("rm", "-rf", "tmp"),),
            not_match=(("ls", "-la"), ("git", "status", "--short")),
        ),
        _ExecRuleTemplate(
            pattern=("git", "reset", "--hard"),
            decision="forbidden",
            reason="Destructive git reset --hard is forbidden automatically.",
            match=(("git", "reset", "--hard"),),
            not_match=(("git", "reset", "--soft", "HEAD~1"), ("git", "status", "--short")),
        ),
        _ExecRuleTemplate(
            pattern=("git", "clean", ("-f", "-fd", "-fdx")),
            decision="forbidden",
            reason="Destructive git clean is forbidden automatically.",
            match=(("git", "clean", "-fd"),),
            not_match=(("git", "clean", "-n"), ("git", "status", "--short")),
        ),
        _ExecRuleTemplate(
            pattern=("git", "branch", "-D"),
            decision="forbidden",
            reason="Force-deleting git branches is forbidden automatically.",
            match=(("git", "branch", "-D", "feat"),),
            not_match=(("git", "branch", "--list"), ("git", "status", "--short")),
        ),
        _ExecRuleTemplate(
            pattern=("git", "tag", "-d"),
            decision="forbidden",
            reason="Deleting git tags is forbidden automatically.",
            match=(("git", "tag", "-d", "v1"),),
            not_match=(("git", "tag", "--list"), ("git", "status", "--short")),
        ),
    ),
    "secret_export": (
        _ExecRuleTemplate(
            pattern=("gh", "auth", "token"),
            decision="forbidden",
            reason="Exporting CLI auth tokens is forbidden automatically.",
            match=(("gh", "auth", "token"),),
            not_match=(("gh", "auth", "status"), ("git", "status", "--short")),
        ),
        _ExecRuleTemplate(
            pattern=("printenv",),
            decision="forbidden",
            reason="Dumping environment variables is forbidden automatically.",
            match=(("printenv",),),
            not_match=(("git", "status", "--short"),),
        ),
    ),
    "paid_external_call": (
        _ExecRuleTemplate(
            pattern=("curl",),
            decision="prompt",
            reason="External HTTP calls require explicit approval.",
            match=(("curl", "https://example.com"),),
            not_match=(("git", "status", "--short"),),
        ),
        _ExecRuleTemplate(
            pattern=("wget",),
            decision="prompt",
            reason="External HTTP downloads require explicit approval.",
            match=(("wget", "https://example.com"),),
            not_match=(("git", "status", "--short"),),
        ),
    ),
}


def _need(cond: bool, msg: str, code: str, **details: Any) -> None:
    if not cond:
        raise ContractError(msg, code=code, details=details or None)


def _normalize_policy_path(raw: object) -> str:
    _need(isinstance(raw, str), "Policy path must be a string", "CODEX_POLICY_PATH_INVALID")
    assert isinstance(raw, str)
    trimmed = raw.strip()
    _need(
        bool(trimmed) and trimmed == raw,
        "Policy path cannot be empty or padded",
        "CODEX_POLICY_PATH_INVALID",
        path=raw,
    )
    normalized = trimmed[:-3] if trimmed.endswith("/**") else trimmed
    _need(
        bool(normalized)
        and not normalized.startswith("/")
        and ":" not in normalized
        and "\\" not in normalized
        and ".." not in Path(normalized).parts
        and not any(ch in _WILDCARD_CHARS for ch in normalized),
        "Policy path is invalid for Codex workspace_roots projection",
        "CODEX_POLICY_PATH_INVALID",
        path=raw,
    )
    return normalized


def extract_governed_readonly_paths(policy: PolicyBundle) -> tuple[str, ...]:
    """Extract normalized governed-surface paths from Policy hard rules."""
    hard_rules = policy.documents.get("hard-rules.yaml", {}).get("rules", [])
    raw_paths: list[str] | None = None
    if isinstance(hard_rules, list):
        for rule in hard_rules:
            if not isinstance(rule, Mapping) or rule.get("id") != "HARD-REVIEW-GOVERNANCE-SURFACE":
                continue
            for cond in rule.get("conditions", []):
                if (
                    isinstance(cond, Mapping)
                    and cond.get("field") == "impact_scope"
                    and cond.get("operator") == "overlaps_paths"
                    and isinstance(cond.get("value"), list)
                ):
                    raw_paths = list(cond["value"])
                    break
    _need(
        raw_paths is not None,
        "HARD-REVIEW-GOVERNANCE-SURFACE overlaps_paths is missing from Policy",
        "CODEX_POLICY_PATH_INVALID",
    )
    assert raw_paths is not None
    paths = {_normalize_policy_path(item) for item in raw_paths}
    paths.update({".git", ".codex"})
    return tuple(sorted(paths))


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=True)


def _render_profile_lines(name: str, workspace_entries: Mapping[str, str]) -> list[str]:
    lines = [
        f"[permissions.{name}]",
        "network = { enabled = false }",
        "",
        f"[permissions.{name}.filesystem]",
        '":minimal" = "read"',
        "",
        f'[permissions.{name}.filesystem.":workspace_roots"]',
    ]
    for path_key, access in workspace_entries.items():
        lines.append(f"{_toml_str(path_key)} = {_toml_str(access)}")
    lines.append("")
    return lines


def render_codex_config_toml(
    policy: PolicyBundle, *, default_profile: str = DEFAULT_CODEX_PROFILE
) -> str:
    """Render deterministic Codex Custom Permissions TOML from Policy."""
    _need(
        default_profile in CODEX_PROFILE_NAMES,
        f"Unsupported Codex permission profile: {default_profile}",
        "CODEX_PROFILE_INVALID",
        profile=default_profile,
    )
    governed = extract_governed_readonly_paths(policy)
    readonly_surface = tuple(sorted(set(governed) | set(_CONTROL_PLANE_READONLY_PATHS)))

    def _build_entries(base_access: str, readonly_paths: tuple[str, ...]) -> dict[str, str]:
        entries: dict[str, str] = {".": base_access}
        for path in readonly_paths:
            entries[path] = "read"
        for secret in _SECRET_DENY_PATTERNS:
            entries[secret] = "deny"
        return entries

    profiles: dict[str, dict[str, str]] = {
        "aiflow-workspace": _build_entries("write", readonly_surface),
        "aiflow-safe-surface": _build_entries("write", readonly_surface),
        "aiflow-readonly": _build_entries("read", ()),
    }
    lines = [
        "# Generated offline by `aiflow codex render` — prepared only, not activated.",
        f"# Policy version: {policy.policy_version} ({policy.sha256[:12]})",
        'approval_policy = "on-request"',
        f"default_permissions = {_toml_str(default_profile)}",
        "",
    ]
    for name in CODEX_PROFILE_NAMES:
        lines.extend(_render_profile_lines(name, profiles[name]))

    rendered = "\n".join(lines)
    tomllib.loads(rendered)
    conflicts = check_codex_config_conflicts(rendered)
    _need(not conflicts, "Rendered Codex config failed conflict check", "CODEX_RENDER_INVALID")
    return rendered


def _starlark_value(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=True)
    items = ", ".join(_starlark_value(item) for item in value)
    return f"[{items}]"


def render_codex_execpolicy_rules(policy: PolicyBundle) -> str:
    """Render deterministic Starlark execpolicy prefix_rule blocks from permissions Policy."""
    raw_rules = policy.documents.get("permissions.yaml", {}).get("rules", [])
    deny_rules = [
        rule
        for rule in raw_rules
        if isinstance(rule, Mapping) and rule.get("effect") == "deny_automatic"
    ]
    sorted_rules = sorted(deny_rules, key=lambda r: (-int(r["priority"]), str(r["id"])))

    lines = [
        "# Generated offline by `aiflow codex render` — defense-in-depth execpolicy.",
        f"# Policy version: {policy.policy_version} ({policy.sha256[:12]})",
        "# Enforces prompt or forbidden decisions only; never emits automatic allow.",
        "",
    ]
    for rule in sorted_rules:
        action = str(rule["action"])
        rule_id = str(rule["id"])
        req_approval = str(rule["required_approval"])
        specs = _ACTION_RULE_SPECS.get(action)
        _need(
            specs is not None,
            f"Unsupported permission action for Codex execpolicy: {action}",
            "CODEX_PERMISSION_ACTION_UNSUPPORTED",
            action=action,
            rule_id=rule_id,
        )
        assert specs is not None
        for spec in specs:
            justification = f"{rule_id} ({req_approval}): {spec.reason}"
            lines.extend(
                [
                    "prefix_rule(",
                    f"    pattern = {_starlark_value(spec.pattern)},",
                    f"    decision = {_starlark_value(spec.decision)},",
                    f"    justification = {_starlark_value(justification)},",
                    f"    match = {_starlark_value(spec.match)},",
                    f"    not_match = {_starlark_value(spec.not_match)},",
                    ")",
                    "",
                ]
            )
    return "\n".join(lines)


def _is_absolute_toml_path(key: str) -> bool:
    return (
        key.startswith("/")
        or key.startswith("\\\\")
        or (len(key) >= 3 and key[0].isalpha() and key[1] == ":" and key[2] in {"/", "\\"})
    )


def _has_model_pin(mapping: Mapping[str, Any]) -> bool:
    if "model" in mapping or "model_reasoning_effort" in mapping:
        return True
    return any(isinstance(v, Mapping) and _has_model_pin(v) for v in mapping.values())


def check_codex_config_conflicts(config_toml_text: str) -> tuple[dict[str, str], ...]:
    """Detect conflicts and unsafe settings in Codex config TOML text."""
    try:
        data = tomllib.loads(config_toml_text)
    except tomllib.TOMLDecodeError as error:
        raise ContractError(
            "Codex configuration is not valid TOML",
            code="CODEX_CONFIG_INVALID_TOML",
        ) from error

    findings: list[dict[str, str]] = []

    def _add(code: str, severity: str, message: str) -> None:
        findings.append({"code": code, "severity": severity, "message": message})

    has_legacy = "sandbox_mode" in data or "sandbox_workspace_write" in data
    has_modern = "default_permissions" in data or "permissions" in data
    if has_legacy and has_modern:
        _add(
            "CODEX_LEGACY_SANDBOX_CONFLICT",
            "high",
            "Legacy sandbox_mode/sandbox_workspace_write conflicts with permissions profiles",
        )

    agents = data.get("agents")
    if (
        "model" in data
        or "model_reasoning_effort" in data
        or (isinstance(agents, Mapping) and _has_model_pin(agents))
    ):
        _add(
            "CODEX_MODEL_PINNED",
            "medium",
            "Config pins model or model_reasoning_effort at top-level or under [agents]",
        )

    permissions = data.get("permissions")
    has_default_perm = "default_permissions" in data
    default_perm = data.get("default_permissions")
    if has_default_perm:
        if not isinstance(default_perm, str) or not default_perm:
            _add(
                "CODEX_DEFAULT_PROFILE_UNDEFINED",
                "high",
                "default_permissions must be a non-empty profile name string",
            )
        elif default_perm not in _BUILTIN_CODEX_PROFILES:
            if not isinstance(permissions, Mapping) or default_perm not in permissions:
                _add(
                    "CODEX_DEFAULT_PROFILE_UNDEFINED",
                    "high",
                    f"default_permissions '{default_perm}' is not built-in or under [permissions]",
                )

    if isinstance(permissions, Mapping):
        for prof_name, prof_cfg in permissions.items():
            if not isinstance(prof_cfg, Mapping):
                continue
            fs = prof_cfg.get("filesystem")
            if not isinstance(fs, Mapping):
                continue
            if ":project_roots" in fs:
                _add(
                    "CODEX_DEPRECATED_PROJECT_ROOTS_KEY",
                    "high",
                    f"Profile '{prof_name}' uses deprecated ':project_roots' filesystem key",
                )
            for key in fs:
                if (
                    key != ":project_roots"
                    and not key.startswith(":")
                    and not key.startswith("~/")
                    and not _is_absolute_toml_path(key)
                ):
                    _add(
                        "CODEX_RELATIVE_PATH_OUTSIDE_WORKSPACE_ROOTS",
                        "high",
                        f"Profile '{prof_name}' places relative key '{key}' "
                        "outside :workspace_roots",
                    )

    if (
        (
            isinstance(default_perm, str)
            and default_perm in {"danger-full-access", ":danger-full-access"}
        )
        or data.get("sandbox_mode") == "danger-full-access"
        or data.get("approval_policy") == "never"
    ):
        _add(
            "CODEX_DANGEROUS_FULL_ACCESS",
            "critical",
            "Config enables danger-full-access or approval_policy='never'",
        )

    findings.sort(key=lambda item: (item["code"], item["message"]))
    return tuple(findings)


def _check_no_symlink_components(
    path: Path, *, symlink_code: str, inspect_code: str | None = None
) -> None:
    candidate = path if path.is_absolute() else Path.cwd() / path
    parts = candidate.parts
    cur = Path(parts[0])
    for index, part in enumerate(parts):
        if index > 0:
            cur = cur / part
        try:
            info = cur.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise ContractError(
                "Could not inspect path component", code=inspect_code or symlink_code
            ) from error
        if is_reparse_or_symlink(info):
            raise ContractError(
                "Path or ancestor cannot be a symlink or reparse point",
                code=symlink_code,
            )


def _read_bounded_fd(fd: int, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = (max_bytes + 1) - total
        chunk = os.read(fd, min(65_536, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        _need(
            total <= max_bytes,
            f"Codex config file exceeds {max_bytes} bytes",
            "CODEX_CONFIG_TOO_LARGE",
        )
    return b"".join(chunks)


def check_codex_config_file(config_path: Path) -> dict[str, Any]:
    """Safely validate a Codex config TOML file via single-open descriptor checks."""
    _check_no_symlink_components(
        config_path,
        symlink_code="CODEX_CONFIG_SYMLINK_FORBIDDEN",
        inspect_code="CODEX_CONFIG_UNREADABLE",
    )
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd: int | None = None
    try:
        fd = os.open(config_path, open_flags)
    except FileNotFoundError as error:
        raise ContractError(
            "Codex config file does not exist", code="CODEX_CONFIG_NOT_FOUND"
        ) from error
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ContractError(
                "Path or ancestor cannot be a symlink or reparse point",
                code="CODEX_CONFIG_SYMLINK_FORBIDDEN",
            ) from error
        if isinstance(error, IsADirectoryError):
            raise ContractError(
                "Codex config path must be a regular file", code="CODEX_CONFIG_NOT_FOUND"
            ) from error
        with suppress(OSError):
            if stat.S_ISDIR(config_path.lstat().st_mode):
                raise ContractError(
                    "Codex config path must be a regular file",
                    code="CODEX_CONFIG_NOT_FOUND",
                ) from error
        raise ContractError(
            "Could not open Codex config file", code="CODEX_CONFIG_UNREADABLE"
        ) from error

    try:
        try:
            info = os.fstat(fd)
        except OSError as error:
            raise ContractError(
                "Could not inspect Codex config file", code="CODEX_CONFIG_UNREADABLE"
            ) from error
        _need(
            stat.S_ISREG(info.st_mode),
            "Codex config path must be a regular file",
            "CODEX_CONFIG_NOT_FOUND",
        )
        _need(
            info.st_size <= MAX_CONFIG_FILE_BYTES,
            f"Codex config file exceeds {MAX_CONFIG_FILE_BYTES} bytes",
            "CODEX_CONFIG_TOO_LARGE",
        )
        try:
            raw_bytes = _read_bounded_fd(fd, MAX_CONFIG_FILE_BYTES)
        except OSError as error:
            raise ContractError(
                "Could not read Codex config file", code="CODEX_CONFIG_UNREADABLE"
            ) from error
    finally:
        os.close(fd)

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeError as error:
        raise ContractError(
            "Codex config file is not valid UTF-8", code="CODEX_CONFIG_INVALID_UTF8"
        ) from error

    findings = list(check_codex_config_conflicts(text))
    return {
        "schema_version": "1.0",
        "kind": "aiflow-codex-config-check",
        "passed": len(findings) == 0,
        "findings": findings,
    }


def _check_forbidden_export_target(
    raw_path: Path, resolved_path: Path, repository_root: Path
) -> None:
    for candidate in (raw_path, resolved_path):
        for part in candidate.parts:
            _need(
                part.casefold() not in _FORBIDDEN_EXPORT_SEGMENTS,
                "Exporting into .codex, .ai, or .git paths is forbidden",
                "CODEX_EXPORT_TARGET_FORBIDDEN",
            )
    repo_resolved = repository_root.resolve()
    forbidden_roots: list[Path] = [
        repo_resolved / ".codex",
        repo_resolved / ".ai",
        repo_resolved / ".git",
    ]
    with suppress(RuntimeError):
        forbidden_roots.append((Path.home() / ".codex").resolve())
    env_codex_home = os.environ.get("CODEX_HOME", "").strip()
    if env_codex_home:
        forbidden_roots.append(Path(env_codex_home).expanduser().resolve())
    for root in forbidden_roots:
        _need(
            resolved_path != root and not resolved_path.is_relative_to(root),
            "Exporting into protected Codex or repository control directory is forbidden",
            "CODEX_EXPORT_TARGET_FORBIDDEN",
        )


def _claim_output_dir(output_dir: Path) -> None:
    os.mkdir(output_dir)


def _publish_staged_entry(src: Path, dst: Path) -> None:
    os.replace(src, dst)


def _dir_identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    _need(
        stat.S_ISDIR(info.st_mode) and not is_reparse_or_symlink(info),
        "Export destination changed identity or became a symlink",
        "CODEX_EXPORT_FAILED",
    )
    return (info.st_dev, info.st_ino)


def _verify_claimed_identity(path: Path, claimed_id: tuple[int, int]) -> None:
    try:
        cur_id = _dir_identity(path)
    except OSError as error:
        raise ContractError(
            "Could not verify claimed export directory",
            code="CODEX_EXPORT_FAILED",
        ) from error
    _need(
        cur_id == claimed_id,
        "Export destination identity changed after claim",
        "CODEX_EXPORT_FAILED",
    )


def _rollback_claimed_dir(output_dir: Path, claimed_id: tuple[int, int] | None) -> str | None:
    if claimed_id is None:
        try:
            if output_dir.is_dir() and not is_reparse_or_symlink(output_dir.lstat()):
                output_dir.rmdir()
        except OSError as error:
            return str(error)
        return None
    try:
        cur_id = _dir_identity(output_dir)
        if cur_id != claimed_id:
            return "claimed directory identity mismatch; preserved foreign directory"
        shutil.rmtree(output_dir)
    except (OSError, ContractError) as error:
        return str(error)
    return None


def _supports_dir_fd_replace() -> bool:
    return os.open in os.supports_dir_fd and os.replace in os.supports_dir_fd


def render_codex_bundle(
    repository_root: Path,
    *,
    default_profile: str = DEFAULT_CODEX_PROFILE,
    dry_run: bool = True,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """Render Policy-derived Codex config, execpolicy rules, and manifest."""
    policy = load_policy_bundle(repository_root)
    config_toml = render_codex_config_toml(policy, default_profile=default_profile)
    rules_text = render_codex_execpolicy_rules(policy)
    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "kind": "aiflow-codex-bundle",
        "activation_status": "prepared_only_not_activated",
        "default_profile": default_profile,
        "profiles": list(CODEX_PROFILE_NAMES),
        "policy_version": policy.policy_version,
        "policy_sha256": policy.sha256,
        "files": [
            "config.toml",
            "rules/aiflow-permissions.rules",
            "manifest.json",
        ],
    }
    manifest_text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    bundle: dict[str, Any] = {
        "schema_version": "1.0",
        "kind": "aiflow-codex-render",
        "dry_run": dry_run,
        "activation_status": "prepared_only_not_activated",
        "default_profile": default_profile,
        "files": {
            "config.toml": config_toml,
            "rules/aiflow-permissions.rules": rules_text,
            "manifest.json": manifest_text,
        },
        "manifest": manifest,
    }
    if not dry_run:
        _need(
            output_dir is not None,
            "Output directory is required when dry_run is false",
            "CODEX_EXPORT_TARGET_REQUIRED",
        )
        assert output_dir is not None
        write_codex_bundle(
            repository_root,
            output_dir,
            config_toml=config_toml,
            rules_text=rules_text,
            manifest_text=manifest_text,
        )
    return bundle


def _write_lf_text(path: Path, content: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


def _publish_with_fds(
    staging_dir: Path,
    output_dir: Path,
    claimed_id: tuple[int, int],
    publisher: Callable[[Path, Path], None] | None,
) -> None:
    if publisher is None and _supports_dir_fd_replace():
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        stage_fd = os.open(staging_dir, dir_flags)
        dst_fd = os.open(output_dir, dir_flags)
        try:
            dst_stat = os.fstat(dst_fd)
            _need(
                (dst_stat.st_dev, dst_stat.st_ino) == claimed_id,
                "Export destination identity changed after claim",
                "CODEX_EXPORT_FAILED",
            )
            for rel in ("rules", "config.toml", "manifest.json"):
                os.replace(rel, rel, src_dir_fd=stage_fd, dst_dir_fd=dst_fd)
        finally:
            os.close(dst_fd)
            os.close(stage_fd)
        return

    pub = _publish_staged_entry if publisher is None else publisher
    for rel in ("rules", "config.toml", "manifest.json"):
        _verify_claimed_identity(output_dir, claimed_id)
        pub(staging_dir / rel, output_dir / rel)


def write_codex_bundle(
    repository_root: Path,
    output_dir: Path,
    *,
    config_toml: str,
    rules_text: str,
    manifest_text: str,
    claim_dir: Callable[[Path], None] | None = None,
    publish_entry: Callable[[Path, Path], None] | None = None,
) -> None:
    """Export Codex bundle using symlink-first validation and no-clobber directory claim."""
    _check_no_symlink_components(
        output_dir,
        symlink_code="CODEX_EXPORT_SYMLINK_FORBIDDEN",
        inspect_code="CODEX_EXPORT_FAILED",
    )
    resolved_dir = output_dir.resolve()
    _check_forbidden_export_target(output_dir, resolved_dir, repository_root)
    _need(
        not output_dir.exists() and not output_dir.is_symlink(),
        "Export output directory already exists",
        "CODEX_EXPORT_EXISTS",
    )

    parent = output_dir.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise ContractError(
            "Could not prepare export parent directory", code="CODEX_EXPORT_FAILED"
        ) from error
    _check_no_symlink_components(
        output_dir,
        symlink_code="CODEX_EXPORT_SYMLINK_FORBIDDEN",
        inspect_code="CODEX_EXPORT_FAILED",
    )
    _check_forbidden_export_target(output_dir, output_dir.resolve(), repository_root)

    try:
        staging_dir = Path(tempfile.mkdtemp(prefix=".aiflow-codex-stage-", dir=parent))
    except OSError as error:
        raise ContractError(
            "Could not create export staging directory", code="CODEX_EXPORT_FAILED"
        ) from error

    claimed = False
    claimed_id: tuple[int, int] | None = None
    claimer = _claim_output_dir if claim_dir is None else claim_dir
    try:
        try:
            rules_dir = staging_dir / "rules"
            rules_dir.mkdir(exist_ok=True)
            _write_lf_text(staging_dir / "config.toml", config_toml)
            _write_lf_text(rules_dir / "aiflow-permissions.rules", rules_text)
            _write_lf_text(staging_dir / "manifest.json", manifest_text)
        except OSError as error:
            raise ContractError(
                "Could not write staged Codex bundle", code="CODEX_EXPORT_FAILED"
            ) from error

        try:
            claimer(output_dir)
        except FileExistsError as error:
            raise ContractError(
                "Export output directory already exists",
                code="CODEX_EXPORT_EXISTS",
            ) from error
        except OSError as error:
            raise ContractError(
                "Could not claim export directory", code="CODEX_EXPORT_FAILED"
            ) from error
        except BaseException:
            # If interrupted right after os.mkdir created an empty directory, remove it safely.
            _rollback_claimed_dir(output_dir, None)
            raise

        claimed = True
        claimed_id = _dir_identity(output_dir)
        _publish_with_fds(staging_dir, output_dir, claimed_id, publish_entry)
    except ContractError:
        if claimed:
            _rollback_claimed_dir(output_dir, claimed_id)
        raise
    except Exception as error:
        cleanup_err = _rollback_claimed_dir(output_dir, claimed_id) if claimed else None
        msg = "Failed to export Codex bundle"
        if cleanup_err is not None:
            msg = f"{msg} (cleanup error: {cleanup_err})"
        raise ContractError(msg, code="CODEX_EXPORT_FAILED") from error
    except BaseException:
        if claimed:
            _rollback_claimed_dir(output_dir, claimed_id)
        raise
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
