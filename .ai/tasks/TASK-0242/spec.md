# Task Specification — TASK-0242

## 目标

将 `aiflow` 源码发布基线由 `0.6.2` 升级至 `0.6.3`（基于 `main@68433bf7`，收敛纳入 `TASK-0226`、`TASK-0227`、`TASK-0228`、`TASK-0230`、`TASK-0232`、`TASK-0235`、`TASK-0237`、`TASK-0241` 及 `PR #345`，同步 `pyproject.toml`、`uv.lock`、`src/aiflow/__init__.py`、`src/aiflow/resource_bundle.py`、`tests/unit/test_cli.py`、`tests/unit/test_resource_bundle.py`、`examples/showcase/build_dashboard.py`、`CHANGELOG.md` 与 `README.md`），保持 `POLICY_VERSION = "2.6.0"`、`BUNDLE_VERSION = "1.0"`、`Development Status :: 4 - Beta` 与全部第三方依赖不变；本任务不创建或推送 Git tag 及 GitHub Release（留待合入 `main` 后由项目所有者确认并执行）。

## 范围

允许修改的文件严格限定于 `task.yaml` 中的 9 个 `allowed_scope` 文件：

- `pyproject.toml`：将 `[project].version` 由 `"0.6.2"` 更新为 `"0.6.3"`，保留 `Development Status :: 4 - Beta`、依赖及其他全部字段不变。
- `uv.lock`：通过 `uv lock` 同步本地 `aiflow` 包版本号由 `"0.6.2"` 更新为 `"0.6.3"`（仅 `+1/-1`），确保第三方依赖零变更且 `uv lock --check` 通过。
- `src/aiflow/__init__.py`：将 `__version__` 由 `"0.6.2"` 更新为 `"0.6.3"`。
- `src/aiflow/resource_bundle.py`：将 `CLI_VERSION` 由 `"0.6.2"` 更新为 `"0.6.3"`，保持 `POLICY_VERSION = "2.6.0"`、`BUNDLE_VERSION = "1.0"` 不变。
- `tests/unit/test_cli.py`：将版本契约断言由 `"0.6.2"` 更新为 `"0.6.3"`。
- `tests/unit/test_resource_bundle.py`：将版本一致性测试夹具由 `"0.6.2"` 更新为 `"0.6.3"`。
- `examples/showcase/build_dashboard.py`：将第 80 行 `latest_tag` 回退值由 `"v0.6.2"` 更新为 `"v0.6.3"`；保留历史基线标签不变。
- `CHANGELOG.md`：保留空的 `## Unreleased` 标题，新增 `## 0.6.3 - 2026-12-26` 区块，首条追加 `TASK-0242` 版本基线升级记录（说明收敛纳入 `TASK-0226`–`TASK-0241` 共 8 项功能/治理加固与测试维护 `PR #345`，`POLICY_VERSION` 保持 `2.6.0`、`BUNDLE_VERSION` 保持 `1.0`、第三方依赖零变更，并注明 `v0.6.3` annotated tag 与 GitHub Release 留待合入 `main` 后由项目所有者执行），将原 `## Unreleased` 中的 8 条条目原样移入；完整保留 `## 0.6.2 - 2026-12-17` 及更早历史记录不变。
- `README.md`：将第 9 行版本由 `v0.6.2` 更新为 `v0.6.3`、核心足迹更新为 `62` modules · `33.2K` non-blank SLOC（`68433bf7` 实测 `src/aiflow` 共 `62` 个模块、`33,176` 非空行，保留既有 `-80.54%` slimmed 历史里程碑注记）、测试数更新为 `1,365` tests（`TASK-0241` V1 实测）、分支覆盖率更新为 `87.21%` branch（综合覆盖率保持 `93%`）、记录范围更新为 `through TASK-0242` · `324+` merged PRs（`68433bf7` 一父合并历史实测 `324` 笔）；在第 11 行 Primary receipts 队首补入 `TASK-0241`、`TASK-0237`、`TASK-0235`、`TASK-0232`、`TASK-0230` 的 V1 evidence 链接；将第 62 行离线演示标题中的 `v0.6.2` 更新为 `v0.6.3`。

明确排除项：

- 不修改 `tests/unit/test_initialization_manage.py`（L924–L961）中 6 处仅用作 `AIFLOW_WHEEL_PATH` 校验器示例字面量的 `"0.6.2"`（如 `aiflow==0.6.2`、`aiflow-0.6.2-py3-none-any.whl`），该夹具与运行时包版本常量解耦。

## 非目标

- 不创建、不推送 `v0.6.3` Git tag，也不发布 GitHub Release（均属 Owner-only 交付动作，合入 `main` 后由项目所有者确认并执行）。
- 不修改 `POLICY_VERSION`（`2.6.0`）、`BUNDLE_VERSION`（`1.0`）、`Development Status :: 4 - Beta`、任何第三方依赖版本、`.ai/policy/*`、`.ai/bootstrap-mode.yaml` 或 `tests/unit/test_initialization_manage.py`。
- 不修改任何历史任务账本、既有本地 WIP 工作树或根目录未跟踪文件；在完整 `V1` 通过并完成独立实施审查与 Gate 前，不推送分支、不发起 PR、不合入。

## 验收条件

1. `uv sync --locked --all-extras` 后，工作树 Python 运行 `python -m aiflow --version` 输出精确为 `aiflow 0.6.3`，且 `tests/unit/test_cli.py`、`tests/unit/test_resource_bundle.py`、`tests/integration/test_doc_hygiene.py` 全部通过。
2. 提交前工作树 `git diff -- uv.lock` 与提交后 `git diff 68433bf739f818e1b9b79de8523f2b87c3d3e3fa..<subject_commit> -- uv.lock` 仅包含 `aiflow` 包版本号 `0.6.2 -> 0.6.3` 变更（`+1/-1`），第三方依赖零变更，且 `uv lock --check` 通过。
3. 除已明确排除的历史账本、历史变更日志与 `tests/unit/test_initialization_manage.py` 示例字面量外，全仓活跃版本引用均一致为 `0.6.3`（`git grep -n "0\.6\.2" -- ':!.ai/tasks/' ':!CHANGELOG.md' ':!tests/unit/test_initialization_manage.py'` 返回 0 命中），且 `CHANGELOG.md` 保留空 `## Unreleased` 与完整 `## 0.6.3 - 2026-12-26` / `## 0.6.2 - 2026-12-17` 区块；`README.md` 新增的全部 Primary receipts 链接目标文件均存在且有效。
4. 静态、范围与独立提交区间空白门禁通过：`ruff check .`、`ruff format --check .`、`mypy`、`aiflow validate TASK-0242` 与 `aiflow scope TASK-0242` 全部退出码 0；且独立于 Python `V1` 对 `68433bf739f818e1b9b79de8523f2b87c3d3e3fa..<subject_commit>`（及账本提交后的 `68433bf739f818e1b9b79de8523f2b87c3d3e3fa..HEAD`）执行 `git diff --check` 零空白/冲突告警。
5. 最终交付前必过硬门禁（不得弱化或跳过；若受本机资源红线约束可经批准的外部 Linux / Colab 环境完成，未完成前保持待验证态，不得推进 `code` 批准或推送 PR）：
   - 完整 `REVIEW / V1` 验证（`10/10` 必需检查全绿，含全量测试、`src/aiflow` 综合覆盖率 `>=85%`、diff 覆盖率 `>=90%`、`mypy` 与 Ruff）；
   - 独立于 Python `V1` 的附加分支覆盖率核验：从本次 `V1` 运行产出的 `coverage-core.xml` 直接读取并验证 `src/aiflow` 实际 `branch-rate >= 0.85`（并在实施复审时与 `README.md` 展示的分支覆盖率口径互核）；
   - 同版本独立实施审查 `APPROVE`（0 未决严重/高危）、`aiflow gate TASK-0242` 返回 `PASS` 及远端 `ai-quality-gate` 通过，且零新 Git tag / Release。

## 禁止动作

- 禁止创建或推送任何 Git tag（`v0.6.3` 等）或调用 GitHub Release 发布接口。
- 禁止推送未通过完整 `V1` 与 Gate 的分支，禁止发起未经完整门禁验证的 PR。
- 禁止修改 `allowed_scope` 之外的任何文件（含 `tests/unit/test_initialization_manage.py` 与历史任务账本）。
- 禁止修改第三方依赖版本、弱化 CI 或覆盖率门禁、跳过独立审查或发起付费外部 API 调用。

## 错误行为

- 若 `uv lock` 引起任何第三方依赖变动，必须拒绝并修正，不得提交非预期的锁文件漂移。
- 若定向测试、静态检查或后续完整 `V1` 发现位于 `allowed_scope` 之外的遗漏版本断言，必须立即停止并按 AI Flow 规则升级扩大范围、重新冻结规格与复审。
- 若完整 `V1` 所需的外部算力条件尚未就绪，必须诚实停在 `IMPLEMENTING`（已同步 `subject_commit`）状态等待，不得以定向测试替代 `V1` 证据或伪造完成结论。

## 回滚

- 本任务所有改动均位于独立分支 `codex/release-v0.6.3` 内的 9 个发布元数据与文档文件，无外部副作用；合入前可直接丢弃分支或回退工作分支上的实现提交。
- 合入 `main` 后如需回滚至 `0.6.2` 基线，须立项新的受治理 AI Flow 任务仅将上述 9 个发布文件恢复至 `0.6.2`（并同步 `uv.lock`），完整保留追加式 `.ai/tasks/TASK-0242/**` 及所有历史审计账本，禁止改写或删除历史任务账本。
