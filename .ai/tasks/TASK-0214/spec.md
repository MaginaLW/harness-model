# Task Specification

## 目标

完成 Wave 2A Layer 4 首屏 CLI 与包元数据修缮（关闭 v1.0.0 冻结评分卡最后一项缺口 `F7`）：

1. **`src/aiflow/cli.py`**：保持根说明 `DESCRIPTION = "Auditable AI code collaboration CLI"` 不变，按生命周期顺序重排 `_CMD_TABLE`（`start, facts, classify, freeze, answer, begin, sync, verify, approve, gate, close, escalate, resolve, list, status, advise, validate, scope`），以 `RawDescriptionHelpFormatter` 添加四分组（Lifecycle · Review & Governance · Read-Only Inspect · Cross-Repo Init）`epilog` 及 2 行快速开始提示；并为 `_INIT_TABLE` 全部 8 个 `init` 子命令（`inspect`、`preview`、`migration-plan`、`apply`、`render-python-policy`、`install`、`upgrade`、`uninstall`）补齐单行帮助描述。
2. **`src/aiflow/advisory_service.py`**：修复终态 `MERGED` 任务误报 `Gate: REJECT` 与假 `stop_out_of_scope`（要求切回已合并删除分支）的缺陷，同时保留异常与未决条件可见性：
   - 仅当 `s.current_state == "MERGED"`、`not s.missing_conditions` 且 `gate_err is None`（即 Gate 可正常求值而非缺失/报错）时，跳过活动分支/范围/失配噪声，仅输出 `[ADV-001] continue_mechanical (merged)`（若最新 `merge_recorded` 事件 payload 含非空字符串 `merge_commit`，在原因中附带短哈希；payload 为空时不附带）；
   - 若 `gate_err is not None`（`gate_passed is None`），必须继续保留 `gate_evaluation_unavailable` 与 `Gate: NOT_EVALUATED`；若 `missing_conditions` 非空（如存在未决条件），必须继续保留其建议项与原始 Gate 状态；
   - 在 `format_advisory_text()` 中，仅当 `lifecycle_state == "MERGED"`、`not missing_conditions` 且 `gate_passed is not None` 时渲染中性历史标签 `Gate: HISTORICAL (terminal MERGED)`（不假定 `HEAD` 必然与 `subject_commit` 不同）；其余场景保持原有 `NOT_EVALUATED` / `PASS` / `REJECT` 渲染；完整保留 `--format json` 顶层对象与 `native_constraints` 契约。
3. **`src/aiflow/status_service.py`**：在 `StatusSummary.to_text()` 中，当 `current_state == "MERGED"` 时在新鲜度行附加中性注记 ` (historical — task MERGED)`（不假定 `observed_head != subject_commit`），且仅当最新 `merge_recorded` 事件 payload 含非空字符串 `merge_commit` 时在 `State: MERGED` 后输出 `Merge commit: <sha>`（payload 为空时省略该行，兼容既有 `test_status_command.py` fixture）；严格保持 `StatusSummary.to_dict()` JSON 键集合与值完全不变。在 `TaskListReport.to_text()` 中保持 `<TASK-ID> [<STATE>]` 兼容性的同时对齐列宽并对过长 `goal` 做单行截断（`--format json` 保留完整 `goal`）。
4. **`pyproject.toml`**：将 `readme` 更新为 `"README.md"`，补充 `keywords`、`classifiers` 与 `[project.urls]`（`Homepage`、`Repository`、`Changelog`），严格保持 `version = "0.5.1"`、`license = "MIT"`、`license-files = ["LICENSE"]` 与 `[tool.pytest.ini_options] addopts = "-ra"` 不变。
5. **与受控改动直接耦合的回归测试**：在 `tests/unit/test_cli.py`、`tests/integration/test_advise_command.py`、`tests/integration/test_status_command.py`、`tests/integration/test_list_command.py`、`tests/unit/test_task_list.py` 补齐分组 `--help`、`init --help` 全 8 项描述、合并删分支后 `advise` 回归（含 `gate_err` 与非空 `missing_conditions` 边界）、`status` 空/非空 `merge_commit` 与 JSON 键集合不变性测试及 `list` 文本对齐测试（同步更新 `test_task_list.py` 的列对齐文本断言）；并在 `tests/integration/test_showcase_dashboard.py` 中（以受治理任务 `verify` 重试卡死为诱因）保持 `examples/showcase/evaluate_readiness.py` 门禁完全不弱化，仍严格校验 `F1` 全部 8 项核心引擎子项、`F2` 全部 6 项静态质量子项与 `F3`..`F7` 为 `PASS`，在 `F1.details.zero_inflight_tasks` 为 `true` 时强制 `F1` 与 `F2` 均为 `PASS`，仅在 `F1.details.zero_inflight_tasks` 为 `false`（即存在不完整任务目录、logs-only 任务目录或评估器计为活跃的任务，其中评估器排除处于 `APPROVED_FOR_MERGE` 的历史 `TASK-0028`）时按实校验 `F1 == "GAP"` 与 `F2 == ("PASS" if F2.details.latest_task_evidence_passed else "GAP")`；以及在 `tests/integration/test_showcase_demo.py` 中为子进程显式传入 `PYTHONUTF8=1` 修复 Windows 受限校验环境下 GBK 管道解码异常。

## 范围

- 受控源码与配置（4 个文件）：
  - `src/aiflow/cli.py`
  - `src/aiflow/advisory_service.py`
  - `src/aiflow/status_service.py`
  - `pyproject.toml`
- 与上述受控模块、`F7` 门禁及全量 V1 校验直接耦合的回归测试（7 个文件，满足不可放松的 `src/aiflow` `>= 90%` 变更覆盖率门禁与受治理 PR 全量验证兼容性；全部独立安全面文档/展示已于独立安全面 PR #292 交付，`CHANGELOG.md` 留待独立收尾 PR，沿用 `TASK-0209`/`TASK-0210`/`TASK-0211` 受控代码+耦合测试同 PR 惯例）：
  - `tests/unit/test_cli.py`
  - `tests/unit/test_task_list.py`
  - `tests/integration/test_advise_command.py`
  - `tests/integration/test_status_command.py`
  - `tests/integration/test_list_command.py`
  - `tests/integration/test_showcase_dashboard.py`
  - `tests/integration/test_showcase_demo.py`
- 任务账本：`.ai/tasks/TASK-0214/**`（不含忽略的 `logs/` 目录）。

## 非目标

- 不修改 `AGENTS.md`、`.ai/policy/**`、`.ai/schemas/**`、`.ai/templates/**`、`.github/**`、`tools/**`、`uv.lock`、`README.md`、`CHANGELOG.md`、`docs/**` 或 `examples/**`。
- 不新增任何 CLI 子命令（不加 `next`/`prep-*`/`demo`/`report`）。
- 不修改 `[tool.pytest.ini_options] addopts = "-ra"`（不引入 `-n auto`），不修改 `version` 或任何依赖项，不创建任何 Git tag。
- 不改变 `advise`/`status`/`list` 的 `--format json` 顶层 schema、键集合与字段语义。

## 验收条件

1. `python -m aiflow --help` 保留 `"Auditable AI code collaboration CLI"`、`classify` 排在 `close` 之前、展示 4 个命令分组；`python -m aiflow init --help` 为全部 8 个子命令输出非空单行说明。
2. 在功能分支合并并删除后对终态 `MERGED` 任务执行 `aiflow advise`：JSON 保持完整顶层对象与 `native_constraints`，且 `[(i["category"], i["condition"]) for i in payload["advice_items"]] == [("continue_mechanical", "merged")]`（零 `stop_out_of_scope`），文本输出 `Gate: HISTORICAL (terminal MERGED)` 而非 `Gate: REJECT`；且当 `gate_passed is None`（`gate_err`）或 `missing_conditions` 非空时仍保留对应错误/条件与非历史 Gate 标签。
3. 对 `MERGED` 任务执行 `aiflow status`：文本在新鲜度行标注 `(historical — task MERGED)`，仅在 `merge_recorded` 含非空 `merge_commit` 时输出 `Merge commit: <sha>`，且 `--format json` 键集合与既有契约完全一致；`aiflow list` 文本单行对齐且保留 `TASK-XXXX [STATE]`（JSON 保留完整 `goal`）。
4. `pyproject.toml` 关联 `readme = "README.md"` 及 `keywords`/`classifiers`/`[project.urls]`，`uv lock --check`、`test_cli.py`（含 `License-Expression` / `License-File`）、`test_verification_plan.py` 与 `test_clean_checkout.py` 全部通过。
5. `python examples/showcase/evaluate_readiness.py --format json` 的 `F7` 全部 6 项子检查为 `true`（`status == "PASS"`），且 `tests/integration/test_showcase_dashboard.py` 校验 `F3`..`F7` 为 `PASS`、`F1` 8 项核心子项与 `F2` 6 项静态质量子项全为 `true`，且 `F1["status"] == ("PASS" if F1["details"]["zero_inflight_tasks"] else "GAP")`、当 `F1["details"]["zero_inflight_tasks"]` 为 `true` 时强制 `F2["status"] == "PASS"`、当 `F1["details"]["zero_inflight_tasks"]` 为 `false`（以受治理任务 `verify` 重试为诱因，覆盖不完整任务目录、logs-only 任务目录或评估器计为活跃的任务，评估器排除处于 `APPROVED_FOR_MERGE` 的历史 `TASK-0028`）时校验 `F2["status"] == ("PASS" if F2["details"]["latest_task_evidence_passed"] else "GAP")`。
6. 完整 AI Flow `V1` 验证（10/10 必需检查，含全量 pytest、`>=85%` 核心分支覆盖率与 `>=90%` 变更覆盖率、`ruff check`、`ruff format --check`、`mypy`、`git diff --check`）、跨族独立设计/实现审查与 `aiflow gate` 全部通过。

## 禁止动作

- `deploy`、`delete`、`secret_export`、`paid_external_call`（禁用 `openai-api-mcp`）。
- 修改白名单外的任何文件、弱化门禁或覆盖率阈值、创建 Git tag 或绕过独立审查。
- 在任何受追踪文件或账本中写入本机路径、用户名、主机名、凭据或退役术语。

## 错误行为

- 若路由分级不是 `REVIEW / V1`，立即停止并上报阻塞。
- 若独立设计或实现审查未给出 `APPROVE` 或存在 `open` 的 `critical`/`high` 发现，保留发现并在允许范围内修复、重验、复审，不得忽略或降级。
- 若 `uv lock --check`、`validate`、`scope`、`verify` 或 `gate` 任一检查失败，拒绝推进或合并。

## 回滚

- 本任务改动完全可逆，且回滚**严禁删除或改写 `.ai/tasks/TASK-0214/**` 追加式任务账本**：
  - 合并前：仅对 11 个源码/配置/测试文件执行 `git checkout origin/main -- src/aiflow/cli.py src/aiflow/advisory_service.py src/aiflow/status_service.py pyproject.toml tests/unit/test_cli.py tests/unit/test_task_list.py tests/integration/test_advise_command.py tests/integration/test_status_command.py tests/integration/test_list_command.py tests/integration/test_showcase_dashboard.py tests/integration/test_showcase_demo.py` 恢复。
  - 合并后：在新受控任务中通过三方反向补丁（如 `git revert -m 1 --no-commit <MERGE-SHA>` 后立即保留当前 `HEAD` 下的 `.ai/tasks/TASK-0214/**` 不变并解决与当前分支后续提交的冲突）仅反向撤销 `TASK-0214` 合并提交在上述 11 个源码/配置/测试文件上引入的 diff，绝不覆盖后续对这些文件的独立提交，亦不删除或改写 `.ai/tasks/TASK-0214/**` 追加式账本或重写 Git 历史。
