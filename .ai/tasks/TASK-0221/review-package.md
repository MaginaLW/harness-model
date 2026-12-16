# TASK-0221 · 未启动验证漂移检测原语（Issue #293）

## 审核目标

核对候选提交 `026d8789136aa6fa8f42f541eefa94972cd78d58` 相对基线 `e9f65dab8c76265e83e4b59a5e80d5e77fac573e` 的未启动验证漂移检测实现、严格只读观测路径与回归测试。冻结规格见 [spec.md](spec.md)，独立设计审查 `REV-0001`–`REV-0006` 均已完整留痕并闭环（最终设计批准 `REV-0006 APPROVE`，0 项未决）；Round-1–Round-10（`REV-0007`–`REV-0016`，含 `REV-0016` `RF-017`）全部独立实现审查发现均已在本轮候选修复并闭环。

## 背景

高上下文自主执行期间多次复现「Agent 修改或同步文件后口头宣称已启动验证、实际 `tool_calls` 为空并回落 IDLE」的假执行空停故障。既有 `REC-11` 仅覆盖已写入 `verification_started`/`verification_restarted` 并进入 `VERIFYING` 的中断运行；此前缺少可在执行回合结束时机械区分“已改未启验证（`not_started`）”与 `REC-11`（`verifying`）的只读核验原语。

## 代码地图

- `src/aiflow/status_service.py`：新增 `_verification_event_facts` 与 `_verification_run_status`，在 `_current_facts` 中复用 `scope.assess_governance_only_scope` / `scope.collect_verification_changed_paths` 判定非治理面脏工作区、未同步提交与未验证 subject；在 `StatusSummary` 的第 18 位位置参数 `merge_commit` 之后追加 `kw_only=True` 的 `verification_run_state` 与 `verification_drift_reason`；并将 V2 `missing_conditions` 覆写严格门控在 `verification_run_state == "awaiting_finalization"`。
- `src/aiflow/advisory_service.py`：在 `native_constraints` 透出两项新字段并在文本输出渲染 `Verification run:`；在非终态 `MERGED`、无越界脏路径且 `verification_run_state == "not_started"` 时输出 `complete_machine_evidence` 建议项 `verification_not_started`；`FAILED` 态优先检查 `ESCALATING_FAILURE_MARKERS`，其余按先 sync 后 begin 顺序指引；漂移时抑制 `VERIFIED` 的 `final_route`、`WAITING_FOR_FINAL_REVIEW` 的 `v2_finalization` 并阻断 `APPROVED_FOR_MERGE` 的 `external_merge_pass`。
- `src/aiflow/observation.py` 与 `.ai/schemas/observation.schema.json`：在 `EvidenceReason` 与 `evidence_summary.reason_code` 枚举追加 `"not_started"`，保持决策矩阵与 `observation-decision.schema.json` 不变。
- `src/aiflow/observation_service.py`：将 `_current_facts` 的账本读取由 `load_task_record` 收紧为 `read_task_record_strict`，保证 `observe --mode dry-run/ci` 在存在挂起 `task.yaml.next` 时零写拒绝。
- 耦合测试：`tests/integration/test_status_command.py`、`tests/unit/test_advisory_service.py`、`tests/integration/test_advise_command.py`、`tests/unit/test_observation.py`、`tests/unit/test_observation_service.py`、`tests/integration/test_observation_parity.py`、`tests/unit/test_node_v2_evidence.py`。

## 语义变更

- `aiflow status --format json` 在既有 17 键基础上向后兼容新增 `verification_run_state`（闭集 7 值：`not_applicable`、`no_changes`、`verifying`、`failed`、`awaiting_finalization`、`passed`、`not_started`）与 `verification_drift_reason`（仅 `not_started` 非空：`VERIFICATION_NOT_STARTED_DIRTY_WORKTREE`、`VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT`、`VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT`）；`StatusSummary` 17 参、18 参（`merge_commit`）与关键字构造均保持兼容。
- `aiflow observe` 支持 `kind="evidence_missing"` + `reason_code="not_started"`：有效绑定 subject 下 `AUTO`/`ASK`/`REVIEW` 返回 `refuse`、`BLOCK` 返回 `record`（均 exit 2、`execution_allowed=false`）；未同步 `HEAD` 仍以 exit 1 零写拒绝；挂起 `task.yaml.next` 下 `dry-run`/`ci` 以 exit 1 拒绝且账本逐字节不变。
- Policy 2.6.0、Owner-only 路径与 `observation-decision.schema.json` 零改动；恢复手册 `docs/operations/recovery.md`（`REC-12`）与 `CHANGELOG.md` 留待合并后收尾 PR #2 交付。

## 风险

- `StatusSummary.to_dict()` 新增 2 个顶层键，若有外部消费方做严格键集合相等断言需同步认知；现有仓内键集测试已核对仅新增上述 2 键。
- 上轮候选 `999b2c0e` 在 V1 验证中暴露 `tests/unit/test_node_v2_evidence.py:554` 合成夹具缺少 `verification_passed` 事件且设 `worktree_dirty=True, dirty_paths=()`；已通过合规 `escalate -> resolve -> classify -> freeze -> REV-0006 APPROVE` 路径补齐该夹具并保留全部断言与生产守卫，原失败证据与事件均完整留痕。

## 证据

- **已验证**：绑定至 `026d8789136aa6fa8f42f541eefa94972cd78d58` 的完整 V1 验证（[evidence.json](evidence.json)）**10/10 全部通过**：`1,290 passed`、`0 failed`、`12 skipped`（受限环境/Windows 跳过项）；`src/aiflow` 综合覆盖率 **92%**、diff 覆盖率 **99%（246/247 行，1 行缺失）**；`mypy --strict` 0 错（67 文件）；Ruff check/format、`git diff --check`、合约与文档卫生检查全部通过。
- **Round-10 发现闭环（`REV-0016` `RF-017`）**：
  - `RF-017`：在 `tests/integration/test_advise_command.py` 的 `r_rev15` 夹具提交 `100755 script.sh` 与 `120000 link.txt` 后，先删除工作区 `script.sh` 再执行 `git checkout -- script.sh link.txt`，并断言 `git status --porcelain == ""`（及每轮 `reset --hard HEAD~1` 后 `git diff --name-status HEAD == ""`），确保 Linux `core.filemode=true` 环境下 `script.sh` 以 `100755` 干净落盘、不干扰 `RF-014` 符号链接断言（生产代码零改动）。
- **Round-9 发现闭环（`REV-0015` `RF-014`、`RF-015`、`RF-016`）**：
  - `RF-014` / `RF-015`：彻底移除自实现的 `_matches_subject_entry`（不再在 Python 侧模拟 `120000` 符号链接与 `core.filemode`/`0o111` 权限位比对），将 `_net_subject_to_worktree_paths` 拆分为 `(definite, ambiguous)`（其中 `ambiguous = deleted & untracked`），并在 `StatusSummary` 新增非公开字段 `restored_untracked_paths`（`repr=False, compare=False, kw_only=True`，`to_dict()` 剔除）；当不存在确定的非 `.ai/tasks/` 净改动且存在删除后未暂存恢复路径时，`advise` 明确要求先暂存或丢弃恢复路径后重跑 `aiflow status`/`aiflow advise` 复核（零 `sync`/`begin`/`verify` 指令），暂存后由 Git 原生 `git diff --name-status -z --no-renames <subj>` 精确裁决符号链接、`core.filemode` 默认值与属主执行位，已在单元及 `IMPLEMENTING`/`FAILED` 双态覆盖普通文件、`120000` 符号链接与 `100755` 可执行脚本的暂存前后回归。
  - `RF-016`：在 `advisory_service.py` 新增 `failed_escalation_required`（`residual_human_decision`，`retry_reason_or_escalation`），当 `FAILED` 存在升级失败标记且 `verification_not_started` 未发出升级指引时（含 `scope_blocked`/`subject_sync_ineligible`、越界脏路径及无漂移 `FAILED` 场景）独立输出强制 `aiflow escalate` 要求，同时继续抑制 `sync`/`begin`/`verify`，已在单元与 `FAILED` 集成测试（含 `subject_sync_ineligible` 与绑定 HEAD `MM` 抵消场景）覆盖。
- **Round-8 发现闭环（`REV-0014` `RF-011`、`RF-012`、`RF-013`）**：
  - `RF-011`：在 `status_service.py` 新增纯只读 `_matches_subject_entry`（经 `git ls-tree -z`、`git config --bool --get core.filemode` 与 `git hash-object --` 比对 `subject_commit` 对象哈希与权限位），将 `_net_subject_to_worktree_paths` 升级为 `git diff --name-status -z --no-renames <subj>` 与未跟踪列表求并并抵消“已提交删除后未暂存原样恢复”的等价文件；已在 `IMPLEMENTING` 与 `FAILED` 双态覆盖删除-原样恢复（阻断）与删除-改写恢复（放行对照）。
  - `RF-012`：将 `status_service._current_facts` 中的净差异判定扩展至全部 `not pending_sc.passed and bool(paths.worktree)` 场景（覆盖 `HEAD == subject_commit` 的 `MM` 暂存改写+工作区还原场景），确保此时仅余他任务 `.ai/tasks/` 净改动时同样标为 `sync_ineligible_paths`，已在 `IMPLEMENTING` 与 `FAILED` 双态覆盖。
  - `RF-013`：在 `StatusSummary` 新增非公开字段 `net_revert_to_subject`（`repr=False, compare=False, kw_only=True`，`to_dict()` 剔除），当净非治理差异为空（`net_sc.passed`）时由 `advisory_service._verification_not_started_step` 明确指引先提交或丢弃回退改动后重跑 `aiflow status` / `aiflow advise` 复核（不再要求 `subject_commit` 推进至 `HEAD`），同时保留 `FAILED` 升级标记优先级，已在单元及 `IMPLEMENTING`/`FAILED` 双态集成测试覆盖。
- **Round-7 发现闭环（`REV-0013` `RF-011`）**：
  - `RF-011`：在 `status_service.py` 新增 `_net_subject_to_worktree_paths` 直接计算 `subject_commit -> worktree` 精确净差异（`git diff --name-status -z --find-renames --find-copies <subj>` + `git ls-files --others --exclude-standard -z`），捕获混合回退抵消后仅余他任务 `.ai/tasks/` 路径的不可同步候选；在 `advisory_service._verification_not_started_step` 中要求 `aiflow sync` 后明确确认 `subject_commit` 推进至 `HEAD` 再执行后续 `begin`/`verify`，已在 `IMPLEMENTING` 与 `FAILED` 双态混合回退集成测试覆盖。
- **Round-6 发现闭环（`REV-0012` `RF-007`、`RF-011`）**：
  - `RF-007`：`advisory_service.advise_task` 在 `new_task_only` 生效时同步抑制旧任务的 `classification_stale`（`aiflow classify`）与 `GATE_SPEC_STALE`（`aiflow freeze`）指令，已在 `test_advisory_service.py` 覆盖并发规格/分类过期场景。
  - `RF-011`：在 `StatusSummary` 新增非公开字段 `sync_ineligible_paths`（`repr=False, compare=False, kw_only=True`，`to_dict()` 剔除），基于 `(*paths.attestation, *paths.worktree)` 统一检测提交前脏工作区与提交后 `subject..HEAD` 仅改动其他任务 `.ai/tasks/<OTHER>/**` 的不可同步候选；在 `advisory_service.py` 输出独立 `subject_sync_ineligible`（`repair_in_scope`，明确区别于 `allowed_scope` 越界 `stop_out_of_scope`）并抑制 `sync`/`begin`/`verify`，已在单元及 `IMPLEMENTING`/`FAILED` 提交前后集成测试覆盖。
- **Round-5 发现闭环（`REV-0011` `RF-007`、`RF-010`、`RF-011`）**：
  - `RF-007`：Node 3.2.0 V2 新任务恢复路径改用 `<NEW-TASK-ID>` 生成 `verify` 命令，且在 `new_task_only` 条件下抑制旧任务的 `implementation_review`、`code_approval` 与 `reverification` 建议，已在 `test_advisory_service.py` 覆盖三态及 `code_approval` 路径。
  - `RF-010`：`verification_policy_unavailable` 改为独立于 `scope_blocked` 输出，确保 Policy 缺失与范围阻断同时发生时仍保留该 `retain_unknown` 诊断并继续抑制全部 `verify` 指令。
  - `RF-011`：`status_service._current_facts` 对齐 `git_context.py:518` 同步资格规则，当 `subject..HEAD` 仅改动其他任务 `.ai/tasks/<OTHER>/**` 账本（即使显式在 `allowed_scope` 内）时将不可同步路径并入 `committed_scope_oos`，确保 `advise` 在 `IMPLEMENTING` 与 `FAILED` 均输出 `committed_scope_out_of_scope` 并抑制 `sync`/`begin`/`verify`。
- **Round-4 发现闭环（`REV-0010` `RF-004`、`RF-007`、`RF-010`、`RF-011`）**：
  - `RF-004`：`advisory_service._add_condition_advice` 将 `verification_result` 门控在 `not scope_blocked and policy_known`，在 `VERIFYING` 存在越界/未知脏路径时抑制 `aiflow verify --finalize`（干净 `VERIFYING` 保持 `REC-11`），并在 `test_advise_command.py` 补齐 `APPROVED_FOR_MERGE` 未知脏路径集成测试。
  - `RF-007`：Node 3.2.0 V2 三态恢复指引新增 `head_matches_subject` 校验，当 `VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT` 且 `observed_head != subject_commit`（如任务级 attestation 提交超前、`sync` 不会推进导致同任务 `classify` 报 `CLASSIFICATION_GIT_MISMATCH`）时直接指引新开任务准备新 installed mutations 后再 `verify`。
  - `RF-010`：将 `policy_known` 扩展至全部验证相关条件（含非漂移 `IMPLEMENTING` `no_changes` 与 `VERIFYING`），Policy 缺失时统一 Fail-Closed 输出 `verification_policy_unavailable`（`retain_unknown`）且抑制全部 `aiflow verify` 指令。
  - `RF-011`：在 `StatusSummary` 追加非公开单快照字段 `committed_scope_oos`（`repr=False, compare=False, kw_only=True`，`to_dict()` 剔除），对 `base..HEAD` 候选提交路径按 `cache_patterns=()` 严格校验；当已提交越界修改（含任务目录脏文件并存场景）或提交范围未知时输出 `committed_scope_out_of_scope` / `committed_scope_unknown` 并抑制 `sync`/`begin`/`verify`，已在 `IMPLEMENTING` 与 `FAILED` 集成测试覆盖。
- **Round-3 发现闭环（`REV-0009` `RF-004`、`RF-007`、`RF-009`、`RF-010`）**：
  - `RF-004`：`advisory_service._add_reverification` 与 `_add_condition_advice` 统一以 `verification_run_state == "not_started" or bool(dirty_oos) or unknown_dirty` 抑制全部旧验证/同步/finalize 指令（含 `APPROVED_FOR_MERGE` 存在越界或未知脏路径时不再泄漏 `reverify_evidence` / `reverify_fallback`），已在单元与集成测试断言完整 `advice_items` 列表。
  - `RF-007`：Node 3.2.0 V2 三态恢复指引完整说明 `aiflow escalate` -> `aiflow resolve`（含适用授权）-> `aiflow classify` -> 所需 ASK `answer` 及/或设计审查 + `approve --type spec` 到达 `READY_TO_IMPLEMENT` 后再 `aiflow begin`（或新开任务），并在 `test_advisory_service.py` 覆盖 `final_route`、`reverification`、`code_approval` 与 `external_merge`。
  - `RF-009`：`advisory_service._dirty_oos` 向 `assess_scope` 透传 `repository_root`，恢复对允许路径名下越界符号链接的拦截，已在单元与集成测试补齐回归。
  - `RF-010`：在 `StatusSummary` 追加非公开快照字段 `policy_kind`（`repr=False, compare=False, kw_only=True`，`to_dict()` 剔除）并彻底移除 `advisory_service.py` 的二次 `load_policy_bundle` 读取；当 Policy 无法确立（`"unavailable"` 或 `None`）时 Fail-Closed 输出 `verification_policy_unavailable`（`retain_unknown`）且零可执行 `verify` 指令。
- **Round-2 发现闭环（`REV-0008` `RF-003`、`RF-004`、`RF-007`、`RF-008`）**：
  - `RF-003`：在 `StatusSummary` 追加非公开快照字段 `worktree_scope_paths`（`repr=False, compare=False, kw_only=True`，`to_dict()` 剔除，保持 19 键与 17/18 参位置构造兼容），由 `summarize_task` 通过 `getattr(ctx, "worktree_scope_paths", None)` 一次性捕获并彻底移除 `advisory_service.py` 中的二次 `collect_git_context` 读取；当 `worktree_dirty=True` 且无任何路径信息时由 `unknown_dirty` 阻断可操作漂移建议。
  - `RF-004`：`advisory_service._add_condition_advice` 与 `_add_reverification` 在 `verification_run_state == "not_started"` 漂移时彻底抑制全部冲突旧验证/同步指令（`implementation_result`、`impl_subject_sync`、`finalization`、`verification_evidence`、`reverify_subject_sync`、`reverify_evidence`、`reverify_fallback`），并在 `test_advisory_service.py` 与 `test_advise_command.py` 断言完整 `advice_items` 列表。
  - `RF-007`：`advisory_service._verification_not_started_step` 区分 Node 3.2.0 V2（`node_v2=True`），在 `VERIFIED`、`WAITING_FOR_FINAL_REVIEW` 与 `APPROVED_FOR_MERGE` 态明确指出直接 `verify` 会触发 `VERIFY_STATE_INVALID` 且 `sync` 保持当前状态，指引先按需提交/同步后经 `aiflow escalate` -> resolve/classify/begin 重入 `IMPLEMENTING` 并准备新的 installed mutations 再执行 Node V2 `verify`，已在 `test_advisory_service.py` 覆盖三态与完整列表断言。
  - `RF-008`：`advisory_service._dirty_oos` 显式传入 `cache_patterns=()` 对齐 Verification/Status/Gate 严格范围规则，并在 `test_advise_command.py` 覆盖受跟踪 `.coverage` 与 `pkg/a.pyc` 重命名至允许目标 `renamed.txt` 的越界拦截回归。
- **Round-1 发现闭环（`REV-0007` `RF-001`–`RF-006`）**：
  - `RF-001`：`status_service._current_facts` 的 `AiflowError` 兜底将 `subject_non_gov` 设为 `True`，并在 `test_status_command.py` 对 `HEAD == subject == base` 干净基线 `IMPLEMENTING` 覆盖两类失败均 Fail-Closed 为 `VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT`。
  - `RF-002`：`advisory_service._add_condition_advice` 在 `verification_run_state == "not_started"` 时抑制冲突的旧 `retry_reason_or_escalation` 建议项，并在 `test_advisory_service.py` 断言完整 `advice_items` 列表。
  - `RF-003`：`advisory_service._dirty_oos` 合并 `collect_git_context(repository_root).worktree_scope_paths`（回退 `dirty_paths`），并在 `test_advise_command.py` 覆盖暂存重命名（越界源路径 -> 合法目标路径）输出 `worktree_dirty_out_of_scope` 且抑制 `verification_not_started`。
  - `RF-004`：`advisory_service._verification_not_started_step` 区分 `--actor <VERIFIER>` 并在 Node Policy 下按级别附加 `--node-materials <SHA256>` 与 V2 `--installed-mutations <IMUT-ID>`，已在 `test_advisory_service.py` 回归覆盖。
  - `RF-005`：`test_observation_parity.py` 构造真实可由 `load_task_record` 恢复改写的挂起 `task.yaml.next` 转换夹具，在 `dry-run` 与 `ci` 两种只读模式下断言 `STATE_MATERIALIZATION_MISMATCH` 与账本逐字节不变，随后证实 `load_task_record` 确会恢复改写。
  - `RF-006`：`test_status_command.py` 为 `VERIFIED` 与 `APPROVED_FOR_MERGE` 均基于真实通过证据覆盖治理面独立 attestation 提交（`observed_head != subject_commit` 保持 `passed`）及后续非治理修改 -> 未同步提交 -> `sync`（`observed_head == subject_commit` 转为 `not_started`）完整路径。
- **未验证**：远端 Linux `ai-quality-gate` CI 需待推送 PR 后执行；`docs/operations/recovery.md`（`REC-12`）与 `CHANGELOG.md` 属安全文档面，留待本 PR 合入后随收尾 PR #2 验证交付；V1 隔离运行跳过的 12 项用例包含 5 项未配置外部 Codex 可执行文件测试、6 项未配置 Node 材料测试及 1 项 Windows 冒号文件名测试。

## 审核问题

1. 5 个活动非 `VERIFYING` 状态的漂移优先级、事件先后规则（含 `FAILED` 后 `sync`、V2 重跑 `--abandon` 残留旧证据、`IMPLEMENTING` 改动后回退双同步及 provisional `verification_checked`）是否严格 Fail-Closed 且与 `REC-11`（`VERIFYING`）无混淆？
2. `observe --mode dry-run/ci` 在挂起 `task.yaml.next` 场景下是否确实零写拒绝，且 `StatusSummary` 17/18 参位置兼容与 19 键 JSON 契约是否无回归？
3. 交付边界五项自检结论：
   1. 目标与关键假设是否清楚：是，全部需求与边界均已冻结在 `spec.md` 并经 `REV-0006 APPROVE`。
   2. 是否已核实语言标准库与代码库既有复用机会：是，直接复用 `scope.assess_governance_only_scope`、`scope.collect_verification_changed_paths`、`task_service.ESCALATING_FAILURE_MARKERS` 与 `read_task_record_strict`。
   3. 各修改模块是否存在更简单的直接实现：否，逻辑收敛在纯函数 `_verification_event_facts` / `_verification_run_status` 与 1 行 `read_task_record_strict` 替换，无冗余抽象或新增依赖。
   4. 新增抽象、分支或配置项是否均有当前明确依据：是，全部状态值与分支均直接对应 Issue #293 与 `REV-0001`–`REV-0016` 审查发现，diff 覆盖率 99%（246/247 行，远超 90% 门禁）。
   5. 是否只触及了任务范围边界内的文件：是，`scope` 检查通过，全部修改严格位于 `allowed_scope` 12 项文件及 `.ai/tasks/TASK-0221/**` 内。

## 推荐结论

建议 APPROVE。最终放行取决于独立实现审查结论、代码批准、本地 Gate 及当前 PR 头的远端 `ai-quality-gate` 必需检查。
