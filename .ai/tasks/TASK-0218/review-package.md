# Review Package

## 审核目标

对 `TASK-0218`（分支 `codex/codex-permissions-activation-design`，基准 `64907a82e7f096b7ad91bd823ede444e6e381496`，实现提交 `f6692ac10c43c42b2970eb9708a730eada50a0cf`）的仓库级 Codex 权限受控激活与原子回滚实现进行最终审查（`REV-0002`），确认严格满足已冻结规范 `spec.md`（SHA-256 `6227014bc435b483f2b13df296e71e392b0c611fc5916c4fef27cfbb1ff4201c`，独立设计复审 `REV-0001 APPROVE`），并可进入 `code` 批准与 `aiflow gate`。

## 背景

`TASK-0218`（`REVIEW / V1`）在保留 `aiflow codex render`（离线预览，`prepared_only_not_activated`）与 `aiflow codex check` 零副作用契约的前提下，新增仓库本地受控激活与原子回滚能力（`aiflow codex activate` / `aiflow codex rollback`），默认 `--dry-run`，仅在显式 `--apply` 时写入 `<repo_root>/.codex/` 白名单路径。

## 代码地图

改动严格限定在 `TASK-0218` 白名单内的 5 个文件（另含追加式任务账本 `.ai/tasks/TASK-0218/**`，不含忽略的 `logs/`）：
- 受控源码（2 个文件）：
  - `src/aiflow/codex_permissions.py`：新增仓库本地目标校验器（`_resolve_activation_target`、`_check_activation_subpaths`）、TOML 双分块受管合并与合并后二次冲突校验（`_render_managed_config_blocks`、`_merge_managed_codex_config`）、`plan_codex_activation`、`apply_codex_activation`（不可变备份、同目录 staging + `fsync` + `os.replace`、异常自动回滚、原子 `.aiflow-activation-receipt.json`）与 `rollback_codex_activation`（收据校验、漂移阻断、备份哈希校验、原子恢复与幂等 no-op）。
  - `src/aiflow/cli.py`：在 `aiflow codex` 下注册 `activate` 与 `rollback` 子命令（默认 dry-run，需显式 `--apply`），更新帮助总览。
- 回归测试（3 个文件）：
  - `tests/unit/test_codex_permissions.py`：新增 4 组完整单元测试，覆盖边界拒绝、TOML 双分块合并/标记损坏/合并后冲突拒绝、dry-run/apply/幂等/中断回滚与完整 rollback/漂移/备份篡改校验。
  - `tests/integration/test_codex_permissions_cli.py`：新增 `test_codex_activate_and_rollback_cli_end_to_end`，并保留真实 `codex` CLI 集成测试全部通过。
  - `tests/unit/test_cli.py`：覆盖 `codex activate` / `rollback` 帮助与 text/json 分发测试。

## 语义变更

1. 新增 `aiflow codex activate` 与 `aiflow codex rollback`（均默认 `--dry-run`，显式 `--apply` 才落盘）。
2. 仅允许写入 `<repo_root>/.codex/` 白名单路径；宿主机 `~/.codex`、`$CODEX_HOME`、`.ai`、`.git`、符号链接与仓库外路径均 Fail-Closed 拒绝（`CODEX_ACTIVATION_TARGET_FORBIDDEN`）。
3. `aiflow codex render` 继续保持 `prepared_only_not_activated` 且禁止导出至 `.codex`；6 类受控动作维持 `prompt`/`forbidden`（绝不生成 `allow`）。

## 风险

- **风险 1（合并破坏用户现有 TOML 表作用域或引入冲突）**：**缓解**：拆分 `ROOT`（首个表头前）与 `PERMISSIONS`（文件末尾）双受管块，并对合并后候选文本强制执行 `tomllib.loads` + `check_codex_config_conflicts`，冲突或损坏标记零写入拒绝。
- **风险 2（落盘中断或回滚覆盖用户后续手工编辑）**：**缓解**：落盘前生成不可变前置快照并采用同目录 staging + `os.replace`，任意 `BaseException`/`KeyboardInterrupt` 自动恢复并抛出 `CODEX_ACTIVATION_FAILED`；回滚前强制校验磁盘 `post_image_sha256`（`CODEX_ROLLBACK_DRIFT_DETECTED`）与备份 `pre_image_sha256`（`CODEX_ROLLBACK_BACKUP_CORRUPTED`）。

## 证据

### 已验证命令与结果（针对提交 `f6692ac10c43c42b2970eb9708a730eada50a0cf`）

- **完整 AI Flow V1 校验**（`uv run --locked python -m aiflow verify TASK-0218 --actor implementer`，见 `.ai/tasks/TASK-0218/evidence.json`）：**10/10 必需检查全部 `passed`**（`evidence_sha256: c72f428bcccd16ac1c09d596c3698581e081c9a6ee1e573f601633a4e6175196`）：
  - `contract` / `scope` / `ruff_check` / `ruff_format_check` / `smoke` / `mypy`: 全部 passed (0)
  - `unit_tests` / `regression_tests` / `coverage_xml`: **1,253 passed, 8 skipped**；`src/aiflow` 综合覆盖率 **92%**
  - `diff_coverage`: passed (0，**96%**, 385 行仅 13 行未覆盖；`cli.py` 100%，`codex_permissions.py` 96.5%)
- **本机真实 `codex` CLI 集成测试**：`uv run --locked python -m pytest tests/unit/test_codex_permissions.py tests/integration/test_codex_permissions_cli.py tests/unit/test_cli.py -v` **38/38 passed**（含 `test_codex_binary_offline_execpolicy_and_strict_config_contracts`）。
- **独立实现审查 `REV-0002`**（`.ai/tasks/TASK-0218/reviews/REV-0002-r0001.json`）：`outcome: "APPROVE"`，`0` open findings，`context_sha256: df94e98158f1f4a92bb6c7a35c888838d4387344c0b727a43aefa266f4049284`。

### 未验证场景

- 受控 V1 隔离环境 `PATH` 不含 `codex`（已在本机真实 `codex` CLI 环境单独验证 38/38 通过）；6 个外部材料 Node/npm 用例未挂载 `AIFLOW_NODE_TEST_MATERIALS`；1 个 Windows 冒号文件名测试由远端 `ubuntu-latest` `ai-quality-gate` 执行。

## 审核问题

1. 四大设计支柱（写入边界、TOML 双分块合并与合并后二次校验、原子落盘/备份与漂移阻断回滚、权限隔离）是否完整实现且无绕过？
2. 改动是否严格位于 5 个白名单文件内并保留 `render`/`check` 既有契约？
3. V1 全部 10/10 检查（含 96% diff 覆盖率）与 `REV-0002` 是否均绑定当前提交 `f6692ac1`？

## 推荐结论

推荐 **APPROVE**。`REV-0002` 独立审查结论为 `APPROVE`（0 open findings），V1 全部 10/10 必需检查通过（1,253 passed，96% diff 覆盖率），真实 `codex` CLI 集成测试 38/38 通过，满足记录 `code` 批准与 `aiflow gate` 放行条件。
