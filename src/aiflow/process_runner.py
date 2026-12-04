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
        kw: dict[str, Any] = dict(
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
        proc = subprocess.Popen(list(_resolved_argv(argv)), **kw)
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
    rc, to, e_err, out_s, err_s = _run_child(e.argv, rcwd, env, e.timeout_seconds)
    dur, fa, l_err = round((monotonic() - st) * 1000), utc_timestamp(), False
    sv, ep = sensitive_values, extra_redaction_patterns
    try:
        for ref, txt in ((o_r, out_s), (e_r, err_s)):
            with (d / ref).open("x", encoding="utf-8", newline="\n") as h:
                h.write(redact_text(txt, sensitive_values=sv, extra_patterns=ep))
    except OSError:
        l_err = True
    s = _summary_paths(
        redact_command_summary(e.argv, sensitive_values=sv, extra_patterns=ep),
        repository_root=cr,
        run_dir=d,
    )
    cov, eid, out_list = (d / "coverage.xml").is_file(), e.execution_id, []
    for chk in sel:
        p = (
            None
            if to or e_err
            else parse_check_result(
                chk, returncode=rc, output=f"{out_s}\n{err_s}", coverage_xml_exists=cov
            )
        )
        conc = "failed" if to or e_err or l_err else (p.conclusion if p else "failed")
        r_c = (
            "RUNNER_TIMEOUT"
            if to
            else (
                "RUNNER_EXECUTION_FAILED"
                if e_err
                else ("RUNNER_LOG_WRITE_FAILED" if l_err else (p.reason_code if p else None))
            )
        )
        out_list.append(
            ProcessResult(eid, chk.check_id, s, sa, fa, dur, rc, to, o_r, e_r, conc, r_c)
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

    def cw(name: str, *args: Any) -> Any:
        res = win[name](*args)
        _require_win(res)
        return res

    ref, szof, ubuf = c.byref, c.sizeof, c.create_unicode_buffer
    job = null = attrs = None
    reads: list[int] = []
    writes: list[int] = []
    attrs_init = asgn = exec_err = tout = False
    proc, cln = _ProcInfo(), "not_started"
    ovf, outs, eof = [False, False], [bytearray(), bytearray()], [False, False]
    rc: int | None = None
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
                cw("ReadFile", rh, buf, cnt, ref(got), None)
                _require_win(0 < got.value <= cnt)
                outs[idx].extend(buf.raw[: min(got.value, rem)])
                ovf[idx] |= got.value > rem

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

    def close_writers() -> None:
        while writes:
            cw("CloseHandle", writes[-1])
            writes.pop()

    try:
        job = cw("CreateJobObjectW", None, None)
        limits, obs = _ExtLimit(), _ExtLimit()
        limits.basic.flags = 0x2000
        cw("SetInformationJobObject", job, 9, ref(limits), szof(limits))
        cw("QueryInformationJobObject", job, 9, ref(obs), szof(obs), None)
        _require_win(obs.basic.flags == 0x2000)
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
            0x08080404,
            ubuf(env_text + "\0\0"),
            str(cwd),
            ref(si.startup),
            ref(proc),
        )
        cw("CreateProcessW", *a)
        cln, rec["created_suspended"], rec["process_id"] = "unknown", True, int(proc.process_id)
        _require_win(proc.process_id)
        cr, ex, kt, ut = (_FileTime() for _ in range(4))
        cw("GetProcessTimes", proc.process, ref(cr), ref(ex), ref(kt), ref(ut))
        ctime = (int(cr.high) << 32) | int(cr.low)
        _require_win(ctime)
        rec["creation_time_filetime"] = ctime
        cw("AssignProcessToJobObject", job, proc.process)
        asgn = rec["assigned"] = True
        mem = _B()
        cw("IsProcessInJob", proc.process, job, ref(mem))
        _require_win(mem.value and active_count() == 1)
        rec["initial_membership"] = True
        close_writers()
        if monotonic() >= deadline:
            tout = True
            raise TimeoutError("Process preparation exhausted the deadline")
        _require_win(win["ResumeThread"](proc.thread) == 1)
        rec["resumed"] = True
        while True:
            drain()
            done = completed()
            tout |= monotonic() >= deadline
            if tout or any(ovf):
                break
            if done:
                cln = "confirmed"
                break
            sleep(0.005)
    except Exception:
        exec_err = True
    finally:
        if proc.process and cln != "confirmed":
            try:
                close_writers()
                rec["terminate_requested"] = True
                if not (
                    win["TerminateJobObject"](job, 138)
                    if asgn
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
                    cln = "confirmed"
            except Exception:
                exec_err = True
        all_closed = True
        for item in (*writes, *reads, null, proc.thread, proc.process, job):
            if item and item != _VP(-1).value:
                try:
                    cw("CloseHandle", item)
                except Exception:
                    exec_err = True
                    if proc.process:
                        cln = "unknown"
                    try:
                        cw("CloseHandle", item)
                    except Exception:
                        all_closed = False
        if attrs_init:
            try:
                win["DeleteProcThreadAttributeList"](attrs)
            except Exception:
                exec_err, all_closed = True, False
        rec["stdout_eof"], rec["stderr_eof"], rec["closed"] = *eof, all_closed
    return NodeProcessResult(
        rc, tout, bytes(outs[0]), bytes(outs[1]), ovf[0], ovf[1], cast_cleanup(cln), exec_err, rec
    )


def cast_cleanup(val: str) -> Literal["confirmed", "unknown", "not_started"]:
    assert val in {"confirmed", "unknown", "not_started"}
    return val  # type: ignore[return-value]
