# Task Specification — TASK-0220

## 目标

修复仓库级 Codex 权限切档与退出时的原始文件丢失风险，校准配置冲突检查，隔离本机状态。W0 冻结现有权限，W1 不扩大权限。
三个档位都限制网络并保留全部敏感路径拒绝规则。aiflow-readonly 只读，aiflow-safe-surface 和默认 aiflow-workspace 仅允许非治理面编辑。受治理源码、任务账本和授权文件维持只读。开发档扩权和默认档变更留给后续 Owner 决策。

## 范围

- 在 src/aiflow/codex_permissions.py 复用现有 TOML、哈希、备份和单文件原子写入。一次激活周期内，任意次正常切档后执行一次 rollback 都要恢复该周期开始前的文件字节和缺席状态。旧版收据按其可证明的原始快照处理。切档与回滚均校验当前内容，识别漂移。对可捕获的部分写入错误补偿，保证恢复后可重试。
- 在同一模块及 src/aiflow/cli.py 修正 approval_policy 类型、权限表结构与合法正整数 glob_scan_max_depth 识别。生成权限配置为递归拒绝模式显式设置扫描深度 6，保留 7 条拒绝模式，说明有限深度边界。check 增加可选 --user-config 只读比对用户层与项目层新旧 sandbox 配置并存，单独给出风险提示，不能宣称运行态一定使用其中一层。无参数时不读宿主配置。
- tests/unit/test_codex_permissions.py 仅同步与上述行为不可分离的契约及故障回归。.gitignore 仅排除仓库根 .codex 下激活收据与备份，保留 config.toml 与 rules 的可见性。
- W1C 独立测试走单独安全变更，隔离临时仓库和临时 CODEX_HOME，验证真实 App Server 权限发现、临时会话选档及 Windows MXC 读写。无模型请求，缺少能力时明示未验证。

## 非目标

不改变 Policy、权限档位、Git 门禁、真实仓库或用户配置。不新增依赖或服务，不处理外部发布、权限扩展或桌面人工试用。不承诺断电后的跨文件事务。

## 验收条件

1. 缺失键、损坏备份、元数据或哈希不符及人为漂移在 dry-run 和 apply 时拒绝且不改文件。多次切档后一次回滚恢复首次原件，再次回滚幂等。第二个文件及收据写入故障均验证补偿与重试。
2. 非法配置被拒，合法扫描深度与官方二进制解析结果相符，跨层组合有诊断，不回显敏感值。预览不落盘。临时仓库用 git status 和 git check-ignore 核对状态隔离及回滚干净。
3. 运行 python -m pytest tests/unit/test_codex_permissions.py tests/integration/test_codex_permissions_cli.py -q、完整 aiflow verify TASK-0220、独立实现审查及 gate。保留覆盖率、Ruff、格式、mypy、git diff --check 及 PR CI 门禁。W1C 单独核验，不以解析成功代替真实运行。

## 禁止动作

禁止激活真实项目、改写全局权限、授权文件、旧账本、降低门禁、部署、破坏性删除、泄密、付费调用或标签操作。仅常设授权范围内按条件提交候选分支、PR、合并与后续收尾。

## 错误行为

缺失必需字段不能解释为原文件不存在。只对已验证确实不存在的快照移除本周期所建的受管文件。补偿失败显式报告且保留恢复依据，不覆盖未知内容。检查失败不放行，范围变动先升级。

## 回滚

在临时仓库逐文件核实退出结果。实现回退通过受审 revert 恢复原实现与忽略规则，保留本地快照和追加式审计记录。
