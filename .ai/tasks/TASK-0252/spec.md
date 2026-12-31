# Task Specification

## 目标

实现确定性优先 P1 的精简查询。调用者用 aiflow advise TASK-ID --format compact 一次取得可机读的决策摘要，能识别缺失证据、需人判断、停止条件和 Gate 状态，按需再查完整报告。

## 范围

- src/aiflow/cli.py 仅为 advise 增加 compact 选项和帮助，复用现有 _write_compact_json 与命令错误处理。每次请求只调用一次 advise_task，不额外启动 Git、查询其他服务或保存缓存。
- src/aiflow/advisory_service.py 从同一次完整报告按字段白名单生成精简字典，不修改原报告。保留 task_id、lifecycle_state、merge_readiness、effective_route、effective_verification_level、execution_allowed=false、bindings 中的 subject_commit 与 worktree_dirty、全部 native_constraints 以及按原顺序排列的 advice_items。每项保留 category、condition、requires_human、evidence_refs 和原样的 suggested_next_step。保留 BLOCKED 和 ESCALATED 任务每项的 reason，避免丢失事件中的具体原因和后续限制。其他状态省略 reason，删除重复元数据。强制升级、恢复未跟踪文件及净变更撤回等分支的指引均由现有逻辑给出。禁止解析建议文案、复制分支判断或依据 requires_human 推断允许操作。保留无值、未知、过期、上下文冲突、已有漂移标记及历史状态，不新增判定或将终态当作当前放行。
- tests/integration/test_advise_command.py 以真实 CLI 和合成任务对照新旧格式，验证缺项、阻断、不授权、失败与只读行为。回归随同本次受治理功能，不包含其他维护工作。

## 非目标

不改变默认文本、完整 JSON 或其他命令，不重算审查或 Gate，不新增授权、写入、自动推进、缓存、依赖、评分或跨调用一致性机制。范围仅限同份报告的投影，不承诺并发原子快照、Git 次数或速度改进。

## 验收条件

1. compact 成功输出一行合法紧凑 JSON，既有选项输出保持原样，其他命令拒绝 compact。至少在 NEW、REVIEW 阻断、已就绪或已合并路径对照原报告，验证真实任务的精简字节数低于完整结果。
2. Gate 为 null、false 或 true 时原值保留，所有原因码、缺失条件、漂移和新鲜度信息均可核对。各类建议不丢项、不乱序，保留人工决策及证据引用。逐项比对 suggested_next_step 与证据引用，覆盖普通漂移、强制先升级、恢复未跟踪文件及净变更撤回后暂停复核，禁止省略或改写原始限制。已有 BLOCKED 或 ESCALATED 示例核对原因。不得写任务、工作树或账本。旧格式仍可取详文。
3. 验证真实入口、定向 pytest、Ruff、格式、mypy、git diff --check、范围与路由，独立设计和实施审查。正式验证按分类执行，全量测试、核心综合和分支各至少 85%、差异至少 90%，Gate 和当前 PR 必需检查按仓库要求执行。

## 禁止动作

不得修改策略、权限、验证门槛、无关工作树及历史记录。禁止直接推送主分支、部署、删除、导出秘密、付费调用与未授权外传。重型验证只在获授权的外部 CPU 环境执行。交付仅在常设授权及全部适用条件满足时办理。

## 错误行为

无效格式、缺失任务、原始查询拒绝或抛错时沿用现有非零失败路径，不输出部分快照。不得用默认真值填补未知结果。发现版本漂移时不复用旧结果，完整报告已标明的异常原样反映。

## 回滚

反向应用本次源码和回归测试改动，保留追加式审批与审查证据，按治理流程复验。
