# TASK-0210 · Restore Minimal Anchor Task Files, Phase 2 Acceptance Report, Fail-Closed CI Restoration Routing, and Real-Repo Regression Guards

## 目标

从不可变归档标签 `archive/pre-slim-80-b2eebdbf` 逐字节恢复精简遗漏的 7 份锚点任务原件与 `docs/implementation/phase-02-acceptance-report.md`，在 `tools/ci/resolve_task.py` 增加与纯删除路由对称的失效封闭（fail-closed）历史锚点纯增恢复路由，并在集成测试中恢复真实仓库 `aiflow list`/全锚点 `validate` 冒烟与全仓文档相对链接防回归门禁，在保持全仓受跟踪文本总行数 `<= 91,587`（维持 `>= 80%` 精简）的前提下修复主线回归并完成 V2 独立验证与合入收尾。

## 范围

唯一允许修改范围为 `task.yaml` `allowed_scope` 与 `DU-001.impact_scope` 所列 10 项路径模式（不使用宽泛 `.ai/tasks/**`）：

1. `.ai/tasks/TASK-0001/**`
2. `.ai/tasks/TASK-0025/**`
3. `.ai/tasks/TASK-0028/**`
4. `tools/ci/resolve_task.py`
5. `docs/implementation/phase-02-acceptance-report.md`
6. `docs/operations/maintenance-status.md`
7. `CHANGELOG.md`
8. `tests/integration/test_list_command.py`
9. `tests/integration/test_github_workflow.py`
10. `tests/integration/test_agent_entry_files.py`

具体实施内容：

- **逐字节恢复 8 份不可变归档原件**：从 `archive/pre-slim-80-b2eebdbf` 原样还原 `.ai/tasks/TASK-0001/{events.jsonl,spec.md}`、`.ai/tasks/TASK-0025/review-contexts/cbdf00194a21d792a13f7b14c75298b1cf1bff67a479feabe5a413c1876dc599.json`、`.ai/tasks/TASK-0028/{events.jsonl,spec.md}`、`.ai/tasks/TASK-0028/review-contexts/{0d3efee5c9ef2b73936729c5e6fecd88cc2e10756b7ff33823d83acff91e0e71,287db9c8c642a0e65a79f32392f270b25fdd7abd7a03a500d04851781196cfb1}.json` 以及 `docs/implementation/phase-02-acceptance-report.md`（共 721 行），不改写任何历史原件内容。
- **`tools/ci/resolve_task.py` 对称 fail-closed 纯增恢复路由**：在 `classify_pr` 中与既有纯删除（`D`-only）分支对称新增 `restored_tasks` / `restored_paths`（复用既有 `_scope_covers`、`matches_scope` 与 `_task_at_commit`，不新增外部依赖或配置开关）。仅当某 `tid` 下全部 diff 均为 `"A"`、`task.yaml` 不在变更集且在 `base` 树中已存在、且 `_task_at_commit(root, head, tid)["current_state"] in {"MERGED", "APPROVED_FOR_MERGE"}` 时归入 `restored_tasks`（`FAILED`/`BLOCKED` 仍走 `retained`，活动/新建任务仍走 `cands`）。将 `restored_paths` 纳入 `needs_task`，拒绝显式 `--task` 指向 `restored_tasks`，且要求唯一活动候选 `selected in cands` 的 `allowed_scope` 明确覆盖所有恢复路径；保持 `resolve_task_id` 与 `verify_implementation_range` 逻辑不变。
- **防回归门禁测试与文档同步**：
  - `tests/integration/test_list_command.py`：恢复真实仓库根目录 `aiflow list --all --format json` 与默认 `list --format json` 冒烟校验，并遍历校验 `.ai/tasks/TASK-*` 下含 `task.yaml` 的所有任务均通过 `validate_task_artifacts`。
  - `tests/integration/test_github_workflow.py`：补充历史锚点纯增恢复路由的正向测试及 6 类 fail-closed 负向测试。
  - `tests/integration/test_agent_entry_files.py`：扩展相对 Markdown 链接校验至 `docs/**/*.md` 与 `CHANGELOG.md`。
  - `CHANGELOG.md` 与 `docs/operations/maintenance-status.md`：简明记录 `TASK-0210` 修复与当前锚点状态。

## 非目标

本任务不修改 `.github/**`、`.ai/policy/**`、`.ai/schemas/**`、`pyproject.toml`、`uv.lock`、`src/aiflow/**`、`setup.py` 以及 `src/aiflow/mutation_protocol.py` 锚定的 5 份 `REVIEWED_INPUT_SHA256` 文件；不削弱 `aiflow list` / `validate` 的 fail-closed 语义；不改动或删除 `archive/*`、`codex/repo-slim-80` 或本机遗留 worktree；不升级包版本（保持 `0.5.0`）；不涉及 `P1-A`、`P1-B`、`P1-C` 或任何 `P2` 暂停路线；不引入未请求的配置开关、抽象层或顺手重构。

## 验收条件

1. **分类、冻结与设计审核**：`aiflow facts` / `classify` / `freeze` 后 `aiflow status TASK-0210` 为 `WAITING_FOR_SPEC_REVIEW`、`REVIEW`、`V2`；独立设计审核 `REV-0001` 为 `APPROVE`，依常设授权记录 `spec` 批准并执行 `aiflow begin`。
2. **功能与局部质量验证**：
   - `aiflow list --all --format json` 与 `aiflow list --format json` 在本仓根目录退出码为 `0` 且 stderr 为空；`TASK-0001`、`TASK-0025`、`TASK-0028`、`TASK-0209` 与 `TASK-0210` 全部通过 `aiflow validate`。
   - `tests/integration/test_list_command.py`、`tests/integration/test_github_workflow.py`、`tests/integration/test_agent_entry_files.py`、`tests/integration/test_acceptance_traceability.py` 全部通过；全仓 `docs/**/*.md`、`CHANGELOG.md` 与入口文件无相对 Markdown 死链。
   - `ruff check .`、`ruff format --check .`、`mypy` 与 `git diff --check origin/main..HEAD` 全部通过；全仓受跟踪文本文件总行数 `<= 91,587`；无本机路径、用户名或主机名入库。
3. **独立 V2 验证与定向变异**：单次 `targeted_mutation_v2` action 通过独立审核并记录常设授权 `action` 批准；独立 Verifier 运行单轮全量 `aiflow verify TASK-0210 --actor independent-verifier` 全部通过：`evidence.json` 为 `schema_version: "2.0"`、`V2`、`conclusion: "passed"`、14/14 检查通过、5/5 `MUT-V2-001..005` 变异体 `killed`、`unverified_scenarios` 为空。
4. **实现审核、定稿、CI 模拟与门禁**：`review-package.md` 完整通过独立实现审核 `REV-0002`（`APPROVE`）；同一 Verifier 完成 `--finalize`；常设授权记录 `code` 批准；`resolve_task.py --route --base <BASE-SHA> --head HEAD` 退出码 `0` 且输出 `task_id=TASK-0210`、`closeouts=`、`retained=`；`aiflow validate TASK-0210`、`aiflow scope TASK-0210`、`aiflow gate TASK-0210 --format json`（`"passed": true`）以及隔离目录覆盖率校验（核心分支 `>= 85%`、diff coverage `>= 90%`）全部通过。
5. **PR 交付与 Closeout**：远端 `ai-quality-gate` 通过后以 merge commit 合入 `main` 并删分支；另开 closeout PR 完成 `aiflow close TASK-0210 --result merged` 与 `verify_closeout`，`ai-quality-gate` 通过后合入 `main`。

## 禁止动作

- 禁止修改 `.github/**`、`.ai/policy/**`、`.ai/schemas/**`、`pyproject.toml`、`uv.lock`、`src/aiflow/**` 及 5 份 `REVIEWED_INPUT_SHA256` 文件；禁止改写或删除 `archive/*`、`codex/repo-slim-80` 或额外 worktree。
- 禁止在任何受跟踪文件、规格、审核包、日志交付件或提交信息中写入本机绝对路径、本机用户名或主机名。
- 禁止绕过三方独立性（实施者不得代跑 V2 `verify`/`--finalize` 或独立审核），禁止在 V2 验证失败时自动重试，禁止提交无关运行日志（`logs/run-*/`、`action-consumption.lock`、`.coverage`、`build/`）。
- 禁止直接推送 `main`、强推或改写已推送历史，禁止执行 `deploy`、`delete`、`secret_export` 或 `paid_external_call`。

## 错误行为

- 当历史锚点任务的 `task.yaml` 在 `base` 树中不存在、在 `base...head` 中发生修改（`M`）或删除（`D`）、或任务状态不是 `MERGED`/`APPROVED_FOR_MERGE`（例如 `FAILED`/`BLOCKED` 或活动状态）时，不得归入 `restored_tasks`。
- 当存在 `restored_paths` 但缺失唯一活动实施候选任务、显式 `--task` 指向 `restored_tasks`、候选任务 `allowed_scope` 未覆盖恢复路径/含 `"**"`/非法 glob、或恢复提交早于 `task_base` 时，`resolve_task.py` 必须明确失败拒绝。
- 当任一锚点任务缺失必需审计文件或 Markdown 相对链接失效时，新增测试与 `aiflow validate` / `aiflow list` 必须明确失败退出。
- 当独立审核给出 `REQUEST_CHANGES`、工作树越界、行尾不一致或 V2/CI 检查失败时，立即中止并诊断修复或上报，绝不忽略发现或降低门禁。

## 回滚

所有受治理改动均在独立分支 `codex/restore-anchor-tasks-and-list-smoke` 上开展，基线 `main`（`5757463f`）与归档标签 `archive/pre-slim-80-b2eebdbf` 保持不变。合入前若需放弃，关闭对应 PR 并保留 `TASK-0210` 账本即可；合入 `main` 后如需回退，仅允许基于 `main` 提交新的 revert PR，不得强推或改写历史。
