"""Narrow POSIX object operations and shared handle filesystem primitives.

Creation uses O_NOFOLLOW/O_CLOEXEC and directory file descriptors so existing
objects and symlinks are rejected, and identity publication uses atomic
non-replacing link + unlink + fsync.
"""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from aiflow.errors import AiflowError

_DIRECTORY = 0x10
_REPARSE = 0x400
_MAX_FILE_BYTES = 1024 * 1024
_CHUNK_BYTES = 64 * 1024
_REQUIRED_API = (
    "O_NOFOLLOW",
    "O_DIRECTORY",
    "O_CLOEXEC",
    "O_RDONLY",
    "O_RDWR",
    "O_CREAT",
    "O_EXCL",
    "open",
    "mkdir",
    "link",
    "unlink",
    "fstat",
    "fsync",
    "lseek",
    "read",
    "write",
    "close",
)


@dataclass
class OwnedHandle:
    """Ownership state tracked for an open initialization handle."""

    directory: bool
    writable: bool = False
    allow_rename: bool = False
    created: bool = False
    write_started: bool = False
    parent_fd: int | None = None
    name: str | None = None
    parent_path: Path | None = None
    owns_parent_fd: bool = False
    path: Path | None = None


def encode_absolute_path(path: Path, encoding: str, on_invalid: Callable[[], AiflowError]) -> bytes:
    """Validate an absolute path with no NULs and encode it."""
    if not isinstance(path, Path) or not path.is_absolute() or "\0" in str(path):
        raise on_invalid()
    try:
        return str(path).encode(encoding)
    except UnicodeError as error:
        raise on_invalid() from error


def encode_child_name(
    name: str,
    encoding: str,
    max_bytes: int,
    on_invalid: Callable[[], AiflowError],
    *,
    forbidden_chars: str = "/\\\0",
    extra_invalid: Callable[[str], bool] | None = None,
) -> bytes:
    """Validate a single relative child filename and encode it."""
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or any(ord(ch) < 32 or ch in forbidden_chars for ch in name)
        or (extra_invalid is not None and extra_invalid(name))
    ):
        raise on_invalid()
    try:
        encoded = name.encode(encoding)
    except UnicodeError as error:
        raise on_invalid() from error
    if len(encoded) > max_bytes:
        raise on_invalid()
    return encoded


class HandleFilesystem:
    """Shared validation and bounded chunk I/O for handle-based filesystems."""

    _platform_label: str
    _invalid_code: str
    _failed_code: str
    _encoding: str
    _max_name_bytes: int
    _forbidden_chars: str = "/\\\0"

    def __init__(self, api: Any) -> None:
        self._api = api
        self._handles: dict[int, OwnedHandle] = {}

    def _invalid(self) -> AiflowError:
        return AiflowError(
            f"Initialization {self._platform_label} operation has invalid input",
            code=self._invalid_code,
        )

    def _extra_invalid(self, name: str) -> bool:
        del name
        return False

    def _encode_abs(self, path: Path) -> bytes:
        return encode_absolute_path(path, self._encoding, self._invalid)

    def _encode_child(self, name: str) -> bytes:
        return encode_child_name(
            name,
            self._encoding,
            self._max_name_bytes,
            self._invalid,
            forbidden_chars=self._forbidden_chars,
            extra_invalid=self._extra_invalid,
        )

    def _owned(self, handle: int) -> OwnedHandle:
        if not isinstance(handle, int) or isinstance(handle, bool) or handle not in self._handles:
            raise self._invalid()
        return self._handles[handle]

    def _register_checked(
        self,
        handle: int,
        ownership: OwnedHandle,
        facts_fn: Callable[[int], tuple[dict[str, int], bool]],
    ) -> int:
        self._handles[handle] = ownership
        try:
            facts, regular_file = facts_fn(handle)
            if (
                facts["attributes"] & _REPARSE
                or bool(facts["attributes"] & _DIRECTORY) is not ownership.directory
                or (not ownership.directory and (not regular_file or facts["links"] != 1))
            ):
                raise self._invalid()
        except AiflowError:
            self.close(handle)
            raise
        return handle

    def _seek_start(self, handle: int) -> None:
        raise NotImplementedError

    def _read_chunk(self, handle: int, amount: int) -> bytes:
        raise NotImplementedError

    def _write_chunk(self, handle: int, chunk: bytes) -> None:
        raise NotImplementedError

    def close(self, handle: int) -> None:
        raise NotImplementedError

    def read(self, handle: int, limit: int) -> bytes:
        """Read at most ``limit`` bytes from an owned file handle."""
        if (
            self._owned(handle).directory
            or not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 0 <= limit <= _MAX_FILE_BYTES
        ):
            raise self._invalid()
        self._seek_start(handle)
        data = bytearray()
        while len(data) <= limit:
            chunk = self._read_chunk(handle, min(_CHUNK_BYTES, limit + 1 - len(data)))
            if not chunk:
                return bytes(data)
            data.extend(chunk)
        raise self._invalid()

    def write(self, handle: int, data: bytes) -> None:
        """Write ``data`` once to a newly created writable file handle."""
        ownership = self._owned(handle)
        if (
            ownership.directory
            or not ownership.created
            or not ownership.writable
            or ownership.write_started
            or not isinstance(data, bytes)
            or len(data) > _MAX_FILE_BYTES
        ):
            raise self._invalid()
        ownership.write_started = True
        self._seek_start(handle)
        for offset in range(0, len(data), _CHUNK_BYTES):
            self._write_chunk(handle, data[offset : offset + _CHUNK_BYTES])


class PosixFilesystem(HandleFilesystem):
    """Only initialization's fixed handle operations, with an injectable flat POSIX API."""

    _platform_label = "POSIX"
    _invalid_code = "INITIALIZATION_POSIX_INVALID"
    _failed_code = "INITIALIZATION_POSIX_FAILED"
    _encoding = "utf-8"
    _max_name_bytes = 255

    def _extra_invalid(self, name: str) -> bool:
        return any(ord(c) == 127 for c in name)

    def _abs_name(self, path: Path) -> str:
        self._encode_abs(path)
        return str(path)

    def _child_name(self, name: str) -> str:
        self._encode_child(name)
        return name

    def __init__(self, api: Any = None) -> None:
        if api is None:
            if (
                os.name != "posix"
                or sys.implementation.name != "cpython"
                or sys.version_info < (3, 11)
            ):
                raise AiflowError(
                    "Initialization requires POSIX and CPython >= 3.11",
                    code="INITIALIZATION_UNSUPPORTED",
                )
            resolved = {name: getattr(os, name, None) for name in _REQUIRED_API}
            resolved["fstatvfs"] = getattr(os, "fstatvfs", None)
            api = SimpleNamespace(**resolved)
        for name in _REQUIRED_API:
            if getattr(api, name, None) is None:
                raise AiflowError(
                    "Initialization POSIX APIs are unavailable", code="INITIALIZATION_UNSUPPORTED"
                )
        super().__init__(api)

    def _failed(self, operation: str, error: OSError | None = None) -> AiflowError:
        details: dict[str, Any] = {"operation": operation}
        if error is not None and error.errno is not None:
            details["errno"] = error.errno
        return AiflowError(
            "Initialization POSIX operation failed", code=self._failed_code, details=details
        )

    def _stat(self, fd: int) -> tuple[dict[str, int], int]:
        try:
            st = self._api.fstat(fd)
        except OSError as error:
            raise self._failed("fstat", error) from error
        mode = int(st.st_mode)
        attrs = (_DIRECTORY if stat.S_ISDIR(mode) else 0) | (_REPARSE if stat.S_ISLNK(mode) else 0)
        return {
            "volume": int(st.st_dev),
            "file_id": int(st.st_ino),
            "links": int(st.st_nlink),
            "attributes": attrs,
            "size": int(st.st_size),
        }, mode

    def _open_raw(
        self,
        path: str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
        create: bool = False,
    ) -> int:
        args: tuple[Any, ...] = (path, flags, mode) if create else (path, flags)
        kwargs = {"dir_fd": dir_fd} if dir_fd is not None else {}
        try:
            fd = self._api.open(*args, **kwargs)
        except OSError as error:
            raise self._failed("open", error) from error
        if not isinstance(fd, int) or isinstance(fd, bool) or fd < 0 or fd in self._handles:
            raise self._failed("open")
        return fd

    def _close_raw(self, fd: int) -> None:
        try:
            self._api.close(fd)
        except OSError:
            pass

    def _register(self, fd: int, ownership: OwnedHandle) -> int:
        def facts_fn(handle: int) -> tuple[dict[str, int], bool]:
            facts, mode = self._stat(handle)
            return facts, stat.S_ISREG(mode)

        return self._register_checked(fd, ownership, facts_fn)

    def _dir_flags(self) -> int:
        return int(
            self._api.O_RDONLY | self._api.O_DIRECTORY | self._api.O_NOFOLLOW | self._api.O_CLOEXEC
        )

    def _pin_ancestor(self, path: Path) -> int:
        return self.open_directory(path)

    def open_directory(self, path: Path, *, share_write: bool = False) -> int:
        del share_write
        return self._register(
            self._open_raw(self._abs_name(path), self._dir_flags()),
            OwnedHandle(directory=True, path=path),
        )

    def open_file(self, path: Path, *, writable: bool = False, allow_rename: bool = False) -> int:
        text = self._abs_name(path)
        flags = (
            (self._api.O_RDWR if writable else self._api.O_RDONLY)
            | self._api.O_NOFOLLOW
            | self._api.O_CLOEXEC
        )
        if not allow_rename:
            return self._register(
                self._open_raw(text, flags), OwnedHandle(directory=False, writable=writable)
            )
        child = self._child_name(path.name)
        parent_fd = self._open_raw(self._abs_name(path.parent), self._dir_flags())
        try:
            parent_mode = int(self._api.fstat(parent_fd).st_mode)
        except OSError as error:
            self._close_raw(parent_fd)
            raise self._failed("fstat", error) from error
        if stat.S_ISLNK(parent_mode) or not stat.S_ISDIR(parent_mode):
            self._close_raw(parent_fd)
            raise self._invalid()
        try:
            fd = self._open_raw(child, flags, dir_fd=parent_fd)
        except AiflowError:
            self._close_raw(parent_fd)
            raise
        return self._register(
            fd,
            OwnedHandle(
                directory=False,
                writable=writable,
                allow_rename=True,
                parent_fd=parent_fd,
                name=child,
                parent_path=path.parent,
                owns_parent_fd=True,
            ),
        )

    def create_directory(self, parent_handle: int, name: str, *, share_write: bool = False) -> int:
        del share_write
        parent = self._owned(parent_handle)
        if not parent.directory:
            raise self._invalid()
        child = self._child_name(name)
        try:
            self._api.mkdir(child, 0o755, dir_fd=parent_handle)
        except OSError as error:
            raise self._failed("mkdir", error) from error
        fd = self._open_raw(child, self._dir_flags(), dir_fd=parent_handle)
        return self._register(
            fd,
            OwnedHandle(
                directory=True, created=True, path=parent.path / child if parent.path else None
            ),
        )

    def create_file(self, parent_handle: int, name: str, *, allow_rename: bool = False) -> int:
        parent = self._owned(parent_handle)
        if not parent.directory:
            raise self._invalid()
        child = self._child_name(name)
        flags = (
            self._api.O_CREAT
            | self._api.O_EXCL
            | self._api.O_RDWR
            | self._api.O_NOFOLLOW
            | self._api.O_CLOEXEC
        )
        fd = self._open_raw(child, flags, 0o644, dir_fd=parent_handle, create=True)
        return self._register(
            fd,
            OwnedHandle(
                directory=False,
                writable=True,
                allow_rename=allow_rename,
                created=True,
                parent_fd=parent_handle if allow_rename else None,
                name=child if allow_rename else None,
                parent_path=parent.path if allow_rename else None,
            ),
        )

    def _seek_start(self, handle: int) -> None:
        try:
            self._api.lseek(handle, 0, 0)
        except OSError as error:
            raise self._failed("lseek", error) from error

    def _read_chunk(self, handle: int, amount: int) -> bytes:
        try:
            chunk = self._api.read(handle, amount)
        except OSError as error:
            raise self._failed("read", error) from error
        if not isinstance(chunk, bytes) or len(chunk) > amount:
            raise self._failed("read")
        return chunk

    def _write_chunk(self, handle: int, chunk: bytes) -> None:
        try:
            written = self._api.write(handle, chunk)
        except OSError as error:
            raise self._failed("write", error) from error
        if not isinstance(written, int) or isinstance(written, bool) or written != len(chunk):
            raise self._failed("write")

    def flush(self, handle: int) -> None:
        self._owned(handle)
        try:
            self._api.fsync(handle)
        except OSError as error:
            raise self._failed("fsync", error) from error

    def identity(self, handle: int) -> dict[str, int]:
        self._owned(handle)
        return self._stat(handle)[0]

    def volume(self, handle: int) -> dict[str, str | int]:
        self._owned(handle)
        fstatvfs = getattr(self._api, "fstatvfs", None)
        if fstatvfs is None:
            return {"filesystem": "POSIX", "flags": 0, "max_component": 255}
        try:
            stats = fstatvfs(handle)
        except OSError as error:
            raise self._failed("fstatvfs", error) from error
        return {
            "filesystem": "POSIX",
            "flags": int(stats.f_flag),
            "max_component": int(stats.f_namemax),
        }

    def rename_no_replace(self, handle: int, target: Path) -> None:
        ownership = self._owned(handle)
        if not ownership.allow_rename or ownership.parent_fd is None or ownership.name is None:
            raise self._invalid()
        self._abs_name(target)
        target_name = self._child_name(target.name)
        if ownership.parent_path is not None and target.parent != ownership.parent_path:
            raise self._invalid()
        if not ownership.owns_parent_fd:
            self._owned(ownership.parent_fd)
        before = self.identity(handle)
        parent_fd, pending_name = ownership.parent_fd, ownership.name
        try:
            self._api.link(pending_name, target_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except OSError as error:
            raise self._failed("link", error) from error
        try:
            self._api.unlink(pending_name, dir_fd=parent_fd)
        except OSError as error:
            raise self._failed("unlink", error) from error
        try:
            self._api.fsync(parent_fd)
        except OSError as error:
            raise self._failed("fsync", error) from error
        ownership.name = target_name
        after = self.identity(handle)
        if (after["volume"], after["file_id"]) != (before["volume"], before["file_id"]) or after[
            "links"
        ] != 1:
            raise self._failed("rename_no_replace")

    def close(self, handle: int) -> None:
        ownership = self._owned(handle)
        first_error: OSError | None = None
        try:
            self._api.close(handle)
        except OSError as error:
            first_error = error
        if ownership.owns_parent_fd and ownership.parent_fd is not None:
            try:
                self._api.close(ownership.parent_fd)
            except OSError as error:
                first_error = first_error or error
            ownership.owns_parent_fd, ownership.parent_fd = False, None
        if first_error is not None:
            raise self._failed("close", first_error) from first_error
        del self._handles[handle]
