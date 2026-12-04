"""Reviewed, non-overwriting installation of repository-owned seed resources.

Digests bind bytes and observed facts; they do not authenticate an actor or grant
permission. Installation never imports the source repository's identity/history.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import tomllib
from collections.abc import Callable, Mapping, Sequence
from importlib.resources import files
from pathlib import Path
from typing import Any, NoReturn
from uuid import UUID, uuid4

import yaml

from aiflow import initialization_git as git
from aiflow.contracts import schema_directory_context
from aiflow.coverage_check import validate_source_domain
from aiflow.errors import AiflowError
from aiflow.initialization_git import is_reparse_stat
from aiflow.initialization_posix import PosixFilesystem
from aiflow.initialization_windows import WindowsFilesystem
from aiflow.policy import (
    NODE_POLICY_VERSION,
    NODE_V2_POLICY_VERSION,
    POLICY_FILES,
    PolicyBundle,
    UniqueKeyLoader,
    is_node_policy,
    load_policy_bundle,
)
from aiflow.resource_bundle import (
    BUNDLE_VERSION,
    CLI_VERSION,
    MAX_BUNDLE_BYTES,
    MAX_RESOURCE_BYTES,
    RESOURCE_KINDS,
    read_bundle,
)
from aiflow.verification import (
    PYTEST_CHECK_IDS,
    VerificationContext,
    parse_verification_plan,
    validate_coverage_target,
)

PROFILE = "native-python-v1"
NODE_PROFILE = "agent-bridge-node@1"
NODE_V2_PROFILE = "agent-bridge-node@2"
NODE_PROFILES = (NODE_PROFILE, NODE_V2_PROFILE)
MAX_JSON_BYTES = 64 * 1024
STATE = ".ai/init-state.json"
REVIEW = ".ai/policy-review.json"
COMPLETE = ".ai/init-complete.json"
PENDING = ".ai/.repository-id.pending"
IDENTITY = ".ai/repository-id"
DIRECTORIES = (".ai", ".ai/policy", ".ai/schemas", ".ai/templates")
RUNTIME_DIRECTORIES = frozenset({"tasks", "mutations"})
MANAGED_AI_FILES = frozenset(
    {".ai/" + name for name in RESOURCE_KINDS} | {STATE, REVIEW, COMPLETE, PENDING, IDENTITY}
)
STATE_KEYS = frozenset(
    {
        "schema_version",
        "kind",
        "repository_id",
        "profile",
        "preview_sha256",
        "bundle",
        "policy",
        "objects",
        "policy_review_sha256",
    }
)
COMPLETE_KEYS = frozenset(
    {
        "schema_version",
        "kind",
        "repository_id",
        "preview_sha256",
        "state_sha256",
        "policy_review_sha256",
        "resources_sha256",
    }
)
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_DEFAULT_WINDOWS_FILESYSTEM = WindowsFilesystem
_EXPECTED_AI_NAMES: dict[str, dict[str, str]] = {d: {} for d in DIRECTORIES}
for _sub in ("policy", "schemas", "templates", *RUNTIME_DIRECTORIES):
    _EXPECTED_AI_NAMES[".ai"][_sub.casefold()] = _sub
for _rel in MANAGED_AI_FILES:
    _EXPECTED_AI_NAMES[Path(_rel).parent.as_posix()][Path(_rel).name.casefold()] = Path(_rel).name


def _platform_name() -> str:
    return os.name


def _open_filesystem() -> WindowsFilesystem | PosixFilesystem:
    if WindowsFilesystem is not _DEFAULT_WINDOWS_FILESYSTEM or _platform_name() == "nt":
        return WindowsFilesystem()
    if _platform_name() == "posix":
        return PosixFilesystem()
    raise init_error("UNSUPPORTED")


def init_error(
    reason: str, detail: str | None = None, *, details: Mapping[str, Any] | None = None
) -> AiflowError:
    """Build a structured initialization AiflowError."""
    msg = f"Initialization rejected: {reason}"
    return AiflowError(
        f"{msg}: {detail}" if detail else msg, code="INITIALIZATION_" + reason, details=details
    )


_error = init_error


def _fail(reason: str, detail: str | None = None, /, **details: Any) -> NoReturn:
    raise init_error(reason, detail, details=details or None)


def canonical_json_bytes(value: object, *, max_bytes: int | None = MAX_JSON_BYTES) -> bytes:
    """Serialize ``value`` as canonical UTF-8 JSON, optionally enforcing a byte limit."""
    try:
        result = json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False
        ).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError) as error:
        raise _error("JSON_INVALID") from error
    if max_bytes is not None and len(result) > max_bytes:
        raise _error("JSON_TOO_LARGE")
    return result


_json = canonical_json_bytes


def sha256_hex(data: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


_sha = sha256_hex


def _digest(value: object) -> str:
    return _sha(_json(value))


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _error("JSON_DUPLICATE_KEY")
        result[key] = value
    return result


def read_initialization_json(path: Path) -> dict[str, Any]:
    """Read one bounded strict CLI input without accepting duplicate JSON keys."""
    try:
        value = json.loads(_read(path, MAX_JSON_BYTES).decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise _error("JSON_INVALID") from error
    if not isinstance(value, dict):
        raise _error("JSON_INVALID")
    _json(value)
    return value


def _plain(path: Path, *, directory: bool | None = None) -> os.stat_result:
    try:
        abs_path = path.absolute()
        for component in (*reversed(abs_path.parents), abs_path):
            info = component.lstat()
            if is_reparse_stat(info):
                _fail(
                    "PATH_LINK",
                    f"path '{component.name or '.'}' is a symlink or reparse point",
                    name=component.name or ".",
                    reason="symlink_or_reparse",
                )
            if component != abs_path and not stat.S_ISDIR(info.st_mode):
                _fail("PATH_TYPE")
        if directory is True and not stat.S_ISDIR(info.st_mode):
            _fail("PATH_TYPE")
        if directory is False and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            _fail("PATH_TYPE")
        return info
    except OSError as error:
        raise _error("PATH_UNAVAILABLE") from error


def validate_plain_path(path: Path, *, directory: bool | None = None) -> os.stat_result:
    """Validate that path and all ancestors are plain directories or single-link regular files."""
    info = _plain(path, directory=directory)
    if (
        directory is None
        and not stat.S_ISDIR(info.st_mode)
        and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
    ):
        _fail(
            "PATH_TYPE",
            f"path '{path.name or '.'}' is not an ordinary single-link file",
            name=path.name or ".",
            reason="unsafe_file_type",
        )
    return info


def _read(path: Path, limit: int) -> bytes:
    before = _plain(path, directory=False)
    try:
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
            opened = os.fstat(stream.fileno())
        after = _plain(path, directory=False)
    except OSError as error:
        raise _error("READ_FAILED") from error
    if len(data) > limit:
        raise _error("READ_TOO_LARGE")

    def facts(i: os.stat_result) -> tuple[int, int, int, int]:
        return i.st_dev, i.st_ino, i.st_size, i.st_mtime_ns

    if facts(before) != facts(opened) or facts(before) != facts(after):
        raise _error("READ_CHANGED")
    return data


def read_bounded_file(path: Path, limit: int) -> bytes:
    """Read a plain single-link regular file with a strict byte limit and race recheck."""
    return _read(path, limit)


def validate_supported_profile(profile: object) -> None:
    """Validate that ``profile`` is one of the supported initialization profiles."""
    if not isinstance(profile, str) or profile not in (PROFILE, *NODE_PROFILES):
        raise _error(
            "PROFILE_UNSUPPORTED",
            f"unsupported profile {profile!r}; expected one of: "
            f"{', '.join((PROFILE, *NODE_PROFILES))}",
            details={"supported_profiles": [PROFILE, *NODE_PROFILES]},
        )


_profile = validate_supported_profile


def scandir_entries(directory: Path, limit: int, *, with_detail: bool = False) -> list[Path]:
    """List directory entries up to ``limit``, failing closed on excess or OS errors."""
    result: list[Path] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if len(result) >= limit:
                    raise _error(
                        "INVENTORY_TOO_LARGE",
                        f"directory scan exceeded {limit} entries" if with_detail else None,
                        details={"limit": limit} if with_detail else None,
                    )
                result.append(Path(entry.path))
    except OSError as error:
        raise _error(
            "INVENTORY_UNAVAILABLE", "unable to list directory entries" if with_detail else None
        ) from error
    return result


_entries = scandir_entries


def _unsupported_target(profile: str, reason: str, message: str) -> AiflowError:
    return _error(
        "TARGET_PROFILE_UNSUPPORTED", message, details={"profile": profile, "reason": reason}
    )


def _project(root: Path, profile: str = PROFILE) -> None:
    if profile in NODE_PROFILES:
        try:
            project = read_initialization_json(root / "package.json")
            name, scripts = project.get("name"), project.get("scripts")
            if (
                not isinstance(name, str)
                or not name.strip()
                or not isinstance(scripts, dict)
                or any(
                    not isinstance(scripts.get(k), str) or not scripts[k].strip()
                    for k in ("check", "build", "test")
                )
            ):
                raise _unsupported_target(
                    profile, "node_package_json_invalid", "invalid package.json for Node profile"
                )
        except AiflowError as error:
            if error.code == "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED":
                raise
            raise _unsupported_target(
                profile, "node_package_json_missing", "missing readable package.json"
            ) from error
        return
    if any(entry.name.casefold() == "package.json" for entry in _entries(root, 10_000)):
        raise _unsupported_target(
            profile, "root_package_json_present", "root package.json present; use a Node profile"
        )
    try:
        name = (
            tomllib.loads(_read(root / "pyproject.toml", MAX_JSON_BYTES).decode("utf-8"))
            .get("project", {})
            .get("name")
        )
    except AiflowError as error:
        if error.code != "INITIALIZATION_PATH_UNAVAILABLE":
            raise
        raise _unsupported_target(
            profile, "pyproject_missing", "missing root pyproject.toml"
        ) from error
    except (ValueError, TypeError, AttributeError, UnicodeError) as error:
        raise _unsupported_target(
            profile, "pyproject_invalid", "invalid root pyproject.toml"
        ) from error
    if not isinstance(name, str) or not name.strip():
        raise _unsupported_target(
            profile, "project_name_missing", "missing [project].name in pyproject.toml"
        )


def _source_fact(path: Path, *, directory: bool = False) -> dict[str, Any]:
    info = _plain(path, directory=directory)
    result: dict[str, Any] = {
        "path": str(path.absolute()),
        "device": info.st_dev,
        "inode": info.st_ino,
    }
    if not directory:
        result.update(size=info.st_size, mtime_ns=info.st_mtime_ns)
    return result


def _bundle_directory(bundle_root: Path | None) -> Path:
    candidate = (
        files("aiflow").joinpath("_bundled_resources") if bundle_root is None else bundle_root
    )
    if not isinstance(candidate, Path):
        raise _error("BUNDLE_FILESYSTEM_REQUIRED")
    return candidate.absolute()


def _resolve_bundle_path(bundle_root: Path | None) -> Path:
    bundle = _bundle_directory(bundle_root)
    if bundle_root is None and not os.path.lexists(bundle):
        _fail(
            "PATH_UNAVAILABLE",
            "bundled resources missing; pass --bundle-root or install a built wheel",
            reason="bundled_resources_missing",
        )
    return bundle


def _validate_python_policy(root: Path, policy_directory: Path) -> PolicyBundle:
    policy = load_policy_bundle(root, policy_directory=policy_directory)
    if policy.policy_version.split(".", 1)[0] not in {"1", "2"}:
        _fail(
            "TARGET_PROFILE_UNSUPPORTED",
            f"native-python-v1 requires Policy v1/v2, got '{policy.policy_version}'",
            profile=PROFILE,
            policy_version=policy.policy_version,
            reason="policy_version_incompatible",
        )
    context = VerificationContext(root, "TASK-0001", "0" * 40, "0" * 40, "python", "init")
    for level in ("V0", "V1", "V2"):
        parse_verification_plan(policy, context, level=level, tool_available=lambda _: True)
    return policy


def _load_validated_policy(
    root: Path, selected: Path, schemas_dir: Path, profile: str
) -> PolicyBundle:
    with schema_directory_context(schemas_dir):
        if profile not in NODE_PROFILES:
            return _validate_python_policy(root, selected)
        policy = load_policy_bundle(root, policy_directory=selected)
        expected_ver = NODE_V2_POLICY_VERSION if profile == NODE_V2_PROFILE else NODE_POLICY_VERSION
        if not is_node_policy(policy) or policy.policy_version != expected_ver:
            _fail(
                "TARGET_PROFILE_UNSUPPORTED",
                f"profile '{profile}' requires Node Policy '{expected_ver}'",
                profile=profile,
                expected_policy_version=expected_ver,
                policy_version=policy.policy_version,
                reason="policy_version_incompatible",
            )
        return policy


def _materials(
    root: Path, bundle_root: Path | None, policy_directory: Path | None, profile: str = PROFILE
) -> tuple[dict[str, Any], dict[str, Any], dict[str, bytes], list[dict[str, Any]]]:
    if profile in NODE_PROFILES and policy_directory is None:
        _fail(
            "NODE_POLICY_REQUIRED",
            "Node profiles require explicit --policy-candidate-root",
            profile=profile,
            reason="node_policy_required",
        )
    bundle = _resolve_bundle_path(bundle_root)
    selected = bundle / "policy" if policy_directory is None else policy_directory.absolute()
    source_files = [
        bundle / "manifest.json",
        *(bundle / n for n in RESOURCE_KINDS),
        *(selected / n for n in POLICY_FILES),
    ]

    def source_facts() -> list[dict[str, Any]]:
        return [
            *(_source_fact(p, directory=True) for p in (bundle, selected)),
            *(_source_fact(p) for p in source_files),
        ]

    before = source_facts()
    try:
        manifest, resources = read_bundle(bundle)
        if {entry.name for entry in _entries(selected, 4)} != set(POLICY_FILES):
            raise _error("POLICY_FILES_INVALID")
        for name in POLICY_FILES:
            data = _read(selected / name, MAX_RESOURCE_BYTES).replace(b"\r\n", b"\n")
            if b"\r" in data:
                raise _error("POLICY_ENCODING_INVALID")
            yaml.load(data.decode("utf-8"), Loader=UniqueKeyLoader)
            resources["policy/" + name] = data
        if sum(len(d) for d in resources.values()) > MAX_BUNDLE_BYTES:
            raise _error("BUNDLE_TOO_LARGE")
        policy = _load_validated_policy(root, selected, bundle / "schemas", profile)
        for name in POLICY_FILES:
            if (
                _read(selected / name, MAX_RESOURCE_BYTES).replace(b"\r\n", b"\n")
                != resources["policy/" + name]
            ):
                raise _error("SOURCE_CHANGED")
    except (ValueError, OSError, UnicodeError, yaml.YAMLError, RecursionError) as error:
        raise _error(
            "BUNDLE_OR_POLICY_INVALID",
            "bundle or Policy failed validation",
            details={"reason": "bundle_or_policy_invalid"},
        ) from error
    if source_facts() != before:
        raise _error("SOURCE_CHANGED")
    bundle_proj = {
        "cli_version": CLI_VERSION,
        "bundle_version": manifest["bundle_version"],
        "manifest_sha256": _digest(manifest),
    }
    policy_proj = {
        "policy_version": policy.policy_version,
        "semantic_sha256": policy.sha256,
        "files": [
            {
                "path": "policy/" + n,
                "size": len(resources["policy/" + n]),
                "sha256": _sha(resources["policy/" + n]),
            }
            for n in sorted(POLICY_FILES)
        ],
    }
    return bundle_proj, policy_proj, resources, before


def load_initialization_materials(
    root: Path,
    *,
    bundle_root: Path | None = None,
    policy_directory: Path | None = None,
    profile: str = PROFILE,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, bytes]]:
    """Validate target project structure and load verified bundle and Policy bytes."""
    _profile(profile)
    _project(root, profile)
    bundle, policy, resources, _ = _materials(root, bundle_root, policy_directory, profile)
    return bundle, policy, resources


def _objects(resources: Mapping[str, bytes], repository_id: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = [{"path": path, "type": "directory"} for path in DIRECTORIES]
    result.extend(
        {"path": ".ai/" + p, "type": "file", "size": len(d), "sha256": _sha(d)}
        for p, d in resources.items()
    )
    result.extend(
        {"path": p, "type": "file", "derivation": d}
        for p, d in ((STATE, "state-v1"), (REVIEW, "policy-review-v1"), (COMPLETE, "complete-v1"))
    )
    ident = (repository_id + "\n").encode()
    result.extend(
        {"path": p, "type": "file", "size": len(ident), "sha256": _sha(ident), "phase": ph}
        for p, ph in ((PENDING, "pending"), (IDENTITY, "complete"))
    )
    return sorted(result, key=lambda item: item["path"])


def preview_initialization(
    target: Path,
    *,
    bundle_root: Path | None = None,
    policy_directory: Path | None = None,
    profile: str = PROFILE,
) -> dict[str, Any]:
    """Return a local, zero-write proposal; the caller saves/reviews it outside target."""
    _profile(profile)
    observed = git.observe_initialization_target(Path(target))
    if profile == PROFILE and observed["python_source_count"] < 1:
        raise _unsupported_target(
            profile, "no_python_sources", "requires at least one .py source file"
        )
    root = Path(observed["root"])
    if any(entry.name.casefold() == ".ai" for entry in _entries(root, 10_000)):
        raise _error(
            "EXISTING_AI",
            "target already has .ai/; run 'aiflow init inspect' or 'aiflow init uninstall' first",
            details={"path": ".ai", "reason": "existing_ai"},
        )
    _project(root, profile)
    bundle, policy, resources, sources = _materials(root, bundle_root, policy_directory, profile)
    identifier = str(uuid4())
    preview = {
        "schema_version": "1.0",
        "kind": "aiflow-init-preview",
        "repository_id": identifier,
        "profile": profile,
        "target": {**observed, "resource_sources": sources},
        "bundle": bundle,
        "policy": policy,
        "objects": _objects(resources, identifier),
    }
    return {**preview, "preview_sha256": _digest(preview)}


def _mapping(value: object, keys: set[str] | frozenset[str]) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != keys:
        raise _error("INPUT_FIELDS_INVALID")
    result = dict(value)
    _json(result)
    return result


def validate_uuid4(
    value: object,
    *,
    reason: str = "IDENTITY_INVALID",
    detail: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> str:
    """Validate and return a canonical UUIDv4 string."""
    try:
        parsed = UUID(str(value))
    except (ValueError, TypeError, AttributeError) as error:
        raise _error(reason, detail, details=details) from error
    if parsed.version != 4 or str(parsed) != value:
        raise _error(reason, detail, details=details)
    return str(parsed)


_identifier = validate_uuid4


def validate_reviewer_label(reviewer: object, *, detail: str | None = None) -> str:
    """Validate a policy-review reviewer label."""
    if (
        not isinstance(reviewer, str)
        or not reviewer.strip()
        or len(reviewer.encode("utf-8")) > 128
        or any(ord(ch) < 32 for ch in reviewer)
        or any(ch in reviewer for ch in "\\:")
    ):
        raise _error(
            "POLICY_REVIEW_INVALID",
            detail,
            details={"reason": "invalid_reviewer"} if detail else None,
        )
    return reviewer


def build_policy_review(preview: Mapping[str, Any], reviewer: str) -> dict[str, Any]:
    """Build a canonical APPROVE policy-review document for ``preview``."""
    return {
        "schema_version": "1.0",
        "kind": "aiflow-policy-review",
        "preview_sha256": preview["preview_sha256"],
        "repository_id": preview["repository_id"],
        "profile": preview["profile"],
        "policy_version": preview["policy"]["policy_version"],
        "policies": [
            {"path": e["path"], "sha256": e["sha256"]} for e in preview["policy"]["files"]
        ],
        "reviewer": reviewer,
        "outcome": "APPROVE",
    }


def _review(preview: Mapping[str, Any], value: object) -> dict[str, Any]:
    decision = _mapping(
        value,
        {
            "schema_version",
            "kind",
            "preview_sha256",
            "repository_id",
            "profile",
            "policy_version",
            "policies",
            "reviewer",
            "outcome",
        },
    )
    validate_reviewer_label(decision["reviewer"])
    if decision != build_policy_review(preview, str(decision["reviewer"])):
        raise _error("POLICY_REVIEW_MISMATCH")
    return decision


def build_complete_bytes(
    repository_id: str,
    preview_sha256: str,
    state_sha256: str,
    review_sha256: str,
    resource_hashes: Mapping[str, str],
) -> bytes:
    """Build canonical ``.ai/init-complete.json`` bytes."""
    return _json(
        {
            "schema_version": "1.0",
            "kind": "aiflow-init-complete",
            "repository_id": repository_id,
            "preview_sha256": preview_sha256,
            "state_sha256": state_sha256,
            "policy_review_sha256": review_sha256,
            "resources_sha256": _digest(dict(resource_hashes)),
        }
    )


def _payloads(
    preview: Mapping[str, Any], decision: Mapping[str, Any], resources: Mapping[str, bytes]
) -> dict[str, bytes]:
    state = {
        "schema_version": "1.0",
        "kind": "aiflow-init-state",
        **{
            k: preview[k]
            for k in ("repository_id", "profile", "preview_sha256", "bundle", "policy", "objects")
        },
        "policy_review_sha256": _digest(decision),
    }
    payloads = {".ai/" + path: data for path, data in resources.items()}
    payloads[STATE] = _json(state)
    payloads[REVIEW] = _json(decision)
    payloads[COMPLETE] = build_complete_bytes(
        str(preview["repository_id"]),
        str(preview["preview_sha256"]),
        _sha(payloads[STATE]),
        _sha(payloads[REVIEW]),
        {path: _sha(data) for path, data in resources.items()},
    )
    payloads[PENDING] = payloads[IDENTITY] = (preview["repository_id"] + "\n").encode()
    return payloads


def build_initialization_payloads(
    *,
    repository_id: str,
    profile: str,
    bundle: Mapping[str, Any],
    policy: Mapping[str, Any],
    resources: Mapping[str, bytes],
    reviewer: str,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Build canonical state, review, complete, and resource bytes for an existing identity."""
    _profile(profile)
    identifier = _identifier(repository_id)
    objects = _objects(resources, identifier)
    bundle_copy, policy_copy = dict(bundle), dict(policy)
    proposal_sha256 = _digest(
        {
            "schema_version": "1.0",
            "kind": "aiflow-init-upgrade-proposal",
            "repository_id": identifier,
            "profile": profile,
            "bundle": bundle_copy,
            "policy": policy_copy,
            "objects": objects,
        }
    )
    proposal_view: dict[str, Any] = {
        "repository_id": identifier,
        "profile": profile,
        "preview_sha256": proposal_sha256,
        "bundle": bundle_copy,
        "policy": policy_copy,
        "objects": objects,
    }
    decision = _review(proposal_view, build_policy_review(proposal_view, reviewer))
    return proposal_view, _payloads(proposal_view, decision, resources)


def _check_dir_case(dir_rel: str, entries: Sequence[Path]) -> None:
    expected_names = _EXPECTED_AI_NAMES.get(dir_rel, {})
    seen_casefold: dict[str, str] = {}
    for entry in entries:
        folded = entry.name.casefold()
        if folded in seen_casefold:
            raise _error(
                "INSTALLATION_CASE_CONFLICT",
                f"case-conflicting entries inside '{dir_rel}'",
                details={
                    "directory": dir_rel,
                    "found": sorted([seen_casefold[folded], entry.name]),
                },
            )
        seen_casefold[folded] = entry.name
        if folded in expected_names and entry.name != expected_names[folded]:
            raise _error(
                "INSTALLATION_CASE_CONFLICT",
                f"case-conflicting entry '{entry.name}' for '{expected_names[folded]}'",
                details={"expected": expected_names[folded], "found": [entry.name]},
            )


def scan_ai_tree(
    root: Path,
    *,
    allow_history: bool = False,
    enforce_case: bool = False,
    include_runtime_dirs: bool = False,
    max_entries: int = 64,
    max_dir_entries: int = 64,
    plain_validator: Callable[..., os.stat_result] = validate_plain_path,
) -> dict[str, Path]:
    """Walk ``root/.ai`` checking plain paths and optionally case integrity and scan limits."""
    ai = root / ".ai"
    plain_validator(ai, directory=True)
    found: dict[str, Path] = {".ai": ai}
    pending: list[tuple[str, Path]] = [(".ai", ai)]
    total = 0
    while pending:
        dir_rel, directory = pending.pop()
        entries = _entries(directory, max_dir_entries, with_detail=enforce_case)
        if enforce_case:
            _check_dir_case(dir_rel, entries)
        elif len(found) + len(entries) > max_entries:
            raise _error("INVENTORY_TOO_LARGE")
        for path in sorted(entries, key=lambda p: p.name):
            total += 1
            if total > max_entries:
                raise _error("INVENTORY_TOO_LARGE", f".ai/ scan exceeded {max_entries} entries")
            relative = path.relative_to(root).as_posix()
            info = plain_validator(path)
            if stat.S_ISDIR(info.st_mode):
                if enforce_case and relative in MANAGED_AI_FILES:
                    raise _error(
                        "PATH_TYPE",
                        f"managed file '{relative}' is a directory",
                        details={"path": relative},
                    )
                if allow_history and directory == ai and path.name in RUNTIME_DIRECTORIES:
                    if include_runtime_dirs or enforce_case:
                        found[relative] = path
                    continue
                if not enforce_case or relative in DIRECTORIES:
                    pending.append((relative, path))
            else:
                if enforce_case and relative in DIRECTORIES:
                    raise _error(
                        "PATH_TYPE",
                        f"managed dir '{relative}' is not a directory",
                        details={"path": relative},
                    )
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise _error("INVENTORY_TYPE")
            found[relative] = path
    return found


def _existing(
    root: Path, payloads: Mapping[str, bytes], *, allow_partial: bool, allow_history: bool = False
) -> tuple[dict[str, Path], bool]:
    found = scan_ai_tree(root, allow_history=allow_history)
    if set(found) - (set(payloads) | set(DIRECTORIES)):
        raise _error("UNKNOWN_INSTALLATION_OBJECT")
    if STATE not in found or (PENDING in found and IDENTITY in found):
        raise _error("INSTALLATION_STATE_INVALID")
    for path, actual in found.items():
        if path in DIRECTORIES:
            _plain(actual, directory=True)
        elif _read(actual, len(payloads[path])) != payloads[path]:
            raise _error("INSTALLATION_BYTES_CHANGED")
    required = set(payloads) - {PENDING}
    completed = required.issubset(found)
    if (
        (IDENTITY in found and not completed)
        or (COMPLETE in found and not (required - {IDENTITY}).issubset(found))
        or (COMPLETE in found and PENDING not in found and IDENTITY not in found)
        or (not completed and not allow_partial)
    ):
        raise _error("INSTALLATION_INCOMPLETE")
    return found, completed


def _same_target(
    root: Path, original: Mapping[str, Any], sources: list[dict[str, Any]], profile: str = PROFILE
) -> None:
    current = {
        **git.observe_initialization_target(root, exclude_initialization=True),
        "resource_sources": sources,
    }
    if profile == PROFILE and current["python_source_count"] < 1:
        raise _error("TARGET_PROFILE_UNSUPPORTED")
    if _json(current) != _json(original):
        raise _error(
            "PREVIEW_STALE",
            "target changed since preview; regenerate preview",
            details={"reason": "preview_stale"},
        )


def apply_initialization(
    target: Path,
    preview: Mapping[str, Any],
    policy_review: Mapping[str, Any],
    *,
    bundle_root: Path | None = None,
    policy_directory: Path | None = None,
) -> dict[str, Any]:
    """Create only planned objects, or resume/replay that exact verified proposal."""
    proposal = _mapping(
        preview,
        {
            "schema_version",
            "kind",
            "repository_id",
            "profile",
            "target",
            "bundle",
            "policy",
            "objects",
            "preview_sha256",
        },
    )
    _profile(proposal["profile"])
    if proposal["schema_version"] != "1.0" or proposal["kind"] != "aiflow-init-preview":
        raise _error("PREVIEW_INVALID")
    identifier = _identifier(proposal["repository_id"])
    if proposal["preview_sha256"] != _digest(
        {k: v for k, v in proposal.items() if k != "preview_sha256"}
    ):
        raise _error("PREVIEW_DIGEST_INVALID")
    root = git.resolve_initialization_root(Path(target))
    profile = str(proposal["profile"])
    _project(root, profile)
    bundle, policy, resources, sources = _materials(root, bundle_root, policy_directory, profile)
    if _json(proposal["bundle"]) != _json(bundle) or _json(proposal["policy"]) != _json(policy):
        raise _error("PREVIEW_MATERIAL_CHANGED")
    if _json(proposal["objects"]) != _json(_objects(resources, identifier)):
        raise _error("PREVIEW_OBJECTS_INVALID")
    _same_target(root, proposal["target"], sources, profile)
    decision = _review(proposal, policy_review)
    payloads = _payloads(proposal, decision, resources)
    aliases = [path for path in _entries(root, 10_000) if path.name.casefold() == ".ai"]
    if aliases and (len(aliases) != 1 or aliases[0].name != ".ai"):
        raise _error("INSTALLATION_CASE_CONFLICT")
    found, completed = _existing(root, payloads, allow_partial=True) if aliases else ({}, False)
    if completed:
        return {
            "schema_version": "1.0",
            "repository_id": identifier,
            "profile": profile,
            "phase": "already_complete",
        }
    fs, handles, held = _open_filesystem(), [], {}
    phase = "resumed" if found else "installed"
    try:
        for path in (*reversed(root.parents), root):
            handle = (
                fs.open_directory(path, share_write=True)
                if path == root
                else fs._pin_ancestor(path)
            )
            handles.append(handle)
            info, actual = _plain(path, directory=True), fs.identity(handle)
            if (actual["volume"], actual["file_id"]) != (info.st_dev, info.st_ino):
                raise _error("DIRECTORY_IDENTITY_CHANGED")
            if path == root:
                held[""] = handle
        if fs.volume(held[""])["filesystem"] != (
            "POSIX" if isinstance(fs, PosixFilesystem) else "NTFS"
        ):
            raise _error("FILESYSTEM_UNSUPPORTED")
        _same_target(root, proposal["target"], sources, profile)
        for relative in DIRECTORIES:
            path = root / relative
            parent = Path(relative).parent.as_posix()
            handle = (
                fs.open_directory(path, share_write=relative == ".ai")
                if relative in found
                else fs.create_directory(
                    held["" if parent == "." else parent], path.name, share_write=relative == ".ai"
                )
            )
            handles.append(handle)
            held[relative] = handle
        order = [STATE, PENDING, *sorted(".ai/" + name for name in resources), REVIEW, COMPLETE]
        for relative in order:
            path = root / relative
            if relative in found:
                handle = fs.open_file(path, allow_rename=relative == PENDING)
            else:
                handle = fs.create_file(
                    held[path.relative_to(root).parent.as_posix()],
                    path.name,
                    allow_rename=relative == PENDING,
                )
                handles.append(handle)
                held[relative] = handle
                fs.write(handle, payloads[relative])
                fs.flush(handle)
            if relative not in held:
                handles.append(handle)
                held[relative] = handle
            actual = fs.identity(handle)
            if actual["attributes"] & (0x400 | 0x10) or actual["links"] != 1:
                raise _error("INSTALLATION_TYPE_CHANGED")
            if fs.read(handle, len(payloads[relative])) != payloads[relative]:
                raise _error("INSTALLATION_BYTES_CHANGED")
        final_bundle, final_policy, final_resources, final_sources = _materials(
            root, bundle_root, policy_directory, profile
        )
        if (
            final_bundle != proposal["bundle"]
            or final_policy != proposal["policy"]
            or final_resources != resources
        ):
            raise _error("PREVIEW_MATERIAL_CHANGED")
        _same_target(root, proposal["target"], final_sources, profile)
        if set(scan_ai_tree(root)) != set(DIRECTORIES) | (set(payloads) - {IDENTITY}):
            raise _error("INSTALLATION_OBJECTS_CHANGED")
        original_id = fs.identity(held[PENDING])
        fs.rename_no_replace(held[PENDING], root / IDENTITY)
        if (
            fs.identity(held[PENDING]) != original_id
            or fs.read(held[PENDING], 64) != payloads[IDENTITY]
            or set(scan_ai_tree(root)) != set(DIRECTORIES) | (set(payloads) - {PENDING})
        ):
            raise _error("IDENTITY_PUBLICATION_CHANGED")
        for relative in order:
            if fs.read(held[relative], len(payloads[relative])) != payloads[relative]:
                raise _error("INSTALLATION_BYTES_CHANGED")
    finally:
        failures: list[Exception] = []
        for handle in reversed(handles):
            try:
                fs.close(handle)
            except Exception as error:
                failures.append(error)
        if failures:
            raise _error("CLOSE_UNCONFIRMED") from failures[0]
    return {
        "schema_version": "1.0",
        "repository_id": identifier,
        "profile": profile,
        "phase": phase,
    }


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and _HEX.fullmatch(value) is not None


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def parse_state_document(
    state: Mapping[str, Any], *, require_current_versions: bool = True
) -> tuple[str, dict[str, dict[str, Any]], set[str]]:
    """Validate an init-state.json mapping and return (repository_id, resource_rows, seen_paths)."""
    if set(state) != STATE_KEYS:
        raise _error("INSTALLATION_STATE_INVALID")
    _profile(state["profile"])
    identifier = _identifier(state["repository_id"])
    if (
        state["schema_version"] != "1.0"
        or state["kind"] != "aiflow-init-state"
        or not _is_hex64(state["preview_sha256"])
        or not _is_hex64(state["policy_review_sha256"])
    ):
        raise _error("INSTALLATION_STATE_INVALID")
    bundle = _mapping(state["bundle"], {"cli_version", "bundle_version", "manifest_sha256"})
    if (
        not _nonempty_str(bundle["cli_version"])
        or not _nonempty_str(bundle["bundle_version"])
        or not _is_hex64(bundle["manifest_sha256"])
    ):
        raise _error("INSTALLATION_STATE_INVALID")
    if require_current_versions and (
        bundle["cli_version"] != CLI_VERSION or bundle["bundle_version"] != BUNDLE_VERSION
    ):
        raise _error("INSTALLATION_VERSION_UNSUPPORTED")
    policy = _mapping(state["policy"], {"policy_version", "semantic_sha256", "files"})
    version = policy["policy_version"]
    if (
        not _nonempty_str(version)
        or not _is_hex64(policy["semantic_sha256"])
        or not isinstance(policy["files"], list)
    ):
        raise _error("INSTALLATION_STATE_INVALID")
    if require_current_versions and (
        version
        != (NODE_V2_POLICY_VERSION if state["profile"] == NODE_V2_PROFILE else NODE_POLICY_VERSION)
        if state["profile"] in NODE_PROFILES
        else not re.fullmatch(r"[12]\.[0-9]+\.[0-9]+", str(version))
    ):
        raise _error("INSTALLATION_STATE_INVALID")

    rows = state["objects"]
    if not isinstance(rows, list):
        raise _error("INSTALLATION_STATE_INVALID")
    resources: dict[str, dict[str, Any]] = {}
    seen_paths: set[str] = set()
    allowed_paths = MANAGED_AI_FILES | set(DIRECTORIES)
    for row in rows:
        if not isinstance(row, Mapping):
            raise _error("INSTALLATION_STATE_INVALID")
        rel, obj_type = row.get("path"), row.get("type")
        if not isinstance(rel, str) or rel not in allowed_paths or rel in seen_paths:
            raise _error("INSTALLATION_STATE_INVALID")
        seen_paths.add(rel)
        key = rel.removeprefix(".ai/")
        if rel in DIRECTORIES:
            if obj_type != "directory":
                raise _error("INSTALLATION_STATE_INVALID")
        elif key in RESOURCE_KINDS:
            size, sha = row.get("size"), row.get("sha256")
            if (
                set(row) != {"path", "type", "size", "sha256"}
                or obj_type != "file"
                or type(size) is not int
                or not 0 <= size <= MAX_RESOURCE_BYTES
                or not _is_hex64(sha)
            ):
                raise _error("INSTALLATION_STATE_INVALID")
            resources[key] = dict(row)
        elif obj_type != "file":
            raise _error("INSTALLATION_STATE_INVALID")

    if require_current_versions:
        expected = _objects({name: b"" for name in RESOURCE_KINDS}, identifier)
        if len(rows) != len(expected):
            raise _error("INSTALLATION_STATE_INVALID")
        for actual, planned in zip(rows, expected, strict=True):
            key = planned["path"].removeprefix(".ai/")
            if key in RESOURCE_KINDS:
                planned = {
                    **planned,
                    "size": resources[key]["size"],
                    "sha256": resources[key]["sha256"],
                }
            if _json(actual) != _json(planned):
                raise _error("INSTALLATION_STATE_INVALID")
    elif not (set(DIRECTORIES) | {STATE, REVIEW, COMPLETE, IDENTITY}).issubset(seen_paths) or not {
        f"policy/{name}" for name in POLICY_FILES
    }.issubset(resources):
        raise _error("INSTALLATION_STATE_INVALID")
    if _json(policy["files"]) != _json(
        [
            {
                "path": "policy/" + n,
                "size": resources["policy/" + n]["size"],
                "sha256": resources["policy/" + n]["sha256"],
            }
            for n in sorted(POLICY_FILES)
        ]
    ):
        raise _error("INSTALLATION_STATE_INVALID")
    if sum(row["size"] for row in resources.values()) > MAX_BUNDLE_BYTES:
        raise _error("BUNDLE_TOO_LARGE")
    return identifier, resources, seen_paths


def _state_manifest(root: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    state = read_initialization_json(root / STATE)
    _, resources, _ = parse_state_document(state, require_current_versions=True)
    return state, resources


def _installed(root: Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    state, planned = _state_manifest(root)
    resources = {name: _read(root / ".ai" / name, planned[name]["size"]) for name in RESOURCE_KINDS}
    if _json(state["objects"]) != _json(_objects(resources, state["repository_id"])):
        raise _error("INSTALLATION_BYTES_CHANGED")
    with schema_directory_context(root / ".ai/schemas"):
        policy = load_policy_bundle(root, policy_directory=root / ".ai/policy")
    if (
        policy.policy_version != state["policy"]["policy_version"]
        or policy.sha256 != state["policy"]["semantic_sha256"]
        or (state["profile"] in NODE_PROFILES) != is_node_policy(policy)
    ):
        raise _error("POLICY_REVIEW_MISMATCH")
    decision = _review(state, read_initialization_json(root / REVIEW))
    if state["policy_review_sha256"] != _digest(decision):
        raise _error("POLICY_REVIEW_MISMATCH")
    payloads = _payloads(state, decision, resources)
    if payloads[STATE] != _read(root / STATE, MAX_JSON_BYTES):
        raise _error("INSTALLATION_STATE_INVALID")
    return state, payloads


def _inspection_issues(root: Path) -> tuple[list[dict[str, str]], str]:
    state, resources = _state_manifest(root)
    found = scan_ai_tree(root, allow_history=True)
    expected = {row["path"] for row in state["objects"]}
    issues = [{"path": path, "code": "unknown"} for path in sorted(set(found) - expected)]
    if _read(root / STATE, MAX_JSON_BYTES) != _json(state):
        issues.append({"path": STATE, "code": "modified"})
    for path in sorted((expected - {PENDING}) - set(found)):
        issues.append({"path": path, "code": "missing"})
    actual_resources: dict[str, bytes] = {}
    for name, row in resources.items():
        path = ".ai/" + name
        if path in found:
            if _plain(found[path], directory=False).st_size != row["size"]:
                issues.append({"path": path, "code": "modified"})
                continue
            data = _read(found[path], row["size"])
            actual_resources[name] = data
            if len(data) != row["size"] or _sha(data) != row["sha256"]:
                issues.append({"path": path, "code": "modified"})
    if REVIEW in found:
        decision = _review(state, read_initialization_json(found[REVIEW]))
        if _digest(decision) != state["policy_review_sha256"] or _read(
            found[REVIEW], MAX_JSON_BYTES
        ) != _json(decision):
            issues.append({"path": REVIEW, "code": "modified"})
        if COMPLETE in found and len(actual_resources) == len(RESOURCE_KINDS):
            if (
                _read(found[COMPLETE], MAX_JSON_BYTES)
                != _payloads(state, decision, actual_resources)[COMPLETE]
            ):
                issues.append({"path": COMPLETE, "code": "modified"})
    expected_id = (state["repository_id"] + "\n").encode()
    for path in (IDENTITY, PENDING):
        if path in found and _read(found[path], 64) != expected_id:
            issues.append({"path": path, "code": "modified"})
    if PENDING in found and IDENTITY in found:
        issues.append({"path": IDENTITY, "code": "duplicate_identity"})
    if (IDENTITY in found or COMPLETE in found) and any(
        issue["code"] == "missing" and issue["path"] != IDENTITY for issue in issues
    ):
        issues.append({"path": COMPLETE, "code": "invalid_phase"})
    return issues, state["repository_id"]


def require_initialization_ready(repository_root: Path) -> None:
    """Guard managed installations; leave existing unmarked repositories unchanged."""
    ai = Path(repository_root) / ".ai"
    if not ai.is_dir() and not ai.is_symlink():
        return
    names = {path.name.casefold() for path in _entries(ai, 64)}
    if not (names & {Path(p).name.casefold() for p in (STATE, REVIEW, COMPLETE, PENDING)}):
        return
    _, payloads = _installed(Path(repository_root))
    _existing(Path(repository_root), payloads, allow_partial=False, allow_history=True)


def inspect_initialization(target: Path) -> dict[str, Any]:
    """Describe installation integrity without recovery or history writes."""
    root = git.resolve_initialization_root(Path(target))
    result: dict[str, Any] = {
        "schema_version": "1.0",
        "kind": "aiflow-init-inspection",
        "has_history": (root / ".ai/tasks").exists(),
    }
    if not any(path.name.casefold() == ".ai" for path in _entries(root, 10_000)):
        return {**result, "status": "absent", "issues": []}
    try:
        state, payloads = _installed(root)
        _existing(root, payloads, allow_partial=False, allow_history=True)
        require_initialization_ready(root)
        return {
            **result,
            "status": "complete",
            "issues": [],
            "repository_id": state["repository_id"],
            "profile": state["profile"],
        }
    except AiflowError as error:
        identifier: str | None = None
        try:
            issues, identifier = _inspection_issues(root)
        except AiflowError:
            issues = [{"path": ".ai", "code": error.code}]
        incomplete = bool(issues) and all(issue["code"] == "missing" for issue in issues)
        status = (
            "unsupported"
            if error.code
            in {
                "INITIALIZATION_PROFILE_UNSUPPORTED",
                "INITIALIZATION_INSTALLATION_VERSION_UNSUPPORTED",
            }
            else ("incomplete" if incomplete else "conflict")
        )
        return {
            **result,
            "status": status,
            "issues": issues,
            **({"repository_id": identifier} if identifier is not None else {}),
        }


def plan_initialization_migration(
    target: Path,
    *,
    bundle_root: Path | None = None,
    policy_directory: Path | None = None,
    profile: str = PROFILE,
) -> dict[str, Any]:
    """Compare files only; this plan never rewrites resources or historical facts."""
    _profile(profile)
    root = git.resolve_initialization_root(Path(target))
    inspected = inspect_initialization(root)
    bundle, policy, resources, _ = _materials(root, bundle_root, policy_directory, profile)
    comparison: list[dict[str, Any]] = []
    for name, data in sorted(resources.items()):
        path = root / ".ai" / name
        try:
            status = "unchanged" if _read(path, MAX_RESOURCE_BYTES) == data else "modified"
        except AiflowError:
            status = "unknown" if os.path.lexists(path) else "missing"
        comparison.append({"path": ".ai/" + name, "status": status, "proposed_sha256": _sha(data)})
    return {
        **inspected,
        "kind": "aiflow-init-migration-plan",
        "read_only": True,
        "proposed_bundle": bundle,
        "proposed_policy": policy,
        "files": comparison
        + [
            {"path": i["path"], "status": "unknown"}
            for i in inspected["issues"]
            if i["code"] == "unknown"
        ],
    }


def _render_verification_policy(
    raw_bytes: bytes, *, cov_target: str, sources: Sequence[str]
) -> bytes:
    document = yaml.load(raw_bytes.decode("utf-8"), Loader=UniqueKeyLoader)
    if not isinstance(document, dict) or not isinstance(document.get("levels"), list):
        raise _error("BUNDLE_OR_POLICY_INVALID")
    diff_cmd = [
        "{python}",
        "-m",
        "aiflow.coverage_check",
        "--run-dir",
        "{run_dir}",
        "--base",
        "{base_commit}",
        *(pair for src in sources for pair in ("--source", src)),
    ]
    for level in document["levels"]:
        if not isinstance(level, dict) or not isinstance(level.get("checks"), list):
            raise _error("BUNDLE_OR_POLICY_INVALID")
        for check in level["checks"]:
            if not isinstance(check, dict):
                raise _error("BUNDLE_OR_POLICY_INVALID")
            check_id = check.get("id")
            if check_id in PYTEST_CHECK_IDS:
                cmd = check.get("command")
                if not isinstance(cmd, list) or "--cov=aiflow" not in cmd:
                    raise _error("BUNDLE_OR_POLICY_INVALID")
                check["command"] = [
                    f"--cov={cov_target}" if x == "--cov=aiflow" else x for x in cmd
                ]
            elif check_id == "diff_coverage":
                check["command"] = list(diff_cmd)
    return (
        yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
        .replace("\r\n", "\n")
        .encode("utf-8")
    )


def render_python_policy(
    output_dir: Path, *, cov_target: str, sources: Sequence[str], bundle_root: Path | None = None
) -> dict[str, Any]:
    """Render validated non-overwriting candidate Policy files for an external Python repo."""
    try:
        validated_cov = validate_coverage_target(cov_target)
    except ValueError as error:
        raise _error("PYTHON_COV_TARGET_INVALID") from error
    if isinstance(sources, (str, bytes)) or not sources:
        raise _error("PYTHON_SOURCE_INVALID")
    unique_sources: list[str] = []
    for source in sources:
        try:
            validated_source = validate_source_domain(source)
        except ValueError as error:
            raise _error("PYTHON_SOURCE_INVALID") from error
        if validated_source not in unique_sources:
            unique_sources.append(validated_source)

    output_path = Path(output_dir)
    if ".." in output_path.parts:
        raise _error("OUTPUT_PATH_INVALID")
    output_abs = output_path.absolute()
    if os.path.lexists(output_abs):
        raise _error("OUTPUT_EXISTS")
    _plain(output_abs.parent, directory=True)
    bundle = _resolve_bundle_path(bundle_root)
    _plain(bundle, directory=True)
    _plain(bundle / "manifest.json", directory=False)
    for relative in RESOURCE_KINDS:
        _plain(bundle / relative, directory=False)
    try:
        _, resources = read_bundle(bundle)
    except (ValueError, OSError, UnicodeError, yaml.YAMLError, RecursionError) as error:
        raise _error(
            "BUNDLE_OR_POLICY_INVALID",
            "resource bundle invalid",
            details={"reason": "bundle_invalid"},
        ) from error

    rendered_verif = _render_verification_policy(
        resources["policy/verification-levels.yaml"],
        cov_target=validated_cov,
        sources=unique_sources,
    )
    rendered_policies = {
        fn: rendered_verif if fn == "verification-levels.yaml" else resources["policy/" + fn]
        for fn in POLICY_FILES
    }
    with tempfile.TemporaryDirectory() as staging_dir:
        staging_root = Path(staging_dir)
        staging_policy = staging_root / "policy"
        staging_policy.mkdir()
        for fn, data in rendered_policies.items():
            (staging_policy / fn).write_bytes(data)
        with schema_directory_context(bundle / "schemas"):
            policy = _validate_python_policy(staging_root, staging_policy)

    _plain(output_abs.parent, directory=True)
    try:
        os.mkdir(output_abs)
    except FileExistsError as error:
        raise _error("OUTPUT_EXISTS") from error
    except OSError as error:
        raise _error("WRITE_FAILED") from error
    try:
        for fn in sorted(POLICY_FILES):
            with open(output_abs / fn, "xb") as stream:
                stream.write(rendered_policies[fn])
    except OSError as error:
        raise _error("WRITE_FAILED") from error

    return {
        "schema_version": "1.0",
        "kind": "aiflow-rendered-python-policy",
        "policy_version": policy.policy_version,
        "semantic_sha256": policy.sha256,
        "cov_target": validated_cov,
        "sources": unique_sources,
        "files": [
            {"path": fn, "size": len(rendered_policies[fn]), "sha256": _sha(rendered_policies[fn])}
            for fn in sorted(POLICY_FILES)
        ],
    }
