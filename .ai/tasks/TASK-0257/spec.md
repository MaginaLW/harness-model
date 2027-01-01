# Task Specification — TASK-0257

## 目标

作为被阻塞前序任务 `TASK-0256`（`REV-0001` 提出 `D1`–`D4` 四项设计发现，按规升级为 `BLOCKED` 并原样留档）的洁净继任任务，加固 `aiflow` 的 Codex 自定义权限投影：在 `src/aiflow/codex_permissions.py` 生成的全部 3 个权限档（`aiflow-workspace`、`aiflow-safe-surface`、`aiflow-readonly`）中显式拒绝模型读写 `.codex/.aiflow-backups`，防止沙箱内模型读取可能包含个人配置的激活前备份。严格遵守 `AGENTS.md` 安全面与治理面分离要求：本受治理任务仅修改受治理源码与紧耦合单元测试（并原样合并保留 `BLOCKED` 前序 `.ai/tasks/TASK-0256/**`），解耦的安全面文档与运行时集成测试留待本任务合入 `main` 后通过独立安全面 PR 交付。

## 范围

### 1. 本受治理任务严格写域（`allowed_scope` 仅 3 项）

- `src/aiflow/codex_permissions.py`：
  - 复用既有常量 `_ACTIVATION_BACKUPS_DIR = ".aiflow-backups"` 定义 `_CONTROL_PLANE_DENY_PATHS: tuple[str, ...] = (f".codex/{_ACTIVATION_BACKUPS_DIR}",)`；
  - 在 `_build_codex_profiles()` 的 `_build_entries()` 中，于 `readonly_paths`（含 `".codex": "read"`）之后、`_SECRET_DENY_PATTERNS` 之前，对全部 3 个档位（`aiflow-workspace`、`aiflow-safe-surface`、`aiflow-readonly`）写入 `".codex/.aiflow-backups" = "deny"`；
  - 保持 `_CONTROL_PLANE_READONLY_PATHS`（`".codex"` 仍为 `"read"`）、`_SECRET_DENY_PATTERNS`（7 条通用模式）、`DEFAULT_CODEX_PROFILE = "aiflow-workspace"`、`glob_scan_max_depth = 6`、冲突检查及 Starlark `execpolicy` 规则不变。
- `tests/unit/test_codex_permissions.py`（紧耦合单元测试，保障 `src/aiflow/codex_permissions.py` 满足 `>=90%` diff 与 `>=85%` branch 覆盖率门禁，沿用 `TASK-0255` 先例）：
  - 在渲染与激活测试中断言全部 3 个档位的 `[permissions.<profile>.filesystem.":workspace_roots"]` 均包含 `".codex/.aiflow-backups" == "deny"`，两个可写档仍保留 `".codex" == "read"`，7 条通用敏感拒绝规则完整，且生成的 TOML 通过 `check_codex_config_conflicts`（0 冲突）；
  - 验证启用该规则后 `apply_codex_activation` 与 `rollback_codex_activation` 仍正常写入、回滚并保持幂等。
- `.ai/tasks/TASK-0256/**`：
  - 通过非破坏性合并将前序 `BLOCKED` 任务 `TASK-0256` 的既有账本（含 `REV-0001` 4 项发现与 `task_blocked` 事件）**逐字节原样保留**，禁止修改其任何文件（沿用 `TASK-0247` 保留 `TASK-0246` 先例）。

### 2. 解耦安全面拆分与交付顺序（闭环 `D2`）

- 严格遵守 `AGENTS.md` 安全面与受治理变更分 PR 规则：`docs/operations/quickstart.md`（补充 `.codex/.aiflow-backups` 三档拒绝读写说明）与 `tests/integration/test_codex_permissions_runtime.py`（固化 Windows MXC 三项拒绝对照回归）**不在本任务范围内，本任务实施 PR 严禁改动这两份文件**。
- 交付顺序：`TASK-0257` 实施 PR 合入 `main` → `TASK-0257` 收尾 PR（`MERGED`）合入 `main` → 独立安全面 PR 交付 `docs/operations/quickstart.md` 与 `tests/integration/test_codex_permissions_runtime.py`。

### 3. 如实声明的外部动作、传输边界与授权依据（闭环 `D1`）

本任务 `task.yaml` 已如实登记 `external_side_effects`（`authorized_external_cpu_verification_only`、`candidate_branch_push`、`pull_request`、`merge_after_required_checks`）与 `permission_requirements`（`spec_approval`、`code_approval`），触发 `HARD-REVIEW-REAL-EXTERNAL-ACTION` 与 `HARD-REVIEW-GOVERNANCE-SURFACE` 双规则分类：

- **外部 Linux / Colab CPU V1 验证**：
  - 接收方与环境：项目所有者本人账户下的独立新建命名 Colab CPU 会话（不挂载 Google Drive、不传凭据、不触碰既有并行 Colab 会话 `[m1-v13-l4]`，仅停止本任务新建的命名会话）；
  - 传输内容与零敏感核查：公开主仓 `MaginaLW/harness-model` 基线 `main@c30366be` + 仅含 `main..HEAD` 公开改动与 `.ai/tasks/TASK-0256/**` / `.ai/tasks/TASK-0257/**` 账本的隔离 `git bundle`；上传前须核对 bundle 仅含上述公开跟踪路径，零 `.local/`、零凭据、零私密路径；
  - 授权依据：项目所有者既有 Colab 算力与数据上传授权 + 2027-01-01 本轮明确批准的外部 Linux/Colab V1 方案。
- **远端分支推送、PR 与合并**：
  - 目标仅限 `MaginaLW/harness-model` `refs/heads/codex/*`；
  - 授权依据：`AGENTS.md` 常设授权 + 项目所有者 2027-01-01 对本轮受治理实施 PR 与收尾 PR 过绿后直接 `--merge`（接受远端 `delete_branch_on_merge=true`、不改仓库设置、不打 tag/Release）的明确授权。

## 非目标

- 不修改 `docs/operations/quickstart.md`、`tests/integration/test_codex_permissions_runtime.py`（留待后续独立安全面 PR）。
- 不修改 `pyproject.toml`、`uv.lock`、`__version__`、`CLI_VERSION`（留待后续纯净 `v1.0.0` 发版任务）。
- 不修改 `.ai/policy/*`、`.ai/bootstrap-mode.yaml`、`AGENTS.md` 或本仓 `.codex/config.toml`。
- 不改变 `DEFAULT_CODEX_PROFILE`、不扩大任何受治理源码写权限、不创建或推送 Git tag / GitHub Release。

## 验收条件

1. 单元、静态与区间空白门禁（本机低负载）：
   - `pytest tests/unit/test_codex_permissions.py tests/integration/test_codex_permissions_cli.py tests/integration/test_doc_hygiene.py tests/integration/test_agent_entry_files.py -q` 全绿；
   - `ruff check .`、`ruff format --check .`、`mypy`、`aiflow validate TASK-0257`、`aiflow scope TASK-0257` 全部退出码 0；
   - 独立对 `c30366be8cfc107c2ed3522713057faee69d663d..<subject_commit>` 及账本提交后 `c30366be8cfc107c2ed3522713057faee69d663d..HEAD` 执行 `git diff --check` 零告警。
2. 隔离 Windows MXC 实机三项拒绝对照核验（本机低负载，在仓外临时目录运行，零仓库文件修改，于 `code` 批准前完成，闭环 `D4`）：
   - 在独立临时 Git 仓与独立 `CODEX_HOME` 中调用候选 `apply_codex_activation(project, dry_run=False)` 生成真实激活配置与真实 `.codex/.aiflow-backups/<run>/config.toml` 备份文件（记录激活收据路径及原始字节 SHA-256）；
   - 使用本机 `codex.exe sandbox -P <profile> -C <project>` 对全部 3 个档位（`aiflow-workspace`、`aiflow-safe-surface`、`aiflow-readonly`）分别实测并断言：
     (a) 读取已有真实备份文件 `.codex/.aiflow-backups/<run>/config.toml` 触发 `UnauthorizedAccessException`（拒绝）；
     (b) 覆写修改该已有真实备份文件触发 `UnauthorizedAccessException`（拒绝），宿主侧回读证实原始字节 SHA-256 逐字节不变；
     (c) 在 `.codex/.aiflow-backups/` 下新建文件触发 `UnauthorizedAccessException`（拒绝），宿主侧证实新建目标文件不存在；
     (d) 正向对照：读取 `.codex/config.toml` 成功，且临时 `CODEX_HOME` 沙箱日志含 ` MXC ` 与 `phase=finished outcome=Exited(0)`。
3. 完整 `REVIEW / V1` 门禁（外部隔离非 root Linux CPython 3.11 Colab CPU 执行，绝不回退本机跑全量）：
   - 上传前核对隔离 `git bundle` 仅含公开提交且零敏感路径，记录 bundle SHA-256 与 40 位候选提交；
   - 在非 root Linux CPython 3.11 环境执行完整 `uv run --locked python -m aiflow verify TASK-0257 --actor implementer`，`10/10` 必需检查全绿（含 `src/aiflow` 综合覆盖率 `>=85%`、每域分支覆盖率 `>=85%`、`src/aiflow/codex_permissions.py` 差异覆盖率 `>=90%`、`ruff`、`mypy`）；
   - 回收产物经 `SHA256SUMS.txt`、追加式 `events.jsonl` 前缀一致、`coverage-core.xml` 实测 `branch-rate >= 0.85`、`aiflow validate TASK-0257` 与 `aiflow scope TASK-0257` 核验，随即仅释放本任务新建的 Colab 会话。
4. 保留前序、独立审查与交付门禁：
   - `.ai/tasks/TASK-0256/**` 在本分支中保持 `BLOCKED` 且与 `4aa55a7a` 逐字节一致（`tools/ci/resolve_task.py --route` 正确识别 `task_id=TASK-0257`、`retained=TASK-0256`）；
   - 独立跨家族设计审查与当前版本实施审查（`codex_reviewer.py`）均返回 `APPROVE`（0 未决严重/高危）；
   - `aiflow gate TASK-0257` 返回 `PASS`（退出码 0），远端 `ai-quality-gate` 全绿后按已授权流程以 `--merge` 合并实施 PR 与收尾 PR，随后在独立安全面 PR 交付 `quickstart.md` 与 `test_codex_permissions_runtime.py`。

## 禁止动作

- 禁止修改 `allowed_scope` 之外的任何文件（含 `docs/operations/quickstart.md`、`tests/integration/test_codex_permissions_runtime.py`、`.ai/policy/*`、`.ai/bootstrap-mode.yaml`、`AGENTS.md`、`.codex/config.toml`）；禁止篡改 `.ai/tasks/TASK-0256/**`。
- 禁止在本机运行 >50% 负载全量 `pytest`，禁止触碰或中断外部并行 Colab 会话 `[m1-v13-l4]`。
- 禁止执行 `deploy`、`delete`（含未经单独授权删除未合入分支或改写历史）、`secret_export`、`paid_external_call`，禁止打 tag、发 Release 或修改仓库设置。

## 错误行为

- 若隔离 Windows MXC 实测发现三档中任一档的读取、已有文件覆写或新建文件未被拒绝，立即停止放行并据实报告，不得删弱断言。
- 若外部 Colab CPU 不可用或分配失败，诚实停在 `IMPLEMENTING` 等待并汇报，不得自动回退本机运行全量套件。
- 若独立审查返回 `REQUEST_CHANGES`，原样留痕登记全部发现，在授权范围内修复、重验、独立复审，不得忽略或降级严重度。

## 回滚

（闭环 `D3`，严格非破坏性）

- 合入前如需撤销实现，**严禁删除未合并分支或改写历史**；保留分支及追加式 `.ai/tasks/TASK-0257/**` / `.ai/tasks/TASK-0256/**` 账本，仅通过非破坏性反向提交（`git revert`）撤销实现改动；任何未合并分支删除须另获项目所有者明确授权。
- 合入 `main` 后如需回滚，须立项新的受治理任务仅撤销 `src/aiflow/codex_permissions.py` 与 `tests/unit/test_codex_permissions.py` 改动，完整保留追加式 `.ai/tasks/TASK-0257/**` 与 `.ai/tasks/TASK-0256/**` 账本，并明确披露 `.codex/.aiflow-backups` 将恢复为在 `.codex = "read"` 下对模型可读。
