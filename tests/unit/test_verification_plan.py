"""V0/V1/V2 Policy plan parsing tests without executing project verification commands."""

from __future__ import annotations

import json
import sys
import tempfile
import tomllib
from copy import deepcopy
from pathlib import Path

import pytest

from aiflow import verification_service
from aiflow.errors import ContractError
from aiflow.policy import PolicyBundle, load_policy_bundle
from aiflow.verification import (
    VerificationCheck,
    VerificationContext,
    _required_ids,
    parse_check_result,
    parse_verification_plan,
)

ROOT = Path(__file__).resolve().parents[2]
_PYTEST_IDS = {"unit_tests", "regression_tests", "coverage_xml", "acceptance", "integration"}


def context(tmp_path: Path, **changes: object) -> VerificationContext:
    return VerificationContext(
        **{
            "repository_root": ROOT,
            "task_id": "TASK-0001",
            "base_commit": "a" * 40,
            "subject_commit": "b" * 40,
            "python": sys.executable,
            "run_id": "run-001",
            "ci_run_dir": None,
            **changes,
        }  # type: ignore[arg-type]
    )


def plan(
    level: str,
    tmp_path: Path,
    bundle: PolicyBundle | None = None,
    *,
    tool: bool = True,
    **ctx: object,
):
    return parse_verification_plan(
        bundle or load_policy_bundle(ROOT),
        context(tmp_path, **ctx),
        level=level,  # type: ignore[arg-type]
        tool_available=lambda _t: tool,
    )


def bundle_copy() -> PolicyBundle:
    b = load_policy_bundle(ROOT)
    return PolicyBundle(deepcopy(b.documents), b.policy_version, b.sha256)


def checks(bundle: PolicyBundle, level: str) -> list[dict[str, object]]:
    return next(
        item
        for item in bundle.documents["verification-levels.yaml"]["levels"]
        if item["id"] == level
    )["checks"]


def _parse_err(bundle: PolicyBundle, tmp_path: Path, level: str = "V0", **ctx: object) -> str:
    with pytest.raises(ContractError) as caught:
        plan(level, tmp_path, bundle, **ctx)
    return caught.value.code


def _configure_portable(
    bundle: PolicyBundle,
    *,
    cov_target: str = "sample_pkg",
    sources: tuple[str, ...] = ("src/sample_pkg",),
) -> None:
    source_args = [arg for s in sources for arg in ("--source", s)]
    for lid in ("V1", "V2"):
        for item in checks(bundle, lid):
            if item["id"] in _PYTEST_IDS:
                item["command"] = [
                    "{python}",
                    "-m",
                    "pytest",
                    f"--cov={cov_target}",
                    "--cov-branch",
                    "--cov-report=xml:{run_dir}/coverage.xml",
                ]
            elif item["id"] == "diff_coverage":
                item["command"] = [
                    "{python}",
                    "-m",
                    "aiflow.coverage_check",
                    "--run-dir",
                    "{run_dir}",
                    "--base",
                    "{base_commit}",
                    *source_args,
                ]


@pytest.mark.parametrize("level", ["V0", "V1", "V2"])
def test_plan_fixture_order_prefix_and_run_dir(level: str, tmp_path: Path) -> None:
    expected = json.loads(
        (ROOT / f"tests/fixtures/verification/plans/{level.lower()}.json").read_text()
    )
    parsed = plan(level, tmp_path)
    assert [c.check_id for c in parsed.checks] == expected["check_ids"]
    assert parsed.run_dir.is_relative_to(ROOT / ".ai/tasks/TASK-0001/logs")
    if level == "V1":
        v0 = plan("V0", tmp_path)
        assert [c.check_id for c in parsed.checks][: len(v0.checks)] == [
            c.check_id for c in v0.checks
        ]
        cov = next(c for c in parsed.checks if c.check_id == "coverage_xml")
        assert (
            cov.environment["COVERAGE_FILE"] == (parsed.run_dir / ".coverage").as_posix()
            and parsed.comparison_subject == "b" * 40
        )
    if level == "V2":
        assert all(c.required for c in parsed.checks[-4:])


@pytest.mark.parametrize("level", ["V1", "V2"])
def test_pytest_checks_share_one_full_coverage_execution_and_diff_cover(
    level: str, tmp_path: Path
) -> None:
    parsed = plan(level, tmp_path)
    by_id = {c.check_id: c for c in parsed.checks}
    pids = ("unit_tests", "regression_tests", "coverage_xml") + (
        ("acceptance", "integration") if level == "V2" else ()
    )
    suite = (
        sys.executable,
        "-m",
        "pytest",
        "--cov=aiflow",
        "--cov-branch",
        f"--cov-report=xml:{(parsed.run_dir / 'coverage.xml').as_posix()}",
    )
    for cid in pids:
        c = by_id[cid]
        assert c.argv == suite and c.timeout_seconds == 3000 and c.required is True
        assert c.environment == {"COVERAGE_FILE": (parsed.run_dir / ".coverage").as_posix()}
        assert c.result_parser == ("coverage_xml" if cid == "coverage_xml" else "pytest")
    pex = [x for x in parsed.executions if "pytest" in x.argv]
    assert len(pex) == 1 and pex[0].check_ids == pids and pex[0].timeout_seconds == 3000

    dc = by_id["diff_coverage"]
    assert dc.argv == (
        sys.executable,
        "tools/ci/check_coverage.py",
        "--run-dir",
        parsed.run_dir.as_posix(),
        "--base",
        "a" * 40,
    )
    assert (
        dc.cwd == ROOT.resolve()
        and dc.environment == {}
        and dc.timeout_seconds == 120
        and dc.required is True
        and dc.result_parser == "exit_zero"
        and dc.threshold == 90
    )
    assert parse_check_result(dc, returncode=0, output="ok").conclusion == "passed"
    assert parse_check_result(dc, returncode=1, output="TOTAL 100%").conclusion == "failed"


@pytest.mark.parametrize(
    ("level", "check_id", "command", "parser"),
    [
        ("V2", "acceptance", ["{python}", "-m", "aiflow", "--help"], "pytest"),
        ("V2", "acceptance", ["{python}", "-m", "pytest", "tests/acceptance", "-q"], "pytest"),
        ("V2", "integration", ["{python}", "-m", "pytest", "tests/integration", "-q"], "pytest"),
        ("V2", "integration", None, "exit_zero"),
        ("V1", "unit_tests", ["{python}", "-m", "pytest", "tests/unit", "-q"], "pytest"),
        ("V1", "regression_tests", ["{python}", "-m", "pytest", "-q"], "pytest"),
    ],
)
def test_pytest_checks_reject_non_full_suite_commands(
    tmp_path: Path, level: str, check_id: str, command: list[str] | None, parser: str
) -> None:
    b = bundle_copy()
    chk = next(i for i in checks(b, level) if i["id"] == check_id)
    if command is not None:
        chk["command"] = command
    chk["result_parser"] = parser
    assert _parse_err(b, tmp_path, level) == "VERIFICATION_COMMAND_INVALID"


@pytest.mark.parametrize("selector", ["tests/unit", "-k", "--ignore=tests/acceptance", "-x"])
def test_shared_subset_selector_is_rejected(tmp_path: Path, selector: str) -> None:
    b = bundle_copy()
    for lid in ("V1", "V2"):
        for item in checks(b, lid):
            if item["id"] in _PYTEST_IDS:
                item["command"] = [*item["command"], selector]
    assert _parse_err(b, tmp_path, "V2") in {
        "VERIFICATION_COMMAND_INVALID",
        "VERIFICATION_COVERAGE_CONFIG_INVALID",
    }


@pytest.mark.parametrize("level", ["V1", "V2"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("timeout_seconds", 600),
        ("timeout_seconds", 1200),
        ("environment", {"COVERAGE_FILE": "{run_dir}/other.coverage"}),
        (
            "command",
            [
                "diff-cover",
                "-m",
                "pytest",
                "--cov=aiflow",
                "--cov-branch",
                "--cov-report=xml:{run_dir}/coverage.xml",
            ],
        ),
    ],
)
def test_pytest_checks_pin_one_execution_shape(
    tmp_path: Path, level: str, field: str, value: object
) -> None:
    b = bundle_copy()
    for lid in ("V1", "V2"):
        for item in checks(b, lid):
            if item["id"] in _PYTEST_IDS:
                item[field] = deepcopy(value)
    assert _parse_err(b, tmp_path, level) in {
        "VERIFICATION_COMMAND_INVALID",
        "VERIFICATION_COVERAGE_CONFIG_INVALID",
    }


def test_pyproject_collects_whole_tree_and_v2_prefix_extra_validations(tmp_path: Path) -> None:
    opts = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["tool"]["pytest"][
        "ini_options"
    ]
    assert opts["testpaths"] == ["tests"] and opts["addopts"] == "-ra"

    for mut, code in [
        (
            lambda b: checks(b, "V2")[0].__setitem__("timeout_seconds", 31),
            "VERIFICATION_V2_PREFIX_INVALID",
        ),
        (lambda b: checks(b, "V2").pop(), "VERIFICATION_CATEGORY_MISSING"),
        (
            lambda b: checks(b, "V2")[-1].__setitem__("required", False),
            "VERIFICATION_V2_EXTRA_INVALID",
        ),
    ]:
        b = bundle_copy()
        mut(b)
        assert _parse_err(b, tmp_path, "V2") == code


def test_unknown_level_missing_tools_and_ci_or_local_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _parse_err(bundle_copy(), tmp_path, "V3") == "VERIFICATION_POLICY_INVALID"
    with pytest.raises(ContractError) as req_err:
        _required_ids("V3")
    assert req_err.value.code == "VERIFICATION_POLICY_INVALID"

    blocked = plan("V0", tmp_path, tool=False)
    assert not blocked.valid and blocked.blocking_reasons[0].startswith(
        "VERIFICATION_TOOL_MISSING:"
    )

    opt = bundle_copy()
    checks(opt, "V0")[0]["required"] = False
    opt_plan = plan("V0", tmp_path, opt, tool=False)
    assert (
        "contract" in opt_plan.unverified_check_ids
        and "VERIFICATION_TOOL_MISSING:contract" not in opt_plan.blocking_reasons
    )

    assert (
        _parse_err(load_policy_bundle(ROOT), tmp_path, "V0", ci_run_dir=ROOT)
        == "CI_RUN_DIR_INVALID"
    )
    assert (
        _parse_err(load_policy_bundle(ROOT), tmp_path, "V0", ci_run_dir=Path(tempfile.gettempdir()))
        == "CI_RUN_DIR_INVALID"
    )
    assert (
        _parse_err(load_policy_bundle(ROOT), tmp_path, "V0", repository_root=tmp_path / "missing")
        == "VERIFICATION_CWD_INVALID"
    )

    with tempfile.TemporaryDirectory(prefix="aiflow-plan-ci-") as d:
        assert plan("V0", tmp_path, ci_run_dir=Path(d)).run_dir == Path(d).resolve()

    py_tmp = tmp_path / "python-temp"
    ci_dir, sib = py_tmp / "ci-run", tmp_path / "runner-temp"
    for d in (ci_dir, sib):
        d.mkdir(parents=True)
    monkeypatch.setattr("aiflow.verification.tempfile.gettempdir", lambda: str(py_tmp))
    assert plan("V0", tmp_path, ci_run_dir=ci_dir).run_dir == ci_dir.resolve()
    for bad in (py_tmp, sib):
        assert (
            _parse_err(load_policy_bundle(ROOT), tmp_path, "V0", ci_run_dir=bad)
            == "CI_RUN_DIR_INVALID"
        )

    repo, out = tmp_path / "repository", tmp_path / "outside"
    (repo / ".ai/tasks/TASK-0001").mkdir(parents=True)
    out.mkdir()
    try:
        (repo / ".ai/tasks/TASK-0001/logs").symlink_to(out, target_is_directory=True)
    except OSError:
        pass
    else:
        assert (
            _parse_err(load_policy_bundle(ROOT), tmp_path, "V0", repository_root=repo)
            == "VERIFICATION_RUN_DIR_INVALID"
        )


@pytest.mark.parametrize(
    ("mut", "code"),
    [
        (lambda i: i.update(command="python -m aiflow --help"), "VERIFICATION_COMMAND_INVALID"),
        (lambda i: i.update(timeout_seconds=0), "VERIFICATION_TIMEOUT_INVALID"),
        (lambda i: i.update(result_parser="unknown"), "VERIFICATION_CHECK_INVALID"),
        (lambda i: i.update(command=["{python}", "{unknown}"]), "VERIFICATION_PLACEHOLDER_INVALID"),
        (lambda i: i.update(environment={"PATH": "value"}), "VERIFICATION_ENV_INVALID"),
    ],
)
def test_invalid_check_shape_is_rejected(tmp_path: Path, mut, code: str) -> None:
    b = bundle_copy()
    mut(checks(b, "V0")[0])
    assert _parse_err(b, tmp_path, "V0") == code


def test_category_prefix_placeholders_allowlists_and_coverage_tampering(tmp_path: Path) -> None:
    for lvl, mut, code in [
        (
            "V0",
            lambda b: checks(b, "V0").append(deepcopy(checks(b, "V0")[0])),
            "VERIFICATION_CATEGORY_DUPLICATE",
        ),
        ("V0", lambda b: checks(b, "V0").pop(), "VERIFICATION_CATEGORY_MISSING"),
        (
            "V0",
            lambda b: checks(b, "V0").append(deepcopy(checks(b, "V1")[-1])),
            "VERIFICATION_CATEGORY_MISSING",
        ),
        (
            "V1",
            lambda b: checks(b, "V1")[0].__setitem__(
                "timeout_seconds", checks(b, "V1")[0]["timeout_seconds"] + 1
            ),
            "VERIFICATION_V1_PREFIX_INVALID",
        ),
        (
            "V0",
            lambda b: b.documents["verification-levels.yaml"]["allowed_placeholders"].pop(),
            "VERIFICATION_PLACEHOLDER_INVALID",
        ),
        (
            "V0",
            lambda b: b.documents["verification-levels.yaml"]["allowed_commands"].append("unsafe"),
            "VERIFICATION_POLICY_INVALID",
        ),
    ]:
        b = bundle_copy()
        mut(b)
        assert _parse_err(b, tmp_path, lvl) == code
    assert (
        _parse_err(load_policy_bundle(ROOT), tmp_path, "V0", python="{run_dir}")
        == "VERIFICATION_PLACEHOLDER_INVALID"
    )

    b = bundle_copy()
    next(i for i in checks(b, "V1") if i["id"] == "coverage_xml")["environment"][
        "COVERAGE_FILE"
    ] = "C:/.coverage"
    assert _parse_err(b, tmp_path, "V1") in {
        "VERIFICATION_ENV_INVALID",
        "VERIFICATION_COVERAGE_CONFIG_INVALID",
    }

    b2 = bundle_copy()
    xc = next(i for i in checks(b2, "V1") if i["id"] == "coverage_xml")
    xc["command"][
        next(idx for idx, a in enumerate(xc["command"]) if a.startswith("--cov-report=xml:"))
    ] = "--cov-report=xml:C:/coverage.xml"
    assert _parse_err(b2, tmp_path, "V1") == "VERIFICATION_COVERAGE_CONFIG_INVALID"

    for arg in ("--cov=aiflow", "--cov-branch"):
        b3 = bundle_copy()
        next(i for i in checks(b3, "V1") if i["id"] == "coverage_xml")["command"].remove(arg)
        assert _parse_err(b3, tmp_path, "V1") == "VERIFICATION_COVERAGE_CONFIG_INVALID"

    for mut in [
        lambda c: c["command"].__setitem__(c["command"].index("{base_commit}"), "c" * 40),
        lambda c: c["command"].__setitem__(c["command"].index("{run_dir}"), "{run_dir}/other"),
        lambda c: c.__setitem__("threshold", 89),
        lambda c: c["command"].extend(["--base", "c" * 40]),
        lambda c: c["command"].extend(["--run-dir", "{run_dir}/other"]),
    ]:
        b4 = bundle_copy()
        mut(next(i for i in checks(b4, "V1") if i["id"] == "diff_coverage"))
        assert _parse_err(b4, tmp_path, "V1") == "VERIFICATION_DIFF_COVERAGE_CONFIG_INVALID"


@pytest.mark.parametrize("level", ["V1", "V2"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        (
            "command",
            [
                "diff-cover",
                "tools/ci/check_coverage.py",
                "--run-dir",
                "{run_dir}",
                "--base",
                "{base_commit}",
            ],
        ),
        (
            "command",
            ["{python}", "tools/ci/other.py", "--run-dir", "{run_dir}", "--base", "{base_commit}"],
        ),
        (
            "command",
            [
                "{python}",
                "tools/ci/check_coverage.py",
                "--base",
                "{base_commit}",
                "--run-dir",
                "{run_dir}",
            ],
        ),
        ("command", ["{python}", "tools/ci/check_coverage.py", "--run-dir", "{run_dir}", "--base"]),
        (
            "command",
            [
                "{python}",
                "tools/ci/check_coverage.py",
                "--run-dir",
                "{run_dir}",
                "--base",
                "{base_commit}",
                "--total",
                "1",
            ],
        ),
        ("result_parser", "diff_cover"),
        ("required", False),
        ("environment", {"COVERAGE_FILE": "{run_dir}/.coverage"}),
        ("timeout_seconds", 119),
        ("timeout_seconds", 121),
        ("threshold", 89),
        ("threshold", 91),
        ("threshold", None),
    ],
)
def test_domain_coverage_check_rejects_tampering(
    tmp_path: Path, level: str, field: str, value: object
) -> None:
    b = bundle_copy()
    for lid in ("V1", "V2"):
        next(i for i in checks(b, lid) if i["id"] == "diff_coverage")[field] = deepcopy(value)
    assert _parse_err(b, tmp_path, level) == "VERIFICATION_DIFF_COVERAGE_CONFIG_INVALID"


def test_misc_root_cleanup_selected_empty_and_legacy_diff_cover(tmp_path: Path) -> None:
    before = ((ROOT / ".coverage").exists(), (ROOT / "coverage.xml").exists())
    parsed = plan("V1", tmp_path)
    assert ((ROOT / ".coverage").exists(), (ROOT / "coverage.xml").exists()) == before

    grouped = next(x for x in parsed.executions if "unit_tests" in x.check_ids)
    by_id = {x.check_id: x for x in parsed.checks}
    assert (
        grouped.check_ids == ("unit_tests", "regression_tests", "coverage_xml")
        and grouped.timeout_seconds == 3000
    )
    assert by_id["unit_tests"].argv == by_id["regression_tests"].argv == grouped.argv
    sel = verification_service._selected_plan(parsed, ("unit_tests",))
    assert sel.executions[0].argv == grouped.argv and sel.executions[0].timeout_seconds == 3000
    assert verification_service._empty_plan(parsed).executions == ()
    assert (
        parse_check_result(
            by_id["coverage_xml"], returncode=0, coverage_xml_exists=False
        ).reason_code
        == "VERIFICATION_COVERAGE_XML_MISSING"
    )

    dc = VerificationCheck(
        "diff_coverage",
        "V1",
        ("diff-cover", "coverage.xml", "--fail-under", "90"),
        {},
        tmp_path,
        120,
        True,
        "diff_cover",
        threshold=90,
    )
    assert (
        parse_check_result(
            dc, returncode=0, output="TOTAL 89%", coverage_xml_exists=True
        ).conclusion
        == "failed"
    )
    assert (
        parse_check_result(
            dc, returncode=0, output="TOTAL 90%", coverage_xml_exists=True
        ).conclusion
        == "passed"
    )
    assert (
        parse_check_result(
            dc,
            returncode=0,
            output="No lines with coverage information in this diff.",
            coverage_xml_exists=True,
        ).conclusion
        == "passed"
    )


@pytest.mark.parametrize("level", ["V1", "V2"])
@pytest.mark.parametrize("cov_target", ["sample_pkg", "src/sample_pkg", "pkg.subpkg"])
@pytest.mark.parametrize("sources", [(), ("src/mypkg",), ("src/pkg_a", "src/pkg_b")])
def test_portable_python_coverage_and_diff_coverage_plans_are_accepted(
    tmp_path: Path, level: str, cov_target: str, sources: tuple[str, ...]
) -> None:
    b = bundle_copy()
    _configure_portable(b, cov_target=cov_target, sources=sources)
    parsed = plan(level, tmp_path, b)
    pex = [x for x in parsed.executions if "pytest" in x.argv]
    assert len(pex) == 1 and f"--cov={cov_target}" in pex[0].argv
    dc = next(c for c in parsed.checks if c.check_id == "diff_coverage")
    assert dc.argv == (
        sys.executable,
        "-m",
        "aiflow.coverage_check",
        "--run-dir",
        parsed.run_dir.as_posix(),
        "--base",
        "a" * 40,
        *(a for s in sources for a in ("--source", s)),
    )
    assert dc.threshold == 90


@pytest.mark.parametrize(
    "unsafe_cov",
    ["", "../bad", "src/../bad", "/abs/pkg", "src/pkg/", "src\\pkg", "pkg bad", "--flag", "C:/pkg"],
)
def test_unsafe_pytest_cov_target_is_rejected(tmp_path: Path, unsafe_cov: str) -> None:
    b = bundle_copy()
    _configure_portable(b, cov_target=unsafe_cov)
    assert _parse_err(b, tmp_path, "V1") in {
        "VERIFICATION_COMMAND_INVALID",
        "VERIFICATION_COVERAGE_CONFIG_INVALID",
    }


@pytest.mark.parametrize(
    "level,cid",
    [
        ("V1", "coverage_xml"),
        ("V1", "regression_tests"),
        ("V2", "acceptance"),
        ("V2", "integration"),
    ],
)
def test_mismatched_pytest_cov_targets_in_same_level_are_rejected(
    tmp_path: Path, level: str, cid: str
) -> None:
    b = bundle_copy()
    _configure_portable(b, cov_target="pkg_a")
    for tl in ("V1", "V2") if level == "V1" else ("V2",):
        next(c for c in checks(b, tl) if c["id"] == cid)["command"][3] = "--cov=pkg_b"
    assert _parse_err(b, tmp_path, level) == "VERIFICATION_COVERAGE_CONFIG_INVALID"


@pytest.mark.parametrize(
    "unsafe_source",
    ["", ".", "..", "../bad", "src/../bad", "/abs", "src/", r"src\pkg", "C:/bad", "src pkg"],
)
def test_portable_diff_coverage_rejects_unsafe_source_args(
    tmp_path: Path, unsafe_source: str
) -> None:
    b = bundle_copy()
    _configure_portable(b, sources=(unsafe_source,))
    assert _parse_err(b, tmp_path, "V1") == (
        "VERIFICATION_COMMAND_INVALID"
        if unsafe_source == ""
        else "VERIFICATION_DIFF_COVERAGE_CONFIG_INVALID"
    )


@pytest.mark.parametrize(
    ("trailing", "threshold"),
    [
        (["--source"], 90),
        (["--other", "src/mypkg"], 90),
        (["--fail-under", "0"], 90),
        (["--source", "src/mypkg", "--base", "c" * 40], 90),
        (["--source", "src/mypkg"], 85),
        (["--source", "src/mypkg"], None),
    ],
)
def test_portable_diff_coverage_rejects_malformed_flags_and_threshold(
    tmp_path: Path, trailing: list[str], threshold: int | None
) -> None:
    b = bundle_copy()
    _configure_portable(b, sources=())
    for lid in ("V1", "V2"):
        item = next(c for c in checks(b, lid) if c["id"] == "diff_coverage")
        item["command"].extend(trailing)
        item["threshold"] = threshold
    assert _parse_err(b, tmp_path, "V1") == "VERIFICATION_DIFF_COVERAGE_CONFIG_INVALID"


def test_legacy_check_coverage_rejects_source_flag(tmp_path: Path) -> None:
    b = bundle_copy()
    for lid in ("V1", "V2"):
        next(c for c in checks(b, lid) if c["id"] == "diff_coverage")["command"].extend(
            ["--source", "src/aiflow"]
        )
    assert _parse_err(b, tmp_path, "V1") == "VERIFICATION_DIFF_COVERAGE_CONFIG_INVALID"
