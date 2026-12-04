"""Shell-free verification execution with minimal environments and redacted logs."""

from __future__ import annotations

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
    cleanup: Literal["confirmed", "unknown", "not_started"]
    execution_error: bool
    receipt: Mapping[str, object] | None = None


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


def _environment(check: VerificationCheck, run_dir: Path, temporary_root: Path) -> dict[str, str]:
    _rreq(not (set(check.environment) - {"COVERAGE_FILE"}), "RUNNER_ENV_INVALID")
    entries = [e for e in os.defpath.split(os.pathsep) if e]
    if os.name == "posix":
        entries = list(
            dict.fromkeys(os.path.realpath(e) if os.path.isabs(e) else e for e in entries)
        )
    for prog in ("git", "ssh-keygen"):
        if (loc := shutil.which(prog)) is not None and (
            d := str(Path(loc).resolve().parent)
        ) not in entries:
            entries.append(d)
    env = {"PATH": os.pathsep.join(entries)}
    if os.name == "nt":
        for k in ("SystemRoot", "ProgramData"):
            if v := os.environ.get(k):
                env[k] = v
    if (cov := check.environment.get("COVERAGE_FILE")) is not None:
        p = Path(cov).resolve()
        _rreq(path_within(p, run_dir), "RUNNER_ENV_INVALID")
        env["COVERAGE_FILE"] = str(p)
    try:
        tdir = Path(tempfile.mkdtemp(prefix="aiflow-check-", dir=temporary_root))
    except OSError as err:
        raise ContractError(
            "Could not create owned temp directory", code="RUNNER_TEMP_ROOT_INVALID"
        ) from err
    env.update({k: str(tdir) for k in ("TEMP", "TMP", "TMPDIR")})
    return env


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


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        tk = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            r = subprocess.run(
                [str(tk), "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
                check=False,
                shell=False,
            )
            if r.returncode != 0:
                proc.kill()
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
    else:
        kpg, ksig = getattr(os, "killpg", None), getattr(signal, "SIGKILL", signal.SIGTERM)
        kpg(proc.pid, ksig) if callable(kpg) else proc.kill()


def _run_child(
    argv: tuple[str, ...], cwd: Path, env: dict[str, str], timeout: int
) -> tuple[int | None, bool, bool, str, str]:
    rc: int | None = None
    timed_out = exec_err = False
    stdout = stderr = ""
    try:
        cf = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP") if os.name == "nt" else 0
        proc = subprocess.Popen(
            list(_resolved_argv(argv)),
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            start_new_session=os.name != "nt",
            creationflags=cf,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
            stdout, stderr = proc.communicate()
    except OSError as err:
        exec_err, stderr = True, f"process execution unavailable: {err.__class__.__name__}"
    return rc, timed_out, exec_err, stdout, stderr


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
    cids = execution.check_ids
    _rreq(bool(cids) and len(set(cids)) == len(cids), "RUNNER_EXECUTION_INVALID")
    try:
        sel = tuple(checks[i] for i in cids)
    except KeyError as err:
        raise ContractError(
            _ERR_MSGS["RUNNER_EXECUTION_INVALID"], code="RUNNER_EXECUTION_INVALID"
        ) from err
    same = bool(sel) and all(
        c.argv == execution.argv
        and c.cwd == execution.cwd
        and c.environment == execution.environment
        and c.timeout_seconds == execution.timeout_seconds
        for c in sel
    )
    _rreq(same, "RUNNER_EXECUTION_INVALID")
    cwd_root, real_cwd = repository_root.resolve(), execution.cwd.resolve()
    _rreq(
        cwd_root.is_dir() and real_cwd.is_dir() and path_within(real_cwd, cwd_root),
        "RUNNER_CWD_INVALID",
    )
    temp_root = _temporary_root()
    directory = _validate_run_dir(run_dir, allowed_run_root)
    env = _environment(sel[0], directory, temp_root)
    _rreq(not any(c.environment != sel[0].environment for c in sel), "RUNNER_EXECUTION_INVALID")
    out_ref, err_ref = _log_refs(sel[0].check_id, sequence)
    s_at, started = utc_timestamp(), monotonic()
    rc, tout, e_err, stdout, stderr = _run_child(
        execution.argv, real_cwd, env, execution.timeout_seconds
    )
    dur, f_at, log_err = round((monotonic() - started) * 1000), utc_timestamp(), False
    try:
        for ref, text in ((out_ref, stdout), (err_ref, stderr)):
            with (directory / ref).open("x", encoding="utf-8", newline="\n") as h:
                h.write(
                    redact_text(
                        text,
                        sensitive_values=sensitive_values,
                        extra_patterns=extra_redaction_patterns,
                    )
                )
    except OSError:
        log_err = True
    csum = redact_command_summary(
        execution.argv, sensitive_values=sensitive_values, extra_patterns=extra_redaction_patterns
    )
    summary, cov_ok = (
        _summary_paths(csum, repository_root=cwd_root, run_dir=directory),
        (directory / "coverage.xml").is_file(),
    )
    eid, out_list = execution.execution_id, []
    for chk in sel:
        p = (
            None
            if tout or e_err
            else parse_check_result(
                chk, returncode=rc, output=f"{stdout}\n{stderr}", coverage_xml_exists=cov_ok
            )
        )
        conc = "failed" if tout or e_err or log_err else (p.conclusion if p else "failed")
        if tout:
            rc_code: str | None = "RUNNER_TIMEOUT"
        elif e_err:
            rc_code = "RUNNER_EXECUTION_FAILED"
        elif log_err:
            rc_code = "RUNNER_LOG_WRITE_FAILED"
        else:
            rc_code = p.reason_code if p else None
        out_list.append(
            ProcessResult(
                eid,
                chk.check_id,
                summary,
                s_at,
                f_at,
                dur,
                rc,
                tout,
                out_ref,
                err_ref,
                conc,
                rc_code,
            )
        )
    return tuple(out_list)


def _cs(name: str, *groups: tuple[str, Any]) -> Any:
    return type(
        name, (c.Structure,), {"_fields_": [(f, t) for ns, t in groups for f in ns.split()]}
    )


_H, _DW, _B, _VP = c.c_void_p, c.c_uint32, c.c_int32, c.c_void_p
_WP, _SZ, _LL, _ULL, _P = c.c_wchar_p, c.c_size_t, c.c_longlong, c.c_ulonglong, c.POINTER
_SecAttr = _cs("SA", ("length", _DW), ("descriptor", _VP), ("inherit", _B))
_StartupInfo = _cs(
    "SI",
    ("cb", _DW),
    ("reserved desktop title", _WP),
    ("x y xsize ysize xcount ycount fill flags", _DW),
    ("show reserved_size", c.c_uint16),
    ("reserved_bytes stdin stdout stderr", _VP),
)
_StartupInfoEx = _cs("SIEX", ("startup", _StartupInfo), ("attributes", _VP))
_ProcInfo = _cs("PI", ("process thread", _VP), ("process_id thread_id", _DW))
_FileTime = _cs("FT", ("low high", _DW))
_BasicLimit = _cs(
    "BL",
    ("process_time job_time", _LL),
    ("flags", _DW),
    ("min_working_set max_working_set", _SZ),
    ("active_limit", _DW),
    ("affinity", _SZ),
    ("priority scheduling", _DW),
)
_IoCounters = _cs(
    "IO",
    ("read_operations write_operations other_operations read_bytes write_bytes other_bytes", _ULL),
)
_ExtLimit = _cs(
    "EL",
    ("basic", _BasicLimit),
    ("io", _IoCounters),
    ("process_memory job_memory peak_process_memory peak_job_memory", _SZ),
)
_Accounting = _cs(
    "AC", ("user kernel period_user period_kernel", _LL), ("faults total active terminated", _DW)
)

_WIN32_SPECS: dict[str, tuple[object, list[object]]] = {
    "CreateJobObjectW": (_H, [_VP, _WP]),
    "SetInformationJobObject": (_B, [_H, _DW, _VP, _DW]),
    "QueryInformationJobObject": (_B, [_H, _DW, _VP, _DW, _P(_DW)]),
    "CreatePipe": (_B, [_P(_H), _P(_H), _P(_SecAttr), _DW]),
    "SetHandleInformation": (_B, [_H, _DW, _DW]),
    "CreateFileW": (_H, [_WP, _DW, _DW, _P(_SecAttr), _DW, _DW, _H]),
    "InitializeProcThreadAttributeList": (_B, [_VP, _DW, _DW, _P(_SZ)]),
    "UpdateProcThreadAttribute": (_B, [_VP, _DW, _SZ, _VP, _SZ, _VP, _VP]),
    "DeleteProcThreadAttributeList": (None, [_VP]),
    "CreateProcessW": (
        _B,
        [_WP, _WP, _VP, _VP, _B, _DW, _VP, _WP, _P(_StartupInfo), _P(_ProcInfo)],
    ),
    "AssignProcessToJobObject": (_B, [_H, _H]),
    "ResumeThread": (_DW, [_H]),
    "PeekNamedPipe": (_B, [_H, _VP, _DW, _VP, _P(_DW), _VP]),
    "ReadFile": (_B, [_H, _VP, _DW, _P(_DW), _VP]),
    "TerminateJobObject": (_B, [_H, _DW]),
    "TerminateProcess": (_B, [_H, _DW]),
    "WaitForSingleObject": (_DW, [_H, _DW]),
    "GetExitCodeProcess": (_B, [_H, _P(_DW)]),
    "CloseHandle": (_B, [_H]),
    "IsProcessInJob": (_B, [_H, _H, _P(_B)]),
    "GetProcessTimes": (_B, [_H, *([_P(_FileTime)] * 4)]),
}


def _node_kernel() -> tuple[Any, Callable[[], int]]:
    """Private API seam: the same Win32 state machine runs with synthetic kernels in CI."""
    if os.name != "nt" or c.sizeof(_VP) != 8:
        raise OSError("Windows x64 process support unavailable")
    return getattr(c, "WinDLL")("kernel32", use_last_error=True), getattr(c, "get_last_error")


def _require_win(ok: object) -> None:
    if not ok:
        raise OSError("Windows process operation failed")


def _valid_node_args(
    argv: tuple[str, ...], cwd: Path, env: Mapping[str, str], to: int, max_b: int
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
    if type(to) is not int or to <= 0 or type(max_b) is not int or not 0 < max_b <= 1024 * 1024:
        return False
    if not isinstance(env, Mapping) or len({k.casefold() for k in env}) != len(env):
        return False
    return all(
        isinstance(k, str) and isinstance(v, str) and k and "=" not in k and "\0" not in k + v
        for k, v in env.items()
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
    unavail = NodeProcessResult(None, False, b"", b"", False, False, "not_started", True)
    try:
        if not _valid_node_args(argv, cwd, environment, timeout_seconds, max_output_bytes):
            return unavail
        if len((cmd_text := subprocess.list2cmdline(argv)).encode("utf-16-le")) > 65532:
            return unavail
        env_text = "\0".join(f"{k}={environment[k]}" for k in sorted(environment, key=str.casefold))
        (env_text + str(cwd)).encode("utf-16-le")
        deadline = monotonic() + timeout_seconds
        kernel, last_error = _node_kernel()
        win: dict[str, Any] = {}
        for name, (restype, argtypes) in _WIN32_SPECS.items():
            fn = getattr(kernel, name)
            fn.restype, fn.argtypes = restype, argtypes
            win[name] = fn
    except Exception:
        return unavail

    def chk_win(name: str, *args: Any) -> Any:
        res = win[name](*args)
        _require_win(res)
        return res

    ref, szof, ubuf = c.byref, c.sizeof, c.create_unicode_buffer
    job = null = attrs = None
    reads: list[int] = []
    writes: list[int] = []
    attrs_init = assigned = exec_err = timed_out = False
    proc, cleanup = _ProcInfo(), "not_started"
    ovf, outs, eof = [False, False], [bytearray(), bytearray()], [False, False]
    rc: int | None = None
    rkeys = (
        "created_suspended",
        "assigned",
        "initial_membership",
        "resumed",
        "job_empty",
        "stdout_eof",
        "stderr_eof",
        "terminate_requested",
        "closed",
    )
    receipt: dict[str, object] = dict.fromkeys(rkeys, False) | {
        "process_id": None,
        "creation_time_filetime": None,
    }

    def active_count() -> int:
        info = _Accounting()
        chk_win("QueryInformationJobObject", job, 1, ref(info), szof(info), None)
        receipt["job_empty"] = info.active == 0
        return int(info.active)

    def drain() -> None:
        for idx, rh in enumerate(reads):
            if eof[idx]:
                continue
            avail = _DW()
            if not win["PeekNamedPipe"](rh, None, 0, None, ref(avail), None):
                if last_error() == 109:
                    eof[idx] = True
                    continue
                raise OSError("Pipe observation failed")
            if avail.value:
                rem = max_output_bytes - len(outs[idx])
                cnt = min(avail.value, 16384, 16384 if ovf[idx] else rem + 1)
                buf, got = c.create_string_buffer(cnt), _DW()
                chk_win("ReadFile", rh, buf, cnt, ref(got), None)
                _require_win(0 < got.value <= cnt)
                outs[idx].extend(buf.raw[: min(got.value, rem)])
                ovf[idx] |= got.value > rem

    def completed() -> bool:
        nonlocal rc
        wc = win["WaitForSingleObject"](proc.process, 0)
        _require_win(wc in (0, 0x102))
        if wc == 0 and (active_count() == 0 if assigned else True) and all(eof):
            ec = _DW()
            chk_win("GetExitCodeProcess", proc.process, ref(ec))
            rc = int(ec.value)
            return True
        return False

    def close_writers() -> None:
        while writes:
            chk_win("CloseHandle", writes[-1])
            writes.pop()

    try:
        job = chk_win("CreateJobObjectW", None, None)
        limits, obs = _ExtLimit(), _ExtLimit()
        limits.basic.flags = 0x2000
        chk_win("SetInformationJobObject", job, 9, ref(limits), szof(limits))
        chk_win("QueryInformationJobObject", job, 9, ref(obs), szof(obs), None)
        _require_win(obs.basic.flags == 0x2000)
        sec = _SecAttr(szof(_SecAttr), None, True)
        for _ in range(2):
            rd, wr = _H(), _H()
            chk_win("CreatePipe", ref(rd), ref(wr), ref(sec), 0)
            assert rd.value is not None and wr.value is not None
            reads.append(rd.value)
            writes.append(wr.value)
            chk_win("SetHandleInformation", rd, 1, 0)
        null = win["CreateFileW"]("NUL", 0x80000000, 3, ref(sec), 3, 0, None)
        _require_win(null and null != _VP(-1).value)
        sz = _SZ()
        win["InitializeProcThreadAttributeList"](None, 1, 0, ref(sz))
        _require_win(sz.value)
        abuf = c.create_string_buffer(sz.value)
        attrs = c.cast(abuf, _VP)
        chk_win("InitializeProcThreadAttributeList", attrs, 1, 0, ref(sz))
        attrs_init = True
        inh = (_H * 3)(null, *writes)
        chk_win(
            "UpdateProcThreadAttribute", attrs, 0, 0x20002, c.cast(inh, _VP), szof(inh), None, None
        )
        si = _StartupInfoEx()
        si.startup.cb, si.startup.flags, si.attributes = szof(si), 0x100, attrs
        si.startup.stdin, si.startup.stdout, si.startup.stderr = null, *writes
        cp_args = (
            argv[0],
            ubuf(cmd_text),
            None,
            None,
            True,
            0x08080404,
            ubuf(env_text + "\0\0"),
            str(cwd),
            ref(si.startup),
            ref(proc),
        )
        chk_win("CreateProcessW", *cp_args)
        cleanup, receipt["created_suspended"], receipt["process_id"] = (
            "unknown",
            True,
            int(proc.process_id),
        )
        _require_win(proc.process_id)
        cr, ex, kt, ut = (_FileTime() for _ in range(4))
        chk_win("GetProcessTimes", proc.process, ref(cr), ref(ex), ref(kt), ref(ut))
        ctime = (int(cr.high) << 32) | int(cr.low)
        _require_win(ctime)
        receipt["creation_time_filetime"] = ctime
        chk_win("AssignProcessToJobObject", job, proc.process)
        assigned = receipt["assigned"] = True
        mem = _B()
        chk_win("IsProcessInJob", proc.process, job, ref(mem))
        _require_win(mem.value and active_count() == 1)
        receipt["initial_membership"] = True
        close_writers()
        if monotonic() >= deadline:
            timed_out = True
            raise TimeoutError("Process preparation exhausted the deadline")
        _require_win(win["ResumeThread"](proc.thread) == 1)
        receipt["resumed"] = True
        while True:
            drain()
            done = completed()
            timed_out |= monotonic() >= deadline
            if timed_out or any(ovf):
                break
            if done:
                cleanup = "confirmed"
                break
            sleep(0.005)
    except Exception:
        exec_err = True
    finally:
        if proc.process and cleanup != "confirmed":
            try:
                close_writers()
                receipt["terminate_requested"] = True
                if not (
                    win["TerminateJobObject"](job, 138)
                    if assigned
                    else win["TerminateProcess"](proc.process, 138)
                ):
                    exec_err = True
                stop_dl = monotonic() + 5
                while not completed():
                    drain()
                    if monotonic() >= stop_dl:
                        exec_err = True
                        break
                    sleep(0.005)
                else:
                    cleanup = "confirmed"
            except Exception:
                exec_err = True
        all_closed = True
        for item in (*writes, *reads, null, proc.thread, proc.process, job):
            if item and item != _VP(-1).value:
                try:
                    chk_win("CloseHandle", item)
                except Exception:
                    exec_err = True
                    if proc.process:
                        cleanup = "unknown"
                    try:
                        chk_win("CloseHandle", item)
                    except Exception:
                        all_closed = False
        if attrs_init:
            try:
                win["DeleteProcThreadAttributeList"](attrs)
            except Exception:
                exec_err, all_closed = True, False
        receipt["stdout_eof"], receipt["stderr_eof"], receipt["closed"] = *eof, all_closed
    o0, o1 = bytes(outs[0]), bytes(outs[1])
    f0, f1 = ovf
    return NodeProcessResult(
        rc, timed_out, o0, o1, f0, f1, cast_cleanup(cleanup), exec_err, receipt
    )


def cast_cleanup(val: str) -> Literal["confirmed", "unknown", "not_started"]:
    assert val in {"confirmed", "unknown", "not_started"}
    return val  # type: ignore[return-value]
