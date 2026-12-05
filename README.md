# AI 代码协同系统

一个面向人类与编码助手的可执行协同治理系统，通过确定性分流（`AUTO` / `ASK` / `REVIEW` / `BLOCK`）、任务状态机、`V0` / `V1` / `V2` 分级验证、版本绑定证据与 CI 门禁，使低风险改动可自动推进、高风险改动经审核并可追踪。

> 当前治理模式：仓库维护模式（`.ai/bootstrap-mode.yaml` 已激活），task-free 例外已启用。是否需要 task、升级清单及不放松要求均以 [AGENTS.md](AGENTS.md) 为唯一权威。

## 开始参与

- **维护本仓**：先查 [AGENTS.md](AGENTS.md) 的升级清单。普通维护沿用项目质量检查；进入 AI Flow 时使用[项目技能](.agents/skills/ai-flow/SKILL.md)与 `python -m aiflow --help`，按当前 Policy 与 task 状态推进。
- **接入其他项目**：从[接入指南](docs/operations/adoption.md)选取适用的项目规则，用目标仓已有命令验证。需要试运行完整引擎时，按 [Quickstart](docs/operations/quickstart.md) 在干净克隆中操作。

## 当前状态

- **已交付能力**：源码包 `0.5.1`（仓内维护版本准备完成，尚未创建 `v0.5.1` Git tag 或 GitHub Release；上个已发布版本为 [v0.5.0 Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.5.0)）、active Policy `2.6.0`；支持确定性分流、版本绑定证据、结构化审核、V2、独立 Verifier、`ai-quality-gate` CI 门禁、跨仓覆盖率与收尾校验（`aiflow.coverage_check` / `aiflow.closeout_check`）、Windows/POSIX 原子非覆盖初始化（`init install` / `upgrade` / `uninstall` / `render-python-policy`）、只读 `aiflow advise` 与 `aiflow list`。
- **明确边界**：Phase 3 仍为 `not_started`，Phase 4 依赖其退出；当前不提供 V3、真实自动评分/模型路由、通用命令拦截器或 OS 沙箱，`aiflow observe` 与 wrapper 只提供反馈和拒绝，不授予执行权（见 [Hooks](docs/operations/hooks.md)）。实时状态见[维护收尾与待办](docs/operations/maintenance-status.md)。

## 文档地图

| 文档 | 用途 |
|---|---|
| [Agent 规则](AGENTS.md) | 唯一共同权威与维护模式升级清单 |
| [AI Flow Skill](.agents/skills/ai-flow/SKILL.md) | 通用 AI Flow 工作流入口 |
| [Quickstart](docs/operations/quickstart.md) | 干净克隆安装、测试、无外部动作示例与基线重放 |
| [接入现有 AI 工作流](docs/operations/adoption.md) | 轻量接入与完整引擎跨仓边界 |
| [非覆盖初始化](docs/operations/initialization.md) | `init install` / `upgrade` / `uninstall` 与底层预览/应用 |
| [SDK 客户端与跨仓初始化方案](docs/operations/sdk-and-engine-plan.md) | SDK 单次只读审核、跨仓初始化边界与验收要求 |
| [低干预工作方式](docs/operations/low-intervention.md) | 连续推进、范围控制与必要人工决定边界 |
| [效果观察口径](docs/operations/effect-observations.md) | 观察口径、未知值边界与隐私规范 |
| [Hooks](docs/operations/hooks.md) | 本地 wrapper、`aiflow observe` 协议与平台边界 |
| [故障恢复](docs/operations/recovery.md) | `REC-01`..`REC-11` 诊断、可恢复操作与禁止操作 |
| [模型选择与代理职责](docs/operations/model-selection.md) | 运行时选型与职责独立性边界 |
| [按需反馈与回灌](docs/operations/feedback-loop.md) | 已登记试点按需反馈与回灌流程 |
| [维护收尾与待办](docs/operations/maintenance-status.md) | 当前基线状态、未完成项与暂停边界 |
| [阶段一 MVP 设计](docs/superpowers/specs/2026-08-01-ai-code-collaboration-mvp-design.md) / [实施目录](docs/superpowers/plans/2026-08-01-ai-code-collaboration-mvp-implementation-directory.md) | 阶段一架构设计与 Chapters 1–7 摘要 |
| [阶段二设计](docs/superpowers/specs/2026-08-22-phase-02-review-verification-design.md) / [实施目录](docs/superpowers/plans/2026-08-22-phase-02-review-verification-implementation-directory.md) | 阶段二审核与 V2 验证设计及 Chapters 8–13 记录 |

## 许可证

本项目采用 [MIT License](LICENSE)。
