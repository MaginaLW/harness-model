# TASK-0246 审查与验证记录

## 独立代码审查

审查者 codex-code246，实施提交 32459d92，结论 REQUEST_CHANGES。审查时正式 V1 尚在执行。以下问题经独立内存样例及临时仓再次复现，均要求在继任任务实施审查时复核。

| 编号 | 严重度 | 问题 | 证据位置 |
| --- | --- | --- | --- |
| RF-001 | high | 批准事件可能与实际批准记录不一致。批准早于评审登记、批准列表为空或决策单元不符时仍放行。核对登记顺序与逻辑身份，保留批准去重。 | src/aiflow/gate.py 第 213–259 行 |
| RF-002 | medium | 设计退回后，IMPLEMENTING、FAILED、VERIFYING 仍可能提示验证、重试或完成验证。 | src/aiflow/advisory_service.py 第 579–607、834–858 行 |
| RF-003 | medium | 等待最终审查时设计退回，Gate 建议重复规格和代码批准，当前状态不允许直接批准规格。 | src/aiflow/gate.py 第 143–145 行 |

## 全量验证

TASK-0246 的 V1 结果为 failed。一次共享 pytest 执行有 1342 项通过、38 项跳过、1 项失败。唯一失败为 test_verification_evidence_flow.py 的 test_v0_v1_evidence_reproduction_and_gate 之 REVIEW V1 分支。原夹具只构造 approvals.json，缺少设计评审及 spec_approved 事件。处理方式为显式扩大复审范围并使用正常审批路径，保持原有通过断言及严格门禁。原任务保持 BLOCKED，见其 [证据](../TASK-0246/evidence.json)。
