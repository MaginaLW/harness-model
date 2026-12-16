# Task Specification — TASK-0221

## 目标

为 Issue #293 落地确定性、Fail-Closed 的「未启动验证漂移（unstarted verification drift）」只读检测与观测原语：当 Agent 修改工作区或提交/同步新候选版本却未真正调用 `aiflow verify`（无活跃 `verification_started`/`verification_restarted`、无匹配当前候选的有效 `evidence`）便空停（IDLE）时，在 `aiflow status --format json`、`aiflow advise` 与 `aiflow observe` 暴露与 `REC-11`（`VERIFYING` 验证中断）明确区分的确定性状态与 reason code，杜绝静默放行、旧通过证据掩盖漂移或误判为验证进行中。

## 范围

- `src/aiflow/status_service.py`：
  - 新增纯函数 `_verification_event_facts(events)` 与 `_verification_run_status(...)`，基于事件先后顺序、当前 `evidence` 状态及经 `scope.assess_governance_only_scope` / `scope.collect_verification_changed_paths` 判定的非治理面脏工作区、未同步提交与未验证 subject 事实，确定性计算 `verification_run_state`（闭集 7 值：`not_applicable`、`no_changes`、`verifying`、`failed`、`awaiting_finalization`、`passed`、`not_started`）与 `verification_drift_reason`（仅在 `not_started` 时非空，按优先级取 `VERIFICATION_NOT_STARTED_DIRTY_WORKTREE`、`VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT`、`VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT`）。
  - 生命周期与事件先后规则（覆盖 `RF-001`、`RF-002`、`RF-006`、`RF-007`）：
    - 前实施/阻断态（`NEW`、`CLASSIFIED`、`WAITING_FOR_ASK`、`WAITING_FOR_SPEC_REVIEW`、`READY_TO_IMPLEMENT`、`BLOCKED`、`ESCALATED`）及终态 `MERGED` 恒返回 `("not_applicable", None)`。
    - `VERIFYING` 恒返回 `("verifying", None)`，严格与 `REC-11` 隔离。
    - 其余 5 个活动态（`IMPLEMENTING`、`FAILED`、`VERIFIED`、`WAITING_FOR_FINAL_REVIEW`、`APPROVED_FOR_MERGE`）首先按优先级判定非治理面脏工作区（`VERIFICATION_NOT_STARTED_DIRTY_WORKTREE`）与非治理面未同步提交（`VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT`）；仅涉及当前任务 `.ai/tasks/<TASK-ID>/**` 的治理面脏文件或 attestation 提交不触发误报。
    - 「未改动 `FAILED`」严格相对于绑定 `subject_commit` 定义：无非治理面工作区差异（含上次失败 provisional `--check` 遗留的未解决非治理脏文件，保守记为 `VERIFICATION_NOT_STARTED_DIRTY_WORKTREE`）、无 `subject_commit..HEAD` 非治理差异且 `synced_since_run` 为假（`verification_failed` 之后无新的 `subject_commit_synchronized`），方返回 `("failed", None)`；若 `FAILED` 态在失败后执行了 `subject_commit_synchronized` 形成干净新 subject 而尚未重新启动验证，须返回 `("not_started", "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT")`。
    - `latest_run_passed` 要求 `verification_passed` 严格晚于最近的 `implementation_started`、`implementation_retried`、`subject_commit_synchronized`、`verification_started`、`verification_restarted`、`verification_failed` 或 `verification_checked`；`synced_since_run` 要求倒序首个属于该 8 类事件集合的事件为 `subject_commit_synchronized`。重跑 `--abandon` 遗留在磁盘上的旧通过（含 V2 预审）`evidence.json` 不得在后续 `FAILED` 态、`sync` 或 `implementation_retried` 后掩盖未启动验证漂移。
    - `IMPLEMENTING` 态永不返回 `"passed"`：若存在非治理 `subject_non_gov`、或 `synced_since_run` 为真（即使先同步改动再同步回退使 `base..subject` 差异为空，仍须视为已同步未验）、或最近一次实现边界事件为 `implementation_retried`（重试未验）、或最近验证边界事件为 `verification_checked`（provisional `--check` 返回 `IMPLEMENTING`，非完整验证、不可放行终审），返回 `("not_started", "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT")`；`"no_changes"` 严格保留给刚 `begin` 且无任何改动、同步、重试或 provisional 记录的初始周期。
    - `VERIFIED`、`WAITING_FOR_FINAL_REVIEW` 与 `APPROVED_FOR_MERGE` 态均覆盖脏工作区、未同步提交与已同步未验三类漂移；仅在无非治理脏路径与未同步提交且 `latest_run_passed` 为真时：当 `evidence == "awaiting_implementation_review_or_finalization"`（新鲜 V2 预审证据，已完成预审运行但仍待实现审查与 `--finalize`，既非活跃运行亦不可终审批准）返回 `("awaiting_finalization", None)`；当 `evidence == "passed"` 返回 `("passed", None)`；否则返回 `("not_started", "VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT")`。
    - `summarize_task` 中 V2 `missing_conditions` 覆写（`("implementation_review", "finalization")` / `("finalization",)`）严格以 `verification_run_state == "awaiting_finalization"` 为门控（而非裸 `ev_status == "awaiting_implementation_review_or_finalization"`），避免 V2 预审通过后重跑 `--abandon` 进入 `FAILED` 或重试进入 `IMPLEMENTING` 时因磁盘残留旧 V2 预审 `evidence.json` 而错误覆写 `missing_conditions` 或诱导 `--finalize`。
  - `StatusSummary` 位置兼容契约（覆盖 `RF-005`）：保留 `merge_commit: str | None = field(default=None, repr=False)` 为第 18 位位置参数不变；在其后以 `kw_only=True` 追加 `verification_run_state: str = field(default="not_applicable", kw_only=True)` 与 `verification_drift_reason: str | None = field(default=None, kw_only=True)`，确保 17 参、18 参位置调用及关键字调用全部兼容；`to_dict()` 仅在既有 17 键基础上追加上述 2 个公开键（共 19 键，仍剔除 `merge_commit`），`to_text()` 输出 `Verification run:` 行。
- `src/aiflow/advisory_service.py`（覆盖 `RF-001`、`RF-003`）：
  - 在 `advise_task()` 的 `native_constraints` 中透出 `verification_run_state` 与 `verification_drift_reason`；在 `format_advisory_text()` 的 `Freshness:` 行后渲染 `Verification run:`（当 `native_constraints` 含该键时）。
  - 当非终态 `MERGED`、无越界脏路径且 `verification_run_state == "not_started"` 时，追加 `complete_machine_evidence` 类建议项 `verification_not_started`，明确区分 `REC-11`（`VERIFYING`），且按实际状态给出不会触发 `BEGIN_GIT_CONTEXT_CHANGED` 的可执行指引：
    - `FAILED` 态先检查最新 `verification_failed` 载荷是否含 `ESCALATING_FAILURE_MARKERS`（复用 `aiflow.task_service.ESCALATING_FAILURE_MARKERS`）；命中则要求先执行 `aiflow escalate`（不得提示 `begin`）。
    - `FAILED` 态无升级标记时：对 `VERIFICATION_NOT_STARTED_DIRTY_WORKTREE` 或 `VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT`，提示先核对范围、按需提交并执行 `aiflow sync`，再执行 `aiflow begin --actor <ACTOR> --reason <FIX>` 与 `aiflow verify`；对 `VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT`（已干净同步），提示执行 `aiflow begin --actor <ACTOR> --reason <FIX>` 后运行 `aiflow verify`。
    - `VERIFIED` 态在 `verification_run_state == "not_started"` 时抑制 `final_route`（不得引导对已改动候选执行 `--finalize`）；`APPROVED_FOR_MERGE` 态在 `verification_run_state == "not_started"` 时绝不输出 `external_merge_pass`；`code_approval` 路径中 `v2_finalization` 在 `verification_run_state == "not_started"` 时亦须抑制，不诱导对漂移候选执行 `--finalize`。
- `src/aiflow/observation.py`、`.ai/schemas/observation.schema.json` 与 `src/aiflow/observation_service.py`（覆盖 `RF-004`、`RF-008`）：
  - 在 `EvidenceReason` 枚举与 `observation.schema.json` 的 `evidence_summary.reason_code` 枚举中新增 `"not_started"`，保持现有 `evidence_missing` 决策矩阵与 `observation-decision.schema.json` 不变。
  - 将 `src/aiflow/observation_service.py` 中 `_current_facts` 的账本读取由 `load_task_record` 收紧为 `read_task_record_strict`，确保 `evaluate_observation`（`observe --mode dry-run` 与 `--mode ci`）在存在挂起 `task.yaml.next` 恢复文件时严格拒绝（`STATE_MATERIALIZATION_MISMATCH`）且令 `.ai/tasks/<TASK-ID>/` 逐字节不变。
  - 明确 `observe` 退出码 2 的按路由语义一致仅适用于绑定有效的候选（`HEAD == subject_commit`）：`AUTO`/`ASK`/`REVIEW` 路由返回 `disposition="refuse"`，`BLOCK` 路由按既有 `evidence_missing` 决策矩阵返回 `disposition="record"`，两类处置在 `dry-run` / `ci` / `apply` 下均固定退出码 2、`execution_allowed: false` 与 `reason_code="evidence_current_and_passed_required"`；未同步的 `HEAD != subject_commit` 在进入决策矩阵前即以退出码 1（`OBSERVATION_GIT_BINDING_STALE`）零写拒绝。
- 耦合单元与集成回归测试：`tests/integration/test_status_command.py`、`tests/unit/test_advisory_service.py`、`tests/integration/test_advise_command.py`、`tests/unit/test_observation.py`、`tests/unit/test_observation_service.py`、`tests/integration/test_observation_parity.py`，以及 `tests/unit/test_node_v2_evidence.py`（仅在 `test_node_v2_status_uses_actual_shared_final_guards_and_never_recovers_or_writes` 的合成 `WAITING_FOR_FINAL_REVIEW` 夹具补齐 `verification_passed` 事件并使用干净 Git 上下文 `worktree_dirty=False, dirty_paths=()`，同时保留全部断言与生产守卫，以符合已批准的 Fail-Closed `latest_run_passed` 与干净工作区规则）。
- 恢复文档 `docs/operations/recovery.md`（新增 `REC-12` 与 `REC-11` 边界对照）与 `CHANGELOG.md`（Unreleased 条目）按治理/安全分离原则随合并后的收尾 PR #2 交付。

## 非目标

不修改 `.ai/policy/*`、不改变 `POLICY_VERSION` 或 `observation-decision.schema.json`、不引入进程/PID 探测或非确定性启发式评分、不放宽现有覆盖率/静态检查/Gate 门禁、不修改外部编排器或宿主机 Hook 配置。

## 验收条件

1. 覆盖全部 5 个活动非 `VERIFYING` 状态（`IMPLEMENTING`、`FAILED`、`VERIFIED`、`WAITING_FOR_FINAL_REVIEW`、`APPROVED_FOR_MERGE`）的脏工作区、未同步提交与已同步未验三类漂移场景，包含 `FAILED` 后 `sync`、重跑 `--abandon` 留存旧通过（含 V2 预审）`evidence.json` 后重试进入 `IMPLEMENTING`、`IMPLEMENTING` 先同步改动再同步回退（空 diff 仍判 `VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT`）、以及 provisional `verification_checked` 返回 `IMPLEMENTING`，均确定性返回 `verification_run_state="not_started"` 与对应 `VERIFICATION_NOT_STARTED_*`，且 `VERIFIED`/`APPROVED_FOR_MERGE` 漂移时不输出 finalize/merge 放行建议，`FAILED` 指引遵守先 sync 后 begin 及升级标记优先。
2. 明确不混淆与零误报：`VERIFYING`（`REC-11`）返回 `("verifying", None)`；未改动 `FAILED`（含同一 subject 重跑 `--abandon` 后停留在 `FAILED` 且磁盘保留旧通过/V2 预审 `evidence.json` 的场景）返回 `("failed", None)`，且未改动 `FAILED` 与后续重试进入 `IMPLEMENTING` 两者均不得将 `missing_conditions` 覆写为 `finalization`/`implementation_review` 或提示 `--finalize`；刚 `begin` 无任何改动/同步的 `IMPLEMENTING` 返回 `("no_changes", None)`；新鲜 V2 预审证据返回 `("awaiting_finalization", None)`；治理面 `.ai/tasks/<TASK-ID>/**` 脏文件或 attestation 提交不触发误报；`MERGED` 终态恒返回 `("not_applicable", None)` 且 JSON 精确包含既有 17 键 + 2 新增键；验证 `StatusSummary` 17 参、18 参（绑定 `merge_commit`）与关键字构造兼容。
3. 在有效绑定 subject 上按路由验证 `aiflow observe`（`kind="evidence_missing"`, `reason_code="not_started"`）的 `dry-run` / `ci` / `apply` exit 2 语义一致（`REVIEW` 路由 `refuse`、`BLOCK` 路由 `record`，均 `execution_allowed: false` 与 `evidence_current_and_passed_required`）；单独验证未同步 `HEAD` 时 exit 1 零写拒绝，以及存在挂起 `task.yaml.next` 时 `observe --mode dry-run` 与 `--mode ci` 均 exit 1 且 `.ai/tasks/<TASK-ID>/` 逐字节不变。
4. 运行目标单元/集成测试、完整 `aiflow verify TASK-0221`（全量 pytest、`src/aiflow` 综合与分支覆盖率各 ≥85%、diff 覆盖率 ≥90%、`mypy --strict`、Ruff、format、`git diff --check`、合约与文档卫生检查）、独立交叉家族实现审查及 `aiflow gate TASK-0221` 全部通过。

## 禁止动作

禁止修改 `AGENTS.md`、`.ai/policy/*`、`.github/*`、旧任务账本或仓库设置；禁止调用外部付费 API（`paid_external_call` 关闭）；禁止绕过状态机、审核、验证或门禁；禁止在受跟踪文件中写入本机绝对路径、用户名、凭据或新增日期过程文档。

## 错误行为

所有 Git 路径收集或治理面范围校验失败（`AiflowError`）以及 `worktree_dirty=True` 但 `dirty_paths` 为空时，均按 Fail-Closed 视为存在未验证非治理改动，绝不静默返回 `passed` 或 `no_changes`；存在挂起 `task.yaml.next` 时，`aiflow status`、`aiflow advise` 与 `aiflow observe --mode dry-run/ci` 均经严格只读通道失败关闭且保持账本零写入。

## 回滚

如实施或联调出现未预期回归，按受治理流程在候选分支内回退对应提交并重新同步与验证；若已合入主干，通过受审 `git revert` 恢复 5 个受治理文件及耦合测试，保留追加式任务账本与历史审计事件。
