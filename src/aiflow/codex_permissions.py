"""Deterministic projection from AI Flow Policy to Codex Custom Permissions."""

from __future__ import annotations

import difflib
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import tomllib
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePath, PureWindowsPath
from typing import Any, NoReturn, TypeVar

from aiflow.errors import ContractError
from aiflow.policy import PolicyBundle, load_policy_bundle
from aiflow.storage import is_reparse_or_symlink

_PathT = TypeVar("_PathT", bound=PurePath)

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

_ROOT_BLOCK_BEGIN = "# BEGIN AIFLOW-MANAGED CODEX ROOT"
_ROOT_BLOCK_END = "# END AIFLOW-MANAGED CODEX ROOT"
_PERMISSIONS_BLOCK_BEGIN = "# BEGIN AIFLOW-MANAGED CODEX PERMISSIONS"
_PERMISSIONS_BLOCK_END = "# END AIFLOW-MANAGED CODEX PERMISSIONS"
_ALL_MANAGED_MARKERS = (
    _ROOT_BLOCK_BEGIN,
    _ROOT_BLOCK_END,
    _PERMISSIONS_BLOCK_BEGIN,
    _PERMISSIONS_BLOCK_END,
)
_ACTIVATION_RECEIPT_NAME = ".aiflow-activation-receipt.json"
_ACTIVATION_BACKUPS_DIR = ".aiflow-backups"
_CONTROL_PLANE_DENY_PATHS: tuple[str, ...] = (f".codex/{_ACTIVATION_BACKUPS_DIR}",)
_MANAGED_CONFIG_REL = "config.toml"
_MANAGED_RULES_REL = "rules/aiflow-permissions.rules"
_MANAGED_ACTIVATION_FILES = (_MANAGED_CONFIG_REL, _MANAGED_RULES_REL)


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
    raw_paths = next(
        (
            list(cond["value"])
            for rule in (hard_rules if isinstance(hard_rules, list) else ())
            if isinstance(rule, Mapping) and rule.get("id") == "HARD-REVIEW-GOVERNANCE-SURFACE"
            for cond in rule.get("conditions", ())
            if isinstance(cond, Mapping)
            and cond.get("field") == "impact_scope"
            and cond.get("operator") == "overlaps_paths"
            and isinstance(cond.get("value"), list)
        ),
        None,
    )
    _need(
        raw_paths is not None,
        "HARD-REVIEW-GOVERNANCE-SURFACE overlaps_paths is missing from Policy",
        "CODEX_POLICY_PATH_INVALID",
    )
    assert raw_paths is not None
    paths = {_normalize_policy_path(item) for item in raw_paths}
    paths.update({".git", ".codex"})
    return tuple(sorted(paths))


def _sanitize_comment_metadata(value: str) -> str:
    return "".join(
        " " if (ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "\u0085\u2028\u2029") else ch
        for ch in value
    )


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _render_profile_lines(name: str, workspace_entries: Mapping[str, str]) -> list[str]:
    lines = [
        f"[permissions.{name}]",
        "network = { enabled = false }",
        "",
        f"[permissions.{name}.filesystem]",
        "# Recursive deny patterns scan at most 6 levels. Deeper matches are not guaranteed.",
        "glob_scan_max_depth = 6",
        '":minimal" = "read"',
        "",
        f'[permissions.{name}.filesystem.":workspace_roots"]',
    ]
    for path_key, access in workspace_entries.items():
        lines.append(f"{_toml_str(path_key)} = {_toml_str(access)}")
    lines.append("")
    return lines


def _build_codex_profiles(
    policy: PolicyBundle, *, default_profile: str
) -> dict[str, dict[str, str]]:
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
        for deny_path in _CONTROL_PLANE_DENY_PATHS:
            entries[deny_path] = "deny"
        for secret in _SECRET_DENY_PATTERNS:
            entries[secret] = "deny"
        return entries

    return {
        "aiflow-workspace": _build_entries("write", readonly_surface),
        "aiflow-safe-surface": _build_entries("write", readonly_surface),
        "aiflow-readonly": _build_entries("read", ()),
    }


def render_codex_config_toml(
    policy: PolicyBundle, *, default_profile: str = DEFAULT_CODEX_PROFILE
) -> str:
    """Render deterministic Codex Custom Permissions TOML from Policy."""
    profiles = _build_codex_profiles(policy, default_profile=default_profile)
    lines = [
        "# Generated offline by `aiflow codex render` — prepared only, not activated.",
        f"# Policy version: {_sanitize_comment_metadata(policy.policy_version)} "
        f"({_sanitize_comment_metadata(policy.sha256[:12])})",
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
        f"# Policy version: {_sanitize_comment_metadata(policy.policy_version)} "
        f"({_sanitize_comment_metadata(policy.sha256[:12])})",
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


def _has_model_pin(value: Any) -> bool:
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping):
            if "model" in current or "model_reasoning_effort" in current:
                return True
            for item in current.values():
                if isinstance(item, (Mapping, list, tuple)):
                    stack.append(item)
        elif isinstance(current, (list, tuple)):
            for item in current:
                if isinstance(item, (Mapping, list, tuple)):
                    stack.append(item)
    return False


def _parse_codex_config(config_toml_text: str) -> dict[str, Any]:
    try:
        return tomllib.loads(config_toml_text)
    except (tomllib.TOMLDecodeError, ValueError, RecursionError) as error:
        raise ContractError(
            "Codex configuration is not valid TOML",
            code="CODEX_CONFIG_INVALID_TOML",
        ) from error


def _valid_approval_policy(policy: object) -> bool:
    if isinstance(policy, str):
        return policy in {"on-request", "on-failure", "never"}
    if not isinstance(policy, dict) or policy.keys() != {"granular"}:
        return False
    granular = policy["granular"]
    required = {"sandbox_approval", "rules", "mcp_elicitations"}
    return (
        isinstance(granular, dict)
        and required <= granular.keys() <= required | {"request_permissions", "skill_approval"}
        and all(isinstance(value, bool) for value in granular.values())
    )


def _uses_legacy_sandbox(data: Mapping[str, Any]) -> bool:
    return "sandbox_mode" in data or "sandbox_workspace_write" in data


def _uses_permissions(data: Mapping[str, Any]) -> bool:
    return "default_permissions" in data or "permissions" in data


def check_codex_config_conflicts(config_toml_text: str) -> tuple[dict[str, str], ...]:
    """Detect conflicts and unsafe settings in Codex config TOML text."""
    return _config_findings(_parse_codex_config(config_toml_text))


def _config_findings(data: Mapping[str, Any]) -> tuple[dict[str, str], ...]:
    findings: list[dict[str, str]] = []

    def _add(code: str, severity: str, message: str) -> None:
        findings.append({"code": code, "severity": severity, "message": message})

    if _uses_legacy_sandbox(data) and _uses_permissions(data):
        _add(
            "CODEX_LEGACY_SANDBOX_CONFLICT",
            "high",
            "Legacy sandbox_mode/sandbox_workspace_write conflicts with permissions profiles",
        )

    if "approval_policy" in data and not _valid_approval_policy(data["approval_policy"]):
        _add(
            "CODEX_APPROVAL_POLICY_INVALID",
            "high",
            "approval_policy must be a supported policy name or a granular approval table",
        )

    agents = data.get("agents")
    if (
        "model" in data
        or "model_reasoning_effort" in data
        or (isinstance(agents, (Mapping, list, tuple)) and _has_model_pin(agents))
    ):
        _add(
            "CODEX_MODEL_PINNED",
            "medium",
            "Config pins model or model_reasoning_effort at top-level or under [agents]",
        )

    permissions = data.get("permissions")
    default_perm = data.get("default_permissions")
    if "default_permissions" in data:
        if not isinstance(default_perm, str) or not default_perm:
            _add(
                "CODEX_DEFAULT_PROFILE_UNDEFINED",
                "high",
                "default_permissions must be a non-empty profile name string",
            )
        elif default_perm not in _BUILTIN_CODEX_PROFILES and (
            not isinstance(permissions, Mapping)
            or not isinstance(permissions.get(default_perm), Mapping)
        ):
            _add(
                "CODEX_DEFAULT_PROFILE_UNDEFINED",
                "high",
                f"default_permissions '{default_perm}' is not built-in or under [permissions]",
            )

    if "permissions" in data and not isinstance(permissions, Mapping):
        _add("CODEX_PERMISSIONS_INVALID", "high", "permissions must be a table")
    if isinstance(permissions, Mapping):
        for prof_name, prof_cfg in permissions.items():
            if not isinstance(prof_cfg, Mapping):
                # A malformed selected custom profile was already reported as undefined.
                if prof_name != default_perm or prof_name in _BUILTIN_CODEX_PROFILES:
                    _add("CODEX_PERMISSIONS_INVALID", "high", "Each profile must be a table")
                continue
            network = prof_cfg.get("network", {})
            if not isinstance(network, Mapping) or not isinstance(
                network.get("enabled", False), bool
            ):
                _add("CODEX_PERMISSIONS_INVALID", "high", "Invalid network permissions table")
            fs = prof_cfg.get("filesystem", {})
            if not isinstance(fs, Mapping):
                _add("CODEX_PERMISSIONS_INVALID", "high", "filesystem must be a table")
                continue
            depth = fs.get("glob_scan_max_depth", 1)
            if type(depth) is not int or not 1 <= depth <= 2**63 - 1:
                _add(
                    "CODEX_GLOB_SCAN_MAX_DEPTH_INVALID",
                    "high",
                    "filesystem.glob_scan_max_depth must be a positive signed 64-bit integer",
                )
            if ":project_roots" in fs:
                _add(
                    "CODEX_DEPRECATED_PROJECT_ROOTS_KEY",
                    "high",
                    f"Profile '{prof_name}' uses deprecated ':project_roots' filesystem key",
                )
            for key, access in fs.items():
                if key == "glob_scan_max_depth":
                    continue
                values = access.values() if isinstance(access, Mapping) else (access,)
                if any(value not in ("read", "write", "none", "deny") for value in values):
                    _add(
                        "CODEX_PERMISSIONS_INVALID",
                        "high",
                        "Filesystem entries require an access mode or a single level of path rules",
                    )
                if (
                    not key.startswith(":")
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


def _anchor_path(path: _PathT) -> _PathT:
    """Anchor a path against cwd or its Windows drive cwd without collapsing ``..``."""
    if path.is_absolute():
        return path
    cwd = Path.cwd()
    if isinstance(path, PureWindowsPath) != isinstance(cwd, PureWindowsPath):
        return path
    if path.drive and not path.root:
        drive_cwd = os.path.abspath(path.drive)
        return type(path)(drive_cwd).joinpath(*path.parts[1:])
    return type(path)(cwd).joinpath(path)


def _strip_windows_device_prefix(path: _PathT) -> _PathT:
    """Convert ``\\\\?\\C:\\...`` or ``\\\\?\\UNC\\...`` paths to standard Windows form."""
    if not isinstance(path, PureWindowsPath):
        return path
    raw = str(path)
    if raw[:4] in {"\\\\?\\", "\\\\.\\"}:
        rest = raw[4:]
        if rest[:4].casefold() == "unc\\":
            return type(path)("\\\\" + rest[4:])
        if len(rest) >= 2 and rest[1] == ":" and rest[0].isalpha():
            return type(path)(rest)
    return path


def _win32_effective_component(part: str) -> str:
    if part in {".", ".."}:
        return part
    return part.rstrip(". ") or part


def _win32_normalized_path(path: _PathT) -> _PathT:
    """Apply Win32 trailing dot/space stripping on non-verbatim Windows paths."""
    if not isinstance(path, PureWindowsPath):
        return path
    raw = str(path)
    if raw[:4] in {"\\\\?\\", "\\\\.\\"}:
        return path
    parts = path.parts
    if not parts:
        return path
    if path.anchor:
        if path.drive.startswith("\\\\"):
            drive_parts = [p for p in path.drive[2:].split("\\") if p]
            if len(drive_parts) >= 2:
                seg1 = _win32_effective_component(drive_parts[1])
                anchor = f"\\\\{drive_parts[0]}\\{seg1}{path.root}"
            else:
                anchor = path.anchor
        else:
            anchor = path.anchor
        rest = [_win32_effective_component(part) for part in parts[1:]]
        return type(path)(anchor).joinpath(*rest)
    rest = [_win32_effective_component(part) for part in parts]
    return type(path)(*rest)


def _win32_normalized_leaf(path: _PathT) -> _PathT:
    """Strip Win32 trailing dots/spaces from only the leaf component of a non-verbatim path."""
    if not isinstance(path, PureWindowsPath):
        return path
    raw = str(path)
    if raw[:4] in {"\\\\?\\", "\\\\.\\"}:
        return path
    name = path.name
    if not name:
        return path
    leaf = _win32_effective_component(name)
    if leaf == name:
        return path
    return path.with_name(leaf)


def _dedup_paths(paths: Iterable[_PathT]) -> tuple[_PathT, ...]:
    seen: set[tuple[type[_PathT], str]] = set()
    unique: list[_PathT] = []
    for item in paths:
        key = (type(item), str(item))
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return tuple(unique)


def _effective_path_prefixes(path: PurePath) -> tuple[PurePath, ...]:
    """Return deduplicated lexical prefixes before and after any ``..`` collapse."""
    parts = path.parts
    if not parts:
        return ()
    if path.anchor:
        anchor = type(path)(parts[0])
        rest = parts[1:]
    else:
        anchor = type(path)(".")
        rest = parts
    stack: list[str] = []
    seen: list[PurePath] = [anchor]
    seen_keys: set[str] = {str(anchor)}
    for part in rest:
        if part == ".":
            continue
        if part == "..":
            if stack:
                stack.pop()
        else:
            stack.append(part)
        candidate = anchor.joinpath(*stack) if stack else anchor
        key = str(candidate)
        if key not in seen_keys:
            seen_keys.add(key)
            seen.append(candidate)
    return tuple(seen)


def _check_no_symlink_components(path: Path, *, symlink_code: str, inspect_code: str) -> None:
    candidate = _anchor_path(path)
    for prefix in _effective_path_prefixes(candidate):
        cur = Path(prefix)
        try:
            info = cur.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise ContractError("Could not inspect path component", code=inspect_code) from error
        if is_reparse_or_symlink(info):
            raise ContractError(
                "Path or ancestor cannot be a symlink or reparse point",
                code=symlink_code,
            )


def _supports_dir_fd_ops() -> bool:
    return (
        os.open in os.supports_dir_fd
        and os.mkdir in os.supports_dir_fd
        and os.rename in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
        and os.rmdir in os.supports_dir_fd
    )


def _map_open_error(
    error: OSError,
    path: Path,
    *,
    symlink_code: str,
    missing_code: str,
    unreadable_code: str,
    expect_regular_file: bool = False,
) -> ContractError:
    if isinstance(error, FileNotFoundError):
        return ContractError("Path does not exist", code=missing_code)
    if error.errno == errno.ELOOP:
        return ContractError(
            "Path or ancestor cannot be a symlink or reparse point", code=symlink_code
        )
    if error.errno == errno.ENOTDIR:
        with suppress(OSError):
            if is_reparse_or_symlink(path.lstat()):
                return ContractError(
                    "Path or ancestor cannot be a symlink or reparse point",
                    code=symlink_code,
                )
        return ContractError("Path component is not a directory", code=missing_code)
    if isinstance(error, IsADirectoryError):
        return ContractError("Path must be a regular file", code=missing_code)
    if expect_regular_file:
        with suppress(OSError):
            info = path.lstat()
            if is_reparse_or_symlink(info):
                return ContractError(
                    "Path or ancestor cannot be a symlink or reparse point",
                    code=symlink_code,
                )
            if not stat.S_ISREG(info.st_mode):
                return ContractError("Path must be a regular file", code=missing_code)
    return ContractError("Could not open path", code=unreadable_code)


def _open_dir_chain_fd(
    directory: Path, *, symlink_code: str, missing_code: str, unreadable_code: str
) -> int:
    candidate = _anchor_path(directory)
    parts = candidate.parts
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    cur_path = Path(parts[0])
    try:
        cur_fd = os.open(parts[0], dir_flags)
    except OSError as error:
        raise _map_open_error(
            error,
            cur_path,
            symlink_code=symlink_code,
            missing_code=missing_code,
            unreadable_code=unreadable_code,
        ) from error
    for part in parts[1:]:
        cur_path = cur_path / part
        try:
            next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
        except OSError as error:
            os.close(cur_fd)
            raise _map_open_error(
                error,
                cur_path,
                symlink_code=symlink_code,
                missing_code=missing_code,
                unreadable_code=unreadable_code,
            ) from error
        os.close(cur_fd)
        cur_fd = next_fd
    return cur_fd


def _open_config_fd(config_path: Path) -> int:
    file_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    if _supports_dir_fd_ops():
        parent_fd = _open_dir_chain_fd(
            config_path.parent,
            symlink_code="CODEX_CONFIG_SYMLINK_FORBIDDEN",
            missing_code="CODEX_CONFIG_NOT_FOUND",
            unreadable_code="CODEX_CONFIG_UNREADABLE",
        )
        try:
            return os.open(config_path.name, file_flags, dir_fd=parent_fd)
        except OSError as error:
            raise _map_open_error(
                error,
                config_path,
                symlink_code="CODEX_CONFIG_SYMLINK_FORBIDDEN",
                missing_code="CODEX_CONFIG_NOT_FOUND",
                unreadable_code="CODEX_CONFIG_UNREADABLE",
                expect_regular_file=True,
            ) from error
        finally:
            os.close(parent_fd)

    _check_no_symlink_components(
        config_path,
        symlink_code="CODEX_CONFIG_SYMLINK_FORBIDDEN",
        inspect_code="CODEX_CONFIG_UNREADABLE",
    )
    try:
        return os.open(config_path, file_flags)
    except OSError as error:
        raise _map_open_error(
            error,
            config_path,
            symlink_code="CODEX_CONFIG_SYMLINK_FORBIDDEN",
            missing_code="CODEX_CONFIG_NOT_FOUND",
            unreadable_code="CODEX_CONFIG_UNREADABLE",
            expect_regular_file=True,
        ) from error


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


def _read_codex_config_bytes(config_path: Path, max_bytes: int = MAX_CONFIG_FILE_BYTES) -> bytes:
    """Read one bounded config file via single-open descriptor checks."""
    fd = _open_config_fd(config_path)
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
            info.st_size <= max_bytes,
            f"Codex config file exceeds {max_bytes} bytes",
            "CODEX_CONFIG_TOO_LARGE",
        )
        try:
            return _read_bounded_fd(fd, max_bytes)
        except OSError as error:
            raise ContractError(
                "Could not read Codex config file", code="CODEX_CONFIG_UNREADABLE"
            ) from error
    finally:
        os.close(fd)


def _decode_codex_config(raw_bytes: bytes) -> str:
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeError as error:
        raise ContractError(
            "Codex config file is not valid UTF-8", code="CODEX_CONFIG_INVALID_UTF8"
        ) from error


def check_codex_config_file(
    config_path: Path, *, user_config: Path | None = None
) -> dict[str, Any]:
    """Check project policy and optionally compare sandbox keys across two explicit files."""
    project = _parse_codex_config(_decode_codex_config(_read_codex_config_bytes(config_path)))
    findings = list(_config_findings(project))
    if user_config is not None:
        user = _parse_codex_config(_decode_codex_config(_read_codex_config_bytes(user_config)))
        if (_uses_legacy_sandbox(user) and _uses_permissions(project)) or (
            _uses_permissions(user) and _uses_legacy_sandbox(project)
        ):
            findings.append(
                {
                    "code": "CODEX_CROSS_LAYER_SANDBOX_CONFLICT",
                    "severity": "warning",
                    "message": (
                        "User and project layers mix legacy sandbox settings and permission "
                        "profiles. Verify the effective permissions at runtime."
                    ),
                }
            )
    return {
        "schema_version": "1.0",
        "kind": "aiflow-codex-config-check",
        "passed": len(findings) == 0,
        "findings": findings,
    }


def _windows_unc_share(path: PurePath) -> str | None:
    if not isinstance(path, PureWindowsPath) or not path.drive.startswith("\\\\"):
        return None
    parts = [part for part in path.drive[2:].split("\\") if part]
    if len(parts) >= 4 and parts[0] in {"?", "."} and parts[1].casefold() == "unc":
        return parts[3]
    if len(parts) >= 2 and parts[0] not in {"?", "."}:
        return parts[1]
    return None


def _has_forbidden_segment(path: PurePath) -> bool:
    win_non_verbatim = isinstance(path, PureWindowsPath) and not str(path).startswith(
        ("\\\\?\\", "\\\\.\\")
    )
    for part in path.parts:
        if part.casefold() in _FORBIDDEN_EXPORT_SEGMENTS:
            return True
        if (
            win_non_verbatim
            and _win32_effective_component(part).casefold() in _FORBIDDEN_EXPORT_SEGMENTS
        ):
            return True
    share = _windows_unc_share(path)
    if share is None:
        return False
    if share.casefold() in _FORBIDDEN_EXPORT_SEGMENTS:
        return True
    return (
        win_non_verbatim
        and _win32_effective_component(share).casefold() in _FORBIDDEN_EXPORT_SEGMENTS
    )


def _expand_windows_variants(path: _PathT, *, include_abspath: bool = True) -> tuple[_PathT, ...]:
    is_verbatim = isinstance(path, PureWindowsPath) and str(path)[:4] in {"\\\\?\\", "\\\\.\\"}
    if is_verbatim:
        items: list[_PathT] = [path]
        stripped = _strip_windows_device_prefix(path)
        if stripped != path and _win32_normalized_path(stripped) == stripped:
            items.append(stripped)
        return _dedup_paths(items)
    items = [path, _win32_normalized_path(path)]
    if include_abspath:
        for item in list(items):
            if isinstance(item, Path) and isinstance(item, PureWindowsPath):
                items.append(type(item)(os.path.abspath(str(item))))
    return _dedup_paths(items)


def _add_forbidden_root(roots: list[Path], path: Path) -> None:
    raw_abs = _anchor_path(path)
    has_blank_win32_part = isinstance(raw_abs, PureWindowsPath) and any(
        part not in {".", ".."} and not part.rstrip(". ") for part in raw_abs.parts[1:]
    )
    bases = [raw_abs]
    if not has_blank_win32_part:
        with suppress(OSError, RuntimeError):
            bases.append(raw_abs.resolve())
    seen_keys = {(type(root), str(root)) for root in roots}
    for base in bases:
        for variant in _expand_windows_variants(base, include_abspath=not has_blank_win32_part):
            candidates = [variant]
            if not str(variant).startswith(("\\\\?\\", "\\\\.\\")):
                candidates.append(Path(os.path.normpath(str(variant))))
            for candidate in candidates:
                key = (type(candidate), str(candidate))
                if key not in seen_keys:
                    seen_keys.add(key)
                    roots.append(candidate)


def _check_forbidden_export_target(
    raw_path: PurePath, resolved_path: PurePath, repository_root: Path
) -> None:
    raw_abs = _anchor_path(raw_path)
    variants = _dedup_paths(
        (
            *_expand_windows_variants(raw_abs),
            *_expand_windows_variants(resolved_path),
        )
    )
    for candidate in (raw_path, *variants):
        _need(
            not _has_forbidden_segment(candidate),
            "Exporting into .codex, .ai, or .git paths is forbidden",
            "CODEX_EXPORT_TARGET_FORBIDDEN",
        )
    forbidden_roots: list[Path] = []
    for sub in (".codex", ".ai", ".git"):
        _add_forbidden_root(forbidden_roots, repository_root / sub)
    with suppress(RuntimeError):
        _add_forbidden_root(forbidden_roots, Path.home() / ".codex")
    env_codex_home = os.environ.get("CODEX_HOME", "")
    if env_codex_home:
        literal_home = Path(env_codex_home)
        _add_forbidden_root(forbidden_roots, literal_home)
        with suppress(RuntimeError):
            expanded_home = literal_home.expanduser()
            if str(expanded_home) != str(literal_home):
                _add_forbidden_root(forbidden_roots, expanded_home)
    prefix_candidates: list[PurePath] = []
    for variant in variants:
        raw_prefixes = (
            *_effective_path_prefixes(variant),
            variant,
            *variant.parents,
        )
        for anc in raw_prefixes:
            prefix_candidates.append(anc)
            stripped_anc = _strip_windows_device_prefix(anc)
            if stripped_anc != anc and _win32_normalized_path(stripped_anc) == stripped_anc:
                prefix_candidates.append(stripped_anc)
                prefix_candidates.extend(stripped_anc.parents)
    prefixes = _dedup_paths(prefix_candidates)
    for prefix in prefixes:
        for root in forbidden_roots:
            if isinstance(prefix, PureWindowsPath) != isinstance(root, PureWindowsPath):
                continue
            same: bool | None = None
            if isinstance(prefix, Path) and isinstance(root, Path):
                with suppress(OSError, ValueError):
                    same = os.path.samefile(prefix, root)
            if same is True:
                _need(
                    False,
                    "Exporting into protected Codex or repository control directory is forbidden",
                    "CODEX_EXPORT_TARGET_FORBIDDEN",
                )
            if prefix == root or prefix.is_relative_to(root):
                distinct_ancestor = same is False and prefix == root
                if (
                    prefix != root
                    and isinstance(prefix, Path)
                    and isinstance(root, Path)
                    and len(prefix.parts) >= len(root.parts)
                ):
                    matching_ancestor = type(prefix)(*prefix.parts[: len(root.parts)])
                    with suppress(OSError, ValueError):
                        distinct_ancestor = not os.path.samefile(matching_ancestor, root)
                _need(
                    distinct_ancestor,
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


def _format_cleanup_error(error: BaseException) -> str:
    return str(error).strip() or type(error).__name__


def _rollback_path_export(
    output_dir: Path, claimed_id: tuple[int, int] | None, *, remove_empty: bool
) -> str | None:
    if claimed_id is None:
        if remove_empty:
            try:
                info = output_dir.lstat()
                if stat.S_ISDIR(info.st_mode) and not is_reparse_or_symlink(info):
                    output_dir.rmdir()
            except FileNotFoundError:
                return None
            except OSError as error:
                return _format_cleanup_error(error)
        return None
    try:
        if _dir_identity(output_dir) != claimed_id:
            return "claimed directory identity mismatch; preserved foreign directory"
        shutil.rmtree(output_dir)
    except (OSError, ContractError) as error:
        return _format_cleanup_error(error)
    return None


def _write_fd_text(
    dir_fd: int,
    filename: str,
    content: str,
    staged_files: dict[str, tuple[int, int]],
    key: str,
) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(filename, flags, 0o600, dir_fd=dir_fd)
    recorded = False
    try:
        st = os.fstat(fd)
        staged_files[key] = (st.st_dev, st.st_ino)
        recorded = True
        data = content.encode("utf-8")
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    except BaseException:
        if not recorded:
            with suppress(OSError):
                os.unlink(filename, dir_fd=dir_fd)
        raise
    finally:
        os.close(fd)


def _unlink_if_matches(dir_fd: int, name: str, expected_id: tuple[int, int]) -> str | None:
    try:
        fst = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if (fst.st_dev, fst.st_ino) != expected_id:
        return f"file '{name}' identity mismatch; preserved foreign entry"
    os.unlink(name, dir_fd=dir_fd)
    return None


def _remove_verified_subdir(
    dir_fd: int,
    subdir_name: str,
    expected_dir_id: tuple[int, int],
    child_name: str,
    expected_child_id: tuple[int, int] | None,
) -> str | None:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        rfd = os.open(subdir_name, dir_flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    try:
        rst = os.fstat(rfd)
        if (rst.st_dev, rst.st_ino) != expected_dir_id:
            return f"directory '{subdir_name}' identity mismatch"
        if expected_child_id is not None:
            err = _unlink_if_matches(rfd, child_name, expected_child_id)
            if err:
                return err
        view = os.stat(subdir_name, dir_fd=dir_fd, follow_symlinks=False)
        if (view.st_dev, view.st_ino) != expected_dir_id:
            return f"directory '{subdir_name}' name identity mismatch"
        os.rmdir(subdir_name, dir_fd=dir_fd)
    finally:
        os.close(rfd)
    return None


def _cleanup_fd_dir(
    parent_fd: int,
    target_fd: int,
    name: str,
    expected_dir_id: tuple[int, int],
    staged_files: Mapping[str, tuple[int, int]],
    rules_dir_id: tuple[int, int] | None,
    *,
    rules_dir_created: bool = False,
) -> str | None:
    try:
        st = os.fstat(target_fd)
        if (st.st_dev, st.st_ino) != expected_dir_id:
            return f"directory '{name}' identity mismatch; preserved foreign directory"
        for rel in ("manifest.json", "config.toml"):
            if rel in staged_files:
                err = _unlink_if_matches(target_fd, rel, staged_files[rel])
                if err:
                    return err
        if rules_dir_id is not None:
            err = _remove_verified_subdir(
                target_fd,
                "rules",
                rules_dir_id,
                "aiflow-permissions.rules",
                staged_files.get("rules/aiflow-permissions.rules"),
            )
            if err:
                return err
        elif rules_dir_created:
            with suppress(FileNotFoundError):
                os.rmdir("rules", dir_fd=target_fd)
        view = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (view.st_dev, view.st_ino) != expected_dir_id:
            return f"directory '{name}' name identity mismatch"
        os.rmdir(name, dir_fd=parent_fd)
    except OSError as error:
        return _format_cleanup_error(error)
    return None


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


def _stage_bundle_files(
    staging_dir: Path, config_toml: str, rules_text: str, manifest_text: str
) -> None:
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


def _raise_export_error(error: BaseException, cleanup_errors: list[str]) -> NoReturn:
    has_cleanup_error = bool(cleanup_errors)
    detail = "; ".join(msg.strip() or "cleanup failed" for msg in cleanup_errors)
    if isinstance(error, ContractError):
        if has_cleanup_error:
            raise ContractError(
                f"{error.message} (cleanup error: {detail})", code=error.code
            ) from error
        raise error
    msg = "Failed to export Codex bundle"
    if has_cleanup_error:
        msg = f"{msg} (cleanup error: {detail})"
    raise ContractError(msg, code="CODEX_EXPORT_FAILED") from error


def _verify_fresh_claimed_dir(dst_fd: int) -> tuple[int, int]:
    st = os.fstat(dst_fd)
    uid_ok = not hasattr(os, "geteuid") or st.st_uid == os.geteuid()
    _need(
        stat.S_ISDIR(st.st_mode) and uid_ok and os.listdir(dst_fd) == [],
        "Claimed export directory failed ownership or emptiness check",
        "CODEX_EXPORT_FAILED",
    )
    return (st.st_dev, st.st_ino)


def _write_codex_bundle_fd(
    output_dir: Path, config_toml: str, rules_text: str, manifest_text: str
) -> None:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    parent_fd = _open_dir_chain_fd(
        output_dir.parent,
        symlink_code="CODEX_EXPORT_SYMLINK_FORBIDDEN",
        missing_code="CODEX_EXPORT_FAILED",
        unreadable_code="CODEX_EXPORT_FAILED",
    )
    stage_name = f".aiflow-codex-stage-{os.getpid()}-{secrets.token_hex(6)}"
    stage_created = False
    stage_fd: int | None = None
    dst_fd: int | None = None
    stage_id: tuple[int, int] | None = None
    claimed_id: tuple[int, int] | None = None
    claim_returned = False
    rules_dir_created = False
    rules_dir_id: tuple[int, int] | None = None
    staged_files: dict[str, tuple[int, int]] = {}
    try:
        try:
            os.mkdir(stage_name, 0o700, dir_fd=parent_fd)
            stage_created = True
            stage_fd = os.open(stage_name, dir_flags, dir_fd=parent_fd)
            stage_st = os.fstat(stage_fd)
            stage_id = (stage_st.st_dev, stage_st.st_ino)
            os.mkdir("rules", 0o700, dir_fd=stage_fd)
            rules_dir_created = True
            rfd = os.open("rules", dir_flags, dir_fd=stage_fd)
            try:
                rst = os.fstat(rfd)
                rules_dir_id = (rst.st_dev, rst.st_ino)
                _write_fd_text(
                    rfd,
                    "aiflow-permissions.rules",
                    rules_text,
                    staged_files,
                    "rules/aiflow-permissions.rules",
                )
            finally:
                os.close(rfd)
            _write_fd_text(stage_fd, "config.toml", config_toml, staged_files, "config.toml")
            _write_fd_text(stage_fd, "manifest.json", manifest_text, staged_files, "manifest.json")
        except OSError as error:
            raise ContractError(
                "Could not stage Codex bundle", code="CODEX_EXPORT_FAILED"
            ) from error

        try:
            os.mkdir(output_dir.name, 0o700, dir_fd=parent_fd)
            claim_returned = True
        except FileExistsError as error:
            raise ContractError(
                "Export output directory already exists", code="CODEX_EXPORT_EXISTS"
            ) from error
        except OSError as error:
            raise ContractError(
                "Could not claim export directory", code="CODEX_EXPORT_FAILED"
            ) from error

        dst_fd = os.open(output_dir.name, dir_flags, dir_fd=parent_fd)
        claimed_id = _verify_fresh_claimed_dir(dst_fd)
        for rel in ("rules", "config.toml", "manifest.json"):
            os.rename(rel, rel, src_dir_fd=stage_fd, dst_dir_fd=dst_fd)
    except BaseException as error:
        cleanup_errors: list[str] = []
        if dst_fd is not None and claimed_id is not None:
            rb_err = _cleanup_fd_dir(
                parent_fd, dst_fd, output_dir.name, claimed_id, staged_files, rules_dir_id
            )
            if rb_err:
                cleanup_errors.append(rb_err)
        elif claim_returned:
            try:
                view = os.stat(output_dir.name, dir_fd=parent_fd, follow_symlinks=False)
                uid_ok = not hasattr(os, "geteuid") or view.st_uid == os.geteuid()
                if stat.S_ISDIR(view.st_mode) and uid_ok:
                    os.rmdir(output_dir.name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            except OSError as rm_err:
                cleanup_errors.append(_format_cleanup_error(rm_err))
        if stage_fd is not None and stage_id is not None:
            stg_err = _cleanup_fd_dir(
                parent_fd,
                stage_fd,
                stage_name,
                stage_id,
                staged_files,
                rules_dir_id,
                rules_dir_created=rules_dir_created,
            )
            if stg_err:
                cleanup_errors.append(stg_err)
        elif stage_created:
            try:
                os.rmdir(stage_name, dir_fd=parent_fd)
            except OSError as stg_err:
                cleanup_errors.append(_format_cleanup_error(stg_err))
        _raise_export_error(error, cleanup_errors)
    else:
        assert stage_fd is not None and stage_id is not None
        post_stg_err = _cleanup_fd_dir(
            parent_fd, stage_fd, stage_name, stage_id, staged_files, rules_dir_id
        )
        if post_stg_err:
            raise ContractError(
                f"Exported Codex bundle, but staging cleanup failed: {post_stg_err}",
                code="CODEX_EXPORT_CLEANUP_FAILED",
            )
    finally:
        if dst_fd is not None:
            os.close(dst_fd)
        if stage_fd is not None:
            os.close(stage_fd)
        os.close(parent_fd)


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
    canonical_output = _win32_normalized_leaf(resolved_dir)
    _check_forbidden_export_target(output_dir, canonical_output, repository_root)
    if resolved_dir != canonical_output:
        _check_forbidden_export_target(output_dir, resolved_dir, repository_root)
    _need(
        not output_dir.exists()
        and not output_dir.is_symlink()
        and not resolved_dir.exists()
        and not canonical_output.exists()
        and not canonical_output.is_symlink(),
        "Export output directory already exists",
        "CODEX_EXPORT_EXISTS",
    )

    parent = canonical_output.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise ContractError(
            "Could not prepare export parent directory", code="CODEX_EXPORT_FAILED"
        ) from error
    _check_no_symlink_components(
        canonical_output,
        symlink_code="CODEX_EXPORT_SYMLINK_FORBIDDEN",
        inspect_code="CODEX_EXPORT_FAILED",
    )
    _check_forbidden_export_target(canonical_output, canonical_output.resolve(), repository_root)

    if claim_dir is None and publish_entry is None and _supports_dir_fd_ops():
        _write_codex_bundle_fd(canonical_output, config_toml, rules_text, manifest_text)
        return

    try:
        staging_dir = Path(tempfile.mkdtemp(prefix=".aiflow-codex-stage-", dir=parent))
    except OSError as error:
        raise ContractError(
            "Could not create export staging directory", code="CODEX_EXPORT_FAILED"
        ) from error

    claim_returned = False
    claimed_id: tuple[int, int] | None = None
    claimer = _claim_output_dir if claim_dir is None else claim_dir
    publisher = _publish_staged_entry if publish_entry is None else publish_entry
    try:
        _stage_bundle_files(staging_dir, config_toml, rules_text, manifest_text)
        try:
            claimer(canonical_output)
            claim_returned = True
        except FileExistsError as error:
            raise ContractError(
                "Export output directory already exists", code="CODEX_EXPORT_EXISTS"
            ) from error
        except OSError as error:
            raise ContractError(
                "Could not claim export directory", code="CODEX_EXPORT_FAILED"
            ) from error
        claimed_id = _dir_identity(canonical_output)
        for rel in ("rules", "config.toml", "manifest.json"):
            _verify_claimed_identity(canonical_output, claimed_id)
            publisher(staging_dir / rel, canonical_output / rel)
    except BaseException as error:
        cleanup_errors: list[str] = []
        rb_err = _rollback_path_export(canonical_output, claimed_id, remove_empty=claim_returned)
        if rb_err:
            cleanup_errors.append(rb_err)
        try:
            if staging_dir.exists():
                shutil.rmtree(staging_dir)
        except OSError as stg_err:
            cleanup_errors.append(_format_cleanup_error(stg_err))
        _raise_export_error(error, cleanup_errors)

    try:
        shutil.rmtree(staging_dir)
    except OSError as error:
        raise ContractError(
            f"Exported Codex bundle, but staging cleanup failed: {_format_cleanup_error(error)}",
            code="CODEX_EXPORT_CLEANUP_FAILED",
        ) from error


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_activation_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"act-{stamp}-{secrets.token_hex(4)}"


def _resolve_activation_target(repository_root: Path, target_dir: Path | None) -> Path:
    """Validate and resolve the repo-local `.codex/` activation directory."""
    _check_no_symlink_components(
        repository_root,
        symlink_code="CODEX_ACTIVATION_TARGET_FORBIDDEN",
        inspect_code="CODEX_ACTIVATION_TARGET_FORBIDDEN",
    )
    resolved_repo = repository_root.resolve()
    expected_codex = resolved_repo / ".codex"
    raw_target = (repository_root / ".codex") if target_dir is None else target_dir

    _check_no_symlink_components(
        raw_target,
        symlink_code="CODEX_ACTIVATION_TARGET_FORBIDDEN",
        inspect_code="CODEX_ACTIVATION_TARGET_FORBIDDEN",
    )
    raw_abs = _anchor_path(raw_target)
    _need(
        not (isinstance(raw_abs, PureWindowsPath) and str(raw_abs)[:4] in {"\\\\?\\", "\\\\.\\"}),
        "Windows verbatim paths are forbidden for Codex activation",
        "CODEX_ACTIVATION_TARGET_FORBIDDEN",
    )
    _need(
        _win32_normalized_path(raw_abs) == raw_abs,
        "Normalized path mismatch is forbidden for Codex activation",
        "CODEX_ACTIVATION_TARGET_FORBIDDEN",
    )
    resolved_target = raw_abs.resolve()
    _check_no_symlink_components(
        resolved_target,
        symlink_code="CODEX_ACTIVATION_TARGET_FORBIDDEN",
        inspect_code="CODEX_ACTIVATION_TARGET_FORBIDDEN",
    )

    forbidden_roots: list[Path] = []
    for sub in (".ai", ".git"):
        _add_forbidden_root(forbidden_roots, resolved_repo / sub)
    with suppress(RuntimeError):
        _add_forbidden_root(forbidden_roots, Path.home() / ".codex")
    env_codex_home = os.environ.get("CODEX_HOME", "")
    if env_codex_home:
        literal_home = Path(env_codex_home)
        _add_forbidden_root(forbidden_roots, literal_home)
        with suppress(RuntimeError):
            expanded_home = literal_home.expanduser()
            if str(expanded_home) != str(literal_home):
                _add_forbidden_root(forbidden_roots, expanded_home)

    variants = _dedup_paths(
        (
            *_expand_windows_variants(raw_abs),
            *_expand_windows_variants(resolved_target),
        )
    )
    prefix_candidates: list[PurePath] = []
    for variant in variants:
        prefix_candidates.extend((*_effective_path_prefixes(variant), variant, *variant.parents))
    for prefix in _dedup_paths(prefix_candidates):
        for root in forbidden_roots:
            if isinstance(prefix, PureWindowsPath) != isinstance(root, PureWindowsPath):
                continue
            same: bool | None = None
            if isinstance(prefix, Path) and isinstance(root, Path):
                with suppress(OSError, ValueError):
                    same = os.path.samefile(prefix, root)
            _need(
                same is not True,
                "Activating into forbidden Codex or repository control directory is forbidden",
                "CODEX_ACTIVATION_TARGET_FORBIDDEN",
            )
            if prefix == root or prefix.is_relative_to(root):
                distinct = same is False and prefix == root
                if (
                    prefix != root
                    and isinstance(prefix, Path)
                    and isinstance(root, Path)
                    and len(prefix.parts) >= len(root.parts)
                ):
                    anc = type(prefix)(*prefix.parts[: len(root.parts)])
                    with suppress(OSError, ValueError):
                        distinct = not os.path.samefile(anc, root)
                _need(
                    distinct,
                    "Activating into forbidden Codex or repository control directory is forbidden",
                    "CODEX_ACTIVATION_TARGET_FORBIDDEN",
                )

    norm_raw = Path(os.path.normpath(str(raw_abs)))
    _need(
        norm_raw.name == ".codex" and resolved_target == expected_codex,
        "Codex activation is only permitted at <repo_root>/.codex",
        "CODEX_ACTIVATION_TARGET_FORBIDDEN",
    )

    if expected_codex.exists():
        try:
            info = expected_codex.lstat()
        except OSError as error:
            raise ContractError(
                "Could not inspect Codex activation directory",
                code="CODEX_ACTIVATION_TARGET_FORBIDDEN",
            ) from error
        _need(
            stat.S_ISDIR(info.st_mode) and not is_reparse_or_symlink(info),
            "Codex activation target must be a real directory",
            "CODEX_ACTIVATION_TARGET_FORBIDDEN",
        )
        if _supports_dir_fd_ops():
            fd = _open_dir_chain_fd(
                expected_codex,
                symlink_code="CODEX_ACTIVATION_TARGET_FORBIDDEN",
                missing_code="CODEX_ACTIVATION_TARGET_FORBIDDEN",
                unreadable_code="CODEX_ACTIVATION_TARGET_FORBIDDEN",
            )
            os.close(fd)

    return expected_codex


def _check_activation_subpaths(codex_dir: Path) -> None:
    managed_paths = (
        codex_dir / _MANAGED_CONFIG_REL,
        codex_dir / "rules",
        codex_dir / _MANAGED_RULES_REL,
        codex_dir / _ACTIVATION_RECEIPT_NAME,
        codex_dir / _ACTIVATION_BACKUPS_DIR,
    )
    for subpath in managed_paths:
        _check_no_symlink_components(
            subpath,
            symlink_code="CODEX_ACTIVATION_TARGET_FORBIDDEN",
            inspect_code="CODEX_ACTIVATION_TARGET_FORBIDDEN",
        )


def _render_managed_config_blocks(
    policy: PolicyBundle, *, default_profile: str = DEFAULT_CODEX_PROFILE
) -> tuple[str, str]:
    profiles = _build_codex_profiles(policy, default_profile=default_profile)
    version_meta = (
        f"# Policy version: {_sanitize_comment_metadata(policy.policy_version)} "
        f"({_sanitize_comment_metadata(policy.sha256[:12])})"
    )
    root_lines = [
        _ROOT_BLOCK_BEGIN,
        "# Managed by `aiflow codex activate` — do not edit between markers.",
        version_meta,
        'approval_policy = "on-request"',
        f"default_permissions = {_toml_str(default_profile)}",
        _ROOT_BLOCK_END,
    ]
    perm_lines = [
        _PERMISSIONS_BLOCK_BEGIN,
        "# Managed by `aiflow codex activate` — do not edit between markers.",
        version_meta,
        "",
    ]
    for name in CODEX_PROFILE_NAMES:
        perm_lines.extend(_render_profile_lines(name, profiles[name]))
    if perm_lines and perm_lines[-1] == "":
        perm_lines.pop()
    perm_lines.append(_PERMISSIONS_BLOCK_END)
    return "\n".join(root_lines), "\n".join(perm_lines)


def _advance_multiline_quote_state(line: str, quote_delim: str | None) -> str | None:
    idx = 0
    length = len(line)
    while idx < length:
        if quote_delim is None:
            ch = line[idx]
            if ch == "#":
                break
            if line[idx : idx + 3] in {'"""', "'''"}:
                quote_delim = line[idx : idx + 3]
                idx += 3
                continue
            if ch in {'"', "'"}:
                end_ch = ch
                idx += 1
                while idx < length:
                    if end_ch == '"' and line[idx] == "\\":
                        idx += 2
                        continue
                    if line[idx] == end_ch:
                        idx += 1
                        break
                    idx += 1
                continue
            idx += 1
        else:
            if quote_delim == '"""' and line[idx] == "\\":
                idx += 2
                continue
            if line[idx : idx + 3] == quote_delim:
                quote_delim = None
                idx += 3
                continue
            idx += 1
    return quote_delim


def _find_first_toml_table_line(lines: list[str]) -> int | None:
    quote_delim: str | None = None
    for idx, line in enumerate(lines):
        if quote_delim is None:
            stripped = line.lstrip()
            if stripped.startswith("["):
                return idx
        quote_delim = _advance_multiline_quote_state(line, quote_delim)
    return None


def _locate_managed_markers(
    lines: list[str],
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    positions: dict[str, list[int]] = {marker: [] for marker in _ALL_MANAGED_MARKERS}
    for idx, line in enumerate(lines):
        stripped = line.strip()
        for marker in _ALL_MANAGED_MARKERS:
            if stripped == marker:
                positions[marker].append(idx)
            elif marker in line:
                raise ContractError(
                    "Corrupted managed block marker in Codex config.toml",
                    code="CODEX_MANAGED_BLOCK_CORRUPTED",
                )

    for marker, hits in positions.items():
        _need(
            len(hits) <= 1,
            f"Duplicate managed block marker: {marker}",
            "CODEX_MANAGED_BLOCK_CORRUPTED",
        )

    def _pair(begin_m: str, end_m: str) -> tuple[int, int] | None:
        b_hits = positions[begin_m]
        e_hits = positions[end_m]
        _need(
            len(b_hits) == len(e_hits),
            "Incomplete managed block marker pair in Codex config.toml",
            "CODEX_MANAGED_BLOCK_CORRUPTED",
        )
        if not b_hits:
            return None
        _need(
            b_hits[0] < e_hits[0],
            "Out-of-order managed block markers in Codex config.toml",
            "CODEX_MANAGED_BLOCK_CORRUPTED",
        )
        return (b_hits[0], e_hits[0])

    root_span = _pair(_ROOT_BLOCK_BEGIN, _ROOT_BLOCK_END)
    perm_span = _pair(_PERMISSIONS_BLOCK_BEGIN, _PERMISSIONS_BLOCK_END)
    if root_span is not None and perm_span is not None:
        _need(
            root_span[1] < perm_span[0],
            "Nested or out-of-order managed blocks in Codex config.toml",
            "CODEX_MANAGED_BLOCK_CORRUPTED",
        )
    if root_span is not None:
        first_table = _find_first_toml_table_line(lines[: root_span[0]])
        _need(
            first_table is None,
            "Managed root block cannot appear after a TOML table header",
            "CODEX_MANAGED_BLOCK_CORRUPTED",
        )
    return root_span, perm_span


def _merge_managed_codex_config(
    existing_text: str | None, root_block: str, permissions_block: str
) -> str:
    root_lines = root_block.splitlines()
    perm_lines = permissions_block.splitlines()
    if existing_text is None or existing_text.strip() == "":
        return "\n".join([*root_lines, "", *perm_lines]) + "\n"

    lines = existing_text.splitlines()
    root_span, perm_span = _locate_managed_markers(lines)

    if perm_span is not None:
        lines[perm_span[0] : perm_span[1] + 1] = perm_lines

    if root_span is not None:
        lines[root_span[0] : root_span[1] + 1] = root_lines
    else:
        first_table = _find_first_toml_table_line(lines)
        if first_table is None:
            while lines and lines[-1] == "":
                lines.pop()
            if lines:
                lines.append("")
            lines.extend(root_lines)
        else:
            before = lines[:first_table]
            after = lines[first_table:]
            while before and before[-1] == "":
                before.pop()
            merged_prefix: list[str] = list(before)
            if merged_prefix:
                merged_prefix.append("")
            merged_prefix.extend(root_lines)
            merged_prefix.append("")
            lines = [*merged_prefix, *after]

    if perm_span is None:
        while lines and lines[-1] == "":
            lines.pop()
        if lines:
            lines.append("")
        lines.extend(perm_lines)

    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class _ActivationState:
    # Current bytes include the receipt for compensation. The backup spans the whole cycle.
    current: dict[str, bytes | None]
    receipt: dict[str, Any] | None
    backup: dict[str, bytes | None]

    @property
    def active(self) -> bool:
        return (
            self.receipt is not None and self.receipt["activation_status"] == "activated_repo_local"
        )


_BACKUP_CORRUPTED = "CODEX_ROLLBACK_BACKUP_CORRUPTED"


def _read_activation_file(
    path: Path, code: str, config_limit: int = MAX_CONFIG_FILE_BYTES
) -> bytes | None:
    _check_no_symlink_components(
        path, symlink_code="CODEX_ACTIVATION_TARGET_FORBIDDEN", inspect_code=code
    )
    try:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        _need(stat.S_ISREG(info.st_mode), "Expected a regular Codex activation file", code)
        if path.name == _MANAGED_CONFIG_REL:
            return _read_codex_config_bytes(path, config_limit)
        return path.read_bytes()
    except OSError as error:
        raise ContractError("Could not read Codex activation file", code=code) from error


def _activation_json(data: bytes) -> dict[str, Any]:
    try:
        value = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise ContractError(
            "Malformed Codex activation metadata", code=_BACKUP_CORRUPTED
        ) from error
    if not isinstance(value, dict):
        raise ContractError("Invalid Codex activation metadata", code=_BACKUP_CORRUPTED)
    return value


def _valid_digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _decode_activation_receipt(raw: bytes) -> dict[str, Any]:
    receipt = _activation_json(raw)
    activation_id = receipt.get("activation_id")
    pre = receipt.get("pre_image_sha256")
    post = receipt.get("post_image_sha256")
    status = receipt.get("activation_status")
    _need(
        receipt.get("schema_version") == "1.0"
        and receipt.get("kind") == "aiflow-codex-activation-receipt"
        and isinstance(activation_id, str)
        and re.fullmatch(r"act-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}", activation_id) is not None
        and receipt.get("backup_dir") == f"{_ACTIVATION_BACKUPS_DIR}/{activation_id}"
        and isinstance(receipt.get("policy_version"), str)
        and _valid_digest(receipt.get("policy_sha256"))
        and receipt.get("default_profile") in CODEX_PROFILE_NAMES
        and isinstance(receipt.get("activated_at"), str)
        and status in ("activated_repo_local", "rolled_back")
        and (status != "rolled_back" or isinstance(receipt.get("rolled_back_at"), str))
        and isinstance(pre, dict)
        and isinstance(post, dict)
        and pre.keys() == post.keys() == set(_MANAGED_ACTIVATION_FILES)
        and all(value is None or _valid_digest(value) for value in pre.values())
        and all(_valid_digest(value) for value in post.values()),
        "Codex activation receipt is missing or has invalid fields",
        _BACKUP_CORRUPTED,
    )
    return receipt


def _load_activation_state(
    codex_dir: Path, active_config_limit: int = MAX_CONFIG_FILE_BYTES
) -> _ActivationState:
    raw = _read_activation_file(codex_dir / _ACTIVATION_RECEIPT_NAME, _BACKUP_CORRUPTED)
    receipt = _decode_activation_receipt(raw) if raw is not None else None
    active = receipt is not None and receipt["activation_status"] == "activated_repo_local"
    limit = active_config_limit if active else MAX_CONFIG_FILE_BYTES
    current = {
        rel: _read_activation_file(codex_dir / rel, "CODEX_ACTIVATION_TARGET_FORBIDDEN", limit)
        for rel in _MANAGED_ACTIVATION_FILES
    }
    current[_ACTIVATION_RECEIPT_NAME] = raw
    if receipt is None or not active:
        return _ActivationState(current, receipt, {})

    activation_id = receipt["activation_id"]
    pre = receipt["pre_image_sha256"]
    backup_dir = codex_dir / receipt["backup_dir"]
    meta = _read_activation_file(backup_dir / "backup-meta.json", _BACKUP_CORRUPTED)
    _need(
        meta is not None
        and _activation_json(meta)
        == {"schema_version": "1.0", "activation_id": activation_id, "pre_image_sha256": pre},
        "Codex backup metadata is missing or does not match the receipt",
        _BACKUP_CORRUPTED,
    )
    backup: dict[str, bytes | None] = {}
    for rel in _MANAGED_ACTIVATION_FILES:
        data = _read_activation_file(backup_dir / rel, _BACKUP_CORRUPTED)
        _need(
            (_sha256_bytes(data) if data is not None else None) == pre[rel],
            f"Backup checksum or presence mismatch for '{rel}'",
            _BACKUP_CORRUPTED,
            file=rel,
        )
        backup[rel] = data
        live = current[rel]
        _need(
            live is not None and _sha256_bytes(live) == receipt["post_image_sha256"][rel],
            f"Drift detected: managed file '{rel}' is missing or modified",
            "CODEX_ROLLBACK_DRIFT_DETECTED",
            file=rel,
        )
    return _ActivationState(current, receipt, backup)


def _compute_activation_plan(
    repository_root: Path,
    *,
    default_profile: str = DEFAULT_CODEX_PROFILE,
    target_dir: Path | None = None,
) -> tuple[dict[str, Any], Path, _ActivationState, dict[str, bytes]]:
    codex_dir = _resolve_activation_target(repository_root, target_dir)
    _check_activation_subpaths(codex_dir)

    policy = load_policy_bundle(repository_root)
    root_block, permissions_block = _render_managed_config_blocks(
        policy, default_profile=default_profile
    )
    rules_text = render_codex_execpolicy_rules(policy)

    state = _load_activation_state(codex_dir)
    existing_config_bytes = state.current[_MANAGED_CONFIG_REL]
    existing_config_text: str | None = None
    if existing_config_bytes is not None:
        existing_config_text = _decode_codex_config(existing_config_bytes)
        preflight = check_codex_config_conflicts(existing_config_text)
        _need(
            not preflight,
            "Existing Codex config.toml has policy/config conflicts",
            "CODEX_CONFIG_CONFLICT",
            findings=list(preflight),
        )

    existing_rules_bytes = state.current[_MANAGED_RULES_REL]
    existing_rules_text: str | None = None
    if existing_rules_bytes is not None:
        existing_rules_text = existing_rules_bytes.decode("utf-8", errors="replace")

    candidate_config_text = _merge_managed_codex_config(
        existing_config_text, root_block, permissions_block
    )
    try:
        tomllib.loads(candidate_config_text)
        post_conflicts = check_codex_config_conflicts(candidate_config_text)
    except (tomllib.TOMLDecodeError, ValueError, RecursionError, ContractError) as error:
        raise ContractError(
            f"Merged Codex config failed post-merge validation: {error}",
            code="CODEX_CONFIG_CONFLICT",
        ) from error
    _need(
        not post_conflicts,
        "Merged Codex config has policy/config conflicts",
        "CODEX_CONFIG_CONFLICT",
        findings=list(post_conflicts),
    )

    candidate_config_bytes = candidate_config_text.encode("utf-8")
    _need(
        len(candidate_config_bytes) <= MAX_CONFIG_FILE_BYTES,
        "Merged Codex configuration is too large to activate safely",
        "CODEX_CONFIG_TOO_LARGE",
    )
    candidate_rules_bytes = rules_text.encode("utf-8")

    config_changed = existing_config_bytes != candidate_config_bytes
    rules_changed = existing_rules_bytes != candidate_rules_bytes
    changed = config_changed or rules_changed

    config_diff = "".join(
        difflib.unified_diff(
            (existing_config_text or "").splitlines(keepends=True),
            candidate_config_text.splitlines(keepends=True),
            fromfile="a/.codex/config.toml",
            tofile="b/.codex/config.toml",
        )
    )
    rules_diff = "".join(
        difflib.unified_diff(
            (existing_rules_text or "").splitlines(keepends=True),
            rules_text.splitlines(keepends=True),
            fromfile="a/.codex/rules/aiflow-permissions.rules",
            tofile="b/.codex/rules/aiflow-permissions.rules",
        )
    )

    target_digests: dict[str, dict[str, Any]] = {
        _MANAGED_CONFIG_REL: {
            "before_sha256": (
                _sha256_bytes(existing_config_bytes) if existing_config_bytes is not None else None
            ),
            "after_sha256": _sha256_bytes(candidate_config_bytes),
            "changed": config_changed,
        },
        _MANAGED_RULES_REL: {
            "before_sha256": (
                _sha256_bytes(existing_rules_bytes) if existing_rules_bytes is not None else None
            ),
            "after_sha256": _sha256_bytes(candidate_rules_bytes),
            "changed": rules_changed,
        },
    }

    plan: dict[str, Any] = {
        "schema_version": "1.0",
        "kind": "aiflow-codex-activation",
        "dry_run": True,
        "activation_status": "activation_planned" if changed else "already_activated",
        "changed": changed,
        "default_profile": default_profile,
        "policy_version": policy.policy_version,
        "policy_sha256": policy.sha256,
        "target_dir": str(codex_dir),
        "target_digests": target_digests,
        "unified_diff": {
            _MANAGED_CONFIG_REL: config_diff,
            _MANAGED_RULES_REL: rules_diff,
        },
    }
    post_images: dict[str, bytes] = {
        _MANAGED_CONFIG_REL: candidate_config_bytes,
        _MANAGED_RULES_REL: candidate_rules_bytes,
    }
    return plan, codex_dir, state, post_images


def _atomic_write_bytes(target_path: Path, data: bytes, staging_paths: list[Path]) -> None:
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".aiflow-stage-{target_path.name}-",
        dir=target_path.parent,
    )
    stage_path = Path(tmp_name)
    staging_paths.append(stage_path)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    _publish_staged_entry(stage_path, target_path)
    if stage_path in staging_paths:
        staging_paths.remove(stage_path)


def _json_bytes(data: Mapping[str, Any]) -> bytes:
    return (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _write_image(path: Path, image: bytes | None, staging: list[Path]) -> None:
    if image is None:
        path.unlink()
    else:
        _atomic_write_bytes(path, image, staging)


def _publish_activation(
    codex_dir: Path,
    state: _ActivationState,
    images: Mapping[str, bytes | None],
    receipt: dict[str, Any],
) -> None:
    # Write the receipt last. A failed replace can raise after publishing its new bytes.
    changes = {**images, _ACTIVATION_RECEIPT_NAME: _json_bytes(receipt)}
    config_limit = max(MAX_CONFIG_FILE_BYTES, len(state.current[_MANAGED_CONFIG_REL] or b""))
    attempted: list[str] = []
    staging: list[Path] = []
    try:
        if not state.active:
            (codex_dir / "rules").mkdir(parents=True, exist_ok=True)
            backup_dir = codex_dir / receipt["backup_dir"]
            backup_dir.mkdir(parents=True, exist_ok=False)
            for rel in _MANAGED_ACTIVATION_FILES:
                data = state.current[rel]
                if data is not None:
                    path = backup_dir / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    _atomic_write_bytes(path, data, staging)
            meta = {k: receipt[k] for k in ("schema_version", "activation_id", "pre_image_sha256")}
            _atomic_write_bytes(backup_dir / "backup-meta.json", _json_bytes(meta), staging)

        for rel, image in changes.items():
            path = codex_dir / rel
            _need(
                _read_activation_file(path, "CODEX_ACTIVATION_FAILED", config_limit)
                == state.current[rel],
                "Codex activation target changed before publication",
                "CODEX_ROLLBACK_DRIFT_DETECTED",
                file=rel,
            )
            attempted.append(rel)
            _write_image(path, image, staging)
    except BaseException as error:
        failed: list[str] = []
        for rel in reversed(attempted):
            path = codex_dir / rel
            try:
                live = _read_activation_file(path, "CODEX_ACTIVATION_FAILED", config_limit)
                if live == state.current[rel]:
                    continue
                if live != changes[rel]:
                    failed.append(rel)  # Never overwrite an unrelated edit.
                    continue
                _write_image(path, state.current[rel], staging)
            except BaseException:
                failed.append(rel)
        if failed:
            raise ContractError(
                "Codex activation update failed and compensation was incomplete",
                code="CODEX_ACTIVATION_FAILED",
                details={"unrestored_files": failed, "backup_dir": receipt["backup_dir"]},
            ) from error
        if isinstance(error, ContractError):
            raise
        raise ContractError(
            "Failed to update repo-local Codex activation",
            code="CODEX_ACTIVATION_FAILED",
        ) from error
    finally:
        for stage_path in staging:
            with suppress(OSError):
                stage_path.unlink()


def plan_codex_activation(
    repository_root: Path,
    *,
    default_profile: str = DEFAULT_CODEX_PROFILE,
    target_dir: Path | None = None,
) -> dict[str, Any]:
    """Compute a zero-write dry-run plan for repo-local Codex permission activation."""
    plan, _, _, _ = _compute_activation_plan(
        repository_root,
        default_profile=default_profile,
        target_dir=target_dir,
    )
    return plan


def apply_codex_activation(
    repository_root: Path,
    *,
    default_profile: str = DEFAULT_CODEX_PROFILE,
    target_dir: Path | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Plan or atomically apply repo-local Codex permission activation."""
    plan, codex_dir, state, post_images = _compute_activation_plan(
        repository_root,
        default_profile=default_profile,
        target_dir=target_dir,
    )
    if dry_run:
        return plan
    if not plan["changed"]:
        return {
            **plan,
            "dry_run": False,
            "activation_status": "already_activated",
        }

    if state.active:
        assert state.receipt is not None
        activation_id = state.receipt["activation_id"]
        pre_hashes = state.receipt["pre_image_sha256"]
    else:
        activation_id = _new_activation_id()
        pre_hashes = {
            rel: plan["target_digests"][rel]["before_sha256"] for rel in _MANAGED_ACTIVATION_FILES
        }
    activated_at = _utc_now_iso()
    backup_rel = f"{_ACTIVATION_BACKUPS_DIR}/{activation_id}"
    receipt_path = codex_dir / _ACTIVATION_RECEIPT_NAME
    receipt = {
        "schema_version": "1.0",
        "kind": "aiflow-codex-activation-receipt",
        "activation_id": activation_id,
        "policy_version": plan["policy_version"],
        "policy_sha256": plan["policy_sha256"],
        "default_profile": default_profile,
        "pre_image_sha256": pre_hashes,
        "post_image_sha256": {
            rel: plan["target_digests"][rel]["after_sha256"] for rel in _MANAGED_ACTIVATION_FILES
        },
        "backup_dir": backup_rel,
        "activated_at": activated_at,
        "activation_status": "activated_repo_local",
    }
    _publish_activation(codex_dir, state, post_images, receipt)

    return {
        **plan,
        "dry_run": False,
        "activation_status": "activated_repo_local",
        "activation_id": activation_id,
        "activated_at": activated_at,
        "backup_dir": backup_rel,
        "receipt_path": str(receipt_path),
    }


def rollback_codex_activation(
    repository_root: Path,
    *,
    target_dir: Path | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Plan or atomically roll back the latest repo-local Codex activation."""
    codex_dir = _resolve_activation_target(repository_root, target_dir)
    _check_activation_subpaths(codex_dir)

    receipt_path = codex_dir / _ACTIVATION_RECEIPT_NAME
    # Older releases capped the input but appended managed blocks beyond that cap.
    state = _load_activation_state(codex_dir, active_config_limit=2 * MAX_CONFIG_FILE_BYTES)
    receipt = state.receipt
    if receipt is None:
        raise ContractError(
            "Codex activation receipt not found", code="CODEX_ACTIVATION_RECEIPT_NOT_FOUND"
        )
    activation_id = receipt["activation_id"]
    if not state.active:
        return {
            "schema_version": "1.0",
            "kind": "aiflow-codex-rollback",
            "dry_run": dry_run,
            "activation_status": "rolled_back",
            "changed": False,
            "activation_id": activation_id,
            "target_dir": str(codex_dir),
            "receipt_path": str(receipt_path),
        }

    backup_rel = receipt["backup_dir"]
    restore_data = state.backup
    restored_actions = {
        rel: ("restore" if data is not None else "remove") for rel, data in restore_data.items()
    }
    if dry_run:
        return {
            "schema_version": "1.0",
            "kind": "aiflow-codex-rollback",
            "dry_run": True,
            "activation_status": "rollback_planned",
            "changed": True,
            "activation_id": activation_id,
            "target_dir": str(codex_dir),
            "backup_dir": backup_rel,
            "receipt_path": str(receipt_path),
            "restored_files": restored_actions,
        }

    updated_receipt = {
        **receipt,
        "activation_status": "rolled_back",
        "rolled_back_at": _utc_now_iso(),
    }
    _publish_activation(codex_dir, state, restore_data, updated_receipt)

    return {
        "schema_version": "1.0",
        "kind": "aiflow-codex-rollback",
        "dry_run": False,
        "activation_status": "rolled_back",
        "changed": True,
        "activation_id": activation_id,
        "target_dir": str(codex_dir),
        "backup_dir": backup_rel,
        "receipt_path": str(receipt_path),
        "restored_files": restored_actions,
    }
