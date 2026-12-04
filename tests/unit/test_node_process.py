"""Exercise the actual Win32 runner state machine with a synthetic x64 kernel and Python."""

from __future__ import annotations

import ctypes as c
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from aiflow import process_runner as runner


class FakeFunction:
    def __init__(self, kernel: FakeKernel, name: str):
        self.kernel, self.name = kernel, name

    def __call__(self, *args: Any) -> Any:
        return self.kernel.call(self.name, args)


class FakeKernel:
    """Only the APIs consumed by this private runner; no alternate launch implementation."""

    def __init__(
        self,
        *,
        output: tuple[bytes, bytes] = (b"stdout", b"stderr"),
        fail: tuple[str, int] | None = None,
        alive: bool = False,
        pipe_held: bool = False,
        children: bool = False,
    ):
        self.output = [bytearray(v) for v in output]
        self.fail, self.alive, self.pipe_held, self.children = fail, alive, pipe_held, children
        self.calls: list[str] = []
        self.counts: Counter[str] = Counter()
        self.handles: set[int] = set()
        self.closed: list[int] = []
        self.inherited: list[int] = []
        self.clock = self.create_delay = 0.0
        self.error, self.flags, self.resume_count, self.exit_code, self.pid = 0, 0x2000, 1, 0, 300
        self.resumed = self.terminated = self.bad_pipe_handles = self.no_attribute_size = False
        self.member = self.termination_effective = True
        self.wait_code: int | None = None
        self.read_count: int | None = None
        self.query_active: int | None = None
        self.creation_time = 132537600000000001
        self.null_handle: int | None = 20
        self.command = self.environment = ""
        self.functions: dict[str, FakeFunction] = {}

    def __getattr__(self, name: str) -> FakeFunction:
        return self.functions.setdefault(name, FakeFunction(self, name))

    @staticmethod
    def handle(value: Any) -> int:
        return int(value.value if hasattr(value, "value") else value)

    def sleep(self, _seconds: float) -> None:
        self.clock += 0.25

    def call(self, name: str, args: tuple[Any, ...]) -> Any:
        self.calls.append(name)
        self.counts[name] += 1
        if self.fail == (name, self.counts[name]):
            self.error = 5
            return 0xFFFFFFFF if name == "ResumeThread" else 0
        if name == "CreateJobObjectW":
            self.handles.add(1)
            return 1
        if name == "SetInformationJobObject":
            assert c.sizeof(args[2]._obj) == 144 and args[2]._obj.basic.flags == 0x2000
        elif name == "QueryInformationJobObject":
            if args[1] == 9:
                args[2]._obj.basic.flags = self.flags
            else:
                active = (
                    0
                    if (self.terminated or (self.resumed and not self.alive and not self.children))
                    else 1
                )
                args[2]._obj.active = active if self.query_active is None else self.query_active
        elif name == "CreatePipe":
            index = self.counts[name] - 1
            args[0]._obj.value = None if self.bad_pipe_handles else 10 + index * 2
            args[1]._obj.value = None if self.bad_pipe_handles else 11 + index * 2
            if not self.bad_pipe_handles:
                self.handles.update((10 + index * 2, 11 + index * 2))
            assert args[2]._obj.inherit == 1 and c.sizeof(args[2]._obj) == 24
        elif name == "SetHandleInformation":
            assert self.handle(args[0]) in (10, 12) and args[1:] == (1, 0)
        elif name == "CreateFileW":
            assert args[0] == "NUL"
            if self.null_handle and self.null_handle != c.c_void_p(-1).value:
                self.handles.add(self.null_handle)
            return self.null_handle
        elif name == "InitializeProcThreadAttributeList":
            args[3]._obj.value = 0 if self.no_attribute_size else 64
            return int(args[0] is not None)
        elif name == "UpdateProcThreadAttribute":
            assert args[2] == 0x20002
            self.inherited = list(c.cast(args[3], c.POINTER(c.c_void_p * 3)).contents)
            assert self.inherited == [20, 11, 13]
        elif name == "CreateProcessW":
            assert args[4] is True and args[5] == 0x4 | 0x400 | 0x80000 | 0x08000000
            assert args[8]._obj.cb == 112 and args[8]._obj.flags == 0x100
            assert (args[8]._obj.stdin, args[8]._obj.stdout, args[8]._obj.stderr) == (20, 11, 13)
            self.command, self.environment = args[1].value, args[6][:]
            info = args[9]._obj
            assert c.sizeof(info) == 24
            info.process, info.thread, info.process_id, info.thread_id = 30, 31, self.pid, 310
            self.handles.update((30, 31))
            self.clock += self.create_delay
        elif name == "GetProcessTimes":
            assert c.sizeof(args[1]._obj) == 8
            args[1]._obj.low = self.creation_time & 0xFFFFFFFF
            args[1]._obj.high = self.creation_time >> 32
        elif name == "IsProcessInJob":
            assert args[:2] == (30, 1)
            args[2]._obj.value = int(self.member)
        elif name == "ResumeThread":
            assert "AssignProcessToJobObject" in self.calls and "IsProcessInJob" in self.calls
            assert 11 in self.closed and 13 in self.closed
            self.resumed = True
            return self.resume_count
        elif name == "PeekNamedPipe":
            index = (self.handle(args[0]) - 10) // 2
            if self.output[index]:
                args[4]._obj.value = len(self.output[index])
            elif self.pipe_held or (self.alive and not self.terminated):
                args[4]._obj.value = 0
            else:
                self.error = 109
                return 0
        elif name == "ReadFile":
            index = (self.handle(args[0]) - 10) // 2
            data = bytes(self.output[index][: args[2]])
            del self.output[index][: len(data)]
            c.memmove(args[1], data, len(data))
            args[3]._obj.value = len(data) if self.read_count is None else self.read_count
        elif name == "WaitForSingleObject":
            if self.wait_code is not None:
                return self.wait_code
            return 0x102 if self.alive and not self.terminated else 0
        elif name == "GetExitCodeProcess":
            args[1]._obj.value = 138 if self.terminated else self.exit_code
        elif name in {"TerminateJobObject", "TerminateProcess"}:
            self.terminated = self.termination_effective
        elif name == "CloseHandle":
            handle = self.handle(args[0])
            assert handle in self.handles, f"unexpected or duplicate close: {handle}"
            self.handles.remove(handle)
            self.closed.append(handle)
        elif name == "DeleteProcThreadAttributeList":
            return None
        return 1


def _fake(
    monkeypatch: pytest.MonkeyPatch, configure: Callable[[FakeKernel], None] | None = None
) -> FakeKernel:
    fake = FakeKernel()
    if configure is not None:
        configure(fake)
    monkeypatch.setattr(runner, "_node_kernel", lambda: (fake, lambda: fake.error))
    monkeypatch.setattr(runner, "monotonic", lambda: fake.clock)
    monkeypatch.setattr(runner, "sleep", fake.sleep)
    return fake


def execute(tmp_path: Path, **kwargs: Any) -> runner.NodeProcessResult:
    return runner.run_node_process(
        kwargs.pop("argv", (sys.executable, "-c", "print('ok')")),
        cwd=kwargs.pop("cwd", tmp_path),
        environment=kwargs.pop("environment", {"SystemRoot": "synthetic", "a": "value"}),
        timeout_seconds=kwargs.pop("timeout_seconds", 1),
        **kwargs,
    )


def test_success_quoting_and_exit_codes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    kernel = _fake(monkeypatch)
    result = execute(tmp_path)
    assert result == runner.NodeProcessResult(
        0, False, b"stdout", b"stderr", False, False, "confirmed", False, result.receipt
    )
    assert result.receipt == {
        "process_id": 300,
        "creation_time_filetime": 132537600000000001,
        "created_suspended": True,
        "assigned": True,
        "initial_membership": True,
        "resumed": True,
        "job_empty": True,
        "stdout_eof": True,
        "stderr_eof": True,
        "terminate_requested": False,
        "closed": True,
    }
    with pytest.raises(FrozenInstanceError):
        result.cleanup = "unknown"  # type: ignore[misc]
    assert kernel.inherited == [20, 11, 13] and not kernel.handles and not kernel.terminated
    ordered = [
        "CreateJobObjectW",
        "SetInformationJobObject",
        "CreateProcessW",
        "AssignProcessToJobObject",
        "IsProcessInJob",
        "ResumeThread",
    ]
    assert [kernel.calls.index(n) for n in ordered] == sorted(
        kernel.calls.index(n) for n in ordered
    )
    assert kernel.counts["DeleteProcThreadAttributeList"] == 1
    assert kernel.environment.startswith("a=value\0SystemRoot=synthetic\0\0")
    assert all(
        c.sizeof(kernel.functions[n].restype) == 4 for n in ("ResumeThread", "WaitForSingleObject")
    )

    argv = (sys.executable, 'a"b', "space here", "C:\\trailing path\\", "😀")
    k2 = _fake(monkeypatch)
    assert execute(tmp_path, argv=argv, environment={}).cleanup == "confirmed"
    assert k2.command == subprocess.list2cmdline(argv) and k2.environment == "\0\0\0"

    for rc in (1, 2147483648, 4294967295):
        _fake(monkeypatch, lambda k, rc=rc: setattr(k, "exit_code", rc))
        r = execute(tmp_path)
        assert r.returncode == rc and r.cleanup == "confirmed" and not r.execution_error


def test_invalid_inputs_never_start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cases: list[dict[str, Any]] = [
        {"argv": ()},
        {"argv": []},
        {"argv": ("relative.exe",)},
        {"argv": (123,)},
        {"argv": (sys.executable, "bad\0arg")},
        {"argv": (sys.executable, "\ud800")},
        {"argv": (sys.executable, "a" * 32767)},
        {"cwd": Path("relative")},
        {"cwd": 1},
        {"cwd": Path(str(Path.cwd()) + "\0bad")},
        {"timeout_seconds": True},
        {"timeout_seconds": 1.5},
        {"timeout_seconds": 0},
        {"timeout_seconds": -1},
        {"timeout_seconds": 10**1000},
        {"environment": []},
        {"environment": {"": "value"}},
        {"environment": {"a=b": "value"}},
        {"environment": {"a": "bad\0value"}},
        {"environment": {1: "value"}},
        {"environment": {"a": 1}},
        {"environment": {"a": "1", "A": "2"}},
        {"environment": {"a": "\ud800"}},
    ]
    for kwargs in cases:
        kernel = _fake(monkeypatch)
        result = execute(tmp_path, **kwargs)
        assert result.cleanup == "not_started" and result.execution_error
        assert result.stdout == result.stderr == b"" and not kernel.calls


def test_fake_kernel_failures_and_limits(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    api_failures = [
        ("CreateJobObjectW", 1),
        ("SetInformationJobObject", 1),
        ("QueryInformationJobObject", 1),
        ("CreatePipe", 1),
        ("CreatePipe", 2),
        ("SetHandleInformation", 1),
        ("SetHandleInformation", 2),
        ("CreateFileW", 1),
        ("InitializeProcThreadAttributeList", 2),
        ("UpdateProcThreadAttribute", 1),
        ("CreateProcessW", 1),
        ("GetProcessTimes", 1),
        ("AssignProcessToJobObject", 1),
        ("IsProcessInJob", 1),
        ("QueryInformationJobObject", 2),
        ("ResumeThread", 1),
        ("PeekNamedPipe", 1),
        ("ReadFile", 1),
        ("GetExitCodeProcess", 1),
        ("CloseHandle", 1),
    ]
    for name, occ in api_failures:
        k = _fake(monkeypatch, lambda f, n=name, o=occ: setattr(f, "fail", (n, o)))
        res = execute(tmp_path)
        assert (
            res.execution_error
            and res.cleanup in {"not_started", "confirmed", "unknown"}
            and not k.handles
        )
        if "CreateProcessW" in k.calls and name != "CreateProcessW":
            assert k.terminated
        if name in {"AssignProcessToJobObject", "IsProcessInJob"}:
            assert "ResumeThread" not in k.calls
        if name == "AssignProcessToJobObject":
            assert "TerminateProcess" in k.calls and "TerminateJobObject" not in k.calls

    for flags in (0, 0x2000 | 0x800, 0x2000 | 0x1000):
        k = _fake(monkeypatch, lambda f, fl=flags: setattr(f, "flags", fl))
        res = execute(tmp_path)
        assert res.execution_error and res.cleanup == "not_started"
        assert "CreateProcessW" not in k.calls and not k.handles

    setups = [
        ("member", False),
        ("query_active", 2),
        ("resume_count", 0),
        ("bad_pipe_handles", True),
        ("no_attribute_size", True),
        ("null_handle", c.c_void_p(-1).value),
    ]
    for attr, val in setups:
        k = _fake(monkeypatch, lambda f, a=attr, v=val: setattr(f, a, v))
        assert execute(tmp_path).execution_error and not k.handles

    for stream in (0, 1):
        for extra in (0, 1, 65536):
            k = _fake(monkeypatch)
            k.output[stream] = bytearray(b"x" * (1024 * 1024 + extra))
            res = execute(tmp_path, timeout_seconds=1200)
            assert len((res.stdout, res.stderr)[stream]) == 1024 * 1024
            assert (res.stdout_overflow, res.stderr_overflow)[stream] is bool(extra)
            assert res.cleanup == "confirmed" and not res.execution_error
            assert k.terminated is bool(extra) and not k.handles

    for mode in ("alive", "children", "pipe_held"):
        k = _fake(monkeypatch, lambda f, m=mode: setattr(f, m, True))
        res = execute(tmp_path)
        assert res.timed_out and k.terminated and not k.handles
        assert res.cleanup == ("unknown" if mode == "pipe_held" else "confirmed")


def test_fake_kernel_cleanup_identity_and_loader_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail_cleanup(mode: str, f: FakeKernel) -> None:
        if mode == "wait":
            f.wait_code = 0xFFFFFFFF
        elif mode.startswith("read"):
            f.read_count = 0 if mode == "read_zero" else 65536
        else:
            f.alive = True
            if mode == "kill":
                f.fail = "TerminateJobObject", 1
            else:
                f.termination_effective = False

    for mode in ("wait", "read_zero", "read_large", "kill", "kill_ineffective"):
        k = _fake(monkeypatch, lambda f, m=mode: fail_cleanup(m, f))
        res = execute(tmp_path)
        assert res.execution_error and not k.handles and res.cleanup == "unknown"

    k = _fake(monkeypatch, lambda f: setattr(f, "fail", ("CloseHandle", 3)))
    res = execute(tmp_path)
    assert res.execution_error and res.cleanup == "unknown" and not k.handles
    assert res.receipt is not None and res.receipt["closed"] is True

    k_attr = _fake(monkeypatch)
    orig = k_attr.call
    k_attr.call = lambda n, a: (
        (_ for _ in ()).throw(OSError("private-local-path"))
        if n == "DeleteProcThreadAttributeList"
        else orig(n, a)
    )  # type: ignore[method-assign]
    res = execute(tmp_path)
    assert res.execution_error and not k_attr.handles and b"private-local-path" not in res.stderr

    k_rel = _fake(monkeypatch)
    orig_rel = k_rel.call
    k_rel.call = lambda n, a: (
        0 if (n == "CloseHandle" and k_rel.handle(a[0]) == 10) else orig_rel(n, a)
    )  # type: ignore[method-assign]
    res = execute(tmp_path)
    assert res.execution_error and res.cleanup == "unknown" and k_rel.handles == {10}
    assert res.receipt is not None and res.receipt["closed"] is False

    for mode, attr, val in (
        ("pid", "pid", 0),
        ("creation", "creation_time", 0),
        ("deadline", "create_delay", 2),
    ):
        km = _fake(monkeypatch, lambda f, a=attr, v=val: setattr(f, a, v))
        res = execute(tmp_path)
        assert res.execution_error and res.cleanup == "confirmed"
        assert res.timed_out is (mode == "deadline") and not km.resumed and not km.handles
        assert (
            res.receipt is not None
            and res.receipt["resumed"] is False
            and res.receipt["terminate_requested"] is True
        )
        if mode == "pid":
            assert res.receipt["process_id"] == 0 and res.receipt["creation_time_filetime"] is None
        elif mode == "creation":
            assert res.receipt["creation_time_filetime"] is None


def test_loader_and_default_kernel_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    if os.name == "nt":
        with monkeypatch.context() as mp:
            mp.setattr(runner.c, "sizeof", lambda _t: 4)
            with pytest.raises(OSError, match="Windows x64"):
                runner._node_kernel()
    else:
        with pytest.raises(OSError, match="Windows x64"):
            runner._node_kernel()

    monkeypatch.setattr(
        runner, "_node_kernel", lambda: (_ for _ in ()).throw(OSError("private-loader-detail"))
    )
    res = execute(tmp_path)
    assert res.cleanup == "not_started" and res.execution_error and res.stderr == b""

    class MissingKernel:
        def __getattr__(self, _name: str) -> Any:
            raise OSError("private-entry-error")

    monkeypatch.setattr(runner, "_node_kernel", lambda: (MissingKernel(), lambda: 0))
    res = execute(tmp_path)
    assert (
        res.cleanup == "not_started"
        and res.execution_error
        and res.receipt is None
        and res.stderr == b""
    )


@pytest.mark.skipif(os.name != "nt", reason="real Windows Job process verification")
@pytest.mark.parametrize("mode", ["ok", "nonzero", "overflow", "timeout", "child", "child_pipe"])
def test_real_windows_owned_processes(tmp_path: Path, mode: str) -> None:
    scripts = {
        "ok": "import sys; print('out'); print('err', file=sys.stderr)",
        "nonzero": "raise SystemExit(7)",
        "overflow": "import os; os.write(1, b'x' * (1024 * 1024 + 1))",
        "timeout": "import time; time.sleep(30)",
        "child": (
            "import subprocess,sys; subprocess.Popen([sys.executable,'-c',"
            "'import time; time.sleep(30)'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
        ),
        "child_pipe": (
            "import subprocess,sys; subprocess.Popen([sys.executable,'-c',"
            "'import time; time.sleep(30)'])"
        ),
    }
    env = {k: os.environ[k] for k in ("SystemRoot",) if k in os.environ}
    result = execute(
        tmp_path,
        argv=(sys.executable, "-I", "-c", scripts[mode]),
        environment=env,
        timeout_seconds=1 if mode in {"timeout", "child", "child_pipe"} else 10,
    )
    assert (
        result.cleanup == "confirmed" and not result.execution_error and result.receipt is not None
    )
    assert type(result.receipt["process_id"]) is int and result.receipt["process_id"] > 0
    assert (
        type(result.receipt["creation_time_filetime"]) is int
        and result.receipt["creation_time_filetime"] > 10**17
    )
    assert all(
        result.receipt[k] is True
        for k in (
            "created_suspended",
            "assigned",
            "initial_membership",
            "resumed",
            "job_empty",
            "stdout_eof",
            "stderr_eof",
            "closed",
        )
    )
    assert result.timed_out is (mode in {"timeout", "child", "child_pipe"})
    assert result.stdout_overflow is (mode == "overflow")
    if mode == "ok":
        assert result.stdout == b"out\r\n" and result.stderr == b"err\r\n"
    if mode in {"ok", "nonzero"}:
        assert result.returncode == (7 if mode == "nonzero" else 0)


@pytest.mark.skipif(os.name != "nt", reason="real Windows CreateProcess failure")
def test_real_windows_missing_program_never_started(tmp_path: Path) -> None:
    result = execute(tmp_path, argv=(str(tmp_path / "missing.exe"),))
    assert result.execution_error and result.cleanup == "not_started"


@pytest.mark.skipif(os.name != "nt", reason="real Windows Job descendant identity")
def test_real_windows_parent_child_and_grandchild_are_all_reaped(tmp_path: Path) -> None:
    grandchild = "import os,time; print(os.getpid(), flush=True); time.sleep(30)"
    child = (
        "import os,subprocess,sys,time; print(os.getpid(), flush=True); "
        f"subprocess.Popen([sys.executable,'-I','-c',{grandchild!r}]); time.sleep(30)"
    )
    parent = f"import subprocess,sys; subprocess.Popen([sys.executable,'-I','-c',{child!r}])"
    result = execute(
        tmp_path,
        argv=(sys.executable, "-I", "-c", parent),
        timeout_seconds=2,
        environment={k: os.environ[k] for k in ("SystemRoot",) if k in os.environ},
    )
    assert result.timed_out and result.cleanup == "confirmed" and not result.execution_error
    pids = [int(line) for line in result.stdout.splitlines()]
    assert len(pids) == 2
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = c.c_void_p
    kernel.OpenProcess.argtypes = [c.c_uint32, c.c_int32, c.c_uint32]
    kernel.WaitForSingleObject.argtypes = [c.c_void_p, c.c_uint32]
    kernel.CloseHandle.argtypes = [c.c_void_p]
    for pid in pids:
        handle = kernel.OpenProcess(0x100000, False, pid)
        if handle:
            try:
                assert kernel.WaitForSingleObject(handle, 0) == 0
            finally:
                assert kernel.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="real Windows simultaneous pipe capture")
def test_real_windows_reads_both_streams_and_waits_for_natural_child(tmp_path: Path) -> None:
    child = (
        "import os,threading; "
        "t=threading.Thread(target=lambda:os.write(2,b'e'*1048576)); "
        "t.start(); os.write(1,b'o'*1048576); t.join()"
    )
    parent = f"import subprocess,sys; subprocess.Popen([sys.executable,'-I','-c',{child!r}])"
    result = execute(
        tmp_path,
        argv=(sys.executable, "-I", "-c", parent),
        timeout_seconds=10,
        environment={k: os.environ[k] for k in ("SystemRoot",) if k in os.environ},
    )
    assert result.cleanup == "confirmed" and result.returncode == 0
    assert not result.execution_error and not result.timed_out
    assert not result.stdout_overflow and not result.stderr_overflow
    assert result.stdout == b"o" * 1048576 and result.stderr == b"e" * 1048576


@pytest.mark.skipif(os.name != "nt", reason="real Windows held pipe must not certify EOF")
def test_real_windows_external_pipe_holder_remains_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kernel, last_error = runner._node_kernel()
    duplicate = c.c_void_p()
    kernel.GetCurrentProcess.restype = c.c_void_p
    kernel.DuplicateHandle.argtypes = [
        c.c_void_p,
        c.c_void_p,
        c.c_void_p,
        c.POINTER(c.c_void_p),
        c.c_uint32,
        c.c_int32,
        c.c_uint32,
    ]
    host_process = kernel.GetCurrentProcess()

    class PipeCreator:
        def __call__(self, *args: Any) -> Any:
            ok = kernel.CreatePipe(*args)
            if ok and not duplicate.value:
                assert kernel.DuplicateHandle(
                    host_process, args[1]._obj, host_process, c.byref(duplicate), 0, False, 2
                )
            return ok

    class Kernel:
        CreatePipe = PipeCreator()

        def __getattr__(self, name: str) -> Any:
            return getattr(kernel, name)

    kernel.CreatePipe.argtypes = [
        c.POINTER(c.c_void_p),
        c.POINTER(c.c_void_p),
        c.c_void_p,
        c.c_uint32,
    ]
    monkeypatch.setattr(runner, "_node_kernel", lambda: (Kernel(), last_error))
    try:
        result = execute(
            tmp_path,
            argv=(sys.executable, "-I", "-c", "print('owned')"),
            environment={k: os.environ[k] for k in ("SystemRoot",) if k in os.environ},
        )
        assert (
            result.stdout == b"owned\r\n"
            and result.timed_out
            and result.execution_error
            and result.cleanup == "unknown"
        )
        assert result.receipt is not None
        assert result.receipt["job_empty"] is True and result.receipt["stdout_eof"] is False
        assert result.receipt["stderr_eof"] is True and result.receipt["closed"] is True
    finally:
        if duplicate.value:
            kernel.CloseHandle.argtypes = [c.c_void_p]
            assert kernel.CloseHandle(duplicate)
