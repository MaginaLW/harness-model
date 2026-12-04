"""Shared real-service support for the four Chapter 7 golden scenarios."""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml

from aiflow import verification_service
from aiflow.cli import main
from aiflow.storage import (
    atomic_write_json,
    atomic_write_yaml,
    read_task_json,
    read_task_yaml,
    resolve_task_path,
)
from aiflow.task_service import load_task_record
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
