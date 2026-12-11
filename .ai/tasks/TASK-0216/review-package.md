# Review Package

## 审核目标

对 `TASK-0216`（分支 `codex/fail-closed-hardening`，基准 `86c17aad195e6c5e5a62f1b05c1cc5b055df1843`，实现提交 `650aaa191b2dfa06decf74ec832986b7cfa24334`）的受控实现与回归测试进行最终实现审查（`REV-0002`），确认完整实现 Track 1 Fail-Closed 内核微加固（`R-1`、`R-2`、`R-3`），完全满足已冻结规范 `spec.md`（SHA-256 `f3f63a0872bcfc11540b8f5edeeeef7a0d653a7dcf7241b54d7cd70c6e111bc8`，设计审查 `REV-0001 APPROVE`），并可进入 `code` 批准与 `aiflow gate`。

## 背景

`TASK-0216`（`REVIEW / V1`）针对代码审查发现的三项 Fail-Closed 防御性加固点实施受控修改：
- **R-1（`src/aiflow/gate.py`）**：将 `GateFacts` 的 16 个正向证明布尔字段（`repository_current`、`scope_current`、`classification_current`、`specification_current`、`ask_answered`、`spec_approval_current`、`evidence_current`、`evidence_passed`、`code_approval_current` 及全部 7 个 `v2_*` 字段）默认值由乐观 `True` 改为 Fail-Closed `False`；保留 `ask_required`、`review_required`、`unresolved_block_or_escalation` 默认为 `False`。
- **R-2（`tools/hooks/pre_command.py`）**：明确保留并文档化 `PERMISSION-DEFAULT-DENY` 路径的零账本写入、不依赖任务解析的快速拒绝契约，确保任何未知/非规范动作即使在无任务或任务解析失败环境下也始终返回退出码 `2` 与 `ACTION_PERMISSION_DENIED`。
- **R-3（`src/aiflow/status_service.py`）**：将 `_merge_readiness()` 默认参数（`policy_ready`、`repository_ready`、`scope_ready`）由 `True` 改为 `False`；将 `summarize_task()` 中三处 `is not False` 判定收紧为严格 `is True`；将 `_evidence_status()` 中 V2 事实检查由 `is False` 收紧为 `is not True`。

## 代码地图

改动严格限定在 `TASK-0216` 白名单内的 9 个文件（另含追加式任务账本 `.ai/tasks/TASK-0216/**`，不含忽略的 `logs/`）：

- 受控源码（3 个文件）：
  - `src/aiflow/gate.py`：`GateFacts` 16 个正向证明字段默认值改为 `False`。
  - `src/aiflow/status_service.py`：`_merge_readiness` 默认值改为 `False`、`summarize_task` 三处就绪判定改为 `is True`、`_evidence_status` V2 事实判定改为 `is not True`。
  - `tools/hooks/pre_command.py`：补充 `PERMISSION-DEFAULT-DENY` 快速拒绝与零账本写入 Fail-Closed 契约注释。
- 回归测试（6 个文件）：
  - `tests/unit/test_gate.py`：更新基线并新增 `test_gate_facts_minimal_constructor_fails_closed`（覆盖 `REVIEW/V1`、`REVIEW/V2` 全部 7 个 `GATE_V2_*` 原因码及 `ASK/V1`）。
  - `tests/integration/test_gate_parity.py`、`tests/integration/test_github_workflow.py`、`tests/integration/test_phase_02_self_hosting.py`：更新 `GateFacts` 基线以显式传递正向证明字段。
  - `tests/integration/test_status_command.py`：更新 `test_merge_readiness_projection` 并新增 `test_status_fail_closed_defaults_and_missing_or_unavailable_facts`（覆盖 `_merge_readiness` 默认值、`_evidence_status` 缺失/`None`/`"unavailable"` V2 事实、以及 `summarize_task` 缺失键/游离 HEAD/策略缺失场景）。
  - `tests/integration/test_tool_wrappers.py`：新增 `test_pre_command_default_deny_skips_task_resolution_and_ledger_writes`（覆盖无 `.ai/tasks` 与多活跃任务歧义场景下均返回退出码 `2`、零账本写入）。

## 语义变更

1. **`GateFacts` 默认 Fail-Closed**：未显式传入正向证明字段的 `GateFacts` 构造将触发对应 `GATE_*` 阻断原因码；生产调用方 `evaluate_gate()` 已显式传参，非 V2 路径不受 `v2_*` 字段影响。
2. **`status_service` 严格就绪判定**：策略不可用、仓库上下文缺失（如游离 HEAD）或范围未验证时，`APPROVED_FOR_MERGE` 任务的 `merge_readiness` 严格返回 `reverification_required` 而非 `gate_required`；V2 证据事实缺失时 `_evidence_status` 返回 `stale`。
3. **`pre_command` 默认拒绝契约显式化**：未知/非规范动作维持零副作用快速拒绝（退出码 `2`），不因任务解析失败而退化为退出码 `1` 或污染账本。

## 风险

- **风险 1（既有调用方依赖 `GateFacts` 或 `_merge_readiness` 隐式 `True` 默认值）**：**缓解**：全仓核查确认生产代码中仅 `evaluate_gate()` 构造 `GateFacts` 且已显式传参，`_merge_readiness` 仅由 `summarize_task()` 调用；所有受影响测试基线已显式化并通过全量 1,248 项测试。
- **风险 2（`status_service` 在游离 HEAD 或无仓库上下文时行为收紧）**：**缓解**：仅影响 `APPROVED_FOR_MERGE` 状态（要求显式可验证仓库上下文方为 `gate_required`），其余状态仍返回 `not_applicable`；全量测试与新增专项测试均通过。

## 证据

### 已验证命令与结果（针对提交 `650aaa191b2dfa06decf74ec832986b7cfa24334`）

- **完整 AI Flow V1 校验**（`uv run --locked python -m aiflow verify TASK-0216 --actor implementer`，Python 3.11.9，见 `.ai/tasks/TASK-0216/evidence.json`）：**10/10 必需检查全部 `passed`**（`conclusion: "passed"`，`evidence_sha256: 26c86c921b4f80dafe0f9d3ed7a95b7bf7b39cb0778a1cd4ba26c922ae7b1825`）：
  - `contract` (`aiflow validate TASK-0216`): passed (0)
  - `scope` (`aiflow scope TASK-0216`): passed (0)
  - `ruff_check` (`ruff check .`): passed (0)
  - `ruff_format_check` (`ruff format --check .`): passed (0)
  - `smoke` (`aiflow --help`): passed (0)
  - `unit_tests` / `regression_tests` / `coverage_xml`: **1,248 passed, 8 skipped**；`src/aiflow` 总语句 `15,448`（缺失 `911`）、总分支 `4,724`（部分覆盖 `603`），综合覆盖率 **92%**（满足 ≥85% 阈值）
  - `mypy` (`mypy --strict`): passed (0)
  - `diff_coverage`: passed (0，**100%**, 16/16 lines，满足 ≥90% 阈值)
- **独立实现审查 `REV-0002`**（`.ai/tasks/TASK-0216/reviews/REV-0002-r0001.json`）：`outcome: "APPROVE"`，`0` open findings，`context_sha256: 53d1a74aab4e98bca0be74fe5078d9677c61390093f5ba316aa2b6216cf5aaba`。

### 未验证场景

- **1 个 `codex` CLI 集成测试**（`tests/integration/test_codex_permissions_cli.py:94`）：受控 V1 隔离环境 `PATH` 不含 `codex` 二进制而跳过。
- **6 个外部材料 Node/npm 集成测试**（`tests/integration/test_node_verification.py:522,596`）：需外部挂载 `AIFLOW_NODE_TEST_MATERIALS`，本次未触及 Node 验证模块。
- **1 个 Windows 冒号文件名单测**（`tests/unit/test_git_context.py:433`）：受 Windows 文件系统限制本地跳过，推送 PR 后由 `ubuntu-latest` CI `ai-quality-gate` 执行。
- **远端 `ubuntu-latest` `ai-quality-gate` 工作流**：推送 PR 后由 GitHub Actions 执行并作为合入门禁。

## 审核问题

1. `GateFacts` 与 `status_service` 的 Fail-Closed 默认值及严格判定是否完整无遗漏且无回归？
2. `pre_command.py` 的 `PERMISSION-DEFAULT-DENY` 契约是否清晰且经回归测试覆盖？
3. 改动是否严格位于 `TASK-0216` 白名单内，且 V1 全部 10/10 检查与独立审查 `REV-0002` 均绑定当前提交 `650aaa19`？

## 推荐结论

推荐 **APPROVE**。`REV-0002` 独立审查结论为 `APPROVE`（0 open findings），V1 全部 10/10 必需检查通过（1,248 passed，92% 综合覆盖率，100% diff 覆盖率），满足记录 `code` 批准与 `aiflow gate` 放行条件。
