# Review Package

## 审核目标

对 `TASK-0222`（分支 `codex/release-v0.6.1`，基准 `4a018abec72849f431e43b420ed7452a7baaa90f`，实现提交 `70e32f90513bb0149ee749d9b74fc58e21103f2c`）的 `0.6.0 -> 0.6.1` 版本基线升级实施最终实现复审（`REV-0005`），确认严格满足重新冻结后的规范 `spec.md`（SHA-256 `0617cd4982388cf17bab01e521202e91f81b32ddc120cde2b6c1223fc9841b22`，经 `REV-0003 RF-001 -> spec_changed -> resolution.md -> REV-0004 APPROVE` 闭环），并可进入 `code` 批准与 `aiflow gate`。

## 背景

依据 Project Owner 确认的 `0.6.1` 维护版方案，将包含 `TASK-0220`（Codex 切档首次快照保留与跨层诊断）与 `TASK-0221`（未启动验证漂移检测原语与 `REC-12`）的源码基线升至 `0.6.1`；本任务仅完成源码/元数据/锁文件/文档升级，不创建或推送 Git tag 及 GitHub Release（留待合入后由 Project Owner 执行）。

## 代码地图

改动严格限定在 `TASK-0222` 白名单内的 9 个文件（含 `55de64c5` 基线升级与 `70e32f90` 解决 `REV-0003 RF-001` 的 `README.md:9` 修正；另含追加式任务账本 `.ai/tasks/TASK-0222/**`，不含忽略的 `logs/`）：
- `pyproject.toml`、`uv.lock`（仅 `aiflow` 包 `+1/-1` 变更，`Development Status :: 4 - Beta` 与第三方依赖零变动）
- `src/aiflow/__init__.py`（`__version__ = "0.6.1"`）、`src/aiflow/resource_bundle.py`（`CLI_VERSION = "0.6.1"`，`POLICY_VERSION = "2.6.0"` 与 `BUNDLE_VERSION = "1.0"` 不变）
- `tests/unit/test_cli.py`、`tests/unit/test_resource_bundle.py`（版本断言与夹具同步至 `0.6.1`）
- `examples/showcase/build_dashboard.py`（仅第 80 行 `latest_tag` 回退值更新为 `"v0.6.1"`；第 514 行历史基线标签保留不变）
- `CHANGELOG.md`（保留空 `## Unreleased`，新增 `## 0.6.1 - 2026-12-17` 汇总 `TASK-0222` 并原样移入 `TASK-0221` 与 `TASK-0220`，完整保留 `## 0.6.0 - 2026-12-12` 及更早历史）
- `README.md`（首屏状态表同步 `v0.6.1`、`30.8K` SLOC、`1,290+` tests、through `TASK-0222` · `295+` merged PRs；Primary receipts 队首补入 `TASK-0221` V1 evidence；演示标题同步 `v0.6.1`）

## 语义变更

1. `aiflow --version` 输出 `aiflow 0.6.1`，源码包、运行期 `__version__` 与 `CLI_VERSION` 一致为 `0.6.1`。
2. `POLICY_VERSION`（`2.6.0`）、`BUNDLE_VERSION`（`1.0`）、`Development Status :: 4 - Beta`、`.ai/bootstrap-mode.yaml` 与全部第三方依赖保持不变。
3. 未创建或推送任何 Git tag 或 GitHub Release。

## 风险

- **风险 1（锁文件漂移）**：**缓解**：`git diff uv.lock` 实证仅含 `aiflow` 版本行 `+1/-1`，`uv lock --check` 通过。
- **风险 2（误改历史版本记录或漏改活跃 `0.6.0` 引用）**：**缓解**：`git grep -n "0\.6\.0"`（排除 `.ai/tasks/`、`CHANGELOG.md`、`uv.lock`）返回 0 命中，且 `CHANGELOG.md` `0.6.0` 及更早区块、`build_dashboard.py:514` 与历史任务账本均原样保留。

## 证据

### 已验证命令与结果（针对提交 `70e32f90513bb0149ee749d9b74fc58e21103f2c`）

- **完整 AI Flow V1 校验**（`uv run --locked python -m aiflow verify TASK-0222 --actor implementer`，见 `.ai/tasks/TASK-0222/evidence.json`）：**10/10 必需检查全部 `passed`**（`evidence_sha256: f6217f90b54a286f738ea31c3b2a488b283c17c6a85276299cbe189cd63d3533`）：
  - `contract` / `scope` / `ruff_check` / `ruff_format_check` / `smoke` / `mypy`（67 source files, 0 issues）：全部 `passed (0)`
  - `unit_tests` / `regression_tests` / `coverage_xml`：**`1,290 passed, 12 skipped`**；`src/aiflow` 综合覆盖率 **`92%`**（16,120 stmts / 5,014 branches）
  - `diff_coverage`：`passed (0)`（变更源码行满足 `>=90%` 门禁）
- **版本与锁文件复核**：`uv lock --check` 通过、`git diff uv.lock` 仅 `+1/-1`、`uv run --locked python -m aiflow --version` 输出 `aiflow 0.6.1`。
- **独立设计复审 `REV-0004`**（`.ai/tasks/TASK-0222/reviews/REV-0004-r0001.json`）：`outcome: "APPROVE"`，`0` open findings（闭环 `REV-0003` `RF-001` 的 `spec_changed` 修订）。

### 未验证场景

- 3 个真实 Codex 权限运行测试（未设 `CODEX_TEST_BINARY`）、6 个 Node/npm 外部材料测试（未设 `AIFLOW_NODE_TEST_MATERIALS`）、1 个 Windows 冒号文件名测试（推送 PR 后由 `ubuntu-latest` `ai-quality-gate` 执行）及 2 个其他平台条件跳过用例。
- `v0.6.1` annotated tag 与 GitHub Release（Owner-only，合入后由 Project Owner 决定并授权执行）。

## 审核问题

1. 全部 9 个白名单文件是否准确升至 `0.6.1` 且 `README.md:9` 已按重新冻结的 `spec.md:18` 修正为 `through TASK-0222`（闭环 `REV-0003 RF-001`）？
2. `uv.lock` 是否仅变更 `aiflow` 版本号且零第三方依赖漂移？
3. V1 全部 10/10 检查与 `evidence.json` 是否严格绑定当前提交 `70e32f90513bb0149ee749d9b74fc58e21103f2c` 且无隐私路径泄露？

## 推荐结论

推荐 **APPROVE**。`70e32f90` 严格符合重新冻结的规格 `spec.md`（`REV-0004 APPROVE`）并完整解决 `REV-0003 RF-001`，V1 全部 10/10 检查通过（`1,290 passed, 12 skipped`，`92%` 综合覆盖率，`diff_coverage` 通过），满足记录 `code` 批准与 `aiflow gate` 放行条件。
