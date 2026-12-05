# Review Package

## 审核目标

对 `TASK-0213` 的实现提交 `6445ab0e009dbeb7a1681b6014c1339384010e9b` 进行独立实现审查（`REV-0002`），确认其严格限定在受控模板 `.ai/templates/ask.md` 第 5 行移除已退役的 `A01` 编号表述，同时完整保留 `ASK` 决策模板的结构契约与 V1 验证证据。

## 背景

`TASK-0213` 为受控表面（`.ai/templates/ask.md`）的文档模板治理任务，路由为 `REVIEW / V1`。设计阶段已通过 `REV-0001`（`APPROVE`，0 个严重/高危问题）及 `project-owner` 常设授权规格审批，允许在白名单 `.ai/templates/ask.md` 内执行单行变更。

## 代码地图

- `.ai/templates/ask.md`：唯一受变更的受控模板文件，仅修改第 5 行 `## 决策问题` 正文。
- `.ai/tasks/TASK-0213/spec.md`、`task.yaml`、`classification.json`、`approvals.json`、`events.jsonl`、`evidence.json`：任务账本与 V1 验证证据。

## 语义变更

- `.ai/templates/ask.md` 第 5 行由 `描述需要用户选择的单一问题及影响；提问附带 \`A01\` 编号。` 更新为 `描述需要用户选择的单一问题及影响。`。
- 原有标题结构（`# ASK Decision`、`## 决策问题`、`## 选项格式`、`## 选择记录`）、`2—4` 个选项要求、6 个必填字段（`option_id`、`description`、`benefit`、`cost`、`risk`、`recommended`）以及选择记录冻结到规格的要求均完整保留，换行符格式保持不变。

## 风险

- 潜在风险：模板规则测试或文档卫生检查对 `.ai/templates/ask.md` 内容存在格式约束，若误删字段或破坏换行可能导致集成测试失败。
- 缓解措施：提交前已运行 `tests/integration/test_templates_and_policy.py`、`tests/integration/test_doc_hygiene.py`、`tests/integration/test_agent_entry_files.py`、`ruff` 与 `git diff --check`，随后执行完整 `aiflow verify`（V1）并通过全部 10 项必检。

## 证据

- 已验证：
  - 提交前集成与卫生检查：`pytest tests/integration/test_templates_and_policy.py tests/integration/test_doc_hygiene.py tests/integration/test_agent_entry_files.py -q`（27 passed）、`ruff check .`、`ruff format --check .`、`git diff --check` 均通过。
  - `aiflow sync TASK-0213 --actor delivery-author` 已同步提交 `6445ab0e009dbeb7a1681b6014c1339384010e9b`。
  - `aiflow verify TASK-0213 --actor delivery-author`（V1）以退出码 0 完成，`evidence.json` 记录 `conclusion: "passed"`，全部 10 项检查（`contract`、`scope`、`ruff_check`、`ruff_format_check`、`smoke`、`unit_tests`、`regression_tests`、`mypy`、`coverage_xml`、`diff_coverage`）均为 `passed`。
- 未验证：
  - GitHub 远端 PR 创建后的 CI 流水线结果（将在提交账本并推送创建 PR 后在远端执行与观察）。

## 审核问题

- 请确认 `.ai/templates/ask.md` 的改动是否严格符合 `spec.md` 边界、保留了全部必需决策结构且 V1 证据有效？并附带交付边界五项自检结论：

- 目标与关键假设是否清楚？是，仅移除已退役的 `A01` 编号提示词并保留全部 `ASK` 决策格式与冻结契约。
- 是否已核实语言标准库与代码库既有复用机会？是，直接原地编辑现有受控模板并复用 `aiflow` 既有验证链，无重复实现。
- 各修改模块是否存在更简单的直接实现？无更简单替代，仅对 `.ai/templates/ask.md` 第 5 行做单行精确替换。
- 新增抽象、分支或配置项是否均有当前明确依据？无任何新增抽象、分支、开关或依赖。
- 是否只触及了任务范围边界内的文件？是，代码提交仅修改 `.ai/templates/ask.md`，任务目录仅更新 `TASK-0213` 账本与证据。

## 推荐结论

APPROVE：实现变更严格限定于 `.ai/templates/ask.md` 单行文本清理，保留了所有模板契约与行尾格式，且 V1 全量验证 10 项必检均已通过。
