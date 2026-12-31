"""Cross-platform contract tests for the shared Windows Job lifecycle (Node & generic)."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_node_process import FakeKernel, _fake

from aiflow import process_runner as runner
from aiflow.verification import VerificationCheck, VerificationExecution


class GenericFakeKernel(FakeKernel):
    """FakeKernel asserting generic Windows creation flags (0x08080604) and capturing args."""

    expected_flags = 0x08080604

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.application: str | None = None
        self.cwd: str | None = None
        self.creation_flags: int | None = None

    def call(self, name: str, args: tuple[Any, ...]) -> Any:
        if name == "CreateProcessW":
            self.application = args[0]
            self.creation_flags = args[5]
            self.cwd = args[7]
            assert args[5] == self.expected_flags
            patched = (*args[:5], 0x4 | 0x400 | 0x80000 | 0x08000000, *args[6:])
            return super().call(name, patched)
        return super().call(name, args)


@pytest.fixture
def kernel(monkeypatch: pytest.MonkeyPatch) -> FakeKernel:
    fake = _fake(monkeypatch)
    fake.output = [bytearray(), bytearray()]
    return fake


@pytest.fixture
def generic_kernel(monkeypatch: pytest.MonkeyPatch) -> GenericFakeKernel:
    fake = GenericFakeKernel(output=(b"", b""))
    monkeypatch.setattr(runner, "_use_windows_runner", lambda: True)
    monkeypatch.setattr(runner, "_node_kernel", lambda: (fake, lambda: fake.error))
    monkeypatch.setattr(runner, "monotonic", lambda: fake.clock)
    monkeypatch.setattr(runner, "sleep", fake.sleep)
    return fake


def _run_node(tmp_path: Path, kernel: FakeKernel, *, timeout: int = 1) -> runner.NodeProcessResult:
    result = runner.run_node_process(
        (sys.executable, "-I", "-B", "-c", "pass"),
        cwd=tmp_path,
        environment={},
        timeout_seconds=timeout,
    )
    assert result.receipt is not None and result.receipt["closed"]
    assert not kernel.handles and len(kernel.closed) == len(set(kernel.closed))
    assert kernel.counts["DeleteProcThreadAttributeList"] == 1
    return result


def _generic_check(
    tmp_path: Path,
    argv: tuple[str, ...] = (sys.executable, "-I", "-B", "-c", "pass"),
    *,
    check_id: str = "unit_tests",
    timeout: int = 1,
    result_parser: str = "exit_zero",
    threshold: int | None = None,
) -> VerificationCheck:
    return VerificationCheck(
        check_id, "V1", argv, {}, tmp_path, timeout, True, result_parser, threshold
    )


def _run_generic(
    tmp_path: Path,
    *checks: VerificationCheck,
    seq: int = 1,
    sensitive: tuple[str, ...] = (),
    extra_patterns: tuple[str, ...] = (),
) -> tuple[runner.ProcessResult, ...]:
    first = checks[0]
    exc = VerificationExecution(
        "EXEC-WIN",
        first.argv,
        first.environment,
        first.cwd,
        first.timeout_seconds,
        tuple(c.check_id for c in checks),
    )
    return runner.run_execution(
        exc,
        {c.check_id: c for c in checks},
        run_dir=tmp_path / "logs/run",
        allowed_run_root=tmp_path / "logs",
        repository_root=tmp_path,
        sequence=seq,
        sensitive_values=sensitive,
        extra_redaction_patterns=extra_patterns,
    )


def _assert_clean_handles(kernel: FakeKernel, *, expect_attrs_deleted: bool = True) -> None:
    assert not kernel.handles and len(kernel.closed) == len(set(kernel.closed))
    if expect_attrs_deleted:
        assert kernel.counts["DeleteProcThreadAttributeList"] == 1


# ---------------------------------------------------------------------------
# Node Job contract regression tests (absorbed from wc1 d5afc661)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("child_exit", [0.5, 1.0, None])
def test_root_exit_and_both_pipes_eof_do_not_establish_job_completion(
    kernel: FakeKernel,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    child_exit: float | None,
) -> None:
    # The root is signalled and the descendant holds neither output pipe.
    kernel.children = True

    def advance(seconds: float) -> None:
        kernel.sleep(seconds)
        if child_exit is not None and kernel.clock >= child_exit:
            kernel.children = False

    monkeypatch.setattr(runner, "sleep", advance)
    result = _run_node(tmp_path, kernel)
    timed_out = child_exit is None or child_exit >= 1
    assert kernel.clock == (1 if timed_out else child_exit)
    assert result.timed_out is timed_out and not result.execution_error
    assert result.cleanup == "confirmed"
    assert result.receipt is not None and result.receipt["job_empty"]
    assert result.receipt["stdout_eof"] and result.receipt["stderr_eof"]
    assert result.receipt["terminate_requested"] is timed_out
    assert kernel.counts["TerminateJobObject"] == int(timed_out)
    assert "TerminateProcess" not in kernel.calls
    if not timed_out:
        assert result.returncode == 0


@pytest.mark.parametrize("failure", ["AssignProcessToJobObject", "membership", "ResumeThread"])
def test_failed_start_never_runs_and_terminates_only_the_owned_target(
    kernel: FakeKernel, tmp_path: Path, failure: str
) -> None:
    if failure == "membership":
        kernel.member = False
    else:
        kernel.fail = (failure, 1)
    result = _run_node(tmp_path, kernel)
    assigned = failure != "AssignProcessToJobObject"
    assert result.execution_error and not result.timed_out and result.cleanup == "confirmed"
    assert result.receipt is not None and result.receipt["created_suspended"]
    assert result.receipt["assigned"] is assigned
    assert result.receipt["initial_membership"] is (failure == "ResumeThread")
    assert not result.receipt["resumed"] and not kernel.resumed
    assert kernel.counts["ResumeThread"] == int(failure == "ResumeThread")
    assert kernel.counts["TerminateJobObject"] == int(assigned)
    assert kernel.counts["TerminateProcess"] == int(not assigned)


@pytest.mark.parametrize("failure", ["ineffective", "termination", "pipe", "query", "close"])
def test_timeout_retains_unknown_cleanup_despite_releasing_handles(
    kernel: FakeKernel, tmp_path: Path, failure: str
) -> None:
    kernel.alive = True
    if failure == "ineffective":
        kernel.termination_effective = False
    elif failure == "termination":
        kernel.fail = ("TerminateJobObject", 1)
    elif failure == "pipe":
        kernel.pipe_held = True
    elif failure == "query":
        # The limits and initial membership queries succeed. Cleanup cannot prove emptiness.
        kernel.fail = ("QueryInformationJobObject", 3)
    else:
        # The two writer handles close before resume. The first read handle needs a retry.
        kernel.fail = ("CloseHandle", 3)
    result = _run_node(tmp_path, kernel)
    assert result.timed_out and result.execution_error and result.cleanup == "unknown"
    assert result.receipt is not None and result.receipt["terminate_requested"]
    assert kernel.counts["TerminateJobObject"] == 1 and "TerminateProcess" not in kernel.calls
    assert 1 <= kernel.clock <= 6
    if failure in {"ineffective", "termination", "pipe"}:
        assert kernel.clock == 6  # One execution second plus a single five-second cleanup budget.
        assert not result.receipt["stdout_eof"] and not result.receipt["stderr_eof"]
    assert result.receipt["job_empty"] is (failure in {"pipe", "close"})


@pytest.mark.parametrize("overflow", [None, 0, 1])
def test_node_streams_remain_raw_and_independently_bounded(
    kernel: FakeKernel, tmp_path: Path, overflow: int | None
) -> None:
    limit = 1024 * 1024
    expected = (b"\xff\x00\r\n" * (limit // 4), b"B" * limit)
    kernel.output = [bytearray(data) for data in expected]
    if overflow is not None:
        kernel.output[overflow] += b"!"
    result = _run_node(tmp_path, kernel, timeout=120)
    assert not result.execution_error and not result.timed_out and result.cleanup == "confirmed"
    assert (result.stdout, result.stderr) == expected
    assert (result.stdout_overflow, result.stderr_overflow) == (overflow == 0, overflow == 1)
    assert kernel.counts["TerminateJobObject"] == int(overflow is not None)


def test_node_attribute_list_delete_failure_marks_cleanup_unknown(
    kernel: FakeKernel, tmp_path: Path
) -> None:
    orig = kernel.call
    kernel.call = lambda n, a: (
        (_ for _ in ()).throw(OSError("attr-delete-failed"))
        if n == "DeleteProcThreadAttributeList"
        else orig(n, a)
    )  # type: ignore[method-assign]
    result = runner.run_node_process(
        (sys.executable, "-I", "-B", "-c", "pass"),
        cwd=tmp_path,
        environment={},
        timeout_seconds=1,
    )
    assert result.execution_error and result.cleanup == "unknown"
    assert result.receipt is not None and result.receipt["closed"] is False
    assert not kernel.handles


# ---------------------------------------------------------------------------
# Generic Windows entry state-machine & adapter tests (runs on Linux & Windows)
# ---------------------------------------------------------------------------


def test_generic_windows_sets_process_group_flag_and_deadline_starts_at_resume(
    generic_kernel: GenericFakeKernel, tmp_path: Path
) -> None:
    # Preparation delay exceeds timeout, yet generic deadline is set right before ResumeThread.
    generic_kernel.create_delay = 5.0
    generic_kernel.output = [bytearray(b"ok\r\n"), bytearray(b"")]
    argv = (sys.executable, "-I", "-B", "-c", "print('ok')", 'a "b" c')
    (res,) = _run_generic(tmp_path, _generic_check(tmp_path, argv=argv, timeout=2))
    assert res.conclusion == "passed" and res.returncode == 0 and not res.timed_out
    assert res.reason_code is None
    assert generic_kernel.creation_flags == 0x08080604
    assert generic_kernel.application == sys.executable
    assert generic_kernel.command == subprocess.list2cmdline(argv)
    assert generic_kernel.cwd == str(tmp_path.resolve())
    assert generic_kernel.inherited == [20, 11, 13]
    assert "GetProcessTimes" not in generic_kernel.calls
    ordered = (
        "CreateJobObjectW SetInformationJobObject QueryInformationJobObject "
        "CreateProcessW AssignProcessToJobObject IsProcessInJob ResumeThread"
    ).split()
    assert [generic_kernel.calls.index(n) for n in ordered] == sorted(
        generic_kernel.calls.index(n) for n in ordered
    )
    _assert_clean_handles(generic_kernel)


@pytest.mark.parametrize("timeout", [1, 2])
def test_generic_windows_respects_configured_timeout_from_resume_without_reset(
    generic_kernel: GenericFakeKernel, tmp_path: Path, timeout: int
) -> None:
    generic_kernel.create_delay = 3.0
    generic_kernel.alive = True
    (res,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=timeout))
    assert res.conclusion == "failed" and res.reason_code == "RUNNER_TIMEOUT"
    assert res.timed_out is True and res.returncode is None
    assert generic_kernel.clock == 3.0 + timeout
    assert generic_kernel.counts["TerminateJobObject"] == 1
    assert "TerminateProcess" not in generic_kernel.calls
    _assert_clean_handles(generic_kernel)


@pytest.mark.parametrize("child_exit", [0.5, 1.0, None])
def test_generic_windows_waits_for_descendants_and_treats_deadline_tie_as_timeout(
    generic_kernel: GenericFakeKernel,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    child_exit: float | None,
) -> None:
    generic_kernel.children = True

    def advance(seconds: float) -> None:
        generic_kernel.sleep(seconds)
        if child_exit is not None and generic_kernel.clock >= child_exit:
            generic_kernel.children = False

    monkeypatch.setattr(runner, "sleep", advance)
    (res,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=1))
    timed_out = child_exit is None or child_exit >= 1
    assert generic_kernel.clock == (1 if timed_out else child_exit)
    assert res.timed_out is timed_out
    if timed_out:
        assert res.conclusion == "failed" and res.reason_code == "RUNNER_TIMEOUT"
        assert res.returncode is None
        assert generic_kernel.counts["TerminateJobObject"] == 1
    else:
        assert res.conclusion == "passed" and res.reason_code is None and res.returncode == 0
        assert generic_kernel.counts["TerminateJobObject"] == 0
    _assert_clean_handles(generic_kernel)


@pytest.mark.parametrize(
    "case",
    [
        "non_absolute_program",
        "kernel_unavailable",
        "kill_on_close_readback",
        "create_process_failed",
        "assign_failed",
        "not_in_job",
        "active_count_mismatch",
        "resume_failed",
    ],
)
def test_generic_windows_start_failures_never_run_unmanaged_and_return_execution_failed(
    generic_kernel: GenericFakeKernel,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
) -> None:
    argv: tuple[str, ...] = (sys.executable, "-I", "-B", "-c", "pass")
    if case == "non_absolute_program":
        argv = ("not-a-real-program",)
    elif case == "kernel_unavailable":
        monkeypatch.setattr(
            runner,
            "_node_kernel",
            lambda: (_ for _ in ()).throw(OSError("Windows x64 unavailable")),
        )
    elif case == "kill_on_close_readback":
        generic_kernel.flags = 0
    elif case == "create_process_failed":
        generic_kernel.fail = ("CreateProcessW", 1)
    elif case == "assign_failed":
        generic_kernel.fail = ("AssignProcessToJobObject", 1)
    elif case == "not_in_job":
        generic_kernel.member = False
    elif case == "active_count_mismatch":
        orig = generic_kernel.call

        def active_two_before_terminate(name: str, args: tuple[Any, ...]) -> Any:
            if (
                name == "QueryInformationJobObject"
                and args[1] == 1
                and not generic_kernel.terminated
            ):
                res = orig(name, args)
                args[2]._obj.active = 2
                return res
            return orig(name, args)

        generic_kernel.call = active_two_before_terminate  # type: ignore[method-assign]
    elif case == "resume_failed":
        generic_kernel.fail = ("ResumeThread", 1)

    (res,) = _run_generic(tmp_path, _generic_check(tmp_path, argv=argv, timeout=1))
    assert res.conclusion == "failed" and res.reason_code == "RUNNER_EXECUTION_FAILED"
    assert res.timed_out is False and res.returncode is None
    assert not generic_kernel.resumed
    if case in {"non_absolute_program", "kernel_unavailable"}:
        assert generic_kernel.calls == []
    elif case in {"kill_on_close_readback", "create_process_failed"}:
        assert "AssignProcessToJobObject" not in generic_kernel.calls
        assert "TerminateJobObject" not in generic_kernel.calls
        assert "TerminateProcess" not in generic_kernel.calls
        _assert_clean_handles(
            generic_kernel, expect_attrs_deleted=(case == "create_process_failed")
        )
    elif case == "assign_failed":
        assert generic_kernel.counts["TerminateProcess"] == 1
        assert generic_kernel.counts["TerminateJobObject"] == 0
        _assert_clean_handles(generic_kernel)
    else:
        assert generic_kernel.counts["TerminateJobObject"] == 1
        assert generic_kernel.counts["TerminateProcess"] == 0
        _assert_clean_handles(generic_kernel)


@pytest.mark.parametrize(
    "failure",
    ["ineffective", "termination", "pipe_held", "query_failed", "close_handle", "delete_attrs"],
)
def test_generic_windows_unconfirmed_cleanup_sets_highest_priority_reason_and_null_rc(
    generic_kernel: GenericFakeKernel, tmp_path: Path, failure: str
) -> None:
    generic_kernel.alive = True
    if failure == "ineffective":
        generic_kernel.termination_effective = False
    elif failure == "termination":
        generic_kernel.fail = ("TerminateJobObject", 1)
    elif failure == "pipe_held":
        generic_kernel.pipe_held = True
    elif failure == "query_failed":
        generic_kernel.fail = ("QueryInformationJobObject", 3)
    elif failure == "close_handle":
        generic_kernel.fail = ("CloseHandle", 3)
    elif failure == "delete_attrs":
        orig = generic_kernel.call
        generic_kernel.call = lambda n, a: (
            (_ for _ in ()).throw(OSError("attr-secret-path"))
            if n == "DeleteProcThreadAttributeList"
            else orig(n, a)
        )  # type: ignore[method-assign]

    c1 = _generic_check(tmp_path, check_id="unit_tests", timeout=1)
    c2 = _generic_check(tmp_path, check_id="coverage_xml", timeout=1, result_parser="coverage_xml")
    r1, r2 = _run_generic(tmp_path, c1, c2)
    for res, cid in ((r1, "unit_tests"), (r2, "coverage_xml")):
        assert res.check_id == cid
        assert res.conclusion == "failed"
        assert res.reason_code == "RUNNER_CLEANUP_UNCONFIRMED"
        assert res.timed_out is True and res.returncode is None
    assert generic_kernel.counts["TerminateJobObject"] == 1
    assert 1 <= generic_kernel.clock <= 6
    if failure in {"ineffective", "termination", "pipe_held"}:
        assert generic_kernel.clock == 6
    _assert_clean_handles(generic_kernel, expect_attrs_deleted=(failure != "delete_attrs"))


def test_generic_windows_non_timeout_cleanup_unconfirmed_preserves_false_timed_out(
    generic_kernel: GenericFakeKernel, tmp_path: Path
) -> None:
    generic_kernel.fail = ("CloseHandle", 3)
    (res,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=2))
    assert res.conclusion == "failed" and res.reason_code == "RUNNER_CLEANUP_UNCONFIRMED"
    assert res.timed_out is False and res.returncode is None
    _assert_clean_handles(generic_kernel)


def test_generic_windows_persistent_active_count_after_start_failure_is_unconfirmed(
    generic_kernel: GenericFakeKernel, tmp_path: Path
) -> None:
    generic_kernel.query_active = 2
    (res,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=1))
    assert res.conclusion == "failed" and res.reason_code == "RUNNER_CLEANUP_UNCONFIRMED"
    assert res.timed_out is False and res.returncode is None
    assert not generic_kernel.resumed and generic_kernel.counts["TerminateJobObject"] == 1
    _assert_clean_handles(generic_kernel)


def test_generic_windows_oversized_cmdline_and_pipe_and_prestart_teardown_errors(
    generic_kernel: GenericFakeKernel, tmp_path: Path
) -> None:
    # 1) Overlong UTF-16LE command line fails before touching the kernel.
    huge_argv = (sys.executable, "x" * 33000)
    (too_long,) = _run_generic(tmp_path, _generic_check(tmp_path, argv=huge_argv, timeout=1), seq=1)
    assert too_long.conclusion == "failed" and too_long.reason_code == "RUNNER_EXECUTION_FAILED"
    assert too_long.returncode is None and generic_kernel.calls == []

    # 2) PeekNamedPipe error != 109 (access denied) aborts run and triggers cleanup.
    generic_kernel.fail = ("PeekNamedPipe", 1)
    (pipe_err,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=1), seq=2)
    assert pipe_err.conclusion == "failed" and pipe_err.reason_code == "RUNNER_EXECUTION_FAILED"
    assert pipe_err.returncode is None and generic_kernel.counts["TerminateJobObject"] == 1
    _assert_clean_handles(generic_kernel)


def test_generic_windows_prestart_cleanup_errors_stay_not_started(
    generic_kernel: GenericFakeKernel, tmp_path: Path
) -> None:
    # CreateProcessW fails (no process created); CloseHandle + DeleteProcThreadAttributeList errors
    # still report RUNNER_EXECUTION_FAILED rather than RUNNER_CLEANUP_UNCONFIRMED.
    orig = generic_kernel.call
    close_calls = 0

    def fail_prestart(name: str, args: tuple[Any, ...]) -> Any:
        nonlocal close_calls
        if name == "CreateProcessW":
            return 0
        if name == "CloseHandle":
            close_calls += 1
            if close_calls == 1:
                return 0
        if name == "DeleteProcThreadAttributeList":
            raise OSError("prestart-attr-error")
        return orig(name, args)

    generic_kernel.call = fail_prestart  # type: ignore[method-assign]
    (res,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=1))
    assert res.conclusion == "failed" and res.reason_code == "RUNNER_EXECUTION_FAILED"
    assert res.timed_out is False and res.returncode is None
    assert not generic_kernel.handles


def test_generic_windows_cancellation_runs_job_cleanup_within_budget_and_propagates(
    generic_kernel: GenericFakeKernel,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    generic_kernel.alive = True
    raised = False

    def cancel_once(seconds: float) -> None:
        nonlocal raised
        if not raised:
            raised = True
            raise KeyboardInterrupt
        generic_kernel.sleep(seconds)

    monkeypatch.setattr(runner, "sleep", cancel_once)
    with pytest.raises(KeyboardInterrupt):
        _run_generic(tmp_path, _generic_check(tmp_path, timeout=5))
    assert generic_kernel.counts["TerminateJobObject"] == 1
    _assert_clean_handles(generic_kernel)


def test_generic_windows_large_streams_over_1mib_decode_normalize_parse_and_redact(
    generic_kernel: GenericFakeKernel, tmp_path: Path
) -> None:
    # > 1 MiB per stream with cross-16 KiB UTF-8, invalid byte, CRLF, lone CR, secret & diff-cover.
    out_raw = (
        b"A" * 16383
        + b"\xe4\xb8\xad"
        + b"A" * 16378
        + b"cut-across\xff\r\nTOKEN=secret\rprivate-42\n"
        + b"A" * (1024 * 1024)
        + b"tail-out\r\n"
    )
    err_raw = (
        b"B" * 16383
        + b"\xe4\xb8\xad"
        + b"B" * 16378
        + b"cut-across\xff\r\nTOKEN=secret\rprivate-42\n"
        + b"B" * (1024 * 1024)
        + b"TOTAL 92.50%\r\n"
    )
    generic_kernel.output = [bytearray(out_raw), bytearray(err_raw)]
    ok_chk = _generic_check(
        tmp_path, check_id="diff_ok", timeout=1, result_parser="diff_cover", threshold=90
    )
    strict_chk = _generic_check(
        tmp_path, check_id="diff_strict", timeout=1, result_parser="diff_cover", threshold=95
    )
    passed, failed = _run_generic(
        tmp_path,
        ok_chk,
        strict_chk,
        sensitive=("cut-across", "92.50%"),
        extra_patterns=(r"private-\d+",),
    )
    assert passed.conclusion == "passed" and passed.reason_code is None and passed.returncode == 0
    assert failed.conclusion == "failed"
    assert failed.reason_code == "VERIFICATION_DIFF_COVERAGE_BELOW_THRESHOLD"
    assert failed == replace(
        passed, check_id="diff_strict", conclusion="failed", reason_code=failed.reason_code
    )
    # Streaming progress must not burn timeout budget via unnecessary sleeps.
    assert generic_kernel.clock == 0.0
    run_dir = tmp_path / "logs/run"
    for ref, pad, tail in (
        (passed.stdout_log_ref, "A", "tail-out\n"),
        (passed.stderr_log_ref, "B", "TOTAL [REDACTED]\n"),
    ):
        expected = pad * 16383 + "中" + pad * 16378 + "[REDACTED]\ufffd\n"
        expected += "TOKEN=[REDACTED]\n[REDACTED]\n" + pad * (1024 * 1024) + tail
        assert (run_dir / ref).read_bytes() == expected.encode("utf-8")
    _assert_clean_handles(generic_kernel)


def test_generic_windows_sole_log_write_failure_clears_both_refs(
    generic_kernel: GenericFakeKernel, tmp_path: Path
) -> None:
    run_dir = tmp_path / "logs/run"
    run_dir.mkdir(parents=True)
    (run_dir / "unit_tests-001.stderr.log").write_text("occupied", encoding="utf-8")
    (sole,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=1), seq=1)
    assert sole.conclusion == "failed" and sole.reason_code == "RUNNER_LOG_WRITE_FAILED"
    assert sole.stdout_log_ref == "" and sole.stderr_log_ref == ""
    _assert_clean_handles(generic_kernel)


def test_generic_windows_concurrent_log_write_failure_keeps_primary_and_cleans_partial(
    generic_kernel: GenericFakeKernel,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "logs/run"
    generic_kernel.alive = True
    generic_kernel.termination_effective = False
    generic_kernel.output = [bytearray(b"partial-out"), bytearray(b"partial-err")]
    real_open = Path.open

    class _FailingWriter:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __enter__(self) -> _FailingWriter:
            self._inner.__enter__()
            return self

        def __exit__(self, *exc: Any) -> None:
            self._inner.__exit__(*exc)

        def write(self, _data: str) -> int:
            raise OSError("disk full")

    def flaky_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        handle = real_open(self, *args, **kwargs)
        if self.name == "unit_tests-002.stderr.log":
            return _FailingWriter(handle)
        return handle

    monkeypatch.setattr(Path, "open", flaky_open)
    (conc,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=1), seq=2)
    assert conc.conclusion == "failed" and conc.reason_code == "RUNNER_CLEANUP_UNCONFIRMED"
    assert conc.timed_out is True and conc.returncode is None
    assert conc.stdout_log_ref == "unit_tests-002.stdout.log"
    assert conc.stderr_log_ref == ""
    assert (run_dir / "unit_tests-002.stdout.log").is_file()
    assert not (run_dir / "unit_tests-002.stderr.log").exists()
    _assert_clean_handles(generic_kernel)


def test_generic_windows_parsed_failure_with_log_error_keeps_parsed_reason(
    generic_kernel: GenericFakeKernel, tmp_path: Path
) -> None:
    run_dir = tmp_path / "logs/run"
    run_dir.mkdir(parents=True)
    (run_dir / "unit_tests-003.stdout.log").write_text("occupied", encoding="utf-8")
    generic_kernel.exit_code = 4
    (res,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=1), seq=3)
    assert res.conclusion == "failed" and res.reason_code == "VERIFICATION_COMMAND_FAILED"
    assert res.returncode == 4 and res.stdout_log_ref == ""
    assert res.stderr_log_ref == "unit_tests-003.stderr.log"


def test_generic_windows_diagnostic_metadata_stays_bounded(
    generic_kernel: GenericFakeKernel, tmp_path: Path
) -> None:
    generic_kernel.fail = ("AssignProcessToJobObject", 1)
    outcome = runner._run_child((sys.executable, "-c", "secret-arg"), tmp_path, {"PATH": "x"}, 1)
    assert outcome.cleanup == "confirmed" and outcome.exec_error is True
    assert outcome.returncode is None and outcome.diagnostic is not None
    assert set(outcome.diagnostic) == {
        "stage",
        "error_class",
        "cleanup",
        "timed_out",
        "job_empty",
        "stdout_eof",
        "stderr_eof",
        "closed",
        "terminate_requested",
    }
    assert "secret-arg" not in repr(outcome.diagnostic)
    _assert_clean_handles(generic_kernel)


def test_generic_windows_transient_writer_close_failure_locks_cleanup_unknown(
    generic_kernel: GenericFakeKernel, tmp_path: Path
) -> None:
    # First CloseHandle (writer handle before ResumeThread) fails transiently; retry succeeds in
    # cleanup, yet any handle close failure for a created process must lock cleanup="unknown".
    generic_kernel.fail = ("CloseHandle", 1)
    (res,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=2))
    assert res.conclusion == "failed" and res.reason_code == "RUNNER_CLEANUP_UNCONFIRMED"
    assert res.timed_out is False and res.returncode is None
    assert not generic_kernel.resumed and generic_kernel.counts["ResumeThread"] == 0
    assert generic_kernel.counts["TerminateJobObject"] == 1
    assert generic_kernel.counts["TerminateProcess"] == 0
    _assert_clean_handles(generic_kernel)


@pytest.mark.parametrize("assign_failed", [True, False])
def test_generic_windows_persistent_writer_close_failure_still_terminates_owned_target(
    generic_kernel: GenericFakeKernel, tmp_path: Path, assign_failed: bool
) -> None:
    # Persistent CloseHandle failure on stdout writer (11) must never skip TerminateProcess /
    # TerminateJobObject, must still release the other writer (13) once, and lock cleanup="unknown".
    orig = generic_kernel.call
    if assign_failed:
        generic_kernel.fail = ("AssignProcessToJobObject", 1)

    def fail_writer_11(name: str, args: tuple[Any, ...]) -> Any:
        if name == "CloseHandle" and generic_kernel.handle(args[0]) == 11:
            return 0
        return orig(name, args)

    generic_kernel.call = fail_writer_11  # type: ignore[method-assign]
    outcome = runner._run_child((sys.executable, "-I", "-B", "-c", "pass"), tmp_path, {}, 2)
    assert outcome.cleanup == "unknown" and outcome.exec_error is True
    assert outcome.timed_out is False and outcome.returncode is None
    assert outcome.diagnostic is not None and outcome.diagnostic["terminate_requested"] is True
    assert not generic_kernel.resumed and generic_kernel.counts["ResumeThread"] == 0
    assert generic_kernel.counts["TerminateProcess"] == int(assign_failed)
    assert generic_kernel.counts["TerminateJobObject"] == int(not assign_failed)
    assert 13 in generic_kernel.closed and generic_kernel.handles == {11}
    assert len(generic_kernel.closed) == len(set(generic_kernel.closed))
    assert generic_kernel.counts["DeleteProcThreadAttributeList"] == 1


@pytest.mark.parametrize("assign_failed", [True, False])
def test_generic_windows_persistent_writer_close_failure_maps_to_unconfirmed_in_run_execution(
    generic_kernel: GenericFakeKernel, tmp_path: Path, assign_failed: bool
) -> None:
    orig = generic_kernel.call
    if assign_failed:
        generic_kernel.fail = ("AssignProcessToJobObject", 1)

    def fail_writer_11(name: str, args: tuple[Any, ...]) -> Any:
        if name == "CloseHandle" and generic_kernel.handle(args[0]) == 11:
            return 0
        return orig(name, args)

    generic_kernel.call = fail_writer_11  # type: ignore[method-assign]
    (res,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=2))
    assert res.conclusion == "failed" and res.reason_code == "RUNNER_CLEANUP_UNCONFIRMED"
    assert res.timed_out is False and res.returncode is None
    assert generic_kernel.counts["TerminateProcess"] == int(assign_failed)
    assert generic_kernel.counts["TerminateJobObject"] == int(not assign_failed)
    assert 13 in generic_kernel.closed and generic_kernel.handles == {11}
    assert len(generic_kernel.closed) == len(set(generic_kernel.closed))
    assert generic_kernel.counts["DeleteProcThreadAttributeList"] == 1


@pytest.mark.parametrize("bad_limit", [None, False, True, 0, -1, 1024 * 1024 + 1, "1024"])
def test_node_process_rejects_invalid_max_output_bytes_before_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_limit: Any
) -> None:
    def forbidden_kernel() -> Any:
        raise AssertionError("kernel must not be loaded on invalid max_output_bytes")

    monkeypatch.setattr(runner, "_node_kernel", forbidden_kernel)
    res = runner.run_node_process(
        (sys.executable, "-I", "-B", "-c", "pass"),
        cwd=tmp_path,
        environment={},
        timeout_seconds=1,
        max_output_bytes=bad_limit,
    )
    assert res.returncode is None and res.timed_out is False
    assert res.stdout == b"" and res.stderr == b""
    assert res.stdout_overflow is False and res.stderr_overflow is False
    assert res.cleanup == "not_started" and res.execution_error is True and res.receipt is None


def test_generic_windows_cleanup_budget_includes_termination_and_rejects_over_budget_completion(
    generic_kernel: GenericFakeKernel, tmp_path: Path
) -> None:
    # TerminateJobObject itself consumes the entire 5s cleanup budget even though the process exits;
    # completion observed at/after the deadline must not confirm cleanup or wait another 5s.
    generic_kernel.alive = True
    orig = generic_kernel.call

    def slow_terminate(name: str, args: tuple[Any, ...]) -> Any:
        res = orig(name, args)
        if name == "TerminateJobObject":
            generic_kernel.clock += 5.0
        return res

    generic_kernel.call = slow_terminate  # type: ignore[method-assign]
    (res,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=1))
    assert res.conclusion == "failed" and res.reason_code == "RUNNER_CLEANUP_UNCONFIRMED"
    assert res.timed_out is True and res.returncode is None
    assert generic_kernel.clock == pytest.approx(6.0)
    assert generic_kernel.counts["TerminateJobObject"] == 1
    _assert_clean_handles(generic_kernel)


def test_generic_windows_cleanup_budget_includes_writer_close_and_clamps_remaining_sleep(
    generic_kernel: GenericFakeKernel,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Assign failure enters cleanup with lingering writer handles; writer close consumes 4.998s,
    # so the final cleanup sleep must clamp to <= 0.002s instead of oversleeping to 5.003s.
    generic_kernel.alive = True
    generic_kernel.fail = ("AssignProcessToJobObject", 1)
    generic_kernel.termination_effective = False
    orig = generic_kernel.call
    sleeps: list[float] = []

    def slow_writer_close(name: str, args: tuple[Any, ...]) -> Any:
        res = orig(name, args)
        if name == "CloseHandle" and generic_kernel.handle(args[0]) == 11:
            generic_kernel.clock += 4.998
        return res

    def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        generic_kernel.clock += seconds

    generic_kernel.call = slow_writer_close  # type: ignore[method-assign]
    monkeypatch.setattr(runner, "sleep", record_sleep)
    outcome = runner._run_child((sys.executable, "-I", "-B", "-c", "pass"), tmp_path, {}, 2)
    assert outcome.cleanup == "unknown" and outcome.exec_error is True
    assert outcome.returncode is None
    assert sleeps and sleeps[-1] == pytest.approx(0.002)
    assert generic_kernel.clock == pytest.approx(5.0)
    _assert_clean_handles(generic_kernel)


def test_generic_windows_cleanup_confirms_when_termination_finishes_within_shared_budget(
    generic_kernel: GenericFakeKernel, tmp_path: Path
) -> None:
    generic_kernel.alive = True
    orig = generic_kernel.call

    def bounded_terminate(name: str, args: tuple[Any, ...]) -> Any:
        res = orig(name, args)
        if name == "TerminateJobObject":
            generic_kernel.clock += 4.99
        return res

    generic_kernel.call = bounded_terminate  # type: ignore[method-assign]
    (res,) = _run_generic(tmp_path, _generic_check(tmp_path, timeout=1))
    assert res.conclusion == "failed" and res.reason_code == "RUNNER_TIMEOUT"
    assert res.timed_out is True and res.returncode is None
    assert generic_kernel.clock == pytest.approx(5.99)
    _assert_clean_handles(generic_kernel)
