# Task Specification

## 目标

修复 V0、V1 REVIEW 的旧批准误放行。设计或实现评审退回、被新评审取代或更新修订后，本地 Gate、外部 CI 证据 Gate、status 和 advise 一致拒绝沿用旧批准。

## 范围

- 从主线基线完整复核 TASK-0246 已实施的改动并接续修正。将其 BLOCKED 记录、失败证据及先前评审按原样并入，禁止修改。保留原任务设计及失败历史，所有批准与验证重新绑定 TASK-0247。
- 修改 src/aiflow/gate.py、status_service.py、advisory_service.py，及 tests/integration 下的 test_gate_command.py、test_gate_parity.py、test_status_command.py、test_verification_evidence_flow.py。后一文件只修正 REVIEW 初始化夹具。各文件仅在 task.yaml 所列路径内修改。
- 复用 latest_review_assessment、latest_review_event_from_log、logical_identity 及现有逐决策单元新鲜度规则。批准事件须引用当前可采纳的阶段、评审编号、整数修订与摘要，并且该修订在批准前已登记。核实事件中的批准非空、任务及类型正确、单元和批准身份与当前批准一致。保留批准去重及同批次多单元语义。实现评审绑定本地证据，CI 另校验外部证据。
- 待合并状态缺少任一评审引用即拒绝。保留无结构化评审的旧准备记录在待合并前的兼容性。退回设计优先于推进建议。保留范围限制、漂移、强制升级和仅设计审查的约束。

## 非目标

不修改审批写入、状态机、begin、策略、CI、权限、依赖、测试门槛和 CLI 形状。不变更纯 AUTO、纯 ASK、V2 既有验证约束及 MERGED 终态，不自动重批。无新增开关或无关重构。

## 验收条件

1. 两处 REVIEW 夹具都使用真实 classify、freeze、设计评审和规格批准，保留原有 Gate 通过断言。复测 TASK-0246 的唯一全量失败用例 test_v0_v1_evidence_reproduction_and_gate 及相关集成测试。
2. 回归设计和实现两条路径。批准有效时本地与 CI 证据 Gate 可通过。相同上下文后登记较小编号的 REQUEST_CHANGES 和 high/open 后分别报告 GATE_SPEC_APPROVAL_STALE、GATE_CODE_APPROVAL_STALE，status 显示 stale 和 reverification_required。解决问题仍需复审，新通过不使旧批准复活，重新验证、复审及代码批准后可恢复。
3. 验证批准事件在评审前、批准列表为空、错误单元、错误身份、缺失引用、错误摘要、修订变化时拒绝。只差 approved_at 的等价批准仍能识别。保留独立代码审查的三条意见并逐项复核。
4. 设计退回后，已同步未验证、验证中、失败重试、等待最终审查及待合并状态均不得建议直接继续、重试、完成验证或重复旧审批。建议指向当前修订，正文和 JSON 一致，命令执行前后任务文件不变。
5. 定向 pytest 和临时 Python 仓复现后，运行 aiflow verify 全量验证、Ruff、格式、mypy、git diff --check。核心综合与分支覆盖率各至少 85%，差异覆盖率至少 90%。审查 retained 任务、路由、当前版本独立实施评审、代码批准及 Gate。交付遵守常设授权与当前候选所有必需检查。

## 禁止动作

不改写历史任务，不忽略审查发现，不部署、删除、导出凭据、付费调用、未经授权上传或直接推送 main。重型测试只在已授权的外部 CPU 上执行。

## 错误行为

外部输入及 I/O 边界的缺失、冲突和无效资料按既有契约拒绝或报错，不能回退到旧批准。内部不变量直败。禁止将失败验证、临时场景或旧版本证据充当新候选的正式验证。

## 回滚

反向应用源代码和测试差异，保留两个任务的追加式记录及失败证据，重新运行门禁。
