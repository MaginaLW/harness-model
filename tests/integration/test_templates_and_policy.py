"""Integration checks for the stage-one Policy and artifact templates."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from aiflow.contracts import validate_contract
from tests._support import run_git

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
POLICY_ROOT = REPOSITORY_ROOT / ".ai" / "policy"
TEMPLATE_ROOT = REPOSITORY_ROOT / ".ai" / "templates"
POLICY_FILES = ("hard-rules.yaml", "routing.yaml", "verification-levels.yaml", "permissions.yaml")
EXPECTED_PLACEHOLDERS = {
    "{base_commit}",
    "{python}",
    "{repository_root}",
    "{run_dir}",
    "{subject_commit}",
    "{task_id}",
}
EXPECTED_V0_CHECKS = {"contract", "scope", "ruff_check", "ruff_format_check", "smoke"}
EXPECTED_V1_EXTRA = {"coverage_xml", "diff_coverage", "mypy", "regression_tests", "unit_tests"}
EXPECTED_V2_EXTRA = {"acceptance", "integration", "targeted_mutation", "independent_verifier"}
EXPECTED_FORBIDDEN = {"delete", "deploy", "merge", "paid_external_call", "push", "secret_export"}
PLACEHOLDER_RE = re.compile(r"\{[^{}]+\}")
pytestmark = pytest.mark.contract

PolicyBundle = dict[str, dict[str, Any]]


def load_policy_bundle(directory: Path = POLICY_ROOT) -> PolicyBundle:
    bundle: PolicyBundle = {}
    for fn in POLICY_FILES:
        val = yaml.safe_load((directory / fn).read_text(encoding="utf-8"))
        assert isinstance(val, dict)
        bundle[fn] = val
    return bundle


def _entries(b: PolicyBundle) -> list[dict[str, Any]]:
    return [
        *b["hard-rules.yaml"]["rules"],
        *b["routing.yaml"]["rules"],
        b["routing.yaml"]["default_route"],
        *b["permissions.yaml"]["rules"],
    ]


def _check(b: PolicyBundle, lid: str, cid: str) -> dict[str, Any]:
    lvl = next(lvl for lvl in b["verification-levels.yaml"]["levels"] if lvl["id"] == lid)
    return next(c for c in lvl["checks"] if c["id"] == cid)


def policy_bundle_errors(bundle: PolicyBundle) -> list[str]:
    errors = [
        f"{fn}{err}" for fn, val in bundle.items() for err in validate_contract("policy", val)
    ]
    ids = [e["id"] for e in _entries(bundle) if isinstance(e.get("id"), str)]
    if len(ids) != len(set(ids)):
        errors.append("policy: rule IDs must be globally unique")
    dr = bundle["routing.yaml"].get("default_route", {})
    if dr.get("id") != "ROUTE-DEFAULT-REVIEW" or dr.get("route") != "REVIEW":
        errors.append("routing: explicit default REVIEW is required")

    ver = bundle["verification-levels.yaml"]
    allowed_ph = set(ver.get("allowed_placeholders", []))
    if allowed_ph != EXPECTED_PLACEHOLDERS:
        errors.append("verification: allowed placeholders differ from the closed set")
    allowed_cmds, allowed_env = (
        set(ver.get("allowed_commands", [])),
        set(ver.get("allowed_environment", [])),
    )
    for lvl in ver.get("levels", []):
        for chk in lvl.get("checks", []):
            cmd, cid = chk.get("command"), chk.get("id")
            if isinstance(cmd, list) and cmd:
                if cmd[0] not in allowed_cmds:
                    errors.append(f"verification: unknown command for {cid}")
                if not set(PLACEHOLDER_RE.findall(" ".join(cmd))) <= allowed_ph:
                    errors.append(f"verification: unknown placeholder for {cid}")
            env = chk.get("environment", {})
            if isinstance(env, dict):
                if not set(env) <= allowed_env:
                    errors.append(f"verification: unknown environment key for {cid}")
                if not set(PLACEHOLDER_RE.findall(" ".join(map(str, env.values())))) <= allowed_ph:
                    errors.append(f"verification: unknown environment placeholder for {cid}")

    rd = ver.get("run_directories", {})
    if rd.get("local_root") != "{repository_root}/.ai/tasks/{task_id}/logs":
        errors.append("verification: local run_dir must stay under the current task logs")
    if rd.get("ci_root_source") != "runner_temp":
        errors.append("verification: CI run_dir must come from runner temp")
    if rd.get("require_descendant") is not True:
        errors.append("verification: run_dir containment must be enforced")

    by_lvl = {lvl["id"]: {c["id"] for c in lvl["checks"]} for lvl in ver.get("levels", [])}
    v0, v1, v2 = by_lvl.get("V0", set()), by_lvl.get("V1", set()), by_lvl.get("V2", set())
    if v0 != EXPECTED_V0_CHECKS:
        errors.append("verification: V0 check set is incomplete")
    if not v0 <= v1:
        errors.append("verification: V1 must include every V0 check")
    if not EXPECTED_V1_EXTRA <= v1:
        errors.append("verification: V1 check set is incomplete")
    if v2 != v1 | EXPECTED_V2_EXTRA:
        errors.append("verification: V2 check set is incomplete")
    cov_cmd = _check(bundle, "V1", "coverage_xml").get("command")
    for cid in ("unit_tests", "regression_tests", "acceptance", "integration"):
        c = _check(bundle, "V2", cid)
        if c.get("command") != cov_cmd:
            errors.append(f"verification: {cid} must share the full coverage pytest run")
        if c.get("required") is not True or c.get("result_parser") != "pytest":
            errors.append(f"verification: {cid} must be a required pytest check")
    if _check(bundle, "V1", "coverage_xml").get("environment") != {
        "COVERAGE_FILE": "{run_dir}/.coverage"
    }:
        errors.append("verification: coverage environment is not isolated to run_dir")
    dc = _check(bundle, "V1", "diff_coverage")
    if dc.get("threshold") != 90:
        errors.append("verification: diff-cover threshold must be 90")
    if dc.get("command") != [
        "{python}",
        "tools/ci/check_coverage.py",
        "--run-dir",
        "{run_dir}",
        "--base",
        "{base_commit}",
    ]:
        errors.append("verification: domain coverage must use the fixed checker and run binding")
    perms = bundle["permissions.yaml"]
    if set(perms.get("forbidden_automatic_actions", [])) != EXPECTED_FORBIDDEN:
        errors.append("permissions: automatic forbidden action set is incomplete")
    if perms.get("allowed_automatic_actions") != ["read"]:
        errors.append("permissions: automatic allowlist must be the explicit read singleton")
    return sorted(set(errors))


def test_policy_invariants_controlled_actions_and_templates() -> None:
    bundle = load_policy_bundle()
    assert policy_bundle_errors(bundle) == []
    assert all(isinstance(e["priority"], int) for e in _entries(bundle))

    sch = json.loads(
        (REPOSITORY_ROOT / ".ai/schemas/decision-unit.schema.json").read_text(encoding="utf-8")
    )
    sch_acts = set(sch["properties"]["controlled_actions"]["items"]["enum"])
    rule_acts = {
        a
        for r in bundle["hard-rules.yaml"]["rules"]
        for c in r["conditions"]
        if c["field"] == "controlled_actions"
        for a in c["value"]
    }
    assert rule_acts == sch_acts

    assert (
        validate_contract(
            "task", yaml.safe_load((TEMPLATE_ROOT / "task.yaml").read_text(encoding="utf-8"))
        )
        == []
    )
    assert (
        validate_contract(
            "evidence", json.loads((TEMPLATE_ROOT / "evidence.json").read_text(encoding="utf-8"))
        )
        == []
    )

    for fn, headings in {
        "spec.md": ["目标", "范围", "非目标", "验收条件", "禁止动作", "错误行为", "回滚"],
        "review-package.md": [
            "审核目标",
            "背景",
            "代码地图",
            "语义变更",
            "风险",
            "证据",
            "审核问题",
            "推荐结论",
        ],
    }.items():
        actual = [
            ln.removeprefix("## ").strip()
            for ln in (TEMPLATE_ROOT / fn).read_text(encoding="utf-8").splitlines()
            if ln.startswith("## ")
        ]
        assert actual == headings and all(actual.count(h) == 1 for h in headings)

    ask_txt = (TEMPLATE_ROOT / "ask.md").read_text(encoding="utf-8")
    assert "2—4" in ask_txt and all(
        f"`{f}`" in ask_txt
        for f in ("option_id", "description", "benefit", "cost", "risk", "recommended")
    )
    all_txt = "\n".join(
        p.read_text(encoding="utf-8")
        for p in [*TEMPLATE_ROOT.rglob("*"), *POLICY_ROOT.rglob("*")]
        if p.is_file()
    )
    assert not re.search(r"TBD|TODO|稍后补充", all_txt, flags=re.IGNORECASE)


@pytest.mark.parametrize(
    ("mutator", "expected_substrings"),
    [
        (
            lambda b: b["hard-rules.yaml"]["rules"][0]["conditions"][0].__setitem__(
                "operator", "eval"
            ),
            None,
        ),
        (
            lambda b: b["verification-levels.yaml"]["levels"][0]["checks"][0].__setitem__(
                "id", "shell"
            ),
            None,
        ),
        (
            lambda b: b["routing.yaml"]["rules"][0].__setitem__(
                "id", b["hard-rules.yaml"]["rules"][0]["id"]
            ),
            ["policy: rule IDs must be globally unique"],
        ),
        (
            lambda b: b["routing.yaml"]["default_route"].__setitem__("route", "AUTO"),
            ["routing: explicit default REVIEW is required"],
        ),
        (
            lambda b: b["verification-levels.yaml"]["levels"][0]["checks"][0].__setitem__(
                "command", "ruff"
            ),
            None,
        ),
        (
            lambda b: b["verification-levels.yaml"]["levels"][0]["checks"][0].update(
                {
                    "command": ["powershell", "{unknown_root}"],
                    "environment": {"TOKEN": "{unknown_secret}"},
                }
            ),
            ["unknown command", "unknown placeholder", "unknown environment"],
        ),
        (
            lambda b: b["verification-levels.yaml"]["run_directories"].__setitem__(
                "local_root", "C:/temp"
            ),
            ["verification: local run_dir must stay under the current task logs"],
        ),
        (
            lambda b: _check(b, "V1", "diff_coverage").__setitem__("threshold", 89),
            ["verification: diff-cover threshold must be 90"],
        ),
        (
            lambda b: _check(b, "V1", "diff_coverage").__setitem__(
                "command", ["diff-cover", "{run_dir}/coverage.xml"]
            ),
            ["verification: domain coverage must use the fixed checker and run binding"],
        ),
        (
            lambda b: next(
                lvl for lvl in b["verification-levels.yaml"]["levels"] if lvl["id"] == "V1"
            ).__setitem__(
                "checks",
                [
                    c
                    for c in next(
                        lvl for lvl in b["verification-levels.yaml"]["levels"] if lvl["id"] == "V1"
                    )["checks"]
                    if c["id"] != "scope"
                ],
            ),
            ["verification: V1 must include every V0 check"],
        ),
        (
            lambda b: (
                _check(b, "V2", "acceptance").__setitem__(
                    "command", ["{python}", "-m", "aiflow", "--help"]
                ),
                _check(b, "V2", "integration").__setitem__("result_parser", "exit_zero"),
            ),
            [
                "verification: acceptance must share the full coverage pytest run",
                "verification: integration must be a required pytest check",
            ],
        ),
    ],
)
def test_policy_bundle_errors_reject_mutations(
    mutator: Any, expected_substrings: list[str] | None
) -> None:
    b = load_policy_bundle()
    mutator(b)
    errs = policy_bundle_errors(b)
    assert errs
    if expected_substrings:
        for sub in expected_substrings:
            assert any(sub in e for e in errs)


@pytest.mark.parametrize("governed_path", ["setup.py", "MANIFEST.in", "tools/hooks/pre_command.py"])
def test_maintenance_route_requires_task_for_governance_surface_additions(
    tmp_path: Path, governed_path: str
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init")
    run_git(root, "config", "user.email", "ci@example.invalid")
    run_git(root, "config", "user.name", "CI")
    (root / ".ai/policy").mkdir(parents=True)
    (root / ".ai/repository-id").write_text("repo-stable\n", encoding="utf-8")
    (root / ".ai/bootstrap-mode.yaml").write_text(
        "mode: bootstrap_auto\nstatus: active\n", encoding="utf-8"
    )
    (root / ".ai/policy/hard-rules.yaml").write_bytes(
        (POLICY_ROOT / "hard-rules.yaml").read_bytes()
    )
    run_git(root, "add", ".")
    run_git(root, "commit", "-m", "base")
    base = run_git(root, "rev-parse", "HEAD")

    target = root / governed_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# gov\n", encoding="utf-8")
    run_git(root, "add", ".")
    run_git(root, "commit", "-m", "touch")
    head = run_git(root, "rev-parse", "HEAD")

    res = subprocess.run(
        [
            sys.executable,
            str(REPOSITORY_ROOT / "tools/ci/resolve_task.py"),
            "--route",
            "--base",
            base,
            "--head",
            head,
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert res.returncode == 1 and "implementation task" in res.stderr
