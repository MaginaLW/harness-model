"""Shared helpers for repository test suites."""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import os
import stat
import subprocess
import tempfile
import threading
import warnings
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class _OwnedTempEntry:
    parent: Path
    path: Path
    parent_identity: tuple[int, int]
    expected_identity: tuple[int, int]
    on_cleanup: Callable[[], None] | None = None


_OWNED_TEMPDIRS_LOCK = threading.Lock()
_OWNED_TEMPDIRS: list[_OwnedTempEntry] = []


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


def _entry_still_owned(entry: _OwnedTempEntry) -> bool:
    """Return True only when entry still exists with the exact verified parent/child identities."""
    from aiflow.process_runner import verify_owned_child_dir

    checked = verify_owned_child_dir(
        entry.parent,
        entry.path,
        parent_identity=entry.parent_identity,
        expected_identity=entry.expected_identity,
    )
    return checked is not None and checked[0] != "absent"


def remove_test_tree(
    parent: Path,
    path: Path,
    *,
    parent_identity: tuple[int, int],
    expected_identity: tuple[int, int],
    attempts: int = 3,
) -> bool:
    """Remove a verified, identity-pinned direct child directory via remove_owned_tree."""
    from aiflow.process_runner import remove_owned_tree

    return remove_owned_tree(
        parent,
        path,
        parent_identity=parent_identity,
        expected_identity=expected_identity,
        attempts=attempts,
    )


def cleanup_owned_tempdirs(*, force: bool = False, warn_remaining: bool = False) -> bool:
    """Remove all tracked test-owned temporary directories, retaining failed owned entries."""
    if not force and os.environ.get("AIFLOW_KEEP_TEST_TEMP") == "1":
        return True
    with _OWNED_TEMPDIRS_LOCK:
        items = list(reversed(_OWNED_TEMPDIRS))
        _OWNED_TEMPDIRS.clear()
    remaining: list[_OwnedTempEntry] = []
    for entry in items:
        if entry.on_cleanup is not None:
            with contextlib.suppress(Exception):
                entry.on_cleanup()
        ok = remove_test_tree(
            entry.parent,
            entry.path,
            parent_identity=entry.parent_identity,
            expected_identity=entry.expected_identity,
        )
        if not ok and _entry_still_owned(entry):
            remaining.append(entry)
    if remaining:
        with _OWNED_TEMPDIRS_LOCK:
            _OWNED_TEMPDIRS.extend(reversed(remaining))
        if warn_remaining:
            paths = ", ".join(str(entry.path) for entry in remaining)
            warnings.warn(
                f"Owned test temporary directories could not be removed: {paths}",
                ResourceWarning,
                stacklevel=2,
            )
        return False
    return True


def _atexit_cleanup_owned_tempdirs() -> None:
    cleanup_owned_tempdirs(warn_remaining=True)


atexit.register(_atexit_cleanup_owned_tempdirs)


class OwnedTempDir:
    """Temporary directory with Windows long-path and read-only cleanup semantics."""

    def __init__(
        self,
        prefix: str,
        *,
        dir: Path | None = None,
        auto_cleanup: bool = True,
        on_cleanup: Callable[[], None] | None = None,
    ) -> None:
        base = dir.resolve() if dir is not None else Path(tempfile.gettempdir()).resolve()
        parent_id = _dir_identity(base)
        if parent_id is None:
            raise OSError(f"Temporary directory parent is not a verified directory: {base}")
        created = Path(tempfile.mkdtemp(prefix=prefix, dir=base))
        expected_id = _dir_identity(created)
        if expected_id is None:
            raise OSError(f"Created temporary directory failed identity check: {created}")
        self.parent = base
        self.path = created
        self.name = str(created)
        self.parent_identity = parent_id
        self.expected_identity = expected_id
        self._auto_cleanup = auto_cleanup
        self._entry = _OwnedTempEntry(base, created, parent_id, expected_id, on_cleanup)
        if auto_cleanup:
            with _OWNED_TEMPDIRS_LOCK:
                _OWNED_TEMPDIRS.append(self._entry)

    def is_still_owned(self) -> bool:
        return _entry_still_owned(self._entry)

    def cleanup(self, *, force: bool = True) -> bool:
        if not force and os.environ.get("AIFLOW_KEEP_TEST_TEMP") == "1":
            return False
        if self._entry.on_cleanup is not None:
            with contextlib.suppress(Exception):
                self._entry.on_cleanup()
        ok = remove_test_tree(
            self.parent,
            self.path,
            parent_identity=self.parent_identity,
            expected_identity=self.expected_identity,
        )
        still_owned = False if ok else _entry_still_owned(self._entry)
        with _OWNED_TEMPDIRS_LOCK:
            if not still_owned and self._entry in _OWNED_TEMPDIRS:
                _OWNED_TEMPDIRS.remove(self._entry)
            elif still_owned and self._auto_cleanup and self._entry not in _OWNED_TEMPDIRS:
                _OWNED_TEMPDIRS.append(self._entry)
        return ok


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
