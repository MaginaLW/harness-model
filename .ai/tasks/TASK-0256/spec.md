# Task Specification — TASK-0256

## 目标

加固 `aiflow` 的 Codex 自定义权限投影：在 `src/aiflow/codex_permissions.py` 生成的全部 3 个权限档（`aiflow-workspace`、`aiflow-safe-surface`、`aiflow-readonly`）中，显式拒绝模型读写 `.codex/.aiflow-backups`，防止沙箱内模型读取可能包含个人配置的激活前备份；同步补齐单元测试、Windows MXC 隔离运行时测试与 `docs/operations/quickstart.md` 说明。保持默认档、Policy `2.6.0`、7 条通用敏感文件拒绝模式及 `glob_scan_max_depth = 6` 均不变，不扩大任何写权限。

## 范围

允许修改的文件严格限定于 `task.yaml` 中的 4 个 `allowed_scope` 文件（及 AI Flow 管理的 `.ai/tasks/TASK-0256/**` 账本）：

- `src/aiflow/codex_permissions.py`：
  - 基于既有常量 `_ACTIVATION_BACKUPS_DIR = ".aiflow-backups"` 定义 `_CONTROL_PLANE_DENY_PATHS: tuple[str, ...] = (f".codex/{_ACTIVATION_BACKUPS_DIR}",)`；
  - 在 `_build_codex_profiles()` 的 `_build_entries()` 中，于 `readonly_paths`（含 `".codex": "read"`）之后、`_SECRET_DENY_PATTERNS` 之前，对全部 3 个档位（`aiflow-workspace`、`aiflow-safe-surface`、`aiflow-readonly`）写入 `".codex/.aiflow-backups" = "deny"`；
  - 保留 `_CONTROL_PLANE_READONLY_PATHS`（`".codex"` 仍为 `"read"`）、`_SECRET_DENY_PATTERNS`（7 条通用模式）、`DEFAULT_CODEX_PROFILE = "aiflow-workspace"`、`glob_scan_max_depth = 6`、冲突检查及 Starlark `execpolicy` 规则语义不变。
- `tests/unit/test_codex_permissions.py`：
  - 在渲染与激活相关测试中断言全部 3 个档位的 `[permissions.<profile>.filesystem.":workspace_roots"]` 均包含 `".codex/.aiflow-backups" == "deny"`，同时两个可写档仍保留 `".codex" == "read"`、全部 7 条通用敏感拒绝规则完整，且生成的 TOML 通过 `check_codex_config_conflicts`（0 冲突）；
  - 验证启用该规则后 `apply_codex_activation` 与 `rollback_codex_activation` 仍正常写入、回滚并保持幂等。
- `tests/integration/test_codex_permissions_runtime.py`：
  - 扩展 `test_windows_mxc_filesystem`，在真实 Windows MXC 沙箱（显式设置 `CODEX_TEST_BINARY`）下对全部 3 个档位验证：读取 `apply_codex_activation` 在 `.codex/.aiflow-backups/` 下生成的真实备份文件（例如原有 `config.toml` 备份）与向 `.codex/.aiflow-backups/` 写入新文件均触发 `UnauthorizedAccessException`（`"denied"`），同时以同目录 `.codex/config.toml` 可读作为正向对照，确认备份文件内容与存在状态未被篡改且沙箱日志含成功 MXC 记录。
- `docs/operations/quickstart.md`：
  - 在 Codex 权限档说明中如实补充：三个档均将 `.codex/.aiflow-backups` 设为拒绝读写（同时保留 `.codex` 其余配置只读、7 条通用敏感拒绝规则及 `glob_scan_max_depth = 6` 扫描深度限制的诚实说明）。

## 非目标

- 不修改 `pyproject.toml`、`uv.lock`、`__version__`、`CLI_VERSION`（留待后续纯净 `v1.0.0` 发版任务）。
- 不修改 `.ai/policy/*`、`.ai/bootstrap-mode.yaml`、`AGENTS.md` 或任何受治理核心状态机/Gate 逻辑。
- 不改变 `DEFAULT_CODEX_PROFILE`、不扩大任何受治理源码写权限、不引入 W2.1 动态单文件授权或常驻服务。
- 不修改 `.codex/config.toml`（本仓库不激活本地权限配置），不创建或推送 Git tag / GitHub Release。

## 验收条件

1. 单元与静态门禁（本机低负载）：
   - `pytest tests/unit/test_codex_permissions.py tests/integration/test_codex_permissions_cli.py tests/integration/test_doc_hygiene.py tests/integration/test_agent_entry_files.py -q` 全绿；
   - `ruff check .`、`ruff format --check .`、`mypy`、`git diff --check` 全部退出码 0。
2. Windows MXC 实机运行时核验（本机低负载，约 10–30 秒）：
   - 设置 `$env:CODEX_TEST_BINARY` 指向本机 `codex.exe` 运行 `pytest tests/integration/test_codex_permissions_runtime.py -q -rs`，全部用例通过（0 skipped、0 failed），证实 3 档下真实 Windows MXC 均拒绝读写 `.codex/.aiflow-backups` 备份文件且保持 `.codex/config.toml` 可读对照成立。
3. 完整 `REVIEW / V1` 门禁（外部隔离非 root Linux CPython 3.11 Colab CPU 执行，绝不回退本机跑全量；不触碰外部并行 Colab 会话）：
   - 经隔离 `git bundle` 在外部 Linux 执行完整 `python -m aiflow verify TASK-0256 --actor implementer`，`10/10` 必需检查全绿（含 `src/aiflow` 综合覆盖率 `>=85%`、分支覆盖率 `>=85%`、`src/aiflow/codex_permissions.py` 差异覆盖率 `>=90%`、`ruff`、`mypy`）；
   - 回传产物经 `SHA256SUMS.txt`、追加式 `events.jsonl` 前缀一致与 `aiflow validate TASK-0256` / `aiflow scope TASK-0256` 校验。
4. 独立审查与交付门禁：
   - 独立跨家族设计审查与实施审查（`codex_reviewer.py`）均返回 `APPROVE`（0 未决严重/高危）；
   - `aiflow gate TASK-0256` 返回 `PASS`（退出码 0），远端 `ai-quality-gate` 全绿后按已授权流程合并实施 PR 与收尾 PR。

## 禁止动作

- 禁止扩大 `allowed_scope` 之外的任何源码/策略/配置修改；禁止修改 `.ai/policy/*`、`.ai/bootstrap-mode.yaml`、`AGENTS.md` 或本仓 `.codex/config.toml`。
- 禁止在本机运行 >50% 负载全量 `pytest` 或触碰/终止外部并行 Colab 会话。
- 禁止执行 `deploy`、`delete`、`secret_export`、`paid_external_call`，禁止打 tag 或发 Release。

## 错误行为

- 若真实 Windows MXC 实测发现 `".codex/.aiflow-backups" = "deny"` 在 `".codex" = "read"` 子路径下无法生效（例如 MXC 路径优先级或前缀匹配缺陷），必须立即停止放行并据实报告，不得删弱断言或伪造通过。
- 若外部 Colab CPU 分配不可用，必须停在 `IMPLEMENTING` 等待并汇报，不得自动回退至本机运行全量套件。
- 若独立审查返回 `REQUEST_CHANGES`，保留全部历史发现并在范围内修复、重验、独立复审，不得忽略或降级严重度。

## 回滚

- 合入前可直接丢弃 `codex/task-0256-codex-backup-deny` 分支或回退实现提交。
- 合入 `main` 后如需回滚，须立项新的受治理任务仅撤销上述 4 文件改动并保留追加式 `.ai/tasks/TASK-0256/**` 账本，同时明确披露 `.codex/.aiflow-backups` 将恢复为在 `.codex = "read"` 下对模型可读。
