# 接入现有 AI 工作流

从一个已有质量检查的项目和低风险真实任务开始，先只读盘点 Git 根目录、已有修改、目标指令与 CI 验证命令（已有 `.ai/` 时可运行 `python -m aiflow init inspect --target .`），再选择接入深度。

## 选择接入深度

| 层次 | 用途与边界 |
|---|---|
| 工作约定 | 推荐起点。合并少量规则到目标既有入口，保留项目原有安全与治理规则；不安装依赖、Hook 或后台服务。 |
| 项目验证 | 沿用目标仓库已定义的测试、静态检查与 required CI；缺失时如实标缺失。 |
| 完整 AI Flow | 仅在确需确定性分流、版本绑定审批与证据 Gate 时评估；详见[非覆盖初始化](initialization.md)、[资源包](resource-bundle.md)与[Node 验证](node-verification.md)。 |

## ZCode 试点与规则片段

1. 核对目标已有 `AGENTS.md`，按需合并[项目规则片段](../../examples/adoption/project-rules.md)并检查 diff。
2. 新任务可用[试点提示词](../../examples/adoption/zcode-pilot-prompt.md)核对项目根与验证命令。
3. Codex 等其他工具遵循各自经核实的指令入口（例如 `AGENTS.md` / `AGENTS.override.md`），不假设自动加载外部 Skill。

## 已登记的外仓试点

| 项目 | 当前约定 |
|---|---|
| `r3s-VPS` | 保留现有项目规则、`docs/PROJECT_STATUS.md` 与目标仓验证命令；仅在实质问题或用户明确请求时按[反馈流程](feedback-loop.md)执行，远程/生产/敏感动作按目标仓授权办理。 |
| `ai-agent-dotfiles` | 2026-10-10 已暂停试点登记；恢复反馈试点须由所有者重新登记。 |

## 真实任务的执行与收尾

- 从脚本与 CI 核实命令、写入范围及检查边界；接口/配置变更时核对生产端到消费者真实路径。
- 分别记录本地、远端 CI 与发布的被测版本和结果（缺失写 `unknown`），不以批准数或等待时间换算人时，观察口径见[效果观察口径](effect-observations.md#下一批真实工作如何观察)。

## 完整引擎的跨仓库边界

- 普通 wheel 分发 `src/aiflow` 与[资源包](resource-bundle.md)，安装不会创建目标 `.ai`；目标仓须生成自己的 `.ai/repository-id`、Policy 与任务存储，严禁复制 `harness-model` 身份、历史账本或维护标记。
- 外仓须映射自己的质量检查与 CI（参考 [external-python-ci.yml](../../examples/adoption/external-python-ci.yml) 与 `python -m aiflow.closeout_check`），不得复制本仓 `tools/ci/resolve_task.py` 或 `.ai/bootstrap-mode.yaml`。
- 新 `NEW` 任务在 `freeze` 与 `classify` 前按[Quickstart](quickstart.md#分类前风险事实录入)使用 `facts` 录入显式风险事实；CLI 定位以最近 Git 根为准，跨嵌套 `.git`、非 Git 或 bare 仓库均拒绝。详情见[初始化用法](initialization.md)与[接入方案](sdk-and-engine-plan.md#完整引擎跨仓初始化)。
