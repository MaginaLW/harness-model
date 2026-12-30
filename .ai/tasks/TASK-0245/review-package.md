# TASK-0245 Windows 通用验证执行器进程树清理与止损

## 审核目标

复审 `f6959c345ffdbd95de15356791bbc82c84895113..6bb823330c44ba9874f90465be934f9eceddcecd`（重点核查 `140a0aa6..6bb82333` 对 `REV-0002` `RF-001`/`RF-002` 的修复）与第 3 轮完整 V2 预审证据，确认 Windows 通用验证执行器超时后可靠终止整棵受管 Job 进程树、清理 5 秒共享预算涵盖终止与写端关闭且绝不在超预算后误判确认、`run_node_process` 在入核前严格拒绝非整数或 `None` 输出上限，且全面满足 V2 定向变异安全隔离与 Node 11 键闭集回执契约。

## 背景

旧版通用验证路径在 Windows 下依赖 `taskkill.exe` 降级，受限环境下复现超时返回后后代写入进程仍继续存活。`TASK-0245` 在 `main@f6959c34`（`v0.6.3`）建立完整 `REVIEW / V2` 任务并冻结规格 `7ef240bd`，经独立设计审查 `REV-0001 APPROVE` 与 `spec` 审批后完成 6 文件初版实现 `140a0aa6`。

- 第 1 轮本地 V2（`41ba71e5`）因 61 字符临时根触达 Windows 260 `MAX_PATH` 导致 6 项 `test_node_*` 失败与 1 项瞬时超时，已留档于 `a2cba068`。
- 第 2 轮短路径本地 V2（`02dfddbd`，`140a0aa6`）全绿通过（`1,440 passed`、`96%` 差异覆盖、`5/5` 变异 `killed`），随后跨家族独立实施审查 `REV-0002`（`codex-gpt6-reviewer`）返回 `REQUEST_CHANGES`，检出两项真实契约缺陷：`RF-001`（`high`，清理 5s 截止点设在终止与写端关闭之后、循环先判 `completed()` 未先检超时且未截断休眠）与 `RF-002`（`medium`，`run_node_process` 放行 `max_output_bytes=None` 未在启动前拒绝）。
- 我们如实留痕 `REV-0002`（`cf99a79e`），在允许的 6 文件范围内提交修复 `e363dda6` + `6bb82333`、同步 `subject_commit = 6bb82333`、关闭 `RF-001`/`RF-002`（`REV-0002-r0002`/`r0003`），经独立终审批准第 3 轮动作 `action-v2-targeted-mutation-03.json`（`2c1ab0d8`），并在经历一次宿主服务端重启（按 `REC-11` 干净放弃并确认 `action-03` 未消费，`c7cc1df1`）及所有者确认重启后，完成第 3 轮短路径本地 V2 全部 14 项检查与 5/5 变异验证。

## 代码地图

- `src/aiflow/process_runner.py`：抽离共享 Win32 Job 生命周期私有层，保留 `_run_child(argv, cwd, env, timeout)` 原签名；Node 入口维持 `0x08080404`、1 MiB 上限与 11 键闭集回执，并在入核与建进程前严格校验 `type(max_output_bytes) is int and 0 < max_output_bytes <= 1024 * 1024`（闭环 `RF-002`）；通用 Windows 入口采用 `0x08080604`、首次恢复前固定单调截止点、双流公平排空、先解析后脱敏写日志，进入清理阶段即固定唯一 `stop_dl = monotonic() + 5` 涵盖 `TerminateJobObject`/`TerminateProcess` 与 `close_writers(best_effort=True)`，`now >= stop_dl` 优先拒绝超预算完成并以 `min(0.005, stop_dl - now)` 截断休眠（闭环 `RF-001`），移除 `taskkill.exe` 降级；POSIX 保持 `os.killpg` 不变。
- `src/aiflow/verification_service.py`：`_execute_plan` 命中 `RUNNER_CLEANUP_UNCONFIRMED` 立即停止后续派发，本地 V2 阻断新增 `_targeted_mut` 采集且新增外部执行与授权消费均为 `0`；`_upgrade_v2_pre_evidence` 在快照前无条件锁定 `conclusion = "failed"`；保留 `MUT-V2-002` 与 `MUT-V2-005` 跨模块调用契约。
- `src/aiflow/evidence.py`：`decide_evidence_conclusion` 最高优先级扫描全体检查的 `RUNNER_CLEANUP_UNCONFIRMED` 返回 `"failed"`；并发写日志失败安全置空悬空引用并记录 `check:<check_id>:RUNNER_LOG_WRITE_FAILED`；保留 `validate_v2_snapshot` 靶点不变。
- `tests/unit/test_process_runner.py`：保留 `test_timeout_kills_child_process_tree` 与 `{0, 138}` 断言，补齐参数/最小环境/大流与无 shell 核验。
- `tests/unit/test_runner_windows_contract.py`：覆盖跨平台 `FakeKernel` Job 生命周期、清理故障注入、大流与 Node 1 MiB 回归，并在 `e363dda6`/`6bb82333` 新增 `RF-001`（终止耗尽 5s 预算拒判确认、写端关闭后休眠按余量截断、预算内终止确认）与 `RF-002`（`None`/布尔/非正/超限/字符串启动前拒绝）4 组回归用例。
- `tests/unit/test_cleanup_unconfirmed_contract.py`：覆盖 `RUNNER_CLEANUP_UNCONFIRMED` 全链路优先级、派发计数、0 新增变异消费、预审快照锁定失败、终结拒绝与 Gate 拒绝。

## 语义变更

- Windows 通用验证命令统一经独占不可继承匿名 Job 托管并强制 `KILL_ON_JOB_CLOSE`；清理阶段统一纳入单次 5 秒预算（涵盖终止调用、写端关闭与完成观察），超预算或任意关闭失败均锁定 `cleanup="unknown"`、`RUNNER_CLEANUP_UNCONFIRMED`、`returncode=None` 并停止同轮后续派发与变异消费。
- `run_node_process` 恢复并强化对 `max_output_bytes` 的严格整数 `1..1048576` 启动前校验（拒绝 `None` 与布尔等非法值），其余公共接口、POSIX 路径、Node 11 键回执、`.ai/policy/`、`evidence.schema.json` 与 5 份 `REVIEWED_INPUT_SHA256` 锁定文件均完全兼容不变。

## 风险

- 本机第 3 轮正式 V2 在 Windows x64 运行，Linux/POSIX 全量测试与 `ubuntu-latest` 90% 差异覆盖率及 CI 重放须在推送 PR 后由远端 `ai-quality-gate` 最终把关。
- 5 秒共享清理预算无法约束操作系统内核同步调用的最坏延迟，但通过在超预算或无法确认清理时 fail-closed 止损阻断后续派发与 Gate 放行来消除静默残留风险。

## 证据

- **已验证（阶段 B 轻量定向与三代实机，`6bb82333`）**：Ruff、格式化、mypy、`git diff --check` 全 `0`；受影响 4 套单测（含新增 4 组 `RF-001`/`RF-002` 回归）共 `130 passed in 28.65s`；三代实机 `build/local/preparation/test_windows_writer.py` 带 `conftest`（`2 passed in 8.19s`）与 `--noconftest`（`2 passed in 8.17s`）全绿。
- **已验证（阶段 C 第 3 轮正式本地 Windows x64 V2，独立验证者 `verifier45`，动作 `2c1ab0d8`，运行 `run-20261230T161156170568Z`）**：
  - 14/14 必需检查全过，`conclusion = "passed"`，`verification_snapshot_sha256 = 013a81db937eb6e674b84b9df9a2fdacfbc840c32d4b9dbfa9fbd7b3611f523e`；
  - 共享全量覆盖率 pytest：`1,450 passed, 12 skipped, 0 failed in 1,238.71s`；核心综合覆盖率 `93%`（分支 `88.43%`），差异覆盖率 `96%`（`evidence.py` `100%`、`process_runner.py` `96.3%`、`verification_service.py` `100%`，`199/206` 行）；
  - 定向变异 `MUTRUN-20261230T163242Z-2e45c5147fd34d4e`：`MUT-V2-001..005` `5/5 killed`（`mutation_evidence_sha256 = 3af8d2761d7eb5f4f8349c1379658048f65da3b5e556612b8c0410a9f8db3bb1`），`consume_targeted_mutation_evidence` 独立重放通过；
  - 5/5 `REVIEWED_INPUT_SHA256` 锁定文件逐字节未变，`loaded_engine_matches` 通过，与最新 `main` 试合并零冲突。
- **未验证场景**：12 项依赖外部工具/环境变量或非 Windows 路径的跳过用例，以及 `ubuntu-latest` 远端 `ai-quality-gate`（须在 PR 推送后实测通过方可合入）。

## 审核问题

请审核者重点核验以下问题及交付边界五项自检：

1. 目标与关键假设是否清楚：`RF-001`（进入清理即固定 5s 截止点、超预算优先拒绝确认、休眠按余量截断）与 `RF-002`（`run_node_process` 入核前严格整数 1..1048576 校验）是否彻底闭环？
2. 是否已核实语言标准库与代码库既有复用机会：新增校验与清理预算逻辑是否最小化复用既有私有层而无冗余分支？
3. 各修改模块是否存在更简单的直接实现：清理循环与边界测试是否清晰直接、无隐藏竞态或回归？
4. 新增抽象、分支或配置项是否均有当前明确依据：是否零新增外部依赖/装饰器/开关，严格守住 `MUT-V2-002`/`MUT-V2-005`/Node 11 键闭集与 5 份哈希锁红线？
5. 是否只触及了任务范围边界内的文件：实施变更严格限于 `allowed_scope` 6 文件，3 轮追加式账本、收据与 7 份第 3 轮变异产物是否完整且零 `logs/run-*` 或隐私路径泄露？

## 推荐结论

建议 `APPROVE`：`REV-0002` 检出的 `RF-001` 与 `RF-002` 已在 `6bb82333` 彻底修复闭环并通过第 3 轮完整 V2 预审证据（`verification_snapshot_sha256 = 013a81db...`、`1,450 passed`、`96%` 差异覆盖率、`5/5` 变异 `killed`），无未决缺陷；请独立复审后给出 `REV-0003 APPROVE`，随后由 `verifier45` 执行 `verify --finalize`、依常设授权登记 `code` 审批并通过本地 Gate 与远端 `ai-quality-gate` 交付。
