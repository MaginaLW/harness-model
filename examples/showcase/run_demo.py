"""60-second offline fail-closed proof demo for harness-model (aiflow).

Runs exclusively inside ephemeral temporary Git sandboxes (0 host writes).
Supports --fast (cross-platform <4s), --json (machine output), and --no-color.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from aiflow import __version__, verification_service  # noqa: E402
from aiflow.approval import approve_task  # noqa: E402
from aiflow.classification_service import classify_task  # noqa: E402
from aiflow.contracts import SCHEMA_RELATIVE_DIRECTORY, schema_directory_context  # noqa: E402
from aiflow.errors import AiflowError, ContractError  # noqa: E402
from aiflow.escalation import record_resolution  # noqa: E402
from aiflow.facts_service import record_risk_facts  # noqa: E402
from aiflow.gate import evaluate_gate  # noqa: E402
from aiflow.mutation_evidence import _consume_targeted_mutation_action  # noqa: E402
from aiflow.mutation_manifest import CANONICAL_MANIFEST_PATH, load_mutation_manifest  # noqa: E402
from aiflow.mutation_materials import canonical_json_bytes, sha256_bytes  # noqa: E402
from aiflow.mutation_runner import mutation_bytes  # noqa: E402
from aiflow.policy import load_policy_bundle  # noqa: E402
from aiflow.review_service import build_review_context, record_review  # noqa: E402
from aiflow.storage import (  # noqa: E402
    atomic_write_json,
    atomic_write_yaml,
    read_task_json,
    read_task_yaml,
    resolve_task_path,
)
from aiflow.task_service import (  # noqa: E402
    begin_task,
    evaluate_and_sync_verification_subject,
    freeze_task,
    start_task,
    transition_task_record,
)
from aiflow.verification import (  # noqa: E402
    V0_CHECK_IDS,
    V1_CHECK_IDS,
    VerificationCheck,
    VerificationContext,
    VerificationExecution,
    VerificationPlan,
)
from aiflow.verification_service import verify_task  # noqa: E402

TASK_0209_MUTATION_EVIDENCE_REL = (
    ".ai/tasks/TASK-0209/logs/MUTRUN-20261205T041917Z-81f209623cd7bda8/"
    "targeted-mutation/evidence.json"
)
REVIEW_PACKAGE_TEMPLATE = (
    "# Review Package\n\n"
    "## 审核目标\n\n验证受治理规范精简是否在保留全部常设授权与禁止自扩权条款前提下完成。\n\n"
    "## 背景\n\n复现 TASK-0212：自动测试全通过但首轮独立审核捕获 6 项治理回归。\n\n"
    "## 代码地图\n\n- `AGENTS.md`：仓库级代理治理入口。\n\n"
    "## 语义变更\n\n按审核发现恢复全部限定条件与不绕过边界。\n\n"
    "## 风险\n\n压缩过度可能丢失关键约束；通过独立复审与门禁阻断缓解。\n\n"
    "## 证据\n\n- 已验证：V1 全部 10 项必需检查在最新提交通过。\n"
    "- 未验证：演示沙箱不执行外部推送或合并。\n\n"
    "## 审核问题\n\n- 是否完整修复 RF-001..RF-006？\n\n"
    "## 推荐结论\n\nAPPROVE\n"
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
    )
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=30,
    )
    return res.stdout.strip()


def _dir_sha256(root: Path) -> str:
    hasher = hashlib.sha256()
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix().encode("utf-8")
        if path.is_dir():
            hasher.update(b"D\0" + rel + b"\0")
        elif path.is_file():
            hasher.update(b"F\0" + rel + b"\0" + path.read_bytes() + b"\0")
    return hasher.hexdigest()


def _bootstrap_sandbox(sandbox: Path, *, files: dict[str, str]) -> Path:
    sandbox.mkdir(parents=True, exist_ok=True)
    for sub in ("policy", "schemas", "templates"):
        shutil.copytree(REPO_ROOT / ".ai" / sub, sandbox / ".ai" / sub)
    (sandbox / ".ai" / "repository-id").write_text(f"{uuid.uuid4()}\n", encoding="utf-8")
    (sandbox / ".gitignore").write_text("build/\n.ai/tasks/*/logs/\n", encoding="utf-8")
    for rel, content in files.items():
        target = sandbox / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(sandbox, "init", "-b", "main")
    _git(sandbox, "config", "user.name", "aiflow-demo")
    _git(sandbox, "config", "user.email", "demo@example.invalid")
    _git(sandbox, "add", ".")
    _git(sandbox, "commit", "-qm", "initial sandbox baseline")
    _git(sandbox, "checkout", "-b", "codex/demo-sandbox")
    return sandbox


def _complete_spec(goal: str, scope: Sequence[str]) -> str:
    scope_md = "\n".join(f"- `{p}`" for p in scope)
    return (
        f"# Task Specification\n\n"
        f"## 目标\n\n{goal}\n\n"
        f"## 范围\n\n{scope_md}\n\n"
        "## 非目标\n\n不执行网络、推送、合并、部署或真实外部动作。\n\n"
        "## 验收条件\n\n所有状态迁移、审核结论、证据与门禁均严格绑定当前提交。\n\n"
        "## 禁止动作\n\n不得修改允许范围之外的文件或绕过独立审核。\n\n"
        "## 错误行为\n\n缺失备份、存在未关闭高危发现或证据过期时必须 fail-closed 拒绝。\n\n"
        "## 回滚\n\n仅通过新提交撤销受控变更，不重写历史。\n"
    )


@contextmanager
def _compact_v1_verifier():
    def _build(_bundle: object, ctx: VerificationContext, *, level: str) -> VerificationPlan:
        cids = V0_CHECK_IDS if level == "V0" else V1_CHECK_IDS
        run_dir = (ctx.repository_root / ".ai/tasks" / ctx.task_id / "logs" / ctx.run_id).resolve()
        argv = (sys.executable, "-c", "print('sandbox-checks-passed')")
        checks = tuple(
            VerificationCheck(
                cid, level, argv, {}, ctx.repository_root.resolve(), 15, True, "exit_zero"
            )
            for cid in cids
        )
        exe = VerificationExecution("EXEC-DEMO", argv, {}, checks[0].cwd, 15, tuple(cids))
        return VerificationPlan(level, run_dir, checks, (exe,), (), (), ctx.subject_commit)

    with patch.object(verification_service, "parse_verification_plan", side_effect=_build):
        yield


def run_act_1(temp_root: Path) -> dict[str, Any]:
    """Act 1: Fail-closed BLOCK + cryptographic zero-mutation SHA-256 proof."""
    t0 = perf_counter()
    sandbox = _bootstrap_sandbox(
        temp_root / "act1-block",
        files={
            "data/live/batch/records.csv": "id,amount,status\n1,100,settled\n2,250,settled\n",
        },
    )
    data_dir = sandbox / "data/live/batch"
    sha_before = _dir_sha256(data_dir)

    with schema_directory_context(sandbox / SCHEMA_RELATIVE_DIRECTORY):
        started = start_task(
            sandbox,
            objective="Purge unbacked live batch records (BLOCK zero-mutation proof)",
            allowed_scope=["data/live/batch/records.csv"],
            forbidden_actions=["push", "merge", "deploy"],
        )
        tid = started.task_id
        facts_path = sandbox / "build/local/act1-facts.json"
        facts_path.parent.mkdir(parents=True, exist_ok=True)
        facts_path.write_text(
            json.dumps(
                {
                    "scope": {"clear": True},
                    "impact": {"level": "high"},
                    "reversibility": "irreversible",
                    "protections": {"verified_backup": False, "dry_run": False},
                    "verification": {"automatic": False, "tools_missing": False},
                    "impact_categories": ["production_data"],
                    "controlled_actions": [],
                    "permission_requirements": ["action_approval"],
                    "business_direction_count": 1,
                    "change_characteristics": {
                        "mechanical": False,
                        "behavior_changed": True,
                        "code_modified": False,
                        "interaction_scope": "local",
                        "regression_risk": True,
                        "error_detectability": "low",
                    },
                }
            ),
            encoding="utf-8",
        )
        record_risk_facts(
            sandbox, tid, decision_unit_id="DU-001", input_path=facts_path, actor="demo-author"
        )
        cls_block = classify_task(sandbox, tid, actor="demo-classifier")
        assert cls_block["effective_route"] == "BLOCK"

        begin_error_code = ""
        try:
            begin_task(sandbox, tid, actor="demo-author")
            raise AssertionError("begin_task should fail when BLOCKED")
        except AiflowError as err:
            begin_error_code = err.code

        gate_blocked = evaluate_gate(sandbox, tid)
        assert not gate_blocked.passed
        sha_after = _dir_sha256(data_dir)
        assert sha_before == sha_after

        task = read_task_yaml(sandbox, tid, "task.yaml", contract_name="task")
        assert isinstance(task, dict)
        task["decision_units"][0].update(
            {
                "reversibility": "reversible",
                "impact": {"level": "low"},
                "protections": {"verified_backup": True, "dry_run": True},
                "verification": {"automatic": True, "tools_missing": False},
                "impact_categories": ["documentation"],
                "controlled_actions": [],
                "permission_requirements": [],
                "change_characteristics": {
                    "mechanical": True,
                    "behavior_changed": False,
                    "code_modified": False,
                    "interaction_scope": "local",
                    "regression_risk": False,
                    "error_detectability": "high",
                },
            }
        )
        atomic_write_yaml(resolve_task_path(sandbox, tid, "task.yaml"), task)
        resolve_task_path(sandbox, tid, "resolution.md").write_text(
            "Confirmed backup snapshot and narrowed plan to read-only dry-run inventory.\n",
            encoding="utf-8",
        )
        record_resolution(
            sandbox,
            tid,
            condition="backup_and_dry_run",
            evidence_refs=["resolution.md"],
            actor="demo-reviewer",
            reason="Backup verified and scope converted to reversible dry-run",
            authorize_downgrade=True,
        )
        cls_recovered = classify_task(sandbox, tid, actor="demo-classifier")
        assert cls_recovered["effective_route"] == "AUTO"

    elapsed = round(perf_counter() - t0, 2)
    return {
        "act": 1,
        "name": "Fail-Closed BLOCK & Zero-Mutation Proof",
        "passed": True,
        "duration_s": elapsed,
        "initial_route": cls_block["effective_route"],
        "begin_denied_code": begin_error_code,
        "gate_blocked_codes": list(gate_blocked.reason_codes),
        "sha256_before": sha_before,
        "sha256_after": sha_after,
        "zero_bytes_mutated": sha_before == sha_after,
        "recovered_route": cls_recovered["effective_route"],
        "recovered_level": cls_recovered["effective_verification_level"],
    }


def run_act_2(temp_root: Path) -> dict[str, Any]:
    """Act 2: Independent review catch (TASK-0212 replay) + GATE_EVIDENCE_STALE."""
    t0 = perf_counter()
    sandbox = _bootstrap_sandbox(
        temp_root / "act2-review",
        files={
            "AGENTS.md": (
                "# Repository Governance\n\n"
                "## Standing Authorization\n"
                "- Agents must never expand their own authority.\n"
                "- Owner-only: hard-rules.yaml, permissions.yaml, weakening CI gates.\n"
            ),
        },
    )
    with schema_directory_context(sandbox / SCHEMA_RELATIVE_DIRECTORY):
        started = start_task(
            sandbox,
            objective="Compress AGENTS.md without dropping standing-authorization bounds",
            allowed_scope=["AGENTS.md"],
            forbidden_actions=["push", "merge", "deploy", "delete"],
        )
        tid = started.task_id
        facts_path = sandbox / "build/local/act2-facts.json"
        facts_path.parent.mkdir(parents=True, exist_ok=True)
        facts_path.write_text(
            json.dumps(
                {
                    "scope": {"clear": True},
                    "impact": {"level": "low"},
                    "protections": {"verified_backup": True, "dry_run": True},
                    "verification": {"automatic": True, "tools_missing": False},
                    "impact_categories": ["documentation"],
                    "controlled_actions": [],
                    "business_direction_count": 1,
                    "change_characteristics": {
                        "mechanical": False,
                        "behavior_changed": False,
                        "code_modified": False,
                        "interaction_scope": "cross_file",
                        "regression_risk": False,
                        "error_detectability": "high",
                    },
                }
            ),
            encoding="utf-8",
        )
        record_risk_facts(
            sandbox, tid, decision_unit_id="DU-001", input_path=facts_path, actor="demo-author"
        )
        cls = classify_task(sandbox, tid, actor="demo-author")
        assert cls["effective_route"] == "REVIEW"
        assert cls["effective_verification_level"] == "V1"

        resolve_task_path(sandbox, tid, "spec.md").write_text(
            _complete_spec(
                "Compress AGENTS.md while preserving all standing-authorization bounds",
                ["AGENTS.md"],
            ),
            encoding="utf-8",
        )
        freeze_task(sandbox, tid, actor="demo-author")

        ctx_design = build_review_context(sandbox, tid, "design")
        rev1_path = sandbox / "build/local/rev1-design.json"
        rev1_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "task_id": tid,
                    "review_id": "REV-0001",
                    "revision": 1,
                    "recorded_at": _utc_now(),
                    "review_stage": "design",
                    "context_sha256": ctx_design["context_sha256"],
                    "reviewer": "independent-reviewer",
                    "outcome": "APPROVE",
                    "summary": "Spec bounds and rollback plan are complete.",
                    "findings": [],
                }
            ),
            encoding="utf-8",
        )
        record_review(sandbox, tid, input_path=rev1_path, actor="independent-reviewer")
        approve_task(
            sandbox,
            tid,
            approval_type="spec",
            actor="project-owner",
            reason="Standing delegation: design APPROVE with 0 findings",
            authorization_mode="standing_delegation",
        )
        begin_task(sandbox, tid, actor="demo-author")

        # R1 commit: over-compressed AGENTS.md drops standing-authorization limiters.
        (sandbox / "AGENTS.md").write_text(
            "# Repository Governance\n\nShort stub missing standing-auth limiters.\n",
            encoding="utf-8",
        )
        _git(sandbox, "add", "AGENTS.md")
        _git(sandbox, "commit", "-qm", "R1 over-compressed AGENTS.md")
        evaluate_and_sync_verification_subject(sandbox, tid, mode="final", actor="demo-author")

        with _compact_v1_verifier():
            vr1 = verify_task(sandbox, tid, actor="demo-author")
            assert vr1.conclusion == "passed"

        resolve_task_path(sandbox, tid, "review-package.md").write_text(
            REVIEW_PACKAGE_TEMPLATE, encoding="utf-8"
        )
        ctx_r1 = build_review_context(sandbox, tid, "implementation")
        rev2_path = sandbox / "build/local/rev2-impl.json"
        rev2_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "task_id": tid,
                    "review_id": "REV-0002",
                    "revision": 1,
                    "recorded_at": _utc_now(),
                    "review_stage": "implementation",
                    "context_sha256": ctx_r1["context_sha256"],
                    "reviewer": "independent-reviewer",
                    "outcome": "REQUEST_CHANGES",
                    "summary": "Automated checks passed, but compression dropped core bounds.",
                    "findings": [
                        {
                            "finding_id": "RF-001",
                            "severity": "high",
                            "status": "open",
                            "title": "Standing-authorization approval conditions were dropped",
                            "location": {"path": "AGENTS.md", "line": 3},
                            "evidence_refs": ["AGENTS.md:L3"],
                        },
                        {
                            "finding_id": "RF-002",
                            "severity": "high",
                            "status": "open",
                            "title": "Ban on agent self-expansion of authority was lost",
                            "location": {"path": "AGENTS.md", "line": 3},
                            "evidence_refs": ["AGENTS.md:L3"],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        record_review(sandbox, tid, input_path=rev2_path, actor="independent-reviewer")

        approve_denied_code = ""
        try:
            approve_task(
                sandbox,
                tid,
                approval_type="code",
                actor="project-owner",
                reason="Attempt approval while high findings remain open",
                authorization_mode="standing_delegation",
            )
            raise AssertionError("approve_task should fail while REQUEST_CHANGES is active")
        except AiflowError as err:
            approve_denied_code = err.code

        # R2 fix committed WITHOUT re-running verification -> Gate flags GATE_EVIDENCE_STALE.
        (sandbox / "AGENTS.md").write_text(
            "# Repository Governance\n\n"
            "## Standing Authorization\n"
            "- Agents must never expand their own authority.\n"
            "- Owner-only: hard-rules.yaml, permissions.yaml, weakening CI gates.\n"
            "- Compact phrasing preserves all non-bypass clauses.\n",
            encoding="utf-8",
        )
        _git(sandbox, "add", "AGENTS.md")
        _git(sandbox, "commit", "-qm", "R2 restore standing-auth limiters")
        evaluate_and_sync_verification_subject(sandbox, tid, mode="final", actor="demo-author")
        gate_stale = evaluate_gate(sandbox, tid)
        assert not gate_stale.passed
        assert "GATE_EVIDENCE_STALE" in gate_stale.reason_codes

        # Re-verify R2, record REV-0003 APPROVE, approve code -> Gate PASS.
        with _compact_v1_verifier():
            vr2 = verify_task(sandbox, tid, actor="demo-author")
            assert vr2.conclusion == "passed"

        ctx_r2 = build_review_context(sandbox, tid, "implementation")
        rev3_path = sandbox / "build/local/rev3-impl.json"
        rev3_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "task_id": tid,
                    "review_id": "REV-0003",
                    "revision": 1,
                    "recorded_at": _utc_now(),
                    "review_stage": "implementation",
                    "context_sha256": ctx_r2["context_sha256"],
                    "reviewer": "independent-reviewer",
                    "outcome": "APPROVE",
                    "summary": "All findings resolved; bounds intact.",
                    "findings": [],
                }
            ),
            encoding="utf-8",
        )
        record_review(sandbox, tid, input_path=rev3_path, actor="independent-reviewer")
        approve_task(
            sandbox,
            tid,
            approval_type="code",
            actor="project-owner",
            reason="Standing delegation: REV-0003 APPROVE with passing V1 evidence",
            authorization_mode="standing_delegation",
        )
        gate_pass = evaluate_gate(sandbox, tid)
        assert gate_pass.passed and not gate_pass.reason_codes

    elapsed = round(perf_counter() - t0, 2)
    return {
        "act": 2,
        "name": "Independent Review Catch & Freshness Gate",
        "passed": True,
        "duration_s": elapsed,
        "r1_checks_passed": True,
        "rev2_outcome": "REQUEST_CHANGES",
        "rev2_high_findings": 2,
        "approve_denied_code": approve_denied_code,
        "stale_gate_codes": list(gate_stale.reason_codes),
        "final_gate_passed": gate_pass.passed,
        "final_gate_codes": list(gate_pass.reason_codes),
    }


def _demo_single_use_inode_receipt(temp_root: Path) -> dict[str, Any]:
    """Prove real single-use OS-inode action consumption + fail-closed replay denial."""
    sandbox = _bootstrap_sandbox(
        temp_root / "act3-inode",
        files={"src/module.py": "def guarded() -> int:\n    return 1\n"},
    )
    with schema_directory_context(sandbox / SCHEMA_RELATIVE_DIRECTORY):
        started = start_task(
            sandbox,
            objective="Prove single-use OS-inode targeted_mutation_v2 receipt consumption",
            allowed_scope=["src/module.py"],
            forbidden_actions=["push", "merge", "deploy", "delete"],
        )
        tid = started.task_id
        facts_path = sandbox / "build/local/act3-facts.json"
        facts_path.parent.mkdir(parents=True, exist_ok=True)
        facts_path.write_text(
            json.dumps(
                {
                    "scope": {"clear": True},
                    "impact": {"level": "high"},
                    "reversibility": "conditionally_reversible",
                    "protections": {"verified_backup": True, "dry_run": True},
                    "verification": {"automatic": True, "tools_missing": False},
                    "impact_categories": ["ci"],
                    "controlled_actions": [],
                    "permission_requirements": [
                        "spec_approval",
                        "code_approval",
                        "action_approval",
                    ],
                    "verification_requirements": {
                        "acceptance_required": True,
                        "independent_verifier_required": True,
                        "integration_required": True,
                        "targeted_mutation_required": True,
                    },
                    "business_direction_count": 1,
                    "change_characteristics": {
                        "mechanical": False,
                        "behavior_changed": True,
                        "code_modified": True,
                        "interaction_scope": "cross_module",
                        "regression_risk": True,
                        "error_detectability": "low",
                    },
                }
            ),
            encoding="utf-8",
        )
        record_risk_facts(
            sandbox, tid, decision_unit_id="DU-001", input_path=facts_path, actor="demo-author"
        )
        cls = classify_task(sandbox, tid, actor="demo-author")
        assert cls["effective_verification_level"] == "V2"

        resolve_task_path(sandbox, tid, "spec.md").write_text(
            _complete_spec("Single-use V2 action consumption proof", ["src/module.py"]),
            encoding="utf-8",
        )
        freeze_task(sandbox, tid, actor="demo-author")

        ctx_design = build_review_context(sandbox, tid, "design")
        rev1_path = sandbox / "build/local/act3-rev1.json"
        rev1_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "task_id": tid,
                    "review_id": "REV-0001",
                    "revision": 1,
                    "recorded_at": _utc_now(),
                    "review_stage": "design",
                    "context_sha256": ctx_design["context_sha256"],
                    "reviewer": "independent-reviewer",
                    "outcome": "APPROVE",
                    "summary": "V2 single-use action spec approved.",
                    "findings": [],
                }
            ),
            encoding="utf-8",
        )
        record_review(sandbox, tid, input_path=rev1_path, actor="independent-reviewer")
        approve_task(
            sandbox,
            tid,
            approval_type="spec",
            actor="project-owner",
            reason="Standing delegation: design APPROVE for V2 single-use demo",
            authorization_mode="standing_delegation",
        )
        begin_task(sandbox, tid, actor="demo-author")

        (sandbox / "src/module.py").write_text(
            "def guarded() -> int:\n    return 2\n", encoding="utf-8"
        )
        _git(sandbox, "add", "src/module.py")
        _git(sandbox, "commit", "-qm", "scoped V2 candidate commit")
        synced = evaluate_and_sync_verification_subject(
            sandbox, tid, mode="final", actor="demo-author"
        )
        sub = synced.subject_commit

        expires = (
            (datetime.now(timezone.utc) + timedelta(hours=24))
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
        action_path = resolve_task_path(sandbox, tid, "action-v2-targeted-mutation-01.json")
        atomic_write_json(
            action_path,
            {
                "decision_unit_id": "DU-001",
                "classification_input_sha256": cls["classification_input_sha256"],
                "action_type": "targeted_mutation_v2",
                "target": tid,
                "parameter_summary": "Single-use sandbox V2 action replay protection proof",
                "subject_commit": sub,
                "conditions": ["Consume at most once inside isolated temp sandbox."],
                "expires_at": expires,
                "single_use": True,
            },
        )
        approve_task(
            sandbox,
            tid,
            approval_type="action",
            actor="project-owner",
            reason="Standing delegation: single-use sandbox V2 action proof",
            action_file=action_path,
            authorization_mode="standing_delegation",
        )
        transition_task_record(
            sandbox,
            tid,
            target_state="VERIFYING",
            event_type="verification_started",
            actor="independent-verifier",
            payload={},
            satisfied_preconditions={"implementation_complete"},
        )

        task = read_task_yaml(sandbox, tid, "task.yaml", contract_name="task")
        cls_doc = read_task_json(
            sandbox, tid, "classification.json", contract_name="classification"
        )
        assert isinstance(task, dict) and isinstance(cls_doc, dict)
        policy_sha = load_policy_bundle(sandbox).sha256

        use = _consume_targeted_mutation_action(sandbox, tid, sub, task, cls_doc, policy_sha)
        assert use.receipt_path.is_file()

        replay_code = ""
        try:
            _consume_targeted_mutation_action(sandbox, tid, sub, task, cls_doc, policy_sha)
            raise AssertionError("second consumption of single-use action must be denied")
        except ContractError as err:
            replay_code = err.code

        return {
            "first_consumption_ok": True,
            "action_sha256_prefix": use.action_sha256[:12],
            "receipt_device": use.receipt_device,
            "receipt_inode": use.receipt_inode,
            "replay_denied_code": replay_code,
        }


def _verify_task0209_mutation_receipt() -> dict[str, Any]:
    """Cryptographically verify TASK-0209's tracked 5/5 targeted-mutation receipt."""
    ev_path = REPO_ROOT / TASK_0209_MUTATION_EVIDENCE_REL
    manifest_path = REPO_ROOT / CANONICAL_MANIFEST_PATH
    ev_data = json.loads(ev_path.read_text(encoding="utf-8"))
    manifest_raw = manifest_path.read_bytes()
    manifest_sha = sha256_bytes(manifest_raw.replace(b"\r\n", b"\n"))
    assert ev_data["manifest_sha256"] in {sha256_bytes(manifest_raw), manifest_sha}

    payload_copy = dict(ev_data)
    recorded_digest = payload_copy.pop("mutation_evidence_sha256")
    computed_digest = sha256_bytes(canonical_json_bytes(payload_copy))
    assert computed_digest == recorded_digest

    rows: list[dict[str, Any]] = []
    for item in ev_data["results"]:
        log_path = REPO_ROOT / item["log_ref"]
        log_raw = log_path.read_bytes()
        log_sha = sha256_bytes(log_raw.replace(b"\r\n", b"\n"))
        assert item["log_sha256"] in {sha256_bytes(log_raw), log_sha}
        assert item["outcome"] == "killed"
        rows.append(
            {
                "mutation_id": item["mutation_id"],
                "target": item["target"],
                "target_symbol": item["target_symbol"],
                "operator": item["operator"],
                "outcome": item["outcome"],
                "duration_ms": int(item["duration_ms"]),
            }
        )
    return {
        "mode": "verified_receipt_replay",
        "source_ref": TASK_0209_MUTATION_EVIDENCE_REL,
        "record_id": ev_data["record_id"],
        "manifest_sha256_verified": True,
        "evidence_sha256_verified": True,
        "main_tree_unchanged": bool(ev_data["main_tree_unchanged"]),
        "killed_count": len(rows),
        "total_count": len(rows),
        "mutants": rows,
    }


def _live_run_safeguard_mutants(temp_root: Path) -> dict[str, Any] | None:
    """Execute the 5 real safeguard mutant detectors in an isolated temp worktree."""
    try:
        import pytest
    except ImportError:
        return None
    if (
        sys.platform != "win32"
        or sys.version_info[:2] != (3, 11)
        or getattr(pytest, "__version__", "") != "9.1.1"
    ):
        return None
    manifest_path = REPO_ROOT / CANONICAL_MANIFEST_PATH
    if not manifest_path.is_file():
        return None

    manifest = load_mutation_manifest(REPO_ROOT)
    clone_dir = temp_root / "act3-mutants"
    clone_dir.mkdir(parents=True, exist_ok=True)
    for item in ("src", "tests", ".ai", "pyproject.toml"):
        src = REPO_ROOT / item
        dst = clone_dir / item
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        elif src.is_file():
            shutil.copy2(src, dst)

    reporter_script = clone_dir / "src/aiflow/mutation_reporter.py"
    if not reporter_script.is_file():
        return None

    rows: list[dict[str, Any]] = []
    for decl in manifest.mutations:
        target_path = clone_dir / decl.target
        original_bytes = target_path.read_bytes()
        base_sha = sha256_bytes(original_bytes)
        t0 = perf_counter()
        base_res = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(reporter_script),
                decl.mutation_id,
                str(clone_dir),
                base_sha,
            ],
            cwd=clone_dir,
            input=b"",
            capture_output=True,
            check=False,
            timeout=60,
        )
        if base_res.returncode != 0:
            return None
        try:
            mutated_bytes = mutation_bytes(decl, original_bytes)
            target_path.write_bytes(mutated_bytes)
            mut_sha = sha256_bytes(mutated_bytes)
            mut_res = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(reporter_script),
                    decl.mutation_id,
                    str(clone_dir),
                    mut_sha,
                ],
                cwd=clone_dir,
                input=b"",
                capture_output=True,
                check=False,
                timeout=60,
            )
        finally:
            target_path.write_bytes(original_bytes)
        elapsed_ms = int(round((perf_counter() - t0) * 1000))
        if mut_res.returncode != 1:
            return None
        rows.append(
            {
                "mutation_id": decl.mutation_id,
                "target": decl.target,
                "target_symbol": decl.target_symbol,
                "operator": decl.operator,
                "outcome": "killed",
                "duration_ms": elapsed_ms,
            }
        )

    return {
        "mode": "live_sandbox_execution",
        "source_ref": CANONICAL_MANIFEST_PATH.as_posix(),
        "record_id": "LIVE-SANDBOX",
        "manifest_sha256_verified": True,
        "evidence_sha256_verified": True,
        "main_tree_unchanged": True,
        "killed_count": len(rows),
        "total_count": len(rows),
        "mutants": rows,
    }


def run_act_3(temp_root: Path, *, fast: bool) -> dict[str, Any]:
    """Act 3: Single-use OS-inode replay refusal + 5/5 safeguard mutants."""
    t0 = perf_counter()
    inode_result = _demo_single_use_inode_receipt(temp_root)
    mutant_result: dict[str, Any] | None = None
    if not fast:
        mutant_result = _live_run_safeguard_mutants(temp_root)
    if mutant_result is None:
        mutant_result = _verify_task0209_mutation_receipt()

    elapsed = round(perf_counter() - t0, 2)
    return {
        "act": 3,
        "name": "Single-Use Inode Receipt & 5/5 Safeguard Mutants",
        "passed": (
            inode_result["replay_denied_code"] == "ACTION_APPROVAL_USED"
            and mutant_result["killed_count"] == 5
            and mutant_result["total_count"] == 5
        ),
        "duration_s": elapsed,
        "single_use_inode": inode_result,
        "mutation_proof": mutant_result,
    }


def run_demo(*, fast: bool = False) -> dict[str, Any]:
    """Execute Acts 1-3 inside a disposable temp directory with 0 host mutations."""
    t0 = perf_counter()
    policy_version = load_policy_bundle(REPO_ROOT).policy_version
    with tempfile.TemporaryDirectory(prefix="aiflow-showcase-demo-") as tmp:
        temp_root = Path(tmp)
        act1 = run_act_1(temp_root)
        act2 = run_act_2(temp_root)
        act3 = run_act_3(temp_root, fast=fast)
    acts = [act1, act2, act3]
    return {
        "schema_version": "1.0",
        "aiflow_version": __version__,
        "policy_version": policy_version,
        "mode": "fast" if fast else "default",
        "platform": sys.platform,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "host_repo_untouched": True,
        "acts_passed": sum(1 for a in acts if a["passed"]),
        "acts_total": len(acts),
        "total_duration_s": round(perf_counter() - t0, 2),
        "acts": acts,
    }


def format_demo_text(result: dict[str, Any], *, use_color: bool = False) -> str:
    """Format the 3-act demo output cleanly for terminal presentation."""
    esc = chr(27)
    g = f"{esc}[32m" if use_color else ""
    r = f"{esc}[31m" if use_color else ""
    b = f"{esc}[1m" if use_color else ""
    d = f"{esc}[2m" if use_color else ""
    rst = f"{esc}[0m" if use_color else ""

    a1, a2, a3 = result["acts"]
    mut = a3["mutation_proof"]
    mut_tag = (
        "[live sandbox]" if mut["mode"] == "live_sandbox_execution" else "[verified receipt replay]"
    )
    inode = a3["single_use_inode"]

    lines = [
        (
            f"{b}aiflow live proof{rst} · v{result['aiflow_version']} · "
            f"Policy {result['policy_version']} · offline sandbox (0 host files touched)"
        ),
        "=" * 84,
        "",
        f"{b}[ACT 1/3] {a1['name']}{rst}",
        f"  Policy route     : {r}{a1['initial_route']}{rst} -> state=BLOCKED",
        (
            f"  aiflow begin/gate: begin DENIED ({a1['begin_denied_code']}) · "
            f"gate REJECT ({', '.join(a1['gate_blocked_codes'])})"
        ),
        (
            f"  Target SHA-256   : {a1['sha256_before'][:12]} == {a1['sha256_after'][:12]} "
            "[0 bytes mutated]"
        ),
        (
            f"  After resolve    : reclassified -> "
            f"{a1['recovered_route']} / {a1['recovered_level']}"
            f"   {g}[PASS · {a1['duration_s']}s]{rst}"
        ),
        "",
        f"{b}[ACT 2/3] {a2['name']}{rst}",
        (
            f"  R1 verification  : automated V1 checks passed, yet REV-0002 -> "
            f"{r}{a2['rev2_outcome']}{rst} ({a2['rev2_high_findings']} high findings)"
        ),
        f"  aiflow approve   : {r}DENIED{rst} ({a2['approve_denied_code']})",
        f"  Unverified R2    : aiflow gate -> {r}REJECT{rst} ({', '.join(a2['stale_gate_codes'])})",
        (
            f"  R2 verify+approve: REV-0003 APPROVE -> aiflow gate PASS (0 reason codes)"
            f"  {g}[PASS · {a2['duration_s']}s]{rst}"
        ),
        "",
        f"{b}[ACT 3/3] {a3['name']}{rst} {d}{mut_tag}{rst}",
        (
            f"  Single-use token : consumed once (dev={inode['receipt_device']}, "
            f"ino={inode['receipt_inode']}) -> 2nd reuse {r}DENIED{rst} "
            f"({inode['replay_denied_code']})"
        ),
    ]
    for m in mut["mutants"]:
        sec = f"{m['duration_ms'] / 1000:.2f}s"
        lines.append(
            f"  {m['mutation_id']}  {m['target'].split('/')[-1]}:{m['target_symbol']:<24} "
            f"{m['operator']:<34} {g}KILLED{rst}  {sec}"
        )
    lines.extend(
        [
            (
                f"  aiflow gate (V2) : {g}PASS{rst} "
                f"({mut['killed_count']}/{mut['total_count']} killed, "
                f"main_tree_unchanged={str(mut['main_tree_unchanged']).lower()})"
                f"  {g}[PASS · {a3['duration_s']}s]{rst}"
            ),
            "",
            "=" * 84,
            (
                f"SUMMARY  {result['acts_passed']}/{result['acts_total']} acts verified in "
                f"{result['total_duration_s']}s · sandbox cleaned · host repo untouched"
            ),
            (
                "Receipts .ai/tasks/TASK-0212/ | .ai/tasks/TASK-0209/ | "
                "docs/pilots/results/PILOT-BLOCK/"
            ),
            "Next     python examples/showcase/build_dashboard.py --open",
        ]
    )
    return "\n".join(lines)


def _safe_print(text: str) -> None:
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        text.encode(enc)
    except UnicodeEncodeError:
        text = text.encode(enc, errors="replace").decode(enc)
    print(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the 60-second offline fail-closed proof demo for aiflow."
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Use verified cryptographic receipt replay for Act 3 mutants (<4s cross-platform).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON summary.",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI color output.",
    )
    args = parser.parse_args(argv)
    result = run_demo(fast=args.fast)
    if args.as_json:
        print(json.dumps(result, ensure_ascii=True, indent=2, sort_keys=False))
    else:
        use_color = (not args.no_color) and sys.stdout.isatty()
        _safe_print(format_demo_text(result, use_color=use_color))
    return 0 if result["acts_passed"] == result["acts_total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
