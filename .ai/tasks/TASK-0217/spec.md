# Task Specification — TASK-0217

## 目标

将 `aiflow` 源码发布基线由 `0.5.1` 升级至 `0.5.2`（同步 `pyproject.toml`、`uv.lock`、`src/aiflow/__init__.py`、`src/aiflow/resource_bundle.py`、`tests/unit/test_cli.py`、`tests/unit/test_resource_bundle.py`、`examples/showcase/build_dashboard.py`、`CHANGELOG.md` 与 `README.md`），保持 `POLICY_VERSION = "2.6.0"`、`BUNDLE_VERSION = "1.0"` 与全部第三方依赖不变；本 PR 不创建或推送 Git tag 及 GitHub Release（留待合入后由 Project Owner 执行）。

## 范围

- 允许修改的文件（仅限于 `task.yaml` 中的 `allowed_scope`）：
  - `pyproject.toml`：将 `[project].version` 由 `"0.5.1"` 更新为 `"0.5.2"`，其余字段与依赖不变。
  - `uv.lock`：通过 `uv lock` 同步本地 `aiflow` 包版本号由 `"0.5.1"` 更新为 `"0.5.2"`，确保第三方依赖零变更。
  - `src/aiflow/__init__.py`：将 `__version__` 由 `"0.5.1"` 更新为 `"0.5.2"`。
  - `src/aiflow/resource_bundle.py`：将 `CLI_VERSION` 由 `"0.5.1"` 更新为 `"0.5.2"`，保持 `POLICY_VERSION = "2.6.0"`、`BUNDLE_VERSION = "1.0"` 不变。
  - `tests/unit/test_cli.py`：将版本契约断言由 `"0.5.1"` 更新为 `"0.5.2"`。
  - `tests/unit/test_resource_bundle.py`：将版本一致性测试夹具由 `"0.5.1"` 更新为 `"0.5.2"`。
  - `examples/showcase/build_dashboard.py`：将第 80 行 `latest_tag` 回退值由 `"v0.5.1"` 更新为 `"v0.5.2"`；保留第 514 行历史基线标签 `"3/7 (v0.5.1 pre-showcase baseline)"` 不变。
  - `CHANGELOG.md`：保留空的 `## Unreleased` 标题，新增 `## 0.5.2 - 2026-12-11` 区块，汇总原 `Unreleased` 条目（`TASK-0212`~`TASK-0216` 及相关 PR）并追加 `TASK-0217` 版本升级记录；完整保留 `## 0.5.1 - 2026-12-05` 及更早历史记录不变。
  - `README.md`：将首屏状态表（第 9 行）与离线演示标题（第 62 行）中的 `v0.5.1` 更新为 `v0.5.2`，并更新任务/PR 计数。

## 非目标

- 不创建、不推送 `v0.5.2` Git tag，也不发布 GitHub Release（均属 Owner-only 交付动作，合入 `main` 后由 Project Owner 执行）。
- 不修改 `POLICY_VERSION`（`2.6.0`）、`BUNDLE_VERSION`（`1.0`）、任何第三方依赖版本或 `.ai/policy/*`。
- 不修改任何历史任务账本（如 `.ai/tasks/TASK-0028`、`.ai/tasks/TASK-0211`、`.ai/tasks/TASK-0214`）或历史验证记录（`docs/operations/recovery.md`）。

## 验收条件

1. `uv run --locked python -m aiflow --version` 输出精确为 `aiflow 0.5.2`。
2. `git diff uv.lock` 仅包含 `aiflow` 包版本号 `0.5.1 -> 0.5.2` 变更，第三方依赖零变更，且 `uv lock --check` 通过。
3. 全仓活跃版本常量（`pyproject.toml`、`__version__`、`CLI_VERSION`、`README.md`、`build_dashboard.py` 回退标签）一致为 `0.5.2`，且 `CHANGELOG.md` 保留空 `## Unreleased` 与完整 `## 0.5.2 - 2026-12-11` / `## 0.5.1 - 2026-12-05` 区块。
4. `uv run --locked python -m aiflow verify TASK-0217 --actor implementer`（V1 全量验证 10/10，含全量测试、≥85% 总/分支覆盖率、≥90% diff 覆盖率、`mypy --strict`、Ruff、`git diff --check`）全部通过。
5. `uv run --locked python -m aiflow gate TASK-0217` 通过。

## 禁止动作

- 禁止创建或推送任何 Git tag（`v0.5.2` 等）或调用 GitHub Release 发布接口。
- 禁止修改 `allowed_scope` 之外的任何文件或历史任务账本。
- 禁止修改第三方依赖版本、弱化 CI 门禁或跳过独立审查。

## 错误行为

- 若 `uv lock` 引起任何第三方依赖变动，必须拒绝并修正，不得提交非预期的锁文件漂移。
- 若发现遗漏的版本断言导致测试失败且位于 `allowed_scope` 之外，必须按 AI Flow 流程 `escalate` 扩大范围并重新冻结规格。

## 回滚

- 本任务仅限分支 `codex/release-v0.5.2` 内的版本元数据与文档更新，无外部副作用。
- 合入前可直接丢弃分支或 `git revert`；合入 `main` 后可通过单个 `git revert -m 1 <merge_commit>` 完整恢复至 `0.5.1`。
