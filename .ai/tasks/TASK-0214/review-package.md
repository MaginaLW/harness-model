# Review Package

## 审核目标

对 `TASK-0214`（分支 `codex/v1-cli-polish`，基准 `74b2e74d86ab6e73e3dfe7413fcc0ec70f0807c3`，实现提交 `0e54e4e4fb1326d2c6857e37090239d84c1ff640`）的受控实现与回归测试进行独立实现复审（跟进 `REV-0009` / `REV-0010` 发现 `RF-001..RF-004`），确认改动完全满足已冻结规范 `spec.md`（SHA-256 `c0a145b2cfd706572dfa5d5546cb83c8d4818bdc40874b7a2729a07a57ead20e`，设计复审 `REV-0008 APPROVE`）的 6 项验收条件、保持所有 `--format json` 契约和治理门禁不弱化，并可进入 `code` 批准与 `aiflow gate`。

## 背景

Wave 2A PR #1（#292，合并提交 `74b2e74d86ab6e73e3dfe7413fcc0ec70f0807c3`）已在安全面交付 `README.md` v2、离线 3 幕演示、数据驱动可读性控制面和 `F1..F6` 就绪门禁。本受控任务 `TASK-0214`（`REVIEW / V1`）负责完成最后一项 Layer 4 首屏 CLI 与包元数据修缮（关闭 `F7` 缺口），使仓库在合并并收尾后达到 `7/7 GREEN` 的 `v1.0.0` 冻结就绪状态。

针对 `REV-0009` 与 `REV-0010`（`REQUEST_CHANGES`）提出的全部 4 项发现已完成闭环修复与全量重验：
- `RF-001`：`TaskListReport.to_text()` 使用 `id_tok = e.task_id.rjust(id_w)` 将宽度补齐放在较短 ID 之前，既保持混排（如 `TASK-9999` 与 `TASK-10000`）时状态/分支/目标列严格对齐，又保留冻结规范要求的字面 `TASK-XXXX [STATE]` 单空格契约，并在 `tests/unit/test_task_list.py` 增加字面断言。
- `RF-002`：`_dw()` 将 Unicode 组合音标及零宽格式符（`unicodedata.combining(c)` 或分类 `Mn`/`Me`/`Cf`）计宽 `0`，修复分解字符分支名（如 `cafe` + `U+0301`）导致的 `goal` 列偏移，并补充 `tests/unit/test_task_list.py` 回归测试。
- `RF-003`：在本文件证据与推荐结论中严格区分 `src.aiflow` 核心包行覆盖率（`93.86%`，`13,794/14,696`）、`src.aiflow` 核心包分支覆盖率（`85.19%`，`>= 85%` 阈值）与核心综合覆盖率（`92%`）。
- `RF-004`：在本文件未验证场景中据实说明 6 个 Node/npm 固定材料集成测试在 `tests/unit/node_helpers.py:321` 仅支持 Windows 且依赖 `AIFLOW_NODE_TEST_MATERIALS`（本地未提供材料及 Ubuntu CI 均会跳过），仅 1 个冒号文件名用例在 Ubuntu Linux CI 上执行。

## 代码地图

共改动白名单内的 11 个文件（`+489 / -64` 行），另含追加式任务账本 `.ai/tasks/TASK-0214/**`（不含忽略的 `logs/`）：

- 受控源码与包配置（4 个文件）：
  - `src/aiflow/cli.py`：生命周期排序的 `_CMD_TABLE`、4 分组 `RawDescriptionHelpFormatter` `epilog`（保留根描述 `Auditable AI code collaboration CLI`）、8 个 `_INIT_TABLE` 子命令的单行 `help` 描述。
  - `src/aiflow/advisory_service.py`：终态 `MERGED` 短路分支（仅当 `current_state == "MERGED"`、`not missing_conditions` 且 `gate_err is None`）、仅读取最新 `merge_recorded` 事件非空 `merge_commit`、`format_advisory_text()` 历史标签 `Gate: HISTORICAL (terminal MERGED)`。
  - `src/aiflow/status_service.py`：仅读取最新 `merge_recorded` 事件非空 `merge_commit`、`StatusSummary.to_text()` 历史新鲜度注记与可选 `Merge commit: <sha>`、`TaskListReport.to_text()` 按显示宽度（含变长 ID 对齐、CJK 双宽及组合音标/零宽字符 0 宽）对齐列宽并对过长 `goal` 单行截断（保留完整 branch）。
  - `pyproject.toml`：`readme = "README.md"`、`keywords`、`classifiers`、`[project.urls]`（`Homepage`、`Repository`、`Changelog`），保留 `version = "0.5.1"`、`license = "MIT"`、`license-files = ["LICENSE"]` 与 `addopts = "-ra"`。
- 直接耦合的回归测试（7 个文件）：
  - `tests/unit/test_cli.py`：分组 `--help`、`classify` 先于 `close`、`init --help` 全部 8 项非空单行描述。
  - `tests/integration/test_advise_command.py`：分支合并删除后终态 `MERGED` 的 `advise` 文本与 JSON 契约测试、空 `merge_commit` 测试、`gate_err` 保留 `NOT_EVALUATED` 测试及非空 `missing_conditions` 端到端测试。
  - `tests/integration/test_status_command.py`：`MERGED` 状态历史注记、非空与空 `merge_commit` 渲染、以及 `StatusSummary.to_dict()` JSON 键集合不变性测试。
  - `tests/integration/test_list_command.py`：多行状态列对齐、`goal` 单行截断与 JSON 保留完整 `goal` 测试。
  - `tests/unit/test_task_list.py`：同步更新列对齐后 `[MERGED]` 的文本间距断言，并新增变长 ID（`TASK-9999`/`TASK-10000`）、组合音标分支（`cafe`+`U+0301`）与中文分支列对齐单测。
  - `tests/integration/test_showcase_dashboard.py`：启用 `F7 == PASS` 强断言，并在 `F1.details["zero_inflight_tasks"]` 为 `False` 时按实校验 `F1`/`F2` 与 6 项 F2 静态检查（`zero_inflight_tasks` 为 `True` 时强制 `F2 == PASS`），保持 `evaluate_readiness.py` 门禁完全不弱化。
  - `tests/integration/test_showcase_demo.py`：为子进程显式传递 `PYTHONUTF8=1` 修复 Windows 受限校验子进程默认编码下的管道解码错误。

## 语义变更

1. **CLI 帮助文案（无命令增删）**：`aiflow --help` 命令按生命周期排序并展示 4 个分组，`aiflow init --help` 为 8 个子命令补齐 ≤80 列的单行帮助描述；根描述与所有 CLI 参数/退出码语义不变。
2. **终态 `MERGED` 的 `advise` 行为**：仅在 `current_state == "MERGED"`、`not missing_conditions` 且 `gate_err is None` 时，不再针对已删除功能分支误报 `stop_out_of_scope` 或 `Gate: REJECT`，而是返回单一 `[ADV-001] continue_mechanical (merged)` 并渲染 `Gate: HISTORICAL (terminal MERGED)`；当 `gate_err is not None` 或 `missing_conditions` 非空时保留既有异常/条件与 Gate 状态；`--format json` 顶层契约和 `native_constraints` 保持不变。
3. **终态 `MERGED` 的 `status` 与 `list` 文本渲染**：`status` 文本在新鲜度行附加 `(historical — task MERGED)`，仅在最新 `merge_recorded` 含非空 `merge_commit` 时输出 `Merge commit: <sha>`；`list` 文本按终端显示单元对齐 ID/状态/分支列并对过长 `goal` 截断显示；两者 `--format json` 契约均完全不变。
4. **包元数据**：`pyproject.toml` 关联 `README.md` 与 `keywords`/`classifiers`/`[project.urls]`，不改 `version`、`license`、`license-files`、`uv.lock` 或 pytest `addopts`。

## 风险

- **风险 1（JSON 契约漂移或异常静默）**：修改 `advisory_service.py` / `status_service.py` 可能无意吞掉 `gate_err`、`missing_conditions` 或改动 JSON 键集合。**缓解**：短路条件显式要求 `not s.missing_conditions and gate_err is None`，仅取最新 `merge_recorded` 事件避免回退到陈旧历史值，并由回归测试覆盖全部边界与 JSON 键集合断言。
- **风险 2（包元数据破坏 wheel 构建或锁文件校验）**：PEP 639 环境下 `License :: OSI Approved :: MIT License` 与 `license = "MIT"` 冲突。**缓解**：不添加重复 License classifier，并已实测 `uv lock --check` 与 `python -m build --wheel --no-isolation` 通过。
- **风险 3（测试宽容度弱化就绪门禁）**：`test_showcase_dashboard.py` 在 `zero_inflight_tasks == False` 分支允许按实校验 `F2`。**缓解**：`examples/showcase/evaluate_readiness.py` 零改动，6 项 F2 静态子检查始终强制为 `True`，且 `zero_inflight_tasks == True` 时强制 `F2 == PASS`。

## 证据

### 已验证命令与结果（针对提交 `0e54e4e4fb1326d2c6857e37090239d84c1ff640`）

- **完整 AI Flow V1 校验**（`python -m aiflow verify TASK-0214 --actor delivery-author`，见 `.ai/tasks/TASK-0214/evidence.json`）：**10/10 必需检查全部 `passed`**（`conclusion: "passed"`）：
  - `contract` (`aiflow validate TASK-0214`): passed (0)
  - `scope` (`aiflow scope TASK-0214`): passed (0)
  - `ruff_check` (`ruff check .`): passed (0)
  - `ruff_format_check` (`ruff format --check .`): passed (0)
  - `smoke` (`aiflow --help`): passed (0)
  - `unit_tests` / `regression_tests` / `coverage_xml`: **1,218 passed, 7 skipped** in 1276.33s；`coverage.xml` 中 `src.aiflow` 核心包记录核心行覆盖率 **93.86%**（`13,794/14,696`）、核心分支覆盖率 **85.19%**（通过 `>= 85%` 阈值），核心综合覆盖率 **92%**（`14,696` 语句、`902` 缺失、`4,430` 分支、`596` 部分覆盖）
  - `mypy` (`mypy --strict`): passed (`0 issues in 66 source files`)
  - `diff_coverage`: **98%**（`81/82` 行；`cli.py` 100%，`status_service.py` 100%，`advisory_service.py` 97.3%，远高于 `>= 90%` 阈值）
- **额外本地检查**：
  - `uv lock --check`: passed (`Resolved 37 packages in 1ms`)
  - `git diff --check origin/main..HEAD`: passed (0)
  - `python examples/showcase/evaluate_readiness.py --format json`: `F2..F7` 全部 `PASS`（含 `F7` 6/6 项 ergonomics 子检查全 `true`），仅 `F1` 因 `TASK-0214` 尚未收尾呈 `1 active tasks`（合并并收尾后即达 `7/7 GREEN`）
  - `python -m build --wheel --no-isolation`: 已在本次 `pyproject.toml` 改动后验证 wheel 与 PEP 639 元数据（`License-Expression: MIT`、`License-File: LICENSE`、`README.md` 正文嵌入）构建成功

### 未验证场景

- **6 个外部固定材料 Node/npm 集成测试**（`tests/integration/test_node_verification.py:522,596`）：其测试夹具（`tests/unit/node_helpers.py:321`）显式限定仅 Windows 主机且需提供 `AIFLOW_NODE_TEST_MATERIALS` 固定公开材料树；本地未挂载该外部材料树且 `ubuntu-latest` CI 亦会跳过，本次改动未触及 Node 验证模块。
- **1 个 Windows 冒号文件名单测**（`tests/unit/test_git_context.py:433`）：受 Windows 文件系统限制本地跳过，将在推送 PR 后由 `ubuntu-latest` CI `ai-quality-gate` 执行。
- **远端 `ubuntu-latest` `ai-quality-gate` 工作流**：需推送 PR 后由 GitHub Actions 执行并作为合入门禁。
- **合并收尾后的最终 `7/7 GREEN`**：需 PR #2 合并及后续独立收尾 PR 闭合 `TASK-0214` 后在干净 `main` 上运行 `evaluate_readiness.py --format json` 验证。

## 审核问题

1. `REV-0009` 与 `REV-0010` 提出的 `RF-001..RF-004` 是否已全部实质修复且无新引入缺陷？
2. 4 个受控文件与 7 个耦合测试的实现是否与冻结规范 `spec.md`（SHA-256 `c0a145b2...`）的 6 项验收条件逐条一致，且无越界改动？
3. `advisory_service.py`、`status_service.py`、`pyproject.toml` 与 `test_showcase_dashboard.py` 是否完整保留异常可见性、`--format json` 契约与所有既有门禁？

### 交付边界五项自检结论

1. **目标与关键假设是否清楚**：清楚。目标严格限定为 Wave 2A Layer 4（关闭 `F7`）及配套回归测试，已通过设计复审 `REV-0008 APPROVE` 冻结。
2. **是否已核实语言标准库与代码库既有复用机会**：已核实。复用了标准库 `argparse.RawDescriptionHelpFormatter`、`unicodedata`（`east_asian_width`、`combining`、`category`）及既有事件读取、状态摘要与建议结构，无新增第三方依赖。
3. **各修改模块是否存在更简单的直接实现**：无更简单且等价安全的实现。`MERGED` 历史分支以显式条件守卫最小改动嵌入既有流程，`_dw`/`_pad` 仅以 8 行标准库逻辑覆盖 ASCII/CJK/组合字符对齐。
4. **新增抽象、分支或配置项是否均有当前明确依据**：均有依据。每一处分支、列宽逻辑与元数据项均直接对应冻结规范条目 1-5、`F7` 6 项实测子检查或 V1 校验与独立审查发现的真实缺陷。
5. **是否只触及了任务范围边界内的文件**：是。`git diff --name-only origin/main..HEAD` 精确等于白名单内 11 个文件，另含任务账本 `.ai/tasks/TASK-0214/**`，`aiflow scope TASK-0214` 返回 `scope-valid`。

## 推荐结论

推荐 **APPROVE**。`REV-0009` / `REV-0010` 全部 4 项发现已关闭，全部 11 个白名单文件实现紧扣冻结规范，V1 全部 10/10 必需检查通过（1,218 passed、`src.aiflow` 核心行覆盖率 93.86%、核心分支覆盖率 85.19%、核心综合覆盖率 92%、变更覆盖率 98%、`mypy` 0 错），`F7` 6/6 子项全绿，未弱化任何既有门禁或 JSON 契约，可记录 `code` 批准并进入 `aiflow gate`。
