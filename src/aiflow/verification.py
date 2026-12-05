"""Safe, deterministic parsing of Policy-defined V0, V1, and V2 plans."""

from __future__ import annotations

import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Literal, cast

from aiflow.coverage_check import validate_source_domain
from aiflow.errors import ContractError
from aiflow.policy import PolicyBundle

V0_CHECK_IDS = ("contract", "scope", "ruff_check", "ruff_format_check", "smoke")
V1_EXTRA_CHECK_IDS = ("unit_tests", "regression_tests", "mypy", "coverage_xml", "diff_coverage")
V1_CHECK_IDS = V0_CHECK_IDS + V1_EXTRA_CHECK_IDS
V2_EXTRA_CHECK_IDS = ("acceptance", "integration", "targeted_mutation", "independent_verifier")
V2_CHECK_IDS = V1_CHECK_IDS + V2_EXTRA_CHECK_IDS
ALLOWED_VARIABLES = frozenset(
    "python repository_root base_commit subject_commit task_id run_dir".split()
)
ALLOWED_PARSERS = frozenset("exit_zero pytest coverage_xml diff_cover".split())
PYTEST_CHECK_IDS = frozenset(
    "unit_tests regression_tests coverage_xml acceptance integration".split()
)
_VAR_RE = re.compile(r"\{([^{}]+)\}")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_COV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*(?:/[A-Za-z_][A-Za-z0-9_.]*)*$")
FULL_SUITE_TIMEOUT_SECONDS = 3000


def _vreq(ok: bool, code: str) -> None:
    if not ok:
        raise ContractError(f"Verification error: {code}", code=code)


@dataclass(frozen=True)
class NodePlanBindings:
    """Material-validated roles for the one closed Node execution plan."""

    node_executable: str
    npm_cli: str
    git_executable: str
    execution_root: Path
    user_config: Path
    global_config: Path
    coverage_directory: Path
    expected_map_file: Path
    source_manifest_file: Path


@dataclass(frozen=True)
class VerificationContext:
    """All concrete values allowed to fill a Policy command once."""

    repository_root: Path
    task_id: str
    base_commit: str
    subject_commit: str
    python: str
    run_id: str
    ci_run_dir: Path | None = None
    node_bindings: NodePlanBindings | None = None


@dataclass(frozen=True)
class VerificationCheck:
    """One shell-free executable check in a stable category."""

    check_id: str
    level: str
    argv: tuple[str, ...]
    environment: Mapping[str, str]
    cwd: Path
    timeout_seconds: int
    required: bool
    result_parser: str
    threshold: int | None = None
    log_sensitivity: Literal["standard", "sensitive"] = "standard"


@dataclass(frozen=True)
class VerificationExecution:
    """One deduplicated process candidate retaining every evidence category."""

    execution_id: str
    argv: tuple[str, ...]
    environment: Mapping[str, str]
    cwd: Path
    timeout_seconds: int
    check_ids: tuple[str, ...]


@dataclass(frozen=True)
class VerificationPlan:
    """A parsed plan, including parse-time capability findings."""

    level: str
    run_dir: Path
    checks: tuple[VerificationCheck, ...]
    executions: tuple[VerificationExecution, ...]
    blocking_reasons: tuple[str, ...]
    unverified_check_ids: tuple[str, ...]
    comparison_subject: str

    @property
    def valid(self) -> bool:
        return not self.blocking_reasons


@dataclass(frozen=True)
class ParsedCheckResult:
    """Pure parser conclusion for a process result or threshold report."""

    conclusion: Literal["passed", "failed", "unverified"]
    reason_code: str | None = None


def path_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _strictly_within(path: Path, parent: Path) -> bool:
    return path != parent and path_within(path, parent)


def _run_directory(ctx: VerificationContext) -> Path:
    root = ctx.repository_root.resolve()
    _vreq(root.is_dir(), "VERIFICATION_CWD_INVALID")
    _vreq(_RUN_ID_RE.fullmatch(ctx.run_id) is not None, "VERIFICATION_RUN_ID_INVALID")
    if ctx.ci_run_dir is None:
        logs = (root / ".ai" / "tasks" / ctx.task_id / "logs").resolve()
        rdir = (logs / ctx.run_id).resolve()
        _vreq(
            path_within(logs, root) and _strictly_within(rdir, logs), "VERIFICATION_RUN_DIR_INVALID"
        )
        return rdir
    ci_root = ctx.ci_run_dir.resolve()
    ok = ci_root.is_dir() and _strictly_within(ci_root, Path(tempfile.gettempdir()).resolve())
    _vreq(ok, "CI_RUN_DIR_INVALID")
    return ci_root


def _levels(bundle: PolicyBundle) -> Mapping[str, Mapping[str, object]]:
    doc = bundle.documents.get("verification-levels.yaml")
    ok_doc = isinstance(doc, Mapping) and isinstance(doc.get("levels"), list)
    _vreq(ok_doc, "VERIFICATION_POLICY_INVALID")
    assert isinstance(doc, Mapping)
    raw = [x for x in cast(list[object], doc["levels"]) if isinstance(x, Mapping)]
    lvls = {str(x["id"]): x for x in raw if isinstance(x.get("id"), str)}
    ok_l = list(lvls) in (["V0", "V1"], ["V0", "V1", "V2"]) and len(raw) == len(lvls)
    _vreq(ok_l, "VERIFICATION_POLICY_INVALID")
    return lvls


def _commands_for(level: Mapping[str, object]) -> Mapping[str, Mapping[str, object]]:
    chks = level.get("checks")
    if not isinstance(chks, list):
        return {}
    out: dict[str, Mapping[str, object]] = {}
    for c in chks:
        if isinstance(c, Mapping) and isinstance(c.get("id"), str):
            cid = str(c["id"])
            _vreq(cid not in out, "VERIFICATION_CATEGORY_DUPLICATE")
            out[cid] = c
    return out


def _required_ids(level: str) -> tuple[str, ...]:
    m = {"V0": V0_CHECK_IDS, "V1": V1_CHECK_IDS, "V2": V2_CHECK_IDS}
    _vreq(level in m, "VERIFICATION_POLICY_INVALID")
    return m[level]


def _expand_once(val: str, vars_: Mapping[str, str]) -> str:
    _vreq(
        all(n in ALLOWED_VARIABLES for n in _VAR_RE.findall(val)),
        "VERIFICATION_PLACEHOLDER_INVALID",
    )
    exp = _VAR_RE.sub(lambda m: vars_[m.group(1)], val)
    bad = (
        _VAR_RE.search(exp)
        or any(c in exp for c in "{}$`")
        or re.search(r"%[A-Za-z_][A-Za-z0-9_]*%", exp)
    )
    _vreq(not bad, "VERIFICATION_PLACEHOLDER_INVALID")
    return exp


def _tool_available(argv: tuple[str, ...]) -> bool:
    prog = argv[0]
    if len(argv) >= 3 and argv[1] == "-m":
        try:
            return find_spec(argv[2]) is not None
        except (ImportError, ValueError):
            return False
    if "/" in prog or "\\" in prog:
        return Path(prog).is_file()
    adj = Path(sys.executable).resolve().parent / prog
    return shutil.which(prog) is not None or adj.is_file() or adj.with_suffix(".exe").is_file()


def validate_coverage_target(target: str) -> str:
    """Validate a clean pytest coverage module or relative path target."""
    if not isinstance(target, str) or ".." in target or _COV_RE.fullmatch(target) is None:
        raise ValueError("coverage target is invalid")
    return target


def _is_valid_pytest_argv(argv: tuple[str, ...], ctx: VerificationContext, rdir: Path) -> bool:
    xml = (rdir / "coverage.xml").as_posix()
    pfx = len(argv) == 6 and argv[:3] == (ctx.python, "-m", "pytest")
    sfx = argv[3].startswith("--cov=") and argv[4:] == ("--cov-branch", f"--cov-report=xml:{xml}")
    if not (pfx and sfx):
        return False
    try:
        validate_coverage_target(argv[3].removeprefix("--cov="))
    except ValueError:
        return False
    return True


def _is_valid_diff_coverage_argv(
    argv: tuple[str, ...], ctx: VerificationContext, rdir: Path
) -> bool:
    common = ("--run-dir", rdir.as_posix(), "--base", ctx.base_commit)
    if argv == (ctx.python, "tools/ci/check_coverage.py", *common):
        return True
    pfx = (ctx.python, "-m", "aiflow.coverage_check", *common)
    tail = argv[len(pfx) :]
    if argv[: len(pfx)] != pfx or len(tail) % 2 != 0:
        return False
    for i in range(0, len(tail), 2):
        if tail[i] != "--source":
            return False
        try:
            validate_source_domain(tail[i + 1])
        except ValueError:
            return False
    return True


def _require_output_semantics(chk: VerificationCheck, ctx: VerificationContext, rdir: Path) -> None:
    cid = chk.check_id
    if cid == "smoke":
        _vreq(chk.argv[1:] == ("-m", "aiflow", "--help"), "VERIFICATION_COMMAND_INVALID")
    if cid in PYTEST_CHECK_IDS:
        exp = "coverage_xml" if cid == "coverage_xml" else "pytest"
        env_ok = chk.environment == {"COVERAGE_FILE": (rdir / ".coverage").as_posix()}
        to_ok = chk.timeout_seconds == FULL_SUITE_TIMEOUT_SECONDS and chk.result_parser == exp
        code = (
            "VERIFICATION_COVERAGE_CONFIG_INVALID"
            if cid == "coverage_xml"
            else "VERIFICATION_COMMAND_INVALID"
        )
        _vreq(_is_valid_pytest_argv(chk.argv, ctx, rdir) and env_ok and to_ok, code)
    if cid == "diff_coverage":
        ok = (
            _is_valid_diff_coverage_argv(chk.argv, ctx, rdir)
            and chk.environment == {}
            and chk.timeout_seconds == 120
            and chk.required is True
            and chk.result_parser == "exit_zero"
            and chk.threshold == 90
        )
        _vreq(ok, "VERIFICATION_DIFF_COVERAGE_CONFIG_INVALID")


def _parse_check(
    raw: Mapping[str, object],
    lvl: str,
    ctx: VerificationContext,
    rdir: Path,
    cmds: set[str],
    envs: set[str],
) -> VerificationCheck:
    cid, cmd, to = raw.get("id"), raw.get("command"), raw.get("timeout_seconds")
    parser, req, thr = raw.get("result_parser"), raw.get("required"), raw.get("threshold")
    ok_id = isinstance(cid, str)
    _vreq(ok_id and isinstance(cmd, list) and bool(cmd), "VERIFICATION_COMMAND_INVALID")
    assert isinstance(cid, str) and isinstance(cmd, list)
    _vreq(all(isinstance(a, str) and a for a in cmd), "VERIFICATION_COMMAND_INVALID")
    _vreq(cmd[0] in cmds, "VERIFICATION_COMMAND_DENIED")
    _vreq(isinstance(to, int) and to > 0, "VERIFICATION_TIMEOUT_INVALID")
    assert isinstance(to, int)
    ok_thr = thr is None or (isinstance(thr, int) and not isinstance(thr, bool))
    _vreq(
        isinstance(req, bool) and parser in ALLOWED_PARSERS and ok_thr, "VERIFICATION_CHECK_INVALID"
    )
    assert isinstance(req, bool) and (thr is None or isinstance(thr, int))
    vars_ = {
        "python": ctx.python,
        "repository_root": ctx.repository_root.resolve().as_posix(),
        "base_commit": ctx.base_commit,
        "subject_commit": ctx.subject_commit,
        "task_id": ctx.task_id,
        "run_dir": rdir.as_posix(),
    }
    argv = tuple(_expand_once(a, vars_) for a in cmd)
    env = raw.get("environment", {})
    _vreq(isinstance(env, Mapping), "VERIFICATION_ENV_INVALID")
    assert isinstance(env, Mapping)
    ok_e = all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
    _vreq(ok_e and not (set(env) - envs), "VERIFICATION_ENV_INVALID")
    exp_env = {k: _expand_once(v, vars_) for k, v in env.items()}
    for v in exp_env.values():
        _vreq(
            Path(v).is_absolute() and _strictly_within(Path(v).resolve(), rdir),
            "VERIFICATION_ENV_INVALID",
        )
    chk = VerificationCheck(
        cid, lvl, argv, exp_env, ctx.repository_root.resolve(), to, req, str(parser), thr
    )
    _require_output_semantics(chk, ctx, rdir)
    return chk


def build_node_plan_items(
    level: str, revision2: bool, r: Mapping[str, str]
) -> tuple[
    list[tuple[str, int, tuple[tuple[str, ...], ...], str, str, int | None]],
    list[tuple[str, tuple[str, ...], str, int, tuple[str, ...]]],
]:
    """Return shared ordered (checks, executions) specifications for Node verification."""
    py = (r["py"], "-I", "-B", "-m", "aiflow")
    npm = (
        r["node"],
        r["npm"],
        "--userconfig",
        r["ucfg"],
        "--globalconfig",
        r["gcfg"],
        "--offline",
        "run",
    )
    git = (
        r["git"],
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
    )
    ws = (
        git + ("--check", "--"),
        git + ("--cached", "--check", "--"),
        git + ("--check", r["base"], r["subj"], "--"),
    )
    defs: list[tuple[str, int, tuple[tuple[str, ...], ...], str, str, int | None]] = [
        ("contract", 30, (py + ("validate", r["task"]),), "original", "exit_zero", None),
        ("scope", 30, (py + ("scope", r["task"]),), "original", "exit_zero", None),
        ("smoke", 30, (py + ("--help",),), "original", "exit_zero", None),
        ("node_build", 300, (npm + ("build",),), "isolated", "exit_zero", None),
        ("node_check", 600, (npm + ("check",),), "isolated", "exit_zero", None),
        ("diff_whitespace", 30, ws, "original", "exit_zero", None),
    ]
    if level in {"V1", "V2"}:
        prov = "istanbul" if revision2 else "v8"
        cov: tuple[str, ...] = npm + (
            "test",
            "--",
            "--coverage.enabled",
            f"--coverage.provider={prov}",
            "--coverage.include=src/local/**/*.ts",
            "--coverage.reporter=json-summary",
            "--coverage.reporter=json",
            "--coverage.reporter=text",
            f"--coverage.reportsDirectory={r['cov']}",
            "--coverage.reportOnFailure",
        )
        if revision2:
            cov += (
                f"--config={r['vcfg']}",
                "--dangerouslyIgnoreUnhandledErrors=false",
                "--reporter=default",
                "--reporter=json",
                f"--outputFile.json={r['vrep']}",
            )
        hlp = (r["node"], "--input-type=module", "--eval", r["eval"], r["man"], r["emap"])
        defs += [
            ("ts_coverage", 600, (cov, hlp), "isolated", "exit_zero", None),
            ("ts_total_lines", 30, (), "isolated", "ts_total_lines", 85),
            ("ts_diff_lines", 30, (), "isolated", "ts_diff_lines", 90),
        ]
    if level == "V2":
        defs.extend((cid, 30, (), "isolated", cid, None) for cid in V2_EXTRA_CHECK_IDS)
    execs: list[tuple[str, tuple[str, ...], str, int, tuple[str, ...]]] = []
    for cid, to, cmds, role, _p, _t in defs:
        for idx, argv in enumerate(cmds):
            cids = (
                ("ts_coverage", "acceptance", "integration")
                if level == "V2" and cid == "ts_coverage" and idx == 0
                else (cid,)
            )
            ex_to = 30 if cid == "ts_coverage" and idx == 1 else to
            execs.append((f"EXEC-{len(execs) + 1:03d}", argv, role, ex_to, cids))
    return defs, execs


def _node_plan(bundle: PolicyBundle, ctx: VerificationContext, level: str) -> VerificationPlan:
    """Expand fixed roles, never commands supplied by a Node Policy."""
    from aiflow.node_execution import NODE_COVERAGE_HELPER, NODE_ISTANBUL_HELPER

    rev2 = bundle.policy_version == "3.2.0"
    _vreq(ctx.ci_run_dir is None and (level != "V2" or rev2), "NODE_CAPABILITY_UNAVAILABLE")
    _vreq(level in {"V0", "V1", "V2"}, "VERIFY_LEVEL_INVALID")
    rdir, roles = _run_directory(ctx), ctx.node_bindings
    _vreq(roles is not None, "NODE_MATERIALS_REQUIRED")
    assert roles is not None
    toks = {
        "py": ctx.python,
        "node": roles.node_executable,
        "npm": roles.npm_cli,
        "ucfg": str(roles.user_config),
        "gcfg": str(roles.global_config),
        "git": roles.git_executable,
        "task": ctx.task_id,
        "base": ctx.base_commit,
        "subj": ctx.subject_commit,
        "cov": str(roles.coverage_directory),
        "vcfg": str(roles.execution_root / "vitest.config.ts"),
        "vrep": str(roles.coverage_directory.parent / "vitest.json"),
        "eval": NODE_ISTANBUL_HELPER if rev2 else NODE_COVERAGE_HELPER,
        "man": str(roles.source_manifest_file),
        "emap": str(roles.expected_map_file),
    }
    cwds = {"original": ctx.repository_root, "isolated": roles.execution_root}
    defs, raw_ex = build_node_plan_items(level, rev2, toks)
    chks = tuple(
        VerificationCheck(c, level, cmds[0] if cmds else (), {}, cwds[role], to, True, p, thr)
        for c, to, cmds, role, p, thr in defs
    )
    execs = tuple(
        VerificationExecution(e, a, {}, cwds[role], to, cids) for e, a, role, to, cids in raw_ex
    )
    return VerificationPlan(level, rdir, chks, execs, (), (), ctx.subject_commit)


def parse_verification_plan(
    bundle: PolicyBundle,
    context: VerificationContext,
    *,
    level: Literal["V0", "V1", "V2"],
    tool_available: Callable[[tuple[str, ...]], bool] = _tool_available,
) -> VerificationPlan:
    """Parse exactly the selected V0/V1 Policy checks, without starting processes."""
    from aiflow.policy import is_node_policy

    if is_node_policy(bundle):
        return _node_plan(bundle, context, level)
    doc: Any = bundle.documents["verification-levels.yaml"]
    raw_ph = doc.get("allowed_placeholders", []) if isinstance(doc, Mapping) else ()
    exp_ph = {f"{{{n}}}" for n in ALLOWED_VARIABLES}
    _vreq(
        isinstance(doc, Mapping) and isinstance(raw_ph, list) and set(raw_ph) == exp_ph,
        "VERIFICATION_PLACEHOLDER_INVALID",
    )
    rc, re_ = doc.get("allowed_commands", []), doc.get("allowed_environment", [])
    cmds = {str(x) for x in rc} if isinstance(rc, list) else set()
    envs = {str(x) for x in re_} if isinstance(re_, list) else set()
    _vreq(
        cmds == {"{python}", "diff-cover"} and envs == {"COVERAGE_FILE"},
        "VERIFICATION_POLICY_INVALID",
    )
    rdir, levels = _run_directory(context), _levels(bundle)
    _vreq(level in levels, "VERIFICATION_POLICY_INVALID")
    by_id, req_ids = _commands_for(levels[level]), _required_ids(level)
    _vreq(set(by_id) == set(req_ids), "VERIFICATION_CATEGORY_MISSING")
    pfx_rules = {
        "V1": ("V0", V0_CHECK_IDS, "VERIFICATION_V1_PREFIX_INVALID"),
        "V2": ("V1", V1_CHECK_IDS, "VERIFICATION_V2_PREFIX_INVALID"),
    }
    if level in pfx_rules:
        prev_l, p_ids, p_code = pfx_rules[level]
        prev = _commands_for(levels[prev_l])
        _vreq(not any(dict(by_id[c]) != dict(prev[c]) for c in p_ids), p_code)
    if level == "V2":
        _vreq(
            not any(by_id[c].get("required") is not True for c in V2_EXTRA_CHECK_IDS),
            "VERIFICATION_V2_EXTRA_INVALID",
        )
    chks = tuple(_parse_check(by_id[c], level, context, rdir, cmds, envs) for c in req_ids)
    _vreq(
        len({c.argv[3] for c in chks if c.check_id in PYTEST_CHECK_IDS}) <= 1,
        "VERIFICATION_COVERAGE_CONFIG_INVALID",
    )
    grp: dict[tuple[object, ...], list[str]] = {}
    fst: dict[tuple[object, ...], VerificationCheck] = {}
    for c in chks:
        ident = (c.argv, tuple(sorted(c.environment.items())), c.cwd, c.log_sensitivity)
        grp.setdefault(ident, []).append(c.check_id)
        fst.setdefault(ident, c)
    execs = tuple(
        VerificationExecution(
            f"EXEC-{i:03d}",
            fst[id_].argv,
            fst[id_].environment,
            fst[id_].cwd,
            max(c.timeout_seconds for c in chks if c.check_id in grp[id_]),
            tuple(grp[id_]),
        )
        for i, id_ in enumerate(grp, 1)
    )
    blk = tuple(
        sorted(
            f"VERIFICATION_TOOL_MISSING:{c.check_id}"
            for c in chks
            if c.required and not tool_available(c.argv)
        )
    )
    unv = tuple(sorted(c.check_id for c in chks if not c.required and not tool_available(c.argv)))
    return VerificationPlan(level, rdir, chks, execs, blk, unv, context.subject_commit)


def parse_check_result(
    check: VerificationCheck,
    *,
    returncode: int | None,
    output: str = "",
    coverage_xml_exists: bool = True,
) -> ParsedCheckResult:
    """Interpret runner facts deterministically, including the diff-cover 90% threshold."""
    if returncode is None:
        return ParsedCheckResult("unverified", "VERIFICATION_NO_RESULT")
    if returncode != 0:
        return ParsedCheckResult("failed", "VERIFICATION_COMMAND_FAILED")
    if check.result_parser == "coverage_xml" and not coverage_xml_exists:
        return ParsedCheckResult("failed", "VERIFICATION_COVERAGE_XML_MISSING")
    if check.result_parser == "diff_cover":
        if "No lines with coverage information in this diff." in output:
            return ParsedCheckResult("passed")
        m = re.search(r"(?:TOTAL|coverage)[^0-9]*([0-9]+(?:\.[0-9]+)?)%", output, re.I)
        if m is None:
            return ParsedCheckResult("failed", "VERIFICATION_DIFF_COVERAGE_UNPARSEABLE")
        try:
            thr = float(check.threshold or check.argv[check.argv.index("--fail-under") + 1])
        except (ValueError, IndexError):
            return ParsedCheckResult("failed", "VERIFICATION_DIFF_COVERAGE_UNPARSEABLE")
        if float(m.group(1)) < thr:
            return ParsedCheckResult("failed", "VERIFICATION_DIFF_COVERAGE_BELOW_THRESHOLD")
    return ParsedCheckResult("passed")
