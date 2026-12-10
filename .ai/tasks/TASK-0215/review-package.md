# Review Package

## 审核目标

对 `TASK-0215`（分支 `codex/codex-permissions-projection`，基准 `97e19e2b0bdb63606fa16e1b3aea447a6a8ca6f1`，实现提交 `c962d8e936bae46f14d1fb74e074763efe9edf5d`）的受控实现与回归测试进行最终实现审查（`REV-0019`），确认已完整修复 `REV-0018` 提出的全部 6 项发现（`RF-048..RF-053`），完全满足已冻结规范 `spec.md`（SHA-256 `efaf749d5bd0aaa0af3bf24036765bc5261e50178bc8d40d3015872f9bde400c`，设计审查 `REV-0005` / `REV-0012 APPROVE`），并可进入 `code` 批准与 `aiflow gate`。

## 背景

`TASK-0215`（`REVIEW / V1`）实现确定性的 AI Flow Policy → Codex 自定义权限 profile 与 Starlark `execpolicy` 渲染器，以及离线配置冲突检查器（`aiflow codex render|check`），仅生成离线预览包（`activation_status: "prepared_only_not_activated"`），绝不自动修改仓库 `.codex/config.toml` 或任何宿主机 `~/.codex` / `$CODEX_HOME`。

针对 `REV-0018`（`REQUEST_CHANGES`）提出的全部 6 项发现，提交 `c962d8e936bae46f14d1fb74e074763efe9edf5d` 已完成闭环修复并通过全量 V1 验证与 `REV-0019` 独立复审：
- `RF-048`（high）：在 `_check_forbidden_export_target` 中对每个 verbatim 祖先路径执行设备前缀剥离与等价普通 Windows 拼写展开，在 `parent.mkdir` 前即拦截指向不存在 `CODEX_HOME` 下带尾随点/空格子路径的导出，同时保留 `RF-045` 对尾随点/空格 verbatim 兄弟目录的区分语义。
- `RF-049`（high）：新增 `_win32_normalized_leaf`，`write_codex_bundle` 仅对非 verbatim Windows 路径的叶节点裁剪尾随点/空格，完整保留中间目录名，避免静默重定向到兄弟目录；受保护目标校验继续保持 fail-closed 全路径规范化。
- `RF-050`（medium）：在 `_check_forbidden_export_target` 中区分 `os.path.samefile` 的 `True`/`False`/`None` 结果，并对 `prefix.is_relative_to(root)` 场景核查同深度祖先的 `samefile` 身份，在大小写敏感 Windows 卷上放行确属不同目录的兄弟路径及其待建子目录，同时对相同目录、符号链接与不存在路径保持 fail-closed 拒绝。
- `RF-051`（medium）：将 `_has_model_pin` 泛化为无递归迭代遍历 `Mapping` 与 `list`/`tuple`，并在 `check_codex_config_conflicts` 中覆盖 `[agents]` 表与 `[[agents]]` / `[[agents.entries]]` 表数组中的 `model` / `model_reasoning_effort` 固定项。
- `RF-052`（medium）：统一 `_raise_export_error` 对所有非 `ContractError` 的 `BaseException`（含回滚成功时的 `KeyboardInterrupt`）均抛出编码错误 `ContractError(..., code="CODEX_EXPORT_FAILED")` 并保留 `__cause__`，确保 `cli.main` 的 `AiflowError` 处理器能稳定捕获并输出规范错误码；同步更新对应 3 项单元测试。
- `RF-053`（medium）：将 `RF-046` 解析器递归错误测试改为在 `cp.tomllib.loads` 边界确定性注入 `RecursionError`，消除对解释器递归深度上限的依赖，同时保留迭代 `_has_model_pin` 深度嵌套测试。

## 代码地图

改动严格限定在 `TASK-0215` 白名单内的 5 个文件，另含追加式任务账本 `.ai/tasks/TASK-0215/**`（不含忽略的 `logs/`）：

- 受控源码（2 个文件）：
  - `src/aiflow/codex_permissions.py`：确定性 Policy → Codex 3 档 profile 与 Starlark `execpolicy` 渲染器、6 类受控动作映射（仅 `prompt`/`forbidden`）、7 条敏感路径拒绝规则、离线 TOML 冲突检查器、以及严格防覆盖/防符号链接/防受保护目录污染的原子导出发布器。
  - `src/aiflow/cli.py`：接入 `aiflow codex render` 与 `aiflow codex check` 子命令。
- 回归测试（3 个文件）：
  - `tests/unit/test_codex_permissions.py`：覆盖渲染确定性、受控动作与敏感路径规则、冲突检查（含 `[[agents.entries]]` / `[[agents]]` 与深度嵌套）、Windows 路径/大小写敏感卷/verbatim 祖先/中间目录保护、中断回滚编码错误与 `RecursionError` 边界测试。
  - `tests/integration/test_codex_permissions_cli.py`：覆盖 CLI 端到端 `render`/`check` 行为与退出码契约。
  - `tests/unit/test_cli.py`：覆盖 CLI 帮助文档与新子命令注册。

## 语义变更

1. **新增离线准备子命令**：提供 `aiflow codex render` 与 `aiflow codex check`，只读或向显式目标目录生成离线预览包，绝不修改仓库 `.codex/config.toml` 或任何宿主机 Codex 目录。
2. **受保护路径与 Windows 语义加固**：导出前对符号链接、受保护目录、Windows verbatim 祖先拼写、中间目录保真与大小写敏感卷目录身份执行 fail-closed 校验；中断回滚无论清理成功与否均返回 `CODEX_EXPORT_FAILED`。
3. **冲突检查覆盖表数组**：`[agents]`、`[[agents]]` 与 `[[agents.entries]]` 下的模型固定配置均稳定触发 `CODEX_MODEL_PINNED`。

## 风险

- **风险 1（受保护目录误写入或路径重定向）**：Windows 路径等价拼写、verbatim 前缀与中间目录尾随字符可能导致绕过校验或重定向到兄弟目录。**缓解**：导出前在 `parent.mkdir` 之前展开 verbatim 清洁祖先拼写并校验受保护根路径，同时发布目标仅做叶节点规范化并经 `RF-048..RF-050` 专项回归测试覆盖。
- **风险 2（中断回滚穿透 CLI 错误处理）**：`KeyboardInterrupt` 属 `BaseException` 而非 `Exception`。**缓解**：`_raise_export_error` 统一将其包装为 `ContractError(code="CODEX_EXPORT_FAILED") from error`，由 `cli.main` 统一处理并保留原始 `__cause__`。
- **风险 3（解析器递归深度耦合）**：深层合法 TOML 在高递归上限解释器下可能不触发 `RecursionError`。**缓解**：单元测试在 `tomllib.loads` 边界确定性注入 `RecursionError`，`_has_model_pin` 全程迭代无递归。

## 证据

### 已验证命令与结果（针对提交 `c962d8e936bae46f14d1fb74e074763efe9edf5d`）

- **完整 AI Flow V1 校验**（`uv run --locked python -m aiflow verify TASK-0215 --actor codex-executor`，Python 3.11.9，见 `.ai/tasks/TASK-0215/evidence.json`）：**10/10 必需检查全部 `passed`**（`conclusion: "passed"`，`evidence_sha256: 52aac15480cb319ad8e3f6e8296065a4c0ad81959e881f854b62621db93af6ce`）：
  - `contract` (`aiflow validate TASK-0215`): passed (0)
  - `scope` (`aiflow scope TASK-0215`): passed (0)
  - `ruff_check` (`ruff check .`): passed (0)
  - `ruff_format_check` (`ruff format --check .`): passed (0)
  - `smoke` (`aiflow --help`): passed (0)
  - `unit_tests` / `regression_tests` / `coverage_xml`: **1,245 passed, 8 skipped** in 976.46s；`src/aiflow` 总语句 `15,448`（缺失 `913`）、总分支 `4,724`（部分覆盖 `605`），综合覆盖率 **92%**（满足 ≥85% 阈值）
  - `mypy` (`mypy --strict`): passed (0)
  - `diff_coverage`: passed (0，满足 ≥90% 阈值)
- **独立实现复审 `REV-0019`**（`.ai/tasks/TASK-0215/reviews/REV-0019-r0001.json`）：`outcome: "APPROVE"`，`0` open findings，`context_sha256: 848a6dafb864a92c889d342371dc016c662e02567d9cdd89047d0ec33a1429aa`，独立确认 `RF-048..RF-053` 全部闭环、`pytest` 33/33 通过、`git diff --check` / `ruff` / `mypy` 全部通过。

### 未验证场景

- **1 个 `codex` CLI 外部可执行文件集成测试**（`tests/integration/test_codex_permissions_cli.py:94`）：因受控 V1 隔离环境 `PATH` 中不含 `codex` 二进制而跳过（聚焦本地环境与此前 `REV-0018` 已验证原生校验路径）。
- **6 个外部固定材料 Node/npm 集成测试**（`tests/integration/test_node_verification.py:522,596`）：需外部挂载 `AIFLOW_NODE_TEST_MATERIALS`，本次改动未触及 Node 验证模块。
- **1 个 Windows 冒号文件名单测**（`tests/unit/test_git_context.py:433`）：受 Windows 文件系统限制本地跳过，推送 PR 后由 `ubuntu-latest` CI `ai-quality-gate` 执行。
- **远端 `ubuntu-latest` `ai-quality-gate` 工作流**：推送 PR 后由 GitHub Actions 执行并作为合入门禁。

## 审核问题

1. `REV-0018` 提出的 `RF-048..RF-053` 是否已全部实质修复且无新引入缺陷？
2. 改动是否严格位于 `TASK-0215` 白名单内并与已冻结 `spec.md` 一致？
3. 所有 V1 门禁（含 85% 总/分支覆盖率、90% diff 覆盖率、Ruff、`mypy` 与独立审查 `REV-0019`）是否均基于当前提交 `c962d8e9` 通过？

## 推荐结论

推荐 **APPROVE**。`REV-0018` 全部 6 项发现（`RF-048..RF-053`）已闭环修复，`REV-0019` 独立复审结论为 `APPROVE`（0 open findings），V1 全部 10/10 必需检查通过（1,245 passed，92% 综合覆盖率），满足记录 `code` 批准与 `aiflow gate` 放行条件。
