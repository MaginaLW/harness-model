"""Bounded capture of native detector reports using the owned Windows Job runner."""

from __future__ import annotations

import hashlib
import sys
import sysconfig
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from aiflow.errors import ContractError
from aiflow.mutation_protocol import EARLY_STOP_EXIT_CODE, PYTEST_VERSION, PYTHON_VERSION
from aiflow.process_runner import NodeProcessResult, run_node_process

_MAX_REPORT_BYTES = 16 * 1024
_LIFECYCLE_FLAGS = (
    "created_suspended assigned initial_membership resumed job_empty stdout_eof stderr_eof closed"
).split()


@dataclass(frozen=True)
class ProcessLifecycle:
    """Whitelist of completed Job and pipe observations bound to one report."""

    created_suspended: bool
    assigned: bool
    initial_membership: bool
    resumed: bool
    job_empty: bool
    stdout_eof: bool
    stderr_eof: bool
    closed: bool
    terminate_requested: bool
    returncode: int
    report_sha256: str

    def completed_naturally(self) -> bool:
        return self.terminate_requested is False and all(
            getattr(self, n) is True for n in _LIFECYCLE_FLAGS
        )

    def matches_observation(self, report: bytes, exit_code: int) -> bool:
        return (
            self.completed_naturally()
            and type(report) is bytes
            and 0 < len(report) <= _MAX_REPORT_BYTES
            and type(exit_code) is int
            and exit_code in (0, 1)
            and type(self.returncode) is int
            and self.returncode == exit_code
            and type(self.report_sha256) is str
            and self.report_sha256 == hashlib.sha256(report).hexdigest()
        )


@dataclass(frozen=True)
class ProcessOutcome:
    """Report bytes are available only following verified process and pipe closure."""

    returncode: int | None
    report: bytes | None
    reason: str | None
    cleanup_unknown: bool
    duration_ms: int
    lifecycle: ProcessLifecycle | None = None


def preflight_mutation_runtime(cwd: Path, environment: Mapping[str, str]) -> None:
    """Run only a fixed interpreter/version check under the detector's Windows Job."""
    code = "MUTATION_EVIDENCE_INPUT_MISMATCH"
    if sys.platform != "win32" or sysconfig.get_platform() != "win-amd64":
        raise ContractError("Mutation process containment is unavailable", code=code)
    script = (
        "import sys, pytest; sys.stdout.buffer.write("
        "f'{sys.version_info.major}.{sys.version_info.minor} {pytest.__version__}'.encode('ascii'))"
    )
    out = run_bounded_process(
        (sys.executable, "-I", "-B", "-c", script),
        cwd=cwd,
        env=environment,
        timeout_seconds=10,
        max_output_bytes=64,
    )
    exp = f"{PYTHON_VERSION} {PYTEST_VERSION}".encode("ascii")
    if out.reason is not None or out.returncode != 0 or out.report != exp:
        raise ContractError("Controlled runtime could not be verified", code=code)


def _lifecycle(result: NodeProcessResult, exit_code: int) -> ProcessLifecycle:
    obs = result.receipt or {}
    return ProcessLifecycle(
        **{n: obs.get(n) is True for n in _LIFECYCLE_FLAGS},
        terminate_requested=obs.get("terminate_requested") is not False,
        returncode=exit_code,
        report_sha256=hashlib.sha256(result.stdout).hexdigest(),
    )


def run_bounded_process(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_seconds: int,
    max_output_bytes: int = _MAX_REPORT_BYTES,
) -> ProcessOutcome:
    """Capture one report with the same deadline for process exit, Job and EOF."""
    if (
        not argv
        or type(timeout_seconds) is not int
        or timeout_seconds <= 0
        or type(max_output_bytes) is not int
        or not 0 < max_output_bytes <= _MAX_REPORT_BYTES
    ):
        return ProcessOutcome(None, None, "invalid_input", False, 0)
    started = monotonic()
    r = run_node_process(
        tuple(argv),
        cwd=cwd,
        environment=env,
        timeout_seconds=timeout_seconds,
        max_output_bytes=max_output_bytes,
    )
    dur, unk, rc = round((monotonic() - started) * 1000), r.cleanup == "unknown", r.returncode
    if r.timed_out:
        return ProcessOutcome(rc, None, "timeout", unk, dur)
    if r.stdout_overflow or r.stderr_overflow or len(r.stdout) > max_output_bytes:
        return ProcessOutcome(rc, None, "overflow", unk, dur)
    if r.cleanup != "confirmed" or r.execution_error:
        return ProcessOutcome(rc, None, "execution_error", unk, dur)
    if rc == EARLY_STOP_EXIT_CODE and not r.stdout and not r.stderr:
        if not _lifecycle(r, rc).completed_naturally():
            return ProcessOutcome(rc, None, "cleanup_unknown", True, dur)
        return ProcessOutcome(rc, None, "pytest_early_stop", False, dur)
    if r.stderr or rc not in (0, 1) or not r.stdout:
        return ProcessOutcome(rc, None, "report_incomplete", False, dur)
    receipt = _lifecycle(r, rc)
    if not receipt.matches_observation(r.stdout, rc):
        return ProcessOutcome(rc, None, "cleanup_unknown", True, dur)
    return ProcessOutcome(rc, r.stdout, None, False, dur, receipt)
