"""Shared helpers for repository test suites."""

from __future__ import annotations

import atexit
import hashlib
import os
import stat
import subprocess
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path

_OWNED_TEMPDIRS_LOCK = threading.Lock()
_OWNED_TEMPDIRS: list[tuple[Path, Path, tuple[int, int] | None, tuple[int, int] | None]] = []


def _dir_identity(path: Path) -> tuple[int, int] | None:
    """Return verified real-directory (st_dev, st_ino) via lstat, or None."""
    from aiflow.process_runner import is_reparse_or_link, stat_identity, win_long_path

    try:
        st = os.lstat(win_long_path(path))
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode) or is_reparse_or_link(st):
        return None
    return stat_identity(st)


def remove_test_tree(
    parent: Path,
    path: Path,
    *,
    parent_identity: tuple[int, int] | None = None,
    expected_identity: tuple[int, int] | None = None,
    attempts: int = 3,
) -> bool:
    """Remove a test-owned direct child directory via process_runner.remove_owned_tree."""
    from aiflow.process_runner import (
        is_reparse_or_link,
        remove_owned_tree,
        stat_identity,
        win_long_path,
    )

    p_id = parent_identity if parent_identity is not None else _dir_identity(parent)
    if p_id is None:
        return False
    if expected_identity is None:
        try:
            st = os.lstat(win_long_path(path))
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode) or is_reparse_or_link(st):
            return False
        c_id = stat_identity(st)
    else:
        c_id = expected_identity
    return remove_owned_tree(
        parent,
        path,
        parent_identity=p_id,
        expected_identity=c_id,
        attempts=attempts,
    )


def register_owned_tempdir(parent: Path, path: Path) -> Path:
    """Track a test-owned temporary directory for long-path/read-only-safe session cleanup."""
    parent_resolved = parent.resolve()
    path_resolved = path.resolve()
    entry = (
        parent_resolved,
        path_resolved,
        _dir_identity(parent_resolved),
        _dir_identity(path_resolved),
    )
    with _OWNED_TEMPDIRS_LOCK:
        _OWNED_TEMPDIRS.append(entry)
    return path


def cleanup_owned_tempdirs(*, force: bool = False) -> None:
    """Remove all tracked test-owned temporary directories."""
    if not force and os.environ.get("AIFLOW_KEEP_TEST_TEMP") == "1":
        return
    with _OWNED_TEMPDIRS_LOCK:
        items = list(reversed(_OWNED_TEMPDIRS))
        _OWNED_TEMPDIRS.clear()
    for parent, path, parent_id, expected_id in items:
        remove_test_tree(
            parent,
            path,
            parent_identity=parent_id,
            expected_identity=expected_id,
        )


atexit.register(cleanup_owned_tempdirs)


class OwnedTempDir:
    """Temporary directory with Windows long-path and read-only cleanup semantics."""

    def __init__(self, prefix: str, *, dir: Path | None = None, auto_cleanup: bool = True) -> None:
        base = dir.resolve() if dir is not None else Path(tempfile.gettempdir()).resolve()
        self.parent = base
        self.path = Path(tempfile.mkdtemp(prefix=prefix, dir=base)).resolve()
        self.name = str(self.path)
        self._parent_identity = _dir_identity(self.parent)
        self._expected_identity = _dir_identity(self.path)
        self._entry = (self.parent, self.path, self._parent_identity, self._expected_identity)
        if auto_cleanup:
            with _OWNED_TEMPDIRS_LOCK:
                _OWNED_TEMPDIRS.append(self._entry)

    def cleanup(self) -> None:
        with _OWNED_TEMPDIRS_LOCK:
            if self._entry in _OWNED_TEMPDIRS:
                _OWNED_TEMPDIRS.remove(self._entry)
        remove_test_tree(
            self.parent,
            self.path,
            parent_identity=self._parent_identity,
            expected_identity=self._expected_identity,
        )


def seed_tree_sha256(root: Path) -> str:
    """Digest every directory, file byte, and link count inside a shared module seed."""
    hasher = hashlib.sha256()
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix().encode("utf-8")
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise AssertionError(f"shared seed contains link: {path}")
        if stat.S_ISDIR(info.st_mode):
            hasher.update(b"D\0" + relative + b"\0")
        elif stat.S_ISREG(info.st_mode):
            assert info.st_nlink == 1, f"shared seed file has hardlink: {path}"
            hasher.update(b"F\0" + relative + b"\0" + path.read_bytes() + b"\0")
        else:
            raise AssertionError(f"unexpected seed entry: {path}")
    return hasher.hexdigest()


def run_git(
    root: Path,
    *args: str,
    check: bool = True,
    timeout: int = 20,
    env: Mapping[str, str] | None = None,
) -> str:
    """Run a git command in ``root`` and return stripped stdout."""
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
        timeout=timeout,
    )
    return result.stdout.strip()
