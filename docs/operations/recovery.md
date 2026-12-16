# AI Flow 故障恢复手册

先运行 `python -m aiflow status <TASK-ID> --format json` 和 `git status --short --branch`。保留 `.ai/tasks/<TASK-ID>/events.jsonl`、失败 marker、evidence 和 logs；不通过直接改写 `current_state`、删除事件或伪造批准来“修复”任务。`aiflow external-review` 与 `verify --pytest-temp-root` 已退役。

## 运行时证据、精确清理与路径边界

- `.ai/tasks/<TASK-ID>/logs/` 由唯一的 task-local 忽略规则排除；保留 events、marker、evidence、logs 及失败输出，清理只针对已批准、可重建的精确路径，禁止用宽泛 `*.log` / `*.xml` 忽略规则。
- 已提交历史审计记录为维持 hash 与可追溯性不改写；新的 tracked 文档、模板和示例使用 `${REPO_ROOT}`、`${TEMP_ROOT}` 等稳定占位符，不记录机器名、本机用户名或本机绝对路径。

## REC-01 半创建任务

- 诊断：检查 `.ai/tasks/<TASK-ID>/creation_failed.json`，并运行 `python -m aiflow status <TASK-ID> --format json`。
- 可恢复操作：在同一仓库运行 `python -m aiflow start --recover <TASK-ID>`；CLI 会核对 repository ID 并原子完成缺失文件（分配的 ID 高于本地目录及已 fetch 的本地/远程跟踪分支中已出现编号）。
- 禁止操作：不复制其他仓库的 marker，不手工预占或重用 task ID，不删除 marker 后假定创建成功。

## REC-02 损坏 JSON/YAML

- 诊断：运行 `python -m aiflow validate <TASK-ID>`，记录 `STORAGE_PARSE_FAILED` 或 `CONTRACT_VALIDATION_FAILED` 及精确文件。
- 可恢复操作：从当前 task 的已提交版本或可验证备份恢复单一损坏文件，重跑 `validate` 并确认事件重放一致。
- 禁止操作：不猜测 hash、commit、approval 或 evidence 字段，不用空 JSON/YAML 覆盖损坏文件。

## REC-03 事件与物化状态不一致

- 诊断：`python -m aiflow validate <TASK-ID>` 报告物化 `task.yaml` 与 `events.jsonl` 终态不一致；保留两者和 `task.yaml.next`。
- 可恢复操作：重运原 CLI 命令触发内建原子恢复；若仍失败，停止实施并以保留的事件和 marker 建立修复任务。
- 禁止操作：不直接编辑 `current_state`，不删除或重排 JSONL 事件，不跳过重放检查。

## REC-04 FAILED 重试

- 诊断：用 `status` 查看 `missing_conditions` 和最后失败事件，并读取对应 run 的 stderr/stdout logs。
- 可恢复操作：修复具体失败原因后运行 `python -m aiflow begin <TASK-ID> --actor <ACTOR> --reason "<FIX>"`，再执行全量 `verify`（active Policy `2.6.0` 下完整覆盖率检查共享 3000 秒上限）。
- 禁止操作：不在没有 retry reason 时重试，不删除失败 run，不将定向 provisional 证据当作 final evidence，不降级或跳过 coverage。

## REC-05 BLOCK 解除

- 诊断：读取 classification 中的 BLOCK rule、恢复条件、Policy hash 和当前 classification input hash。
- 可恢复操作：每个恢复条件都用 `python -m aiflow resolve <TASK-ID> --condition <CONDITION> --evidence-ref <TASK-LOCAL-FILE> --reason <REASON> --actor <ACTOR>` 留痕；降级还需明确 `--authorize-downgrade`，然后重新 `classify`。
- 禁止操作：不用工作树外或无法读取的 evidence ref，不自行降级，不在条件未满足时直接改状态。

## REC-06 stale evidence

- 诊断：运行 `python -m aiflow gate <TASK-ID> --format json`，根据 `GATE_EVIDENCE_STALE`、`GATE_REPOSITORY_CHANGED` 等 reason code 核对 subject、attestation、spec 和 Policy hash。
- 可恢复操作：对当前 commit 重跑 `sync`、全量 `verify`；CI 必须在 PR 最新 HEAD 用新临时目录重验。REVIEW 证据变化后重新获取 code approval。
- 禁止操作：不改 evidence JSON 内的 commit/hash，不复用旧 CI 输出，不在主 HEAD 伪装旧 attestation。

## REC-07 Policy 变化

- 诊断：`status`、`validate` 或 `verify` 显示 Policy hash 不匹配；用 `git diff -- .ai/policy` 定位实际变化。
- 可恢复操作：用 `escalate --reason-code policy_changed` 记录影响和下一步，显式补齐每个 DU 的 `impact_categories` 与 `controlled_actions` 后重新 `classify`、`freeze`、必需批准和全量 `verify`。
- 禁止操作：不恢复旧 Policy hash 来保留批准，不降低 route/V 等级，不把未知风险填成无风险或复制 Policy 规则绕过重分类。

## REC-08 无法唯一解析任务

- 诊断：CI 或差异解析报告零个/多个 task ID；用 `git diff --name-only <BASE>...<HEAD>` 查看变更包含的 `.ai/tasks/<TASK-ID>/` 路径。
- 可恢复操作：核对 repository ID 后，向 CI 传入唯一的显式 task ID；若变更实际混合了多任务，建立新的有界任务/分支并重新验证。
- 禁止操作：不按字典序或最新时间猜选 task ID，不忽略 repository ID，不将多个任务的证据合并成一个 Gate 输入。

## V2 Verifier、finalize 与治理-only begin

- **V2 context/actor**：检查最近 `implementation_started`/`implementation_retried` actor、`verify --actor`、`.ai/tasks/<TASK-ID>/verifier-contexts/<SHA>.json` 与 pre evidence 绑定；binding 变化须重建 context 与 pre evidence，禁止编辑 hash-addressed context 或伪造 review。
- **`--finalize` 与治理-only `begin`**：`--finalize` 仅消费当前 passed pre evidence 与当前可批准 implementation review（不重跑命令），any missing/stale/non-killed 均 fail closed；`begin` 仅允许 `subject_commit..HEAD` 中包含当前任务 `.ai/tasks/<TASK-ID>/**` 的治理提交。
- **Windows V2 预检行尾一致**：适用条件为 Windows 本地运行 `aiflow verify` 触发 `MUTATION_EVIDENCE_INPUT_MISMATCH`；核对工作树与 Git blob 行尾是否一致（混合 CRLF/LF 会令 `material_file_matches` 失败），删除混换行副本并 `git checkout -- <path>` 后重验（`TASK-0209` 实测有效）。
- **V2 远端 CI 回放与大体积上下文**：`.gitignore` 排除 `.ai/tasks/*/logs/`，V2 远端回放须精确 `git add -f` 7 份定向变异产物（`logs/action-launch-*.json`、`logs/MUTRUN-*/targeted-mutation/evidence.json` 与 5 份 `MUT-V2-00*.json`），严禁提交 `logs/run-*/` 或 `action-consumption.lock`；`review-contexts/*.json` / `verifier-contexts/*.json` 与 `evidence.json` 均按解析后规范 JSON 哈希校验（`context_sha256` / `canonical_sha256`），大规模 diff 或行数预算收紧时可无损单行规范序列化而不改语义或摘要（`TASK-0209` / PR #273、`TASK-0210` / PR #276 实测通过）。
- **本机残余私有文件导致 `aiflow list` 失败或 `logs_only_tasks` 残留**：历史任务主账本精简移除后，若本机 `.git/info/exclude` 仍在 `.ai/tasks/TASK-*/` 保留孤立 `evidence.json`，`aiflow list` 会严格按 `STORAGE_READ_FAILED`（`Unexpected task dir entries`）拒绝；不得削弱 `list` 校验，应先经 SHA-256 核对后将私有原件无损迁移至已忽略的 `.local/evidence/` 目录。同理，仅存被忽略 `.ai/tasks/TASK-*/logs/` 的 `logs_only_tasks` 目录在清理前若含未归档 `MUTRUN-*` 或 `action-launch-*.json`，须先经 SHA-256 核对迁入 `.local/evidence/` 再移除空账本目录（`v0.5.1` 本机卫生收口实测通过，`logs_only_tasks: []`）。

## Observation 与 Hook 恢复边界（REC-09）

- 诊断与恢复：使用 `status`、`validate`、`scope` 及绑定当前版本的 `python -m aiflow observe <TASK-ID> --input <FILE> --mode dry-run`（有效结论固定 exit 2 且 `execution_allowed: false`；`ci`/`dry-run` 零写；pre-command 默认拒绝未知动作且不消费 action 批准）。

## 结构化审核 stale 或不可批准

- 运行 `python -m aiflow review show <TASK-ID> --stage <design|implementation> --format json` 核对 `context_sha256` 与 finding；事实变化后基于新 context 重记 review，修复 finding 用 `review resolve` 追加 revision 并重获对应批准。
- **`REVIEW_PACKAGE_INVALID` 拒绝 `approve --type code` 或 `gate`**：适用条件为 `review-package.md` 触发合同校验失败；确保 `## 证据` 同时明确包含“已验证”与“未验证”字样（对应 `REVIEW_EVIDENCE_VERIFIED_MISSING` / `REVIEW_EVIDENCE_UNVERIFIED_MISSING`）、`## 审核问题` 含列表项或问号、且 `## 推荐结论` 仅含单个合法结论。`review-package.md` 不进入 `context_sha256` 计算，补齐后无须重跑 `verify` 或重记 `REV-*`（`TASK-0211` 实测直接通过 `approve --type code` 与 `gate`）。
- **`WAITING_FOR_FINAL_REVIEW` 收到 `REQUEST_CHANGES` 的修复路径**：保留原 `REQUEST_CHANGES` 审核记录于账本，不得在该状态调用 `aiflow begin`；提交新 subject commit 后依次执行 `aiflow sync` → `aiflow verify`（走 `verification_restarted` 状态边）→ 更新 `review-package.md` → 基于新 `context_sha256` 记录独立复审 `APPROVE`（`TASK-0212` `REV-0002 -> REV-0003` 实测通过）。
- **共享 `.venv` junction 被 `uv run` 改写 editable 指向**：在 Windows 临时克隆中经目录联接复用主仓 `.venv` 并执行 `uv run` 时，editable `.pth` 可能被改指向临时目录，导致主仓 `pytest` 报 `outside this checkout`；在主仓根目录运行 `uv sync --locked --all-extras` 即可无损恢复指向主仓 `src/aiflow`。

## 阶段二矩阵或证据索引漂移（REC-10）

- 运行 `python -m pytest tests/integration/test_acceptance_traceability.py -q` 核对 `P2-*` 绑定并保持历史记录只追加不改写；不将 `TASK-0025`/`TASK-0028` 历史通过复用于新任务。

## 验证运行被中断（REC-11）

- 诊断：`status` 停在 `VERIFYING` 且 `events.jsonl` 末尾为 `verification_started`/`verification_restarted`、无运行中验证进程。
- 恢复：先确认无验证进程运行，执行 `python -m aiflow verify <TASK-ID> --abandon --actor <ACTOR> --reason "<WHY>"` 迁移到 `FAILED`，再按 REC-04 执行 `begin` 与全量 `verify`（`--abandon` 不可与 `--check`/`--finalize`/`--ci` 组合）。

## 未启动验证的假执行空停（REC-12）

- 诊断：运行 `python -m aiflow status <TASK-ID> --format json` 与 `python -m aiflow advise <TASK-ID> --format json`，观察到 `verification_run_state == "not_started"` 且 `verification_drift_reason` 为 `VERIFICATION_NOT_STARTED_DIRTY_WORKTREE`、`VERIFICATION_NOT_STARTED_UNSYNCED_COMMIT` 或 `VERIFICATION_NOT_STARTED_UNVERIFIED_SUBJECT`（明确区别于 `REC-11` 的 `VERIFYING` / `verification_run_state == "verifying"`）。
- 恢复：
  - **常规状态（`IMPLEMENTING` / `VERIFIED` / `WAITING_FOR_FINAL_REVIEW` / `APPROVED_FOR_MERGE`）**：按 `advise` 顺序提交范围内改动、执行 `aiflow sync <TASK-ID> --actor <ACTOR>`（确认 `subject_commit` 推进至 `HEAD`）并启动真实全量 `aiflow verify <TASK-ID> --actor <VERIFIER>`；漂移期间不得执行 `--finalize` 或外部合并。
  - **`FAILED` 态**：若最近 `verification_failed` 含升级标记（`ESCALATING_FAILURE_MARKERS`），即使同时存在范围阻断或不可同步路径，仍须先执行 `aiflow escalate <TASK-ID>`（不得直接 `begin`）；无升级标记时，存在脏工作区或未同步提交须先提交并 `aiflow sync`，再执行 `aiflow begin <TASK-ID> --actor <ACTOR> --reason "<FIX>"` 与 `aiflow verify`（避免触发 `BEGIN_GIT_CONTEXT_CHANGED`）。
  - **不可同步与净差异复核场景**：仅修改他任务 `.ai/tasks/<OTHER>/**` 路径（`subject_sync_ineligible`）无法通过 `aiflow sync` 推进 `subject_commit`（`VERIFY_SCOPE_EXCEEDED`），须回退、在所属任务处理或配对范围内非 `.ai/tasks/` 改动；存在已提交删除后未暂存恢复路径时，须先暂存或丢弃并重跑 `status`/`advise` 复核；若工作区改动将挂起修改完全回退至 `subject_commit`（净非治理差异为空），须先提交或丢弃回退后重跑 `status`/`advise` 复核。
  - **Node 3.2.0 V2**：`VERIFIED` / `WAITING_FOR_FINAL_REVIEW` / `APPROVED_FOR_MERGE` 态直接 `verify` 会报 `VERIFY_STATE_INVALID`，需经 `escalate -> resolve -> classify -> begin` 重入 `IMPLEMENTING` 并准备新 installed mutations；若 `HEAD != subject_commit` 且仅含任务级 attestation 提交导致同任务 `classify` 报 `CLASSIFICATION_GIT_MISMATCH`，须在目标 `HEAD` 新开任务后执行 Node V2 `verify`。
  - **严格只读观测（`observe`）**：对有效绑定 `subject_commit`（`HEAD == subject_commit`）传入 `kind="evidence_missing"`、`reason_code="not_started"` 时，`AUTO`/`ASK`/`REVIEW` 返回 `refuse`、`BLOCK` 返回 `record`（均 exit 2、`execution_allowed: false`）；未同步 `HEAD != subject_commit`（`OBSERVATION_GIT_BINDING_STALE`）或存在挂起 `task.yaml.next` 恢复文件（`STATE_MATERIALIZATION_MISMATCH`）时，`dry-run`/`ci` 均以 exit 1 零写拒绝。
- 禁止操作：不得仅靠口头宣告替代真实 `aiflow verify` 调用，不得在 `not_started` 漂移下强行 `--finalize` 或合并，不得绕过 `FAILED` 升级标记，不得直接修改 `task.yaml` / `events.jsonl` / `evidence.json`。

## 恢复后共同检查

1. `python -m aiflow validate <TASK-ID>` 通过。
2. `python -m aiflow status <TASK-ID> --format json` 的 next event 与预期一致。
3. `python -m aiflow scope <TASK-ID>` 通过。
4. 从当前 subject/attestation 重跑必需验证和 Gate；保留失败证据以供审计。
