# Task Specification — TASK-0216

## 目标

完成 Track 1 Fail-Closed 内核微加固（`R-1`、`R-2`、`R-3`）：将 `src/aiflow/gate.py` 中 `GateFacts` 的安全关键布尔字段默认值收紧为 `False`；将 `src/aiflow/status_service.py` 中 `_merge_readiness` 的默认值与 `summarize_task` 对 `classification_policy_current` / `merge_repository_current` / `merge_scope_current` 及 `_evidence_status` 的 V2 事实判定收紧为严格 Fail-Closed（`is True` / `is not True`）；明确文档化并回归验证 `tools/hooks/pre_command.py` 在 `PERMISSION-DEFAULT-DENY` 路径上不依赖任务解析、零账本副作用且始终返回退出码 `2` 的 Fail-Closed 契约。

## 范围

- 允许修改的文件（仅限于 `task.yaml` 中的 `allowed_scope`）：
  - `src/aiflow/gate.py`：将 `GateFacts` 的 16 个正向证明布尔字段（`repository_current`、`scope_current`、`classification_current`、`specification_current`、`ask_answered`、`spec_approval_current`、`evidence_current`、`evidence_passed`、`code_approval_current` 及全部 7 个 `v2_*` 字段）默认值由 `True` 改为 `False`；保持 `ask_required`、`review_required`、`unresolved_block_or_escalation` 默认为 `False`；确认生产调用方 `evaluate_gate()` 与 `_v2_gate_facts()` 保持显式赋值且非 V2 路径不受 `v2_*` 影响。
  - `src/aiflow/status_service.py`：
    1. 将 `_merge_readiness()` 的 `policy_ready`、`repository_ready`、`scope_ready` 默认值由 `True` 改为 `False`。
    2. 将 `summarize_task()` 中调用 `_merge_readiness()` 时的三处 `is not False` 判定收紧为 `is True`（`classification_policy_current`、`merge_repository_current`、`merge_scope_current`），使缺失键、`None` 或 `"unavailable"` 均阻断为 `reverification_required`。
    3. 将 `_evidence_status()` 中 V2 事实检查由 `any(current.get(k) is False ...)` 收紧为 `any(current.get(k) is not True ...)`，与 `summarize_task()` 第 435 行的严格 `is True` 语义保持一致。
    4. 保留 `_current_facts()` 在依赖不可用时回退 `"unavailable"` 哨兵且不抛未捕获异常的只读诊断语义，并确保所有消费方均将其视为 `stale` / `reverification_required` 而非放行。
  - `tools/hooks/pre_command.py`：保留 `PERMISSION-DEFAULT-DENY`（未知或非规范动作）作为零账本写入、不依赖任务解析的快速拒绝路径，补充清晰注释说明该 Fail-Closed 设计意图（防止未知危险动作因任务解析失败而改变退出码或污染任务账本），确保任何未知动作始终通过 `evaluate_preconditions(..., action_allowed=False)` 返回退出码 `2` 与 `ACTION_PERMISSION_DENIED`。
  - 测试文件：
    - `tests/unit/test_gate.py`：更新基线并新增 `GateFacts` 最小构造 Fail-Closed 单元测试（覆盖非 V2 与 V2 全部正向证明字段）。
    - `tests/integration/test_gate_parity.py`、`tests/integration/test_github_workflow.py`、`tests/integration/test_phase_02_self_hosting.py`、`tests/e2e/test_phase_02_self_hosting_scenario.py`：仅更新因 `GateFacts` 默认值收紧而需显式传入的正向证明基线字段。
    - `tests/integration/test_status_command.py`：新增针对 `_current_facts` 缺失关键字段 / `"unavailable"` 哨兵及 `_merge_readiness` / `_evidence_status` 默认 Fail-Closed 的测试。
    - `tests/integration/test_tool_wrappers.py`：新增针对 `PERMISSION-DEFAULT-DENY` 在任务解析失败/多活跃任务/无任务环境下仍始终返回退出码 `2` 且零账本写入的回归测试。
- 复用现有标准库与 `aiflow` 模块，不引入新依赖、新配置开关或额外抽象层。

## 非目标

- 不修改 `tools/hooks/pre_command.py` 对已知受控动作（如 `push`、`merge`、`deploy`、`delete`、`secret_export`、`paid_external_call`）的 `apply_observation` 行为或退出码语义（允许 `0`、拒绝 `2`、契约/持久化/绑定失败 `1`）。
- 不修改 `.ai/policy/*`、`.ai/tasks/TASK-0028`、Runtime Gap 边界（不实现 OS 级沙箱或外部 `push`/`merge` 强制拦截）。
- 不进行版本升级（`pyproject.toml`、`CHANGELOG.md`、`README.md`）或分支清理（均在独立任务/流程中处理）。
- 不对无关模块做顺手重构。

## 验收条件

1. `GateFacts(task_id="T", current_state="APPROVED_FOR_MERGE", route="REVIEW", verification_level="V1")` 与 `verification_level="V2"` 的最小构造经 `evaluate_gate_facts()` 评估均返回 `passed=False`，并报告所有缺失的正向证明原因码（含全部 7 个 V2 原因码）。
2. `status_service._merge_readiness()` 默认参数调用及 `summarize_task()` 在 `classification_policy_current` / `merge_repository_current` / `merge_scope_current` 缺失或为 `"unavailable"` 时，在 `APPROVED_FOR_MERGE` 状态下返回 `reverification_required`；`_evidence_status()` 在 V2 事实缺失时返回 `stale`。
3. `tools/hooks/pre_command.py` 在 `PERMISSION-DEFAULT-DENY` 路径下，即使当前仓库无活跃任务或任务解析失败，也始终返回退出码 `2`、stderr 包含 `ACTION_PERMISSION_DENIED` 且不产生账本写入。
4. 全量测试套件（`pytest`）、覆盖率检查（`src/aiflow` 总/分支覆盖率 ≥ 85%，diff 覆盖率 ≥ 90%）、`mypy --strict`、`ruff check`、`ruff format --check`、`git diff --check` 全部通过。
5. `python -m aiflow verify TASK-0216`（V1 全量检查）与 `python -m aiflow gate TASK-0216` 通过。

## 禁止动作

- 禁止修改 `.ai/tasks/TASK-0028`、`.ai/policy/*`、`AGENTS.md`、`.ai/bootstrap-mode.yaml`、`pyproject.toml` 或任何 `allowed_scope` 之外的文件。
- 禁止放宽任何 CI 门禁、覆盖率阈值、类型检查或跳过独立审查。
- 禁止执行 `deploy`、`delete`（已合并 PR 分支除外）、`secret_export`、`paid_external_call`、直接向 `main` 推送、强制推送或删除 `archive/*` 分支/标签。

## 错误行为

- 任何未显式提供正向证明字段的 `GateFacts` 必须 Fail-Closed（返回 `passed=False` 与对应 `GATE_*` 原因码）。
- `status_service` 在策略不可用、仓库上下文不可用、范围未验证或 V2 事实缺失时，必须返回 `stale` / `reverification_required`，不得静默返回 `gate_required` 或 `passed`。
- `pre_command` 收到空目标或非法目标时必须返回退出码 `1`（契约错误）；收到未知动作（`PERMISSION-DEFAULT-DENY`）时必须返回退出码 `2`（拒绝）；收到已知受控拒绝动作且任务解析或审计写入失败时必须返回退出码 `1`（不静默放行）。
- 若实施中发现需修改 `allowed_scope` 之外的文件或调整策略/规格，必须停止并按 AI Flow 流程 `escalate` / 重新冻结规格。

## 回滚

- 本次变更完全限定于 Git 分支 `codex/fail-closed-hardening` 中的受控源码与测试文件，无外部副作用、无数据迁移、无持久化格式变更。
- 回滚方式：合入前可直接丢弃分支或 `git revert` 提交；合入 `main` 后可通过单个标准 `git revert -m 1 <merge_commit>` 完整恢复。
