"""Shell-free verification execution with minimal environments and redacted logs."""

from __future__ import annotations

import contextlib
import ctypes as c
import errno
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep
from typing import Any, Literal

from aiflow.errors import ContractError
from aiflow.redaction import redact_command_summary, redact_text
from aiflow.state import utc_timestamp
from aiflow.verification import (
    VerificationCheck,
    VerificationExecution,
    parse_check_result,
    path_within,
)

_CHECK_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_ERR_MSGS = {
    "RUNNER_RUN_DIR_INVALID": "Verification logs must stay within the approved run directory",
    "RUNNER_TEMP_ROOT_INVALID": "Temporary root is invalid or unavailable",
    "RUNNER_ENV_INVALID": "Verification environment is not allowed",
    "RUNNER_LOG_ID_INVALID": "Verification check log identity is invalid",
    "RUNNER_EXECUTION_INVALID": "Verification execution is invalid or does not match its checks",
    "RUNNER_CWD_INVALID": "Verification working directory is invalid",
}


def _rreq(ok: bool, code: str) -> None:
    if not ok:
        raise ContractError(_ERR_MSGS[code], code=code)


_CleanupState = Literal["confirmed", "unknown", "not_started"]
DirIdentity = tuple[int, int]
_WIN32_NODE_FLAGS = 0x08080404
_WIN32_GENERIC_FLAGS = 0x08080604
_POSIX_CLEANUP_TIMEOUT = 5.0
_WIN_PIN_ACCESS = 0x00020081
_WIN_PIN_DAC_ACCESS = 0x00060081
_WIN_DELETE_ACCESS = 0x00010181
_WIN_FILE_DELETE_ACCESS = 0x00010180
_WIN_SHARE_NO_DELETE = 0x00000003
_WIN_OPEN_EXISTING = 3
_WIN_DIR_FLAGS = 0x02200000
_WIN_REPARSE_FLAG = 0x00200000
_WIN_ATTR_READONLY = 0x1
_WIN_ATTR_DIRECTORY = 0x10
_WIN_ATTR_NORMAL = 0x80
_WIN_ATTR_REPARSE_POINT = 0x400
_WIN_SHARING_ERRORS = frozenset({32, 33})
_WIN_ALREADY_EXISTS = 183
_WIN_NOT_FOUND_ERRORS = frozenset({2, 3})
_WIN_SE_FILE_OBJECT = 1
_WIN_OWNER_INFO = 0x00000001
_WIN_DACL_INFO = 0x00000004
_WIN_PROTECTED_DACL_INFO = 0x80000000
_WIN_SE_DACL_PROTECTED = 0x1000
_WIN_FILE_BASIC_INFO = 0
_WIN_FILE_DISPOSITION_INFO = 4
_WIN_FILE_ID_INFO = 18
_WIN_TOKEN_QUERY = 0x0008
_WIN_TOKEN_USER = 1
_WIN_ACL_SIZE_INFO = 2
_WIN_TRUSTED_SYSTEM_SIDS = frozenset({"S-1-5-18", "S-1-5-32-544"})
_WIN_WRITE_OR_MUTATE_MASK = 0x500D0156
_POSIX_TRANSIENT_ERRNOS = frozenset({errno.EBUSY, errno.ENOTEMPTY, errno.EAGAIN})


@dataclass(frozen=True)
class ProcessResult:
    """One structured, replayable process outcome with only relative log references."""

    execution_id: str
    check_id: str
    command_summary: str
    started_at: str
    finished_at: str
    duration_ms: int
    returncode: int | None
    timed_out: bool
    stdout_log_ref: str
    stderr_log_ref: str
    conclusion: str
    reason_code: str | None


@dataclass(frozen=True)
class NodeProcessResult:
    """Bounded process observations; these do not authenticate execution inputs."""

    returncode: int | None
    timed_out: bool
    stdout: bytes
    stderr: bytes
    stdout_overflow: bool
    stderr_overflow: bool
    cleanup: _CleanupState
    execution_error: bool
    receipt: Mapping[str, object] | None = None


@dataclass(frozen=True)
class _ChildOutcome:
    """Internal generic child observation, including cleanup certainty."""

    returncode: int | None
    timed_out: bool
    exec_error: bool
    stdout: str
    stderr: str
    cleanup: _CleanupState
    diagnostic: Mapping[str, object] | None = None


@dataclass(frozen=True)
class _Win32JobOutcome:
    returncode: int | None
    timed_out: bool
    stdout: bytes
    stderr: bytes
    cleanup: _CleanupState
    execution_error: bool
    receipt: dict[str, object] | None
    stage: str
    error_class: str | None


class _BoundedCollector:
    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.streams = [bytearray(), bytearray()]
        self.overflow = [False, False]

    def read_size(self, index: int, available: int) -> int:
        rem = self.max_bytes - len(self.streams[index])
        return min(available, 16384, 16384 if self.overflow[index] else rem + 1)

    def record(self, index: int, data: bytes) -> None:
        rem = self.max_bytes - len(self.streams[index])
        self.streams[index].extend(data[: min(len(data), rem)])
        self.overflow[index] |= len(data) > rem

    def stop_requested(self) -> bool:
        return any(self.overflow)


class _UnboundedCollector:
    def __init__(self) -> None:
        self.streams = [bytearray(), bytearray()]

    def read_size(self, _index: int, available: int) -> int:
        return min(available, 16384)

    def record(self, index: int, data: bytes) -> None:
        self.streams[index].extend(data)

    def stop_requested(self) -> bool:
        return False


_StreamCollector = _BoundedCollector | _UnboundedCollector


def _summary_paths(summary: str, *, repository_root: Path, run_dir: Path) -> str:
    """Replace known local paths in display text without changing execution arguments."""
    paths = (
        (sys.executable, "${PYTHON}"),
        (str(run_dir), "${RUN_DIR}"),
        (str(repository_root), "${REPO_ROOT}"),
    )
    for path, ph in sorted(paths, key=lambda x: len(x[0]), reverse=True):
        if not path:
            continue
        pat = (
            r"[\\/]".join(re.escape(p) for p in re.split(r"[\\/]", path))
            if os.name == "nt"
            else re.escape(path)
        )
        rx = re.compile(r"(?<![\w.\\/~+-])" + pat + r"(?![\w.~+-])", re.I if os.name == "nt" else 0)
        summary = rx.sub(lambda _m: ph, summary)
    return summary


def _validate_run_dir(run_dir: Path, allowed_run_root: Path) -> Path:
    root, cand = allowed_run_root.resolve(), run_dir.resolve()
    _rreq(path_within(cand, root) and cand != root, "RUNNER_RUN_DIR_INVALID")
    cand.mkdir(parents=True, exist_ok=True)
    res = cand.resolve()
    _rreq(path_within(res, root), "RUNNER_RUN_DIR_INVALID")
    return res


def _temporary_root() -> Path:
    sel = next((os.environ[k] for k in ("TMPDIR", "TEMP", "TMP") if k in os.environ), None)
    root = Path(sel) if sel is not None else Path(tempfile.gettempdir())
    _rreq(root.is_absolute(), "RUNNER_TEMP_ROOT_INVALID")
    try:
        for anc in (root, *root.parents):
            i = anc.lstat()
            bad = (
                not stat.S_ISDIR(i.st_mode)
                or stat.S_ISLNK(i.st_mode)
                or (getattr(i, "st_file_attributes", 0) & 0x400)
            )
            _rreq(not bad, "RUNNER_TEMP_ROOT_INVALID")
        return root.resolve(strict=True)
    except OSError as err:
        raise ContractError(
            "Temporary root is unavailable", code="RUNNER_TEMP_ROOT_INVALID"
        ) from err


class PinnedDir:
    """Non-inheritable handle/fd anchor keeping a verified directory pinned until closed."""

    def __init__(
        self,
        path: Path,
        identity: DirIdentity,
        *,
        fd: int | None = None,
        handle: int | None = None,
        allow_write_dac: bool = False,
    ) -> None:
        self.path = path
        self.identity = identity
        self._fd = fd
        self._handle = handle
        self.allow_write_dac = allow_write_dac
        self._closed = False

    @property
    def fd(self) -> int:
        if self._closed or self._fd is None:
            return -1
        return self._fd

    @property
    def handle(self) -> int | None:
        if self._closed:
            return None
        return self._handle

    @property
    def is_closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        fd, handle = self._fd, self._handle
        self._fd, self._handle = None, None
        if fd is not None and fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        if handle is not None and handle != _VP(-1).value:
            with contextlib.suppress(OSError):
                api = _win_fs_api()
                api.CloseHandle(handle)

    def __enter__(self) -> PinnedDir:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _strip_win_prefix(text: str) -> str:
    if text[:8].upper() == "\\\\?\\UNC\\":
        return "\\\\" + text[8:]
    if text.startswith(("\\\\?\\", "\\\\.\\")):
        return text[4:]
    return text


def win_long_path(path: Path | str) -> str:
    raw = os.fspath(path)
    if os.name != "nt":
        return os.path.abspath(raw)
    if raw.startswith(("\\\\?\\", "\\\\.\\")):
        return raw
    abs_p = os.path.abspath(raw)
    if abs_p.startswith(("\\\\?\\", "\\\\.\\")):
        return abs_p
    if abs_p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + abs_p[2:]
    return "\\\\?\\" + abs_p


def canonical_path(path: Path | str, *, strict: bool = True) -> str:
    raw = os.fspath(path)
    if os.name != "nt":
        return str(Path(raw).resolve(strict=strict))
    stripped = _strip_win_prefix(raw)
    probe = win_long_path(stripped) if os.path.isabs(stripped) else stripped
    resolved = str(Path(probe).resolve(strict=strict))
    return os.path.normcase(_strip_win_prefix(resolved))


def is_reparse_or_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & _WIN_ATTR_REPARSE_POINT
    )


def stat_identity(st: os.stat_result) -> DirIdentity:
    return (int(st.st_dev), int(st.st_ino))


_win_long_path = win_long_path
_canon_path = canonical_path
_is_reparse_or_link = is_reparse_or_link
_stat_identity = stat_identity


def _is_direct_child_lexical(parent: Path, path: Path) -> str | None:
    p_raw, c_raw = os.fspath(parent), os.fspath(path)
    if os.name == "nt":
        p_raw, c_raw = _strip_win_prefix(p_raw), _strip_win_prefix(c_raw)
    if not p_raw or not c_raw or c_raw.endswith(("/", "\\")):
        return None
    if ".." in Path(p_raw).parts or ".." in Path(c_raw).parts:
        return None
    head, tail = os.path.split(c_raw)
    if not tail or tail in {".", ".."} or "/" in tail or "\\" in tail:
        return None
    p_norm = os.path.normcase(p_raw.rstrip("/\\") or p_raw)
    h_norm = os.path.normcase(head.rstrip("/\\") or head)
    return tail if h_norm == p_norm else None


def _valid_identity_tuple(ident: object) -> bool:
    return (
        isinstance(ident, tuple)
        and len(ident) == 2
        and type(ident[0]) is int
        and type(ident[1]) is int
    )


def _win_handle_info(api: Any, handle: int) -> Any:
    bhfi = _ByHandleFileInfo()
    _require_win(api.GetFileInformationByHandle(handle, c.byref(bhfi)))
    return bhfi


def _win_is_real_dir_attrs(attrs: int) -> bool:
    return bool(attrs & _WIN_ATTR_DIRECTORY) and not (attrs & _WIN_ATTR_REPARSE_POINT)


def _win_lstat_matches_dir(lp: str, expected_id: DirIdentity) -> bool:
    try:
        st = os.lstat(lp)
    except OSError:
        return False
    return (
        stat.S_ISDIR(st.st_mode)
        and not _is_reparse_or_link(st)
        and _stat_identity(st) == expected_id
    )


def win_handle_identity(handle: int) -> DirIdentity:
    api = _win_fs_api()
    if sys.version_info >= (3, 12):
        fid = _FileIdInfo()
        if api.GetFileInformationByHandleEx(handle, _WIN_FILE_ID_INFO, c.byref(fid), c.sizeof(fid)):
            return (int(fid.vol_sn), int.from_bytes(bytes(fid.file_id), "little"))
    bhfi = _win_handle_info(api, handle)
    return (int(bhfi.vol_sn), (int(bhfi.idx_hi) << 32) | int(bhfi.idx_lo))


def _win_sid_to_string(api: Any, sid_ptr: Any) -> str:
    str_ptr = _VP()
    _require_win(api.ConvertSidToStringSidW(sid_ptr, c.byref(str_ptr)) and str_ptr.value)
    try:
        val = str(api.wstring_at(str_ptr.value))
        _require_win(bool(val))
        return val
    finally:
        api.LocalFree(str_ptr.value)


def win_current_user_sid() -> str:
    api = _win_fs_api()
    tok = _H()
    _require_win(api.OpenProcessToken(api.GetCurrentProcess(), _WIN_TOKEN_QUERY, c.byref(tok)))
    try:
        needed = _DW()
        api.GetTokenInformation(tok.value, _WIN_TOKEN_USER, None, 0, c.byref(needed))
        _require_win(bool(needed.value))
        buf = c.create_string_buffer(needed.value)
        _require_win(
            api.GetTokenInformation(tok.value, _WIN_TOKEN_USER, buf, needed.value, c.byref(needed))
        )
        tu: Any = c.cast(buf, _P(_TokenUser)).contents
        return _win_sid_to_string(api, tu.user.sid)
    finally:
        api.CloseHandle(tok.value)


def win_private_dacl_sddl(user_sid: str) -> str:
    return f"D:P(A;OICI;GA;;;{user_sid})(A;OICI;GA;;;SY)(A;OICI;GA;;;BA)"


def win_set_protected_dacl(handle: int, sddl: str) -> None:
    api = _win_fs_api()
    sd = _VP()
    _require_win(
        api.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, c.byref(sd), None)
        and sd.value
    )
    try:
        present, defaulted, dacl = _B(), _B(), _VP()
        _require_win(
            api.GetSecurityDescriptorDacl(
                sd.value, c.byref(present), c.byref(dacl), c.byref(defaulted)
            )
            and present.value
            and dacl.value
        )
        rc = api.SetSecurityInfo(
            handle,
            _WIN_SE_FILE_OBJECT,
            _WIN_DACL_INFO | _WIN_PROTECTED_DACL_INFO,
            None,
            None,
            dacl.value,
            None,
        )
        _require_win(rc == 0)
    finally:
        api.LocalFree(sd.value)


_win_handle_identity = win_handle_identity
_win_current_user_sid = win_current_user_sid
_win_private_dacl_sddl = win_private_dacl_sddl
_win_set_protected_dacl = win_set_protected_dacl


def _verify_win_private_dacl(handle: int, user_sid: str) -> bool:
    api = _win_fs_api()
    owner_sid, dacl, sd = _VP(), _VP(), _VP()
    rc = api.GetSecurityInfo(
        handle,
        _WIN_SE_FILE_OBJECT,
        _WIN_OWNER_INFO | _WIN_DACL_INFO,
        c.byref(owner_sid),
        None,
        c.byref(dacl),
        None,
        c.byref(sd),
    )
    if rc != 0 or not sd.value:
        return False
    try:
        control, rev, info = c.c_uint16(), _DW(), _AclSizeInfo()
        allowed_sids = _WIN_TRUSTED_SYSTEM_SIDS | {user_sid}
        ok = (
            bool(api.GetSecurityDescriptorControl(sd.value, c.byref(control), c.byref(rev)))
            and bool(control.value & _WIN_SE_DACL_PROTECTED)
            and bool(owner_sid.value)
            and _win_sid_to_string(api, owner_sid.value) in allowed_sids
            and bool(dacl.value)
            and bool(
                api.GetAclInformation(dacl.value, c.byref(info), c.sizeof(info), _WIN_ACL_SIZE_INFO)
            )
            and info.ace_count > 0
        )
        if not ok:
            return False
        for idx in range(info.ace_count):
            ace_ptr = _VP()
            if not api.GetAce(dacl.value, idx, c.byref(ace_ptr)) or not ace_ptr.value:
                return False
            hdr: Any = c.cast(ace_ptr.value, _P(_AceHeader)).contents
            if hdr.ace_type == 1:
                continue
            if hdr.ace_type != 0:
                return False
            ace: Any = c.cast(ace_ptr.value, _P(_AccessAllowedAce)).contents
            if (ace.mask & _WIN_WRITE_OR_MUTATE_MASK) and _win_sid_to_string(
                api, ace_ptr.value + 8
            ) not in allowed_sids:
                return False
        return True
    except OSError:
        return False
    finally:
        api.LocalFree(sd.value)


def _create_private_dir_windows(
    parent: Path, name_or_prefix: str, *, random_suffix: bool, allow_write_dac: bool
) -> PinnedDir:
    parent_lp = _win_long_path(parent)
    pst = os.lstat(parent_lp)
    _require_win(stat.S_ISDIR(pst.st_mode) and not _is_reparse_or_link(pst))
    api = _win_fs_api()
    user_sid = _win_current_user_sid()
    sd = _VP()
    _require_win(
        api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            _win_private_dacl_sddl(user_sid), 1, c.byref(sd), None
        )
        and sd.value
    )
    try:
        sa = _SecAttr(c.sizeof(_SecAttr), sd.value, False)
        target: Path | None = None
        target_lp = ""
        for _ in range(32 if random_suffix else 1):
            cand_name = (
                f"{name_or_prefix}{secrets.token_hex(12)}" if random_suffix else name_or_prefix
            )
            cand = parent / cand_name
            cand_lp = _win_long_path(cand)
            if api.CreateDirectoryW(cand_lp, c.byref(sa)):
                target, target_lp = cand, cand_lp
                break
            err_code = api.last_error()
            if err_code == _WIN_ALREADY_EXISTS:
                if random_suffix:
                    continue
                raise FileExistsError(f"Directory already exists: {cand_name}")
            raise OSError(f"CreateDirectoryW failed: {err_code}")
        if target is None:
            raise FileExistsError("Could not allocate unique private directory")
    finally:
        api.LocalFree(sd.value)

    access = _WIN_PIN_DAC_ACCESS if allow_write_dac else _WIN_PIN_ACCESS
    handle = api.CreateFileW(
        target_lp, access, _WIN_SHARE_NO_DELETE, None, _WIN_OPEN_EXISTING, _WIN_DIR_FLAGS, None
    )
    _require_win(handle and handle != _VP(-1).value)
    pin: PinnedDir | None = None
    try:
        bhfi = _win_handle_info(api, handle)
        _require_win(
            _win_is_real_dir_attrs(int(bhfi.attrs)) and _verify_win_private_dacl(handle, user_sid)
        )
        ident = _win_handle_identity(handle)
        _require_win(_win_lstat_matches_dir(target_lp, ident))
        with os.scandir(target_lp) as it:
            _require_win(not any(True for _ in it))
        pin = PinnedDir(target, ident, handle=handle, allow_write_dac=allow_write_dac)
        return pin
    finally:
        if pin is None:
            with contextlib.suppress(OSError):
                api.CloseHandle(handle)


def _create_private_dir_posix(
    parent: Path, name_or_prefix: str, *, random_suffix: bool
) -> PinnedDir:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nof = getattr(os, "O_NOFOLLOW", 0)
    o_clo = getattr(os, "O_CLOEXEC", 0)
    flags = os.O_RDONLY | o_dir | o_nof | o_clo
    parent_str = os.fspath(parent)
    p_lst = os.lstat(parent_str)
    _require_win(stat.S_ISDIR(p_lst.st_mode) and not stat.S_ISLNK(p_lst.st_mode))
    parent_fd = os.open(parent_str, flags)
    try:
        p_fst = os.fstat(parent_fd)
        _require_win(stat.S_ISDIR(p_fst.st_mode) and _stat_identity(p_fst) == _stat_identity(p_lst))
        chosen: str | None = None
        for _ in range(32 if random_suffix else 1):
            cand_name = (
                f"{name_or_prefix}{secrets.token_hex(12)}" if random_suffix else name_or_prefix
            )
            try:
                os.mkdir(cand_name, 0o700, dir_fd=parent_fd)
                chosen = cand_name
                break
            except FileExistsError:
                if not random_suffix:
                    raise
        if chosen is None:
            raise FileExistsError("Could not allocate unique private directory")
        fd = os.open(chosen, flags, dir_fd=parent_fd)
        pin: PinnedDir | None = None
        try:
            fst = os.fstat(fd)
            geteuid = getattr(os, "geteuid", None)
            est = os.stat(chosen, dir_fd=parent_fd, follow_symlinks=False)
            _require_win(
                stat.S_ISDIR(fst.st_mode)
                and callable(geteuid)
                and fst.st_uid == geteuid()
                and (fst.st_mode & 0o077) == 0
                and fst.st_nlink > 0
                and _stat_identity(est) == _stat_identity(fst)
                and not os.listdir(fd)
            )
            pin = PinnedDir(parent / chosen, _stat_identity(fst), fd=fd)
            return pin
        finally:
            if pin is None:
                with contextlib.suppress(OSError):
                    os.close(fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(parent_fd)


def create_private_dir(
    parent: Path,
    name_or_prefix: str,
    *,
    random_suffix: bool = False,
    allow_write_dac: bool = False,
) -> PinnedDir:
    """Exclusively create a private directory and pin it from creation time."""
    if (
        not name_or_prefix
        or name_or_prefix in {".", ".."}
        or "/" in name_or_prefix
        or "\\" in name_or_prefix
    ):
        raise ValueError("Invalid private directory name or prefix")
    if os.name == "nt":
        return _create_private_dir_windows(
            parent, name_or_prefix, random_suffix=random_suffix, allow_write_dac=allow_write_dac
        )
    return _create_private_dir_posix(parent, name_or_prefix, random_suffix=random_suffix)


def pin_existing_dir(path: Path) -> PinnedDir:
    """Open and verify a non-inheritable pin on an existing real directory."""
    if os.name == "nt":
        lp = _win_long_path(path)
        api = _win_fs_api()
        handle = api.CreateFileW(
            lp,
            _WIN_PIN_ACCESS,
            _WIN_SHARE_NO_DELETE,
            None,
            _WIN_OPEN_EXISTING,
            _WIN_DIR_FLAGS,
            None,
        )
        _require_win(handle and handle != _VP(-1).value)
        pin: PinnedDir | None = None
        try:
            bhfi = _win_handle_info(api, handle)
            _require_win(_win_is_real_dir_attrs(int(bhfi.attrs)))
            ident = _win_handle_identity(handle)
            _require_win(_win_lstat_matches_dir(lp, ident))
            pin = PinnedDir(path, ident, handle=handle)
            return pin
        finally:
            if pin is None:
                with contextlib.suppress(OSError):
                    api.CloseHandle(handle)
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nof = getattr(os, "O_NOFOLLOW", 0)
    o_clo = getattr(os, "O_CLOEXEC", 0)
    fd = os.open(os.fspath(path), os.O_RDONLY | o_dir | o_nof | o_clo)
    pin_px: PinnedDir | None = None
    try:
        fst, lst = os.fstat(fd), os.lstat(os.fspath(path))
        _require_win(
            stat.S_ISDIR(fst.st_mode)
            and fst.st_nlink > 0
            and not stat.S_ISLNK(lst.st_mode)
            and _stat_identity(fst) == _stat_identity(lst)
        )
        pin_px = PinnedDir(path, _stat_identity(fst), fd=fd)
        return pin_px
    finally:
        if pin_px is None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _pin_matches(pin: PinnedDir, expected_identity: DirIdentity) -> bool:
    if pin.is_closed:
        return False
    try:
        if os.name == "nt":
            return pin.handle is not None and _win_handle_identity(pin.handle) == expected_identity
        if pin.fd < 0:
            return False
        fst = os.fstat(pin.fd)
        return (
            stat.S_ISDIR(fst.st_mode)
            and fst.st_nlink > 0
            and _stat_identity(fst) == expected_identity
        )
    except (OSError, RuntimeError):
        return False


def verify_owned_child_dir(
    parent: Path,
    path: Path,
    *,
    parent_identity: DirIdentity,
    expected_identity: DirIdentity,
    pin: PinnedDir | None = None,
) -> tuple[str, DirIdentity | None] | None:
    """Single-shot read-only check of an owned direct child directory (zero retries)."""
    if not _valid_identity_tuple(parent_identity) or not _valid_identity_tuple(expected_identity):
        return None
    if _is_direct_child_lexical(parent, path) is None:
        return None
    try:
        pst = os.lstat(_win_long_path(parent))
    except (OSError, RuntimeError):
        return None
    if (
        not stat.S_ISDIR(pst.st_mode)
        or _is_reparse_or_link(pst)
        or _stat_identity(pst) != parent_identity
    ):
        return None
    if pin is not None and not _pin_matches(pin, expected_identity):
        return None
    lp = _win_long_path(path)
    try:
        cst = os.lstat(lp)
    except FileNotFoundError:
        return ("absent", None) if pin is None else None
    except (OSError, RuntimeError):
        return None
    if not stat.S_ISDIR(cst.st_mode) or _is_reparse_or_link(cst):
        return None
    obs = _stat_identity(cst)
    if obs != expected_identity:
        return None
    return (lp, obs)


def verify_owned_child_absent(
    parent: Path,
    path: Path,
    *,
    parent_identity: DirIdentity,
    parent_pin: PinnedDir | None = None,
) -> bool:
    """Single-shot read-only check that an owned direct child is absent (zero retries)."""
    if not _valid_identity_tuple(parent_identity):
        return False
    if _is_direct_child_lexical(parent, path) is None:
        return False
    try:
        pst = os.lstat(_win_long_path(parent))
    except (OSError, RuntimeError):
        return False
    if (
        not stat.S_ISDIR(pst.st_mode)
        or _is_reparse_or_link(pst)
        or _stat_identity(pst) != parent_identity
    ):
        return False
    if parent_pin is not None and not _pin_matches(parent_pin, parent_identity):
        return False
    try:
        os.lstat(_win_long_path(path))
    except FileNotFoundError:
        return True
    except (OSError, RuntimeError):
        return False
    return False


def _notify_tampering(on_tampering: Callable[[], None] | None) -> None:
    if on_tampering is not None:
        on_tampering()


def _verify_parent_path_matches_fd(
    parent_str: str, parent_fd: int, parent_identity: DirIdentity
) -> bool:
    try:
        fst = os.fstat(parent_fd)
        lst = os.lstat(parent_str)
    except OSError:
        return False
    return (
        stat.S_ISDIR(fst.st_mode)
        and fst.st_nlink > 0
        and _stat_identity(fst) == parent_identity
        and stat.S_ISDIR(lst.st_mode)
        and not stat.S_ISLNK(lst.st_mode)
        and _stat_identity(lst) == parent_identity
    )


def _posix_parent_trusted(parent_st: os.stat_result, child_st: os.stat_result) -> bool:
    geteuid = getattr(os, "geteuid", None)
    if not callable(geteuid):
        return False
    euid = geteuid()
    if parent_st.st_uid == euid and (parent_st.st_mode & 0o022) == 0:
        return True
    return (
        bool(parent_st.st_mode & stat.S_ISVTX)
        and parent_st.st_uid in (0, euid)
        and child_st.st_uid == euid
    )


def _posix_unlock_dir_by_opath(parent_fd: int, name: str, expected_id: DirIdentity) -> bool:
    o_path = getattr(os, "O_PATH", None)
    if o_path is None:
        return False
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nof = getattr(os, "O_NOFOLLOW", 0)
    o_clo = getattr(os, "O_CLOEXEC", 0)
    try:
        pfd = os.open(name, o_path | o_dir | o_nof | o_clo, dir_fd=parent_fd)
    except OSError:
        return False
    try:
        proc_path = f"/proc/self/fd/{pfd}"
        st = os.stat(proc_path)
        if not stat.S_ISDIR(st.st_mode) or _stat_identity(st) != expected_id:
            return False
        mode = stat.S_IMODE(st.st_mode)
        new_mode = mode | 0o700
        if new_mode == mode:
            return False
        os.chmod(proc_path, new_mode)
        after = os.stat(proc_path)
        return stat.S_IMODE(after.st_mode) != mode
    except OSError:
        return False
    finally:
        with contextlib.suppress(OSError):
            os.close(pfd)


def _posix_fchmod_unlock(dir_fd: int) -> bool:
    fchmod = getattr(os, "fchmod", None)
    if not callable(fchmod):
        return False
    try:
        st = os.fstat(dir_fd)
        mode = stat.S_IMODE(st.st_mode)
        new_mode = mode | 0o700
        if new_mode == mode:
            return False
        fchmod(dir_fd, new_mode)
        return stat.S_IMODE(os.fstat(dir_fd).st_mode) != mode
    except OSError:
        return False


def _posix_open_flags() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )


def _posix_is_dir_match(st: os.stat_result, expected_id: DirIdentity) -> bool:
    return (
        stat.S_ISDIR(st.st_mode)
        and not stat.S_ISLNK(st.st_mode)
        and _stat_identity(st) == expected_id
    )


def _posix_transient(err: OSError, unlocked: bool) -> tuple[str, bool]:
    return ("retry", unlocked) if err.errno in _POSIX_TRANSIENT_ERRNOS else ("abort", False)


def _posix_remove_entry(
    op: Callable[..., Any], name: str, parent_fd: int, unlocked: bool
) -> tuple[str, bool]:
    try:
        op(name, dir_fd=parent_fd)
        return ("ok", unlocked)
    except FileNotFoundError:
        return ("ok", unlocked)
    except PermissionError:
        return ("retry", True) if _posix_fchmod_unlock(parent_fd) else ("abort", False)
    except OSError as err:
        return _posix_transient(err, unlocked)


def _posix_clear_children_iter(root_fd: int, *, require_empty: bool) -> tuple[str, bool]:
    """Iteratively remove all descendants inside an already-verified POSIX dir_fd."""
    open_flags = _posix_open_flags()
    unlocked = False
    try:
        unlocked = _posix_fchmod_unlock(root_fd)
        root_entries = os.listdir(root_fd)
    except PermissionError:
        return ("retry", unlocked) if unlocked else ("abort", False)
    except OSError as err:
        return _posix_transient(err, unlocked)
    if require_empty and root_entries:
        return ("abort", False)
    stack: list[list[Any]] = [[root_fd, False, -1, "", root_entries, 0]]
    try:
        while stack:
            frame = stack[-1]
            cur_fd, entries, idx = int(frame[0]), frame[4], int(frame[5])
            if idx >= len(entries):
                stack.pop()
                if frame[1]:
                    with contextlib.suppress(OSError):
                        os.close(cur_fd)
                    st_res, unl = _posix_remove_entry(os.rmdir, frame[3], frame[2], unlocked)
                    unlocked = unlocked or unl
                    if st_res != "ok":
                        return (st_res, unlocked)
                continue
            entry = entries[idx]
            frame[5] = idx + 1
            try:
                est = os.stat(entry, dir_fd=cur_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as err:
                return _posix_transient(err, unlocked)
            if stat.S_ISDIR(est.st_mode) and not stat.S_ISLNK(est.st_mode):
                try:
                    sub_fd = os.open(entry, open_flags, dir_fd=cur_fd)
                except FileNotFoundError:
                    continue
                except PermissionError:
                    if _posix_unlock_dir_by_opath(cur_fd, entry, _stat_identity(est)):
                        return ("retry", True)
                    return ("abort", False)
                except OSError as err:
                    return _posix_transient(err, unlocked)
                try:
                    if _posix_fchmod_unlock(sub_fd):
                        unlocked = True
                    sub_entries = os.listdir(sub_fd)
                except OSError as err:
                    with contextlib.suppress(OSError):
                        os.close(sub_fd)
                    if isinstance(err, PermissionError):
                        return ("retry", True) if unlocked else ("abort", False)
                    return _posix_transient(err, unlocked)
                stack.append([sub_fd, True, cur_fd, entry, sub_entries, 0])
            else:
                st_res, unl = _posix_remove_entry(os.unlink, entry, cur_fd, unlocked)
                unlocked = unlocked or unl
                if st_res != "ok":
                    return (st_res, unlocked)
        return ("ok", unlocked)
    finally:
        for frame in stack:
            if frame[1]:
                with contextlib.suppress(OSError):
                    os.close(frame[0])


def _remove_owned_tree_posix(
    parent: Path,
    child_name: str,
    *,
    parent_identity: DirIdentity,
    expected_identity: DirIdentity,
    pin: PinnedDir | None,
    parent_pin: PinnedDir | None,
    attempts: int,
    max_unlock_passes: int,
    require_empty: bool,
    on_tampering: Callable[[], None] | None,
) -> bool:
    open_flags = _posix_open_flags()
    parent_str = os.fspath(parent)
    max_attempts, max_unlocks = max(1, attempts), max(1, max_unlock_passes)
    transient_failures = unlock_passes = 0

    while True:
        real_unlock_progress = False
        parent_fd = root_fd = -1
        owned_parent_fd = owned_root_fd = False
        try:
            if parent_pin is not None:
                if parent_pin.is_closed or parent_pin.fd < 0:
                    return False
                parent_fd = parent_pin.fd
            else:
                try:
                    parent_fd = os.open(parent_str, open_flags)
                    owned_parent_fd = True
                except OSError:
                    return False
            if not _verify_parent_path_matches_fd(parent_str, parent_fd, parent_identity):
                return False
            parent_st = os.fstat(parent_fd)

            if pin is not None:
                if pin.is_closed or pin.fd < 0:
                    return False
                if not _pin_matches(pin, expected_identity):
                    _notify_tampering(on_tampering)
                    return False

            try:
                cst = os.stat(child_name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                if pin is not None:
                    _notify_tampering(on_tampering)
                    return False
                return _verify_parent_path_matches_fd(parent_str, parent_fd, parent_identity)
            except OSError:
                return False

            if not _posix_is_dir_match(cst, expected_identity):
                _notify_tampering(on_tampering)
                return False
            if not _posix_parent_trusted(parent_st, cst):
                return False

            if pin is not None:
                root_fd = pin.fd
            else:
                try:
                    root_fd = os.open(child_name, open_flags, dir_fd=parent_fd)
                    owned_root_fd = True
                except PermissionError:
                    if not _posix_unlock_dir_by_opath(parent_fd, child_name, expected_identity):
                        return False
                    real_unlock_progress = True
                except OSError as err:
                    if err.errno not in _POSIX_TRANSIENT_ERRNOS:
                        return False

            if root_fd >= 0 and not real_unlock_progress:
                rst = os.fstat(root_fd)
                if rst.st_nlink <= 0 or not _posix_is_dir_match(rst, expected_identity):
                    _notify_tampering(on_tampering)
                    return False
                status, unlocked = _posix_clear_children_iter(root_fd, require_empty=require_empty)
                if status == "abort":
                    return False
                if status == "retry":
                    real_unlock_progress = unlocked
                else:
                    if not _verify_parent_path_matches_fd(parent_str, parent_fd, parent_identity):
                        return False
                    try:
                        pre_st = os.stat(child_name, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        _notify_tampering(on_tampering)
                        return False
                    if (
                        pin is not None and not _pin_matches(pin, expected_identity)
                    ) or not _posix_is_dir_match(pre_st, expected_identity):
                        _notify_tampering(on_tampering)
                        return False
                    if owned_root_fd:
                        with contextlib.suppress(OSError):
                            os.close(root_fd)
                        root_fd, owned_root_fd = -1, False
                    try:
                        os.rmdir(child_name, dir_fd=parent_fd)
                    except PermissionError:
                        if not _posix_fchmod_unlock(parent_fd):
                            return False
                        real_unlock_progress = True
                    except OSError as err:
                        if err.errno not in _POSIX_TRANSIENT_ERRNOS:
                            return False
                    else:
                        if not _verify_parent_path_matches_fd(
                            parent_str, parent_fd, parent_identity
                        ):
                            return False
                        try:
                            os.stat(child_name, dir_fd=parent_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            return True
                        except OSError:
                            return False
                        _notify_tampering(on_tampering)
                        return False
        finally:
            if owned_root_fd and root_fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(root_fd)
            if owned_parent_fd and parent_fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(parent_fd)

        if real_unlock_progress:
            if unlock_passes >= max_unlocks:
                return False
            unlock_passes += 1
        else:
            transient_failures += 1
            if transient_failures >= max_attempts:
                return False
            sleep(0.2 * transient_failures)


def _win_clear_readonly_handle(api: Any, handle: int, attrs: int) -> bool:
    if not (attrs & _WIN_ATTR_READONLY):
        return False
    fbi = _FileBasicInfo()
    new_attrs = attrs & ~_WIN_ATTR_READONLY
    fbi.attrs = new_attrs if new_attrs else _WIN_ATTR_NORMAL
    _require_win(
        api.SetFileInformationByHandle(handle, _WIN_FILE_BASIC_INFO, c.byref(fbi), c.sizeof(fbi))
    )
    return True


def _win_dispose_handle(api: Any, handle: int) -> None:
    fdi = _FileDispositionInfo(1)
    _require_win(
        api.SetFileInformationByHandle(
            handle, _WIN_FILE_DISPOSITION_INFO, c.byref(fdi), c.sizeof(fdi)
        )
    )


def _win_verify_parent_handle(parent_lp: str, parent_h: int, parent_identity: DirIdentity) -> bool:
    try:
        return _win_handle_identity(parent_h) == parent_identity and _win_lstat_matches_dir(
            parent_lp, parent_identity
        )
    except OSError:
        return False


def _win_delete_object(
    api: Any,
    entry_lp: str,
    *,
    kind: Literal["file", "reparse", "dir"],
    expected_dir_id: DirIdentity | None = None,
) -> tuple[str, bool]:
    """Open, verify, clear safe readonly, and dispose one Windows file, reparse point, or dir."""
    access = _WIN_DELETE_ACCESS if kind == "dir" else _WIN_FILE_DELETE_ACCESS
    flags = _WIN_REPARSE_FLAG if kind == "file" else _WIN_DIR_FLAGS
    handle = api.CreateFileW(
        entry_lp, access, _WIN_SHARE_NO_DELETE, None, _WIN_OPEN_EXISTING, flags, None
    )
    if not handle or handle == _VP(-1).value:
        err_code = api.last_error()
        if err_code in _WIN_NOT_FOUND_ERRORS:
            return ("ok", False)
        return ("retry", False) if err_code in _WIN_SHARING_ERRORS else ("abort", False)
    unlocked = False
    try:
        bhfi = _win_handle_info(api, handle)
        attrs = int(bhfi.attrs)
        valid = (
            bool(attrs & _WIN_ATTR_REPARSE_POINT)
            if kind == "reparse"
            else (
                _win_is_real_dir_attrs(attrs)
                and (expected_dir_id is None or _win_handle_identity(handle) == expected_dir_id)
                if kind == "dir"
                else (
                    not (attrs & (_WIN_ATTR_DIRECTORY | _WIN_ATTR_REPARSE_POINT))
                    and (not (attrs & _WIN_ATTR_READONLY) or int(bhfi.links) == 1)
                )
            )
        )
        if not valid:
            return ("abort", False)
        unlocked = _win_clear_readonly_handle(api, handle, attrs)
        _win_dispose_handle(api, handle)
        return ("ok", unlocked)
    except OSError:
        return ("retry", unlocked) if api.last_error() in _WIN_SHARING_ERRORS else ("abort", False)
    finally:
        with contextlib.suppress(OSError):
            api.CloseHandle(handle)


def _win_clear_children_iter(api: Any, root_lp: str, *, require_empty: bool) -> tuple[str, bool]:
    """Iteratively remove all descendants inside a handle-locked Windows root directory."""
    try:
        with os.scandir(root_lp) as it:
            root_names = [e.name for e in it]
    except OSError as err:
        return (
            ("retry", False)
            if getattr(err, "winerror", None) in _WIN_SHARING_ERRORS
            else ("abort", False)
        )
    if require_empty and root_names:
        return ("abort", False)
    unlocked = False
    stack: list[list[Any]] = [[root_lp, None, None, root_names, 0]]
    try:
        while stack:
            frame = stack[-1]
            cur_lp, names, idx = str(frame[0]), frame[3], int(frame[4])
            if idx >= len(names):
                stack.pop()
                if frame[1] is not None and frame[2] is not None:
                    with contextlib.suppress(OSError):
                        api.CloseHandle(frame[1])
                    frame[1] = None
                    st_res, unl = _win_delete_object(
                        api, cur_lp, kind="dir", expected_dir_id=frame[2]
                    )
                    unlocked = unlocked or unl
                    if st_res != "ok":
                        return (st_res, unlocked)
                continue

            entry_name = names[idx]
            frame[4] = idx + 1
            entry_lp = os.path.join(cur_lp, entry_name)
            try:
                est = os.lstat(entry_lp)
            except FileNotFoundError:
                continue
            except OSError as err:
                return (
                    ("retry", unlocked)
                    if getattr(err, "winerror", None) in _WIN_SHARING_ERRORS
                    else ("abort", False)
                )

            if _is_reparse_or_link(est) or not stat.S_ISDIR(est.st_mode):
                kind: Literal["file", "reparse"] = "reparse" if _is_reparse_or_link(est) else "file"
                st_res, unl = _win_delete_object(api, entry_lp, kind=kind)
                unlocked = unlocked or unl
                if st_res != "ok":
                    return (st_res, unlocked)
                continue

            sh = api.CreateFileW(
                entry_lp,
                _WIN_PIN_ACCESS,
                _WIN_SHARE_NO_DELETE,
                None,
                _WIN_OPEN_EXISTING,
                _WIN_DIR_FLAGS,
                None,
            )
            if not sh or sh == _VP(-1).value:
                err_code = api.last_error()
                if err_code in _WIN_NOT_FOUND_ERRORS:
                    continue
                return ("retry", unlocked) if err_code in _WIN_SHARING_ERRORS else ("abort", False)
            try:
                bhfi = _win_handle_info(api, sh)
                sid = _win_handle_identity(sh)
                _require_win(_win_is_real_dir_attrs(int(bhfi.attrs)) and sid == _stat_identity(est))
                with os.scandir(entry_lp) as sub_it:
                    sub_names = [e.name for e in sub_it]
            except OSError as err:
                with contextlib.suppress(OSError):
                    api.CloseHandle(sh)
                return (
                    ("retry", unlocked)
                    if getattr(err, "winerror", None) in _WIN_SHARING_ERRORS
                    else ("abort", False)
                )
            stack.append([entry_lp, sh, sid, sub_names, 0])
        return ("ok", unlocked)
    finally:
        for frame in stack:
            if frame[1] is not None:
                with contextlib.suppress(OSError):
                    api.CloseHandle(frame[1])


def _remove_owned_tree_windows(
    parent: Path,
    path: Path,
    *,
    parent_identity: DirIdentity,
    expected_identity: DirIdentity,
    pin: PinnedDir | None,
    parent_pin: PinnedDir | None,
    attempts: int,
    max_unlock_passes: int,
    require_empty: bool,
    on_tampering: Callable[[], None] | None,
) -> bool:
    api = _win_fs_api()
    parent_lp, root_lp = _win_long_path(parent), _win_long_path(path)
    max_attempts, max_unlocks = max(1, attempts), max(1, max_unlock_passes)
    transient_failures = unlock_passes = 0
    parent_h: int | None = None
    owned_parent_h = False

    try:
        if parent_pin is not None:
            if parent_pin.is_closed or parent_pin.handle is None:
                return False
            parent_h = parent_pin.handle
        else:
            parent_h = api.CreateFileW(
                parent_lp,
                _WIN_PIN_ACCESS,
                _WIN_SHARE_NO_DELETE,
                None,
                _WIN_OPEN_EXISTING,
                _WIN_DIR_FLAGS,
                None,
            )
            if not parent_h or parent_h == _VP(-1).value:
                return False
            owned_parent_h = True

        while True:
            if not _win_verify_parent_handle(parent_lp, parent_h, parent_identity):
                return False
            root_h: int | None = None
            owned_root_h = False
            real_unlock_progress = False
            try:
                if pin is not None:
                    if pin.is_closed or pin.handle is None:
                        return False
                    root_h = pin.handle
                    if _win_handle_identity(
                        root_h
                    ) != expected_identity or not _win_lstat_matches_dir(
                        root_lp, expected_identity
                    ):
                        _notify_tampering(on_tampering)
                        return False
                else:
                    root_h = api.CreateFileW(
                        root_lp,
                        _WIN_PIN_ACCESS,
                        _WIN_SHARE_NO_DELETE,
                        None,
                        _WIN_OPEN_EXISTING,
                        _WIN_DIR_FLAGS,
                        None,
                    )
                    if not root_h or root_h == _VP(-1).value:
                        err_code = api.last_error()
                        if err_code in _WIN_NOT_FOUND_ERRORS:
                            return _win_verify_parent_handle(parent_lp, parent_h, parent_identity)
                        if err_code not in _WIN_SHARING_ERRORS:
                            return False
                        root_h = None
                    else:
                        owned_root_h = True
                        bhfi = _win_handle_info(api, root_h)
                        if (
                            not _win_is_real_dir_attrs(int(bhfi.attrs))
                            or _win_handle_identity(root_h) != expected_identity
                            or not _win_lstat_matches_dir(root_lp, expected_identity)
                        ):
                            _notify_tampering(on_tampering)
                            return False

                if root_h is not None:
                    status, unlocked = _win_clear_children_iter(
                        api, root_lp, require_empty=require_empty
                    )
                    if status == "abort":
                        return False
                    if status == "ok":
                        with os.scandir(root_lp) as it:
                            if any(True for _ in it):
                                status = "retry"
                    if status == "retry":
                        real_unlock_progress = unlocked
                    else:
                        if not _win_verify_parent_handle(parent_lp, parent_h, parent_identity):
                            return False
                        # One-shot final empty-dir handoff: release pin/root handle and open del_h.
                        if pin is not None:
                            pin.close()
                        elif owned_root_h:
                            api.CloseHandle(root_h)
                            owned_root_h = False
                        root_h = None
                        del_h = api.CreateFileW(
                            root_lp,
                            _WIN_DELETE_ACCESS,
                            _WIN_SHARE_NO_DELETE,
                            None,
                            _WIN_OPEN_EXISTING,
                            _WIN_DIR_FLAGS,
                            None,
                        )
                        if not del_h or del_h == _VP(-1).value:
                            return False
                        try:
                            bhfi_d = _win_handle_info(api, del_h)
                            if (
                                not _win_is_real_dir_attrs(int(bhfi_d.attrs))
                                or _win_handle_identity(del_h) != expected_identity
                            ):
                                _notify_tampering(on_tampering)
                                return False
                            with os.scandir(root_lp) as it:
                                if any(True for _ in it):
                                    return False
                            _win_clear_readonly_handle(api, del_h, int(bhfi_d.attrs))
                            _win_dispose_handle(api, del_h)
                        except OSError:
                            return False
                        finally:
                            with contextlib.suppress(OSError):
                                api.CloseHandle(del_h)
                        if not _win_verify_parent_handle(parent_lp, parent_h, parent_identity):
                            return False
                        try:
                            os.lstat(root_lp)
                        except FileNotFoundError:
                            return True
                        except OSError:
                            return False
                        _notify_tampering(on_tampering)
                        return False
            finally:
                if owned_root_h and root_h is not None:
                    with contextlib.suppress(OSError):
                        api.CloseHandle(root_h)

            if real_unlock_progress:
                if unlock_passes >= max_unlocks:
                    return False
                unlock_passes += 1
            else:
                transient_failures += 1
                if transient_failures >= max_attempts:
                    return False
                sleep(0.2 * transient_failures)
    finally:
        if owned_parent_h and parent_h is not None:
            with contextlib.suppress(OSError):
                api.CloseHandle(parent_h)


def remove_owned_tree(
    parent: Path,
    path: Path,
    *,
    parent_identity: DirIdentity,
    expected_identity: DirIdentity,
    pin: PinnedDir | None = None,
    parent_pin: PinnedDir | None = None,
    attempts: int = 3,
    max_unlock_passes: int = 64,
    require_empty: bool = False,
    on_tampering: Callable[[], None] | None = None,
) -> bool:
    """Iteratively remove a verified, identity-pinned direct child directory tree."""
    try:
        if not _valid_identity_tuple(parent_identity) or not _valid_identity_tuple(
            expected_identity
        ):
            return False
        child_name = _is_direct_child_lexical(parent, path)
        if child_name is None:
            return False
        if os.name == "nt":
            return _remove_owned_tree_windows(
                parent,
                path,
                parent_identity=parent_identity,
                expected_identity=expected_identity,
                pin=pin,
                parent_pin=parent_pin,
                attempts=attempts,
                max_unlock_passes=max_unlock_passes,
                require_empty=require_empty,
                on_tampering=on_tampering,
            )
        return _remove_owned_tree_posix(
            parent,
            child_name,
            parent_identity=parent_identity,
            expected_identity=expected_identity,
            pin=pin,
            parent_pin=parent_pin,
            attempts=attempts,
            max_unlock_passes=max_unlock_passes,
            require_empty=require_empty,
            on_tampering=on_tampering,
        )
    except (OSError, RuntimeError):
        return False


def _environment(
    check: VerificationCheck, run_dir: Path, temp_root: Path
) -> tuple[dict[str, str], PinnedDir, PinnedDir]:
    _rreq(not (set(check.environment) - {"COVERAGE_FILE"}), "RUNNER_ENV_INVALID")
    entries = [e for e in os.defpath.split(os.pathsep) if e]
    if os.name == "posix":
        entries = list(
            dict.fromkeys(os.path.realpath(e) if os.path.isabs(e) else e for e in entries)
        )
    for prog in ("git", "ssh-keygen"):
        if (loc := shutil.which(prog)) and (d := str(Path(loc).resolve().parent)) not in entries:
            entries.append(d)
    env = {"PATH": os.pathsep.join(entries)}
    if os.name == "nt":
        env.update({k: v for k in ("SystemRoot", "ProgramData") if (v := os.environ.get(k))})
    if (cov := check.environment.get("COVERAGE_FILE")) is not None:
        p = Path(cov).resolve()
        _rreq(path_within(p, run_dir), "RUNNER_ENV_INVALID")
        env["COVERAGE_FILE"] = str(p)
    troot_pin: PinnedDir | None = None
    try:
        troot_pin = pin_existing_dir(temp_root)
        tdir_pin = create_private_dir(temp_root, "aiflow-check-", random_suffix=True)
    except OSError as err:
        if troot_pin is not None:
            troot_pin.close()
        raise ContractError(
            "Could not create owned temp directory", code="RUNNER_TEMP_ROOT_INVALID"
        ) from err
    return env | dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(tdir_pin.path)), tdir_pin, troot_pin


def _log_refs(check_id: str, sequence: int) -> tuple[str, str]:
    _rreq(_CHECK_ID_RE.fullmatch(check_id) is not None and sequence >= 1, "RUNNER_LOG_ID_INVALID")
    return f"{check_id}-{sequence:03d}.stdout.log", f"{check_id}-{sequence:03d}.stderr.log"


def _resolved_argv(argv: tuple[str, ...]) -> tuple[str, ...]:
    if Path(argv[0]).is_absolute():
        return argv
    prog = shutil.which(argv[0])
    if prog is None:
        adj = Path(sys.executable).resolve().parent / argv[0]
        prog = next((str(p) for p in (adj, adj.with_suffix(".exe")) if p.is_file()), None)
    return (prog, *argv[1:]) if prog is not None else argv


def _decode_generic_stream(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _use_windows_runner() -> bool:
    return os.name == "nt"


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    kpg, ksig = getattr(os, "killpg", None), getattr(signal, "SIGKILL", signal.SIGTERM)
    kpg(proc.pid, ksig) if callable(kpg) else proc.kill()


def _confirm_posix_group_empty(
    proc: subprocess.Popen[str], pgid: int, *, timeout: float = _POSIX_CLEANUP_TIMEOUT
) -> bool:
    killpg = getattr(os, "killpg", None)
    if not callable(killpg):
        return False
    deadline = monotonic() + max(0.0, timeout)
    while True:
        if proc.poll() is None:
            rem = deadline - monotonic()
            if rem <= 0:
                return False
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=min(0.05, rem))
            if proc.poll() is None:
                continue
        try:
            killpg(pgid, 0)
        except ProcessLookupError:
            return proc.poll() is not None
        except PermissionError:
            pass
        except OSError:
            return False
        rem = deadline - monotonic()
        if rem <= 0:
            return False
        sleep(min(0.02, rem))


def _run_child_posix(
    argv: tuple[str, ...], cwd: Path, env: dict[str, str], timeout: int
) -> _ChildOutcome:
    rc: int | None = None
    timed_out = exec_err = False
    stdout = stderr = ""
    kw: dict[str, Any] = dict(
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        start_new_session=True,
        creationflags=0,
    )
    try:
        proc = subprocess.Popen(list(_resolved_argv(argv)), **kw)
    except OSError as err:
        return _ChildOutcome(
            None,
            False,
            True,
            "",
            f"process execution unavailable: {err.__class__.__name__}",
            "not_started",
        )
    pgid = proc.pid
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
            stdout, stderr = proc.communicate(timeout=_POSIX_CLEANUP_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as err:
        exec_err = True
        stderr = f"{stderr}\nprocess execution failed: {err.__class__.__name__}".strip()
        with contextlib.suppress(OSError):
            _kill_tree(proc)
    cleanup: _CleanupState = (
        "confirmed"
        if _confirm_posix_group_empty(proc, pgid, timeout=_POSIX_CLEANUP_TIMEOUT)
        else "unknown"
    )
    return _ChildOutcome(rc, timed_out, exec_err, stdout, stderr, cleanup)


def _run_child_windows(
    argv: tuple[str, ...], cwd: Path, env: dict[str, str], timeout: int
) -> _ChildOutcome:
    out = _run_win32_job(
        _resolved_argv(argv),
        cwd=cwd,
        environment=env,
        timeout_seconds=timeout,
        collector=_UnboundedCollector(),
        creation_flags=_WIN32_GENERIC_FLAGS,
        deadline_includes_setup=False,
        collect_identity=False,
    )
    unconfirmed = out.cleanup == "unknown"
    rc = None if (unconfirmed or out.timed_out or out.execution_error) else out.returncode
    rec = out.receipt or {}
    diag: dict[str, object] = {
        "stage": out.stage,
        "error_class": out.error_class,
        "cleanup": out.cleanup,
        "timed_out": out.timed_out,
        "job_empty": bool(rec.get("job_empty", False)),
        "stdout_eof": bool(rec.get("stdout_eof", False)),
        "stderr_eof": bool(rec.get("stderr_eof", False)),
        "closed": bool(rec.get("closed", False)),
        "terminate_requested": bool(rec.get("terminate_requested", False)),
    }
    return _ChildOutcome(
        rc,
        out.timed_out,
        out.execution_error,
        _decode_generic_stream(out.stdout),
        _decode_generic_stream(out.stderr),
        out.cleanup,
        diag,
    )


def _run_child(
    argv: tuple[str, ...], cwd: Path, env: dict[str, str], timeout: int
) -> _ChildOutcome:
    if _use_windows_runner():
        return _run_child_windows(argv, cwd, env, timeout)
    return _run_child_posix(argv, cwd, env, timeout)


def _write_log(
    run_dir: Path,
    ref: str,
    text: str,
    *,
    sensitive_values: Sequence[str],
    extra_patterns: Sequence[str],
) -> tuple[str, bool]:
    target = run_dir / ref
    created = False
    try:
        with target.open("x", encoding="utf-8", newline="\n") as handle:
            created = True
            handle.write(
                redact_text(text, sensitive_values=sensitive_values, extra_patterns=extra_patterns)
            )
        return ref, False
    except OSError:
        if created:
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)
        return "", True


def run_execution(
    execution: VerificationExecution,
    checks: Mapping[str, VerificationCheck],
    *,
    run_dir: Path,
    allowed_run_root: Path,
    repository_root: Path,
    sequence: int,
    sensitive_values: Sequence[str] = (),
    extra_redaction_patterns: Sequence[str] = (),
) -> tuple[ProcessResult, ...]:
    """Execute a deduplicated argv once and return one parsed result per evidence category."""
    cids, e = execution.check_ids, execution
    _rreq(
        bool(cids) and len(set(cids)) == len(cids) and all(i in checks for i in cids),
        "RUNNER_EXECUTION_INVALID",
    )
    sel = tuple(checks[i] for i in cids)
    eq = (e.argv, e.cwd, e.environment, e.timeout_seconds)
    _rreq(
        all((c.argv, c.cwd, c.environment, c.timeout_seconds) == eq for c in sel),
        "RUNNER_EXECUTION_INVALID",
    )
    cr, rcwd = repository_root.resolve(), e.cwd.resolve()
    _rreq(cr.is_dir() and rcwd.is_dir() and path_within(rcwd, cr), "RUNNER_CWD_INVALID")
    troot, d = _temporary_root(), _validate_run_dir(run_dir, allowed_run_root)
    o_r, e_r = _log_refs(sel[0].check_id, sequence)
    env, tdir_pin, troot_pin = _environment(sel[0], d, troot)
    allow_cleanup = False
    try:
        sa, st = utc_timestamp(), monotonic()
        outcome = _run_child(e.argv, rcwd, env, e.timeout_seconds)
        if outcome.cleanup in ("confirmed", "not_started"):
            allow_cleanup = True
        dur, fa = round((monotonic() - st) * 1000), utc_timestamp()
        sv, ep = sensitive_values, extra_redaction_patterns
        o_ref, o_err = _write_log(d, o_r, outcome.stdout, sensitive_values=sv, extra_patterns=ep)
        e_ref, e_err = _write_log(d, e_r, outcome.stderr, sensitive_values=sv, extra_patterns=ep)
        l_err = o_err or e_err
        s = _summary_paths(
            redact_command_summary(e.argv, sensitive_values=sv, extra_patterns=ep),
            repository_root=cr,
            run_dir=d,
        )
        cov, eid = (d / "coverage.xml").is_file(), e.execution_id
        out_list: list[ProcessResult] = []
        unconfirmed, to, e_err_flag = (
            outcome.cleanup == "unknown",
            outcome.timed_out,
            outcome.exec_error,
        )
        rc = None if (unconfirmed or to or e_err_flag) else outcome.returncode
        for chk in sel:
            if unconfirmed or to or e_err_flag:
                conc = "failed"
                r_c: str | None = (
                    "RUNNER_CLEANUP_UNCONFIRMED"
                    if unconfirmed
                    else ("RUNNER_TIMEOUT" if to else "RUNNER_EXECUTION_FAILED")
                )
            else:
                p = parse_check_result(
                    chk,
                    returncode=rc,
                    output=f"{outcome.stdout}\n{outcome.stderr}",
                    coverage_xml_exists=cov,
                )
                if p.conclusion != "passed":
                    conc, r_c = "failed", p.reason_code
                elif l_err:
                    conc, r_c = "failed", "RUNNER_LOG_WRITE_FAILED"
                else:
                    conc, r_c = p.conclusion, p.reason_code
            out_o, out_e = ("", "") if r_c == "RUNNER_LOG_WRITE_FAILED" else (o_ref, e_ref)
            out_list.append(
                ProcessResult(eid, chk.check_id, s, sa, fa, dur, rc, to, out_o, out_e, conc, r_c)
            )
        return tuple(out_list)
    finally:
        try:
            if allow_cleanup:
                with contextlib.suppress(OSError, RuntimeError):
                    remove_owned_tree(
                        troot_pin.path,
                        tdir_pin.path,
                        parent_identity=troot_pin.identity,
                        expected_identity=tdir_pin.identity,
                        pin=tdir_pin,
                        parent_pin=troot_pin,
                    )
        finally:
            tdir_pin.close()
            troot_pin.close()


_H, _DW, _B, _VP = c.c_void_p, c.c_uint32, c.c_int32, c.c_void_p
_WP, _SZ, _LL, _ULL, _P = c.c_wchar_p, c.c_size_t, c.c_longlong, c.c_ulonglong, c.POINTER
_TM: dict[str, Any] = {
    "H": _H,
    "DW": _DW,
    "B": _B,
    "VP": _VP,
    "WP": _WP,
    "SZ": _SZ,
    "LL": _LL,
    "ULL": _ULL,
    "U16": c.c_uint16,
}


def _cs(name: str, spec: str) -> Any:
    fields: list[tuple[str, Any]] = []
    for grp in spec.split(";"):
        names, tk = grp.rsplit(":", 1)
        fields.extend((f, _TM[tk]) for f in names.split())
    return type(name, (c.Structure,), {"_fields_": fields})


_SecAttr = _cs("SA", "length:DW;descriptor:VP;inherit:B")
_StartupInfo = _cs(
    "SI",
    "cb:DW;reserved desktop title:WP;x y xsize ysize xcount ycount fill flags:DW;"
    "show reserved_size:U16;reserved_bytes stdin stdout stderr:VP",
)
_StartupInfoEx = type(
    "SIEX", (c.Structure,), {"_fields_": [("startup", _StartupInfo), ("attributes", _VP)]}
)
_ProcInfo = _cs("PI", "process thread:VP;process_id thread_id:DW")
_FileTime = _cs("FT", "low high:DW")
_BasicLimit = _cs(
    "BL",
    "process_time job_time:LL;flags:DW;min_working_set max_working_set:SZ;"
    "active_limit:DW;affinity:SZ;priority scheduling:DW",
)
_IoCounters = _cs(
    "IO", "read_operations write_operations other_operations read_bytes write_bytes other_bytes:ULL"
)
_ExtLimit = type(
    "EL",
    (c.Structure,),
    {
        "_fields_": [
            ("basic", _BasicLimit),
            ("io", _IoCounters),
            *(
                (k, _SZ)
                for k in ("process_memory", "job_memory", "peak_process_memory", "peak_job_memory")
            ),
        ]
    },
)
_Accounting = _cs(
    "AC", "user kernel period_user period_kernel:LL;faults total active terminated:DW"
)
_ByHandleFileInfo = _cs(
    "BHFI",
    "attrs ct_lo ct_hi at_lo at_hi wt_lo wt_hi vol_sn size_hi size_lo links idx_hi idx_lo:DW",
)
_FileIdInfo = type(
    "FIDI", (c.Structure,), {"_fields_": [("vol_sn", _ULL), ("file_id", c.c_ubyte * 16)]}
)
_FileBasicInfo = _cs("FBI", "created accessed written changed:LL;attrs:DW")
_FileDispositionInfo = type("FDI", (c.Structure,), {"_fields_": [("delete_file", c.c_ubyte)]})
_SidAndAttributes = _cs("SIDATTR", "sid:VP;attrs:DW")
_TokenUser = type("TOKUSR", (c.Structure,), {"_fields_": [("user", _SidAndAttributes)]})
_AclSizeInfo = _cs("ACLSZ", "ace_count bytes_in_use bytes_free:DW")
_AceHeader = type(
    "ACEHDR",
    (c.Structure,),
    {"_fields_": [("ace_type", c.c_ubyte), ("ace_flags", c.c_ubyte), ("ace_size", c.c_uint16)]},
)
_AccessAllowedAce = type(
    "AAACE",
    (c.Structure,),
    {"_fields_": [("header", _AceHeader), ("mask", _DW), ("sid_start", _DW)]},
)

_WIN_FS_K32_SPECS: dict[str, tuple[object, list[object]]] = {
    "CreateDirectoryW": (_B, [_WP, _VP]),
    "CreateFileW": (_H, [_WP, _DW, _DW, _VP, _DW, _DW, _H]),
    "CloseHandle": (_B, [_H]),
    "GetFileInformationByHandle": (_B, [_H, _VP]),
    "GetFileInformationByHandleEx": (_B, [_H, _DW, _VP, _DW]),
    "SetFileInformationByHandle": (_B, [_H, _DW, _VP, _DW]),
    "GetCurrentProcess": (_H, []),
    "LocalFree": (_H, [_VP]),
}
_WIN_FS_ADV_SPECS: dict[str, tuple[object, list[object]]] = {
    "OpenProcessToken": (_B, [_H, _DW, _P(_H)]),
    "GetTokenInformation": (_B, [_H, _DW, _VP, _DW, _P(_DW)]),
    "ConvertSidToStringSidW": (_B, [_VP, _P(_VP)]),
    "ConvertStringSecurityDescriptorToSecurityDescriptorW": (_B, [_WP, _DW, _P(_VP), _VP]),
    "GetSecurityInfo": (_DW, [_H, _DW, _DW, _P(_VP), _VP, _P(_VP), _VP, _P(_VP)]),
    "GetSecurityDescriptorControl": (_B, [_VP, _P(c.c_uint16), _P(_DW)]),
    "GetSecurityDescriptorDacl": (_B, [_VP, _P(_B), _P(_VP), _P(_B)]),
    "GetAclInformation": (_B, [_VP, _VP, _DW, _DW]),
    "GetAce": (_B, [_VP, _DW, _P(_VP)]),
    "SetSecurityInfo": (_DW, [_H, _DW, _DW, _VP, _VP, _VP, _VP]),
}


class _WinFsApi:
    """Thin Win32 filesystem/security API holder (injectable seam for cross-OS tests)."""

    def __init__(self, k32: Any, adv32: Any, last_error: Callable[[], int]) -> None:
        self.last_error = last_error
        self.wstring_at = c.wstring_at
        for dll, specs in ((k32, _WIN_FS_K32_SPECS), (adv32, _WIN_FS_ADV_SPECS)):
            for name, (restype, argtypes) in specs.items():
                fn = getattr(dll, name)
                fn.restype, fn.argtypes = restype, argtypes
                setattr(self, name, fn)


_WIN_FS_CACHE: _WinFsApi | None = None


def _win_fs_api() -> Any:
    global _WIN_FS_CACHE
    if os.name != "nt":
        raise OSError("Windows filesystem API unavailable")
    if _WIN_FS_CACHE is None:
        k32 = getattr(c, "WinDLL")("kernel32", use_last_error=True)
        adv32 = getattr(c, "WinDLL")("advapi32", use_last_error=True)
        _WIN_FS_CACHE = _WinFsApi(k32, adv32, getattr(c, "get_last_error"))
    return _WIN_FS_CACHE


_WM: dict[str, Any] = {
    **_TM,
    "N": None,
    "SI": _StartupInfo,
    "PI": _ProcInfo,
    "SA": _SecAttr,
    "FT": _FileTime,
}
_WIN32_SPECS: dict[str, tuple[object, list[object]]] = {
    nm: (
        None if rt == "N" else _WM[rt],
        [_P(_WM[a[1:]]) if a[0] == "*" else _WM[a] for a in args.split()],
    )
    for nm, rt, args in (
        ("CreateJobObjectW", "H", "VP WP"),
        ("SetInformationJobObject", "B", "H DW VP DW"),
        ("QueryInformationJobObject", "B", "H DW VP DW *DW"),
        ("CreatePipe", "B", "*H *H *SA DW"),
        ("SetHandleInformation", "B", "H DW DW"),
        ("CreateFileW", "H", "WP DW DW *SA DW DW H"),
        ("InitializeProcThreadAttributeList", "B", "VP DW DW *SZ"),
        ("UpdateProcThreadAttribute", "B", "VP DW SZ VP SZ VP VP"),
        ("DeleteProcThreadAttributeList", "N", "VP"),
        ("CreateProcessW", "B", "WP WP VP VP B DW VP WP *SI *PI"),
        ("AssignProcessToJobObject", "B", "H H"),
        ("ResumeThread", "DW", "H"),
        ("PeekNamedPipe", "B", "H VP DW VP *DW VP"),
        ("ReadFile", "B", "H VP DW *DW VP"),
        ("TerminateJobObject", "B", "H DW"),
        ("TerminateProcess", "B", "H DW"),
        ("WaitForSingleObject", "DW", "H DW"),
        ("GetExitCodeProcess", "B", "H *DW"),
        ("CloseHandle", "B", "H"),
        ("IsProcessInJob", "B", "H H *B"),
        ("GetProcessTimes", "B", "H *FT *FT *FT *FT"),
    )
}


def _node_kernel() -> tuple[Any, Callable[[], int]]:
    """Private API seam: the same Win32 state machine runs with synthetic kernels in CI."""
    if os.name != "nt" or c.sizeof(_VP) != 8:
        raise OSError("Windows x64 process support unavailable")
    return getattr(c, "WinDLL")("kernel32", use_last_error=True), getattr(c, "get_last_error")


def _require_win(ok: object) -> None:
    if not ok:
        raise OSError("Windows process operation failed")


def _valid_win_args(
    argv: tuple[str, ...],
    cwd: Path,
    env: Mapping[str, str],
    to: int,
    max_b: int | None,
) -> bool:
    if (
        type(argv) is not tuple
        or not argv
        or any(not isinstance(a, str) or "\0" in a for a in argv)
    ):
        return False
    if (
        not Path(argv[0]).is_absolute()
        or not isinstance(cwd, Path)
        or not cwd.is_absolute()
        or "\0" in str(cwd)
    ):
        return False
    if type(to) is not int or to <= 0:
        return False
    if max_b is not None and (type(max_b) is not int or not 0 < max_b <= 1024 * 1024):
        return False
    if not isinstance(env, Mapping) or len({k.casefold() for k in env}) != len(env):
        return False
    return all(
        isinstance(k, str) and isinstance(v, str) and k and "=" not in k and "\0" not in k + v
        for k, v in env.items()
    )


def _run_win32_job(
    argv: tuple[str, ...],
    *,
    cwd: Path,
    environment: Mapping[str, str],
    timeout_seconds: int,
    collector: _StreamCollector,
    creation_flags: int,
    deadline_includes_setup: bool,
    collect_identity: bool,
    max_output_bytes: int | None = None,
) -> _Win32JobOutcome:
    """Shared Windows Job lifecycle for both Node bounded and generic verification runs."""
    try:
        if not _valid_win_args(argv, cwd, environment, timeout_seconds, max_output_bytes):
            return _Win32JobOutcome(
                None, False, b"", b"", "not_started", True, None, "validate", "ValueError"
            )
        if len((cmd_text := subprocess.list2cmdline(argv)).encode("utf-16-le")) > 65532:
            return _Win32JobOutcome(
                None, False, b"", b"", "not_started", True, None, "validate", "ValueError"
            )
        env_text = "\0".join(f"{k}={environment[k]}" for k in sorted(environment, key=str.casefold))
        (env_text + str(cwd)).encode("utf-16-le")
        deadline: float | None = monotonic() + timeout_seconds if deadline_includes_setup else None
        kernel, last_error = _node_kernel()
        win: dict[str, Any] = {}
        for name, (restype, argtypes) in _WIN32_SPECS.items():
            fn = getattr(kernel, name)
            fn.restype, fn.argtypes = restype, argtypes
            win[name] = fn
    except Exception as err:
        return _Win32JobOutcome(
            None, False, b"", b"", "not_started", True, None, "load_kernel", err.__class__.__name__
        )

    def cw(name: str, *args: Any) -> Any:
        res = win[name](*args)
        _require_win(res)
        return res

    ref, szof, ubuf = c.byref, c.sizeof, c.create_unicode_buffer
    job = null = attrs = None
    reads: list[int] = []
    writes: list[int] = []
    attrs_init = asgn = exec_err = tout = handle_close_err = False
    proc, cln = _ProcInfo(), "not_started"
    eof = [False, False]
    rc: int | None = None
    stage = "prepare"
    err_cls: str | None = None
    rkeys = (
        "created_suspended assigned initial_membership resumed job_empty "
        "stdout_eof stderr_eof terminate_requested closed"
    ).split()
    rec: dict[str, object] = dict.fromkeys(rkeys, False) | {
        "process_id": None,
        "creation_time_filetime": None,
    }

    def active_count() -> int:
        info = _Accounting()
        cw("QueryInformationJobObject", job, 1, ref(info), szof(info), None)
        rec["job_empty"] = info.active == 0
        return int(info.active)

    def drain() -> bool:
        progressed = False
        for idx, rh in enumerate(reads):
            if eof[idx]:
                continue
            avail = _DW()
            if not win["PeekNamedPipe"](rh, None, 0, None, ref(avail), None):
                if last_error() == 109:
                    eof[idx] = True
                    progressed = True
                    continue
                raise OSError("Pipe observation failed")
            if avail.value:
                cnt = collector.read_size(idx, avail.value)
                buf, got = c.create_string_buffer(cnt), _DW()
                cw("ReadFile", rh, buf, cnt, ref(got), None)
                _require_win(0 < got.value <= cnt)
                collector.record(idx, buf.raw[: got.value])
                progressed = True
        return progressed

    def completed() -> bool:
        nonlocal rc
        wc = win["WaitForSingleObject"](proc.process, 0)
        _require_win(wc in (0, 0x102))
        if wc == 0 and (active_count() == 0 if asgn else True) and all(eof):
            ec = _DW()
            cw("GetExitCodeProcess", proc.process, ref(ec))
            rc = int(ec.value)
            return True
        return False

    def close_writers(*, best_effort: bool = False) -> None:
        nonlocal exec_err, err_cls, handle_close_err
        errors: list[Exception] = []
        for handle in list(writes):
            try:
                cw("CloseHandle", handle)
                writes.remove(handle)
            except Exception as err:
                exec_err = True
                err_cls = err_cls or err.__class__.__name__
                handle_close_err = True
                errors.append(err)
        if errors and not best_effort:
            raise errors[0]

    try:
        stage = "create_job"
        job = cw("CreateJobObjectW", None, None)
        limits, obs = _ExtLimit(), _ExtLimit()
        limits.basic.flags = 0x2000
        cw("SetInformationJobObject", job, 9, ref(limits), szof(limits))
        cw("QueryInformationJobObject", job, 9, ref(obs), szof(obs), None)
        _require_win(obs.basic.flags == 0x2000)
        stage = "create_handles"
        sec = _SecAttr(szof(_SecAttr), None, True)
        for _ in range(2):
            rd, wr = _H(), _H()
            cw("CreatePipe", ref(rd), ref(wr), ref(sec), 0)
            assert rd.value is not None and wr.value is not None
            reads.append(rd.value)
            writes.append(wr.value)
            cw("SetHandleInformation", rd, 1, 0)
        null = win["CreateFileW"]("NUL", 0x80000000, 3, ref(sec), 3, 0, None)
        _require_win(null and null != _VP(-1).value)
        sz = _SZ()
        win["InitializeProcThreadAttributeList"](None, 1, 0, ref(sz))
        _require_win(sz.value)
        abuf = c.create_string_buffer(sz.value)
        attrs = c.cast(abuf, _VP)
        cw("InitializeProcThreadAttributeList", attrs, 1, 0, ref(sz))
        attrs_init = True
        inh = (_H * 3)(null, *writes)
        cw("UpdateProcThreadAttribute", attrs, 0, 0x20002, c.cast(inh, _VP), szof(inh), None, None)
        si = _StartupInfoEx()
        si.startup.cb, si.startup.flags, si.attributes = szof(si), 0x100, attrs
        si.startup.stdin, si.startup.stdout, si.startup.stderr = null, *writes
        a = (
            argv[0],
            ubuf(cmd_text),
            None,
            None,
            True,
            creation_flags,
            ubuf(env_text + "\0\0"),
            str(cwd),
            ref(si.startup),
            ref(proc),
        )
        stage = "create_process"
        cw("CreateProcessW", *a)
        cln, rec["created_suspended"], rec["process_id"] = "unknown", True, int(proc.process_id)
        _require_win(proc.process_id)
        if collect_identity:
            cr, ex, kt, ut = (_FileTime() for _ in range(4))
            cw("GetProcessTimes", proc.process, ref(cr), ref(ex), ref(kt), ref(ut))
            ctime = (int(cr.high) << 32) | int(cr.low)
            _require_win(ctime)
            rec["creation_time_filetime"] = ctime
        stage = "assign_job"
        cw("AssignProcessToJobObject", job, proc.process)
        asgn = rec["assigned"] = True
        mem = _B()
        cw("IsProcessInJob", proc.process, job, ref(mem))
        _require_win(mem.value and active_count() == 1)
        rec["initial_membership"] = True
        close_writers()
        stage = "resume"
        if deadline is None:
            deadline = monotonic() + timeout_seconds
        elif monotonic() >= deadline:
            tout = True
            raise TimeoutError("Process preparation exhausted the deadline")
        _require_win(win["ResumeThread"](proc.thread) == 1)
        rec["resumed"] = True
        stage = "wait"
        while True:
            progressed = drain()
            done = completed()
            tout |= monotonic() >= deadline
            if tout or collector.stop_requested():
                break
            if done:
                cln = "confirmed"
                break
            if not progressed:
                sleep(0.005)
    except Exception as err:
        exec_err = True
        err_cls = err.__class__.__name__
    finally:
        if proc.process and cln != "confirmed":
            stage = "cleanup"
            stop_dl = monotonic() + 5
            try:
                rec["terminate_requested"] = True
                if not (
                    win["TerminateJobObject"](job, 138)
                    if asgn
                    else win["TerminateProcess"](proc.process, 138)
                ):
                    exec_err = True
                    err_cls = err_cls or "OSError"
                close_writers(best_effort=True)
                while True:
                    progressed = drain()
                    done = completed()
                    now = monotonic()
                    if now >= stop_dl:
                        exec_err = True
                        err_cls = err_cls or "TimeoutError"
                        break
                    if done:
                        if not handle_close_err:
                            cln = "confirmed"
                        break
                    if not progressed:
                        sleep(min(0.005, stop_dl - now))
            except Exception as err:
                exec_err = True
                err_cls = err_cls or err.__class__.__name__
        all_closed = True
        for item in (*writes, *reads, null, proc.thread, proc.process, job):
            if item and item != _VP(-1).value:
                try:
                    cw("CloseHandle", item)
                except Exception as err:
                    exec_err = True
                    err_cls = err_cls or err.__class__.__name__
                    if proc.process:
                        cln = "unknown"
                    try:
                        cw("CloseHandle", item)
                    except Exception:
                        all_closed = False
        if attrs_init:
            try:
                win["DeleteProcThreadAttributeList"](attrs)
            except Exception as err:
                exec_err, all_closed = True, False
                err_cls = err_cls or err.__class__.__name__
                if proc.process:
                    cln = "unknown"
        rec["stdout_eof"], rec["stderr_eof"], rec["closed"] = *eof, all_closed
    return _Win32JobOutcome(
        rc,
        tout,
        bytes(collector.streams[0]),
        bytes(collector.streams[1]),
        cast_cleanup(cln),
        exec_err,
        rec,
        stage,
        err_cls,
    )


def run_node_process(
    argv: tuple[str, ...],
    *,
    cwd: Path,
    environment: Mapping[str, str],
    timeout_seconds: int,
    max_output_bytes: int = 1024 * 1024,
) -> NodeProcessResult:
    """Run a caller-authenticated command in a new Windows Job with bounded output."""
    if type(max_output_bytes) is not int or not 0 < max_output_bytes <= 1024 * 1024:
        return NodeProcessResult(None, False, b"", b"", False, False, "not_started", True, None)
    collector = _BoundedCollector(max_output_bytes)
    out = _run_win32_job(
        argv,
        cwd=cwd,
        environment=environment,
        timeout_seconds=timeout_seconds,
        collector=collector,
        creation_flags=_WIN32_NODE_FLAGS,
        deadline_includes_setup=True,
        collect_identity=True,
        max_output_bytes=max_output_bytes,
    )
    return NodeProcessResult(
        out.returncode,
        out.timed_out,
        out.stdout,
        out.stderr,
        collector.overflow[0],
        collector.overflow[1],
        out.cleanup,
        out.execution_error,
        out.receipt,
    )


def cast_cleanup(val: str) -> Literal["confirmed", "unknown", "not_started"]:
    assert val in {"confirmed", "unknown", "not_started"}
    return val  # type: ignore[return-value]
