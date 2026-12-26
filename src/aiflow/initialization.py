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
from aiflow import policy as _pol
from aiflow import resource_bundle as _rb
from aiflow import verification as _vf
from aiflow.contracts import schema_directory_context
from aiflow.coverage_check import validate_source_domain
from aiflow.errors import AiflowError
from aiflow.initialization_git import is_reparse_stat
from aiflow.initialization_posix import PosixFilesystem
from aiflow.initialization_windows import WindowsFilesystem
from aiflow.verification import parse_verification_plan

MAX_RESOURCE_BYTES = _rb.MAX_RESOURCE_BYTES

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
    {".ai/" + n for n in _rb.RESOURCE_KINDS} | {STATE, REVIEW, COMPLETE, PENDING, IDENTITY}
)
STATE_KEYS = frozenset(
    "schema_version kind repository_id profile preview_sha256 bundle policy objects "
    "policy_review_sha256".split()
)
COMPLETE_KEYS = frozenset(
    "schema_version kind repository_id preview_sha256 state_sha256 policy_review_sha256 "
    "resources_sha256".split()
)
_REVIEW_KEYS = frozenset(
    "schema_version kind preview_sha256 repository_id profile "
    "policy_version policies reviewer outcome".split()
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


def _doc(kind: str, **kw: Any) -> dict[str, Any]:
    return {"schema_version": "1.0", "kind": kind, **kw}


def canonical_json_bytes(value: object, *, max_bytes: int | None = MAX_JSON_BYTES) -> bytes:
    """Serialize ``value`` as canonical UTF-8 JSON, optionally enforcing a byte limit."""
    try:
        raw = json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False
        ).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError) as err:
        raise _error("JSON_INVALID") from err
    if max_bytes is not None and len(raw) > max_bytes:
        raise _error("JSON_TOO_LARGE")
    return raw


def sha256_hex(data: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


_json, _sha = canonical_json_bytes, sha256_hex


def _digest(value: object) -> str:
    return _sha(_json(value))


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise _error("JSON_DUPLICATE_KEY")
        out[k] = v
    return out


def read_initialization_json(path: Path) -> dict[str, Any]:
    """Read one bounded strict CLI input without accepting duplicate JSON keys."""
    try:
        val = json.loads(_read(path, MAX_JSON_BYTES).decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, UnicodeError, RecursionError) as err:
        raise _error("JSON_INVALID") from err
    if not isinstance(val, dict):
        raise _error("JSON_INVALID")
    _json(val)
    return val


def validate_plain_path(path: Path, *, directory: bool | None = None) -> os.stat_result:
    """Validate that path and all ancestors are plain directories or single-link regular files."""
    try:
        ap = path.absolute()
        for comp in (*reversed(ap.parents), ap):
            info = comp.lstat()
            if is_reparse_stat(info):
                nm = comp.name or "."
                _fail(
                    "PATH_LINK",
                    f"path '{nm}' is a symlink or reparse point",
                    name=nm,
                    reason="symlink_or_reparse",
                )
            if comp != ap and not stat.S_ISDIR(info.st_mode):
                raise _error("PATH_TYPE")
        if directory is True and not stat.S_ISDIR(info.st_mode):
            raise _error("PATH_TYPE")
        if directory is False and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise _error("PATH_TYPE")
        if (
            directory is None
            and not stat.S_ISDIR(info.st_mode)
            and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
        ):
            nm = path.name or "."
            _fail(
                "PATH_TYPE",
                f"path '{nm}' is not an ordinary single-link file",
                name=nm,
                reason="unsafe_file_type",
            )
        return info
    except OSError as err:
        raise _error("PATH_UNAVAILABLE") from err


_plain = validate_plain_path


def read_bounded_file(path: Path, limit: int) -> bytes:
    """Read a plain single-link regular file with a strict byte limit and race recheck."""
    before = _plain(path, directory=False)
    try:
        with path.open("rb") as s:
            data, opened = s.read(limit + 1), os.fstat(s.fileno())
        after = _plain(path, directory=False)
    except OSError as err:
        raise _error("READ_FAILED") from err
    if len(data) > limit:
        raise _error("READ_TOO_LARGE")

    def f(i: os.stat_result) -> tuple[int, int, int, int]:
        return i.st_dev, i.st_ino, i.st_size, i.st_mtime_ns

    if f(before) != f(opened) or f(before) != f(after):
        raise _error("READ_CHANGED")
    return data


_read = read_bounded_file


def validate_supported_profile(profile: object) -> None:
    """Validate that ``profile`` is one of the supported initialization profiles."""
    supp = (PROFILE, *NODE_PROFILES)
    if not isinstance(profile, str) or profile not in supp:
        raise _error(
            "PROFILE_UNSUPPORTED",
            f"unsupported profile {profile!r}; expected one of: {', '.join(supp)}",
            details={"supported_profiles": list(supp)},
        )


_profile = validate_supported_profile


def scandir_entries(directory: Path, limit: int, *, with_detail: bool = False) -> list[Path]:
    """List directory entries up to ``limit``, failing closed on excess or OS errors."""
    out: list[Path] = []
    try:
        with os.scandir(directory) as entries:
            for e in entries:
                if len(out) >= limit:
                    raise _error(
                        "INVENTORY_TOO_LARGE",
                        f"directory scan exceeded {limit} entries" if with_detail else None,
                        details={"limit": limit} if with_detail else None,
                    )
                out.append(Path(e.path))
    except OSError as err:
        raise _error(
            "INVENTORY_UNAVAILABLE", "unable to list directory entries" if with_detail else None
        ) from err
    return out


_entries = scandir_entries


def normalize_cov_target(cov_target: str, *, with_detail: bool = False) -> str:
    """Validate and return a normalized coverage target."""
    try:
        return _vf.validate_coverage_target(cov_target)
    except ValueError as err:
        raise _error(
            "PYTHON_COV_TARGET_INVALID",
            f"invalid --cov-target '{cov_target}'" if with_detail else None,
            details={"cov_target": cov_target} if with_detail else None,
        ) from err


def normalize_source_domains(sources: Sequence[str], *, with_detail: bool = False) -> list[str]:
    """Validate and deduplicate relative Python source domain directories."""
    if isinstance(sources, (str, bytes)) or not sources:
        raise _error("PYTHON_SOURCE_INVALID")
    out: list[str] = []
    for s in sources:
        try:
            v = validate_source_domain(s)
        except ValueError as err:
            raise _error(
                "PYTHON_SOURCE_INVALID",
                f"invalid --source '{s}': {err}" if with_detail else None,
                details={"source": s} if with_detail else None,
            ) from err
        if v not in out:
            out.append(v)
    return out


def _unsupported_target(profile: str, reason: str, message: str) -> AiflowError:
    return _error(
        "TARGET_PROFILE_UNSUPPORTED", message, details={"profile": profile, "reason": reason}
    )


def _project(root: Path, profile: str = PROFILE) -> None:
    if profile in NODE_PROFILES:
        try:
            proj = read_initialization_json(root / "package.json")
            nm, sc = proj.get("name"), proj.get("scripts")
            if (
                not _nonempty_str(nm)
                or not isinstance(sc, dict)
                or any(not _nonempty_str(sc.get(k)) for k in ("check", "build", "test"))
            ):
                raise _unsupported_target(
                    profile, "node_package_json_invalid", "invalid package.json for Node profile"
                )
        except AiflowError as err:
            if err.code == "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED":
                raise
            raise _unsupported_target(
                profile, "node_package_json_missing", "missing readable package.json"
            ) from err
        return
    if any(e.name.casefold() == "package.json" for e in _entries(root, 10_000)):
        raise _unsupported_target(
            profile, "root_package_json_present", "root package.json present; use a Node profile"
        )
    try:
        nm = (
            tomllib.loads(_read(root / "pyproject.toml", MAX_JSON_BYTES).decode("utf-8"))
            .get("project", {})
            .get("name")
        )
    except AiflowError as err:
        if err.code != "INITIALIZATION_PATH_UNAVAILABLE":
            raise
        raise _unsupported_target(
            profile, "pyproject_missing", "missing root pyproject.toml"
        ) from err
    except (ValueError, TypeError, AttributeError, UnicodeError) as err:
        raise _unsupported_target(
            profile, "pyproject_invalid", "invalid root pyproject.toml"
        ) from err
    if not _nonempty_str(nm):
        raise _unsupported_target(
            profile, "project_name_missing", "missing [project].name in pyproject.toml"
        )


def _source_fact(path: Path, *, directory: bool = False) -> dict[str, Any]:
    info = _plain(path, directory=directory)
    out: dict[str, Any] = {
        "path": str(path.absolute()),
        "device": info.st_dev,
        "inode": info.st_ino,
    }
    if not directory:
        out.update(size=info.st_size, mtime_ns=info.st_mtime_ns)
    return out


def _bundle_directory(bundle_root: Path | None) -> Path:
    cand = files("aiflow").joinpath("_bundled_resources") if bundle_root is None else bundle_root
    if not isinstance(cand, Path):
        raise _error("BUNDLE_FILESYSTEM_REQUIRED")
    return cand.absolute()


def _resolve_bundle_path(bundle_root: Path | None) -> Path:
    bnd = _bundle_directory(bundle_root)
    if bundle_root is None and not os.path.lexists(bnd):
        _fail(
            "PATH_UNAVAILABLE",
            "bundled resources missing; pass --bundle-root or install a built wheel",
            reason="bundled_resources_missing",
        )
    return bnd


def _validate_python_policy(root: Path, pdir: Path) -> _pol.PolicyBundle:
    pol = _pol.load_policy_bundle(root, policy_directory=pdir)
    if pol.policy_version.split(".", 1)[0] not in {"1", "2"}:
        _fail(
            "TARGET_PROFILE_UNSUPPORTED",
            f"native-python-v1 requires Policy v1/v2, got '{pol.policy_version}'",
            profile=PROFILE,
            policy_version=pol.policy_version,
            reason="policy_version_incompatible",
        )
    ctx = _vf.VerificationContext(root, "TASK-0001", "0" * 40, "0" * 40, "python", "init")
    for lvl in ("V0", "V1", "V2"):
        parse_verification_plan(pol, ctx, level=lvl, tool_available=lambda _: True)
    return pol


def _load_validated_policy(root: Path, sel: Path, schemas: Path, profile: str) -> _pol.PolicyBundle:
    with schema_directory_context(schemas):
        if profile not in NODE_PROFILES:
            return _validate_python_policy(root, sel)
        pol = _pol.load_policy_bundle(root, policy_directory=sel)
        exp = (
            _pol.NODE_V2_POLICY_VERSION if profile == NODE_V2_PROFILE else _pol.NODE_POLICY_VERSION
        )
        if not _pol.is_node_policy(pol) or pol.policy_version != exp:
            _fail(
                "TARGET_PROFILE_UNSUPPORTED",
                f"profile '{profile}' requires Node Policy '{exp}'",
                profile=profile,
                expected_policy_version=exp,
                policy_version=pol.policy_version,
                reason="policy_version_incompatible",
            )
        return pol


def _policy_file_rows(meta: Mapping[str, tuple[int, str]]) -> list[dict[str, Any]]:
    return [
        {"path": "policy/" + n, "size": meta[n][0], "sha256": meta[n][1]}
        for n in sorted(_pol.POLICY_FILES)
    ]


def _materials(
    root: Path, b_root: Path | None, p_dir: Path | None, profile: str = PROFILE
) -> tuple[dict[str, Any], dict[str, Any], dict[str, bytes], list[dict[str, Any]]]:
    if profile in NODE_PROFILES and p_dir is None:
        _fail(
            "NODE_POLICY_REQUIRED",
            "Node profiles require explicit --policy-candidate-root",
            profile=profile,
            reason="node_policy_required",
        )
    bnd = _resolve_bundle_path(b_root)
    sel = bnd / "policy" if p_dir is None else p_dir.absolute()
    srcs = [
        bnd / "manifest.json",
        *(bnd / n for n in _rb.RESOURCE_KINDS),
        *(sel / n for n in _pol.POLICY_FILES),
    ]

    def facts() -> list[dict[str, Any]]:
        return [
            *(_source_fact(p, directory=True) for p in (bnd, sel)),
            *(_source_fact(p) for p in srcs),
        ]

    before = facts()
    try:
        man, res = _rb.read_bundle(bnd)
        if {e.name for e in _entries(sel, 4)} != set(_pol.POLICY_FILES):
            raise _error("POLICY_FILES_INVALID")
        for n in _pol.POLICY_FILES:
            d = _read(sel / n, MAX_RESOURCE_BYTES).replace(b"\r\n", b"\n")
            if b"\r" in d:
                raise _error("POLICY_ENCODING_INVALID")
            yaml.load(d.decode("utf-8"), Loader=_pol.UniqueKeyLoader)
            res["policy/" + n] = d
        if sum(len(d) for d in res.values()) > _rb.MAX_BUNDLE_BYTES:
            raise _error("BUNDLE_TOO_LARGE")
        pol = _load_validated_policy(root, sel, bnd / "schemas", profile)
        for n in _pol.POLICY_FILES:
            if _read(sel / n, MAX_RESOURCE_BYTES).replace(b"\r\n", b"\n") != res["policy/" + n]:
                raise _error("SOURCE_CHANGED")
    except (ValueError, OSError, UnicodeError, yaml.YAMLError, RecursionError) as err:
        raise _error(
            "BUNDLE_OR_POLICY_INVALID",
            "bundle or Policy failed validation",
            details={"reason": "bundle_or_policy_invalid"},
        ) from err
    if facts() != before:
        raise _error("SOURCE_CHANGED")
    b_proj = {
        "cli_version": _rb.CLI_VERSION,
        "bundle_version": man["bundle_version"],
        "manifest_sha256": _digest(man),
    }
    p_meta = {n: (len(res["policy/" + n]), _sha(res["policy/" + n])) for n in _pol.POLICY_FILES}
    return (
        b_proj,
        {
            "policy_version": pol.policy_version,
            "semantic_sha256": pol.sha256,
            "files": _policy_file_rows(p_meta),
        },
        res,
        before,
    )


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
    b, p, res, _ = _materials(root, bundle_root, policy_directory, profile)
    return b, p, res


def _objects(resources: Mapping[str, bytes], repository_id: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"path": p, "type": "directory"} for p in DIRECTORIES]
    out.extend(
        {"path": ".ai/" + p, "type": "file", "size": len(d), "sha256": _sha(d)}
        for p, d in resources.items()
    )
    out.extend(
        {"path": p, "type": "file", "derivation": d}
        for p, d in ((STATE, "state-v1"), (REVIEW, "policy-review-v1"), (COMPLETE, "complete-v1"))
    )
    ident = (repository_id + "\n").encode()
    out.extend(
        {"path": p, "type": "file", "size": len(ident), "sha256": _sha(ident), "phase": ph}
        for p, ph in ((PENDING, "pending"), (IDENTITY, "complete"))
    )
    return sorted(out, key=lambda i: i["path"])


def preview_initialization(
    target: Path,
    *,
    bundle_root: Path | None = None,
    policy_directory: Path | None = None,
    profile: str = PROFILE,
) -> dict[str, Any]:
    """Return a local, zero-write proposal; the caller saves/reviews it outside target."""
    _profile(profile)
    obs = git.observe_initialization_target(Path(target))
    if profile == PROFILE and obs["python_source_count"] < 1:
        raise _unsupported_target(
            profile, "no_python_sources", "requires at least one .py source file"
        )
    root = Path(obs["root"])
    if any(e.name.casefold() == ".ai" for e in _entries(root, 10_000)):
        _fail(
            "EXISTING_AI",
            "target already has .ai/; run 'aiflow init inspect' or 'aiflow init uninstall' first",
            path=".ai",
            reason="existing_ai",
        )
    _project(root, profile)
    bnd, pol, res, srcs = _materials(root, bundle_root, policy_directory, profile)
    rid = str(uuid4())
    prev = _doc(
        "aiflow-init-preview",
        repository_id=rid,
        profile=profile,
        target={**obs, "resource_sources": srcs},
        bundle=bnd,
        policy=pol,
        objects=_objects(res, rid),
    )
    return {**prev, "preview_sha256": _digest(prev)}


def _mapping(value: object, keys: set[str] | frozenset[str]) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != keys:
        raise _error("INPUT_FIELDS_INVALID")
    out = dict(value)
    _json(out)
    return out


def validate_uuid4(
    value: object,
    *,
    reason: str = "IDENTITY_INVALID",
    detail: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> str:
    """Validate and return a canonical UUIDv4 string."""
    try:
        p = UUID(str(value))
    except (ValueError, TypeError, AttributeError) as err:
        raise _error(reason, detail, details=details) from err
    if p.version != 4 or str(p) != value:
        raise _error(reason, detail, details=details)
    return str(p)


_identifier = validate_uuid4


def validate_reviewer_label(reviewer: object, *, detail: str | None = None) -> str:
    """Validate a policy-review reviewer label."""
    if (
        not isinstance(reviewer, str)
        or not reviewer.strip()
        or len(reviewer.encode("utf-8")) > 128
        or any(ord(c) < 32 or c in "\\:" for c in reviewer)
    ):
        raise _error(
            "POLICY_REVIEW_INVALID",
            detail,
            details={"reason": "invalid_reviewer"} if detail else None,
        )
    return reviewer


def build_policy_review(preview: Mapping[str, Any], reviewer: str) -> dict[str, Any]:
    """Build a canonical APPROVE policy-review document for ``preview``."""
    return _doc(
        "aiflow-policy-review",
        preview_sha256=preview["preview_sha256"],
        repository_id=preview["repository_id"],
        profile=preview["profile"],
        policy_version=preview["policy"]["policy_version"],
        policies=[{"path": e["path"], "sha256": e["sha256"]} for e in preview["policy"]["files"]],
        reviewer=reviewer,
        outcome="APPROVE",
    )


def _review(preview: Mapping[str, Any], value: object) -> dict[str, Any]:
    dec = _mapping(value, _REVIEW_KEYS)
    validate_reviewer_label(dec["reviewer"])
    if dec != build_policy_review(preview, str(dec["reviewer"])):
        raise _error("POLICY_REVIEW_MISMATCH")
    return dec


def build_complete_bytes(
    repository_id: str,
    preview_sha256: str,
    state_sha256: str,
    review_sha256: str,
    resource_hashes: Mapping[str, str],
) -> bytes:
    """Build canonical ``.ai/init-complete.json`` bytes."""
    return _json(
        _doc(
            "aiflow-init-complete",
            repository_id=repository_id,
            preview_sha256=preview_sha256,
            state_sha256=state_sha256,
            policy_review_sha256=review_sha256,
            resources_sha256=_digest(dict(resource_hashes)),
        )
    )


def _payloads(
    prev: Mapping[str, Any], dec: Mapping[str, Any], res: Mapping[str, bytes]
) -> dict[str, bytes]:
    st = _doc(
        "aiflow-init-state",
        **{
            k: prev[k]
            for k in ("repository_id", "profile", "preview_sha256", "bundle", "policy", "objects")
        },
        policy_review_sha256=_digest(dec),
    )
    out = {".ai/" + p: d for p, d in res.items()}
    out[STATE], out[REVIEW] = _json(st), _json(dec)
    out[COMPLETE] = build_complete_bytes(
        str(prev["repository_id"]),
        str(prev["preview_sha256"]),
        _sha(out[STATE]),
        _sha(out[REVIEW]),
        {p: _sha(d) for p, d in res.items()},
    )
    out[PENDING] = out[IDENTITY] = (prev["repository_id"] + "\n").encode()
    return out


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
    rid = _identifier(repository_id)
    base: dict[str, Any] = {
        "repository_id": rid,
        "profile": profile,
        "bundle": dict(bundle),
        "policy": dict(policy),
        "objects": _objects(resources, rid),
    }
    view = {**base, "preview_sha256": _digest(_doc("aiflow-init-upgrade-proposal", **base))}
    return view, _payloads(view, _review(view, build_policy_review(view, reviewer)), resources)


def _check_dir_case(dir_rel: str, entries: Sequence[Path]) -> None:
    expected = _EXPECTED_AI_NAMES.get(dir_rel, {})
    seen: dict[str, str] = {}
    for e in entries:
        folded = e.name.casefold()
        if folded in seen:
            _fail(
                "INSTALLATION_CASE_CONFLICT",
                f"case-conflicting entries inside '{dir_rel}'",
                directory=dir_rel,
                found=sorted([seen[folded], e.name]),
            )
        seen[folded] = e.name
        if folded in expected and e.name != expected[folded]:
            _fail(
                "INSTALLATION_CASE_CONFLICT",
                f"case-conflicting entry '{e.name}' for '{expected[folded]}'",
                expected=expected[folded],
                found=[e.name],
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
        d_rel, d = pending.pop()
        entries = _entries(d, max_dir_entries, with_detail=enforce_case)
        if enforce_case:
            _check_dir_case(d_rel, entries)
        elif len(found) + len(entries) > max_entries:
            raise _error("INVENTORY_TOO_LARGE")
        for p in sorted(entries, key=lambda x: x.name):
            total += 1
            if total > max_entries:
                raise _error("INVENTORY_TOO_LARGE", f".ai/ scan exceeded {max_entries} entries")
            rel, info = p.relative_to(root).as_posix(), plain_validator(p)
            if stat.S_ISDIR(info.st_mode):
                if enforce_case and rel in MANAGED_AI_FILES:
                    _fail("PATH_TYPE", f"managed file '{rel}' is a directory", path=rel)
                if allow_history and d == ai and p.name in RUNTIME_DIRECTORIES:
                    if include_runtime_dirs or enforce_case:
                        found[rel] = p
                    continue
                if not enforce_case or rel in DIRECTORIES:
                    pending.append((rel, p))
            else:
                if enforce_case and rel in DIRECTORIES:
                    _fail("PATH_TYPE", f"managed dir '{rel}' is not a directory", path=rel)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise _error("INVENTORY_TYPE")
            found[rel] = p
    return found


def _existing(
    root: Path, payloads: Mapping[str, bytes], *, allow_partial: bool, allow_history: bool = False
) -> tuple[dict[str, Path], bool]:
    found = scan_ai_tree(root, allow_history=allow_history)
    if set(found) - (set(payloads) | set(DIRECTORIES)):
        raise _error("UNKNOWN_INSTALLATION_OBJECT")
    if STATE not in found or (PENDING in found and IDENTITY in found):
        raise _error("INSTALLATION_STATE_INVALID")
    for p, act in found.items():
        if p in DIRECTORIES:
            _plain(act, directory=True)
        elif _read(act, len(payloads[p])) != payloads[p]:
            raise _error("INSTALLATION_BYTES_CHANGED")
    req = set(payloads) - {PENDING}
    done = req.issubset(found)
    if (
        (IDENTITY in found and not done)
        or (COMPLETE in found and not (req - {IDENTITY}).issubset(found))
        or (COMPLETE in found and PENDING not in found and IDENTITY not in found)
        or (not done and not allow_partial)
    ):
        raise _error("INSTALLATION_INCOMPLETE")
    return found, done


def _same_target(
    root: Path, original: Mapping[str, Any], sources: list[dict[str, Any]], profile: str = PROFILE
) -> None:
    cur = {
        **git.observe_initialization_target(root, exclude_initialization=True),
        "resource_sources": sources,
    }
    if profile == PROFILE and cur["python_source_count"] < 1:
        raise _error("TARGET_PROFILE_UNSUPPORTED")
    if _json(cur) != _json(original):
        _fail(
            "PREVIEW_STALE",
            "target changed since preview; regenerate preview",
            reason="preview_stale",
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
    prop = _mapping(
        preview,
        set(
            "schema_version kind repository_id profile target bundle "
            "policy objects preview_sha256".split()
        ),
    )
    _profile(prop["profile"])
    if prop["schema_version"] != "1.0" or prop["kind"] != "aiflow-init-preview":
        raise _error("PREVIEW_INVALID")
    rid = _identifier(prop["repository_id"])
    if prop["preview_sha256"] != _digest({k: v for k, v in prop.items() if k != "preview_sha256"}):
        raise _error("PREVIEW_DIGEST_INVALID")
    root, profile = git.resolve_initialization_root(Path(target)), str(prop["profile"])
    _project(root, profile)
    bnd, pol, res, srcs = _materials(root, bundle_root, policy_directory, profile)
    if _json(prop["bundle"]) != _json(bnd) or _json(prop["policy"]) != _json(pol):
        raise _error("PREVIEW_MATERIAL_CHANGED")
    if _json(prop["objects"]) != _json(_objects(res, rid)):
        raise _error("PREVIEW_OBJECTS_INVALID")
    _same_target(root, prop["target"], srcs, profile)
    payloads = _payloads(prop, _review(prop, policy_review), res)
    aliases = [p for p in _entries(root, 10_000) if p.name.casefold() == ".ai"]
    if aliases and (len(aliases) != 1 or aliases[0].name != ".ai"):
        raise _error("INSTALLATION_CASE_CONFLICT")
    found, done = _existing(root, payloads, allow_partial=True) if aliases else ({}, False)
    out = {"schema_version": "1.0", "repository_id": rid, "profile": profile}
    if done:
        return {**out, "phase": "already_complete"}
    fs, handles, held = _open_filesystem(), [], {}
    phase = "resumed" if found else "installed"

    def hold(k: str, h: int) -> int:
        handles.append(h)
        held[k] = h
        return h

    try:
        for p in (*reversed(root.parents), root):
            h = fs.open_directory(p, share_write=True) if p == root else fs._pin_ancestor(p)
            handles.append(h)
            info, act = _plain(p, directory=True), fs.identity(h)
            if (act["volume"], act["file_id"]) != (info.st_dev, info.st_ino):
                raise _error("DIRECTORY_IDENTITY_CHANGED")
            if p == root:
                held[""] = h
        exp_fs = "POSIX" if isinstance(fs, PosixFilesystem) else "NTFS"
        if fs.volume(held[""])["filesystem"] != exp_fs:
            raise _error("FILESYSTEM_UNSUPPORTED")
        _same_target(root, prop["target"], srcs, profile)
        for rel in DIRECTORIES:
            p, par, sw = root / rel, Path(rel).parent.as_posix(), rel == ".ai"
            ph = held["" if par == "." else par]
            hold(
                rel,
                fs.open_directory(p, share_write=sw)
                if rel in found
                else fs.create_directory(ph, p.name, share_write=sw),
            )
        order = [STATE, PENDING, *sorted(".ai/" + n for n in res), REVIEW, COMPLETE]
        for rel in order:
            p, ar = root / rel, rel == PENDING
            ph = held[p.relative_to(root).parent.as_posix()]
            h = hold(
                rel,
                fs.open_file(p, allow_rename=ar)
                if rel in found
                else fs.create_file(ph, p.name, allow_rename=ar),
            )
            if rel not in found:
                fs.write(h, payloads[rel])
                fs.flush(h)
            act = fs.identity(h)
            if act["attributes"] & (0x400 | 0x10) or act["links"] != 1:
                raise _error("INSTALLATION_TYPE_CHANGED")
            if fs.read(h, len(payloads[rel])) != payloads[rel]:
                raise _error("INSTALLATION_BYTES_CHANGED")
        fb, fp, fr, fs_srcs = _materials(root, bundle_root, policy_directory, profile)
        if fb != prop["bundle"] or fp != prop["policy"] or fr != res:
            raise _error("PREVIEW_MATERIAL_CHANGED")
        _same_target(root, prop["target"], fs_srcs, profile)
        base_set = set(DIRECTORIES) | set(payloads)
        if set(scan_ai_tree(root)) != base_set - {IDENTITY}:
            raise _error("INSTALLATION_OBJECTS_CHANGED")
        orig_id = fs.identity(held[PENDING])
        fs.rename_no_replace(held[PENDING], root / IDENTITY)
        if (
            fs.identity(held[PENDING]) != orig_id
            or fs.read(held[PENDING], 64) != payloads[IDENTITY]
            or set(scan_ai_tree(root)) != base_set - {PENDING}
        ):
            raise _error("IDENTITY_PUBLICATION_CHANGED")
        for rel in order:
            if fs.read(held[rel], len(payloads[rel])) != payloads[rel]:
                raise _error("INSTALLATION_BYTES_CHANGED")
    finally:
        errs: list[Exception] = []
        for h in reversed(handles):
            try:
                fs.close(h)
            except Exception as err:
                errs.append(err)
        if errs:
            raise _error("CLOSE_UNCONFIRMED") from errs[0]
    return {**out, "phase": phase}


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and _HEX.fullmatch(value) is not None


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def parse_state_document(
    state: Mapping[str, Any], *, require_current_versions: bool = True
) -> tuple[str, dict[str, dict[str, Any]], set[str]]:
    """Validate an init-state.json mapping and return (repository_id, resource_rows, seen_paths)."""

    def req(ok: bool, code: str = "INSTALLATION_STATE_INVALID") -> None:
        if not ok:
            raise _error(code)

    req(set(state) == STATE_KEYS)
    _profile(state["profile"])
    rid = _identifier(state["repository_id"])
    req(
        state["schema_version"] == "1.0"
        and state["kind"] == "aiflow-init-state"
        and _is_hex64(state["preview_sha256"])
        and _is_hex64(state["policy_review_sha256"])
    )
    bnd = _mapping(state["bundle"], {"cli_version", "bundle_version", "manifest_sha256"})
    req(
        _nonempty_str(bnd["cli_version"])
        and _nonempty_str(bnd["bundle_version"])
        and _is_hex64(bnd["manifest_sha256"])
    )
    if require_current_versions:
        req(
            bnd["cli_version"] == _rb.CLI_VERSION and bnd["bundle_version"] == _rb.BUNDLE_VERSION,
            "INSTALLATION_VERSION_UNSUPPORTED",
        )
    pol = _mapping(state["policy"], {"policy_version", "semantic_sha256", "files"})
    ver = pol["policy_version"]
    req(_nonempty_str(ver) and _is_hex64(pol["semantic_sha256"]) and isinstance(pol["files"], list))
    if require_current_versions:
        exp_n = (
            _pol.NODE_V2_POLICY_VERSION
            if state["profile"] == NODE_V2_PROFILE
            else _pol.NODE_POLICY_VERSION
        )
        req(
            ver == exp_n
            if state["profile"] in NODE_PROFILES
            else re.fullmatch(r"[12]\.[0-9]+\.[0-9]+", str(ver)) is not None
        )
    rows = state["objects"]
    if not isinstance(rows, list):
        raise _error("INSTALLATION_STATE_INVALID")
    resources: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    allowed = MANAGED_AI_FILES | set(DIRECTORIES)
    for row in rows:
        req(isinstance(row, Mapping))
        rel, otype = row.get("path"), row.get("type")
        if not isinstance(rel, str) or rel not in allowed or rel in seen:
            raise _error("INSTALLATION_STATE_INVALID")
        seen.add(rel)
        key = rel.removeprefix(".ai/")
        if rel in DIRECTORIES:
            req(otype == "directory")
        elif key in _rb.RESOURCE_KINDS:
            sz, sha = row.get("size"), row.get("sha256")
            req(
                set(row) == {"path", "type", "size", "sha256"}
                and otype == "file"
                and type(sz) is int
                and 0 <= sz <= MAX_RESOURCE_BYTES
                and _is_hex64(sha)
            )
            resources[key] = dict(row)
        else:
            req(otype == "file")

    if require_current_versions:
        exp = _objects({n: b"" for n in _rb.RESOURCE_KINDS}, rid)
        req(len(rows) == len(exp))
        for act, pl in zip(rows, exp, strict=True):
            key = pl["path"].removeprefix(".ai/")
            if key in _rb.RESOURCE_KINDS:
                pl = {**pl, "size": resources[key]["size"], "sha256": resources[key]["sha256"]}
            req(_json(act) == _json(pl))
    else:
        req(
            (set(DIRECTORIES) | {STATE, REVIEW, COMPLETE, IDENTITY}).issubset(seen)
            and {f"policy/{n}" for n in _pol.POLICY_FILES}.issubset(resources)
        )
    p_meta = {
        n: (int(resources["policy/" + n]["size"]), str(resources["policy/" + n]["sha256"]))
        for n in _pol.POLICY_FILES
    }
    req(_json(pol["files"]) == _json(_policy_file_rows(p_meta)))
    req(sum(r["size"] for r in resources.values()) <= _rb.MAX_BUNDLE_BYTES, "BUNDLE_TOO_LARGE")
    return rid, resources, seen


def _state_manifest(root: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    st = read_initialization_json(root / STATE)
    _, res, _ = parse_state_document(st, require_current_versions=True)
    return st, res


def _installed(root: Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    st, planned = _state_manifest(root)
    res = {n: _read(root / ".ai" / n, planned[n]["size"]) for n in _rb.RESOURCE_KINDS}
    if _json(st["objects"]) != _json(_objects(res, st["repository_id"])):
        raise _error("INSTALLATION_BYTES_CHANGED")
    with schema_directory_context(root / ".ai/schemas"):
        pol = _pol.load_policy_bundle(root, policy_directory=root / ".ai/policy")
    sp = st["policy"]
    if (
        pol.policy_version != sp["policy_version"]
        or pol.sha256 != sp["semantic_sha256"]
        or (st["profile"] in NODE_PROFILES) != _pol.is_node_policy(pol)
    ):
        raise _error("POLICY_REVIEW_MISMATCH")
    dec = _review(st, read_initialization_json(root / REVIEW))
    if st["policy_review_sha256"] != _digest(dec):
        raise _error("POLICY_REVIEW_MISMATCH")
    payloads = _payloads(st, dec, res)
    if payloads[STATE] != _read(root / STATE, MAX_JSON_BYTES):
        raise _error("INSTALLATION_STATE_INVALID")
    return st, payloads


def _inspection_issues(root: Path) -> tuple[list[dict[str, str]], str]:
    st, res = _state_manifest(root)
    found = scan_ai_tree(root, allow_history=True)
    exp = {r["path"] for r in st["objects"]}
    issues = [{"path": p, "code": "unknown"} for p in sorted(set(found) - exp)]
    issues.extend({"path": p, "code": "missing"} for p in sorted((exp - {PENDING}) - set(found)))

    def mod(p: str) -> None:
        issues.append({"path": p, "code": "modified"})

    if _read(root / STATE, MAX_JSON_BYTES) != _json(st):
        mod(STATE)
    act_res: dict[str, bytes] = {}
    for n, row in res.items():
        p = ".ai/" + n
        if p in found:
            if _plain(found[p], directory=False).st_size != row["size"]:
                mod(p)
                continue
            d = _read(found[p], row["size"])
            act_res[n] = d
            if len(d) != row["size"] or _sha(d) != row["sha256"]:
                mod(p)
    if REVIEW in found:
        dec = _review(st, read_initialization_json(found[REVIEW]))
        if _digest(dec) != st["policy_review_sha256"] or _read(
            found[REVIEW], MAX_JSON_BYTES
        ) != _json(dec):
            mod(REVIEW)
        if (
            COMPLETE in found
            and len(act_res) == len(_rb.RESOURCE_KINDS)
            and _read(found[COMPLETE], MAX_JSON_BYTES) != _payloads(st, dec, act_res)[COMPLETE]
        ):
            mod(COMPLETE)
    exp_id = (st["repository_id"] + "\n").encode()
    for p in (IDENTITY, PENDING):
        if p in found and _read(found[p], 64) != exp_id:
            mod(p)
    if PENDING in found and IDENTITY in found:
        issues.append({"path": IDENTITY, "code": "duplicate_identity"})
    if (IDENTITY in found or COMPLETE in found) and any(
        i["code"] == "missing" and i["path"] != IDENTITY for i in issues
    ):
        issues.append({"path": COMPLETE, "code": "invalid_phase"})
    return issues, st["repository_id"]


def require_initialization_ready(repository_root: Path) -> None:
    """Guard managed installations; leave existing unmarked repositories unchanged."""
    ai = Path(repository_root) / ".ai"
    if not ai.is_dir() and not ai.is_symlink():
        return
    names = {p.name.casefold() for p in _entries(ai, 64)}
    if not (names & {Path(p).name.casefold() for p in (STATE, REVIEW, COMPLETE, PENDING)}):
        return
    _, payloads = _installed(Path(repository_root))
    _existing(Path(repository_root), payloads, allow_partial=False, allow_history=True)


def inspect_initialization(target: Path) -> dict[str, Any]:
    """Describe installation integrity without recovery or history writes."""
    root = git.resolve_initialization_root(Path(target))
    res = _doc("aiflow-init-inspection", has_history=(root / ".ai/tasks").exists())
    if not any(p.name.casefold() == ".ai" for p in _entries(root, 10_000)):
        return {**res, "status": "absent", "issues": []}
    try:
        st, payloads = _installed(root)
        _existing(root, payloads, allow_partial=False, allow_history=True)
        return {
            **res,
            "status": "complete",
            "issues": [],
            "repository_id": st["repository_id"],
            "profile": st["profile"],
        }
    except AiflowError as err:
        rid: str | None = None
        try:
            issues, rid = _inspection_issues(root)
        except AiflowError:
            issues = [{"path": ".ai", "code": err.code}]
        inc = bool(issues) and all(i["code"] == "missing" for i in issues)
        unsup = {
            "INITIALIZATION_PROFILE_UNSUPPORTED",
            "INITIALIZATION_INSTALLATION_VERSION_UNSUPPORTED",
        }
        st_name = "unsupported" if err.code in unsup else ("incomplete" if inc else "conflict")
        return {
            **res,
            "status": st_name,
            "issues": issues,
            **({"repository_id": rid} if rid is not None else {}),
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
    insp = inspect_initialization(root)
    bnd, pol, res, _ = _materials(root, bundle_root, policy_directory, profile)
    comp: list[dict[str, Any]] = []
    for n, d in sorted(res.items()):
        p = root / ".ai" / n
        try:
            st = "unchanged" if _read(p, MAX_RESOURCE_BYTES) == d else "modified"
        except AiflowError:
            st = "unknown" if os.path.lexists(p) else "missing"
        comp.append({"path": ".ai/" + n, "status": st, "proposed_sha256": _sha(d)})
    unk = [
        {"path": i["path"], "status": "unknown"} for i in insp["issues"] if i["code"] == "unknown"
    ]
    return {
        **insp,
        "kind": "aiflow-init-migration-plan",
        "read_only": True,
        "proposed_bundle": bnd,
        "proposed_policy": pol,
        "files": comp + unk,
    }


def _render_verification_policy(
    raw_bytes: bytes, *, cov_target: str, sources: Sequence[str]
) -> bytes:
    doc = yaml.load(raw_bytes.decode("utf-8"), Loader=_pol.UniqueKeyLoader)
    if not isinstance(doc, dict) or not isinstance(doc.get("levels"), list):
        raise _error("BUNDLE_OR_POLICY_INVALID")
    diff_cmd = [
        *"{python} -m aiflow.coverage_check --run-dir {run_dir} --base {base_commit}".split(),
        *(x for s in sources for x in ("--source", s)),
    ]
    for lv in doc["levels"]:
        if not isinstance(lv, dict) or not isinstance(lv.get("checks"), list):
            raise _error("BUNDLE_OR_POLICY_INVALID")
        for chk in lv["checks"]:
            if not isinstance(chk, dict):
                raise _error("BUNDLE_OR_POLICY_INVALID")
            cid = chk.get("id")
            if cid in _vf.PYTEST_CHECK_IDS:
                cmd = chk.get("command")
                if not isinstance(cmd, list) or "--cov=aiflow" not in cmd:
                    raise _error("BUNDLE_OR_POLICY_INVALID")
                chk["command"] = [f"--cov={cov_target}" if x == "--cov=aiflow" else x for x in cmd]
            elif cid == "diff_coverage":
                chk["command"] = list(diff_cmd)
    return (
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
        .replace("\r\n", "\n")
        .encode("utf-8")
    )


def _render_hard_rules_policy(raw_bytes: bytes) -> bytes:
    try:
        doc = yaml.load(raw_bytes.decode("utf-8"), Loader=_pol.UniqueKeyLoader)
    except (UnicodeError, yaml.YAMLError, RecursionError) as err:
        raise _error("BUNDLE_OR_POLICY_INVALID") from err
    if not isinstance(doc, dict) or not isinstance(doc.get("rules"), list):
        raise _error("BUNDLE_OR_POLICY_INVALID")
    gov_rules = [
        rule
        for rule in doc["rules"]
        if isinstance(rule, dict) and rule.get("id") == "HARD-REVIEW-GOVERNANCE-SURFACE"
    ]
    if len(gov_rules) != 1 or not isinstance(gov_rules[0].get("conditions"), list):
        raise _error("BUNDLE_OR_POLICY_INVALID")
    overlap_conds = [
        cond
        for cond in gov_rules[0]["conditions"]
        if isinstance(cond, dict)
        and cond.get("field") == "impact_scope"
        and cond.get("operator") == "overlaps_paths"
    ]
    if len(overlap_conds) != 1 or not isinstance(overlap_conds[0].get("value"), list):
        raise _error("BUNDLE_OR_POLICY_INVALID")
    paths = overlap_conds[0]["value"]
    if not all(isinstance(item, str) and item for item in paths):
        raise _error("BUNDLE_OR_POLICY_INVALID")
    if paths.count("src/aiflow/**") != 1:
        raise _error("BUNDLE_OR_POLICY_INVALID")
    rendered = [item for item in paths if item != "src/aiflow/**"]
    if not rendered:
        raise _error("BUNDLE_OR_POLICY_INVALID")
    overlap_conds[0]["value"] = rendered
    return (
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
        .replace("\r\n", "\n")
        .encode("utf-8")
    )


def render_python_policy(
    output_dir: Path, *, cov_target: str, sources: Sequence[str], bundle_root: Path | None = None
) -> dict[str, Any]:
    """Render validated non-overwriting candidate Policy files for an external Python repo."""
    val_cov, uniq_srcs = normalize_cov_target(cov_target), normalize_source_domains(sources)
    out_p = Path(output_dir)
    if ".." in out_p.parts:
        raise _error("OUTPUT_PATH_INVALID")
    out_abs = out_p.absolute()
    if os.path.lexists(out_abs):
        raise _error("OUTPUT_EXISTS")
    _plain(out_abs.parent, directory=True)
    bnd = _resolve_bundle_path(bundle_root)
    _plain(bnd, directory=True)
    for r in ("manifest.json", *_rb.RESOURCE_KINDS):
        _plain(bnd / r, directory=False)
    try:
        _, res = _rb.read_bundle(bnd)
    except (ValueError, OSError, UnicodeError, yaml.YAMLError, RecursionError) as err:
        raise _error(
            "BUNDLE_OR_POLICY_INVALID",
            "resource bundle invalid",
            details={"reason": "bundle_invalid"},
        ) from err

    verif = _render_verification_policy(
        res["policy/verification-levels.yaml"], cov_target=val_cov, sources=uniq_srcs
    )
    hard_rules = _render_hard_rules_policy(res["policy/hard-rules.yaml"])
    pols = {
        fn: (
            verif
            if fn == "verification-levels.yaml"
            else hard_rules
            if fn == "hard-rules.yaml"
            else res["policy/" + fn]
        )
        for fn in _pol.POLICY_FILES
    }
    with tempfile.TemporaryDirectory() as sdir:
        spol = Path(sdir) / "policy"
        spol.mkdir()
        for fn, data in pols.items():
            (spol / fn).write_bytes(data)
        with schema_directory_context(bnd / "schemas"):
            pol = _validate_python_policy(Path(sdir), spol)

    _plain(out_abs.parent, directory=True)
    try:
        os.mkdir(out_abs)
    except FileExistsError as err:
        raise _error("OUTPUT_EXISTS") from err
    except OSError as err:
        raise _error("WRITE_FAILED") from err
    try:
        for fn in sorted(_pol.POLICY_FILES):
            with open(out_abs / fn, "xb") as s:
                s.write(pols[fn])
    except OSError as err:
        raise _error("WRITE_FAILED") from err

    return _doc(
        "aiflow-rendered-python-policy",
        policy_version=pol.policy_version,
        semantic_sha256=pol.sha256,
        cov_target=val_cov,
        sources=uniq_srcs,
        files=[
            {"path": fn, "size": len(pols[fn]), "sha256": _sha(pols[fn])}
            for fn in sorted(_pol.POLICY_FILES)
        ],
    )
