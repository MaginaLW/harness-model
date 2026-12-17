# Task Specification — TASK-0222

## 目标

将 `aiflow` 源码发布基线由 `0.6.0` 升级至 `0.6.1`（收敛纳入 `TASK-0220` Codex 切档首次快照保留与跨层诊断，以及 `TASK-0221` 未启动验证漂移检测原语与 `REC-12`，同步 `pyproject.toml`、`uv.lock`、`src/aiflow/__init__.py`、`src/aiflow/resource_bundle.py`、`tests/unit/test_cli.py`、`tests/unit/test_resource_bundle.py`、`examples/showcase/build_dashboard.py`、`CHANGELOG.md` 与 `README.md`），保持 `POLICY_VERSION = "2.6.0"`、`BUNDLE_VERSION = "1.0"`、`Development Status :: 4 - Beta` 与全部第三方依赖不变；本任务不创建或推送 Git tag 及 GitHub Release（留待合入后由 Project Owner 执行）。

## 范围

- 允许修改的文件（仅限于 `task.yaml` 中的 `allowed_scope`）：
  - `pyproject.toml`：将 `[project].version` 由 `"0.6.0"` 更新为 `"0.6.1"`，保留 `Development Status :: 4 - Beta` 及全部依赖与其他字段不变。
  - `uv.lock`：通过 `uv lock` 同步本地 `aiflow` 包版本号由 `"0.6.0"` 更新为 `"0.6.1"`，确保第三方依赖零变更。
  - `src/aiflow/__init__.py`：将 `__version__` 由 `"0.6.0"` 更新为 `"0.6.1"`。
  - `src/aiflow/resource_bundle.py`：将 `CLI_VERSION` 由 `"0.6.0"` 更新为 `"0.6.1"`，保持 `POLICY_VERSION = "2.6.0"`、`BUNDLE_VERSION = "1.0"` 不变。
  - `tests/unit/test_cli.py`：将版本契约断言由 `"0.6.0"` 更新为 `"0.6.1"`。
  - `tests/unit/test_resource_bundle.py`：将版本一致性测试夹具由 `"0.6.0"` 更新为 `"0.6.1"`。
  - `examples/showcase/build_dashboard.py`：将第 80 行 `latest_tag` 回退值由 `"v0.6.0"` 更新为 `"v0.6.1"`；保留第 514 行历史基线标签 `"3/7 (v0.5.1 pre-showcase baseline)"` 不变。
  - `CHANGELOG.md`：保留空的 `## Unreleased` 标题，新增 `## 0.6.1 - 2026-12-17` 区块，追加 `TASK-0222` 版本基线升级记录并将原 `## Unreleased` 中的 `TASK-0221`（PR #313 / #314、Issue #293）与 `TASK-0220`（PR #310 / #311）两条条目原样移入；完整保留 `## 0.6.0 - 2026-12-12` 及更早历史记录不变。
  - `README.md`：将首屏状态表（第 9 行）中的 `v0.6.0` 更新为 `v0.6.1`、`29.4K` 更新为 `30.8K`、`1,253+` 更新为 `1,290+`、`219` tasks · `307+` PRs 更新为 through `TASK-0222` · `295+` merged PRs（经本地 Git 历史核实含 216 个历史 task.yaml ID、连同本任务共 217 个且最高编号为 `TASK-0222`；经 `4a018abe` 一父合并历史核实为 295 笔 PR 合并，不含共用编号的 Issue）；在第 11 行 Primary receipts 队首补入 `TASK-0221` V1 evidence 链接；将第 62 行离线演示标题中的 `v0.6.0` 更新为 `v0.6.1`。

## 非目标

- 不创建、不推送 `v0.6.1` Git tag，也不发布 GitHub Release（均属 Owner-only 交付动作，合入 `main` 后由 Project Owner 执行）。
- 不修改 `POLICY_VERSION`（`2.6.0`）、`BUNDLE_VERSION`（`1.0`）、`Development Status :: 4 - Beta`、任何第三方依赖版本、`.ai/policy/*` 或 `.ai/bootstrap-mode.yaml`。
- 不修改任何历史任务账本（如 `.ai/tasks/TASK-0028`、`.ai/tasks/TASK-0219`、`.ai/tasks/TASK-0220`、`.ai/tasks/TASK-0221`）或历史版本记录。

## 验收条件

1. `uv run --locked python -m aiflow --version` 输出精确为 `aiflow 0.6.1`。
2. `git diff uv.lock` 仅包含 `aiflow` 包版本号 `0.6.0 -> 0.6.1` 变更（`+1/-1`），第三方依赖零变更，且 `uv lock --check` 通过。
3. 全仓活跃版本常量（`pyproject.toml`、`__version__`、`CLI_VERSION`、`README.md`、`build_dashboard.py` 回退标签）一致为 `0.6.1`，且 `CHANGELOG.md` 保留空 `## Unreleased` 与完整 `## 0.6.1 - 2026-12-17` / `## 0.6.0 - 2026-12-12` 区块。
4. `uv run --locked python -m aiflow verify TASK-0222 --actor implementer`（V1 全量验证 10/10，含全量测试、≥85% 总/分支覆盖率、≥90% diff 覆盖率、`mypy --strict`、Ruff、`git diff --check`）全部通过。
5. `uv run --locked python -m aiflow gate TASK-0222` 通过。

## 禁止动作

- 禁止创建或推送任何 Git tag（`v0.6.1` 等）或调用 GitHub Release 发布接口。
- 禁止修改 `allowed_scope` 之外的任何文件或历史任务账本。
- 禁止修改第三方依赖版本、弱化 CI 门禁、跳过独立审查或发起付费外部 API 调用。

## 错误行为

- 若 `uv lock` 引起任何第三方依赖变动，必须拒绝并修正，不得提交非预期的锁文件漂移。
- 若发现遗漏的版本断言导致测试失败且位于 `allowed_scope` 之外，必须按 AI Flow 流程 `escalate` 扩大范围并重新冻结规格。

## 回滚

- 本任务仅限分支 `codex/release-v0.6.1` 内的版本元数据与文档更新，无外部副作用。
- 合入前可直接丢弃分支或 `git revert`；合入 `main` 后可通过单个 `git revert -m 1 <merge_commit>` 完整恢复至 `0.6.0`。
