# Review Package: TASK-0228

## 审核目标

完成 Task B1（`TASK-0228`）的代码与门禁交付审核：加固 `src/aiflow/scope.py`、`src/aiflow/git_context.py`、`src/aiflow/review_service.py` 与 `src/aiflow/verifier_service.py` 的 Git 上下文观测、路径/作用域边界隔离以及评审/校验 diff 摘要一致性，确认严格落在 11 文件 `allowed_scope` 与 `.ai/tasks/TASK-0228/**` 范围内且满足全部 V1 门禁要求。

## 背景

- 基线提交：`af4f4b154ca88de1e6e8e534b3fcbc77d60a09e5`（`main`）
- 候选分支：`codex/task-b1-git-scope-path-hardening`
- 候选 `subject_commit`：`150fa601f2d49782200947b31b2ff44262008feb`
- 冻结规格：`.ai/tasks/TASK-0228/spec.md`（`spec_sha256: 38b5b824d2c518d0a02372805bf8a083edf333e3cc0abb5bb15c23336b618708`），经设计评审 `REV-0006` 与增量扩域评审 `REV-0007`（均 `APPROVE`，0 open critical/high）及常设授权 `spec` 批准冻结。
- 独立实现评审历经 `REV-0008`（关闭 10 项发现）-> `REV-0009`（关闭 4 项发现）-> `REV-0010`（关闭 4 项发现）-> `REV-0011`（`APPROVE`，0 open findings）-> Linux CI 2 项跨平台根因修复（`150fa601`）-> `REV-0012`（`APPROVE`，0 open findings）。

## 代码地图

- `src/aiflow/scope.py`：路径归一化、无条件拒绝符号链接与 Windows 重解析点/junction、单链接文件校验（放行多链接目录）、严格 `-z` NUL 帧解析、`GIT_NO_REPLACE_OBJECTS=1` / `GIT_NO_LAZY_FETCH=1`、`--ignore-submodules=none` 及 5,000 位 `TASK-` ID 映射为 `SCOPE_PATH_ESCAPE`。
- `src/aiflow/git_context.py`：Git 观测环境加固、`ls-files -v -z` 隐藏索引标志（`assume-unchanged`/`skip-worktree`）UTF-8 优先解码与检测、`cat-file --batch-check=%(objecttype)` 严格按 `\n` 拆分防 `\x0b` 伪帧、区分缺失/非 commit 对象与不可达祖先、复用 `worktree_scope_paths`、链接 `.ai` 目录前置拦截。
- `src/aiflow/review_service.py`：严格 `-z` committed diff 摘要、全路径 `.fullmatch()` ID/摘要校验、跨阶段磁盘与修订链完整性核对、无静默空回退的 `os.scandir` 目录枚举、大小写别名检测（基于显式规范文件名防 Windows `Path.resolve()` 还原大小写绕过）、`canonical_json_bytes` 严格编码（拒绝数值 `0` 冒充 `false` 及孤立代理项 `UnicodeEncodeError`）、Python 3.11 超大整数 `ValueError` 映射为 `REVIEW_STORAGE_INVALID` 并保留非 UTF-8 `STORAGE_READ_FAILED`、按阶段最新 `review_recorded` 选定并保留精确尾事件恢复与 `REV-0006 RF-001` 重放优先级。
- `src/aiflow/verifier_service.py`：与 `scope.py` / `review_service.py` 一致的 `-z` diff 摘要与 Git 环境加固，以及 `build_verifier_context` / `save_verifier_context` / `load_verifier_context` / `read_spec_digest` 治理路径前置单链接/目录安全校验。
- `tests/unit/test_scope.py`、`tests/unit/test_git_context.py`、`tests/integration/test_verification_git_scope.py`、`tests/unit/test_review_records.py`、`tests/unit/test_verifier_service.py`、`tests/integration/test_advise_command.py`、`tests/unit/test_verify_closeout.py`：覆盖上述全部安全契约、三方路径一致性与回归场景。

## 语义变更

- 统一 `scope.py`、`git_context.py`、`review_service.py` 与 `verifier_service.py` 的 Git 防旁路执行环境（`GIT_OPTIONAL_LOCKS=0`、`GIT_NO_REPLACE_OBJECTS=1`、`GIT_NO_LAZY_FETCH=1`、`--ignore-submodules=none`）与严格 NUL 帧解析，消除 `git replace`、`ignore=all` 子模块与非 ASCII 路径差异。
- `scope.py` 对业务路径与治理路径执行 fail-closed 符号链接/重解析点/硬链接拦截，并保持多链接目录兼容。
- `review_service.py` 强制全量修订链与日志绑定一致性校验、挂起未登记评审阻断、大小写文件名别名拦截、孤立代理项与超大整数解析错误映射，且所有失败路径在写入前零落盘。

## 风险

- 剩余未纳入本任务的后续加固项（Task B2：`verification_checks.py` / `gate.py`；Task B3：`task_service.py` / `approval.py` / `verification_service.py`）保持独立边界，不在本 PR 修改范围内。
- Windows 与 POSIX 在文件名大小写与符号链接创建权限上存在平台差异，已通过实盘大小写重命名测试与 `scandir` 模拟测试双重覆盖，仍需在远端 GitHub Actions CI（Linux/Windows）上确认跨平台矩阵。

## 证据

- 已验证：
  - `uv run --locked python -m aiflow verify TASK-0228 --actor implementer`（`subject_commit: 150fa601f2d49782200947b31b2ff44262008feb`，`evidence_sha256: 3c96441903dde4454e9b9a6c8e960e9c519a4ffa3b9420146c93708eb13ada73`）：10/10 必需检查全部通过（`contract`、`scope`、`ruff_check`、`ruff_format_check`、`smoke`、`unit_tests`、`regression_tests`、`mypy`、`coverage_xml`、`diff_coverage`），全量测试 `1,335 passed, 12 skipped, 0 failed`，总覆盖率 `93%`，分支覆盖率 `86.97%`，diff 覆盖率 `96%`（674 行，21 行未覆盖，均超过 `85%` / `90%` 门禁阈值）。
  - 本地独立只读 Codex 实现复审 `REV-0012`（`context_sha256: 16cb300f86848e4dd488b1c2179cd1cc39bdbf727939dc4a4fe7f055c1c8b159`）返回 `APPROVE`（0 open findings），确认 Linux CI 修复与 `REV-0008`/`REV-0009`/`REV-0010` 全部发现已关闭且无新增回归。
  - `uv run --locked python -m aiflow validate TASK-0228` 通过（`TASK-0228 valid`）。
- 未验证：
  - 远端推送至 `MaginaLW/harness-model`、PR 创建、GitHub Actions 远端必需检查（Linux/Windows CI 矩阵）与最终合并提交尚未执行（待推送后验证）。
  - 需 `CODEX_TEST_BINARY` / `AIFLOW_NODE_TEST_MATERIALS` 环境变量的 11 项可选环境测试与 POSIX 冒号文件名测试（1 项，Windows 文件系统不支持冒号）在本机跳过，由对应环境/CI 覆盖。

## 审核问题

- 11 文件 `allowed_scope` 与 `.ai/tasks/TASK-0228/**` 之外是否零越界改动？已在 `aiflow scope TASK-0228` 与 `REV-0011` 中核验无越界。
- `REV-0008`、`REV-0009`、`REV-0010` 全部发现及回归测试是否均已闭环？已在 `REV-0011` 中逐项只读实测确认关闭，当前 0 open findings。
- 常设授权 `code` 批准前提（当前版本独立实现 `APPROVE`、0 open critical/high、V1 校验全绿、无 Owner-only 项）是否全部满足？全部满足。

## 推荐结论

APPROVE
