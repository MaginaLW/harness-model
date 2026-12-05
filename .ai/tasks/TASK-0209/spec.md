# TASK-0209 · Govern and Merge 80% Repository Slimming Candidate with Fail-Closed `resolve_task` Deletion Support

## 目标

在最新 `main` 基线提交 `b2eebdbfe09837961a5c7c60ac99fad73883d5a6`（`b2eebdbf`）上创建受治理分支 `codex/repo-slim-80-governed` 与任务 `TASK-0209`，吸纳 80% 仓库瘦身候选 `3d595b82740432032574bc5d326cbbeccee9f92d`（`3d595b82`）并补充 `tools/ci/resolve_task.py` 失效封闭（fail-closed）任务删除路由支持与回归测试，完成独立设计审核、V2 靶向变异与全量验证、独立实现审核、定稿与 CI 模拟后，依常设授权通过 PR（merge commit）合入 `main`、关闭被替代 PR #272 并完成任务关闭收尾。

## 范围

唯一允许修改范围为 `task.yaml` `allowed_scope` 与 `DU-001.impact_scope` 所列 9 项路径模式：

1. `.ai/tasks/**`
2. `docs/**`
3. `src/aiflow/**`
4. `tests/**`
5. `tools/**`
6. `examples/**`
7. `README.md`
8. `CHANGELOG.md`
9. `setup.py`

项目所有者授权范围与实施内容：

- **80% 仓库瘦身候选落盘**：基于 `b2eebdbf` 合并候选 `3d595b82` 的树内容（390 个文件），清理历史 `.ai/tasks/TASK-*` 记录与冗余文档，同时保留 36 个锚点任务文件（含 `TASK-0001`、`TASK-0025`、`TASK-0028` 等锚点状态）与 42 份核心文档，并保证全仓受跟踪文本总行数 `<= 91,587`（较基线 460,446 行缩减 `>= 80%`）。
- **`tools/ci/resolve_task.py` 失效封闭删除路由修复**：新增基于 `git diff --no-renames --name-status -z` 的 `_git_path_statuses` 与基于 `aiflow.scope.matches_scope`（拒绝空规则、非字符串及 `"**"` 通配符，捕获 `ContractError` 返回 `False`）的 `_scope_covers`；在 `classify_pr` 中按 `tid` 分组 `.ai/tasks/(TASK-...)/` 变更路径，若该任务下所有变更路径状态均为 `"D"`（同时覆盖全量删除如 `TASK-0002` 与部分删除如 `TASK-0001`/`TASK-0025`/`TASK-0028`），将其计入 `deleted_tasks` 与 `deleted_paths` 并跳过 `_task_at_commit` 路由候选分类；否则沿用原 `_task_at_commit` 分类逻辑。将 `deleted_paths` 纳入 `needs_task`，拒绝 `selected in deleted_tasks`，且当 `deleted_paths` 非空时要求 `selected is not None and selected in cands` 且 `_scope_covers(rec.get("allowed_scope"), deleted_paths)`；保持 `resolve_task_id` 与 `verify_implementation_range` 逻辑不变。
- **集成回归测试**：在 `tests/integration/test_github_workflow.py` 中补充覆盖：授权的全量与部分任务删除配合有效候选任务通过；即使 `bootstrap_active=True` 未授权删除仍失败；越界删除 / 含 `"**"` / 非法 glob 失败；`D` 与 `M` 混合修改仍停留在 closeout/retained 路由；显式指定指向已删除或非候选 `APPROVED_FOR_MERGE` 任务失败；`task_base` 之前发生删除在 `verify_implementation_range` 失败。
- **治理与交付路径**：保持分支干净、保留只读参考分支 `codex/repo-slim-80` 与归档标签 `archive/pre-slim-80-b2eebdbf`；依常设授权推送 `codex/repo-slim-80-governed` 开 PR、替代并关闭 PR #272、以 merge commit 合并至 `main`，并另开 closeout PR 完成 `aiflow close`。

## 非目标

本任务不修改 `.github/**`、`.ai/policy/**`、`.ai/schemas/**`、`pyproject.toml`、`uv.lock`；不修改 `src/aiflow/mutation_protocol.py` 所锚定的 5 个 `REVIEWED_INPUT_SHA256` 文件（`tests/unit/test_policy.py`、`tests/integration/test_verify_command.py`、`tests/integration/test_mutation_manifest_contract.py`、`tests/unit/test_evidence.py`、`.ai/mutations/phase-02-critical-manifest.json`）；不修改、重写、强推或删除 `codex/repo-slim-80`（`3d595b82`）与 `archive/pre-slim-80-b2eebdbf`（`b2eebdbf`）；不修改 `resolve_task_id` 或 `verify_implementation_range`；不引入未请求的配置开关、额外外部依赖或顺手重构。

## 验收条件

1. **分类、冻结与设计审核**：`aiflow facts` / `aiflow classify` / `aiflow freeze` / `aiflow status` 确认 `TASK-0209` 状态为 `WAITING_FOR_SPEC_REVIEW`、路由 `REVIEW`、验证等级 `V2`；独立审核者记录 `REV-0001` (`APPROVE`)；依常设授权记录 `spec` 批准并执行 `aiflow begin`。
2. **代码与瘦身落盘验证**：全仓受跟踪总行数 `<= 91,587`（较 460,446 行减少 `>= 80%`）；5 项 `REVIEWED_INPUT_SHA256` 与 5 项 `mutation_bytes` AST 契约全部保持通过；`ruff check .`、`ruff format --check .`、`mypy`、`pytest -q tests/integration/test_github_workflow.py` 与 `git diff --check b2eebdbf..HEAD` 全部通过；无本机路径、用户名或主机名入库；`subject_materials` CRLF 校验与 `loaded_engine_matches` 均为 `True`。
3. **V2 行动授权与独立靶向变异验证**：`action-v2-targeted-mutation-01.json` 通过独立审核并记录常设授权 `action` 批准；独立验证者单轮运行 `aiflow verify TASK-0209 --actor independent-verifier` 全部通过：`evidence.json` 为 `schema_version: "2.0"`、`V2`、`conclusion: "passed"`、14/14 检查通过、5/5 `MUT-V2-001..005` 变异体 `killed`、`unverified_scenarios` 为空。
4. **实现审核、定稿、CI 模拟与门禁**：`review-package.md` 完整通过独立审核并记录 `REV-0002` (`APPROVE`)；独立验证者完成 `--finalize`；常设授权记录 `code` 批准；本地 CI 模拟中 `resolve_task.py --route --base b2eebdbfe09837961a5c7c60ac99fad73883d5a6 --head HEAD` 退出码 0、`aiflow validate TASK-0209`、`aiflow scope TASK-0209`、`aiflow gate TASK-0209`（含 CI `--evidence` JSON `"passed": true`）、`tools/ci/check_coverage.py`（核心分支覆盖率 `>= 85%`、diff coverage `>= 90%`）全部通过。
5. **PR 交付与 Closeout 收尾**：`ai-quality-gate` 在新 PR 与后续 closeout PR 均通过后以 merge commit 合并至 `main`，关闭 PR #272，验证 `verify_closeout` 与最终 `main` 行数 `<= 91,587`，且 `archive/pre-slim-80-b2eebdbf` 与 `codex/repo-slim-80` 保持原 SHA 不变。

## 禁止动作

- 禁止修改、重写、强推或删除 `codex/repo-slim-80`、`archive/pre-slim-80-b2eebdbf`、`archive/*`、`.github/**`、`.ai/policy/**`、`.ai/schemas/**`、`pyproject.toml`、`uv.lock` 及 5 个 `REVIEWED_INPUT_SHA256` 文件。
- 禁止在任何受跟踪文件、规格、审核包、日志交付件或提交信息中写入本机绝对路径、本机用户名或主机名。
- 禁止绕过三方独立性（实施者不得代跑 V2 `verify`/`--finalize` 或独立审核），禁止在 V2 验证失败时自动重试，禁止提交无关运行日志（`logs/run-*/`、`action-consumption.lock`、`.coverage`）。
- 禁止直接推送 `main`、强推或改写已推送历史，禁止执行 `deploy`、`delete`（授权范围外数据删除）、`secret_export` 或 `paid_external_call`。

## 错误行为

- 当 `git diff --no-renames --name-status -z` 输出奇数个 NUL 分隔字段或空路径/状态时，`_git_path_statuses` 必须以 `ContractError` 失败退出。
- 当 `allowed_scope` 为空、非字符串列表、包含 `"**"` 或非法 glob 模式时，`_scope_covers` 必须返回 `False`（失效封闭），阻断任务删除合入。
- 当任务目录仅含 `"D"` 删除变更但缺失有效候选任务、`selected in deleted_tasks`、删除路径超出 `allowed_scope`、显式指定已删除/非候选任务，或 `task_base` 之前存在删除时，路由与范围校验必须明确拒绝。
- 当独立审核给出 `REQUEST_CHANGES`、工作树越界/脏状态、CRLF 材料不匹配、或 V2/CI 任一检查失败时，立即中止推进并依据诊断修复或上报，不忽略发现或降低门禁。

## 回滚

所有受治理改动均在独立分支 `codex/repo-slim-80-governed` 上开展，基线 `main`（`b2eebdbf`）、归档标签 `archive/pre-slim-80-b2eebdbf` 与只读候选分支 `codex/repo-slim-80`（`3d595b82`）均保持不变。合入前若需放弃本候选，关闭对应 PR 并保留 `TASK-0209` 账本即可；合入 `main` 后如需回退，仅允许通过基于 `main` 的新 revert PR 回退，不得强推或改写历史。
