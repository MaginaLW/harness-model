"""Test-only portable filesystem harness used outside host-native handle tests."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from aiflow.errors import AiflowError
from tests._support import run_git


def fixture_git(root: Path, *arguments: str) -> str:
    """Run git in a test fixture with isolated config and fsmonitor disabled."""
    return run_git(root, *arguments, timeout=15)


def snapshot_tree(root: Path) -> dict[str, tuple[object, ...]]:
    """Observe all fixture bytes and directory entries without following links."""
    result: dict[str, tuple[object, ...]] = {}
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in (*dirs, *files):
            path = Path(directory) / name
            info, rel = path.lstat(), path.relative_to(root).as_posix()
            if stat.S_ISLNK(info.st_mode):
                result[rel] = ("link", os.readlink(path))
            elif path.is_dir():
                result[rel] = ("directory", info.st_dev, info.st_ino)
            else:
                result[rel] = (
                    "file",
                    info.st_dev,
                    info.st_ino,
                    info.st_mtime_ns,
                    path.read_bytes(),
                )
    return result


class PortableFilesystem:
    """Use fixture files and the public helper API without a host-platform branch."""

    instances: list[PortableFilesystem] = []

    def __init__(self, api=None) -> None:
        self.handles: dict[int, dict] = {}
        self.next_handle = 1000
        self.instances.append(self)

    def _error(self, operation: str) -> AiflowError:
        return AiflowError(f"Portable fixture operation failed: {operation}")

    def _path(self, parent: int, name: str) -> Path:
        if not isinstance(name, str) or name in {"", ".", ".."} or any(c in name for c in "/\\:\0"):
            raise self._error("relative name")
        return self.handles[parent]["path"] / name

    def _hold(self, path: Path, *, directory: bool, create: bool = False) -> int:
        try:
            if path.is_symlink():
                raise self._error("link")
            if directory and not path.is_dir():
                raise self._error("directory")
            if not directory and not create and not stat.S_ISREG(path.lstat().st_mode):
                raise self._error("regular file")
            stream = None if directory else path.open("x+b" if create else "rb")
        except OSError as error:
            raise self._error("open") from error
        handle = self.next_handle
        self.next_handle += 1
        self.handles[handle] = {"path": path, "directory": directory, "stream": stream}
        return handle

    def open_directory(self, path: Path, *, share_write: bool = False) -> int:
        return self._hold(Path(path), directory=True)

    def _pin_ancestor(self, path: Path) -> int:
        return self.open_directory(path, share_write=True)

    def create_directory(self, parent_handle: int, name: str, *, share_write: bool = False) -> int:
        path = self._path(parent_handle, name)
        try:
            path.mkdir()
        except OSError as error:
            raise self._error("create directory") from error
        return self._hold(path, directory=True)

    def open_file(self, path: Path, *, writable: bool = False, allow_rename: bool = False) -> int:
        return self._hold(Path(path), directory=False)

    def create_file(self, parent_handle: int, name: str, *, allow_rename: bool = False) -> int:
        return self._hold(self._path(parent_handle, name), directory=False, create=True)

    def read(self, handle: int, limit: int) -> bytes:
        if type(limit) is not int or limit < 0:
            raise self._error("read bound")
        stream = self.handles[handle]["stream"]
        stream.seek(0)
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise self._error("read bound")
        return data

    def write(self, handle: int, data: bytes) -> None:
        if self.handles[handle]["stream"].write(data) != len(data):
            raise self._error("partial write")

    def flush(self, handle: int) -> None:
        stream = self.handles[handle]["stream"]
        if stream is not None:
            stream.flush()
            os.fsync(stream.fileno())

    def identity(self, handle: int) -> dict:
        rec = self.handles[handle]
        stream = rec["stream"]
        if stream is not None:
            stream.flush()
        info = rec["path"].lstat() if stream is None else os.fstat(stream.fileno())
        return {
            "volume": info.st_dev,
            "file_id": info.st_ino,
            "links": 1 if rec["directory"] else info.st_nlink,
            "attributes": 0x10 if rec["directory"] else 0x80,
            "size": 0 if rec["directory"] else info.st_size,
        }

    def volume(self, handle: int) -> dict:
        return {"filesystem": "NTFS", "flags": 0, "max_component": 255}

    def rename_no_replace(self, handle: int, target: Path) -> None:
        rec = self.handles[handle]
        rec["stream"].close()
        try:
            os.link(rec["path"], target)
            rec["path"].unlink()
        except OSError as error:
            rec["stream"] = rec["path"].open("rb")
            raise self._error("no-replace rename") from error
        rec["path"] = Path(target)
        rec["stream"] = rec["path"].open("rb")

    def close(self, handle: int) -> None:
        rec = self.handles.pop(handle)
        if rec["stream"] is not None:
            rec["stream"].close()
