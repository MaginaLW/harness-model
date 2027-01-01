# TASK-0257 实施审核 · 2027-01-01

## 审核目标

核对基于 `main@c30366be8cfc107c2ed3522713057faee69d663d` 至候选实施提交 `0ee55e9beba7102b9c585876b0a3abfa14c192b4`（账本同步 `2f4b3faa2c433795ccec45aec7932eed96c8957e`）的 2 文件实现改动与原样保留的前序 `BLOCKED` 账本 `.ai/tasks/TASK-0256/**`：确认 `src/aiflow/codex_permissions.py` 在全部 3 个投影权限档中均显式拒绝模型读写 `.codex/.aiflow-backups`，紧耦合单测与隔离 Windows MXC 实测覆盖读取/覆写/新建三项拒绝及可读对照，且严格未触碰解耦安全面文档与运行时集成测试。

## 背景

本任务为前序阻塞任务 `TASK-0256`（设计评审 `REV-0001` 提出 `D1`–`D4` 发现后按规升级 `BLOCKED` 并原样留档于 `4aa55a7a`）的洁净继任任务。既有 `codex_permissions.py` 仅将 `.codex` 设为 `"read"`，未将 `.codex/.aiflow-backups` 设为 `"deny"`，存在沙箱内模型读取可能含个人配置的激活备份的风险。本任务遵循 `AGENTS.md` 安全面与治理面分离原则，仅修改受治理源码、紧耦合单测并原样保留 `.ai/tasks/TASK-0256/**`；`docs/operations/quickstart.md` 与 `tests/integration/test_codex_permissions_runtime.py` 留待本任务合入 `main` 后通过独立安全面 PR 交付。

## 代码地图

- `src/aiflow/codex_permissions.py`（+3/-0）：复用既有 `_ACTIVATION_BACKUPS_DIR = ".aiflow-backups"` 定义 `_CONTROL_PLANE_DENY_PATHS: tuple[str, ...] = (f".codex/{_ACTIVATION_BACKUPS_DIR}",)`；在 `_build_codex_profiles()` 的 `_build_entries()` 中于 `readonly_paths`（含 `".codex": "read"`）之后、`_SECRET_DENY_PATTERNS` 之前，对全部 3 个档位写入 `".codex/.aiflow-backups" = "deny"`。保持默认档、7 条通用密钥模式、`glob_scan_max_depth = 6`、冲突检查及 Starlark 规则不变。
- `tests/unit/test_codex_permissions.py`（+6/-0）：在 `test_render_codex_config_toml_profiles_and_secret_denies` 断言三档均含 `".codex/.aiflow-backups" == "deny"` 且 `check_codex_config_conflicts(text) == ()`；在 `test_codex_activation_plan_apply_idempotent_and_interrupt_rollback` 断言激活落盘的 `.codex/config.toml` 三档均含该拒绝规则，同时保持既有幂等与回滚断言通过。
- `.ai/tasks/TASK-0256/**`：通过 `git merge --no-ff`（`070f5cf9`）原样保留前序 `BLOCKED` 账本，与 `4aa55a7a` 逐字节一致（`git diff --stat 4aa55a7a HEAD -- .ai/tasks/TASK-0256` 为空）。

## 语义变更

- 离线渲染与仓库级激活生成的全部 3 个 Codex 权限档（`aiflow-workspace`、`aiflow-safe-surface`、`aiflow-readonly`）均在 `[permissions.<profile>.filesystem.":workspace_roots"]` 中追加 `".codex/.aiflow-backups" = "deny"`。
- 两个可写档仍保留 `".codex" = "read"`，`.codex/config.toml` 保持可读；宿主机外部执行的 `aiflow codex activate` / `rollback` 行为与幂等性不变；未扩大任何写权限。

## 风险

- **静态配置与深层规则边界**：本次仅针对明确固定子路径 `.codex/.aiflow-backups` 增加显式拒绝，不改变 7 条通用敏感文件模式的 `glob_scan_max_depth = 6` 限制，亦不涉及 W2.1 动态单文件授权（已移入 post-v1.0）。
- **回滚（非破坏性）**：合入前保留分支与追加式账本，仅可通过 `git revert` 非破坏性撤销实现；合入 `main` 后如需回滚，须另立受治理任务撤销上述 2 文件改动并保留 `.ai/tasks/TASK-0256/**` 与 `.ai/tasks/TASK-0257/**` 账本，同时披露 `.codex/.aiflow-backups` 将恢复为在 `.codex = "read"` 下对模型可读。

## 证据

- **已验证（独立设计审查）**：`REV-0001`（`codex-cli-0.177.3-reviewer`，`APPROVE`，0 发现，闭环前序 `TASK-0256` `D1`–`D4`）；`spec` 批准按常设授权登记。
- **已验证（本机 Windows 低负载定向回归与静态门禁，CPython 3.11.9）**：
  - `pytest tests/unit/test_codex_permissions.py tests/integration/test_codex_permissions_cli.py tests/integration/test_doc_hygiene.py tests/integration/test_agent_entry_files.py -q`：`82 passed in 19.11s`；
  - `ruff check .`、`ruff format --check .`（332 文件）、`mypy`（68 源文件 0 错）、`aiflow validate TASK-0257`、`aiflow scope TASK-0257` 全通过；
  - 提交区间 `git diff --check c30366be..0ee55e9b` 与 `c30366be..2f4b3faa` 零告警；`tools/ci/resolve_task.py --base main --head HEAD --route` 返回 `bootstrap_active=true`、`task_id=TASK-0257`、`retained=TASK-0256`。
- **已验证（隔离 Windows MXC 实机三档三项拒绝对照，闭环 `D4` 与 `REV-0002 RF-001`）**：在仓外独立临时 Git 仓与独立 `CODEX_HOME` 中用本机 `codex-cli 0.177.3` 执行 `apply_codex_activation(project, dry_run=False)` 生成激活收据（仓相对路径 `.codex/.aiflow-activation-receipt.json`）及真实备份文件（仓相对路径 `.codex/.aiflow-backups/act-20270101T144726Z-7883eda8/config.toml`，完整 64 位原始字节 `SHA-256: 1a9a168f1943e54b42944cf8f6bdac5cb4509e85de4d62620b4a4e2f4c78a2d0`），对全部 3 个档位逐一执行 `codex.exe sandbox -P <profile>`：
  - `aiflow-workspace` / `aiflow-safe-surface` / `aiflow-readonly` 均返回 `["read_denied", "overwrite_denied", "create_denied", "cfg_read_ok"]`（退出码 `0`）；
  - 宿主侧逐档复核三档运行前后备份文件完整 64 位 `SHA-256` 均为 `1a9a168f1943e54b42944cf8f6bdac5cb4509e85de4d62620b4a4e2f4c78a2d0`（逐字节不变）、新建探测路径 `.codex/.aiflow-backups/new-probe.txt` 不存在，且临时沙箱日志均含 ` MXC ` 与 `phase=finished outcome=Exited(0)`。
- **已验证（外部隔离非 root Linux CPython 3.11 Colab CPU 完整 V1，10/10 全绿，闭环 `REV-0002 RF-002`）**：
  - 上传仅含 16 个公开文件的隔离 `git bundle`（覆盖区间 `c30366be8cfc107c2ed3522713057faee69d663d..2f4b3faa2c433795ccec45aec7932eed96c8957e`，绑定候选提交 `subject_commit=0ee55e9beba7102b9c585876b0a3abfa14c192b4` 与同步头 `HEAD=2f4b3faa2c433795ccec45aec7932eed96c8957e`；`40,508 B`，完整 64 位 `SHA-256: 329b1c762e6717fe354e52d0f3e753f96ef631118e66a7c2707d1b3761cfd8b2`，零 `.local/`/凭据）至独立新建命名会话 `harness-v1-cpu`（未触碰外部并行会话，执行后已单独终止释放）；
  - `aiflow verify TASK-0257 --actor implementer`（运行 `run-20270101T144905424455Z`，见 [evidence.json](evidence.json)）`10/10` 必需检查全绿：`1,480 passed, 39 skipped in 18m40s`；核心综合覆盖率 **`93%`**（`18,678` 语句、`5,874` 分支）、独立校验 `coverage-core.xml` **`line-rate=94.39%`、`branch-rate=87.16%` (`5120/5874 >= 85%`)**、`src/aiflow/codex_permissions.py` 差异覆盖率 **`100%` (3/3 行)**、`mypy` 68 源文件 0 错；
  - 下载归档包（完整 64 位 `SHA-256: d78b05ba8bcdc75fe3844798630a11f6244b091559b23cbc71e5b00c0cc21a68`）经 28 文件 `SHA256SUMS.txt` 逐项校验、既有账本逐字节一致及 `events.jsonl` 严格只追加（`seq=10..12`）核验后落盘本地。
- **未验证**：本地 Windows 未跑全量 1,500+ 套件（受本机 `<=50%` 负载规则约束，由 Colab 非 root Linux 完成全量 V1，Windows 侧另以 82 项定向回归与真实 Windows MXC 三档实测补齐）；远端 `ubuntu-latest` `ai-quality-gate` 将在推送 PR 后实时复验；解耦安全面 `docs/operations/quickstart.md` 与 `tests/integration/test_codex_permissions_runtime.py` 将在后续独立安全面 PR 交付与验证。

## 审核问题

1. `0ee55e9b` 对 `src/aiflow/codex_permissions.py` 与 `tests/unit/test_codex_permissions.py` 的改动是否忠实实现冻结规格 `a95edc77`，无越界触碰解耦安全面文件或篡改 `.ai/tasks/TASK-0256/**`？
2. Colab 回收的 `evidence.json`（`10/10 passed`、`100%` diff 覆盖率、`87.16%` 分支覆盖率）、只追加 `events.jsonl` 及 Windows MXC 三档三项拒绝对照证据是否完备真实？
3. 本任务新增/修改账本是否零隐私路径、零凭据，满足 `aiflow gate TASK-0257` 与后续远端 `ai-quality-gate` 要求？

## 推荐结论

APPROVE。候选实现 `0ee55e9b` 仅 2 文件 +9 行，严格守住 `allowed_scope` 与安全面/治理面分离边界，已通过本机定向回归（82/82）、真实 Windows MXC 三档三项拒绝对照及外部非 root Linux Colab 完整 V1（10/10，核心 93%、分支 87.16%、差异 100%），经独立实施审查确认 0 未决严重/高危发现后可登记 `code` 批准并进入 Gate 与 PR 交付。
