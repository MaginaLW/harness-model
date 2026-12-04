"""Shared real-service support for the four Chapter 7 golden scenarios."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml

from aiflow import verification_service
from aiflow.cli import main
from aiflow.decision_units import classification_input_digest, parse_decision_units
from aiflow.policy import load_policy_bundle
from aiflow.review_service import build_review_context, record_review
from aiflow.storage import (
    atomic_write_json,
    atomic_write_yaml,
    read_task_json,
    read_task_yaml,
    resolve_task_path,
)
from aiflow.task_service import freeze_task, load_task_record, transition_task_record
from aiflow.verification import (
    V0_CHECK_IDS,
    V1_CHECK_IDS,
    VerificationCheck,
    VerificationContext,
    VerificationExecution,
    VerificationPlan,
)
from tests._support import run_git as git
from tests.e2e.scenario_runner import prepare_scenario_repository

ROOT = Path(__file__).resolve().parents[2]
TASK_ID = "TASK-0001"


def scenario_input(scenario_id: str) -> dict[str, Any]:
    val = deepcopy(
        yaml.safe_load(
            (ROOT / "examples/scenarios" / scenario_id / "input.yaml").read_text(encoding="utf-8")
        )
    )
    assert isinstance(val, dict)
    val["task_id"] = TASK_ID
    return val


def scenario_expected(scenario_id: str) -> dict[str, Any]:
    val = json.loads(
        (ROOT / "examples/scenarios" / scenario_id / "expected.json").read_text(encoding="utf-8")
    )
    assert isinstance(val, dict)
    return val


def complete_spec(unit: dict[str, Any]) -> str:
    scope = "\n".join(f"- `{p}`" for p in unit["impact_scope"])
    return (
        f"# Task Specification\n\n## 目标\n\n{unit['goal']}\n\n## 范围\n\n{scope}\n\n"
        "## 非目标\n\n不执行网络、推送、合并、部署或真实外部动作。\n\n"
        "## 验收条件\n\n分类、验证证据和 Gate 结论均绑定当前任务版本。\n\n"
        "## 禁止动作\n\n不得修改声明范围以外的业务文件。\n\n"
        "## 错误行为\n\n缺少回答、批准、备份或验证证据时必须拒绝推进。\n\n"
        "## 回滚\n\n仅通过新的本地提交恢复已声明的可逆变更。\n"
    )


def prepare_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario_id: str
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    repo = prepare_scenario_repository(ROOT, tmp_path / "repo", scenario_id).root
    monkeypatch.chdir(repo)
    unit, expected = scenario_input(scenario_id), scenario_expected(scenario_id)
    argv = ["start", "--objective", str(unit["goal"])] + [
        a for s in unit["impact_scope"] for a in ("--allow", str(s))
    ]
    assert main(argv) == 0
    task = read_task_yaml(repo, TASK_ID, "task.yaml", contract_name="task")
    assert isinstance(task, dict)
    task["decision_units"] = [unit]
    atomic_write_yaml(resolve_task_path(repo, TASK_ID, "task.yaml"), task)
    resolve_task_path(repo, TASK_ID, "spec.md").write_text(complete_spec(unit), encoding="utf-8")
    return repo, unit, expected


def install_compact_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    def build(_bundle: object, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        cids = V0_CHECK_IDS if level == "V0" else V1_CHECK_IDS
        run_dir = (ctx.repository_root / ".ai/tasks" / ctx.task_id / "logs" / ctx.run_id).resolve()
        argv = (sys.executable, "-c", "print('golden-checks-passed')")
        checks = tuple(
            VerificationCheck(
                cid, level, argv, {}, ctx.repository_root.resolve(), 10, True, "exit_zero"
            )
            for cid in cids
        )
        exe = VerificationExecution("EXEC-GOLDEN", argv, {}, checks[0].cwd, 10, tuple(cids))
        return VerificationPlan(level, run_dir, checks, (exe,), (), (), ctx.subject_commit)

    monkeypatch.setattr(verification_service, "parse_verification_plan", build)


def commit_implementation(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        git(repo, "add", rel)
    git(
        repo,
        "-c",
        "user.name=Golden Scenario",
        "-c",
        "user.email=golden@example.invalid",
        "commit",
        "-m",
        message,
    )
    return git(repo, "rev-parse", "HEAD")


def classification(repo: Path) -> dict[str, Any]:
    return read_task_json(repo, TASK_ID, "classification.json", contract_name="classification")


def evidence(repo: Path) -> dict[str, Any]:
    return read_task_json(repo, TASK_ID, "evidence.json", contract_name="evidence")


def approvals(repo: Path) -> list[dict[str, Any]]:
    val = read_task_json(repo, TASK_ID, "approvals.json")
    assert isinstance(val, list)
    return val


def state(repo: Path) -> str:
    return str(load_task_record(repo, TASK_ID).task["current_state"])


def review_package() -> str:
    return (
        "# Review Package\n\n## 审核目标\n\n确认实现满足已冻结规格并可进入 Gate。\n\n"
        "## 背景\n\n本变更来自 Chapter 7 的隔离黄金场景。\n\n"
        "## 代码地图\n\n- `.github/workflows/ai-quality-gate.yml`：受审工作流。\n\n"
        "## 语义变更\n\n调整质量门的受控行为。\n\n"
        "## 风险\n\n错误配置会影响持续集成，已用版本绑定验证缓解。\n\n"
        "## 证据\n\n- 已验证：V1 必需类别全部通过。\n- 未验证：未执行任何真实外部动作。\n\n"
        "## 审核问题\n\n- 实现是否符合冻结规格和当前 Policy？\n\n## 推荐结论\n\nAPPROVE\n"
    )


def write_options(repo: Path, expected: dict[str, Any]) -> Path:
    p = resolve_task_path(repo, TASK_ID, "ask-options.json")
    atomic_write_json(
        p,
        {
            "schema_version": "1.0",
            "task_id": TASK_ID,
            "decision_unit_id": "DU-102",
            "generated_at": "2026-08-21T00:00:00Z",
            "options": expected["options"],
        },
    )
    return p


def snap_files(root: Path) -> dict[Path, bytes]:
    return {p.relative_to(root): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def snap_tree(root: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
        for p in sorted(root.rglob("*"))
    }


def cli_run(*args: str) -> int:
    argv = args[0].split() if len(args) == 1 and " " in args[0] else list(args)
    return main(argv)


def cli_ok(*args: str) -> None:
    assert cli_run(*args) == 0


def cli_fail(*args: str, code: int = 1) -> None:
    assert cli_run(*args) == code


def base_unit(task_id: str = TASK_ID, **changes: Any) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "task_id": task_id,
        "decision_unit_id": "DU-001",
        "goal": "bounded change",
        "inputs": [],
        "planned_actions": ["edit"],
        "impact_scope": ["src/module.py"],
        "reversibility": "reversible",
        "verification_methods": ["pytest"],
        "external_side_effects": [],
        "permission_requirements": [],
        "impact_categories": [],
        "controlled_actions": [],
        "scope": {"clear": True},
        "impact": {"level": "low"},
        "protections": {"verified_backup": True, "dry_run": True},
        "verification": {"automatic": True, "tools_missing": False},
        "change_characteristics": {
            "mechanical": True,
            "behavior_changed": False,
            "code_modified": False,
            "interaction_scope": "local",
            "regression_risk": False,
            "error_detectability": "high",
        },
        **changes,
    }


def commit_git(repo: Path, message: str, *paths: str) -> str:
    git(repo, "add", *(paths or (".",)))
    git(
        repo,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        message,
    )
    return git(repo, "rev-parse", "HEAD")


DEFAULT_REPO_ID = "123e4567-e89b-42d3-a456-426614174000"
_BASE_TEMPLATE: list[tempfile.TemporaryDirectory[str]] = []


def populate_test_repo(path: Path, *, repo_id: str = DEFAULT_REPO_ID) -> Path:
    git(path, "init", "-b", "main")
    ai = path / ".ai"
    ai.mkdir()
    for folder in ("schemas", "policy", "templates"):
        shutil.copytree(ROOT / ".ai" / folder, ai / folder)
    (ai / "repository-id").write_text(f"{repo_id}\n", encoding="utf-8")
    (path / "tracked.txt").write_text("initial\n", encoding="utf-8")
    commit_git(path, "initial")
    return path


def create_test_repo(path: Path) -> Path:
    if not _BASE_TEMPLATE:
        tmp = tempfile.TemporaryDirectory(prefix="aiflow-base-tpl-", ignore_cleanup_errors=True)
        populate_test_repo(Path(tmp.name))
        _BASE_TEMPLATE.append(tmp)
    copied = Path(shutil.copytree(_BASE_TEMPLATE[0].name, path, copy_function=shutil.copyfile))
    subprocess.run(
        ["git", "update-index", "--refresh", "-q"],
        cwd=copied,
        capture_output=True,
        check=False,
        timeout=10,
    )
    return copied


def start_task_cli(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    objective: str = "bounded",
    allow: Sequence[str] = ("src/**",),
) -> None:
    monkeypatch.chdir(repo)
    argv = ["start", "--objective", objective, *(a for s in allow for a in ("--allow", s))]
    assert main(argv) == 0


def make_classification_doc(
    route: str,
    policy_sha: str = "b" * 64,
    *,
    task_id: str = TASK_ID,
    unit_id: str = "DU-001",
    ver_level: str = "V1",
    base_commit: str = "1" * 40,
    subject_commit: str = "1" * 40,
    input_sha: str = "a" * 64,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "task_id": task_id,
        "classification_input_sha256": input_sha,
        "policy_version": "1.0.0",
        "policy_sha256": policy_sha,
        "base_commit": base_commit,
        "subject_commit": subject_commit,
        "classified_at": "2026-08-20T14:00:00Z",
        "effective_route": route,
        "effective_verification_level": ver_level,
        "change_reason": "unchanged",
        "classifications": [
            {
                "decision_unit_id": unit_id,
                "route": route,
                "verification_level": ver_level,
                "rule_id": "TEST-RULE",
                "explanation": "test classification",
                "matched_rules": [
                    {
                        "rule_id": "TEST-RULE",
                        "priority": 1,
                        "route": route,
                        "explanation": "test classification",
                        "predicate_explanations": [],
                    }
                ],
                "explanations": ["test classification"],
                "verification_rule_ids": ["TEST-VERIFICATION"],
                "verification_explanations": ["test verification"],
                "verification_blocking_reasons": [],
                "policy_version": "1.0.0",
                "policy_sha256": policy_sha,
                "classified_at": "2026-08-20T14:00:00Z",
            }
        ],
    }


def make_ready_task(
    repo: Path, *, route: str = "AUTO", freeze_spec: bool = True, valid_approval: bool = False
) -> None:
    td = repo / ".ai/tasks/TASK-0001"
    transition_task_record(
        repo,
        TASK_ID,
        target_state="CLASSIFIED",
        event_type="classification_recorded",
        actor="tester",
        payload={},
        satisfied_preconditions={"classification_available"},
    )
    if freeze_spec:
        freeze_task(repo, TASK_ID, actor="tester")
    pol_sha, t = load_policy_bundle(repo).sha256, load_task_record(repo, TASK_ID).task
    cls = make_classification_doc(
        route,
        pol_sha,
        base_commit=str(t["base_commit"]),
        subject_commit=str(t["subject_commit"]),
        input_sha=classification_input_digest(t, parse_decision_units(t)),
    )
    atomic_write_json(td / "classification.json", cls)
    spec_sha = hashlib.sha256((td / "spec.md").read_bytes()).hexdigest()
    apps = (
        [
            {
                "schema_version": "1.0",
                "task_id": TASK_ID,
                "decision_unit_id": "DU-001",
                "approval_type": "spec",
                "actor": "reviewer",
                "reason": "spec is complete",
                "spec_sha256": spec_sha,
                "base_commit": t["base_commit"],
                "subject_commit": t["subject_commit"],
                "policy_sha256": pol_sha,
                "approved_at": "2026-08-20T14:05:00Z",
            }
        ]
        if valid_approval
        else []
    )
    atomic_write_json(td / "approvals.json", apps)
    transition_task_record(
        repo,
        TASK_ID,
        target_state="READY_TO_IMPLEMENT",
        event_type="implementation_ready",
        actor="tester",
        payload={},
        satisfied_preconditions={"classification_route_selected"},
    )


def record_review_doc(
    repo: Path,
    *,
    stage: str,
    review_id: str = "REV-0001",
    outcome: str = "APPROVE",
    actor: str = "reviewer",
    findings: list[dict[str, Any]] | None = None,
    tid: str = TASK_ID,
) -> dict[str, Any]:
    ctx = build_review_context(repo, tid, stage)
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "review_id": review_id,
        "review_stage": stage,
        "recorded_at": "2026-08-22T01:00:00Z",
        "context_sha256": ctx["context_sha256"],
        "outcome": outcome,
        "summary": f"{stage} review",
        "findings": findings or [],
    }
    return dict(record_review(repo, tid, input_path=payload, actor=actor).record)
