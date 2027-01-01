# Task Specification — TASK-0258

## 目标

将 `aiflow` 源码发布基线由 `0.6.3` 升级至 `1.0.0`（基于 `main@532edcefd9aac778ab07a81584a43b36e5849c02`，收敛纳入自 `v0.6.3` 以来的全部已合入变更 `TASK-0245`–`TASK-0257` 及 `PR #350`–`#376`，同步升级 `pyproject.toml` 分类器为 `Development Status :: 5 - Production/Stable`），保持 `POLICY_VERSION = "2.6.0"`、`BUNDLE_VERSION = "1.0"`、`.ai/bootstrap-mode.yaml`（`status: active`）与全部第三方依赖不变。严格遵循 `AGENTS.md` 安全面与治理面分离要求：本任务仅修改全量 V1 测试及 `test_doc_hygiene.py` 版本一致断言强耦合的 7 个文件；解耦的 `CHANGELOG.md` `## 1.0.0` 归档、`README.md` 范围防火墙与工程足迹叙述更新及 `docs/superpowers/plans/codex-custom-permissions.md` 延迟注记留待本任务合入并完成收尾 PR 后通过独立安全面 PR 交付。本任务不创建或推送 `v1.0.0` Git tag，也不发布 GitHub Release（严格留待全部 PR 合入后由项目所有者办理）。

## 范围

### 1. 本受治理任务严格写域（`allowed_scope` 仅 7 个强耦合文件）

- `pyproject.toml`：
  - 将 `[project].version` 由 `"0.6.3"` 更新为 `"1.0.0"`；
  - 将 `[project].classifiers` 中的 `"Development Status :: 4 - Beta"` 更新为 `"Development Status :: 5 - Production/Stable"`；
  - 保留全部依赖、`requires-python`、脚本入口、工具配置及其他字段不变。
- `uv.lock`：
  - 通过 `uv lock` 同步本地 `aiflow` 包版本号由 `"0.6.3"` 更新为 `"1.0.0"`（严格仅 `+1/-1` 单行变动），确保第三方依赖零变更且 `uv lock --check` 通过。
- `src/aiflow/__init__.py`：
  - 将 `__version__` 由 `"0.6.3"` 更新为 `"1.0.0"`。
- `src/aiflow/resource_bundle.py`：
  - 将 `CLI_VERSION` 由 `"0.6.3"` 更新为 `"1.0.0"`，保持 `POLICY_VERSION = "2.6.0"`、`BUNDLE_VERSION = "1.0"` 不变。
- `tests/unit/test_cli.py`（强耦合单测，版本升级不更新则 V1 必败）：
  - 将第 27–28 行版本契约断言 `"0.6.3"` 更新为 `"1.0.0"`。
- `tests/unit/test_resource_bundle.py`（强耦合单测，版本升级不更新则 V1 必败）：
  - 将第 272–273 行版本一致性测试夹具 `"0.6.3"` 更新为 `"1.0.0"`。
- `README.md`（强耦合文档版本号，仅改 `tests/integration/test_doc_hygiene.py::test_version_metrics_and_gate_counts_match_source` 强制断言的 2 处版本字面量，避免 V1 失败）：
  - 仅将第 7 行 `` `v0.6.3` · Policy `2.6.0` `` 更新为 `` `v1.0.0` · Policy `2.6.0` ``，以及第 76 行 `v0.6.3 · Policy 2.6.0` 更新为 `v1.0.0 · Policy 2.6.0`；不改动 `README.md` 其他正文或表格。

### 2. 解耦安全面拆分与交付顺序

- 严格遵守 `AGENTS.md` 安全面与受治理变更分 PR 规则：`CHANGELOG.md`（归档 `## 1.0.0` 区块）、`README.md` 的 `v1.0 Scope Firewall` 与最新验证足迹段落更新、以及 `docs/superpowers/plans/codex-custom-permissions.md` 的 W2.1+ post-v1.0 延迟注记均不纳入本任务，留待本任务实施 PR 与收尾 PR 均合入 `main` 后通过独立安全面 PR 交付。
- 明确排除项：不修改 `tests/unit/test_initialization_manage.py`（L924–L961）中 6 处 `"0.6.2"` 示例字面量、不修改 `examples/showcase/build_dashboard.py`（已动态读取 `f"v{__version__}"`）、不修改 `.ai/policy/*`、不修改 `.ai/bootstrap-mode.yaml`（维持 `status: active`）。

### 3. 如实声明的外部动作、传输边界与授权依据

本任务 `task.yaml` 已如实登记 `external_side_effects`（`authorized_external_cpu_verification_only`、`candidate_branch_push`、`pull_request`、`merge_after_required_checks`）与 `permission_requirements`（`spec_approval`、`code_approval`），触发 `HARD-REVIEW-REAL-EXTERNAL-ACTION` 与 `HARD-REVIEW-GOVERNANCE-SURFACE` 双规则分类：

- **外部 Linux / Colab CPU V1 验证**：
  - 接收方与环境：项目所有者本人账户下的独立新建命名 Colab CPU 会话（不挂载 Google Drive、不传凭据、不触碰既有并行 Colab 会话 `[m1-v13-l4]`，执行完毕仅释放本任务新建会话）；
  - 传输内容与零敏感核查：公开主仓 `MaginaLW/harness-model` 基线 `main@532edcef` + 仅含 `main..HEAD` 公开改动与 `.ai/tasks/TASK-0258/**` 账本的隔离 `git bundle`；上传前核对仅含公开跟踪路径，零 `.local/`、零凭据、零私密路径，并记录完整 64 位 bundle SHA-256；
  - 授权依据：项目所有者既有 Colab 算力与数据上传授权 + 2027-01-01 本轮明确批准的外部 Linux/Colab V1 方案。
- **远端分支推送、PR 与合并**：
  - 目标仅限 `MaginaLW/harness-model` `refs/heads/codex/*`；
  - 授权依据：`AGENTS.md` 常设授权 + 项目所有者 2027-01-01 对本轮受治理实施 PR 与收尾 PR 过绿后直接 `--merge`（接受远端 `delete_branch_on_merge=true`、不改仓库设置、不打 tag/Release）的明确授权。

## 非目标

- 不创建、不推送 `v1.0.0` Git tag，也不发布 GitHub Release（严格留待全部 PR 合入 `main` 后由项目所有者确认并执行）。
- 不修改 `CHANGELOG.md`、`docs/superpowers/plans/codex-custom-permissions.md`、`POLICY_VERSION`（`2.6.0`）、`BUNDLE_VERSION`（`1.0`）、任何第三方依赖版本、`.ai/policy/*`、`.ai/bootstrap-mode.yaml`、`AGENTS.md` 或 `tests/unit/test_initialization_manage.py`。
- 不修改任何历史任务账本或仓库 GitHub 设置。

## 验收条件

1. 本地低负载版本、锁文件与定向门禁（CPython 3.11.9）：
   - `uv lock --check` 与 `uv sync --locked --all-extras` 通过；`python -m aiflow --version` 输出精确为 `aiflow 1.0.0`；
   - `git diff 532edcefd9aac778ab07a81584a43b36e5849c02..<subject_commit> -- uv.lock` 严格仅含 `aiflow` 包版本号 `0.6.3 -> 1.0.0` 单行变动（`+1/-1`），第三方依赖零变动；
   - 排除历史账本、历史变更日志与示例字面量外全仓零残留活跃 `0.6.3` 引用（`git grep -n "0\.6\.3" -- ':!.ai/tasks/' ':!CHANGELOG.md'` 返回 0 命中）；
   - 定向测试 `pytest tests/unit/test_cli.py tests/unit/test_resource_bundle.py tests/integration/test_doc_hygiene.py tests/integration/test_agent_entry_files.py tests/integration/test_showcase_dashboard.py -q` 全绿；
   - `ruff check .`、`ruff format --check .`、`mypy`、`aiflow validate TASK-0258`、`aiflow scope TASK-0258` 全部退出码 0；
   - 运行 `python examples/showcase/evaluate_readiness.py --format json` 并直接解析 JSON 字段（不以退出码 0 替代内容校验）：实施期因 `TASK-0258` 处于未合并在途状态，要求 `F2`–`F7` 全部 `PASS`、`F1` 除 `zero_inflight_tasks == false`（唯一在途任务仅限 `TASK-0258`，不得修改评分器、隐藏账本或提前标 `MERGED`）外其余细项全为 `true`；完整 `7/7 PASS`（`READY_TO_FREEZE_V1_0_0`）移至收尾 PR 合入 `main` 且 `TASK-0258` 状态为 `MERGED` 后执行复核；
   - 独立对 `532edcefd9aac778ab07a81584a43b36e5849c02..<subject_commit>` 与账本提交后 `532edcefd9aac778ab07a81584a43b36e5849c02..HEAD` 执行 `git diff --check` 零告警。
2. 完整 `REVIEW / V1` 门禁（外部隔离非 root Linux CPython 3.11 Colab CPU 执行，绝不回退本机跑全量）：
   - 上传前核对隔离 `git bundle` 仅含公开提交且零敏感路径，在 `review-package.md` 完整记录 64 位上传 bundle SHA-256、64 位下载归档 SHA-256 及精确 `base`/`subject`/`HEAD` 40 位提交；
   - 执行完整 `uv run --locked python -m aiflow verify TASK-0258 --actor implementer`，`10/10` 必需检查全绿（含 `src/aiflow` 综合覆盖率 `>=85%`、每域分支覆盖率 `>=85%`、`src/aiflow/{__init__,resource_bundle}.py` 差异覆盖率 `>=90%`、`ruff`、`mypy`）；
   - 独立校验回收的 `coverage-core.xml` 实测 `branch-rate >= 0.85`、28+ 项 `SHA256SUMS.txt` 逐文件一致、`events.jsonl` 严格只追加前缀未变、`aiflow validate TASK-0258` 与 `aiflow scope TASK-0258` 通过，随即仅释放本任务新建的 Colab 会话。
3. 独立审查与交付门禁：
   - 独立跨家族设计审查与当前版本实施审查（`codex_reviewer.py`）均返回 `APPROVE`（0 未决严重/高危）；
   - `aiflow gate TASK-0258` 返回 `PASS`（退出码 0），远端 `ai-quality-gate` 全绿后按已授权流程以 `--merge` 合并实施 PR 与收尾 PR（零新 tag、零 Release），随后通过独立安全面 PR 同步 `CHANGELOG.md`、`README.md` 范围表与 `codex-custom-permissions.md` 延迟注记。

## 禁止动作

- 禁止创建或推送任何 Git tag（含 `v1.0.0`）或发布 GitHub Release。
- 禁止修改 `allowed_scope` 之外的任何文件（含 `CHANGELOG.md`、`docs/superpowers/plans/codex-custom-permissions.md`、`tests/unit/test_initialization_manage.py`、`.ai/policy/*`、`.ai/bootstrap-mode.yaml`、`AGENTS.md`）。
- 禁止在本机运行 >50% 负载全量 `pytest`，禁止触碰或中断外部并行 Colab 会话 `[m1-v13-l4]`。
- 禁止执行 `deploy`、`delete`（含未经单独授权删除未合入分支或改写历史）、`secret_export`、`paid_external_call` 或修改仓库设置。

## 错误行为

- 若 `uv lock` 引起任何第三方依赖变动，立即拒绝并修正，不得提交非预期的锁文件漂移。
- 若定向测试或完整 V1 发现位于 `allowed_scope` 之外的遗漏版本断言，立即停止并按 AI Flow 规则升级，不得越界修改或降级检查。
- 若外部 Colab CPU 分配不可用，诚实停在 `IMPLEMENTING` 等待并汇报，不得自动回退至本机运行全量套件。
- 若独立审查返回 `REQUEST_CHANGES`，原样留痕登记全部发现并在范围内修复、重验、独立复审，不得忽略或降级严重度。

## 回滚

- 合入前如需撤销实现，**严禁删除未合并分支或改写历史**；保留分支与追加式 `.ai/tasks/TASK-0258/**` 账本，仅通过非破坏性反向提交（`git revert`）撤销实现改动；任何未合并分支删除须另获项目所有者明确授权。
- 合入 `main` 后如需回滚至 `0.6.3` 基线，须立项新的受治理任务仅将上述 7 个文件恢复至 `0.6.3` 与 `4 - Beta`（并同步 `uv.lock`），完整保留追加式 `.ai/tasks/TASK-0258/**` 及所有历史审计账本。
