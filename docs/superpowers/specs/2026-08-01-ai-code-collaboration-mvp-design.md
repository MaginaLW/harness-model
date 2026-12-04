# AI 代码协同系统阶段一 MVP 实施设计

> 日期：2026-08-01 | 状态：已完成阶段一交付（详细历史原文保留于 Git 标签 `archive/pre-slim-80-b2eebdbf`）

## 1. 目标与边界

在仓库中交付可安装、可测试、可审计的 Python CLI（`aiflow` / `python -m aiflow`，Python >= 3.11），形成纵向最小闭环：创建任务 → 拆解决策单元 → 确定分流（`AUTO` / `ASK` / `REVIEW` / `BLOCK`）与独立验证等级（`V0` / `V1`）→ 完成 `ASK` 决定或 `spec` / `code` / `action` 批准 → 运行检查并生成绑定 `subject_commit` 的 `evidence.json` → 本地与 CI 共享同一 `aiflow gate` 裁决。

阶段一明确不做：真实模型 API 调用、连续风险评分/概率学习、V2/V3、多模型编排、自动执行 push/merge/deploy/delete 或跨机状态同步。

## 2. 核心设计原则

1. **程序裁决，模型辅助**：Agent 生成材料，核心程序负责校验、规则、状态机与 Gate。
2. **Policy 是单一规则来源**：CLI、Skill、Hooks 与 CI 不各自复制规则。
3. **单元分流与独立验证**：每个决策单元独立分类（安全优先级 `BLOCK > REVIEW > ASK > AUTO`），`route` 与 `verification_level` 独立计算，只允许自动升级、禁止自行降级，默认保守失败。
4. **版本强绑定与无自引用**：批准与证据绑定 `subject_commit`、规格摘要与 Policy 摘要；仅治理目录变更的 attestation commit 不改写被审代码，CI 在最新 HEAD 重验。
5. **适配层保持轻薄 & 重复问题优先 CLI 化**：`AGENTS.md`、Skill、Hooks 与 CI 只调用核心接口；以黄金样例固定语义，按章退出条件顺序推进。

## 3. 核心接口、状态机与产物

- **CLI 命令**：`start`、`classify`、`freeze`、`answer`、`approve`、`begin`、`escalate`、`verify`、`status`、`gate`、`close`。
- **单任务持久化（`.ai/tasks/TASK-xxxx/`）**：`task.yaml`（物化状态、身份与 `base_commit`/`subject_commit`）、`classification.json`、`events.jsonl`（追加式事件日志，Gate 校验重放一致性）、`spec.md`、`review-package.md`、`approvals.json`、`evidence.json`、`logs/`。
- **主状态机**：`NEW` → `CLASSIFIED` → `WAITING_FOR_ASK` / `WAITING_FOR_SPEC_REVIEW` / `READY_TO_IMPLEMENT` / `BLOCKED` → `IMPLEMENTING` → `VERIFYING` → `VERIFIED` / `FAILED` / `ESCALATED` / `BLOCKED` → `WAITING_FOR_FINAL_REVIEW` / `APPROVED_FOR_MERGE` → `MERGED`。
- **验证与门禁**：`V0`（contract、scope、lint/format、smoke）与 `V1`（加 unit/regression、mypy、分支覆盖率 85% 与 `diff-cover` 90%，覆盖产物隔离到任务 `logs/` 或 CI 临时目录）；GitHub Actions 解析唯一任务后运行 `aiflow verify --ci` 与 `aiflow gate --evidence`。

## 4. 七章结构与阶段一验收（12 项）

| 章节 | 交付内容 | 对应验收索引 |
|---|---|---|
| Ch 1 工程基线与契约 | 包骨架、Schema、Policy、模板、四类黄金样例 | [阶段一验收矩阵](../../implementation/phase-01-acceptance-matrix.md) |
| Ch 2 任务记录与状态 | 原子存储、状态机、`start/begin/status/close` | [chapter-02](../../implementation/chapter-02-task-state.md) |
| Ch 3 分流与验证引擎 | 表驱动规则、`classify`、`AUTO/ASK/REVIEW/BLOCK`、`V0/V1` | [chapter-03](../../implementation/chapter-03-routing-verification.md) |
| Ch 4 治理交互流程 | `freeze/answer/approve/escalate`、AUTO 预检、BLOCK 恢复 | [chapter-04](../../implementation/chapter-04-governance-workflows.md) |
| Ch 5 验证与证据闭环 | 统一执行器、`evidence.json`、版本失效规则 | [chapter-05](../../implementation/chapter-05-verification-evidence.md) |
| Ch 6 Agent 与 CI 集成 | `AGENTS.md`、`ai-flow` Skill、薄 Hook、`ai-quality-gate.yml` | [chapter-06](../../implementation/chapter-06-agent-ci.md) |
| Ch 7 试点与阶段一基线 | 四个真实试点、Quickstart、恢复手册与验收矩阵 | [phase-01-acceptance-matrix](../../implementation/phase-01-acceptance-matrix.md) |

阶段二至四后续演进（结构化审核/V2、V3 与模型路由、独立编排器）受各自进入门与退出条件约束；阶段二记录见[阶段二设计](2026-08-22-phase-02-review-verification-design.md)。
