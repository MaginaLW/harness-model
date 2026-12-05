# TASK-0210 Review Package

## 审核目标

裁决受治理 V2 任务 `TASK-0210` 在分支 `codex/restore-anchor-tasks-and-list-smoke`、基线 `5757463f43d262d00f9ab19877db012b93d3672f` 与候选提交 `d308c7a860c076eedfe4693b6d837bdea976bdfc` 上的实现是否符合已批准设计规格、是否具备进入 `verify --finalize`、`code` 批准及 `gate` 的条件。

## 背景

`TASK-0209`（80.5% 仓库精简）合入 `main` 后，只读体检暴露出两项真实回归：(1) 保留锚点任务 `TASK-0001`、`TASK-0025`、`TASK-0028` 缺失 `events.jsonl`、`spec.md` 与 `review-contexts/*.json`，导致 `aiflow list`、`aiflow validate` 失败；(2) 精简删除 `docs/implementation/phase-02-acceptance-report.md` 留下 6 处相对 Markdown 死链。同时，由于 `tools/ci/resolve_task.py` 的 `classify_pr` 此前仅支持纯删除路由，直接向 `MERGED`/`APPROVED_FOR_MERGE` 历史锚点恢复缺失原件会被路由至 `verify_closeout` 或双候选冲突，故须在 `resolve_task.py` 对称补齐 fail-closed 历史锚点纯增恢复路由，并在集成测试中恢复实仓 `aiflow list`/全锚点 `validate`/文档链接防回归门禁。

## 代码地图

- `tools/ci/resolve_task.py`：`classify_pr` 新增 `restored_tasks` / `restored_paths` 对称纯增恢复分支，复用 `_task_at_commit`、`_scope_covers` 与 `matches_scope`。
- `.ai/tasks/TASK-0001/{events.jsonl,spec.md}`、`.ai/tasks/TASK-0025/review-contexts/cbdf0019...json`、`.ai/tasks/TASK-0028/{events.jsonl,spec.md,review-contexts/*.json}` 及 `docs/implementation/phase-02-acceptance-report.md`：自不可变归档标签 `archive/pre-slim-80-b2eebdbf` 逐字节恢复的 8 份历史原件。
- `tests/integration/test_list_command.py`：新增 `test_list_command_real_repository_smoke_and_anchors`，验证本仓 `aiflow list --all` / 默认 `list` 与全部 `.ai/tasks/TASK-*` 锚点 `validate_task_artifacts`。
- `tests/integration/test_github_workflow.py`：新增历史锚点纯增恢复路由正向与 6 类 fail-closed 负向集成测试。
- `tests/integration/test_agent_entry_files.py`：新增 `test_docs_and_changelog_relative_links_exist`，校验 `docs/**/*.md` 与 `CHANGELOG.md` 相对链接。
- `CHANGELOG.md`、`docs/operations/maintenance-status.md`：记录 `TASK-0210` 修复与当前基线状态。

## 语义变更

- `tools/ci/resolve_task.py` 仅当某 `tid` 在 `base...head` 全部路径为 `"A"`、`task.yaml` 未修改且已在 `base` 树存在、且任务状态为 `MERGED` 或 `APPROVED_FOR_MERGE` 时归入 `restored_tasks`；`FAILED`/`BLOCKED` 仍进入 `retained`，混合 `A`+`M` 与新建/活动任务保持原有路由；`restored_paths` 纳入 `needs_task`，禁止显式 `--task` 指向 `restored_tasks`，且要求唯一活动实施候选的 `allowed_scope`（禁止 `**` 与非法 glob）显式覆盖所有恢复路径。共用逻辑直接并入原 `deleted_paths` 校验块，满足同业务规则、同向演进且不新增标志位；容错与输入校验均仅设在 Git diff / CLI 输入边界。
- 8 份历史原件逐字节恢复，未改写任何历史事件、摘要或结论；`src/aiflow/**`、`aiflow list`/`validate` 的 fail-closed 语义、`.ai/policy/**`、`.ai/schemas/**`、`.github/**`、`pyproject.toml`、`uv.lock` 及 5 份 `REVIEWED_INPUT_SHA256` 文件均未改动。

## 风险

- **绕过审计边界风险**：已通过严格限定 `restored_tasks` 仅允许 `task.yaml` 在 `base` 存在且未变、仅限 `MERGED`/`APPROVED_FOR_MERGE`、`all(st == "A")`、显式覆盖校验与既有 `verify_implementation_range` 予以缓释，并在 `test_github_workflow.py` 覆盖 6 类拒绝路径。
- **行数红线风险**：恢复 8 份原件（742 行）后全仓仍显著低于 `91,587` 行红线，如需要可对大体积 JSON 上下文采用无损单行规范序列化压缩。

## 证据

- **已验证**：
  - `uv run --locked python -m aiflow verify TASK-0210 --actor independent-verifier`（候选 `d308c7a860c076eedfe4693b6d837bdea976bdfc`）退出码 `0`：`evidence.json` 为 `schema_version: "2.0"`、`verification_level: "V2"`、`phase: "pre_implementation_review"`、`conclusion: "passed"`、14/14 必需检查通过、5/5 `MUT-V2-001..005` 变异体 `killed`、`verifier_context_sha256: 97eaaf22060ef6e1894900d47d56d28581d7e7bc5f2a5ccd7d238bec53b0bfc7`、`unverified_scenarios: []`。
  - `aiflow list --all --format json`、`aiflow list --format json` 与 `aiflow validate`（`TASK-0001`、`TASK-0025`、`TASK-0028`、`TASK-0209`、`TASK-0210`）全部通过。
  - 局部复现命令：`uv run --locked python -m pytest tests/integration/test_list_command.py tests/integration/test_github_workflow.py tests/integration/test_agent_entry_files.py tests/integration/test_acceptance_traceability.py -q`（34 passed）、`ruff check .`、`ruff format --check .`、`mypy`、`git diff --check`。
- **未验证**：
  - 本次 `review-package.md` 撰写时，`--finalize`、常设授权 `code` 批准、本地 `aiflow gate TASK-0210`、`resolve_task.py --route` 实仓提交后模拟、远端 Ubuntu `ai-quality-gate` 及 closeout PR 尚待本审核通过后依次完成。

## 审核问题

- `tools/ci/resolve_task.py` 新增的 `restored_tasks` / `restored_paths` 分支是否在所有混合状态、`FAILED`/`BLOCKED` 保留任务、显式 `--task`、越界 `allowed_scope` 及 `verify_implementation_range` 边界下严格保持 fail-closed？
- 8 份恢复原件与新增集成测试是否完整解决 `aiflow list`/`validate` 回归与 Markdown 相对死链问题，且未破坏 80% 精简行数红线或引入本机敏感路径？

交付边界五项自检结论：
1. 目标与关键假设清楚：恢复缺失锚点原件与阶段二报告，并在 `resolve_task.py` 对称放行受控纯增恢复，全仓行数低于 `91,587` 红线。
2. 已核实标准库与代码库既有复用：`resolve_task.py` 直接复用 `_git_path_statuses`、`_task_at_commit` 与 `_scope_covers`。
3. 无更简单的替代方案：`MERGED`/`APPROVED_FOR_MERGE` 历史任务不能走 `closeout` 或修改 `task.yaml`，对称纯增路由是最小改动。
4. 无冗余抽象、标志位或未请求配置项。
5. 仅触及 `TASK-0210` `allowed_scope` 边界内文件；收尾阶段将如实汇总 `S / Q / U / H`。

## 推荐结论

建议 **APPROVE**，随后由同一独立验证者执行 `verify --finalize`、依常设授权记录 `code` 批准、完成 Gate 与本地 CI 模拟并通过 PR 合入 `main`。
