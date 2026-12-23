# Task Specification

## 目标

让只读 `aiflow advise` 按阶段解释当前评审，复审通过后消除旧的返工提示，保留独立审批要求。

## 范围

- 仅改 `src/aiflow/advisory_service.py`、`tests/unit/test_advisory_service.py`、`tests/integration/test_advise_command.py`。
- 复用审批与 Gate 使用的 `latest_review_assessment` 判断当前上下文。按 `latest_review_event_from_log` 选取各阶段最后登记的评审及其最新修订。评审文件列表按 ID 排序，不能据此推断先后。

## 非目标

不新增停止规则、输出字段、依赖或开关。不改 Policy、审批、Gate、评审服务、激活与性能策略。

## 验收条件

运行 `python -m pytest tests/unit/test_advisory_service.py tests/integration/test_advise_command.py`，覆盖以下行为。

1. 在临时仓复现 TASK-0229 的设计评审顺序。REV-0001 要求修改，重新冻结规格并解决 RF-001 后，REV-0002 通过。此时不再提示设计返工或缺评审，仍须 `spec_approval`。
2. 设计与实现分别覆盖 `REQUEST_CHANGES` 后有效复审通过及其逆序。当前可采纳的 `APPROVE` 或 `APPROVE_WITH_CONDITIONS` 只消除本阶段评审提示，保留适用的 `code_approval`、验证与最终确认。当前要求修改或存在未解决的高危、严重问题时保留返工提示，仅引用当前修订。仅解决问题不改变原评审结论。
3. 覆盖跨阶段交错和 ID 与登记顺序相反的情形。`FAILED` 时已被取代的修改意见不能单独充当重试证据，保留现有失败详情、验证与升级判断。
4. 文本与 JSON 建议一致，执行前后任务文件逐字节相同。`execution_allowed=false`，`permission_effect` 与 `ledger_effect` 均为 `none`。

## 禁止动作

建议不得触发审批、执行、写账或变更生命周期。不得改写历史任务、部署、删除、导出密钥或调用付费外部服务。

## 错误行为

评审缺失、上下文过期，或结论不可采纳且未触发返工时提示补评，禁止回退到旧通过记录。未登记记录、事件与修订冲突、损坏或读取失败按现有契约拒绝，禁止吞错或推断通过。仅在外部输入与 I/O 边界处理错误。

## 回滚

反向应用本任务的三文件差异并重跑相关检查。保留追加式任务记录。
