# Task Specification — TASK-0218

## 目标

为 `aiflow codex` 设计受控的仓库级权限激活与原子回滚机制（`T-3` 下一阶段设计规格）：在不破坏既有 `aiflow codex render`（离线预览）与 `aiflow codex check`（冲突检查）零副作用契约的前提下，明确目标配置写入边界、TOML 安全幂等 diff、原子回滚与权限隔离策略，为后续受控实现提供冻结设计基线。

## 范围

- 允许修改的文件（仅限于 `task.yaml` 中的 `allowed_scope`）：
  - `src/aiflow/codex_permissions.py`：新增受控激活与回滚核心原语（`plan_codex_activation`、`apply_codex_activation`、`rollback_codex_activation`），保留既有 `render_codex_bundle`（默认 `prepared_only_not_activated`）与 `check_codex_config_file` 行为不变。
  - `src/aiflow/cli.py`：在 `aiflow codex` 子命令组下新增 `activate`（默认 `--dry-run`，需显式 `--apply` 才落盘）与 `rollback` 子命令。
  - `tests/unit/test_codex_permissions.py`、`tests/integration/test_codex_permissions_cli.py`、`tests/unit/test_cli.py`：覆盖边界拒绝、TOML 安全合并与冲突阻断、幂等 diff、原子写入/中断回滚、备份篡改检测、漂移拒绝及真实 `codex` CLI 集成测试。

### 核心设计契约（四支柱）

1. **目标配置写入边界（Write Boundary）**
   - 仅允许激活至**当前仓库本地** `<repo_root>/.codex/` 下的固定受管路径白名单：
     - `<repo_root>/.codex/config.toml`（仅读写由 `aiflow` 管理的两个配对区块，原样保留用户配置）
     - `<repo_root>/.codex/rules/aiflow-permissions.rules`（完全由 `aiflow` 托管生成）
     - `<repo_root>/.codex/.aiflow-activation-receipt.json`（最新激活/回滚状态收据）
     - `<repo_root>/.codex/.aiflow-backups/<activation_id>/`（激活前不可变前置快照目录）
     - `<repo_root>/.codex/` 与 `<repo_root>/.codex/rules/` 下的同目录瞬态 staging 临时文件（仅在原子发布窗口存在，成功或异常回滚后均立即清理）
   - **严格禁止写入**宿主机 `~/.codex`、`$CODEX_HOME`、仓库 `.ai/**`、`.git/**` 或任何仓库外路径；新增专用仓库本地激活目标校验器，复用底层原语 `_check_no_symlink_components`、`_open_dir_chain_fd`、`_expand_windows_variants` 与 `_add_forbidden_root`，仅放行经解析后严格等于 `<repo_root>/.codex` 的目录树，同时保持对符号链接/reparse point、Windows verbatim 路径、大小写敏感卷兄弟目录与一切禁止根路径的 Fail-Closed 拒绝。
   - `render_codex_bundle()` 继续保持 `activation_status: "prepared_only_not_activated"` 且继续复用 `_check_forbidden_export_target` 禁止向 `.codex` 导出；只有显式调用 `activate --apply` 才走受控激活通道。

2. **TOML 安全幂等 Diff 与合并后冲突校验（TOML-Safe Idempotent Diff & Post-Merge Validation）**
   - `aiflow codex activate` 默认 `dry_run=True`：先对既有 `<repo_root>/.codex/config.toml`（若存在）执行 `check_codex_config_file()` 预检（非法 TOML、非 UTF-8、超 `256 KiB` 或存在 `CODEX_MODEL_PINNED` 等冲突时 Fail-Closed 拒绝）。
   - **TOML 表作用域安全放置**：为避免根级键（`approval_policy`、`default_permissions`）与 `[permissions.*]` 表头混放导致用户配置被意外捕获进错误 TOML 表，受管内容拆分为两个确定性标记区块：
     - 根级区块 `# BEGIN AIFLOW-MANAGED CODEX ROOT` / `# END AIFLOW-MANAGED CODEX ROOT`：仅包含根级键，插入或就地更新于既有用户根级键之后、首个 `[table]` / `[[array_of_tables]]` 表头之前。
     - 权限表区块 `# BEGIN AIFLOW-MANAGED CODEX PERMISSIONS` / `# END AIFLOW-MANAGED CODEX PERMISSIONS`：仅包含 `[permissions.*]` 表定义，插入或就地更新于文件末尾。
     - 若既有文件中出现残缺、重复、乱序或嵌套的任一受管标记，必须 Fail-Closed 拒绝（`CODEX_MANAGED_BLOCK_CORRUPTED`）。
   - **合并后强制二次校验（Post-Merge Validation）**：在任何磁盘写入之前，必须对候选合并后的完整 `config.toml` 文本执行 `tomllib.loads()` 与 `check_codex_config_conflicts()` 校验；若合并产生重复键（如用户已在受管区块外定义 `approval_policy` / `default_permissions` / `[permissions.aiflow-*]`）、旧版冲突（`CODEX_LEGACY_SANDBOX_CONFLICT`）或任何解析错误，必须 Fail-Closed 拒绝（`CODEX_CONFIG_CONFLICT`）且零写入。
   - 确定性 diff 与幂等性：输出 `unified_diff`、`changed: bool`、`policy_sha256`、`target_digests` 与 `activation_status`（dry-run 为 `"activation_planned"`，目标字节已完全一致为 `"already_activated"`）；当目标文件字节已一致时，`activate --apply` 为零写入 no-op（退出码 `0`，不改写现有收据与备份）。

3. **原子落盘与原子回滚（Atomic Apply & Rollback）**
   - 激活前在 `<repo_root>/.codex/.aiflow-backups/<activation_id>/` 下写入不可变前置快照，记录 `config.toml` 与 `rules/aiflow-permissions.rules` 的前置存在状态及 SHA-256 哈希（不存在记为 `null`）。
   - 采用同目录临时 staging 文件 + `fsync` + `os.replace` 原子发布；任意步骤失败或捕获 `BaseException`（含 `KeyboardInterrupt`）时立即自动回滚至前置快照并清理 staging 文件，统一抛出编码错误 `ContractError(code="CODEX_ACTIVATION_FAILED")`。
   - 成功激活后原子写入 `<repo_root>/.codex/.aiflow-activation-receipt.json`（含 `schema_version`、`activation_id`、`policy_sha256`、`pre_image_sha256`、`post_image_sha256`、`backup_dir`、`activated_at`、`activation_status: "activated_repo_local"`）。
   - `aiflow codex rollback`（支持默认 `--dry-run` 与显式 `--apply`）：
     - 若 `<repo_root>/.codex/.aiflow-activation-receipt.json` 不存在，Fail-Closed 抛出 `ContractError(code="CODEX_ACTIVATION_RECEIPT_NOT_FOUND")`。
     - 若最新收据的 `activation_status` 已为 `"rolled_back"`，以幂等 no-op 返回（退出码 `0`，零写入）。
     - 若处于 `"activated_repo_local"`：
       1. 校验当前磁盘受管文件 SHA-256 是否与收据 `post_image_sha256` 一致；若检测到人工修改或漂移，Fail-Closed 抛出 `ContractError(code="CODEX_ROLLBACK_DRIFT_DETECTED")` 且零覆盖。
       2. 恢复前校验 `<repo_root>/.codex/.aiflow-backups/<activation_id>/` 中备份文件是否存在且 SHA-256 与收据 `pre_image_sha256` 严格匹配；若备份缺失或被篡改，Fail-Closed 抛出 `ContractError(code="CODEX_ROLLBACK_BACKUP_CORRUPTED")` 且零覆盖。
       3. 两项校验均通过后，原子恢复前置快照（若前置不存在则删除受管文件）并将 `.aiflow-activation-receipt.json` 状态原子更新为 `"rolled_back"`。

4. **权限隔离策略（Permission Isolation）**
   - 受控激活生成的 `execpolicy` 规则严禁为 6 类受控动作（`push`、`merge`、`deploy`、`delete`、`secret_export`、`paid_external_call`）授予 `allow`，始终仅保留 `prompt` 或 `forbidden`，7 条敏感路径拒绝规则不可弱化。
   - 不得自动激活、不得在 `aiflow start`/`verify`/`init` 中隐式触发激活；激活与回滚均须显式子命令 + 显式 `--apply`。
   - 激活收据与备份不得包含任何宿主机敏感环境变量或凭据内容。

## 非目标

- 不支持修改宿主机全局 `~/.codex` 或 `$CODEX_HOME`（若未来需要宿主机级激活，须另行立项并经 Project Owner 专项授权）。
- 不绕过 AI Flow `gate`、`pre_command` 或 CI 分支保护，不宣称 Codex 权限激活可替代 OS 级沙箱。
- 不修改 `.ai/policy/*`、`.ai/tasks/TASK-0028` 或任何非 `allowed_scope` 文件。

## 验收条件

1. `aiflow codex activate`（默认 dry-run）零写入并输出确定性 diff 与 `policy_sha256`；合并前/合并后冲突（含用户重复键与 `CODEX_LEGACY_SANDBOX_CONFLICT`）及损坏受管标记均 Fail-Closed 拒绝。
2. `aiflow codex activate --apply` 仅写入 `<repo_root>/.codex/` 白名单路径，保持 TOML 表作用域正确且原样保留用户配置，重复执行呈严格幂等（零额外写入）。
3. `aiflow codex rollback --apply` 在无漂移且备份哈希校验通过时原子恢复至激活前字节一致状态；存在外部编辑漂移时抛出 `CODEX_ROLLBACK_DRIFT_DETECTED`，备份缺失/篡改时抛出 `CODEX_ROLLBACK_BACKUP_CORRUPTED`，无收据时抛出 `CODEX_ACTIVATION_RECEIPT_NOT_FOUND`，已回滚时呈幂等 no-op。
4. 符号链接、宿主机 `~/.codex` / `$CODEX_HOME`、仓库外路径、中断异常回滚均经单元测试覆盖并通过。
5. 全量 V1 校验（10/10，含 ≥85% 总/分支覆盖率、≥90% diff 覆盖率、`mypy --strict`、Ruff）及真实 `codex` CLI 集成测试（`tests/integration/test_codex_permissions_cli.py` 3/3）全部通过。

## 禁止动作

- 禁止写入宿主机 `~/.codex`、`$CODEX_HOME`、`.ai/policy/*`、`.git/**` 或任何符号链接目标。
- 禁止为受控动作生成 `allow` 规则或静默覆盖用户非受管配置。
- 禁止跳过独立设计/实现审查或放宽任何门禁阈值。

## 错误行为

- 目标路径含符号链接/越界/命中禁止根目录 → `ContractError(code="CODEX_ACTIVATION_TARGET_FORBIDDEN")`。
- 合并前或合并后冲突检查失败 → `ContractError(code="CODEX_CONFIG_CONFLICT")`，零写入；受管区块标记损坏 → `ContractError(code="CODEX_MANAGED_BLOCK_CORRUPTED")`，零写入。
- 写入阶段任意异常/中断 → 自动回滚并抛出 `ContractError(code="CODEX_ACTIVATION_FAILED")`。
- 回滚前收据缺失 → `ContractError(code="CODEX_ACTIVATION_RECEIPT_NOT_FOUND")`；目标文件漂移 → `ContractError(code="CODEX_ROLLBACK_DRIFT_DETECTED")`；备份缺失或哈希不匹配 → `ContractError(code="CODEX_ROLLBACK_BACKUP_CORRUPTED")`，均零覆盖。

## 回滚

- 设计任务本身仅包含 `.ai/tasks/TASK-0218/**` 账本与冻结规格，无运行时代码变更；后续实现阶段均在独立 `codex/*` 分支开发，可通过 `git revert` 或 `aiflow codex rollback --apply` 完整恢复。
