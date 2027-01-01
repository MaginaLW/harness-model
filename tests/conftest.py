"""Fixtures shared by aiflow command-line tests."""

from __future__ import annotations

import atexit
import contextlib
import ctypes as c
import os
import stat
import subprocess
import sys
import tempfile
import warnings
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPOSITORY_ROOT / "src"


class _OwnedBaseTemp:
    __slots__ = ("parent", "path", "parent_identity", "expected_identity")

    def __init__(
        self,
        parent: Path,
        path: Path,
        parent_identity: tuple[int, int],
        expected_identity: tuple[int, int],
    ) -> None:
        self.parent = parent
        self.path = path
        self.parent_identity = parent_identity
        self.expected_identity = expected_identity


_OWNED_BASETEMP = pytest.StashKey[_OwnedBaseTemp]()
_PENDING_BASETEMP_RETRIES: list[_OwnedBaseTemp] = []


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


def _basetemp_still_owned(entry: _OwnedBaseTemp) -> bool:
    from aiflow.process_runner import verify_owned_child_dir

    checked = verify_owned_child_dir(
        entry.parent,
        entry.path,
        parent_identity=entry.parent_identity,
        expected_identity=entry.expected_identity,
    )
    return checked is not None and checked[0] != "absent"


def _unlock_internal_readonly_hardlinks_windows(entry: _OwnedBaseTemp) -> bool:
    """Clear READONLY only on files whose every NTFS hardlink is pinned strictly inside entry."""
    if os.name != "nt":
        return False
    from aiflow.process_runner import (
        is_reparse_or_link,
        pin_existing_dir,
        stat_identity,
        verify_owned_child_dir,
        win_handle_identity,
        win_long_path,
    )

    if (
        verify_owned_child_dir(
            entry.parent,
            entry.path,
            parent_identity=entry.parent_identity,
            expected_identity=entry.expected_identity,
        )
        is None
    ):
        return False
    try:
        parent_pin = pin_existing_dir(entry.parent)
    except OSError:
        return False
    try:
        if parent_pin.identity != entry.parent_identity:
            return False
        try:
            root_pin = pin_existing_dir(entry.path)
        except OSError:
            return False
        try:
            if root_pin.identity != entry.expected_identity:
                return False
            return _unlock_pinned_tree_internal_hardlinks_windows(
                entry,
                is_reparse_or_link=is_reparse_or_link,
                pin_existing_dir=pin_existing_dir,
                stat_identity=stat_identity,
                win_handle_identity=win_handle_identity,
                win_long_path=win_long_path,
            )
        finally:
            root_pin.close()
    finally:
        parent_pin.close()


def _unlock_pinned_tree_internal_hardlinks_windows(
    entry: _OwnedBaseTemp,
    *,
    is_reparse_or_link: Callable[[os.stat_result], bool],
    pin_existing_dir: Callable[[Path], object],
    stat_identity: Callable[[os.stat_result], tuple[int, int]],
    win_handle_identity: Callable[[int], tuple[int, int]],
    win_long_path: Callable[[Path | str], str],
) -> bool:
    class _FileTime(c.Structure):
        _fields_ = [("lo", c.c_uint32), ("hi", c.c_uint32)]

    class _ByHandleFileInfo(c.Structure):
        _fields_ = [
            ("attrs", c.c_uint32),
            ("ctime", _FileTime),
            ("atime", _FileTime),
            ("mtime", _FileTime),
            ("vol_sn", c.c_uint32),
            ("size_hi", c.c_uint32),
            ("size_lo", c.c_uint32),
            ("links", c.c_uint32),
            ("idx_hi", c.c_uint32),
            ("idx_lo", c.c_uint32),
        ]

    class _FileBasicInfo(c.Structure):
        _fields_ = [
            ("ctime", c.c_int64),
            ("atime", c.c_int64),
            ("mtime", c.c_int64),
            ("change", c.c_int64),
            ("attrs", c.c_uint32),
            ("_pad", c.c_uint32),
        ]

    kernel32 = c.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        c.c_wchar_p,
        c.c_uint32,
        c.c_uint32,
        c.c_void_p,
        c.c_uint32,
        c.c_uint32,
        c.c_void_p,
    ]
    kernel32.CreateFileW.restype = c.c_void_p
    kernel32.GetFileInformationByHandle.argtypes = [c.c_void_p, c.c_void_p]
    kernel32.GetFileInformationByHandle.restype = c.c_int
    kernel32.SetFileInformationByHandle.argtypes = [
        c.c_void_p,
        c.c_int,
        c.c_void_p,
        c.c_uint32,
    ]
    kernel32.SetFileInformationByHandle.restype = c.c_int
    kernel32.CloseHandle.argtypes = [c.c_void_p]
    kernel32.CloseHandle.restype = c.c_int
    invalid_handle = c.c_void_p(-1).value

    root_lp = win_long_path(entry.path)
    # Phase 1: walk while pinning each visited directory; record full ancestor chain per link.
    # Each link record is (file_lp, parent_dir_id, filename_norm, ancestor_chain).
    # ancestor_chain is a tuple of (dir_lp, dir_id) starting below entry.path through direct parent.
    groups: dict[
        tuple[int, int],
        tuple[int, list[tuple[str, tuple[int, int], str, tuple[tuple[str, tuple[int, int]], ...]]]],
    ] = {}
    seen_entries: dict[tuple[int, int], set[tuple[tuple[int, int], str]]] = defaultdict(set)
    visited_dirs: set[tuple[int, int]] = {entry.expected_identity}
    stack: list[tuple[str, tuple[int, int], tuple[tuple[str, tuple[int, int]], ...]]] = [
        (root_lp, entry.expected_identity, ())
    ]
    while stack:
        cur_lp, cur_id, chain = stack.pop()
        cur_pin: object | None = None
        try:
            if cur_id != entry.expected_identity:
                cur_pin = pin_existing_dir(Path(cur_lp))
                if getattr(cur_pin, "identity", None) != cur_id:
                    continue
            with os.scandir(cur_lp) as it:
                names = [e.name for e in it]
            for name in names:
                child_lp = os.path.join(cur_lp, name)
                try:
                    st = os.lstat(child_lp)
                except OSError:
                    continue
                if is_reparse_or_link(st):
                    continue
                ident = stat_identity(st)
                if stat.S_ISDIR(st.st_mode):
                    if ident not in visited_dirs:
                        visited_dirs.add(ident)
                        stack.append((child_lp, ident, (*chain, (child_lp, ident))))
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                attrs = getattr(st, "st_file_attributes", 0)
                if (attrs & 0x1) and st.st_nlink > 1:
                    entry_key = (cur_id, os.path.normcase(name))
                    if entry_key not in seen_entries[ident]:
                        seen_entries[ident].add(entry_key)
                        expected_nlink, links = groups.get(ident, (int(st.st_nlink), []))
                        links.append((child_lp, cur_id, name, chain))
                        groups[ident] = (max(expected_nlink, int(st.st_nlink)), links)
        except OSError:
            continue
        finally:
            if cur_pin is not None:
                close_fn = getattr(cur_pin, "close", None)
                if callable(close_fn):
                    close_fn()

    # Phase 2: per candidate group, simultaneously pin all ancestor dirs + all link handles
    # (without FILE_SHARE_DELETE) and re-verify every link before clearing READONLY.
    unlocked_any = False
    for ident, (expected_nlink, links) in groups.items():
        if len(links) != expected_nlink:
            continue
        dir_handles: dict[str, int] = {}
        file_handles: list[int] = []
        try:
            # Pin every ancestor directory along every link's chain (top-down under root_pin)
            ancestors_ok = True
            for _file_lp, _p_id, _name, chain in links:
                prev_lp = root_lp
                for anc_lp, anc_id in chain:
                    if os.path.normcase(os.path.dirname(anc_lp)) != os.path.normcase(prev_lp):
                        ancestors_ok = False
                        break
                    anc_key = os.path.normcase(anc_lp)
                    if anc_key not in dir_handles:
                        dh = kernel32.CreateFileW(
                            anc_lp,
                            0x00000081,  # FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES
                            0x00000003,  # FILE_SHARE_READ | FILE_SHARE_WRITE (no delete/rename)
                            None,
                            3,  # OPEN_EXISTING
                            0x02200000,  # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT
                            None,
                        )
                        if not dh or dh == invalid_handle:
                            ancestors_ok = False
                            break
                        dir_handles[anc_key] = dh
                        dbhfi = _ByHandleFileInfo()
                        try:
                            dst = os.lstat(anc_lp)
                        except OSError:
                            ancestors_ok = False
                            break
                        if (
                            not kernel32.GetFileInformationByHandle(dh, c.byref(dbhfi))
                            or not (int(dbhfi.attrs) & 0x10)
                            or bool(int(dbhfi.attrs) & 0x400)
                            or win_handle_identity(dh) != anc_id
                            or not stat.S_ISDIR(dst.st_mode)
                            or is_reparse_or_link(dst)
                            or stat_identity(dst) != anc_id
                        ):
                            ancestors_ok = False
                            break
                    prev_lp = anc_lp
                if not ancestors_ok:
                    break
            if not ancestors_ok:
                continue

            # Open and hold every link in the group simultaneously (no delete/rename share)
            links_ok = True
            for idx, (file_lp, parent_id, name, chain) in enumerate(links):
                expected_parent_lp = chain[-1][0] if chain else root_lp
                if os.path.normcase(os.path.dirname(file_lp)) != os.path.normcase(
                    expected_parent_lp
                ):
                    links_ok = False
                    break
                fh = kernel32.CreateFileW(
                    file_lp,
                    0x00000181 if idx == 0 else 0x00000081,  # FILE_READ_DATA + attrs
                    0x00000003,  # FILE_SHARE_READ | FILE_SHARE_WRITE (no delete/rename)
                    None,
                    3,  # OPEN_EXISTING
                    0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
                    None,
                )
                if not fh or fh == invalid_handle:
                    links_ok = False
                    break
                file_handles.append(fh)
                bhfi = _ByHandleFileInfo()
                try:
                    fst = os.lstat(file_lp)
                    pst = os.lstat(expected_parent_lp)
                except OSError:
                    links_ok = False
                    break
                if (
                    not kernel32.GetFileInformationByHandle(fh, c.byref(bhfi))
                    or bool(int(bhfi.attrs) & 0x410)  # DIRECTORY | REPARSE_POINT
                    or not (int(bhfi.attrs) & 0x1)  # READONLY
                    or int(bhfi.links) != len(links)
                    or win_handle_identity(fh) != ident
                    or not stat.S_ISREG(fst.st_mode)
                    or is_reparse_or_link(fst)
                    or stat_identity(fst) != ident
                    or stat_identity(pst) != parent_id
                    or os.path.basename(file_lp) != name
                ):
                    links_ok = False
                    break
            if not links_ok or len(file_handles) != len(links):
                continue
            final_bhfi = _ByHandleFileInfo()
            if (
                not kernel32.GetFileInformationByHandle(file_handles[0], c.byref(final_bhfi))
                or int(final_bhfi.links) != len(links)
                or win_handle_identity(file_handles[0]) != ident
            ):
                continue

            # All ancestor dirs and all hardlinks are simultaneously pinned and verified internal.
            fbi = _FileBasicInfo()
            new_attrs = int(final_bhfi.attrs) & ~0x1
            fbi.attrs = new_attrs if new_attrs else 0x80
            if kernel32.SetFileInformationByHandle(file_handles[0], 0, c.byref(fbi), c.sizeof(fbi)):
                unlocked_any = True
        except OSError:
            continue
        finally:
            for fh in file_handles:
                with contextlib.suppress(OSError):
                    kernel32.CloseHandle(fh)
            for dh in dir_handles.values():
                with contextlib.suppress(OSError):
                    kernel32.CloseHandle(dh)
    return unlocked_any


def _remove_owned_basetemp(entry: _OwnedBaseTemp, *, attempts: int = 3) -> bool:
    from aiflow.process_runner import remove_owned_tree

    if remove_owned_tree(
        entry.parent,
        entry.path,
        parent_identity=entry.parent_identity,
        expected_identity=entry.expected_identity,
        attempts=attempts,
    ):
        return True
    if os.name == "nt" and _unlock_internal_readonly_hardlinks_windows(entry):
        return remove_owned_tree(
            entry.parent,
            entry.path,
            parent_identity=entry.parent_identity,
            expected_identity=entry.expected_identity,
            attempts=attempts,
        )
    return False


def _retry_pending_basetemps() -> None:
    if os.environ.get("AIFLOW_KEEP_TEST_TEMP") == "1":
        return
    still_stuck: list[_OwnedBaseTemp] = []
    while _PENDING_BASETEMP_RETRIES:
        entry = _PENDING_BASETEMP_RETRIES.pop()
        if not _remove_owned_basetemp(entry) and _basetemp_still_owned(entry):
            still_stuck.append(entry)
    if still_stuck:
        _PENDING_BASETEMP_RETRIES.extend(reversed(still_stuck))
        paths = ", ".join(str(entry.path) for entry in still_stuck)
        warnings.warn(
            f"Owned pytest basetemp could not be removed: {paths}",
            ResourceWarning,
            stacklevel=2,
        )


atexit.register(_retry_pending_basetemps)


def _cleanup_verify_fallbacks(fallbacks: list[object]) -> None:
    """Guard locked test_verify_command fallbacks against link replacement without resolving."""
    from aiflow.process_runner import is_reparse_or_link, remove_owned_tree, win_long_path

    kept: list[object] = []
    while fallbacks:
        td = fallbacks.pop()
        raw_name = getattr(td, "name", None)
        if not isinstance(raw_name, (str, os.PathLike)):
            continue
        raw_path = Path(raw_name)
        try:
            st = os.lstat(win_long_path(raw_path))
        except FileNotFoundError:
            continue
        except OSError:
            kept.append(td)
            continue
        if is_reparse_or_link(st) or not stat.S_ISDIR(st.st_mode):
            # Never follow a replaced symlink/junction or touch its external target.
            continue
        parent_id = getattr(td, "parent_identity", None)
        expected_id = getattr(td, "expected_identity", None)
        if parent_id is not None and expected_id is not None:
            if not remove_owned_tree(
                raw_path.parent,
                raw_path,
                parent_identity=parent_id,
                expected_identity=expected_id,
            ):
                from aiflow.process_runner import verify_owned_child_dir

                checked = verify_owned_child_dir(
                    raw_path.parent,
                    raw_path,
                    parent_identity=parent_id,
                    expected_identity=expected_id,
                )
                if checked is not None and checked[0] != "absent":
                    kept.append(td)
        else:
            # No trusted creation-time identity on locked TemporaryDirectory: skip extra cleanup.
            kept.append(td)
    fallbacks.extend(reversed(kept))


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Keep each test invocation out of another invocation's numbered temp tree."""
    sys.dont_write_bytecode = True
    if config.option.basetemp is None:
        try:
            owned = Path(tempfile.mkdtemp(prefix="aiflow-pytest-")).resolve()
        except OSError as error:
            raise pytest.UsageError("Could not create an isolated test temporary root") from error
        config.option.basetemp = str(owned)
        if hasattr(config, "stash"):
            parent_id = _dir_identity(owned.parent)
            owned_id = _dir_identity(owned)
            if parent_id is not None and owned_id is not None:
                config.stash[_OWNED_BASETEMP] = _OwnedBaseTemp(
                    parent=owned.parent,
                    path=owned,
                    parent_identity=parent_id,
                    expected_identity=owned_id,
                )


def _validate_mktemp_basename(basename: str) -> str:
    norm = os.path.normpath(basename)
    if not norm or norm in {".", ".."} or "/" in norm or "\\" in norm or os.path.isabs(norm):
        raise ValueError(f"{basename} is not a normalized and relative path")
    return norm


def _posix_mktemp_in_fd(root_fd: int, root_path: Path, basename: str, *, numbered: bool) -> Path:
    if not numbered:
        os.mkdir(basename, 0o700, dir_fd=root_fd)
        return root_path / basename
    max_num = -1
    for entry in os.listdir(root_fd):
        if entry.startswith(basename):
            suffix = entry[len(basename) :]
            if suffix.isascii() and suffix.isdigit():
                max_num = max(max_num, int(suffix))
    next_num = max_num + 1
    while True:
        candidate = f"{basename}{next_num}"
        try:
            os.mkdir(candidate, 0o700, dir_fd=root_fd)
            return root_path / candidate
        except FileExistsError:
            next_num += 1


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    """Bind pytest's TempPathFactory to our verified basetemp with pinned mktemp protection."""
    config = session.config
    owned_entry = config.stash.get(_OWNED_BASETEMP, None) if hasattr(config, "stash") else None
    factory = getattr(config, "_tmp_path_factory", None)
    if owned_entry is None or factory is None:
        return
    if getattr(factory, "_basetemp", None) is not None:
        return
    orig_mktemp = factory.mktemp

    def _tracked_getbasetemp() -> Path:
        if not _basetemp_still_owned(owned_entry):
            factory._basetemp = None
            raise pytest.UsageError(
                f"Isolated test temporary root was modified: {owned_entry.path}"
            )
        current = getattr(factory, "_basetemp", None)
        if current is not None:
            return current
        # Initialize factory._basetemp directly to our already-created, identity-verified dir
        # instead of calling orig_getbasetemp(), eliminating pytest's path-based rm_rf + mkdir.
        factory._basetemp = owned_entry.path
        trace = getattr(factory, "_trace", None)
        if callable(trace):
            trace("new basetemp", owned_entry.path)
        return owned_entry.path

    def _tracked_mktemp(basename: str, numbered: bool = True) -> Path:
        from aiflow.process_runner import pin_existing_dir, verify_owned_child_dir

        norm = _validate_mktemp_basename(basename)
        _tracked_getbasetemp()
        try:
            parent_pin = pin_existing_dir(owned_entry.parent)
        except OSError as err:
            factory._basetemp = None
            raise pytest.UsageError(
                f"Isolated test temporary root was modified: {owned_entry.path}"
            ) from err
        try:
            if parent_pin.identity != owned_entry.parent_identity:
                factory._basetemp = None
                raise pytest.UsageError(
                    f"Isolated test temporary root was modified: {owned_entry.path}"
                )
            try:
                root_pin = pin_existing_dir(owned_entry.path)
            except OSError as err:
                factory._basetemp = None
                raise pytest.UsageError(
                    f"Isolated test temporary root was modified: {owned_entry.path}"
                ) from err
            try:
                checked = verify_owned_child_dir(
                    owned_entry.parent,
                    owned_entry.path,
                    parent_identity=owned_entry.parent_identity,
                    expected_identity=owned_entry.expected_identity,
                    pin=root_pin,
                )
                if checked is None or checked[0] == "absent":
                    factory._basetemp = None
                    raise pytest.UsageError(
                        f"Isolated test temporary root was modified: {owned_entry.path}"
                    )
                if os.name == "nt":
                    # Holding parent_pin + root_pin without FILE_SHARE_DELETE blocks NTFS rename.
                    return orig_mktemp(norm, numbered=numbered)
                created = _posix_mktemp_in_fd(
                    root_pin.fd, owned_entry.path, norm, numbered=numbered
                )
                post = verify_owned_child_dir(
                    owned_entry.parent,
                    owned_entry.path,
                    parent_identity=owned_entry.parent_identity,
                    expected_identity=owned_entry.expected_identity,
                    pin=root_pin,
                )
                if post is None or post[0] == "absent":
                    factory._basetemp = None
                    raise pytest.UsageError(
                        f"Isolated test temporary root was modified: {owned_entry.path}"
                    )
                trace = getattr(factory, "_trace", None)
                if numbered and callable(trace):
                    trace("mktemp", created)
                return created
            finally:
                root_pin.close()
        finally:
            parent_pin.close()

    factory.getbasetemp = _tracked_getbasetemp
    factory.mktemp = _tracked_mktemp


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """Unconditionally unbind conftest-owned basetemp before pytest's native symlink cleanup."""
    config = session.config
    owned_entry = config.stash.get(_OWNED_BASETEMP, None) if hasattr(config, "stash") else None
    factory = getattr(config, "_tmp_path_factory", None)
    if owned_entry is None or factory is None:
        return
    factory._basetemp = None


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config: pytest.Config) -> None:
    """Remove conftest-owned temporary roots unless explicitly retained for debugging."""
    if os.environ.get("AIFLOW_KEEP_TEST_TEMP") == "1":
        return
    for mod_name in ("tests._support", "_support"):
        mod = sys.modules.get(mod_name)
        cleanup_fn = getattr(mod, "cleanup_owned_tempdirs", None)
        if callable(cleanup_fn):
            cleanup_fn()
    for mod_name in ("test_installed_mutations", "tests.integration.test_installed_mutations"):
        mod = sys.modules.get(mod_name)
        ir_cleanup = getattr(mod, "_cleanup_ir_created", None)
        if callable(ir_cleanup):
            ir_cleanup()
    for mod_name in ("test_verify_command", "tests.integration.test_verify_command"):
        mod = sys.modules.get(mod_name)
        fallbacks = getattr(mod, "_FALLBACK_TEMPDIRS", None)
        if isinstance(fallbacks, list) and fallbacks:
            _cleanup_verify_fallbacks(fallbacks)
    owned_entry = config.stash.get(_OWNED_BASETEMP, None) if hasattr(config, "stash") else None
    if owned_entry is not None:
        if not _remove_owned_basetemp(owned_entry) and _basetemp_still_owned(owned_entry):
            _PENDING_BASETEMP_RETRIES.append(owned_entry)


@pytest.fixture
def tmp_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Keep nested task originals short within the unchanged owned test root."""
    return tmp_path_factory.mktemp("t")


@pytest.fixture
def run_aiflow() -> Callable[[str], subprocess.CompletedProcess[str]]:
    """Run the module with only the repository source tree on PYTHONPATH."""

    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment.pop("PYTHONPATH", None)
        environment["PYTHONPATH"] = str(SOURCE_ROOT)
        return subprocess.run(
            [sys.executable, "-m", "aiflow", *arguments],
            cwd=REPOSITORY_ROOT,
            env=environment,
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )

    return run
