# TASK-0211 · `0.5.1` 维护版本与发布前收口准备

## 目标

在基线 `8dc94c7e69825bcd9bfd162f982ff1ad9cb931cf`（分支 `codex/release-051-prep`）上完成 `0.5.1` 维护版本与发布前收口准备：将源码包版本及锁定元数据由 `0.5.0` 提升至 `0.5.1`（仅变更 `aiflow` 自身版本，不升级任何第三方依赖；`POLICY_VERSION` 保持 `2.6.0`、`BUNDLE_VERSION` 保持 `1.0`），同步更新对应版本断言测试、`CHANGELOG.md`（将 `## Unreleased` 中的 `TASK-0209`、`TASK-0210` 及本次 `TASK-0211` 仓内准备收口至 `## 0.5.1 - 2026-12-05`，保留空 `## Unreleased` 小节）、`README.md`、`docs/operations/maintenance-status.md` 与 `docs/operations/resource-bundle.md`，并在 OS 临时目录隔离完成 `0.5.1` wheel 构建与 `v0.5.0 -> v0.5.1` 跨版本升级演练。本任务仅完成仓库内发布准备，**严禁在本任务准备 PR 中创建 `v0.5.1` Git tag 或 GitHub Release**（经项目所有者授权的 tag 与 Release 发布将在本任务 PR 及 closeout PR 合入 `main` 后独立执行）。

## 范围

仅允许修改以下 10 个明确列举的路径（以及 `.ai/tasks/TASK-0211/**` 治理账本，不含 `logs/`；禁止使用 `**` 宽泛模式）：

1. `pyproject.toml`：`[project] version` 由 `"0.5.0"` 升至 `"0.5.1"`。
2. `uv.lock`：通过 `uv lock` 仅更新 `aiflow` 包版本号由 `"0.5.0"` 至 `"0.5.1"`（`+1/-1` 行），不更新任何第三方依赖版本或解析哈希。
3. `src/aiflow/__init__.py`：`__version__` 由 `"0.5.0"` 升至 `"0.5.1"`。
4. `src/aiflow/resource_bundle.py`：`CLI_VERSION` 由 `"0.5.0"` 升至 `"0.5.1"`（`POLICY_VERSION` 保持 `"2.6.0"`、`BUNDLE_VERSION` 保持 `"1.0"`）。
5. `tests/unit/test_cli.py`：将版本输出与元数据断言由 `"0.5.0"` 同步至 `"0.5.1"`。
6. `tests/unit/test_resource_bundle.py`：将测试夹具写入的 `pyproject.toml` 与 `__init__.py` 版本由 `"0.5.0"` 同步至 `"0.5.1"`。
7. `CHANGELOG.md`：保留空 `## Unreleased` 小节，将既有 `Unreleased` 条目（`TASK-0210`、`TASK-0209`、`tools/ci/resolve_task.py`）与本次 `TASK-0211` 版本准备记录归入 `## 0.5.1 - 2026-12-05`。
8. `README.md`：更新「当前状态」源码包版本由 `0.5.0` 为 `0.5.1`（注明仓内准备完成、尚未创建 `v0.5.1` tag 或 Release，保留历史 `[v0.5.0 Release]` 链接）。
9. `docs/operations/maintenance-status.md`：同步主线基线至 `8dc94c7e` 与源码包 `0.5.1` 仓内准备状态（注明 `v0.5.1` tag/Release 待合入后发布，保留历史 `v0.5.0`/`v0.4.0` 链接）。
10. `docs/operations/resource-bundle.md`：将资源包兼容 CLI 版本由 `0.5.0` 更新为 `0.5.1`（资源版本保持 `1.0`、Policy 保持 `2.6.0`）。

已有能力复用与 I/O 边界说明：
- 复用既有 `pyproject.toml`、`uv lock`、`aiflow.resource_bundle.CLI_VERSION` 与现有打包分发、CLI、文档链接测试，不新增额外脚本、配置项、抽象层或外部依赖。
- 所有本地校验与隔离 wheel 演练均在 OS 临时目录（`${TEMP_ROOT}`）及已有 `.venv` 内执行，严禁在受跟踪文件、账本或提交信息中写入本机绝对路径、用户名或主机名。

## 非目标

- **不在本任务准备 PR 中创建 `v0.5.1` Git tag、创建或发布 GitHub Release，或向 PyPI 等外部 package registry 发布包**。
- 不修改 `.ai/policy/*`、`.ai/schemas/*`、`.github/workflows/*`、5 份 `mutation_protocol.py` `REVIEWED_INPUT_SHA256` 哈希锁文件、除 `__init__.py` 与 `resource_bundle.py` 外的任何业务源码，也不修改任何历史任务目录或归档标签/分支。
- 不升级 `uv.lock` 中任何第三方依赖，不解除任何暂停路线（Stage B、私有回放 `TASK-0188`/`0173`、G 影子验收、Phase 3/4 或真实外仓接入）。

## 验收条件

1. `git diff origin/main..HEAD -- uv.lock` 仅反映 `aiflow` 自身版本 `0.5.0 -> 0.5.1` 变更（`+1/-1` 行），`uv lock --check` 与 `uv sync --locked --all-extras` 退出码均为 `0`。
2. `.\.venv\Scripts\python.exe -m aiflow --version` 输出 `aiflow 0.5.1`，`tests/unit/test_cli.py`、`tests/unit/test_resource_bundle.py`、`tests/integration/test_resource_bundle_distribution.py`、`tests/integration/test_agent_entry_files.py`、`tests/integration/test_list_command.py`、`tests/integration/test_github_workflow.py`、`tests/integration/test_acceptance_traceability.py` 与 `tests/unit/test_initialization_manage.py` 全部通过。
3. 在 OS 临时隔离目录完成真实用户路径演练：构建 `aiflow-0.5.1-py3-none-any.whl` 与 `sdist`，在临时 Git 仓库先以 `v0.5.0` wheel 执行 `aiflow init install --with-agents --with-ci`，再切换 `0.5.1` wheel 执行 `aiflow init upgrade --dry-run` 与 `aiflow init upgrade` 并核实 `init inspect`、`aiflow --version` 及 `init uninstall --purge-history` 通过。
4. `ruff check .`、`ruff format --check .`、`mypy` 与 `git diff --check origin/main..HEAD` 零报错通过；全仓无新增相对 Markdown 死链，无本机路径/用户名/主机名泄露。
5. 独立设计与实现审核均为 `APPROVE`，全量 V1 验证 `aiflow verify TASK-0211 --actor release051-author` 全部 10 项检查通过（`core` 分支覆盖率 >= 85%、diff coverage >= 90%），`aiflow validate TASK-0211`、`aiflow scope TASK-0211` 与 `aiflow gate TASK-0211 --format json`（`"passed": true`）通过，PR 经 `ai-quality-gate` 全绿后以 merge commit 合入 `main`。

## 禁止动作

- **严禁在本任务准备 PR 实施过程中创建 `v0.5.1` tag 或 GitHub Release**，严禁向外部 package registry 发布，严禁执行 `deploy`、`delete`、`secret_export` 或 `paid_external_call`（包括严禁自动调用 `openai-api-mcp`）。
- 严禁修改 `.ai/policy/*`、`.ai/schemas/*`、`.github/workflows/*`、5 份 `REVIEWED_INPUT_SHA256` 哈希锁文件、`archive/*`、`pilot/*`、保留工作树或历史锚点任务。
- 严禁升级或变更 `uv.lock` 中第三方依赖，严禁提交 `.ai/tasks/TASK-0211/logs/`，严禁使用 squash/rebase 合并或强推。

## 错误行为

- 若 `aiflow classify TASK-0211` 偏离预期路由/验证级别（`REVIEW / V1`），或 `uv lock` 修改了除 `aiflow` 版本外的任何包，立即停止并在修正前不得推进。
- 若 `v0.5.0 -> v0.5.1` 隔离 wheel 升级演练暴露回归或打包清单不一致，立即中止版本准备并拆分修复任务。
- 若存在超出上述 10 个范围文件的未授权修改、敏感路径泄露、相对链接断裂、CI 检查失败或独立审核返回 `REQUEST_CHANGES`，立即拒绝放行并定位修复。

## 回滚

- 若在 PR 合入前中止本任务，可通过撤销本地工作区修改并切回 `main`（不提交任何变更）完全恢复；若已在 `main` 产生提交，可通过遵循治理规则的反向提交恢复，不改写或强推已公开历史。
