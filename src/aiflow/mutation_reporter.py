"""Controlled pytest subprocess for the five reviewed detector signatures."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import stat
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

_PYTEST: Any = None
_STOPPED_SETUP = {"failed", "skipped", "xfailed"}


def _protocol() -> ModuleType:
    path = Path(__file__).with_name("mutation_protocol.py")
    spec = importlib.util.spec_from_file_location("_aiflow_mutation_protocol", path)
    if spec is None or spec.loader is None:
        raise ValueError("report protocol unavailable")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_WIRE = _protocol()
_R = _WIRE.REVIEWED_INPUT_SHA256
_CONTRACTS = {
    "MUT-V2-001": (
        "tests/unit/test_policy.py",
        _R["tests/unit/test_policy.py"],
        "test_v2_policy_requires_ordered_semantic_prefix_and_fixed_required_extras",
        "src/aiflow/policy.py",
        "aiflow.policy",
        "_validate_cross_file",
        "policy_valid",
        (206,),
    ),
    "MUT-V2-002": (
        "tests/integration/test_verify_command.py",
        _R["tests/integration/test_verify_command.py"],
        "test_v2_actor_rejections_happen_before_plan_or_runner",
        "src/aiflow/verifier_service.py",
        "aiflow.verifier_service",
        "validate_verifier_actor",
        "actor_unexpected",
        (1004,),
    ),
    "MUT-V2-003": (
        "tests/integration/test_mutation_manifest_contract.py",
        _R["tests/integration/test_mutation_manifest_contract.py"],
        "test_v2_code_approval_rejects_nonpassing_required_check",
        "src/aiflow/approval.py",
        "aiflow.approval",
        "_v2_evidence_current",
        "approval_assert",
        (148,),
    ),
    "MUT-V2-004": (
        "tests/integration/test_mutation_manifest_contract.py",
        _R["tests/integration/test_mutation_manifest_contract.py"],
        "test_v2_gate_rejects_non_killed_mutation",
        "src/aiflow/gate.py",
        "aiflow.gate",
        "_v2_gate_facts",
        "gate_assert",
        (169,),
    ),
    "MUT-V2-005": (
        "tests/unit/test_evidence.py",
        _R["tests/unit/test_evidence.py"],
        "test_v2_snapshot_rejects_mutation_of_bound_verification_facts",
        "src/aiflow/evidence.py",
        "aiflow.evidence",
        "validate_v2_snapshot",
        "snapshot_raises",
        (164,),
    ),
}


def _safe_file(root: Path, relative: str) -> Path:
    cur, parts = root, relative.split("/")
    if any(p in {"", ".", ".."} or "\\" in p or ":" in p for p in parts):
        raise ValueError("invalid controlled path")
    for idx, part in enumerate(parts):
        cur = cur / part
        info = cur.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("controlled path contains a link")
        if idx < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise ValueError("invalid controlled directory")
        if idx == len(parts) - 1 and not stat.S_ISREG(info.st_mode):
            raise ValueError("invalid controlled file")
    return cur


def _test_digest(path: Path) -> str:
    raw = path.read_bytes()
    raw.decode("utf-8", "strict")
    norm = raw.replace(b"\r\n", b"\n")
    if b"\r" in norm:
        raise ValueError("invalid detector line ending")
    return hashlib.sha256(norm).hexdigest()


def _node_map(mutation_id: str) -> dict[str, str]:
    p = f"{_CONTRACTS[mutation_id][0]}::{_CONTRACTS[mutation_id][2]}"
    if mutation_id != "MUT-V2-002":
        return {p: "only"}
    return {
        f"{p}[ -VERIFIER_ACTOR_REQUIRED]": "blank",
        f"{p}[ implementer -VERIFIER_ACTOR_NOT_INDEPENDENT]": "same_actor",
    }


def _module_path(module: ModuleType) -> Path:
    if not isinstance(module.__file__, str):
        raise ValueError("module source unavailable")
    return Path(module.__file__).resolve()


def _reference_ok(mutation_id: str, root: Path, digest: str, item: Any) -> bool:
    tp, th, tn, tgt_p, mod_name, sym, _, _ = _CONTRACTS[mutation_id]
    try:
        det, tgt = _safe_file(root, tp), _safe_file(root, tgt_p)
        pkg = _safe_file(root, "src/aiflow/__init__.py")
        cfs = {
            p / "conftest.py"
            for p in (root, root / "tests", det.parent)
            if (p / "conftest.py").is_file()
        }
        loaded_cf = {
            _module_path(p)
            for p in item.config.pluginmanager.get_plugins()
            if isinstance(p, ModuleType)
            and isinstance(fn := getattr(p, "__file__", None), str)
            and Path(fn).name == "conftest.py"
        }
        mod = sys.modules[mod_name]
        fn = getattr(mod, sym)
        bad = (
            _test_digest(det) != th
            or hashlib.sha256(tgt.read_bytes()).hexdigest() != digest
            or item.config.rootpath != root
            or item.config.inipath != _safe_file(root, "pyproject.toml")
            or loaded_cf != cfs
            or getattr(item.module, tn) is not item.obj
            or Path(item.obj.__code__.co_filename).resolve() != det
            or Path(item.module.__file__).resolve() != det.resolve()
            or _module_path(mod) != tgt.resolve()
            or _module_path(sys.modules["aiflow"]) != pkg.resolve()
            or Path(fn.__code__.co_filename).resolve() != tgt.resolve()
        )
        if bad:
            return False
        if mutation_id in {"MUT-V2-001", "MUT-V2-002", "MUT-V2-005"}:
            errors = sys.modules["aiflow.errors"]
            en = "PolicyError" if mutation_id == "MUT-V2-001" else "ContractError"
            err_p = _safe_file(root, "src/aiflow/errors.py").resolve()
            if _module_path(errors) != err_p or getattr(item.module, en) is not getattr(errors, en):
                return False
        if mutation_id == "MUT-V2-002":
            svc, hlp, sup = (
                sys.modules["aiflow.verification_service"],
                sys.modules["test_begin_close_commands"],
                sys.modules["tests._support"],
            )
            hp = _safe_file(root, "tests/integration/test_begin_close_commands.py").resolve()
            sup_p = _safe_file(root, "tests/_support.py").resolve()
            svc_p = _safe_file(root, "src/aiflow/verification_service.py").resolve()
            helpers = ("create_repository", "start", "make_ready", "commit_all")
            return (
                item.module.verification_service is svc
                and _module_path(svc) == svc_p
                and svc.validate_verifier_actor is fn
                and _module_path(hlp) == hp
                and _module_path(sup) == sup_p
                and item.module.run_git is sup.run_git
                and Path(sup.run_git.__code__.co_filename).resolve() == sup_p
                and all(
                    getattr(item.module, n) is getattr(hlp, n)
                    and Path(getattr(hlp, n).__code__.co_filename).resolve() == hp
                    for n in helpers
                )
            )
        if mutation_id in {"MUT-V2-003", "MUT-V2-004"}:
            return getattr(item.module, mod_name.rsplit(".", 1)[1]) is mod
        return getattr(item.module, sym) is fn
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False


def _failure(mutation_id: str, item: Any, call: Any, detector: Path) -> dict[str, str]:
    unknown = {"exception": "unknown", "anchor": "unknown", "semantic": "unknown"}
    if call.excinfo is None:
        return unknown
    err, tb = call.excinfo.value, call.excinfo.traceback
    try:
        lines, anchor = _CONTRACTS[mutation_id][7], _CONTRACTS[mutation_id][6]
        det = detector.resolve()
        hits = {
            e.lineno + 1 for e in tb if Path(str(e.path)).resolve() == det and e.lineno + 1 in lines
        }
        if len(hits) != 1:
            return unknown
        errs = sys.modules["aiflow.errors"]
        if mutation_id == "MUT-V2-001":
            if (
                type(err) is errs.PolicyError
                and getattr(err, "code", None) == "POLICY_CHECK_REFERENCE_INVALID"
            ):
                return {
                    "exception": "policy_error",
                    "anchor": anchor,
                    "semantic": "policy_check_reference_invalid",
                }
        elif mutation_id == "MUT-V2-002":
            msg = "V2 rejection must happen before plan parsing or runner start"
            if type(err) is AssertionError and str(err) == msg:
                return {
                    "exception": "assertion_error",
                    "anchor": anchor,
                    "semantic": "actor_sentinel",
                }
        elif mutation_id in {"MUT-V2-003", "MUT-V2-004"}:
            term = tb[-1]
            if (
                type(err) is AssertionError
                and Path(str(term.path)).resolve() == det
                and term.lineno + 1 in lines
            ):
                return {"exception": "assertion_error", "anchor": anchor, "semantic": "none"}
        elif mutation_id == "MUT-V2-005":
            exit_c = type(_PYTEST.raises(errs.ContractError)).__exit__.__code__
            fail_c = type(_PYTEST.fail).__call__.__code__
            if (
                len(tb) >= 3
                and Path(str(tb[-3].path)).resolve() == det
                and tb[-3].lineno + 1 in lines
                and tb[-2].frame.code.raw is exit_c
                and tb[-1].frame.code.raw is fail_c
                and type(err) is _PYTEST.fail.Exception
                and str(err) == "DID NOT RAISE ContractError"
            ):
                return {
                    "exception": "pytest_failed",
                    "anchor": anchor,
                    "semantic": "missing_contract_error",
                }
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return unknown
    return unknown


class _Reporter:
    def __init__(self, mutation_id: str, root: Path, target_sha256: str) -> None:
        self.mutation_id, self.root, self.target_sha256 = mutation_id, root, target_sha256
        self.nodes = _node_map(mutation_id)
        self.cases: dict[str, dict[str, Any]] = {
            t: {
                "case": t,
                "setup": "notrun",
                "call": "notrun",
                "teardown": "notrun",
                "failure": None,
            }
            for t in self.nodes.values()
        }
        self.collected, self.reference_ok, self.events, self.invalid = False, True, 0, False
        self.exitstatus: int | None = None

    def pytest_collection_finish(self, session: Any) -> None:
        if self.collected or self.exitstatus is not None:
            self.invalid = True
            return
        self.collected = (
            len(session.items) == len(self.nodes)
            and {i.nodeid for i in session.items} == self.nodes.keys()
        )
        if not self.collected:
            self.invalid = True
            _PYTEST.exit("invalid detector collection", returncode=2)

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        if not self.collected or self.exitstatus is not None or exitstatus not in {0, 1}:
            self.invalid = True
        self.exitstatus = exitstatus

    def pytest_runtest_makereport(self, item: Any, call: Any) -> Any:
        outcome = yield
        rep, tok = outcome.get_result(), self.nodes.get(item.nodeid)
        self.events += 1
        if (
            not self.collected
            or self.exitstatus is not None
            or tok is None
            or self.events > 3 * len(self.nodes)
            or rep.when not in {"setup", "call", "teardown"}
            or rep.nodeid != item.nodeid
            or rep.when != call.when
        ):
            self.invalid = True
            return
        case = self.cases[tok]
        if (
            case[rep.when] != "notrun"
            or (rep.when == "call" and case["setup"] != "passed")
            or (
                rep.when == "teardown"
                and case["call"] == "notrun"
                and case["setup"] not in _STOPPED_SETUP
            )
        ):
            self.invalid = True
            return
        state = (
            ("xfailed" if rep.skipped else "xpassed") if hasattr(rep, "wasxfail") else rep.outcome
        )
        case[rep.when] = state
        self.reference_ok = self.reference_ok and _reference_ok(
            self.mutation_id, self.root, self.target_sha256, item
        )
        if rep.when == "call" and state == "failed":
            case["failure"] = _failure(
                self.mutation_id, item, call, self.root / _CONTRACTS[self.mutation_id][0]
            )

    def report(self) -> dict[str, Any]:
        if (
            not self.collected
            or self.exitstatus is None
            or self.invalid
            or self.events != 3 * len(self.nodes)
        ):
            raise ValueError("invalid detector run")
        return {
            "protocol": "1.0",
            "mutation_id": self.mutation_id,
            "python": "3.11",
            "pytest": "9.1.1",
            "platform": "windows",
            "cases": list(self.cases.values()),
            "imports": {"target_sha256": self.target_sha256, "reference_ok": self.reference_ok},
            "complete": True,
        }

    def stopped_before_call(self) -> bool:
        """Recognize pytest omitting a call after its setup failed or requested a skip."""
        if not self.collected or self.exitstatus is None or self.invalid or not self.reference_ok:
            return False
        omitted = 0
        for case in self.cases.values():
            if case["setup"] == "notrun" or case["teardown"] == "notrun":
                return False
            if case["call"] == "notrun":
                if case["setup"] not in _STOPPED_SETUP:
                    return False
                omitted += 1
        return omitted > 0 and self.events + omitted == 3 * len(self.nodes)


def main(argv: list[str]) -> int:
    """Run exactly one fixed detector; write only a bounded report to stdout."""
    global _PYTEST
    report_fd = os.dup(1)
    os.set_inheritable(report_fd, False)
    null_fd = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null_fd, 1)
    os.dup2(null_fd, 2)
    os.close(null_fd)
    try:
        if os.read(0, 1) != b"":
            return 2
        os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        for k in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
            os.environ.pop(k, None)
        import pytest

        _PYTEST = pytest
        pytest.hookimpl(hookwrapper=True)(_Reporter.pytest_runtest_makereport)
        if len(argv) != 3 or argv[0] not in _CONTRACTS:
            return 2
        mid, raw_root, digest = argv
        bad_env = (
            sys.version_info[:2] != (3, 11)
            or pytest.__version__ != "9.1.1"
            or sys.platform != "win32"
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
        )
        if bad_env:
            return 2
        root = Path(raw_root).resolve(strict=True)
        tp, th, fn, tgt_p, *_ = _CONTRACTS[mid]
        det, tgt = _safe_file(root, tp), _safe_file(root, tgt_p)
        if (
            _test_digest(det) != th
            or hashlib.sha256(tgt.read_bytes()).hexdigest() != digest
            or any(n == "aiflow" or n.startswith("aiflow.") for n in sys.modules)
        ):
            return 2
        sys.path[:0] = [str(root), str(root / "src")]
        reporter = _Reporter(mid, root, digest)
        cfg = str(_safe_file(root, "pyproject.toml"))
        args = [
            "-q",
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            "-c",
            cfg,
            "--confcutdir",
            str(root),
            "--rootdir",
            str(root),
            f"{tp}::{fn}",
        ]
        res = int(pytest.main(args, plugins=[reporter]))
        if res not in {0, 1} or res != reporter.exitstatus:
            return 2
        if reporter.stopped_before_call():
            return int(_WIRE.EARLY_STOP_EXIT_CODE)
        payload = _WIRE.encode_report(reporter.report())
        _WIRE.parse_report(payload, mid, digest)
        written = 0
        while written < len(payload):
            count = os.write(report_fd, payload[written:])
            if count <= 0:
                return 2
            written += count
        return res
    except BaseException:
        return 2
    finally:
        os.close(report_fd)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
