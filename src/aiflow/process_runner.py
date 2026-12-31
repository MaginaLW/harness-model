"""Shell-free verification execution with minimal environments and redacted logs."""

from __future__ import annotations

import contextlib
import ctypes as c
import os
import re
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
_WIN32_NODE_FLAGS = 0x08080404
_WIN32_GENERIC_FLAGS = 0x08080604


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


def _environment(check: VerificationCheck, run_dir: Path, temp_root: Path) -> dict[str, str]:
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
    try:
        tdir = Path(tempfile.mkdtemp(prefix="aiflow-check-", dir=temp_root))
    except OSError as err:
        raise ContractError(
            "Could not create owned temp directory", code="RUNNER_TEMP_ROOT_INVALID"
        ) from err
    return env | dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(tdir))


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


def _run_child_posix(
    argv: tuple[str, ...], cwd: Path, env: dict[str, str], timeout: int
) -> _ChildOutcome:
    rc: int | None = None
    timed_out = exec_err = False
    stdout = stderr = ""
    cleanup: _CleanupState = "confirmed"
    try:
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
        proc = subprocess.Popen(list(_resolved_argv(argv)), **kw)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
            stdout, stderr = proc.communicate()
    except OSError as err:
        exec_err, cleanup = True, "not_started"
        stderr = f"process execution unavailable: {err.__class__.__name__}"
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
    env, (o_r, e_r) = _environment(sel[0], d, troot), _log_refs(sel[0].check_id, sequence)
    sa, st = utc_timestamp(), monotonic()
    outcome = _run_child(e.argv, rcwd, env, e.timeout_seconds)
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
