# Task Specification

## 目标

Windows 通用验证命令超时时立即终止整棵受管进程树，限时核实清理结果。超时始终失败。清理无法确认时，本轮验证失败并停止后续派发，已取得的失败事实仍可核查。

## 范围

本任务基于最新 `main`（`f6959c345ffdbd95de15356791bbc82c84895113`，已发布 `v0.6.3`）建立完整的 `REVIEW / V2` 端到端受治理实施任务，承接旧基线 `TASK-0239`（`fa9ce6641bfb249360b187b2633435e15507dca3`）与留档任务 `TASK-0243`（因放弃云端窗口并在已有纯治理提交后触发 `spec_changed`，命中受测试锁定的 `CLASSIFICATION_GIT_MISMATCH` 不变量而本地留档）已收敛的设计与实现契约。因 `src/aiflow/classification_service.py` 锁定 `HEAD == subject_commit` 且 `base_commit` 不可变，本任务按引擎原生指引独立建单，**绝不沿用** `TASK-0239`、`TASK-0243` 或任何历史任务的审查结论、分类、冻结摘要、审批、动作凭证或旧版观测；须在 `TASK-0245` 内全新完成独立设计审查、`spec` 审批、范围受控实施、单次动作审批、独立验证者完整本地 V2 验证、独立实施审查、`verify --finalize`、`code` 审批、Gate 与交付闭环。

`DU-001` 已完整声明 `spec_approval`、`code_approval`、`action_approval` 与全部四项 V2 验证要求（验收、集成、定向变异、独立验证者），满足 `src/aiflow/mutation_evidence.py` 的 `_unit_supports_targeted_mutation(DU-001)` 判定。完整本地 V2 必须由与实施者 `impl45` 不同的独立验证者执行，定向变异另需 `action_approval`。实施提交同步后，单次 `targeted_mutation_v2` 动作文件 `action-v2-targeted-mutation-01.json` 须绑定本任务、`DU-001`、当期 `classification_input_sha256`、冻结规格 SHA-256、策略 SHA-256、基线提交、同步后的实施提交、有效期与动作摘要，经独立审查通过后再依规则审批。缺失、过期、错绑或已消费的授权不得启动，五个既定变异（`MUT-V2-001..005`）均须由当前证据确认 `killed`。登记需求不授予权限。

基线区间 `fa9ce664..f6959c34` 事实与前置依赖现状如下：

- 目标三个源码文件与 `.ai/policy/`（`policy_version: 2.6.0`，`policy_sha256: d664125e3ff172ab4e9ffb0b142eaa21f96953c6e067618dc4434f3ca4b039ff`）在该区间零改动。
- 区间内已合入 `TASK-0237`（PR #343，`src/aiflow/mutation_evidence.py` Windows 无硬链接 `os.rename` 修复，已消除 Windows 沙箱禁硬链接时写入 V2 变异 JSON 失败的旧阻塞）、`c4dd129e`（PR #345，`tests/unit/test_process_runner.py` 允许溢出退出码 `{0, 138}`，实施时须严格保留）、`TASK-0241`（PR #346）与 `TASK-0242`（PR #348，`v0.6.3`）。
- 独立测试草稿分支 `codex/windows-runner-test-prep` 的本地提交 `d5afc661a5982ad6f0d1bafa39f43f50aa68d47e` 尚未进入 `main`，其跟踪测试将纳入下方 6 文件范围吸收并同步修补 `runner-test-preflight` R1 独立审查指出的两项阻塞缺陷。
- 忽略区实机验收材料 `build/local/preparation/test_windows_writer.py`（SHA-256 `7b917d0ed1c29ed44edb327edac5d76ec525fc5cbe50de870c99c259a6e3de6d`）及 `build/local/preparation/baseline.md`（SHA-256 `3c33c32c05a80c62ef55a0660dd3cae80097b30d70bbb9254e9fb7f3bd922389`）已原样复制到本任务隔离 worktree 的忽略区供 Windows 实机复验，检出提交不能恢复这两份材料，亦不纳入受治理提交范围。

参照 `TASK-0237`、`TASK-0241` 与 `TASK-0210` 先例，为在仅运行 `ubuntu-latest` 的 CI 中满足不可放宽的 `src/aiflow` 90% 差异覆盖率门槛并保证当前候选自身达标（不依赖后续测试 PR 补过），本任务将直接覆盖新增受治理行为的紧耦合单测与三个目标源码纳入同任务 `allowed_scope`。允许改动严格限定于以下 6 个文件及本任务账本：

1. `src/aiflow/process_runner.py`：抽取共享 Win32 Job 生命周期私有层，复用既有 Win32 绑定、受限句柄白名单（`[NUL, stdout_w, stderr_w]`）、管道、挂起创建、Job 归属核验与 5 秒共享清理预算，同时修补 `DeleteProcThreadAttributeList` 失败时未对已创建进程置回 `cleanup="unknown"` 的缺口，并确保在清理阶段先终止受管目标再尽力关闭残留写端且写端 `CloseHandle` 失败时对已创建进程锁定 `cleanup="unknown"`。保持两类调用契约严格隔离：Node 入口保留 `creation_flags = 0x08080404`、含准备阶段的计时、每路 1 MiB 原始字节上限、首超字节判定及 11 键闭集回执；通用 Windows 入口使用 `creation_flags = 0x08080604`（增加 `CREATE_NEW_PROCESS_GROUP`）、首次恢复前固定一次单调截止点、双流无上限公平分块排空（仅双流均无新字节可读时休眠且每轮复查时限）、UTF-8 替换解码与 CRLF/孤立 CR 统一换行，先按完整未脱敏文本解析再脱敏独占写日志，并在 `cleanup="unknown"`、`timed_out` 或 `exec_err` 时强制将公开 `ProcessResult.returncode` 置为 `None`。保留 `_run_child(argv, cwd, env, timeout)` 原名与 4 位置参数签名及轻量私有分发谓词，使 Ubuntu CI 可直接通过 `_node_kernel`、`FakeKernel`、`monotonic` 与 `sleep` 驱动通用 Windows 状态机；POSIX 保持 `os.killpg` 进程组路径，移除 `taskkill.exe` 降级；写日志按流跟踪失败、最佳努力清理半成品并置空缺失流引用。
2. `src/aiflow/verification_service.py`：在 `_execute_plan` 收到 `RUNNER_CLEANUP_UNCONFIRMED` 后立即停止本轮后续外部派发（未执行普通检查由证据层投影为 `unverified / VERIFICATION_NO_RESULT`，保留既有 `VERIFICATION_TOOL_MISSING`）；本地 V2 早停时阻断 `_targeted_mut` 采集并改用未验证投影，确保新增外部执行与新增变异授权消费均为 0，绝不回滚既有已消费记录；CI 模式原样保留已绑定的 `ci_v2` 变异事实；`_upgrade_v2_pre_evidence` 在计算 `verification_snapshot_sha256` 前优先检查全体检查中的 `RUNNER_CLEANUP_UNCONFIRMED` 并无条件锁定 `conclusion = "failed"`。
3. `src/aiflow/evidence.py`：`decide_evidence_conclusion` 最高优先级扫描全体检查中的 `RUNNER_CLEANUP_UNCONFIRMED`（含可选项、局部检查与 `provisional`），命中即返回 `"failed"`；`_check_entry` 在主因为运行失败且并发写日志失败缺失引用时安全置空悬空引用、保留主因并在 `unverified_scenarios` 记录 `check:<check_id>:RUNNER_LOG_WRITE_FAILED`，同时保持对非空日志引用的防穿越与存在性校验及公开 `ProcessResult`、`evidence.schema.json` 兼容。
4. `tests/unit/test_process_runner.py`：原样保留 `test_timeout_kills_child_process_tree`（1 秒超时、2 秒写入、返回后 3 秒断言）与 `c4dd129e` 的 `{0, 138}` 溢出退出码断言；吸收 `wc1` 的通用参数与大流测试，并同步修复 R1 两项阻塞缺陷——（a）在子进程脚本中直接回显真实 `os.environ` 与 `sys.argv`，POSIX 端以非侵入式 `Popen` 与 `communicate` 观察器核验实际传入的 `env`、`timeout` 与 `shell=False` 且放行辅助调用，Windows 端反向断言不调用 `Popen` 并核验 `CreateProcessW` 标志与最小环境，结合 `FakeKernel` 核验单调截止预算；（b）废弃误截非主命令且在 Windows 切换后成空操作的全域 `_check_shell_free_launch`。
5. `tests/unit/test_runner_windows_contract.py`：新增并扩展 `wc1` 契约用例，在 Ubuntu 与 Windows 双平台均通过 `FakeKernel` 与可控时钟驱动通用 Windows 状态机与清理故障注入（含 `0x08080604` 标志、挂起入组、成员核验、恢复前截止、根先退/双流先 EOF 仍等整树、临界完成判超时、5 秒共享清理预算、终止无效/查询失败/写端残留/瞬时与持续写端关闭失败/句柄与属性列表关闭失败、双流超过 1 MiB 完整收集及 Node 1 MiB + 1 字节回归）。
6. `tests/unit/test_cleanup_unconfirmed_contract.py`：新增独立单测文件，覆盖 `evidence.py` 与 `verification_service.py` 在共享 pytest、必需项、可选项、局部检查、V2 与并发写日志失败场景下的 `RUNNER_CLEANUP_UNCONFIRMED` 最高优先级、派发计数、0 新增变异授权消费、预审快照锁定失败、终结拒绝与 Gate 拒绝。

V2 定向变异安全隔离硬红线（实施期必须严格遵守）：

- **严禁修改 5 份 `REVIEWED_INPUT_SHA256` 哈希锁定文件**（`src/aiflow/mutation_protocol.py` 声明：`.ai/mutations/phase-02-critical-manifest.json`、`tests/unit/test_policy.py`、`tests/integration/test_verify_command.py`、`tests/integration/test_mutation_manifest_contract.py`、`tests/unit/test_evidence.py`）；所有针对 `evidence.py` 与 `verification_service.py` 的新测试必须落在非锁定测试文件（如 `tests/unit/test_cleanup_unconfirmed_contract.py`）。
- **严禁在 3 个目标源码文件中为模块级函数添加非白名单包装装饰器**（如 `@lru_cache`、`@functools.wraps`），以满足 `src/aiflow/mutation_materials.py` 中 `loaded_engine_matches` 的代码对象校验。
- **严格保护 `MUT-V2-005` 靶点与消费者**：保持 `src/aiflow/evidence.py` 中 `verification_snapshot_sha256`、`validate_v2_snapshot`（唯一顶层 `FunctionDef`、唯一 `if` 条件 `not isinstance(snapshot, str) or snapshot != verification_snapshot_sha256(evidence)` 且直接 `raise ContractError(..., code="EVIDENCE_SNAPSHOT_STALE")`）、`prepare_v2_pre_evidence` 与 `finalize_v2_evidence` 不受破坏；保持 `src/aiflow/verification_service.py` 直接导入并以全局符号名 `validate_v2_snapshot` 调用。
- **严格保护 `MUT-V2-002` 跨模块消费者契约**：保持 `src/aiflow/verification_service.py` 直接导入 `validate_verifier_actor`（身份恒等于 `verifier_service.validate_verifier_actor`）与 `run_execution`（身份恒等于 `process_runner.run_execution`），并在 `verify_task`、`_verify_node_local`、`_finalize_v2_task` 中直接以全局符号名调用；保持 `verify_task` 中 `validate_verifier_actor` 严格早于 `parse_verification_plan`、`_start_local_verification` 与 `_execute_plan`，且三者保持模块级可替换。
- **严格保护 `run_node_process` 11 键闭集回执**（`process_id`、`creation_time_filetime`、`terminate_requested`、`created_suspended`、`assigned`、`initial_membership`、`resumed`、`job_empty`、`stdout_eof`、`stderr_eof`、`closed`）不被增删改名。

## 非目标

不改变 POSIX 进程组语义、Node 或变异调用方的公共接口、`.ai/policy/`、审批机制、`evidence.schema.json`、CI 工作流配置、锁定依赖或 5 份 `REVIEWED_INPUT_SHA256` 锁定文件。不引入通用进程框架、新开关、原始输出落盘或新的通用输出上限。不修改无关文档（`docs/`、`README.md`、`CHANGELOG.md`）或纯安全侧非耦合测试（继续保持独立 PR）。不触碰或删除旧 WIP worktree、历史分支、根目录未跟踪模板或 `archive/*` tags。此任务独立于 W1 交付和 W2，不启动 W2。

## 验收条件

以下均为实施候选必须通过的检查，不得用旧版观测或设计结论替代当前候选证据：

1. **启动与归属。** Windows x64 下每次通用启动独占不可继承的匿名 Job，设置并回读 `KILL_ON_JOB_CLOSE`。使用 `CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_UNICODE_ENVIRONMENT | EXTENDED_STARTUPINFO_PRESENT`（`0x08080604`），保留标准输入可用性（`NUL` 只读句柄）及受限标准句柄白名单 `[NUL, stdout_w, stderr_w]`。先入组，再用 `IsProcessInJob` 与活动数为 1 确认归属，关闭父端多余写句柄后才恢复线程。模拟绑定不可用、外层 Job 禁止嵌套、入组失败、成员不符、恢复失败，验证无未受管执行或重试。其他架构须核对绑定能力，不能安全运行时明确失败。
2. **时限与回收。** 通用命令首次恢复前按原预算固定一次单调截止点。两路公平分块排空并每轮复查时限，根先退、双流先 EOF 或持续输出均不得重置预算；截止瞬间同时观察到完成仍按超时处理。超时、运行异常和取消立即请求 `TerminateJobObject`。所有清理等待共用一个最多 5 秒的预算，禁止无界等待。根句柄已发信号、Job 活动数为零、双流均 EOF、全部句柄与属性列表均释放才可确认清理（含写端关闭失败与 `DeleteProcThreadAttributeList` 失败对已创建进程置 `unknown`）。注入终止无效、成员或退出查询失败、写端残留、句柄或属性列表关闭失败，核实无重复释放、未知状态不放行。受控等待限时不承诺操作系统同步调用的最坏延迟。
3. **实机与模拟（明文区分内部确认与外部双节点观测）。**
   - 原样保留 `tests/unit/test_process_runner.py::test_timeout_kills_child_process_tree`（1 秒超时、2 秒写入、返回后 3 秒断言），Windows 环境下须通过。
   - 独立三代实机用例 `build/local/preparation/test_windows_writer.py` 在 Windows 环境下加载候选源码运行，明文区分两层契约：（a）**执行器内部清理确认**——根句柄已发信号、Job 活动数为 0、双流 EOF、句柄与属性列表均释放，通用入口对外固定返回 `failed / RUNNER_TIMEOUT` 与空退出码；（b）**外部三代实机同钟双节点观测**——先证实写入者已就绪且父、子、写入者三代曾同时存活，持有预先打开的原始进程句柄，以同一单调时钟记录返回瞬态（如实记录 Windows 内核 `ActiveProcesses == 0` 与外部预开句柄 0ms 信号间可能存在的极短内核异步观测），并在返回后 3 秒观察窗内核对三代句柄 100% 以退出码 `138` 退出且无标记。没有就绪证据即失败，严禁按 PID 重找进程或静默放宽断言。
   - Ubuntu 实跑通过 `FakeKernel` 驱动通用 Windows 状态机及全部 Job 清理故障用例，并通过 POSIX 全量回归。跳过、只运行 Node 对照或只解析依赖均不计实测。
4. **输出和兼容。** 覆盖带空格、引号、中文和 shell 元字符的路径与参数，保持原搜索顺序、无 shell、工作目录约束、最小环境、私有临时目录、`COVERAGE_FILE` 与共享执行去重，完整闭环 `wc1` R1 两项断言缺陷。通用双流各超过 1 MiB 仍完整，按 UTF-8 替换无效序列并将 CRLF 与孤立 CR 统一为 LF；按完整未脱敏文本解析末尾覆盖率，对跨块敏感值脱敏后再独占写日志，残缺输出不得推导通过。Node 的准备阶段计时、`0x08080404` 标志、NUL 输入、每路 1 MiB 边界及超 1 字节判定、原始字节、身份与 11 键闭集回执保持不变，并保留 `c4dd129e` 的 `{0, 138}` 断言。
5. **端到端失败与 V2 隔离。** 在 `tests/unit/test_cleanup_unconfirmed_contract.py` 中用共享 pytest、必需项、可选项、局部检查、V2 及并发写日志失败组合验证全链路：返回值、派发计数、授权消费计数、证据模式、预审快照、终结拒绝与 Gate 拒绝。清理未确认后新增外部执行与新增变异授权消费均为 0，整轮结论在快照前锁定为 `failed`，Gate 拒绝。5 份 `REVIEWED_INPUT_SHA256` 锁定文件逐字节不变，5 项定向变异 `MUT-V2-001..005` 均由当前证据确认 `killed`。
6. **治理与验证算力分工。**
   - 验证锁定环境（`uv lock --check`、`uv sync --locked --all-extras --offline --check`、`uv pip check`）及实际导入路径指向候选 worktree，核对 `python tools/ci/resolve_task.py --route --base <base> --head <head>`。
   - 平时严守本机低负载红线，按四阶段执行验证（阶段 C 仅限下方经项目所有者直接授权的本机 Windows x64 单次正式 V2）：
     - **阶段 A（Colab CPU Linux，非 root 用户，可选预演）**：若开展迭代期 Linux 预演，经隔离 `git bundle` 切出同名分支 `codex/task-0245-windows-runner-v2` 运行全量 pytest、覆盖率、`FakeKernel` 与 POSIX 预演，严禁在 Colab 执行正式 `aiflow verify`；Linux 端最终权威全量测试、POSIX、`FakeKernel` 与 90% 差异覆盖率由阶段 D 的 `ubuntu-latest` `ai-quality-gate` 强制把关。
     - **阶段 B（Windows 本机轻量定向）**：在独立 worktree 中运行秒级定向实机（原回归与三代实机、3 个受影响单测、静态检查与路由校验），使用**无任何 `.git` 祖先目录**的系统独立临时根（避免 `tests/unit/test_initialization_git.py` 祖先发现失败）。
     - **阶段 C（所有者直接授权的本机 Windows x64 单次正式本地 V2）**：2026-12-29，因放弃云端预检窗口，项目所有者直接授权将阶段 C 改为在本机 Windows x64 独立 worktree 执行单次正式本地 V2（其余迭代期禁止未经授权回退本机重型全量验证的约束保持不变）。完成 `aiflow sync` 及独立审查批准单次动作文件 `action-v2-targeted-mutation-01.json`（绑定本任务冻结规格摘要与当前 `subject_commit`）后，在独立 worktree（Python 3.11 + `pytest==9.1.1` + 锁环境 + 同名分支 `codex/task-0245-windows-runner-v2` + 无任何 `.git` 祖先目录的独立临时根）由与实施者 `impl45` 不同的独立验证者执行单次正式本地 V2 `aiflow verify TASK-0245 --actor <independent-verifier>`；不降低任何 V2 14 项检查、5 项定向变异或覆盖率门槛，完成后核验全部 V2 账本及 7 份受 `.gitignore` 忽略的必需变异产物（`logs/action-launch-<action_sha256>.json`、`logs/MUTRUN-.../targeted-mutation/evidence.json`、`logs/MUTRUN-.../targeted-mutation/logs/MUT-V2-001..005.json`），以 `git add -f` 纳入治理提交（严禁提交 `logs/run-*` 与 `logs/action-consumption.lock`）。
     - **阶段 D（本地终结与 GitHub Actions `ubuntu-latest` CI 复验）**：完成同版本独立实施审查 `APPROVE`（绑定 `verification_snapshot_sha256`）→ 同验证者执行 `aiflow verify TASK-0245 --finalize --actor <same-verifier>` → `code` 审批 → `aiflow gate` → 依常设授权推送单一候选分支 `codex/task-0245-windows-runner-v2` 开 PR，通过远端 `ai-quality-gate`（完整测试、共享 pytest 3000 秒预算、`src/aiflow` 总与分支覆盖率各 ≥85%、差异覆盖率 ≥90%、Ruff、格式、mypy、`git diff --check` 与 5 项变异重放）。每个候选自身达标，不靠后续测试 PR 补过。

## 禁止动作

- 任务禁止动作：`deploy`、`delete`、`secret_export`、`paid_external_call`；遵循 `AGENTS.md` 常设授权边界，未经项目所有者明确决策，禁止直接推送 `main`、跨仓推送、创建 tag、强推、改写历史、删除 `archive/*` tags 或未归档 WIP、导出凭据或付费外部调用。
- 治理禁止动作：禁止绕过任务状态、允许范围、独立设计/实施审查、独立验证者、单次动作审批或 Gate；禁止沿用其他任务的审查、审批、动作凭证或证据；禁止修改 `.ai/policy/`、`evidence.schema.json` 或 5 份 `REVIEWED_INPUT_SHA256` 锁定文件；除上述经项目所有者明确授权的阶段 C 单次本机 Windows x64 正式 V2 外，禁止未经授权在本机回退重型全量验证，禁止自动重试或自我降低 V2 验证级别与质量门槛。
- 技术禁止动作：禁止逃逸外层 Job、按 PID 重找进程、降级至 `taskkill` 或单杀已运行的根进程、跳过失败用例或静默放宽断言、在 3 个目标源码中为模块级函数添加非白名单包装装饰器。

## 错误行为

- 尚未创建进程才可记为 `not_started`。仅未入组且始终挂起的进程可用原句柄单独终止，并确认退出及资源释放。已入组一律处理整个 Job。终止调用报错仍在同一 5 秒预算内收集证据并释放资源。关闭 Job、根退出或双 EOF 均不能单独证明清理；写端关闭、`DeleteProcThreadAttributeList` 或任意句柄关闭失败对已创建进程一律判 `unknown`，不因关闭 Job 句柄自动改判。
- 清理未确认时 `RUNNER_CLEANUP_UNCONFIRMED` 优先于超时、执行或日志失败，保留真实 `timed_out`，退出码为空。同一物理执行的所有检查共享这些事实。停止本轮后续派发，未执行的普通检查保留 `unverified` 和 `VERIFICATION_NO_RESULT`，已知缺工具等既有原因保留。V2 本地不再发起定向变异或消费新授权，使用既有未验证投影。CI 已绑定的事实与此前已消费记录保持原样。普通汇总和 V2 重算均须在快照前判整轮 `failed`，即使可选项投影为 `unverified` 或只选了局部检查，也不能变成 `passed` 或 `provisional`。
- 清理确认的超时仍为 `failed`、`RUNNER_TIMEOUT`、`timed_out` 为真且退出码为空，禁止重试。无超时且无残留风险的执行异常为 `RUNNER_EXECUTION_FAILED`，退出码为空。正常结束沿用真实退出码和原解析规则。单独写日志失败为 `RUNNER_LOG_WRITE_FAILED`。并发失败保留主因，最佳努力清理未完成日志并置空悬空引用，在 `unverified_scenarios` 中记录 `check:<check_id>:RUNNER_LOG_WRITE_FAILED`。诊断只保留固定阶段、耗时、错误类别与确认结果，不泄露原始参数、凭据、私有路径或完整异常。
- 范围、依赖、权限、策略或风险变化时立即暂停相关动作并按规则升级。若平台能力或前置条件妨碍验收，保留失败证据并解决阻塞，禁止自行降低验证级别。

## 回滚

进入实施前如须中止，直接保留冻结版本、追加式台账和独立审查意见。实施中未合入时可在独立分支 `codex/task-0245-windows-runner-v2` 停止推进并保留全部失败证据。合入后如须撤回，按受治理逆向变更从基线 `f6959c345ffdbd95de15356791bbc82c84895113` 恢复上述 6 个 `allowed_scope` 文件，保留无关改动、追加式事件台账、已消费单次动作收据与所有分支，重新完成验证与独立审查。回滚无法消除旧版 Windows 进程树残留风险，须在回滚记录中明确披露，严禁覆盖历史或删除既有授权消费记录。
