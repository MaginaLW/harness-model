# Task Specification

## 目标

为已初始化的外部仓库新增安全、非破坏性的托管资源升级命令 `aiflow init upgrade`（及对应编排 API `upgrade_initialization`），在严格保持 `.ai/repository-id`、`.ai/tasks/**`、`.ai/mutations/**`、未知用户文件以及全部既有 `init` 子命令与 `.ai/init-state.json` 契约 100% 不变的前提下，支持只读 `--dry-run` 升级计划、幂等 `up_to_date` 检测、默认拦截本地修改与损坏标记、`--force` 强制覆盖已改托管对象，以及完整的前置安全预检。

## 范围

仅允许修改以下 9 个文件（及 `.ai/tasks/TASK-0207/**` 任务账本，不含 `logs/`）：

### 1. 底层公共原语导出（`src/aiflow/initialization.py`）

保留全部既有 `INITIALIZATION_*` 错误码、安全边界、`.ai/init-state.json` / `.ai/policy-review.json` / `.ai/init-complete.json` 契约以及 `preview_initialization` / `apply_initialization` / `inspect_initialization` / `plan_initialization_migration` / `render_python_policy` / `require_initialization_ready` 行为零变更，新增两个薄公共函数供 `initialization_manage.py` 复用（严格遵守 `test_import_boundaries.py` 公共符号导入约束）：

- `load_initialization_materials(root: Path, *, bundle_root: Path | None = None, policy_directory: Path | None = None, profile: str = PROFILE) -> tuple[dict[str, Any], dict[str, Any], dict[str, bytes]]`：依次调用 `_profile(profile)`、`_project(root, profile)` 与 `_materials(root, bundle_root, policy_directory, profile)`，验证项目结构并读取、校验目标资源包与候选 Policy 字节。
- `build_initialization_payloads(*, repository_id: str, profile: str, bundle: Mapping[str, Any], policy: Mapping[str, Any], resources: Mapping[str, bytes], reviewer: str, preview_sha256: str | None = None) -> tuple[dict[str, Any], dict[str, bytes]]`：校验 `_profile` 与 `_identifier`，复用到 `_objects`、`_review` 与 `_payloads` 为既有 `repository_id` 确定性构造规范化的 `init-state.json`、`policy-review.json`、`init-complete.json` 与资源文件字节；未提供 `preview_sha256` 时，对 `{"schema_version": "1.0", "kind": "aiflow-init-upgrade-proposal", "repository_id": ..., "profile": ..., "bundle": ..., "policy": ..., "objects": ...}` 计算确定性规范 JSON SHA-256，确保生成结果与 `require_initialization_ready` / `inspect_initialization` 100% 字节契约一致。

### 2. 安全托管升级编排（`src/aiflow/initialization_manage.py`）

- 新增常量 `DEFAULT_UPGRADE_REVIEWER = "self-upgrade"` 与公共入口 `upgrade_initialization(...)`：
  - 签名：
    `upgrade_initialization(target: Path, *, profile: str | None = None, bundle_root: Path | None = None, policy_directory: Path | None = None, cov_target: str | None = None, sources: Sequence[str] | None = None, reviewer: str = DEFAULT_UPGRADE_REVIEWER, dry_run: bool = False, force: bool = False) -> dict[str, Any]`
  - 复用 `install_initialization` 相同的 Python 候选策略暂存逻辑（抽取无标志位内部辅助 `_stage_python_policy`）：`target_profile == "native-python-v1"` 且未传 `--policy-candidate-root` 时，调用 `detect_python_layout(root, cov_target=cov_target, sources=sources)` 并在仓外临时目录（显式校验不在 `root` 内，否则抛出 `INITIALIZATION_TEMP_DIR_INSIDE_TARGET`）调用 `render_python_policy`；Node profile 必须显式传入 `--policy-candidate-root`（否则抛出 `INITIALIZATION_NODE_POLICY_REQUIRED`）。
  - 复用 `_inspect_agents_file` 与 `_inspect_ci_file` 扩展输出（不改变现有 `install` / `uninstall` 字段与语义）：
    - `_inspect_agents_file` 对有效标记对额外计算 `upgraded_bytes`（仅替换 `[begin_idx..end_idx]` 为最新 `render_managed_agents_block()`，完整保留原文件换行风格 `\r\n`/`\n`、尾部换行状态及标记前后全部用户内容）。
    - `_inspect_ci_file` 对有效托管头额外保留 `raw` 与 LF 规范化 `normalized_bytes`（兼容 Windows `core.autocrlf` 检出对比，并在写回前复核并发修改）。
- **输入参数与 Profile 校验**：
  - `_validate_reviewer(reviewer)` 校验失败抛出 `INITIALIZATION_POLICY_REVIEW_INVALID`。
  - 显式传入 `profile` 不在 `(PROFILE, *NODE_PROFILES)` 抛出 `INITIALIZATION_PROFILE_UNSUPPORTED`；未传 `profile` 时自动沿用已安装 `init-state.json` 的 `profile`。
  - 同时传 `--policy-candidate-root` 与 `--cov-target`/`--source`，或在 Node profile 下传 `--cov-target`/`--source`，抛出 `INITIALIZATION_OPTIONS_CONFLICT`。
  - 跨生态切换（Python 与 Node 互切，即 `(installed_profile in NODE_PROFILES) != (target_profile in NODE_PROFILES)`）抛出 `INITIALIZATION_PROFILE_MISMATCH`；允许同生态 Node profile 显式升级（如 `agent-bridge-node@1` → `agent-bridge-node@2` 配合显式 `3.2.0` `--policy-candidate-root`）。
- **全量只读安全预检（零写入前置拦截，与 `uninstall` 安全级别对等）**：
  - 经 `resolve_initialization_root(Path(target))` 定位普通 Git 工作树根。
  - `.ai` 经 `_find_case_entry(root, ".ai")` 检查大小写冲突（冲突抛 `INITIALIZATION_INSTALLATION_CASE_CONFLICT`）；缺失 `.ai/` 抛 `INITIALIZATION_NOT_INSTALLED`。
  - `.ai/` 中不存在任何托管标记文件（`init-state.json`、`policy-review.json`、`init-complete.json`、`.repository-id.pending`）时，视为非托管仓库（含 `harness-model` 本仓），直接抛出 `INITIALIZATION_UNMANAGED_INSTALLATION`（`--dry-run` 与 `--force` 下均拒绝）。
  - 遍历 `.ai/` 及其托管子目录（`.ai/policy`、`.ai/schemas`、`.ai/templates`）：强制执行 `_check_scan_limit`（上限 `MAX_PURGE_ENTRIES = 50_000`，超限抛 `INITIALIZATION_INVENTORY_TOO_LARGE`）、对每个条目执行 `validate_plain_path`（拒绝符号链接/重解析点 `INITIALIZATION_PATH_LINK` 及多硬链接/非普通文件 `INITIALIZATION_PATH_TYPE`）、检测同目录大小写冲突及托管目录/文件名大小写偏差（抛 `INITIALIZATION_INSTALLATION_CASE_CONFLICT`）。对 `.ai/tasks` 与 `.ai/mutations` 仅检验其目录条目自身为普通目录（不递归改写也不进入扫描历史内容），记入 `preserved`。
  - **拒绝半完成与结构损坏安装（即使传入 `--force` 亦立即抛错，绝不猜测或重建身份）**：
    - 存在 `.ai/.repository-id.pending`、缺失任一托管目录（`DIRECTORIES`）或缺失 `init-state.json` / `policy-review.json` / `init-complete.json` / `repository-id` 或缺失 `init-state.json` `objects` 中记录的任一已安装资源文件 → 抛 `INITIALIZATION_INSTALLATION_INCOMPLETE`。
    - `init-state.json` 或 `init-complete.json` 非合法 JSON、缺键/多余键、非法的 `schema_version`/`kind`/`profile`/`bundle`/`policy`/`objects` 结构、含静态白名单 `MANAGED_AI_FILES | set(DIRECTORIES)` 之外路径、缺四份策略条目、`policy.files` 与 `objects` 不一致、资源总字节超 `MAX_BUNDLE_BYTES`，或 `init-complete.json` 的 `repository_id` 与 `init-state.json` 不一致 → 抛 `INITIALIZATION_INSTALLATION_STATE_INVALID`（注意：允许旧版 `cli_version`、`bundle_version`、`policy_version` 及 `RESOURCE_KINDS` 子集以支持真实跨版本升级与 `added_files`）。
    - `.ai/repository-id` 字节不等于 `(state["repository_id"] + "\n").encode("utf-8")` → 抛 `INITIALIZATION_IDENTITY_INVALID`。
- **本地修改判定、保守默认拦截与 `--force` 行为矩阵**：
  - 分别比对磁盘实际字节与 `init-state.json` / `init-complete.json` 记录摘要，识别本地修改的托管对象记入 `modified_managed_files`：
    - 任一已记录 `.ai/` 资源文件字节 SHA-256 偏离 `init-state.json` `objects` 记录值；
    - `.ai/init-state.json` 非规范 JSON 或与 `init-complete.json` 的 `state_sha256` 失配；
    - `.ai/policy-review.json` 实际 SHA-256 与 `init-state.json` 或 `init-complete.json` 记录值失配；
    - `.ai/init-complete.json` 非规范 JSON 或 `resources_sha256`/`preview_sha256` 失配；
    - 已安装的托管 `AGENTS.md` 区块正文 SHA-256 与开始标记失配（`status == "modified"`）；
    - 已安装的托管 `.github/workflows/ai-flow-python-gate.yml` 正文 SHA-256 与托管头失配（`status == "modified"`，仅 `native-python-v1`）。
  - **不可由 `--force` 绕过的硬拦截**：
    - `AGENTS.md` 标记损坏（`agents_markers_corrupted`）：默认与 `--force` 均拦截，绝不覆盖或删除；
    - `.github/workflows/ai-flow-python-gate.yml` 托管头损坏（`ci_header_corrupted`）：默认与 `--force` 均拦截，绝不覆盖或删除；
    - 新版目标资源路径（旧 `init-state.json` 未记录）在磁盘上已被未知用户文件占据（`unknown_target_conflict`）：默认与 `--force` 均拦截，绝不覆盖未知文件。
  - **可由 `--force` 放行的保守拦截**：
    - `modified_managed_files` 非空且 `force=False` → 加入 `blocked_reasons`（`code: "modified_managed_files"`），零写入拦截；`force=True` 时允许将上述已修改的托管文件覆盖为规范目标版本（仍严格保留 `AGENTS.md` 标记外的用户内容、未知文件、`.ai/repository-id` 与 `.ai/tasks/**` / `.ai/mutations/**`）。
  - **不碰撞的未知文件与非托管附属文件**：
    - `.ai/` 内不与托管路径冲突的未知文件/目录、非托管 `AGENTS.md`、非托管 `.github/workflows/ai-flow-python-gate.yml`、`.ai/tasks`、`.ai/mutations` 与 `.ai/repository-id` 始终原样保留并列于 `preserved`（绝不创建未曾安装的 `AGENTS.md` 或 CI 文件）。
  - **幂等 `up_to_date` 判定**（必须在 `blocked_reasons` 为空后评估）：
    - 当 `blocked_reasons` 为空，且无新增资源（`added_files == []`）、无待更新资源或托管附属文件、且 `profile`、`bundle`（含 `cli_version`/`bundle_version`/`manifest_sha256`）、`policy`（含 `policy_version`/`semantic_sha256`/`files`）与 `objects` 均与目标一致、且元数据未被本地修改时，无论 `dry_run` 为真或假，均零写入返回 `status: "up_to_date"`。
- **结构化确定性 JSON 输出**：
  - 始终包含稳定键集合：`schema_version: "1.0"`、`kind: "aiflow-init-upgrade"`、`status`（`"up_to_date"` | `"blocked"` | `"ready"` | `"upgraded"`）、`dry_run`、`force`、`repository_id`、`profile`、`previous_profile`、`previous_bundle`、`target_bundle`、`previous_policy_version`、`policy_version`、`python_layout`、`updated_files`、`added_files`、`unchanged_files`、`modified_managed_files`、`preserved`、`blocked_reasons`、`self_generated: True`、`independent_approval: False`、`review_attestation: {"reviewer": ..., "self_generated": True, "independent_approval": False}`。
  - 当 `dry_run=True` 时，零写入返回上述完整计划（若存在拦截原因，`status: "blocked"`；若无需升级，`status: "up_to_date"`；否则 `status: "ready"`）。
  - 当 `dry_run=False` 且 `blocked_reasons` 非空时，零写入抛出 `INITIALIZATION_UPGRADE_BLOCKED`（`details` 含 `status: "blocked"`、`blocked_reasons`、`modified_managed_files`、`preserved`），CLI 以非零退出码 1 退出。
- **安全非跟随链接写入顺序（`dry_run=False` 且非 `up_to_date`）**：
  - 每个写入目标均校验位于 `root` 内；所有更新文件在写回前再次通过 `read_bounded_file` 复核字节与预检一致（并发变更抛 `INITIALIZATION_READ_CHANGED`），`_atomic_replace_file` 在 `os.replace` 前再次校验 `validate_plain_path(path, directory=False)` 拒绝链接/重解析点/硬链接替换；新增文件使用 `_write_new_exclusive`（`"xb"` + `fsync`）。
  - 严格顺序：① 写入 `added_files`；② 原子替换已变更的 `.ai/` 资源文件；③ 依次原子替换 `.ai/policy-review.json` → `.ai/init-state.json` → **最后替换 `.ai/init-complete.json`**（确保中途 I/O 失败不会产生误判为完整的状态，且 `.ai/init-state.json` 与 `.ai/repository-id` 保持托管可恢复）；④ 按需原子替换已安装且变更的托管 `AGENTS.md` 区块与托管 CI 工作流；⑤ 复核 `.ai/repository-id` 字节未变后返回 `status: "upgraded"`。

### 3. CLI 子命令（`src/aiflow/cli.py`）

- 在 `init` 子解析器新增 `upgrade` 子命令：
  `aiflow init upgrade --target TARGET [--profile PROFILE] [--bundle-root DIR] [--policy-candidate-root DIR] [--cov-target TARGET] [--source DIR ...] [--reviewer REVIEWER] [--dry-run] [--force]`
  （`--target` 必填 `type=Path`；`--profile` 默认 `None`；`--source` 可重复 `action="append"`；`--reviewer` 默认 `"self-upgrade"`；`--dry-run` 与 `--force` 为 `action="store_true"`）。
- 在 `_dispatch_initialization` 中分派至 `initialization_manage.upgrade_initialization(...)`，按既有 `json.dumps(result, sort_keys=True)` 输出。

### 4. 测试与文档

- `tests/unit/test_initialization_manage.py`：覆盖 `upgrade_initialization` 全行为与边界（非托管 `.ai/` 含 `harness-model` 本仓拒绝、缺失 `.ai/`、partial/pending/缺文件/损坏 JSON/UUID 失配拒绝、幂等 `up_to_date` 零写、`--dry-run` 零写完整计划、旧版 `cli_version`/模板/`AGENTS.md`/CI 升级与 CRLF+用户内容保留、新增 schema `added_files` 与未知路径冲突拦截、本地修改 `.ai/` 资源/`init-state.json`/`policy-review.json`/`init-complete.json`/`AGENTS.md`/CI 默认拦截与 `--force` 覆盖、损坏 `AGENTS.md` 标记与损坏 CI 头在 `--force` 下仍拦截、symlink/hardlink/大小写冲突/扫描上限预检、并发写回检测、Node profile 必需 `--policy-candidate-root` 及 `@1 -> @2` 升级与跨生态拒绝、保留 `.ai/repository-id`/`.ai/tasks`/`.ai/mutations`/未知文件、以及 CLI `aiflow init upgrade` 参数分派）。
- `tests/integration/test_external_python_verify.py`：新增基于真实构建 wheel（不传 `--bundle-root`）的端到端测试：在独立外部 Python 仓库执行 `init install --with-agents --with-ci` → 创建并验证受治理任务产生 `.ai/tasks/` 历史 → 模拟旧版本托管安装（旧 `cli_version`、旧 `spec.md`、旧托管 `AGENTS.md` 区块与旧托管 CI 工作流且摘要自洽）并确认旧版 `status` 被 `INSTALLATION_VERSION_UNSUPPORTED` 拦截 → 执行 `init upgrade --dry-run` 确认零写与计划 → 执行 `init upgrade` 确认 `.ai/repository-id` 与任务历史字节完全保留、`init inspect` 恢复 `complete` 且任务 `status`/`validate`/`gate` 全通过 → 二次 `init upgrade` 返回 `up_to_date` 且零写。
- `docs/operations/initialization.md`、`docs/operations/adoption.md`、`docs/operations/sdk-and-engine-plan.md`、`CHANGELOG.md`（仅 `## Unreleased`）：同步 `aiflow init upgrade` 用法、默认保守拦截与 `--force` 语义、托管边界与升级能力现状。

## 非目标

- 不修改包版本、`__version__`、`CLI_VERSION`、`BUNDLE_VERSION`、`POLICY_VERSION`、`pyproject.toml`、`uv.lock`、`.ai/policy/*`、`.ai/schemas/*`、`.ai/templates/*`、`.github/workflows/*` 或任何既有任务账本。
- 不改变既有 `init preview` / `apply` / `inspect` / `migration-plan` / `render-python-policy` / `install` / `uninstall` 子命令契约及 `.ai/init-state.json` schema。
- 不在 `init upgrade` 中自动创建原先未安装的 `AGENTS.md` 或 CI 工作流，不新增推测性配置开关（如 `--with-agents` / `--with-ci` 混入升级或自动回滚快照存储）。
- 不在本实施 PR 修改 `docs/operations/maintenance-status.md`（留待合并后的 `MERGED` 收尾 PR 同步）。

## 验收条件

1. `.\.venv\Scripts\python.exe -m pytest tests/unit/test_initialization_manage.py tests/unit/test_initialization.py tests/unit/test_cli.py tests/unit/test_import_boundaries.py tests/integration/test_external_python_verify.py tests/integration/test_agent_entry_files.py -q` 全部通过。
2. `.\.venv\Scripts\python.exe -m ruff check .`、`.\.venv\Scripts\python.exe -m ruff format --check .`、`.\.venv\Scripts\python.exe -m mypy` 与 `git diff --check` 全部退出 0。
3. 真实内置 wheel 端到端集成测试完整覆盖模拟旧版托管安装 + 任务历史保留 + `--dry-run` + `upgrade` 升级恢复治理命令可用 + 二次幂等 `up_to_date`。
4. 正式本地原生 V1 `.\.venv\Scripts\python.exe -m aiflow verify TASK-0207 --actor implementer` 10/10 全项通过，核心分支覆盖率 >= 85%，diff coverage >= 90%。
5. 独立设计审核与实现审核最新结论均为 `APPROVE` 且无未关闭 critical/high 发现，`aiflow gate TASK-0207 --format json` 返回 exit 0（`"passed": true`）。

## 禁止动作

- 禁止修改或重生成 `.ai/repository-id`、禁止读写/删除 `.ai/tasks/**` 与 `.ai/mutations/**` 内容、禁止修改或删除未知用户文件。
- 禁止升级非托管 `.ai/`（含 `harness-model` 本仓）或半完成/结构损坏的安装；禁止在 `--force` 下覆盖或删除损坏的 `AGENTS.md` 标记、损坏的 CI 托管头或占位未知文件。
- 禁止在跨模块导入中使用 `_private` 符号；禁止降低路由或验证等级；禁止手工编辑 `.ai/tasks/TASK-0207/task.yaml` 或 `events.jsonl`。
- 禁止执行 `deploy`、`delete`、`secret_export`、`paid_external_call`；禁止提交 `.ai/tasks/TASK-0207/logs/`、`build/`、本机绝对路径、用户名或机器名；禁止触碰范围清单外文件。

## 错误行为

- 所有参数、前置安全预检与状态校验均 fail closed，零写入目标仓库，返回明确 `INITIALIZATION_*` / `INIT_*` 错误码、可读诊断与脱敏 `details`：
  - 目标无 `.ai/`：`INITIALIZATION_NOT_INSTALLED`；
  - 非托管 `.ai/`：`INITIALIZATION_UNMANAGED_INSTALLATION`；
  - 半完成安装（含 `.repository-id.pending`、缺目录或缺已记录文件）：`INITIALIZATION_INSTALLATION_INCOMPLETE`；
  - `init-state.json` / `init-complete.json` 结构损坏或越出静态白名单：`INITIALIZATION_INSTALLATION_STATE_INVALID`；
  - `.ai/repository-id` 内容与状态不符：`INITIALIZATION_IDENTITY_INVALID`；
  - 符号链接/重解析点：`INITIALIZATION_PATH_LINK`；多硬链接/非普通文件：`INITIALIZATION_PATH_TYPE`；大小写冲突：`INITIALIZATION_INSTALLATION_CASE_CONFLICT`；超扫描上限：`INITIALIZATION_INVENTORY_TOO_LARGE`；
  - 参数冲突：`INITIALIZATION_OPTIONS_CONFLICT`；跨生态 profile 切换：`INITIALIZATION_PROFILE_MISMATCH`；不支持 profile：`INITIALIZATION_PROFILE_UNSUPPORTED`；Node 缺候选策略：`INITIALIZATION_NODE_POLICY_REQUIRED`；非法 reviewer：`INITIALIZATION_POLICY_REVIEW_INVALID`；临时目录落入目标仓：`INITIALIZATION_TEMP_DIR_INSIDE_TARGET`；
  - 写回前检测到并发修改：`INITIALIZATION_READ_CHANGED`；新增文件并发碰撞：`INITIALIZATION_MANAGED_FILE_CONFLICT`；
  - 存在拦截原因（本地修改且未传 `--force`，或存在损坏标记/损坏 CI 头/未知目标路径碰撞）：`--dry-run` 零写返回 `status: "blocked"`，非 `--dry-run` 零写抛出 `INITIALIZATION_UPGRADE_BLOCKED`（CLI 退出码 1）。

## 回滚

- 合入 `main` 前可在工作分支 `codex/init-upgrade` 丢弃提交并删除分支；合入后可通过标准反向 PR（`git revert`）完整回滚全部改动，不涉及不可逆外部状态变更。
