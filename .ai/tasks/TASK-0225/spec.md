# Task Specification — TASK-0225

## 目标

将 `aiflow` 源码发布基线由 `0.6.1` 升级至 `0.6.2`（收敛纳入 `TASK-0223` Windows CPython 3.12+ 跨 `lstat`/`fstat` 文件身份校验修复与 `TASK-0224` `ResourceSdist` / `MANIFEST.in` `README.md` 打包修复，同步 `pyproject.toml`、`uv.lock`、`src/aiflow/__init__.py`、`src/aiflow/resource_bundle.py`、`tests/unit/test_cli.py`、`tests/unit/test_resource_bundle.py`、`examples/showcase/build_dashboard.py`、`CHANGELOG.md` 与 `README.md`），保持 `POLICY_VERSION = "2.6.0"`、`BUNDLE_VERSION = "1.0"`、`Development Status :: 4 - Beta` 与全部第三方依赖不变；本任务不创建或推送 Git tag 及 GitHub Release（留待合入 `main` 后由 Project Owner 确认并执行）。

## 范围

- 允许修改的文件（严格限定于 `task.yaml` 中的 9 个 `allowed_scope` 文件）：
  - `pyproject.toml`：将 `[project].version` 由 `"0.6.1"` 更新为 `"0.6.2"`，保留 `Development Status :: 4 - Beta` 及全部依赖与其他字段不变。
  - `uv.lock`：通过 `uv lock` 同步本地 `aiflow` 包版本号由 `"0.6.1"` 更新为 `"0.6.2"`（仅 `+1/-1`），确保第三方依赖零变更。
  - `src/aiflow/__init__.py`：将 `__version__` 由 `"0.6.1"` 更新为 `"0.6.2"`。
  - `src/aiflow/resource_bundle.py`：将 `CLI_VERSION` 由 `"0.6.1"` 更新为 `"0.6.2"`，保持 `POLICY_VERSION = "2.6.0"`、`BUNDLE_VERSION = "1.0"` 不变。
  - `tests/unit/test_cli.py`：将版本契约断言由 `"0.6.1"` 更新为 `"0.6.2"`。
  - `tests/unit/test_resource_bundle.py`：将版本一致性测试夹具由 `"0.6.1"` 更新为 `"0.6.2"`。
  - `examples/showcase/build_dashboard.py`：将第 80 行 `latest_tag` 回退值由 `"v0.6.1"` 更新为 `"v0.6.2"`；保留第 514 行历史基线标签 `"3/7 (v0.5.1 pre-showcase baseline)"` 不变。
  - `CHANGELOG.md`：保留空的 `## Unreleased` 标题，新增 `## 0.6.2 - 2026-12-17` 区块，首条追加 `TASK-0225` 版本基线升级记录（说明收录 `TASK-0223` `PR #321` / `#322`、Issues `#319` / `#317` 与 `TASK-0224` `PR #323` / `#324`、Issues `#320` / `#318`，并注明 `v0.6.2` annotated tag 与 GitHub Release 留待合入 `main` 后由项目所有者执行），同时将原 `## Unreleased` 中的 `TASK-0224` 与 `TASK-0223` 两条条目原样移入；完整保留 `## 0.6.1 - 2026-12-17` 及更早历史记录不变。
  - `README.md`：将首屏状态表第 7 行表头 `Core Branch Coverage` 调整为 `Core Combined Coverage`（以准确对应 `93%` 综合覆盖率口径，分支覆盖率另由 `coverage-core.xml` 独立核验 `>=85%`）；将第 9 行中的 `v0.6.1` 更新为 `v0.6.2`、`30.8K` 更新为 `30.9K`（基线 `11e88380` 实测 `src/aiflow` `61` 模块共 `30,911` 非空行）、`1,290+` 更新为 `1,293+`、`**\`92%\`**` 更新为 `**\`93%\`**`（`TASK-0223` / `TASK-0224` V1 实测综合覆盖率 `93%`）、`through \`TASK-0222\` · \`295+\` merged PRs` 更新为 `through \`TASK-0225\` · \`301+\` merged PRs`（经本地 Git 历史核实含 219 个历史 `task.yaml` ID、连同本任务共 220 个且最高编号为 `TASK-0225`；经 `11e88380` 一父合并历史核实为 301 笔 PR 合并，不含共用编号的 Issue）；在第 11 行 Primary receipts 队首补入 `TASK-0224` 与 `TASK-0223` V1 evidence 链接；将第 62 行离线演示标题中的 `v0.6.1` 更新为 `v0.6.2`。

## 非目标

- 不创建、不推送 `v0.6.2` Git tag，也不发布 GitHub Release（均属 Owner-only 交付动作，合入 `main` 后由 Project Owner 确认并执行）。
- 不修改 `POLICY_VERSION`（`2.6.0`）、`BUNDLE_VERSION`（`1.0`）、`Development Status :: 4 - Beta`、任何第三方依赖版本、`.ai/policy/*` 或 `.ai/bootstrap-mode.yaml`。
- 不修改任何历史任务账本（如 `.ai/tasks/TASK-0222`、`.ai/tasks/TASK-0223`、`.ai/tasks/TASK-0224`）或历史版本记录。

## 验收条件

1. `uv sync --locked --all-extras` 后，`uv run --locked python -m aiflow --version` 输出精确为 `aiflow 0.6.2`。
2. `git diff uv.lock` 仅包含 `aiflow` 包版本号 `0.6.1 -> 0.6.2` 变更（`+1/-1`），第三方依赖零变更，且 `uv lock --check` 通过。
3. 全仓活跃版本常量（`pyproject.toml`、`__version__`、`CLI_VERSION`、`README.md`、`build_dashboard.py` 回退标签）一致为 `0.6.2`（`git grep -n "0\.6\.1" -- ':!.ai/tasks/' ':!CHANGELOG.md'` 返回 0 命中），且 `CHANGELOG.md` 保留空 `## Unreleased` 与完整 `## 0.6.2 - 2026-12-17` / `## 0.6.1 - 2026-12-17` 区块。
4. `uv run --locked python -m aiflow verify TASK-0225 --actor implementer`（V1 全量 10/10 必需检查，含全量测试、`>=85%` 综合覆盖率、`>=90%` diff 覆盖率、`mypy --strict`、Ruff）全部通过。
5. 独立于 Python V1 的附加门禁核验全部通过：
   - 对 `11e883805900858cb082507c3440e78c50713385..<subject_commit>`（及账本提交后的 `..HEAD`）执行 `git diff --check` 零空白/冲突告警；
   - 从本次 V1 运行产出的 `coverage-core.xml` 独立核验 `src/aiflow` 的实际 `branch-rate >= 0.85`（基线 `TASK-0224` 实测 `4,365/5,034 = 86.71%`）。
6. 独立跨家族设计审查与实现审查均为 `APPROVE`（0 open findings），本地 `aiflow gate TASK-0225` 与远端 Linux `ai-quality-gate` CI 全部通过，且零新 Git tag / Release。

## 禁止动作

- 禁止创建或推送任何 Git tag（`v0.6.2` 等）或调用 GitHub Release 发布接口。
- 禁止修改 `allowed_scope` 之外的任何文件或历史任务账本。
- 禁止修改第三方依赖版本、弱化 CI 门禁、跳过独立审查或发起付费外部 API 调用。

## 错误行为

- 若 `uv lock` 引起任何第三方依赖变动，必须拒绝并修正，不得提交非预期的锁文件漂移。
- 若发现遗漏的版本断言导致测试失败且位于 `allowed_scope` 之外，必须按 AI Flow 流程 `escalate` 扩大范围并重新冻结规格。

## 回滚

- 本任务仅限分支 `codex/release-v0.6.2` 内的 9 个发布元数据与文档文件，无外部副作用；合入前可直接丢弃分支或回退工作分支上的实现提交。
- 合入 `main` 后如需回滚至 `0.6.1` 基线，须立项新的受治理 AI Flow 任务仅将上述 9 个发布文件恢复至 `0.6.1`（并同步 `uv.lock`），完整保留追加式 `.ai/tasks/TASK-0225/**` 及所有历史审计账本，禁止通过整笔 `git revert` 删除或改写任务账本。
