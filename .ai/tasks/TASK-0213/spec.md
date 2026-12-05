# Task Specification

## 目标

从受控模板 `.ai/templates/ask.md` 第 5 行移除已退役的打断评价编号表述（`；提问附带 \`A01\` 编号。`），保留单一决策问题描述、2—4 个选项、6 个必填字段以及冻结到规格的要求。

## 范围

- 唯一允许修改的模板文件：`.ai/templates/ask.md`（仅替换第 5 行 `描述需要用户选择的单一问题及影响；提问附带 \`A01\` 编号。` 为 `描述需要用户选择的单一问题及影响。`，保留原有行尾换行符、标题、选项数量要求、字段定义及选择记录冻结要求）。
- 任务账本文件：`.ai/tasks/TASK-0213/**`（不含 `logs/` 目录），用于记录事实、分类、冻结、审查上下文、审查记录、审批、验证证据与交接包。
- 直接原地编辑目标模板，无需新增脚本或辅助抽象。

## 非目标

- 不修改 `AGENTS.md`、`.ai/policy/**`、`.ai/schemas/**`、`src/**`、`tools/**`、`.github/**`、`docs/**` 或 `tests/**`。
- 不修改 `.ai/templates/` 下的其他模板文件。
- 不在本任务中处理安全分支文档清理或测试新增（留待后续独立任务/PR）。

## 验收条件

1. `.ai/templates/ask.md` 第 5 行为 `描述需要用户选择的单一问题及影响。`，不再包含 `A01` 字样，且保留 2—4 个选项、`option_id`/`description`/`benefit`/`cost`/`risk`/`recommended` 6 个必填字段以及冻结到规格要求。
2. 模板与文档集成检查通过：`pytest tests/integration/test_templates_and_policy.py tests/integration/test_doc_hygiene.py tests/integration/test_agent_entry_files.py -q`、`ruff check .`、`ruff format --check .`、`git diff --check` 全部退出码为 0。
3. AI Flow `V1` 验证、`scope`、`validate` 与 `gate` 全部通过，`resolve_task.py --route` 正确识别为 `TASK-0213`。

## 禁止动作

- `deploy`、`delete`、`secret_export`、`paid_external_call`。
- 修改任务白名单之外的受控或非受控文件、放宽门禁或绕过独立审查。
- 在任何受追踪文档或账本中写入本机路径、用户名、主机名或未决占位符。

## 错误行为

- 若路由分级不是 `REVIEW / V1`，立即停止并向协调者上报阻塞。
- 若独立设计或实现审查未给出 `APPROVE` 或存在 `open` 状态的 `critical`/`high` 问题，必须在允许范围内修复后重新送审或升级，不得带病推进。
- 若 `validate`、`scope`、`verify` 或 `gate` 任一检查失败，拒绝提交或合并。

## 回滚

- 本任务修改完全可逆：在分支合并前可使用 `git checkout -- .ai/templates/ask.md` 恢复模板改动；若已合并，可通过标准 `git revert` 提交反向还原 `.ai/templates/ask.md` 的单行变更。
