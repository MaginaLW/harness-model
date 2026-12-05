"""Bind the fixed mutation execution materials to Git blobs at the subject."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from inspect import CO_NEWLOCALS
from pathlib import Path
from types import CodeType, FunctionType, ModuleType
from typing import Any

from aiflow.errors import ContractError

_DIRECTORIES = ("src", "tests", ".ai/policy", ".ai/schemas", ".ai/mutations", ".ai/templates")
_FILES = ("pyproject.toml", "uv.lock", ".gitattributes")
_OPTIONAL_FILES = (
    "conftest.py",
    "pytest.ini",
    ".pytest.ini",
    "pytest.toml",
    ".pytest.toml",
    "tox.ini",
    "setup.cfg",
)
_LIMIT = 64 * 1024 * 1024


class DuplicateJsonKeyError(ValueError):
    """A JSON object used the same key more than once."""


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def canonical_json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise DuplicateJsonKeyError(key)
        value[key] = item
    return value


def has_bad_relative_parts(path: str) -> bool:
    return (
        not path
        or "\\" in path
        or ":" in path
        or path.startswith("/")
        or any(p in ("", ".", "..") for p in path.split("/"))
    )


def require_closed_dict(
    value: object, keys: Iterable[str], err: Callable[[], ContractError]
) -> dict[str, Any]:
    expected = keys if isinstance(keys, (set, frozenset)) else set(keys)
    if not isinstance(value, dict) or set(value) != expected:
        raise err()
    return value


def bad_fields(
    mapping: Mapping[str, Any],
    *,
    bools: Iterable[str] = (),
    ints: Iterable[str] = (),
    pos_ints: Iterable[str] = (),
    strs: Iterable[str] = (),
    patterns: Iterable[tuple[Iterable[str], re.Pattern[str]]] = (),
) -> bool:
    return (
        any(type(mapping.get(k)) is not bool for k in bools)
        or any(type(mapping.get(k)) is not int or mapping[k] < 0 for k in ints)
        or any(type(mapping.get(k)) is not int or mapping[k] <= 0 for k in pos_ints)
        or any(not isinstance(mapping.get(k), str) or not str(mapping[k]).strip() for k in strs)
        or any(
            not isinstance(mapping.get(k), str) or pat.fullmatch(str(mapping[k])) is None
            for keys, pat in patterns
            for k in keys
        )
    )


def _invalid() -> ContractError:
    return ContractError("Mutation subject materials are invalid", code="MUTATION_SUBJECT_INVALID")


def git_environment() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
    )
    return env


def read_material_git(root: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=root,
            env=git_environment(),
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
            timeout=30,
            shell=False,
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise _invalid() from error


def subject_materials(root: Path, subject: str) -> dict[str, bytes]:
    """Read the fixed, bounded closure directly from a full commit's Git blobs."""
    if re.fullmatch(r"[0-9a-f]{40}", subject) is None:
        raise _invalid()
    tree = read_material_git(root, "ls-tree", "-r", "-l", "-z", "--full-tree", subject)
    if len(tree) > 8 * 1024 * 1024:
        raise _invalid()
    entries, seen, total = [], set(), 0
    try:
        for item in tree.split(b"\0"):
            if not item:
                continue
            meta, raw_path = item.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            path = raw_path.decode("utf-8", "strict")
            if not (
                path in _FILES
                or path in _OPTIONAL_FILES
                or ("/" not in path and path.lower().endswith(".py"))
                or any(path.startswith(d + "/") for d in _DIRECTORIES)
            ):
                continue
            if (
                path in seen
                or mode not in (b"100644", b"100755")
                or kind != b"blob"
                or has_bad_relative_parts(path)
            ):
                raise ValueError
            length = int(size)
            total += length
            if length < 0 or total > _LIMIT:
                raise ValueError
            entries.append((path, oid.decode("ascii"), length))
            seen.add(path)
        if not all(f in seen for f in _FILES) or not all(
            any(p.startswith(d + "/") for p in seen) for d in _DIRECTORIES
        ):
            raise ValueError
        out = read_material_git(
            root,
            "cat-file",
            "--batch",
            input_bytes=b"".join(oid.encode("ascii") + b"\n" for _, oid, _ in entries),
        )
        pos, result = 0, {}
        for path, object_id, length in entries:
            end = out.index(b"\n", pos)
            if out[pos:end] != f"{object_id} blob {length}".encode("ascii"):
                raise ValueError
            pos = end + 1
            payload = out[pos : pos + length]
            pos += length
            if len(payload) != length or out[pos : pos + 1] != b"\n":
                raise ValueError
            pos += 1
            result[path] = payload
        if pos != len(out):
            raise ValueError
        return result
    except (UnicodeError, ValueError, IndexError) as error:
        raise _invalid() from error


def materials_sha256(materials: Mapping[str, bytes]) -> str:
    """Hash sorted paths and SHA-256 of each canonical Git blob."""
    pairs = [[p, sha256_bytes(d)] for p, d in sorted(materials.items())]
    return sha256_bytes(
        json.dumps(pairs, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def content_matches(actual: bytes, original: bytes) -> bool:
    if actual == original:
        return True
    if b"\x00" in original or b"\r" in original:
        return False
    try:
        original.decode("utf-8", "strict")
    except UnicodeError:
        return False
    return actual == original.replace(b"\n", b"\r\n")


def is_link_or_reparse_point(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def material_file_matches(root: Path, path: str, original: bytes) -> bool:
    """Compare one regular, nonsymlinked checkout file with its Git blob."""
    if has_bad_relative_parts(path):
        return False
    current = root
    try:
        for part in path.split("/"):
            current = current / part
            if is_link_or_reparse_point(current):
                return False
        if not current.is_file():
            return False
        with current.open("rb") as source:
            actual = source.read(len(original) + original.count(b"\n") + 1)
        return content_matches(actual, original)
    except (OSError, ValueError):
        return False


def checkout_matches_materials(root: Path, materials: Mapping[str, bytes]) -> bool:
    """Require exact closure paths and Git bytes, allowing plain UTF-8 LF/CRLF checkout."""
    found: set[str] = set()
    try:
        for directory in _DIRECTORIES:
            start = root / directory
            if is_link_or_reparse_point(start) or not start.is_dir():
                return False
            for current, dirs, files in os.walk(start, followlinks=False):
                base = Path(current)
                if any(is_link_or_reparse_point(base / n) for n in (*dirs, *files)):
                    return False
                for name in files:
                    p = base / name
                    if not p.is_file():
                        return False
                    found.add(p.relative_to(root).as_posix())
        for p in [root / n for n in _FILES] + [
            i
            for i in root.iterdir()
            if i.name.lower() in _OPTIONAL_FILES or i.name.lower().endswith(".py")
        ]:
            if is_link_or_reparse_point(p) or not p.is_file():
                return False
            found.add(p.name)
        return found == set(materials) and all(
            material_file_matches(root, n, b) for n, b in materials.items()
        )
    except (OSError, UnicodeError):
        return False


def _class_methods_match(cls: type, body: CodeType, path: Path, module: ModuleType) -> bool:
    expected = {
        c
        for c in body.co_consts
        if isinstance(c, CodeType) and c.co_flags & CO_NEWLOCALS and c.co_name.isidentifier()
    }
    observed: set[CodeType] = set()
    for name, desc in vars(cls).items():
        if isinstance(desc, (staticmethod, classmethod)):
            desc = desc.__func__
        for fn in (desc.fget, desc.fset, desc.fdel) if isinstance(desc, property) else (desc,):
            if not isinstance(fn, FunctionType):
                continue
            code, origin = fn.__code__, Path(fn.__code__.co_filename)
            if origin.is_absolute() and origin.resolve() == path:
                if code.co_name != name or fn.__globals__ is not vars(module):
                    return False
                observed.add(code)
    return observed == expected


def _module_identity_matches(
    root: Path, materials: Mapping[str, bytes], name: str, module: ModuleType
) -> bool:
    """Check a loaded module's source path, blob bytes, and owned functions."""
    parts = name.split(".")
    if (name != "aiflow" and not name.startswith("aiflow.")) or any(
        not p.isidentifier() for p in parts
    ):
        return False
    prefix = "/".join(("src", *parts))
    try:
        if not isinstance(module.__file__, str):
            return False
        path = Path(module.__file__).resolve(strict=True)
        matches = [
            c
            for c in (prefix + ".py", prefix + "/__init__.py")
            if c in materials and (root / c).resolve(strict=True) == path
        ]
        if (
            len(matches) != 1
            or module.__name__ != name
            or not material_file_matches(root, matches[0], materials[matches[0]])
        ):
            return False
        code = compile(materials[matches[0]], str(path), "exec", dont_inherit=True)
        for body in code.co_consts:
            if isinstance(body, CodeType) and not body.co_flags & CO_NEWLOCALS:
                cls = vars(module).get(body.co_name)
                if (
                    not isinstance(cls, type)
                    or cls.__module__ != name
                    or cls.__qualname__ != body.co_qualname
                    or not _class_methods_match(cls, body, path, module)
                ):
                    return False
        for member in vars(module).values():
            if isinstance(member, FunctionType) and member.__module__ == name:
                wrapped = getattr(member, "__wrapped__", None)
                if (
                    isinstance(wrapped, FunctionType)
                    and member.__code__ is contextlib.contextmanager(wrapped).__code__
                ):
                    if (
                        member.__globals__ is not vars(contextlib)
                        or member.__closure__ is None
                        or len(member.__closure__) != 1
                        or member.__closure__[0].cell_contents is not wrapped
                        or wrapped.__module__ != name
                    ):
                        return False
                    member = wrapped
                if (
                    Path(member.__code__.co_filename).resolve(strict=True) != path
                    or member.__code__ not in code.co_consts
                ):
                    return False
        return True
    except (OSError, AttributeError, SyntaxError, TypeError, ValueError):
        return False


def loaded_engine_matches(root: Path, materials: Mapping[str, bytes]) -> bool:
    """Fail closed if any loaded AI Flow module is not the bound subject copy."""
    mods = [
        (n, m) for n, m in tuple(sys.modules.items()) if n == "aiflow" or n.startswith("aiflow.")
    ]
    return any(n == "aiflow" for n, _ in mods) and all(
        isinstance(m, ModuleType) and _module_identity_matches(root, materials, n, m)
        for n, m in mods
    )
