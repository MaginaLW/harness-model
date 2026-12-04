"""Safe, atomic local storage for AI Flow task records."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

import yaml

from aiflow.contracts import require_valid_contract
from aiflow.document_parsing import load_yaml_text
from aiflow.errors import AiflowError, ContractError, StorageError, require_that

TASK_ID_PATTERN = re.compile(r"^TASK-(?P<number>[0-9]{4,})$")
MAX_RESERVATION_ATTEMPTS = 10


def is_reparse_or_symlink(info: os.stat_result) -> bool:
    """Return whether an lstat entry is a symlink or Windows reparse point."""
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def canonical_json_bytes(value: object, *, allow_nan: bool = True) -> bytes:
    """Encode a JSON-compatible value canonically as UTF-8 bytes."""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=allow_nan
    ).encode("utf-8")


def canonical_sha256(value: object, *, allow_nan: bool = True) -> str:
    """Return the SHA-256 hex digest of canonical JSON bytes."""
    return hashlib.sha256(canonical_json_bytes(value, allow_nan=allow_nan)).hexdigest()


def read_utf8_text(
    path: Path,
    *,
    message: str,
    code: str,
    error_cls: type[AiflowError] = StorageError,
    details: Mapping[str, object] | None = None,
) -> str:
    """Read raw UTF-8 text from ``path`` or raise a structured domain error."""
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as error:
        raise error_cls(message, code=code, details=details) from error


def read_spec_text(
    repository_root: Path,
    task_id: str,
    *,
    message: str = "Could not read task specification",
    code: str = "SPECIFICATION_READ_FAILED",
) -> str:
    """Read UTF-8 task specification text or raise ``StorageError``."""
    return read_utf8_text(
        resolve_task_path(repository_root, task_id, "spec.md"), message=message, code=code
    )


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False


def _stor(cond: bool, msg: str, code: str) -> None:
    if not cond:
        raise StorageError(msg, code=code)


def task_root(repository_root: Path) -> Path:
    """Return the physical task root, rejecting repository-local symlink escapes."""
    repo = repository_root.resolve()
    root = (repo / ".ai" / "tasks").resolve()
    _stor(_is_within(root, repo), "Task root escapes the repository", "STORAGE_PATH_ESCAPE")
    return root


def validate_task_id(task_id: str) -> int:
    """Validate a canonical task ID and return its numeric component."""
    match = TASK_ID_PATTERN.fullmatch(task_id)
    if match is None:
        raise StorageError("Invalid task ID", code="STORAGE_INVALID_TASK_ID")
    return int(match.group("number"))


def resolve_task_path(
    repository_root: Path, task_id: str, relative_path: str | Path = Path()
) -> Path:
    """Resolve a path below one task without permitting lexical or symlink escape."""
    validate_task_id(task_id)
    rel = Path(relative_path)
    _stor(
        not rel.is_absolute() and ".." not in rel.parts,
        "Task subpath must be relative and cannot contain '..'",
        "STORAGE_PATH_ESCAPE",
    )
    root = task_root(repository_root)
    task_dir = (root / task_id).resolve()
    target = (task_dir / rel).resolve()
    _stor(
        _is_within(task_dir, root) and _is_within(target, task_dir),
        "Resolved task path escapes the task directory",
        "STORAGE_PATH_ESCAPE",
    )
    return target


def _mkdir_reserved_directory(path: Path) -> None:
    path.mkdir(exist_ok=False)


def reserve_task_id(
    repository_root: Path,
    *,
    max_attempts: int = MAX_RESERVATION_ATTEMPTS,
    reserved_numbers: Iterable[int] = (),
) -> str:
    """Atomically reserve the next task ID above local and ``reserved_numbers`` IDs."""
    reserved, root = tuple(reserved_numbers), task_root(repository_root)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise StorageError(
            "Could not create task root", code="STORAGE_ID_RESERVATION_FAILED"
        ) from error
    for _ in range(max_attempts):
        try:
            numbers = [
                int(m.group("number"))
                for entry in root.iterdir()
                if (m := TASK_ID_PATTERN.fullmatch(entry.name)) is not None
                and entry.is_dir()
                and not entry.is_symlink()
            ]
        except OSError as error:
            raise StorageError(
                "Could not scan existing task IDs", code="STORAGE_ID_RESERVATION_FAILED"
            ) from error
        tid = f"TASK-{max([*numbers, *reserved], default=0) + 1:04d}"
        try:
            _mkdir_reserved_directory(root / tid)
            return tid
        except FileExistsError:
            continue
        except OSError as error:
            raise StorageError(
                "Could not reserve task ID", code="STORAGE_ID_RESERVATION_FAILED"
            ) from error
    raise StorageError(
        "Could not reserve a unique task ID after concurrent updates",
        code="STORAGE_ID_RESERVATION_FAILED",
        details={"attempts": max_attempts},
    )


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", text=True
        )
        temporary = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except (OSError, TypeError, ValueError) as error:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
        raise StorageError(
            "Could not atomically write task document",
            code="STORAGE_WRITE_FAILED",
            details={"filename": target.name},
        ) from error


def atomic_write_text(target: Path, content: str) -> None:
    """Atomically replace a UTF-8 text document."""
    _atomic_write_text(target, content)


def atomic_write_json(target: Path, value: object) -> None:
    """Serialize and atomically replace a JSON document."""
    try:
        content = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    except (TypeError, ValueError) as error:
        raise StorageError(
            "Could not serialize JSON task document",
            code="STORAGE_WRITE_FAILED",
            details={"filename": target.name},
        ) from error
    _atomic_write_text(target, content)


def atomic_write_yaml(target: Path, value: object) -> None:
    """Serialize and atomically replace a YAML document."""
    try:
        content = yaml.safe_dump(value, allow_unicode=False, sort_keys=False)
    except yaml.YAMLError as error:
        raise StorageError(
            "Could not serialize YAML task document",
            code="STORAGE_WRITE_FAILED",
            details={"filename": target.name},
        ) from error
    _atomic_write_text(target, content)


def read_json_object(
    path: Path, *, message: str, code: str, error_cls: type[AiflowError] = StorageError
) -> dict[str, Any]:
    """Read and parse a JSON object from ``path`` or raise ``error_cls``."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise error_cls(message, code=code) from error
    if not isinstance(value, dict):
        raise error_cls(message, code=code)
    return value


def read_task_dict(
    repository_root: Path,
    task_id: str,
    relative_path: str | Path,
    *,
    yaml_doc: bool = False,
    contract_name: str | None = None,
    code: str = "STORAGE_PARSE_FAILED",
    message: str = "Task document must be an object",
    error_cls: type[AiflowError] = ContractError,
) -> dict[str, Any]:
    """Read a JSON or YAML task document and require a dict root."""
    reader = read_task_yaml if yaml_doc else read_task_json
    value = reader(repository_root, task_id, relative_path, contract_name=contract_name)
    if not isinstance(value, dict):
        raise error_cls(message, code=code)
    return value


def read_task_approvals(
    repository_root: Path, task_id: str, *, code: str = "APPROVAL_INVALID", missing_ok: bool = False
) -> list[dict[str, Any]]:
    """Read and validate the ``approvals.json`` list of approval contract objects."""
    if missing_ok and not resolve_task_path(repository_root, task_id, "approvals.json").is_file():
        return []
    raw = read_task_json(repository_root, task_id, "approvals.json")
    require_that(isinstance(raw, list), "Task approvals must be an array", code)
    assert isinstance(raw, list)
    for item in raw:
        require_that(isinstance(item, dict), "Task approval must be an object", code)
        require_valid_contract("approval", item)
    return [dict(item) for item in raw]


def _read_task_document(
    repository_root: Path,
    task_id: str,
    relative_path: str | Path,
    *,
    kind: str,
    contract_name: str | None,
) -> Any:
    path = resolve_task_path(repository_root, task_id, relative_path)
    text = read_utf8_text(
        path,
        message="Could not read task document",
        code="STORAGE_READ_FAILED",
        details={"filename": path.name},
    )
    try:
        value = json.loads(text) if kind == "JSON" else load_yaml_text(text)
    except (json.JSONDecodeError, yaml.YAMLError) as error:
        raise StorageError(
            f"Could not parse {kind} task document",
            code="STORAGE_PARSE_FAILED",
            details={"filename": path.name},
        ) from error
    if contract_name is not None:
        try:
            require_valid_contract(contract_name, value)
        except ContractError:
            raise
        except (KeyError, OSError, TypeError, ValueError) as error:
            raise ContractError(
                "Could not validate task document contract", code="CONTRACT_VALIDATION_FAILED"
            ) from error
    return value


def read_task_json(
    repository_root: Path,
    task_id: str,
    relative_path: str | Path,
    *,
    contract_name: str | None = None,
) -> Any:
    """Read JSON from a safe task path and immediately validate its contract."""
    return _read_task_document(
        repository_root, task_id, relative_path, kind="JSON", contract_name=contract_name
    )


def read_task_yaml(
    repository_root: Path,
    task_id: str,
    relative_path: str | Path,
    *,
    contract_name: str | None = None,
) -> Any:
    """Read YAML from a safe task path and immediately validate its contract."""
    return _read_task_document(
        repository_root, task_id, relative_path, kind="YAML", contract_name=contract_name
    )
