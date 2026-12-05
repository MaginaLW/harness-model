# Review Package

## 审核目标

裁决 `TASK-0211`（分支 `codex/release-051-prep`，subject commit `dd314b7b4ab58df7747e970d2c0b6613515e24af`，base commit `8dc94c7e69825bcd9bfd162f982ff1ad9cb931cf`）的 `0.5.1` 维护版本发布前准备实现是否满足冻结规格 [spec.md](spec.md) 与 Policy `2.6.0` 的 `REVIEW / V1` 要求并可授予 `code` 批准。

## 背景

`v0.5.0` 发布于仓库 80% 精简（`TASK-0209` / PR #273）与锚点/CI 纯增路由修复（`TASK-0210` / PR #276）之前，`CHANGELOG.md` 的 `## Unreleased` 已累积多项主线交付。`TASK-0211` 在干净基线 `8dc94c7e` 上完成 `0.5.0 -> 0.5.1` 的仓内版本元数据、锁文件、版本契约单测及文档同步，并在 OS 临时目录隔离完成 `v0.5.0 -> v0.5.1` wheel 跨版本升级演练。依冻结规格，本 PR 不创建 `v0.5.1` Git tag 或 GitHub Release。

## 代码地图

仅修改 `allowed_scope` 列举的 10 个文件（10 files changed, +14 / -11 lines）：

1. `pyproject.toml`（L7）：`version = "0.5.0"` → `"0.5.1"`。
2. `src/aiflow/__init__.py`（L3）：`__version__ = "0.5.0"` → `"0.5.1"`。
3. `src/aiflow/resource_bundle.py`（L53）：`CLI_VERSION = "0.5.0"` → `"0.5.1"`（`POLICY_VERSION` 保持 `"2.6.0"`、`BUNDLE_VERSION` 保持 `"1.0"`）。
4. `uv.lock`（L11）：`uv lock` 仅更新 `aiflow` 版本 `"0.5.0"` → `"0.5.1"`（`+1/-1` 行，零第三方包变更）。
5. `tests/unit/test_cli.py`（L23–L24）：版本断言 `"0.5.0"` → `"0.5.1"`。
6. `tests/unit/test_resource_bundle.py`（L270–L271）：夹具版本 `"0.5.0"` → `"0.5.1"`。
7. `CHANGELOG.md`（L5–L10）：保留空 `## Unreleased` 小节，将 `TASK-0211`、`TASK-0210`、`TASK-0209` 及 `resolve_task.py` 条目归入 `## 0.5.1 - 2026-12-05`。
8. `README.md`（L14）：「当前状态」源码包版本更新为 `0.5.1`（注明仓内准备完成、尚未创建 tag/Release，保留历史 `[v0.5.0 Release]` 链接）。
9. `docs/operations/maintenance-status.md`（L11）：更新主线基线指针 `8dc94c7e` 与 `0.5.1` 仓内准备状态（保留历史 `v0.5.0`/`v0.4.0` 链接）。
10. `docs/operations/resource-bundle.md`（L3）：资源包兼容 CLI 版本由 `0.5.0` 更新为 `0.5.1`。

## 语义变更

- 仅更新软件与打包分发版本标识 `0.5.0 -> 0.5.1`；所有业务治理逻辑、Policy `2.6.0`、Schema `1.0`、CI 工作流及 5 份 `REVIEWED_INPUT_SHA256` 哈希锁文件均保持原样。
- 未新增抽象、未新增分支标志位、未引入新依赖或外部 I/O 路径。

## 风险

- **版本同步遗漏风险**：已通过全量检索 `0.5.0` 确认无遗漏的非历史版本引用，并通过打包测试及 `v0.5.0 -> v0.5.1` 真实 wheel 升级演练验证资源清单一致性（`cli_version: "0.5.1"`、`manifest_sha256: 04237b854ab464ef451ed0fe5309b5b0e7737cba19b9c1c7f9129e1a396a65da`）。
- **锁文件漂移风险**：已核对 `git diff -- uv.lock` 严格为 `+1/-1` 行且 `uv lock --check` 退出码 `0`。
- **尚未覆盖的场景**：Linux/Ubuntu 远端 `ai-quality-gate` 将在推送开 PR 后执行；`v0.5.1` annotated tag 与 GitHub Release 待 PR 及 closeout PR 合入 `main` 后在所有者授权下独立执行。

## 证据

- **已验证结果（本地全量 V1 验证 `aiflow verify TASK-0211 --actor release051-author`）**：`conclusion: "passed"`，10/10 必需检查全部通过（`contract`、`scope`、`ruff_check`、`ruff_format_check`、`smoke`、`unit_tests`、`regression_tests`、`mypy`、`coverage_xml`、`diff_coverage`），`pytest` `1195 passed, 7 skipped`（4+2 项 Node 材料环境变量跳过 + 1 项 Windows 冒号文件名跳过），核心域总分支覆盖率 `92%`（>= 85%），diff coverage `100%`（>= 90%）。
- **已验证真实用户路径（`${TEMP_ROOT}` 隔离 wheel 演练）**：构建 `aiflow-0.5.1-py3-none-any.whl` 与 `sdist`，在临时 Git 仓库先用 `v0.5.0` wheel 执行 `aiflow init install --with-agents --with-ci` + `init inspect`，切换 `0.5.1` wheel 后验证 `aiflow --version == "aiflow 0.5.1"`、`init upgrade --dry-run`（`status: "ready"`）、`init upgrade`（`status: "upgraded"`，保留 `.ai/repository-id`）、`init inspect`（`status: "complete"`）与 `init uninstall --purge-history`（`status: "uninstalled"`）全部通过。
- **已验证定向快速检查**：`uv lock --check`、`ruff check .`、`ruff format --check .`（252 文件）、`mypy`（66 文件）、`git diff --check origin/main..HEAD` 及 63 项定向测试均通过。
- **未验证项**：远端 Ubuntu `ai-quality-gate`（开 PR 后触发）及 Node 私有材料集成用例（需 `AIFLOW_NODE_TEST_MATERIALS`）。

## 审核问题

1. subject commit `dd314b7b4ab58df7747e970d2c0b6613515e24af` 是否严格限定在 `TASK-0211` 规格声明的 10 个文件内，且未触及任何 Policy、Schema、CI 工作流或 `REVIEWED_INPUT_SHA256` 锁文件？
2. `uv.lock`、`evidence.json`（10/10 V1 passed、92% 核心分支覆盖率、100% diff coverage）与隔离 wheel 升级演练结果是否完整支持授予 `code` 批准？

### 交付边界五项自检结论

1. **目标与关键假设**：清楚；仅完成 `0.5.1` 仓内准备与验证，不在此 PR 中打 tag 或发布 Release。
2. **标准库与既有复用**：直接复用现有 `pyproject.toml`、`uv lock`、`aiflow.resource_bundle.CLI_VERSION` 与既有测试集，零重复造轮。
3. **更简直接实现**：当前 10 文件最小变更已是最简直接方案（`+14/-11` 行）。
4. **新增抽象/分支/配置**：零新增抽象、分支或配置项。
5. **范围边界**：严格限定在 10 个范围文件与 `.ai/tasks/TASK-0211/**` 账本（不含 `logs/`）；`S/Q/U/H` 汇总将在整个发布任务收尾时随最终报告给出。

## 推荐结论

`APPROVE`：全部变更严格符合冻结规格、范围与质量门槛，无未解决风险或越界修改。
