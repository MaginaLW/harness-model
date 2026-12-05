# Task Specification

## 目标

依据消融实验 `cond-C` 胜出方案与项目所有者 A02 选项 A 授权，精简 `AGENTS.md`（保留全部实质性 `常设授权` 边界与仅所有者决定事项）及 `.ai/templates/ask.md`、`.ai/templates/review-package.md` 模板措辞，降低代理入口文本冗余同时保持治理规则与门禁约束完整。

## 范围

仅修改以下三个受治理仓库路径（由已验证提交 `50956b77e73eaa26470d11585e89a2cdbfc1f79f` 检出完全一致的内容），以及 `TASK-0212` 账本与审核/验证产物：
- `AGENTS.md`（按 A02 选项 A 授权压缩为紧凑英文治理入口，保留 `.ai/bootstrap-mode.yaml` 维护模式、治理面路由清单、全部实质性 `常设授权` 交付/批准边界、仅所有者决定事项、Runtime 缺口说明、merge-commit 规则及 `archive/*` 保留要求，并移除不再必需的冗余文档链接）
- `.ai/templates/ask.md`（精简各节引导语并保留 `A01` 编号与必需选项字段及冻结要求）
- `.ai/templates/review-package.md`（精简各节引导语并保留全部 8 个必需章节结构及推荐结论选项）

本变更仅涉及 Markdown 文档与模板文本，不涉及代码、标准库或外部依赖调用，不修改边界校验证书或规则策略定义。

## 非目标

- 不修改 `.ai/policy/`、`.ai/schemas/`、`src/aiflow/`、`tools/`、`.github/`、`CLAUDE.md`、`pyproject.toml` 或任何代码/CI 配置。
- 不修改或放宽 `常设授权` 实质边界、仅所有者决定事项（auth/policy/branch-protection、降低阈值、`ASK`、`deploy`、`delete`、`secret_export`、`paid_external_call`、直推 `main`/跨仓、tags、强推、历史重写、删除 `archive/*`、私有材料传输）。
- 不在本任务中执行安全面未绑定文档/技能清理或新增测试文件（该部分属于后续独立 task-free PR）。
- 不新增任何配置开关、抽象层或顺手重构。

## 验收条件

1. `aiflow classify TASK-0212 --actor delivery-author` 路由为 `REVIEW / V1`。
2. 独立跨家族设计审核（`design` stage）输出 `APPROVE` 且无 `critical`/`high` 发现，记录于账本后依 A02 选项 A 及常设授权完成 `spec` 批准。
3. 仅 `AGENTS.md`、`.ai/templates/ask.md`、`.ai/templates/review-package.md` 三个业务文件发生变更，内容与 `50956b77e73eaa26470d11585e89a2cdbfc1f79f` 一致，且不包含本地绝对路径、主机名或用户名。
4. `aiflow verify TASK-0212 --actor delivery-author` 通过（`conclusion == "passed"`，全部 V1 必需检查通过）。
5. 独立跨家族实现审核（`implementation` stage）输出 `APPROVE` 且无 `critical`/`high` 发现，记录后依常设授权完成 `code` 批准。
6. `aiflow validate TASK-0212`、`aiflow scope TASK-0212`、`aiflow gate TASK-0212 --format json`（`"passed": true`）及 `python tools/ci/resolve_task.py --route --base origin/main --head HEAD`（`task_id=TASK-0212`）全部通过。

## 禁止动作

- 禁止执行 `deploy`、`delete`、`secret_export`、`paid_external_call`。
- 禁止修改允许范围（`AGENTS.md`、`.ai/templates/ask.md`、`.ai/templates/review-package.md` 及 `TASK-0212` 目录）之外的任何文件。
- 禁止忽略 `REQUEST_CHANGES` 审核发现、降低门禁阈值或删除 `archive/*` 引用。
- 禁止向仓库或提交/PR 文本写入本机名、用户名或绝对路径。

## 错误行为

- 若 `aiflow classify` 结果不是 `REVIEW / V1`，立即停止并向协调者上报阻塞。
- 若独立设计审核或实现审核结论不为 `APPROVE` 或存在 `critical`/`high` 未解决发现，立即停止并上报阻塞，不得绕过审核或强行推进批准。
- 若 `aiflow verify`、`aiflow gate` 或 `resolve_task.py` 失败，暂停合并并诊断修复或上报。

## 回滚

若合并前需回滚，在候选分支上使用 `git revert` 或丢弃未合并分支；若合并至 `main` 后需回滚，通过新建受治理回滚 PR 将 `AGENTS.md`、`.ai/templates/ask.md`、`.ai/templates/review-package.md` 恢复至合并前 `main` 基线提交，不改写或强推已推送历史。
