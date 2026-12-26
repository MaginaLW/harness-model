"""Integration tests for cross-repository Python verification without repo-local scripts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import site
import subprocess
import sys
import tomllib
import venv
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from aiflow.initialization_manage import EXTERNAL_PYTHON_CI_BODY

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_ID = "123e4567-e89b-42d3-a456-426614174000"
GIT_ID = ["-c", "user.name=External Repo", "-c", "user.email=external@example.invalid"]


def _clean_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if k != "PYTHONPATH" and not k.startswith(("COVERAGE_", "COV_CORE_", "GIT_"))
    }


def _run(
    argv: list[str], *, cwd: Path, env: dict[str, str] | None = None, expected: int = 0
) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        argv,
        cwd=cwd,
        env=env if env is not None else _clean_env(),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=180,
    )
    assert res.returncode == expected, f"{argv}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return res


def _cli(
    py: str, cwd: Path, *args: str, env: dict[str, str] | None = None, expected: int = 0
) -> subprocess.CompletedProcess[str]:
    return _run([py, "-m", "aiflow", *args], cwd=cwd, env=env, expected=expected)


def _cli_json(py: str, cwd: Path, *args: str, env: dict[str, str] | None = None) -> dict[str, Any]:
    return json.loads(_cli(py, cwd, *args, env=env).stdout)


def _git_commit(repo: Path, msg: str, *adds: str, env: dict[str, str] | None = None) -> None:
    _run(["git", "add", *adds], cwd=repo, env=env)
    _run(["git", *GIT_ID, "commit", "-m", msg], cwd=repo, env=env)


def _create_isolated_python(venv_dir: Path) -> str:
    venv.create(venv_dir, with_pip=False, symlinks=False)
    sp = next(venv_dir.glob("**/site-packages"))
    (sp / "00-aiflow-workspace.pth").write_text(
        "\n".join([str(ROOT / "src"), *site.getsitepackages()]) + "\n", encoding="utf-8"
    )
    py = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    resolved = _run(
        [str(py), "-c", "import aiflow; print(aiflow.__file__)"], cwd=venv_dir
    ).stdout.strip()
    assert Path(resolved).resolve().is_relative_to((ROOT / "src/aiflow").resolve())
    return str(py)


@pytest.fixture(scope="module")
def isolated_python(tmp_path_factory: pytest.TempPathFactory) -> str:
    return _create_isolated_python(tmp_path_factory.mktemp("isolated-python") / "venv")


@pytest.fixture(scope="module")
def built_wheel_python(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, Path]:
    work = tmp_path_factory.mktemp("built-wheel-python")
    src = work / "source"
    src.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE", "setup.py", "MANIFEST.in"):
        if (ROOT / name).is_file():
            shutil.copyfile(ROOT / name, src / name)
    shutil.copytree(
        ROOT / "src/aiflow",
        src / "src/aiflow",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "_bundled_resources"),
        copy_function=shutil.copyfile,
    )
    for sub in ("schemas", "policy"):
        shutil.copytree(ROOT / ".ai" / sub, src / ".ai" / sub, copy_function=shutil.copyfile)
    (src / ".ai/templates").mkdir(parents=True)
    shutil.copyfile(ROOT / ".ai/templates/spec.md", src / ".ai/templates/spec.md")

    wheel_dir = work / "wheel"
    wheel_dir.mkdir()
    _run(
        [
            sys.executable,
            "-m",
            "build",
            "--no-isolation",
            "--wheel",
            "--outdir",
            str(wheel_dir),
            str(src),
        ],
        cwd=work,
    )
    wheels = list(wheel_dir.glob("*.whl"))
    assert len(wheels) == 1, wheels
    venv_dir = work / "venv"
    venv.create(venv_dir, with_pip=False, symlinks=False)
    sp = next(venv_dir.glob("**/site-packages"))
    with zipfile.ZipFile(wheels[0]) as zf:
        zf.extractall(sp)
    (sp / "00-external-deps.pth").write_text(
        "\n".join(site.getsitepackages()) + "\n", encoding="utf-8"
    )
    return str(venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")), venv_dir


def _snapshot_tree(root: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
        for p in sorted(root.rglob("*"))
    }


def _portable_verification_policy(policy_dir: Path) -> None:
    p = policy_dir / "verification-levels.yaml"
    doc = yaml.safe_load(p.read_text("utf-8"))
    for lv in doc["levels"]:
        for chk in lv["checks"]:
            cmd = chk["command"]
            if "--cov=aiflow" in cmd:
                cmd[cmd.index("--cov=aiflow")] = "--cov=sample_pkg"
            elif chk["id"] == "diff_coverage":
                chk["command"] = [
                    "{python}",
                    "-m",
                    "aiflow.coverage_check",
                    "--run-dir",
                    "{run_dir}",
                    "--base",
                    "{base_commit}",
                    "--source",
                    "src/sample_pkg",
                ]
    p.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _init_external_repo(
    repo: Path, *, with_ai: bool = True, branch: str | None = "feat/external-change"
) -> None:
    repo.mkdir(parents=True)
    _run(["git", "init", "-b", "main"], cwd=repo)
    if with_ai:
        ai = repo / ".ai"
        ai.mkdir()
        for sub in ("schemas", "policy", "templates"):
            shutil.copytree(ROOT / ".ai" / sub, ai / sub)
        _portable_verification_policy(ai / "policy")
        (ai / "repository-id").write_text(f"{REPOSITORY_ID}\n", encoding="utf-8")
    (repo / "src/sample_pkg").mkdir(parents=True)
    (repo / "src/sample_pkg/__init__.py").write_text(
        '"""External sample package."""\n\n\ndef classify_sign(value: int) -> str:\n'
        '    """Return sign label."""\n    return "non-negative" if value >= 0 else "negative"\n',
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests/test_sample.py").write_text(
        "from sample_pkg import classify_sign\n\n\ndef test_classify_sign() -> None:\n"
        '    assert classify_sign(1) == "non-negative" and classify_sign(-1) == "negative"\n',
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "sample-pkg"\nversion = "0.1.0"\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n\n'
        '[tool.coverage.run]\nbranch = true\nsource = ["sample_pkg"]\n\n'
        '[tool.mypy]\npython_version = "3.11"\nstrict = true\nfiles = ["src"]\n\n'
        '[tool.ruff]\ntarget-version = "py311"\nline-length = 100\n',
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(
        ".pytest_cache/\n.mypy_cache/\n.ruff_cache/\n__pycache__/\n*.pyc\n", encoding="utf-8"
    )
    _git_commit(repo, "initial external package", ".")
    if branch is not None:
        _run(["git", "switch", "-c", branch], cwd=repo)


def _write_spec(repo: Path, task_id: str) -> None:
    (repo / f".ai/tasks/{task_id}/spec.md").write_text(
        "# Task Specification\n\n## 目标\n\nVerify.\n\n## 范围\n\n`src/sample_pkg/__init__.py`, "
        "`tests/test_sample.py`.\n\n## 非目标\n\nNone.\n\n## 验收条件\n\nGate PASS.\n\n"
        "## 禁止动作\n\nDo not bypass.\n\n## 错误行为\n\nFail closed.\n\n## 回滚\n\nRevert.\n",
        encoding="utf-8",
    )


def _facts_payload(*, review: bool) -> dict[str, Any]:
    reqs = (
        "acceptance_required",
        "integration_required",
        "targeted_mutation_required",
        "independent_verifier_required",
    )
    return {
        "scope": {"clear": True},
        "impact": {"level": "medium" if review else "low"},
        "protections": {"verified_backup": True, "dry_run": True},
        "verification": {"automatic": True, "tools_missing": False},
        "impact_categories": [],
        "controlled_actions": [],
        "business_direction_count": 1,
        "change_characteristics": {
            "mechanical": not review,
            "behavior_changed": review,
            "code_modified": review,
            "interaction_scope": "cross_module" if review else "local",
            "regression_risk": review,
            "error_detectability": "low" if review else "high",
        },
        "verification_requirements": {k: False for k in reqs},
        "reversibility": "reversible",
        "external_side_effects": [],
        "permission_requirements": [],
    }


def _record_review(
    py: str, repo: Path, outside_dir: Path, task_id: str, *, stage: str, review_id: str
) -> None:
    ctx_path, rev_path = outside_dir / f"{stage}-context.json", outside_dir / f"{stage}-review.json"
    _cli(py, repo, "review", "context", task_id, "--stage", stage, "--output", str(ctx_path))
    rev_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "review_id": review_id,
                "review_stage": stage,
                "recorded_at": "2026-11-25T00:00:00Z",
                "context_sha256": json.loads(ctx_path.read_text("utf-8"))["context_sha256"],
                "outcome": "APPROVE",
                "summary": f"{stage} approved",
                "findings": [],
            }
        ),
        encoding="utf-8",
    )
    _cli(
        py,
        repo,
        "review",
        "record",
        task_id,
        "--input",
        str(rev_path),
        "--actor",
        "independent-reviewer",
    )


def _run_lifecycle_through_verify(py: str, repo: Path, outside_dir: Path, *, review: bool) -> str:
    m = re.search(
        r"\b(TASK-[0-9]{4,})\b",
        _cli(
            py,
            repo,
            "start",
            "--objective",
            "Verify external Python package",
            "--allow",
            "src/sample_pkg/**",
            "--allow",
            "tests/**",
        ).stdout,
    )
    assert m is not None
    task_id = m.group(1)
    _write_spec(repo, task_id)
    facts_file = outside_dir / "facts.json"
    facts_file.write_text(json.dumps(_facts_payload(review=review)), encoding="utf-8")
    _cli(
        py,
        repo,
        "facts",
        task_id,
        "--decision-unit",
        "DU-001",
        "--input",
        str(facts_file),
        "--actor",
        "planner",
    )
    _cli(py, repo, "classify", task_id, "--actor", "classifier")
    _cli(py, repo, "freeze", task_id, "--actor", "specifier")
    if review:
        _record_review(py, repo, outside_dir, task_id, stage="design", review_id="REV-0001")
        _cli(
            py,
            repo,
            "approve",
            task_id,
            "--type",
            "spec",
            "--actor",
            "reviewer",
            "--reason",
            "design approved",
        )
    _cli(py, repo, "begin", task_id, "--actor", "implementer")

    par = (
        '\n\ndef parity_label(value: int) -> str:\n    """Return parity."""\n'
        '    return "even" if value % 2 == 0 else "odd"\n'
    )
    (repo / "src/sample_pkg/__init__.py").write_text(
        (repo / "src/sample_pkg/__init__.py").read_text("utf-8") + par, encoding="utf-8"
    )
    tst = (
        '\n\ndef test_parity_label() -> None:\n    assert parity_label(2) == "even"\n'
        '    assert parity_label(3) == "odd"\n'
    )
    (repo / "tests/test_sample.py").write_text(
        (repo / "tests/test_sample.py")
        .read_text("utf-8")
        .replace("import classify_sign", "import classify_sign, parity_label")
        + tst,
        encoding="utf-8",
    )
    _git_commit(
        repo, "add parity_label helper", "src/sample_pkg/__init__.py", "tests/test_sample.py"
    )
    _cli(py, repo, "sync", task_id, "--actor", "implementer")
    _cli(py, repo, "verify", task_id, "--actor", "verifier")

    ev = json.loads((repo / f".ai/tasks/{task_id}/evidence.json").read_text("utf-8"))
    assert ev["conclusion"] == "passed" and ev["verification_level"] == ("V1" if review else "V0")
    assert all(c["status"] == "passed" for c in ev["checks"])
    assert not (repo / ".coverage").exists() and not (repo / "coverage.xml").exists()
    if review:
        rdir = repo / f".ai/tasks/{task_id}" / Path(ev["checks"][0]["stdout_log_ref"]).parent
        assert (rdir / "coverage.xml").is_file() and (rdir / "coverage-target.xml").is_file()
    return task_id


def _complete_final_review_and_gate(
    py: str, repo: Path, outside_dir: Path, task_id: str, *, review: bool
) -> None:
    if review:
        (repo / f".ai/tasks/{task_id}/review-package.md").write_text(
            "# Review Package\n\n## 审核目标\n\nAccept.\n\n## 背景\n\nExternal.\n\n"
            "## 代码地图\n\n- `src/sample_pkg/__init__.py`\n\n## 语义变更\n\nAdded helper.\n\n"
            "## 风险\n\nLow.\n\n## 证据\n\n- 已验证：V1 passed.\n- 未验证：None.\n\n"
            "## 审核问题\n\n- OK?\n\n## 推荐结论\n\nAPPROVE\n",
            encoding="utf-8",
        )
        _record_review(py, repo, outside_dir, task_id, stage="implementation", review_id="REV-0002")
        _cli(
            py,
            repo,
            "approve",
            task_id,
            "--type",
            "code",
            "--actor",
            "reviewer",
            "--reason",
            "implementation approved",
        )
    gate_payload = _cli_json(py, repo, "gate", task_id, "--format", "json")
    assert gate_payload["passed"] is True and gate_payload["reason_codes"] == []


def test_external_python_repo_v0_verify_and_gate_pass(tmp_path: Path, isolated_python: str) -> None:
    outside, repo = tmp_path / "outside", tmp_path / "external_repo"
    outside.mkdir()
    _init_external_repo(repo)
    assert not (repo / "src/aiflow").exists() and not (repo / "tools").exists()
    tid = _run_lifecycle_through_verify(isolated_python, repo, outside, review=False)
    _complete_final_review_and_gate(isolated_python, repo, outside, tid, review=False)


def _initialize_and_verify_external_repo(
    tmp_path: Path, py: str, outside_dir: Path, bundle_root: Path | None, policy_dir: Path
) -> tuple[Path, str]:
    repo = tmp_path / "external_repo"
    _init_external_repo(repo, with_ai=False, branch=None)
    assert (
        not (repo / ".ai").exists()
        and not (repo / "src/aiflow").exists()
        and not (repo / "tools").exists()
    )
    b_args = ["--bundle-root", str(bundle_root)] if bundle_root is not None else []
    candidate = _cli_json(
        py,
        outside_dir,
        "init",
        "preview",
        "--target",
        str(repo),
        "--profile",
        "native-python-v1",
        "--policy-candidate-root",
        str(policy_dir),
        *b_args,
    )
    assert candidate["kind"] == "aiflow-init-preview" and candidate["profile"] == "native-python-v1"

    preview_path, review_path = outside_dir / "preview.json", outside_dir / "policy-review.json"
    preview_path.write_text(json.dumps(candidate), encoding="utf-8")
    review_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "kind": "aiflow-policy-review",
                "preview_sha256": candidate["preview_sha256"],
                "repository_id": candidate["repository_id"],
                "profile": candidate["profile"],
                "policy_version": candidate["policy"]["policy_version"],
                "policies": [
                    {"path": e["path"], "sha256": e["sha256"]} for e in candidate["policy"]["files"]
                ],
                "reviewer": "independent-policy-reviewer",
                "outcome": "APPROVE",
            }
        ),
        encoding="utf-8",
    )
    apply = _cli_json(
        py,
        outside_dir,
        "init",
        "apply",
        "--target",
        str(repo),
        "--preview",
        str(preview_path),
        "--policy-review",
        str(review_path),
        "--policy-candidate-root",
        str(policy_dir),
        *b_args,
    )
    assert apply["phase"] == "installed" and apply["repository_id"] == candidate["repository_id"]
    assert (repo / ".ai/repository-id").read_text("utf-8").strip() != (
        ROOT / ".ai/repository-id"
    ).read_text("utf-8").strip()
    assert not (repo / ".ai/bootstrap-mode.yaml").exists()

    insp = _cli_json(py, outside_dir, "init", "inspect", "--target", str(repo))
    assert insp["status"] == "complete" and insp["repository_id"] == candidate["repository_id"]
    _git_commit(repo, "initialize aiflow", ".ai")
    _run(["git", "switch", "-c", "feat/external-change"], cwd=repo)

    tid = _run_lifecycle_through_verify(py, repo, outside_dir, review=True)
    before = _snapshot_tree(repo / ".ai")
    advise = _cli_json(py, repo, "advise", tid, "--format", "json")
    assert _snapshot_tree(repo / ".ai") == before
    assert advise["execution_allowed"] is False and advise["probability_status"] == "unestimated"
    assert any(
        i["category"] == "residual_human_decision" and i["condition"] == "code_approval"
        for i in advise["advice_items"]
    )
    _complete_final_review_and_gate(py, repo, outside_dir, tid, review=True)
    return repo, tid


def _render_python_policy(
    py: str, outside_dir: Path, policy_dir: Path, *, bundle_root: Path | None = None
) -> None:
    b_args = ["--bundle-root", str(bundle_root)] if bundle_root is not None else []
    rendered = _cli_json(
        py,
        outside_dir,
        "init",
        "render-python-policy",
        "--output-dir",
        str(policy_dir),
        "--cov-target",
        "sample_pkg",
        "--source",
        "src/sample_pkg",
        *b_args,
    )
    assert (
        rendered["kind"] == "aiflow-rendered-python-policy"
        and rendered["cov_target"] == "sample_pkg"
        and rendered["sources"] == ["src/sample_pkg"]
    )


def test_built_wheel_external_repo_ci_list_and_closeout(
    tmp_path: Path, built_wheel_python: tuple[str, Path]
) -> None:
    py, venv_dir = built_wheel_python
    outside = tmp_path / "outside"
    outside.mkdir()
    probe = (
        "import sys; from pathlib import Path; import aiflow; "
        "pkg = Path(aiflow.__file__).resolve(); "
        "assert pkg.is_relative_to(Path(sys.argv[1]).resolve()); "
        "assert (pkg.parent / '_bundled_resources/manifest.json').is_file()"
    )
    _run([py, "-c", probe, str(venv_dir)], cwd=outside)
    policy_dir = outside / "rendered-policy"
    _render_python_policy(py, outside, policy_dir)
    repo, tid = _initialize_and_verify_external_repo(tmp_path, py, outside, None, policy_dir)

    ci_tmp = (tmp_path / "ci-tmp").resolve()
    ci_run = ci_tmp / "run"
    ci_run.mkdir(parents=True)
    env = {**_clean_env(), "TMPDIR": str(ci_tmp), "TEMP": str(ci_tmp), "TMP": str(ci_tmp)}
    _cli(py, repo, "validate", tid, env=env)
    ci_ev_path = ci_run / "evidence.json"
    _cli(
        py,
        repo,
        "verify",
        tid,
        "--ci",
        "--ci-run-dir",
        str(ci_run),
        "--output",
        str(ci_ev_path),
        env=env,
    )
    ci_ev = json.loads(ci_ev_path.read_text("utf-8"))
    assert ci_ev["conclusion"] == "passed" and ci_ev["verification_level"] == "V1"
    assert any(
        c["check_id"] == "diff_coverage" and c["status"] == "passed" for c in ci_ev["checks"]
    )
    assert (
        _cli_json(
            py, repo, "gate", tid, "--evidence", str(ci_ev_path), "--format", "json", env=env
        )["passed"]
        is True
    )

    before = _snapshot_tree(repo / ".ai")
    listed = _cli_json(py, repo, "list", "--format", "json", env=env)
    assert _snapshot_tree(repo / ".ai") == before
    assert listed["repository_id"] == (repo / ".ai/repository-id").read_text("utf-8").strip()
    assert [e for e in listed["tasks"] if e["task_id"] == tid][0][
        "current_state"
    ] == "APPROVED_FOR_MERGE"

    _git_commit(repo, "record approved task ledger", ".ai", env=env)
    assert _run(["git", "status", "--porcelain"], cwd=repo, env=env).stdout.strip() == ""
    pr_head_sha = _run(["git", "rev-parse", "HEAD"], cwd=repo, env=env).stdout.strip()
    main_base_sha = _run(["git", "rev-parse", "main"], cwd=repo, env=env).stdout.strip()

    # Implementation-range passes on valid PR and works across two detached checkouts
    # (Job 2 ai-flow-verify with clean RUNNER_TEMP & Job 3 ai-flow-gate, RF-011/015/S-07).
    _run(
        [
            py,
            "-m",
            "aiflow.closeout_check",
            "--implementation-range",
            "--base",
            main_base_sha,
            "--head",
            pr_head_sha,
            "--task",
            tid,
        ],
        cwd=repo,
        env=env,
    )
    job2_checkout = tmp_path / "job2-detached"
    job3_checkout = tmp_path / "job3-detached"
    for clone_dir in (job2_checkout, job3_checkout):
        _run(
            ["git", "clone", "-c", "core.autocrlf=false", str(repo), str(clone_dir)],
            cwd=tmp_path,
            env=env,
        )
        _run(["git", "switch", "--detach", pr_head_sha], cwd=clone_dir, env=env)
    clean_runner_temp = (tmp_path / "clean-runner-temp").resolve()
    clean_runner_temp.mkdir()
    job3_runner_temp = (tmp_path / "job3-runner-temp").resolve()
    job3_runner_temp.mkdir()
    unrelated_temp = (tmp_path / "unrelated-temp").resolve()
    unrelated_temp.mkdir()

    parsed_ci = yaml.safe_load(EXTERNAL_PYTHON_CI_BODY)
    v_steps = parsed_ci["jobs"]["ai-flow-verify"]["steps"]
    g_steps = parsed_ci["jobs"]["ai-flow-gate"]["steps"]
    bash = (
        r"C:\Program Files\Git\bin\bash.exe"
        if os.name == "nt" and Path(r"C:\Program Files\Git\bin\bash.exe").is_file()
        else shutil.which("bash")
    )
    assert bash is not None, "bash is required for rendered external CI integration test"
    base_clean = _clean_env()
    # RF-011 / RF-015 / RF-034 / S-07: execute actual rendered Job 2 steps on detached clone.
    _run(
        [bash, "-c", v_steps[2]["run"]],
        cwd=job2_checkout,
        env={
            **base_clean,
            "HEAD_SHA": pr_head_sha,
            "PR_HEAD_REF": "feat/external-change",
            "TMPDIR": str(unrelated_temp),
            "TEMP": str(unrelated_temp),
            "TMP": str(unrelated_temp),
        },
    )
    _run(
        [bash, "-c", v_steps[4]["run"]],
        cwd=job2_checkout,
        env={
            **base_clean,
            "PATH": f"{Path(py).parent}{os.pathsep}{base_clean.get('PATH', '')}",
            "TASK_ID": tid,
            "RUNNER_TEMP": clean_runner_temp.as_posix(),
            "TMPDIR": clean_runner_temp.as_posix(),
            "TEMP": str(unrelated_temp),
            "TMP": str(unrelated_temp),
        },
    )
    job2_ev = clean_runner_temp / "aiflow" / "evidence.json"
    assert job2_ev.is_file()

    # Transfer artifact to rendered Job 3 destination; mutate Job 2 checkout to prove isolation.
    job3_art = job3_runner_temp / "aiflow-artifact"
    job3_art.mkdir()
    transferred_ev = job3_art / "evidence.json"
    shutil.copyfile(job2_ev, transferred_ev)
    (job2_checkout / ".ai/repository-id").write_text("tampered-in-job2\n", encoding="utf-8")
    (job2_checkout / "aiflow").mkdir()
    (job2_checkout / "aiflow/__init__.py").write_text(
        "raise RuntimeError('job2 decoy')\n", encoding="utf-8"
    )

    # Execute actual rendered Job 3 steps on independent detached clone.
    job3_env = {
        **base_clean,
        "HEAD_SHA": pr_head_sha,
        "PR_HEAD_REF": "feat/external-change",
        "AIFLOW_PYTHON": Path(py).as_posix(),
        "TASK_ID": tid,
        "RUNNER_TEMP": job3_runner_temp.as_posix(),
        "TMPDIR": str(unrelated_temp),
        "TEMP": str(unrelated_temp),
        "TMP": str(unrelated_temp),
    }
    _run([bash, "-c", g_steps[3]["run"]], cwd=job3_checkout, env=job3_env)
    gate_res = _run([bash, "-c", g_steps[6]["run"]], cwd=job3_checkout, env=job3_env)
    gate_json = json.loads(gate_res.stdout[gate_res.stdout.index("{") :])
    assert gate_json["passed"] is True

    _run(["git", "switch", "main"], cwd=repo, env=env)
    _run(
        ["git", *GIT_ID, "merge", "--no-ff", "feat/external-change", "-m", "merge external"],
        cwd=repo,
        env=env,
    )
    merge_sha = _run(["git", "rev-parse", "HEAD"], cwd=repo, env=env).stdout.strip()
    _run(["git", "switch", "-c", "closeout/external-change"], cwd=repo, env=env)
    _cli(
        py,
        repo,
        "close",
        tid,
        "--result",
        "merged",
        "--merge-commit",
        merge_sha,
        "--actor",
        "maintainer",
        env=env,
    )
    _git_commit(
        repo,
        "close task as merged",
        f".ai/tasks/{tid}/task.yaml",
        f".ai/tasks/{tid}/events.jsonl",
        env=env,
    )
    closeout_head = _run(["git", "rev-parse", "HEAD"], cwd=repo, env=env).stdout.strip()
    assert (
        _cli_json(py, repo, "status", tid, "--format", "json", env=env)["current_state"] == "MERGED"
    )
    _cli(py, repo, "validate", tid, env=env)
    _run(
        [
            py,
            "-m",
            "aiflow.closeout_check",
            "--base",
            merge_sha,
            "--head",
            closeout_head,
            "--task",
            tid,
            "--reject-other-paths",
        ],
        cwd=repo,
        env=env,
    )

    # Piggybacked source modification during closeout rejected by --reject-other-paths.
    pkg_init = repo / "src/sample_pkg/__init__.py"
    saved_pkg = pkg_init.read_text("utf-8")
    pkg_init.write_text(saved_pkg + "\n# piggybacked\n", encoding="utf-8")
    _git_commit(repo, "piggyback source edit on closeout", "src/sample_pkg/__init__.py", env=env)
    piggy_head = _run(["git", "rev-parse", "HEAD"], cwd=repo, env=env).stdout.strip()
    piggy = _run(
        [
            py,
            "-m",
            "aiflow.closeout_check",
            "--base",
            merge_sha,
            "--head",
            piggy_head,
            "--task",
            tid,
            "--reject-other-paths",
        ],
        cwd=repo,
        env=env,
        expected=1,
    )
    assert "src/sample_pkg/__init__.py" in piggy.stderr
    _run(["git", "switch", "--detach", closeout_head], cwd=repo, env=env)

    spec_p = repo / f".ai/tasks/{tid}/spec.md"
    spec_p.write_text(spec_p.read_text("utf-8") + "\nTampered.\n", encoding="utf-8")
    _git_commit(repo, "tamper spec during closeout", f".ai/tasks/{tid}/spec.md", env=env)
    bad_head = _run(["git", "rev-parse", "HEAD"], cwd=repo, env=env).stdout.strip()
    bad = _run(
        [py, "-m", "aiflow.closeout_check", "--base", merge_sha, "--head", bad_head, "--task", tid],
        cwd=repo,
        env=env,
        expected=1,
    )
    assert "closeout must update only task.yaml and events.jsonl" in bad.stderr


def _run_one_step_auto_verify(
    py: str,
    repo: Path,
    tmp_path: Path,
    fn_code: str,
    test_code: str,
    *,
    branch: str,
    objective: str,
    env: dict[str, str],
) -> str:
    _git_commit(repo, "adopt aiflow governance", ".ai", "AGENTS.md", ".github", env=env)
    _run(["git", "switch", "-c", branch], cwd=repo, env=env)
    tid = _cli(
        py,
        repo,
        "start",
        "--objective",
        objective,
        "--allow",
        "src/sample_pkg/__init__.py",
        "--allow",
        "tests/test_sample.py",
        env=env,
    ).stdout.splitlines()[0]
    ff = tmp_path / f"{tid}-facts.json"
    ff.write_text(json.dumps(_facts_payload(review=False)), encoding="utf-8")
    _cli(
        py,
        repo,
        "facts",
        tid,
        "--decision-unit",
        "DU-001",
        "--input",
        str(ff),
        "--actor",
        "implementer",
        env=env,
    )
    _write_spec(repo, tid)
    for cmd in ("classify", "freeze", "begin"):
        _cli(py, repo, cmd, tid, "--actor", "implementer", env=env)
    (repo / "src/sample_pkg/__init__.py").write_text(
        (repo / "src/sample_pkg/__init__.py").read_text("utf-8") + fn_code, encoding="utf-8"
    )
    (repo / "tests/test_sample.py").write_text(
        (repo / "tests/test_sample.py").read_text("utf-8") + test_code, encoding="utf-8"
    )
    _git_commit(
        repo,
        f"update {tid}",
        "src/sample_pkg/__init__.py",
        "tests/test_sample.py",
        ".ai/tasks",
        env=env,
    )
    _cli(py, repo, "sync", tid, "--actor", "implementer", env=env)
    _cli(py, repo, "verify", tid, "--actor", "implementer", env=env)
    assert (
        json.loads((repo / f".ai/tasks/{tid}/evidence.json").read_text("utf-8"))["conclusion"]
        == "passed"
    )
    assert _cli_json(py, repo, "gate", tid, "--format", "json", env=env)["passed"] is True
    return tid


def test_built_wheel_one_step_install_upgrade_and_staged_uninstall(
    tmp_path: Path, built_wheel_python: tuple[str, Path]
) -> None:
    py, _ = built_wheel_python
    env = _clean_env()
    repo = tmp_path / "external-upgrade-e2e"
    _init_external_repo(repo, with_ai=False, branch=None)
    (repo / "AGENTS.md").write_text("# Owner Repo Instructions\n", encoding="utf-8")
    _git_commit(repo, "add owner AGENTS.md", "AGENTS.md", env=env)
    inst = _cli_json(
        py, repo, "init", "install", "--target", ".", "--with-agents", "--with-ci", env=env
    )
    original_uuid = inst["repository_id"]
    assert inst["phase"] == "installed" and inst["python_layout"]["sources"] == ["src/sample_pkg"]
    assert (repo / ".github/workflows/ai-flow-python-gate.yml").is_file()
    installed_hr = yaml.safe_load((repo / ".ai/policy/hard-rules.yaml").read_text("utf-8"))
    gov_paths = next(
        r for r in installed_hr["rules"] if r["id"] == "HARD-REVIEW-GOVERNANCE-SURFACE"
    )["conditions"][0]["value"]
    assert "src/aiflow/**" not in gov_paths and ".ai/**" in gov_paths and ".github/**" in gov_paths
    codex_preview = _cli_json(py, repo, "codex", "render", "--dry-run", "--format", "json", env=env)
    ws_roots = tomllib.loads(codex_preview["files"]["config.toml"])["permissions"][
        "aiflow-workspace"
    ]["filesystem"][":workspace_roots"]
    assert "src/aiflow" not in ws_roots and ws_roots.get(".ai") == "read"

    tid = _run_one_step_auto_verify(
        py,
        repo,
        tmp_path,
        "\n\ndef double(value: int) -> int:\n    return value * 2\n",
        (
            "\n\ndef test_double() -> None:\n    from sample_pkg import double\n\n"
            "    assert double(3) == 6\n"
        ),
        branch="feat/upgrade-history",
        objective="Create preserved task history before init upgrade",
        env=env,
    )
    _git_commit(repo, "record verification ledger", ".ai/tasks", env=env)
    _run(["git", "switch", "main"], cwd=repo, env=env)
    _run(
        ["git", *GIT_ID, "merge", "--no-ff", "feat/upgrade-history", "-m", "merge upgrade"],
        cwd=repo,
        env=env,
    )
    merge_sha = _run(["git", "rev-parse", "HEAD"], cwd=repo, env=env).stdout.strip()
    _cli(
        py,
        repo,
        "close",
        tid,
        "--result",
        "merged",
        "--merge-commit",
        merge_sha,
        "--actor",
        "project-owner",
        env=env,
    )
    _git_commit(repo, "close TASK-0001", ".ai/tasks", env=env)
    pre_tasks = _snapshot_tree(repo / ".ai/tasks")

    def canon(v: object) -> bytes:
        return json.dumps(
            v, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False
        ).encode("utf-8")

    def h256(b: bytes) -> str:
        return hashlib.sha256(b).hexdigest()

    (repo / ".ai/templates/spec.md").write_text("# Old v0.3.3 Spec\n", encoding="utf-8")
    state = json.loads((repo / ".ai/init-state.json").read_text("utf-8"))
    review = json.loads((repo / ".ai/policy-review.json").read_text("utf-8"))
    state["bundle"]["cli_version"] = "0.3.3"
    hashes = {}
    for row in state["objects"]:
        rel = row["path"]
        if rel.startswith((".ai/policy/", ".ai/schemas/", ".ai/templates/")):
            raw = (repo / rel).read_bytes()
            row["size"], row["sha256"] = len(raw), h256(raw)
            hashes[rel.removeprefix(".ai/")] = row["sha256"]
    rev_b, state_b = canon(review), canon({**state, "policy_review_sha256": h256(canon(review))})
    comp_b = canon(
        {
            "schema_version": "1.0",
            "kind": "aiflow-init-complete",
            "repository_id": original_uuid,
            "preview_sha256": state["preview_sha256"],
            "state_sha256": h256(state_b),
            "policy_review_sha256": h256(rev_b),
            "resources_sha256": h256(canon(hashes)),
        }
    )
    (repo / ".ai/policy-review.json").write_bytes(rev_b)
    (repo / ".ai/init-state.json").write_bytes(state_b)
    (repo / ".ai/init-complete.json").write_bytes(comp_b)
    old_ag, old_ci = "## Old Governance Block\n", "name: ai-flow-python-gate\njobs: {}\n"
    (repo / "AGENTS.md").write_text(
        f"# Owner Repo Instructions\n\n<!-- BEGIN AIFLOW:MANAGED-RULES v1 "
        f"sha256={h256(old_ag.encode())} -->\n{old_ag}<!-- END AIFLOW:MANAGED-RULES -->\n",
        encoding="utf-8",
    )
    ci_hdr = "# Managed by aiflow init install (template: external-python-ci-v1, "
    (repo / ".github/workflows/ai-flow-python-gate.yml").write_text(
        f"{ci_hdr}sha256: {h256(old_ci.encode())})\n{old_ci}", encoding="utf-8"
    )

    assert (
        "INSTALLATION_VERSION_UNSUPPORTED"
        in _cli(py, repo, "status", tid, env=env, expected=1).stderr
    )
    before_dry = _snapshot_tree(repo)
    dry = _cli_json(py, repo, "init", "upgrade", "--target", ".", "--dry-run", env=env)
    assert (
        dry["status"] == "ready" and dry["dry_run"] is True and _snapshot_tree(repo) == before_dry
    )

    upg = _cli_json(py, repo, "init", "upgrade", "--target", ".", env=env)
    assert upg["status"] == "upgraded" and upg["repository_id"] == original_uuid
    assert _snapshot_tree(repo / ".ai/tasks") == pre_tasks
    assert (repo / "AGENTS.md").read_text("utf-8").startswith("# Owner Repo Instructions\n")
    assert _cli_json(py, repo, "init", "inspect", "--target", ".", env=env)["status"] == "complete"
    assert (
        _cli_json(py, repo, "status", tid, "--format", "json", env=env)["current_state"] == "MERGED"
    )
    assert (
        _cli_json(py, repo, "init", "upgrade", "--target", ".", env=env)["status"] == "up_to_date"
    )

    dry_un = _cli_json(py, repo, "init", "uninstall", "--target", ".", "--dry-run", env=env)
    assert (
        dry_un["status"] == "blocked" and dry_un["blocked_reasons"][0]["code"] == "history_present"
    )
    kept = _cli_json(py, repo, "init", "uninstall", "--target", ".", "--keep-history", env=env)
    assert (
        kept["status"] == "uninstalled_history_preserved"
        and (repo / f".ai/tasks/{tid}/task.yaml").is_file()
    )
    assert not (repo / ".ai/init-state.json").exists() and not (repo / ".github").exists()
    assert (
        "UNMANAGED_INSTALLATION"
        in _cli(
            py, repo, "init", "uninstall", "--target", ".", "--purge-history", env=env, expected=1
        ).stderr
    )

    repo_b = tmp_path / "external-one-step-purge"
    _init_external_repo(repo_b, with_ai=False, branch=None)
    pre_paths = set(_snapshot_tree(repo_b))
    _cli(py, repo_b, "init", "install", "--target", ".", "--with-agents", "--with-ci", env=env)
    _cli(
        py,
        repo_b,
        "start",
        "--objective",
        "Create history",
        "--allow",
        "src/sample_pkg/__init__.py",
        env=env,
    )
    purged = _cli_json(py, repo_b, "init", "uninstall", "--target", ".", "--purge-history", env=env)
    assert purged["status"] == "uninstalled" and purged["purged_history"] is True
    assert not (repo_b / ".ai").exists() and set(_snapshot_tree(repo_b)) == pre_paths
