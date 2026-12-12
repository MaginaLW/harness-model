# Review Package

## 审核目标

对 `TASK-0219`（分支 `codex/release-v0.6.0`，基准 `a82a923421588b9cb3404352e470e10d5a5200cb`，实现提交 `dabc7b42657dff6c2dc580c11de29577cc027745`）的 `0.5.2 -> 0.6.0` 版本基线升级实施最终实现审查（`REV-0002`），确认严格满足已冻结规范 `spec.md`（SHA-256 `3e9215473a54c1f36634fda02fbf7d4e2d4c60ac2667a753d39052736679fba4`，设计审查 `REV-0001 APPROVE`），并可进入 `code` 批准与 `aiflow gate`。

## 背景

依据 Project Owner 确认的方案 B，将包含 `TASK-0218`（`aiflow codex activate` / `rollback` 仓库级受控激活与原子回滚）及配套文档更新（PR #306 / PR #307）的源码基线升至 `0.6.0`；本任务仅完成源码/元数据/锁文件/文档升级，不创建或推送 Git tag 及 GitHub Release（留待合入后由 Project Owner 执行）。

## 代码地图

改动严格限定在 `TASK-0219` 白名单内的 9 个文件（另含追加式任务账本 `.ai/tasks/TASK-0219/**`，不含忽略的 `logs/`）：
- `pyproject.toml`、`uv.lock`（仅 `aiflow` 包 `+1/-1` 变更，第三方依赖零变动）
- `src/aiflow/__init__.py`（`__version__ = "0.6.0"`）、`src/aiflow/resource_bundle.py`（`CLI_VERSION = "0.6.0"`，`POLICY_VERSION = "2.6.0"` 与 `BUNDLE_VERSION = "1.0"` 不变）
- `tests/unit/test_cli.py`、`tests/unit/test_resource_bundle.py`（版本断言与夹具同步至 `0.6.0`）
- `examples/showcase/build_dashboard.py`（仅第 80 行 `latest_tag` 回退值更新为 `"v0.6.0"`；第 514 行历史基线标签保留不变）
- `CHANGELOG.md`（保留空 `## Unreleased`，新增 `## 0.6.0 - 2026-12-12` 汇总 `TASK-0218` 与 `TASK-0219`，完整保留 `## 0.5.2 - 2026-12-11` 及更早历史）、`README.md`（首屏状态表与演示标题同步 `v0.6.0`，`219` tasks · `307+` PRs）

## 语义变更

1. `aiflow --version` 输出 `aiflow 0.6.0`，源码包、运行期 `__version__` 与 `CLI_VERSION` 一致为 `0.6.0`。
2. `POLICY_VERSION`（`2.6.0`）、`BUNDLE_VERSION`（`1.0`）与全部第三方依赖保持不变。
3. 未创建或推送任何 Git tag 或 GitHub Release。

## 风险

- **风险 1（锁文件漂移）**：**缓解**：`git diff uv.lock` 实证仅含 `aiflow` 版本行 `+1/-1`，`uv lock --check` 通过。
- **风险 2（误改历史版本记录）**：**缓解**：`REV-0002` 独立核查确认 `CHANGELOG.md` `0.5.2`/`0.5.1` 区块、`build_dashboard.py:514`、`TASK-0217` 与 `TASK-0211` 均原样保留。

## 证据

### 已验证命令与结果（针对提交 `dabc7b42657dff6c2dc580c11de29577cc027745`）

- **完整 AI Flow V1 校验**（`uv run --locked python -m aiflow verify TASK-0219 --actor implementer`，见 `.ai/tasks/TASK-0219/evidence.json`）：**10/10 必需检查全部 `passed`**（`evidence_sha256: 07b45a16b7d917782430a409afe0a6626814d5d3baa1f5fc19a7850e3f6015d3`）：
  - `contract` / `scope` / `ruff_check` / `ruff_format_check` / `smoke` / `mypy`: 全部 passed (0)
  - `unit_tests` / `regression_tests` / `coverage_xml`: **1,253 passed, 8 skipped**；`src/aiflow` 综合覆盖率 **92%**
  - `diff_coverage`: passed (0，**100%**, 2/2 lines)
- **独立实现审查 `REV-0002`**（`.ai/tasks/TASK-0219/reviews/REV-0002-r0001.json`）：`outcome: "APPROVE"`，`0` open findings，`context_sha256: 6745e15d6eeca7842ce1bc8275549eabe17efa23740bcf975931afc3cf8c58e0`。

### 未验证场景

- 1 个 `codex` CLI 测试（V1 隔离 `PATH` 无 `codex`）、6 个 Node/npm 外部材料测试（未挂载 `AIFLOW_NODE_TEST_MATERIALS`）、1 个 Windows 冒号文件名测试（推送 PR 后由 `ubuntu-latest` `ai-quality-gate` 执行）。
- `v0.6.0` annotated tag 与 GitHub Release（Owner-only，合入后由 Project Owner 执行）。

## 审核问题

1. 全部 9 个白名单文件是否准确升至 `0.6.0` 且无遗漏或历史记录误改？
2. `uv.lock` 是否仅变更 `aiflow` 版本号且零第三方依赖漂移？
3. V1 全部 10/10 检查与 `REV-0002` 是否绑定当前提交 `dabc7b42`？

## 推荐结论

推荐 **APPROVE**。`REV-0002` 为 `APPROVE`（0 open findings），V1 全部 10/10 检查通过（1,253 passed，92% 覆盖率，100% diff 覆盖率），满足记录 `code` 批准与 `aiflow gate` 放行条件。
