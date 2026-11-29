# 维护收尾与待办

## 当前状态

本页只回答当前能力、版本、阻塞和下一步边界；规则以 [AGENTS.md](../../AGENTS.md) 为唯一权威，操作流程见[低干预工作方式](low-intervention.md)。历史计划和 NEW/BLOCKED 任务不是执行队列。

**当前方向：仓库维护。** 入口治理和已授权的维护收口已完成，后续按具体需求或可复现问题推进；Stage B、旧 mutation 加固、真实评分、自动审核、Desktop 附着及 Phase 3/4 继续暂停。维护交付不自动恢复这些工作，Policy、授权和质量阈值保持不变。

**G（影子验收）暂缓。** 保留现有配置，暂不新增 App。

**治理资料归属**：[治理建议](../archive/operations/HARNESS_MODEL_GOVERNANCE_RECOMMENDATIONS.md)与[执行计划](../archive/operations/HARNESS_MODEL_GOVERNANCE_EXECUTION_PLAN.md)已从 dotfiles 归入本仓，原文按规划时点保留；其中“待执行”“本次未执行”描述原文编写阶段。实际治理已由 [PR #154](https://github.com/MaginaLW/harness-model/pull/154) 合入：P0/P1/P2/P5 收口，P3/P4 按证据不实施；入口固定集合字符减少 53.62%，实际 token 与自然任务工时效果未测。Stage B 与旧加固仍停止。

### 版本与用途

| 对象 | 固定版本与用途 | 可用结论及限制 |
|---|---|---|
| 主线与原候选 | 当前 `main` 基线为 `5acd0322`（已合入 [PR #204](https://github.com/MaginaLW/harness-model/pull/204)–[PR #266](https://github.com/MaginaLW/harness-model/pull/266)，其中 [v0.5.0 GitHub Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.5.0) 发布于 `5acd0322`（annotated tag `a0927327`）并附带 wheel/sdist/`SHA256SUMS.txt` 资产；此前 [v0.4.0 GitHub Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.4.0) 发布于 `3b6c7325` 并经 [PR #261](https://github.com/MaginaLW/harness-model/pull/261) 收口，[PR #262](https://github.com/MaginaLW/harness-model/pull/262) 完成外仓 CI 模板契约对齐与历史归档，[PR #263](https://github.com/MaginaLW/harness-model/pull/263)/[#264](https://github.com/MaginaLW/harness-model/pull/264) 合入并收口 `TASK-0207`，[PR #265](https://github.com/MaginaLW/harness-model/pull/265)/[#266](https://github.com/MaginaLW/harness-model/pull/266) 合入并收口 `TASK-0208`）。[PR #185](https://github.com/MaginaLW/harness-model/pull/185) 的合并提交 `0526983f` 是 #186 候选的历史基线，包含 [PR #181](https://github.com/MaginaLW/harness-model/pull/181) / `TASK-0163`、收尾 [PR #183](https://github.com/MaginaLW/harness-model/pull/183) 和文档同步 [PR #184](https://github.com/MaginaLW/harness-model/pull/184)；随后合入的 [PR #188](https://github.com/MaginaLW/harness-model/pull/188)（`285bcee3`）记录了暂缓 G 影子验收的决定。原候选 [PR #169](https://github.com/MaginaLW/harness-model/pull/169) 已关闭，原提交 `a78bcc80` 已并入本机归档锚点 `archive/local-codex-branches-20261127`。 | 可用 `git branch -vv` 确认本地 `main` 跟踪 `origin/main`；[任务记录](../../.ai/tasks/TASK-0163/task.yaml) |
| V2 变异归因主线交付（及原候选） | 主线由 [PR #209](https://github.com/MaginaLW/harness-model/pull/209)（`TASK-0191`，合并提交 `760e0c3f`）合入；原候选 [PR #186](https://github.com/MaginaLW/harness-model/pull/186)（`TASK-0175`，`codex/mutation-attribution-0526983f` / `2dd4e8e7`，曾替代关闭 [PR #180](https://github.com/MaginaLW/harness-model/pull/180)）已关闭。 | `TASK-0191` 经独立审核、Windows V2 14/14、7 份授权公开 JSON 及 Ubuntu `ai-quality-gate` 通过并合入；原分支、`task-0175-delivery` 工作树与 `TASK-0175` 本机原件保留不动。[任务记录](../../.ai/tasks/TASK-0191/task.yaml) |
| 治理修复的收尾基线 | `main` 合并提交 `3ef032a1`。TASK-0162 的账本已记录实现合并提交 `94632d43`，状态为 `MERGED`。 | 下列源码、安装包及跨仓候选各自绑定固定提交和验收结果，即使版本号相同也须核对来源。[任务记录](../../.ai/tasks/TASK-0162/task.yaml) |
| Stage B 停止时的原主根与旧 WIP | `codex/agent-bridge-phased-adoption` / `4ab57ce5b0291ec2841c90782a751c920e284403`。 | 当时已核对八个暂存 mutation/schema 文件、TASK-0094/0095/0124 及三份未跟踪建议稿的路径和内容校验值。材料归原任务保管，不得整文件覆盖、stash、reset、clean 或当作重复删除。 |
| 已验收本地候选 | 普通安装候选 `c60b663427e73ca2d551d7a9aca2dc68b443c954`；Stage A 自有治理根。 | 原记录报告本地采用通过，不代表本维护基线含有全部候选代码，也不代表 Stage B 验收。 |
| 普通安装的本地 Node V2 | `agent-bridge-node@2` / Policy `3.2.0` 已合入 main。合并提交 `dd894e41` 交付已安装原生引擎的固定变异执行与重放。合并提交 `39898f30` 交付本地预验证、独立实现审核、同一验证者终结、代码批准与 Gate。 | #148 的必需 `ai-quality-gate` 在最终提交 `1f2f2cdf` 通过。[固定变异 #147](https://github.com/MaginaLW/harness-model/pull/147) · [本地生命周期 #148](https://github.com/MaginaLW/harness-model/pull/148) · [CI run 41427419940](https://github.com/MaginaLW/harness-model/actions/runs/41427419940) |
| source6 发布候选 | `5ce4cbd841a4656d346c9b17938a0b42d5f1d897`；[PR #150](https://github.com/MaginaLW/harness-model/pull/150) 仍打开。 | 该候选的源仓检查通过。历史记录包含 Native、7354 项测试/9 项跳过、变异及源 Gate/CI；目标 Node CI、combined Gate 与真实 agent-bridge 接入仍待验收。 |
| 已停止消费候选 | agent-bridge TASK-0017 / REVIEW / V2；原独立目标根及原任务所有者保留现场。 | 原记录为 BLOCKED，Missing: block_resolution；历史干净封账 `d1fbd37a7df351610021b0a4a509073a573d8cab` 属较早窗口，不冒称 probe5 后新 HEAD。 |

### 已完成的维护收口

- **`v0.5.0` 里程碑发布收口（`TASK-0208`）。** 在 `TASK-0207` 合入并收口（[PR #263](https://github.com/MaginaLW/harness-model/pull/263)/[#264](https://github.com/MaginaLW/harness-model/pull/264)，合并提交 `da88e4ad`）后的最新 `main` 基线 `da88e4ad` 上，`TASK-0208`（[PR #265](https://github.com/MaginaLW/harness-model/pull/265)，合并提交 `479a13d5`，Ubuntu `ai-quality-gate` [run 46270834091](https://github.com/MaginaLW/harness-model/actions/runs/46270834091) `9m36s`）已合入，并将 `pyproject.toml`、`uv.lock`（仅 `aiflow` 版本 `0.4.0 -> 0.5.0`）、`__init__.py`、`CLI_VERSION`、版本测试、`CHANGELOG.md`、`README.md` 与相关运维文档更新至 `0.5.0`；Windows V1 10/10 项通过（`5433 passed, 9 skipped`，core `91%`，diff `100%`）。随后经收尾 [PR #266](https://github.com/MaginaLW/harness-model/pull/266)（合并提交 `5acd0322`，Ubuntu `ai-quality-gate` [run 46272014269](https://github.com/MaginaLW/harness-model/actions/runs/46272014269) `11m42s`）记为 `MERGED` 并同步运维文档；经项目所有者授权并经独立发布前审计通过，于 `5acd0322` 完成 `v0.5.0` annotated tag（`a0927327`）与 [GitHub Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.5.0) 发布，附带 `aiflow-0.5.0-py3-none-any.whl`（`sha256:87197bed...`）、`aiflow-0.5.0.tar.gz`（`sha256:e11bebcc...`）与 `SHA256SUMS.txt`（`sha256:2d3000b7...`）。[任务记录](../../.ai/tasks/TASK-0208/task.yaml) · [审核包](../../.ai/tasks/TASK-0208/review-package.md)
- **已初始化外仓托管资源安全升级（`TASK-0207`）。** 在 `src/aiflow/initialization.py` 公开导出 `load_initialization_materials` 与 `build_initialization_payloads`，在 `src/aiflow/initialization_manage.py` 与 `src/aiflow/cli.py` 新增 `aiflow init upgrade`（`upgrade_initialization`）：严格拒绝非托管 `.ai/`（含本仓 `harness-model`）及半完成/损坏安装，执行与 `uninstall` 对等的全量只读安全预检（拒绝符号链接、重解析点、多硬链接、含 `RUNTIME_DIRECTORIES` 在内的大小写冲突及超 50,000 条目目录），采用非跟随链接原子替换并最后更新 `.ai/init-complete.json`；支持 `--dry-run` 零写计划、幂等 `up_to_date`、默认保守拦截本地修改的托管资源/元数据/托管 `AGENTS.md` 区块/托管 CI 文件及 `--force` 覆盖（损坏 `AGENTS.md` 标记、损坏 CI 头与新托管路径未知文件占位在 `--force` 下仍硬拦截），全程严格保留 `.ai/repository-id`、`.ai/tasks/**`、`.ai/mutations/**` 及未知用户文件；并补充 7 组单测、真实内置 wheel 端到端升级测试与运维文档（`initialization.md`、`adoption.md`、`sdk-and-engine-plan.md`、`CHANGELOG.md`）。经独立设计审核 `REV-0001` `APPROVE`、独立实现审核 `REV-0002`→`REV-0003` `APPROVE`、Windows V1 10/10 项通过（`5,433 passed, 9 skipped`，core `91%`，diff `98%`）及 Ubuntu `ai-quality-gate`（[run 46264308710](https://github.com/MaginaLW/harness-model/actions/runs/46264308710) `7m25s`）通过由 [PR #263](https://github.com/MaginaLW/harness-model/pull/263)（合并提交 `66f98fb2`）合入 `main` 并记为 `MERGED`。[任务记录](../../.ai/tasks/TASK-0207/task.yaml) · [审核包](../../.ai/tasks/TASK-0207/review-package.md)

- **一键跨仓接入与安全分档卸载（`TASK-0205`）。** 新增编排模块 `src/aiflow/initialization_manage.py` 及子命令 `aiflow init install` / `aiflow init uninstall`，支持外部 Python 仓库 `pyproject.toml` 布局自动探测（采用 `(st_dev, st_ino)` 物理去重与磁盘真实大小写解析）、仓外临时渲染便携策略、`--dry-run`、默认 `--reviewer self-install`（显式标明 `independent_approval: false`）及可选带 SHA-256 托管头的 `--with-agents` / `--with-ci` 非覆盖托管；`init uninstall` 拒绝非托管 `.ai/`、仅在静态硬编码白名单内移除未改托管对象、全量只读预检防链接/硬链接与超限目录，并提供 `--dry-run` / `--keep-history` / `--purge-history` / `--force` 分档与逆序删除（先删 `repository-id`，最后删 `init-state.json`）；同时补齐 `initialization.py` 与 `initialization_git.py` 的脱敏可读前置诊断（保留全部既有错误码与 `.ai/init-state.json` 契约，`.git/config` 不回显原文）。经独立设计审核 `REV-0001`→`REV-0002` `APPROVE`、独立实现审核 `REV-0003` `APPROVE`、Windows V1 10/10 项通过（`5424 passed, 9 skipped`，core `91%`，diff `94%`，`initialization_manage.py` 分支覆盖率 `94%`）及 Ubuntu `ai-quality-gate`（[run 46216241880](https://github.com/MaginaLW/harness-model/actions/runs/46216241880) `6m42s`）通过由 [PR #256](https://github.com/MaginaLW/harness-model/pull/256)（合并提交 `ac91670d`）合入 `main`，并随收尾 [PR #257](https://github.com/MaginaLW/harness-model/pull/257)（合并提交 `2a2f98c6`，Ubuntu `ai-quality-gate` [run 46216908221](https://github.com/MaginaLW/harness-model/actions/runs/46216908221) `10m35s`）记为 `MERGED`。[任务记录](../../.ai/tasks/TASK-0205/task.yaml) · [审核包](../../.ai/tasks/TASK-0205/review-package.md)
- **`v0.4.0` 里程碑发布收口（`TASK-0206`）。** 在 `TASK-0205` 及其文档同步（[PR #258](https://github.com/MaginaLW/harness-model/pull/258)，合并提交 `ad1ac7a8`）后的最新 `main` 基线 `ad1ac7a8` 上，`TASK-0206`（[PR #259](https://github.com/MaginaLW/harness-model/pull/259)，合并提交 `948c5b8c`，Ubuntu `ai-quality-gate` [run 46222493915](https://github.com/MaginaLW/harness-model/actions/runs/46222493915) `9m19s`）已合入，并将 `pyproject.toml`、`uv.lock`（仅 `aiflow` 版本 `0.3.3 -> 0.4.0`）、`__init__.py`、`CLI_VERSION`、版本测试、`CHANGELOG.md`、`README.md` 与相关运维文档更新至 `0.4.0`；Windows V1 10/10 项通过（`5424 passed, 9 skipped`，core `91%`，diff `100%`）。随后经收尾 [PR #260](https://github.com/MaginaLW/harness-model/pull/260)（合并提交 `3b6c7325`，Ubuntu `ai-quality-gate` [run 46223339017](https://github.com/MaginaLW/harness-model/actions/runs/46223339017) `10m46s`）记为 `MERGED` 并同步运维文档；经项目所有者授权，于 `3b6c7325` 完成 `v0.4.0` annotated tag（`38c25e90`）与 [GitHub Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.4.0) 发布，相关发布收口由 [PR #261](https://github.com/MaginaLW/harness-model/pull/261)（合并提交 `0f8bd4c7`）同步至主线文档。[任务记录](../../.ai/tasks/TASK-0206/task.yaml) · [审核包](../../.ai/tasks/TASK-0206/review-package.md)
- **`v0.3.3` 及以前的历史维护收口已原样归档。** 覆盖 PR #169–#253（含 `TASK-0162`～`TASK-0204`、受保护 CI 验签 v1–v3、V2 变异归因主线交付、测试运行时间优化、授权工作区卫生收口及 `v0.3.0`–`v0.3.3` 发布）以及更早期收口记录（PR #128/#131/#149/#151/#157/#158/#161/#162/#164–#167；Node V2 的 PR #147/#148 仍见上表“版本与用途”），完整正文与链接见[2026-10 至 2026-11-29 维护收口归档（v0.3.3 及以前）](../archive/operations/maintenance-status-history.md#2026-10-至-2026-11-29-维护收口归档v033-及以前)。

### agent-bridge 阶段 B 当前收尾

**完整接入未完成，最新手动主探针5失败后已封账停止。** 最新失败为 L exit1、空 `AssertionError`，仅能定位至启动身份/绑定区域；具体断言和根因仍 UNKNOWN。临时 Process 策略已恢复；N 不存在、L 退出不能证明 carrier 独立性或 owned cleanup。

原件静态核对已确认，准备材料的前驱链声明与 supervisor、controller 两处检查引用的前驱层级不一致。在固定维护基线 `bdd4fef3e1ae4a331c738e07e932c4749cd05c0c` 的 `src`、`tools`、`tests` 中按精确名称核对，未发现这些私有 helper 的生产消费者，本轮 P3 生产代码修改不实施。私有修复留待原工作线恢复时核定。原执行缺少 traceback，历史实际首个异常断言仍为 UNKNOWN。静态诊断回执保留在原主根的 `build/co/campaign/stage-b/target-subject-recovery/diagnosis/static-binding-review.json`。

累计 probe5/5、policy7/8、Set14/16。LOCAL14、产品 record/verify、PR3 新同步、私有 CI 和 combined Gate 均未启动。源/目标的旧消耗、失败、UNKNOWN 与全部资源上界保留，剩余预算和未用槽位不恢复执行许可；不修复后重跑、不提出新恢复轮。PR150/PR3 在原停止记录中保持打开，本文不冒称已合并或实时远端状态。

本地失败原件：`build/co/campaign/stage-b/target-subject-recovery/probe-failure-closeout.json`（忽略目录，不能随公开文档发布）。旧根、空 worker 目录和全部原件不动。精确历史计数、额度、候选与 Windows 边界见[接入计划](../superpowers/plans/agent-bridge-integration.md)，两者均不批准恢复。

## 剩余建设主线

### 当前能力进度

| 能力 | 已有结果 | 尚缺或保持暂停 |
|---|---|---|
| Phase 1/2 治理基础 | 确定性分流、版本绑定、结构化审核、V2、独立 verifier、required CI、只读任务列表 `aiflow list`（`TASK-0198`，[PR #236](https://github.com/MaginaLW/harness-model/pull/236)/[#237](https://github.com/MaginaLW/harness-model/pull/237)）；维护模式以 AGENTS 为准。 | 无 V3、通用命令拦截、OS 沙箱或可信动作执行；批准文字不是运行时强制。 |
| 非评分准备（S0/S1） | [事实快照](effect-observations.md#固定提交的事实快照)；[正式账本回读](../archive/operations/review-feedback.md)、[PR 回读](../archive/operations/pr-feedback.md)、[只读建议](../archive/operations/review-advisory.md)已归档（脚本于 PR #166 退场）；原生只读非评分命令 `aiflow advise`（`TASK-0194`，PR #220/#221，固定 `probability_status="unestimated"`、`execution_allowed=False`、零写入 `.ai/`）已交付。 | 来源认证、实际身份、人时/费用、独立真值和原子一致性仍有 unknown；记录数不是独立样本。 |
| 离线工具（S2 局部，已归档） | [公开外部参考](../archive/operations/benchmark-reference.md)、[输入检查与原件定位](../archive/operations/review-detection-input.md)、[区间计算](../archive/operations/review-detection.md)、[合成分析](../archive/operations/review-detection-analysis.md)、[合成反馈](../archive/operations/review-feedback-simulation.md)（对应脚本于 PR #166 退场）。 | synthetic 结果不能改标为真实数据；尚无生产评分、校准或自动路由效果证明。 |
| SDK | [单次文档审核及可选上下文节点](../superpowers/specs/sdk-readonly-review.md#使用)已交付。 | 默认关闭；一次真实审核不证明长期效果，新实际调用需明确任务、输入与范围。 |
| 跨仓引擎 | main 已合并[资源包](resource-bundle.md)、[非覆盖初始化](initialization.md)（支持 Windows NTFS 与 POSIX/Linux，含 `init render-python-policy` 渲染候选策略，`TASK-0205` [PR #256](https://github.com/MaginaLW/harness-model/pull/256)/[#257](https://github.com/MaginaLW/harness-model/pull/257) 交付的一键接入 `aiflow init install`、分档安全卸载 `aiflow init uninstall` 与可读前置诊断，以及 `TASK-0207` [PR #263](https://github.com/MaginaLW/harness-model/pull/263) 交付的非破坏性安全升级 `aiflow init upgrade`）、跨仓 Python 验证（`aiflow.coverage_check` 与可配置 `--cov=<target>`）、内置资源包 wheel 端到端闭环验证与外仓 Python CI 参考工作流（[PR #235](https://github.com/MaginaLW/harness-model/pull/235)/[PR #247](https://github.com/MaginaLW/harness-model/pull/247)/[PR #249](https://github.com/MaginaLW/harness-model/pull/249)，可通过已安装包的 `python -m aiflow.closeout_check` 校验合入后的 `MERGED` 收尾 PR，无须复制 `tools/ci/resolve_task.py` 或 `.ai/bootstrap-mode.yaml`）、[Node 本地 V0/V1](node-verification.md)及[普通安装的本地 Node V2](node-verification.md#revision-2-local-v2)。 | 目标 Node CI、combined Gate 与真实 agent-bridge 接入待验收。source6 和 Stage A 的证据按上表对应版本读取。 |

### 既定离线范围的收口

现有离线范围已交付；没有新增必做准备队列。具体新需求或可复现问题才触发受影响部分的修改和检查；复用现有接口，不为填队列增加采集器、Schema 或服务。

本地遥测草稿已单独留存。Python V0/V1 的逐项验证结果保存在任务 `evidence.json` 的 `checks[]` 中。`status` 给出检查结论，`reason_code`、`timed_out` 和日志引用用于追查失败。即使进程退出码为零，检查本身仍可判定失败。[超时证据示例](../../.ai/tasks/TASK-0154/evidence.json)

### 剩余缺口与推进条件

- **已关闭的工作流标记 #197、#194。** #197（`74222ee5`）与 #194（`0bcd65db`）已按项目所有者 A1 决定关闭（被主线验签交付 #195/#198 与暂缓标记路线替代）。两者原提交（`74222ee5`、`0bcd65db`，原分支 `codex/marker-0171-main-alignment`、`codex/marker-6a4a6456-local` 已由本机归档锚点 `archive/local-codex-branches-20261127` 保全）及 `TASK-0183`（含已用完的一次正式本地 V2 记录）、`TASK-0186` 本机原件均保留不动。[原后继 #197](https://github.com/MaginaLW/harness-model/pull/197) · [原候选 #194](https://github.com/MaginaLW/harness-model/pull/194)
- **本机后继 `TASK-0188`。** 在主线 `20c0a895` 准备软件提交 `4dfb2f89` 和账本候选 `470dedba`。单次离线 Ubuntu V2 经独立审核和同一验证者定稿，14 项必需检查、5 个固定变异和本地 Gate 通过。在同一候选上的离线 `verify --ci` 回放通过 14 项必需检查、5 项维护检查和 Gate。pytest 通过 4,869 项、跳过 77 项，核心覆盖率 89.83%。回放核验 5 个已有变异，新增变异执行为零，原件与账本的前后摘要一致。原件及未签名回放摘要留在本机，候选尚未公开。离线回放的 `--ci-run-dir` 使用 `TMPDIR` 的严格子目录，输出文件位于该回放目录内。
- **签发与发布。** `TASK-0188` 的两份验收结果各自绑定上列主线与候选。生产签发（3S）与检查发布（3P0）继续 `HOLD`。主线或候选变化后须重新绑定回放证据。恢复时登记签发责任人、受信公钥指纹和专用 App。受保护工作流从主线获取验签器，摘要取该提交中的 Git 文件字节。当前合并门要求 GitHub Actions（App ID `15368`）的 `ai-quality-gate`，专用 App 的 `private-v2-receipt/verified` 若要参与合并门，须单独确定接入方式。[受保护工作流](../../.github/workflows/private-replay-receipt.yml)
- **已关闭的变异归因原候选 #186。** 原候选 `TASK-0175`（`2dd4e8e7`）现已关闭，并由 [PR #209](https://github.com/MaginaLW/harness-model/pull/209)（`TASK-0191`，`760e0c3f`）替代交付至 `main`；原分支 `codex/mutation-attribution-0526983f`、`task-0175-delivery` 工作树及 `TASK-0175` 本机原件（含 Windows 与私有 Ubuntu V2 14/14 及 7 份私有原件）保留不动。[原候选 #186](https://github.com/MaginaLW/harness-model/pull/186) · [主线交付 #209](https://github.com/MaginaLW/harness-model/pull/209)
- **暂缓的回放工作。** `TASK-0169` 的受保护验签工作流候选已通过私有 Ubuntu V2 与本地 Gate，原任务状态为 `APPROVED_FOR_MERGE`。`TASK-0170` 的单仓 GitHub App 合成检查已返回 `completed/success`，该任务依据本机 `READBACK/RESERVED/0` 诊断在 `c0fb8172` 以 `BLOCKED` 收口，剩余外部额度为 0。`TASK-0173` 的 Linux `--ci-sandbox` 隔离工作（`IMPLEMENTING`）继续暂缓，其预留的一次私有 Ubuntu 正式 V2 尚未使用。启动前须由项目所有者针对该任务、提交、规格、独立验证者及单次动作明确放行，各原任务的授权边界继续有效。[TASK-0170 合成检查](https://github.com/MaginaLW/harness-model/runs/136411424968)
- **G 的恢复条件。** 仅在确有正式切换需求时恢复影子验收。合成成功、预期拒绝、普通维护 PR 检查各保留一次，三项均未使用（0/3），每项均不重试。
- **真实观察**：B（3-A 非评分准备、3-B 独立 V3）、首用途、`review_detection`、95% 等尾区间/总宽不超过20个百分点及有限研究范围已采用，不重复请求这些决定。真实自然任务的预声明候选、旧契约、实际输入/职责/原预算、完整报告、独立裁定与预算关闭原件仍缺；`T0/T1` 未设置，不制造样本、不启动30日窗口。见[观察准备](../archive/operations/review-detection-preparation.md)、[准入](../superpowers/specs/review-detection-admission.md)。
- **宿主接入**：仍缺受支持的既有 Desktop 通道、实例绑定、实际 server/协议版本、全部返回面及接收前累计限制。既有[issue #55904](https://github.com/openai/codex/issues/55904)是回复入口，未在本轮重查回复；不重复提问、不重启已关闭读取。新材料按[核对步骤](../superpowers/specs/review-detection-host-evidence.md#维护方回复后的核对步骤)处理，齐备也不自动连接。
- **Phase 3/4**：Phase 3 仍 `not_started`；[进入输入](../implementation/phase-03-entry-inputs.md)的样本门 partial、真实 V3/统一度量 not_met 保留。3-A 单独完成不打开整体退出或 Phase 4。
- **旧 mutation 加固**：TASK-0094 范围扩大后 BLOCKED；TASK-0095 尚待规格审核，私有 CI 原件传递/重放、Ubuntu 进程树约束和旧账本隔离三个 medium 发现未关闭。旧核对仅证明 c60b663/a231941 未覆盖八文件 WIP；本轮未独立比较 source6，不能推断可丢弃；旧探针绑定有漂移，恢复前须重新核定规格、材料与消费者。TASK-0124 的资源包目标已有后继交付，旧 NEW 不倒填成功。
- **恢复决策**：本轮只完成治理；是否恢复 Stage B 或旧加固，由所有者另行决定具体目标、基线、风险和额度。治理过程中没有新授权缺口需要用旧预算填补。

## 条件性能力

完整引擎产品化、provider、固定动作可信执行及 V3 均按真实需求分别准入，详见[合同提案](../archive/operations/phase-entry-proposals-2026-10-04.md)与[两条路线](sdk-and-engine-plan.md)。Phase 4 另依赖整体 Phase 3 退出、稳定接口及实测协调需求。旧蓝图与宿主并发额度不是实现或运行许可。

## 旧工作线与证据边界

TASK-0063～0071 已归档，历史七项未全部验收，均不默认续跑。四条 pilot 验收分支、全部 archive refs、用户草稿、原失败/SPENT/partial/unknown、既有批准及编号保留。`archive/local-task0079-private-evidence` 含私有失败材料，不直接合并或公开推送。历史工具退役不授权恢复或删除原件；见[范围核对](../archive/operations/follow-up-completion-audit-2026-10-09.md)。

## 历史记录

不新建逐窗口台账。原账本、原件与固定 Git 版本保持可追溯：

- [本轮维护基线原状态全文](https://github.com/MaginaLW/harness-model/blob/5b82fc78987a63b686357c272f6dfdd4e0c6e96a/docs/operations/maintenance-status.md)：各 PR、离线合同及旧方向。
- 停止现场原状态仅在保留的原主根可读：`git show 4ab57ce5b0291ec2841c90782a751c920e284403:docs/operations/maintenance-status.md`。Stage A、A11–A50、失败/额度与 WIP 边界；正文中旧“先接入后瘦身”已由当前治理方向取代。
- [较早维护历史](../archive/operations/maintenance-status-history.md)与[归档索引](../archive/README.md)。main 原文也可用 `git show <固定提交>:docs/operations/maintenance-status.md` 读取。停止工作线提交尚未公开，远端不能检出；保留原本地分支和对象，不为导航公开其历史/私有原件。对象缺失时报精确缺口，不改写为成功。
