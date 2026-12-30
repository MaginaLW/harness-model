# TASK-0245 Windows 通用验证执行器进程树清理与止损

## 审核目标

审查 `f6959c345ffdbd95de15356791bbc82c84895113..140a0aa67644fc86ecc1d88b1c426d6bd187b253` 的 6 文件受治理实施与全部 V2 验证证据，确认 Windows 通用验证执行器超时后可靠终止整棵受管 Job 进程树、清理无法确认时无条件止损并锁定整轮失败，且严格满足 V2 定向变异安全隔离与 Node 11 键闭集回执契约。

## 背景

旧版通用验证路径在 Windows 下依赖 `taskkill.exe` 降级，在受限环境下复现超时返回后后代写入进程仍继续存活并落盘标记文件。`TASK-0245` 在 `main@f6959c34`（`v0.6.3`）建立完整 `REVIEW / V2` 独立任务，冻结规格 `7ef240bd`（含 2026-12-29 项目所有者直接授权阶段 C 本地单次 Windows x64 V2）并获独立设计审查 `REV-0001 APPROVE` 与 `spec` 审批后完成 6 文件实现 `140a0aa6`。

第 1 轮阶段 C（动作 `41ba71e5`）在 61 字符临时根下跑出 `diff_coverage 96%` 与 `5/5` 变异 `killed`，但因长临时路径叠加嵌套子目录和 64 字符哈希名超过 Windows 260 字符上限导致 6 项 `test_node_*` 失败，并伴随 1 项并发覆盖率子线程瞬时超时；第 1 轮失败证据与已消费收据已完整留档于 `a2cba068`。经独立对照组在短临时根下证伪代码缺陷（`7/7` 与 `3/3` 全绿）并获 2026-12-30 项目所有者直接授权后，通过 `begin --reason` 合法重入，独立终审并批准第 2 轮单次动作 `action-v2-targeted-mutation-02.json`（`02dfddbd`），在 11 字符非 Git 祖先短临时根下完成完整本地 V2 验证并全部通过。

## 代码地图

- `src/aiflow/process_runner.py`：抽离共享 Win32 Job 生命周期私有层，保留 `_run_child(argv, cwd, env, timeout)` 原签名与轻量私有分发谓词；Node 入口维持 `0x08080404`、每路 1 MiB 原始字节上限与 11 键闭集回执；通用 Windows 入口采用 `0x08080604`（含 `CREATE_NEW_PROCESS_GROUP`）、首次恢复前固定单调截止点、双流无上限公平分块排空、先按未脱敏文本解析再脱敏写日志、5 秒共享清理预算及写端/属性列表关闭失败置 `cleanup="unknown"`，移除 `taskkill.exe` 降级；POSIX 保持 `os.killpg` 路径不变。
- `src/aiflow/verification_service.py`：`_execute_plan` 命中 `RUNNER_CLEANUP_UNCONFIRMED` 立即停止后续外部派发，本地 V2 同步阻断 `_targeted_mut` 采集且新增外部执行与新增变异授权消费均为 `0`（不回滚既有消费记录，CI 模式保留已绑定 `ci_v2` 事实）；`_upgrade_v2_pre_evidence` 在计算 `verification_snapshot_sha256` 前无条件锁定 `conclusion = "failed"`；保持 `validate_verifier_actor`、`run_execution`、`validate_v2_snapshot` 跨模块导入与调用顺序契约。
- `src/aiflow/evidence.py`：`decide_evidence_conclusion` 最高优先级扫描全体检查（含可选项、局部检查与 `provisional`）的 `RUNNER_CLEANUP_UNCONFIRMED` 并返回 `"failed"`；`_check_entry` 在运行失败并发写日志失败时安全置空悬空引用并记录 `check:<check_id>:RUNNER_LOG_WRITE_FAILED`；保持 `validate_v2_snapshot` 与 `MUT-V2-005` 靶点结构不变。
- `tests/unit/test_process_runner.py`：保留 `test_timeout_kills_child_process_tree` 与 `{0, 138}` 溢出退出码断言，补齐真实参数/最小环境/大流与无 shell 核验。
- `tests/unit/test_runner_windows_contract.py`：新增跨平台 `FakeKernel` + 可控时钟契约回归，覆盖启动归属、时限不重置、5 秒共享清理预算、全部清理故障注入及双流大输出与 Node 1 MiB 回归。
- `tests/unit/test_cleanup_unconfirmed_contract.py`：新增端到端 `RUNNER_CLEANUP_UNCONFIRMED` 最高优先级、派发计数、0 新增变异消费、预审快照锁定失败、终结拒绝与 Gate 拒绝回归。

## 语义变更

- Windows 通用验证命令改由独占不可继承匿名 Job 托管并强制 `KILL_ON_JOB_CLOSE`，超时/异常/取消时终止整棵进程树；任何已创建进程在清理无法完全确认（含写端或 `DeleteProcThreadAttributeList` 关闭失败）时固定输出 `RUNNER_CLEANUP_UNCONFIRMED`、`returncode = None`，并立即终止同轮后续派发与新增本地变异消费，整轮结论在快照前锁定为 `failed`。
- 正常退出、POSIX 进程组、Node 11 键回执、`evidence.schema.json`、`.ai/policy/`、5 份 `REVIEWED_INPUT_SHA256` 锁定文件及公共 CLI 接口均保持向后兼容。

## 风险

- 本机第 2 轮正式 V2 在 Windows x64 运行，Linux/POSIX 全量测试与 `ubuntu-latest` 90% 差异覆盖率及 CI 重放须在推送 PR 后由远端 `ai-quality-gate` 最终把关。
- 5 秒共享清理预算不承诺操作系统同步调用的极端最坏延迟，但在无法确认清理时通过 fail-closed 止损阻断后续派发与 Gate 放行来消除静默残留风险。

## 证据

- **已验证（阶段 B 轻量定向与三代实机）**：`uv lock --check`、`uv sync --locked --all-extras --offline --check`、`uv pip check`、导入路径校验、Ruff、格式化、mypy、`git diff --check` 与 `resolve_task.py --route` 全绿；受影响 3 个单测 + `test_node_process.py` 共 `120 passed in 33.10s`；忽略区三代实机用例 `build/local/preparation/test_windows_writer.py` 带 `conftest`（`2 passed in 8.33s`）与 `--noconftest`（`2 passed in 8.28s`）均证实父/子/写者返回瞬态与 3 秒后全退 `138` 且无残留标记。
- **已验证（阶段 C 第 2 轮正式本地 Windows x64 V2，独立验证者 `verifier45`，动作 `02dfddbd`，运行 `run-20261230T150940232783Z`）**：
  - 14/14 必需检查全过，`conclusion = "passed"`，`verification_snapshot_sha256 = e37782709ebacebda75e9e454f68b2b73d37f63c62f6f6e73160e15bcde9961d`；
  - 共享全量覆盖率 pytest：`1,440 passed, 12 skipped, 0 failed in 1,475.49s`；核心综合覆盖率 `93%`（分支 `88.44%`），差异覆盖率 `96%`（`evidence.py` `100%`、`process_runner.py` `96.1%`、`verification_service.py` `100%`）；
  - 定向变异 `MUTRUN-20261230T153425Z-ad3a2334dfcfd407`：`MUT-V2-001..005` `5/5 killed`（`mutation_evidence_sha256 = 9bed6de4c91ed2a453654323e4054afad49cbbbdccce6e40c2f2f2adcac5149e`），`consume_targeted_mutation_evidence` 独立重放通过；
  - 5/5 `REVIEWED_INPUT_SHA256` 锁定文件逐字节未变，与最新 `main` 试合并零冲突。
- **未验证场景**：12 项依赖外部工具/环境变量或非 Windows 路径的跳过用例，以及 `ubuntu-latest` 远端 `ai-quality-gate`（须在 PR 推送后实测通过方可合入）。

## 审核问题

请审核者核验以下问题及交付边界五项自检：

1. 目标与关键假设是否清楚：Windows Job 生命周期、单调截止点、双流排空及 `RUNNER_CLEANUP_UNCONFIRMED` 止损契约是否与冻结规格 `7ef240bd` 完全一致？
2. 是否已核实语言标准库与代码库既有复用机会：是否充分复用 `process_runner.py` 既有 Win32 Job 绑定与句柄白名单，无重复造轮子？
3. 各修改模块是否存在更简单的直接实现：新增共享私有层与失败止损逻辑是否克制清晰、无冗余状态分支？
4. 新增抽象、分支或配置项是否均有当前明确依据：是否零新增外部依赖、零策略/Schema/开关膨胀，且严格守住 `MUT-V2-002`/`MUT-V2-005`/Node 11 键闭集与 5 份哈希锁红线？
5. 是否只触及了任务范围边界内的文件：实施提交 `140a0aa6` 是否严格限定于 `allowed_scope` 6 文件，第 1/2 轮治理账本与 7 份变异产物是否完整且无 `logs/run-*` 或隐私路径泄露？

## 推荐结论

建议 `APPROVE`：实施提交 `140a0aa6` 与第 2 轮完整 V2 预审证据（`verification_snapshot_sha256 = e3778270...`、`1,440 passed`、`96%` 差异覆盖率、`5/5` 变异 `killed`）全面满足冻结规格全部验收条件与安全隔离硬红线；待独立实施审查确认无开放高/严重缺陷后，由 `verifier45` 执行 `verify --finalize`、依常设授权登记 `code` 审批并通过本地 Gate 与远端 `ai-quality-gate` 交付。
