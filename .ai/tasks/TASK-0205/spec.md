# Task Specification

## 目标

优化外部仓库接入与退出体验：在完全保留现有 `aiflow init preview` / `apply` / `inspect` / `migration-plan` / `render-python-policy` 底层契约与安全边界的前提下，新增对称的一键接入（`aiflow init install`）与安全分档卸载（`aiflow init uninstall`）命令，支持 Python 布局自动探测、可选的托管 `AGENTS.md` 标记区块与外仓 CI 模板生成及摘除，并补齐清晰可读的前置失败诊断信息。

## 范围

仅允许修改与新增以下 10 个文件（及 `.ai/tasks/TASK-0205/**` 任务账本，不含 `logs/`）：

### 1. 前置诊断与公共导出（`src/aiflow/initialization_git.py`、`src/aiflow/initialization.py`）

- `src/aiflow/initialization_git.py`：保留全部既有 `INIT_*` 错误码、安全限制与观测契约，为 `_fail(...)` 增加可选 `detail` 与 `details`，在未找到 `.git`、linked worktree、`.git/config` 含 `[include]`/`[includeIf]`/不支持语法、空仓库无 `HEAD`、索引/HEAD 已存在 `.ai/`、单文件超 4 MiB / 累计超 64 MiB / 文件数超 10,000、路径含链接或重解析点等拒绝路径输出明确的原因与仓库内相对路径诊断。
  - **脱敏约束**：`.git/config` 或 `.git/config.worktree` 拒绝仅输出相对文件名（如 `.git/config`）与原因/section 类别（如 `include`、`includeIf`、`continuation`、`invalid_header`），严禁回显配置行原文（防凭据 URL 泄露）；错误信息与 `details` 不泄露目标仓外敏感绝对路径或用户名。
- `src/aiflow/initialization.py`：保留全部既有 `INITIALIZATION_*` 错误码、安全校验与底层 API，为 `_error(...)` 增加可选 `detail` 与 `details`，针对 `EXISTING_AI`、`TARGET_PROFILE_UNSUPPORTED`（无 `.py`、根含 `package.json`、缺 `pyproject.toml`/`[project].name`、Node `package.json` 缺字段、策略版本不兼容）、`NODE_POLICY_REQUIRED`、`PREVIEW_STALE`、`PATH_UNAVAILABLE`/`BUNDLE_OR_POLICY_INVALID`（含可编辑安装缺内置资源包提示）补充可读诊断。
  - 导出公共符号：`MANAGED_AI_FILES: frozenset[str]`（固定静态集合 `{".ai/" + name for name in RESOURCE_KINDS} | {STATE, REVIEW, COMPLETE, PENDING, IDENTITY}`）、`validate_plain_path(path, *, directory=None)`（显式校验非 symlink/reparse point，文件分支同时校验 `S_ISREG` 与 `st_nlink == 1`）、`read_bounded_file(path, limit)`，供 `initialization_manage.py` 严格遵守 `test_import_boundaries.py` 跨模块公共导入边界。

### 2. Python 布局自动探测（`src/aiflow/initialization_manage.py`）

- `detect_python_layout(root: Path, *, cov_target: str | None = None, sources: Sequence[str] | None = None) -> dict[str, Any]`：
  - 所有读取与目录扫描均通过 `validate_plain_path` 与 `read_bounded_file`（限制 `pyproject.toml <= MAX_JSON_BYTES`，拒绝符号链接、重解析点与硬链接），每个候选物理目录均校验位于 `root` 内、为普通目录且至少包含 1 个非链接 `.py` 普通文件。
  - 辅助映射规则（包名/相对路径 → 物理相对目录）：若给定项本身对应 `root` 内存在且含 `.py` 的合法相对普通目录则直接命中；否则对包名做归一化 `pkg = re.sub(r"[-_.]+", "_", item.strip()).lower()`，依次查找 `src/<pkg>`、`lib/<pkg>`、`<pkg>` 中存在且含 `.py` 的普通目录，仅在唯一命中时采用（多处同时存在时 fail-closed 报错）。
  - 参数与自动探测优先级：
    1. **全显式**（同时提供 `cov_target` 与非空 `sources`）：经 `validate_coverage_target` 与 `validate_source_domain` 校验（并按首次出现顺序去重），验证每个 `source` 在 `root` 下存在且为含 `.py` 的普通目录（否则抛出 `INITIALIZATION_PYTHON_SOURCE_INVALID`）；返回 `detection_source="explicit"`。
    2. **半显式——仅传 `sources`**（`cov_target is None`）：校验全部 `sources` 存在且含 `.py`。若去重后恰有 1 个目录且通过 `validate_coverage_target`，自动令 `cov_target = sources[0]`（`detection_source="explicit_sources"`）；若多于 1 个目录，因 `render_python_policy` 仅接受单个 `cov_target`，fail-closed 抛出 `INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS` 要求同时传入 `--cov-target`。
    3. **半显式——仅传 `cov_target`**（`sources` 未传或为空）：经 `validate_coverage_target` 校验，再按辅助映射规则解析 `cov_target` 为唯一物理目录作为 `sources`（`detection_source="explicit_cov_target"`）；若找不到或存在多处匹配，fail-closed 抛出 `INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS` 要求显式传入 `--source`。
    4. **全自动探测**（两者均未传）：读取 `root / "pyproject.toml"`：
       - 首先检查 `[tool.coverage.run].source`（若为非空字符串列表）：将每项按辅助映射规则解析为唯一含 `.py` 物理目录（任一条目无法唯一解析即 fail-closed 抛出 `INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS`）。若配置列表恰有 1 项且该原始项或映射目录合法，设 `sources=[mapped_dir]`、`cov_target` 取通过 `validate_coverage_target` 的原始项（如 `sample_pkg`）或映射目录（`detection_source="coverage_config"`）；若配置列表有多个条目，因无法确定单一 `--cov-target`，fail-closed 抛出 `INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS` 并列出已解析目录指引传入 `--cov-target`。
       - 其次按 `[project].name` 归一化包名，经辅助映射规则查找 `src/<pkg>`、`lib/<pkg>`、`<pkg>` 中唯一含 `.py` 目录（命中则 `sources=[rel]`、`cov_target=rel`，`detection_source="project_name"`）。
       - 最后若 `root / "src"` 为普通目录，扫描其直接普通子目录（跳过隐藏目录、`__pycache__`、`*.egg-info`），收集含 `.py` 文件的目录：若恰好 1 个则采用（`sources=[rel]`、`cov_target=rel`，`detection_source="src_single_package"`）；若为 0 个或多于 1 个，fail-closed 抛出 `INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS`，列出候选项并提示显式传入 `--cov-target` 与 `--source`。

### 3. 一键接入（`install_initialization` 与 `aiflow init install`）

- **CLI 签名**（`src/aiflow/cli.py`）：
  - `aiflow init install --target <TARGET> [--profile <PROFILE>] [--bundle-root <DIR>] [--policy-candidate-root <DIR>] [--cov-target <TARGET>] [--source <DIR> ...] [--reviewer <LABEL>] [--with-agents] [--with-ci] [--dry-run]`
  - `--target` 沿用既有 `preview`/`apply`/`inspect` 契约，设为 `required=True, type=Path`；`--profile` 默认 `native-python-v1`；`--source` 支持可重复 `action="append"`；`--reviewer` 默认 `"self-install"`。
- **治理契约（`policy-review.json`）**：
  - `install_initialization` 在内存中构造与 `preview` 精确绑定的 `policy_review`（`outcome: "APPROVE"`、`reviewer: reviewer`，校验规则与 `_review` 保持完全一致：非空、UTF-8 `<= 128` 字节、无控制字符、不含 `\` 或 `:`，不合法抛出 `INITIALIZATION_POLICY_REVIEW_INVALID`）。
  - 默认标签 `"self-install"` 明确标示非独立人工审核；返回值包含 `"review_attestation": {"reviewer": reviewer, "self_generated": True, "independent_approval": False}`，文档同步声明 `init install` 生成的 `policy-review.json` 仅绑定本次本地初始化输入摘要，不构成外部身份认证或独立人工批准。
- **参数互斥与前置冲突校验（在写入任何目标文件之前完成）**：
  - `--with-ci` 仅支持 `profile == "native-python-v1"`，其他 profile 抛出 `INITIALIZATION_CI_PROFILE_UNSUPPORTED`。
  - 同时传入 `--policy-candidate-root` 与 `--cov-target`/`--source`，或在 Node profile 下传入 `--cov-target`/`--source`，抛出 `INITIALIZATION_OPTIONS_CONFLICT`。
  - Node profile 未传 `--policy-candidate-root` 抛出 `INITIALIZATION_NODE_POLICY_REQUIRED`。
  - 附属对象前置校验（大小写别名冲突、祖先目录与目标路径均非 symlink/reparse point、普通文件 `st_nlink == 1`、有界读取 `<= MAX_JSON_BYTES`）：
    - `--with-agents`：检查根目录 `AGENTS.md`（含大小写别名冲突检查）；若已存在且包含 `AGENTS_BLOCK_BEGIN`（前缀 `<!-- BEGIN AIFLOW:MANAGED-RULES `）或 `AGENTS_BLOCK_END`（`<!-- END AIFLOW:MANAGED-RULES -->`）任一标记，抛出 `INITIALIZATION_MANAGED_FILE_CONFLICT` 拒绝重复写入。
    - `--with-ci`：检查 `.github`、`.github/workflows`（大小写别名与非链接普通目录校验）及 `.github/workflows/ai-flow-python-gate.yml`；若该文件已存在（无论是否有托管头），抛出 `INITIALIZATION_MANAGED_FILE_CONFLICT` 拒绝覆盖。
- **执行与写入时序**：
  - 仅在 `profile == "native-python-v1"` 且未传 `--policy-candidate-root` 时，通过 `tempfile.TemporaryDirectory()` 创建仓外临时目录（显式校验其 `resolve()` 不在 `root` 内，防范 `TMPDIR` 落入目标工作树，否则抛 `INITIALIZATION_TEMP_DIR_INSIDE_TARGET`）并调用 `render_python_policy` 渲染四份候选策略；该临时目录在 `preview_initialization` 与 `apply_initialization` 全程保持存活。
  - 调用 `preview_initialization` 生成预览；若 `dry_run=True`，零写返回结构化 JSON 预览（`schema_version: "1.0"`, `kind: "aiflow-init-install"`, `dry_run: True`, `phase: "dry_run"`, `repository_id`, `profile`, `policy_version`, `python_layout`, `planned_ai_files`, `managed_extras`, `review_attestation`）。
  - 若 `dry_run=False`，先调用 `apply_initialization` 完成 `.ai/` 原子非覆盖安装（此时目标工作树未写入任何附属文件，确保 `_same_target` 摘要完整匹配），成功后再写入可选附属对象：
    - `--with-agents`：托管区块格式为 `<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=<64hex> -->\n<body>\n<!-- END AIFLOW:MANAGED-RULES -->\n`，其中 `<64hex>` 为规范化 UTF-8/LF `<body>` 的 SHA-256（使卸载判定跨版本稳定）。文件不存在时使用 `"xb"` 非覆盖创建；已存在时在校验未变后保留原换行风格追加区块，经同目录临时文件 + `os.replace` 原子写回。
    - `--with-ci`：按需创建普通目录 `.github` / `.github/workflows`，使用 `"xb"` 非覆盖写入 `.github/workflows/ai-flow-python-gate.yml`，首行为 `# Managed by aiflow init install (template: external-python-ci-v1, sha256: <64hex>)`，正文对齐 `examples/adoption/external-python-ci.yml`（UTF-8/LF）。
  - 返回结构化 JSON 摘要（`phase: "installed"`）。

### 4. 安全分档卸载（`uninstall_initialization` 与 `aiflow init uninstall`）

- **CLI 签名**（`src/aiflow/cli.py`）：
  - `aiflow init uninstall --target <TARGET> [--dry-run] [--keep-history | --purge-history] [--force]`
  - `--target` 为 `required=True, type=Path`；`--keep-history` 与 `--purge-history` 在 `argparse` 中为互斥组（同时传入以退出码 2 拒绝；Python API 直接同时传两者抛出 `INITIALIZATION_OPTIONS_CONFLICT`）。
- **分层删除白名单（绝不信任任意 JSON 路径）**：
  1. `.ai/` 托管白名单：仅限静态硬编码集合 `MANAGED_AI_FILES` 与 4 个托管目录 `DIRECTORIES`（`.ai/schemas`、`.ai/policy`、`.ai/templates`、`.ai`）。
  2. 历史白名单（仅 `--purge-history` 启用）：仅限 `.ai/tasks` 与 `.ai/mutations` 及其经全量安全预检后的普通后代文件/目录。
  3. 仓内可选托管附属对象：仅限 `AGENTS.md` 中带有效自洽标记的托管区块（摘除后若文件仅余空白则删除该文件，否则保留用户原内容），以及首行带有效托管头的 `.github/workflows/ai-flow-python-gate.yml`（仅当实际删除了该托管 CI 文件后，若 `.github/workflows`、`.github` 为普通非链接空目录才依次条件 `rmdir`）。
- **托管判定与 `absent` / 损坏 `init-state.json` 规则**：
  - `.ai/` 不存在且无托管 `AGENTS.md` 区块、无托管 CI 文件：返回 `status: "absent"`, `dry_run`, `removed_files: []`, `updated_files: []`, `removed_directories: []`, `preserved: []`, `blocked_reasons: []`, `has_history: False`, `purged_history: False`。
  - `.ai/` 存在（先做大小写冲突与普通目录校验）：仅当 `.ai/` 中存在至少 1 个托管初始化标记文件（`init-state.json`、`policy-review.json`、`init-complete.json`、`.repository-id.pending`）时视为托管安装；若全都不存在（如非托管 legacy 仓或本仓 `harness-model`），直接抛出 `INITIALIZATION_UNMANAGED_INSTALLATION` 拒绝任何操作。
  - 若存在 `init-state.json`：解析并校验其基础结构（不强制 `cli_version == CLI_VERSION`，支持升级 `aiflow` 后卸载旧版托管安装），以 `objects` 中与 `MANAGED_AI_FILES` 交集的预期 SHA-256 及 `init-state.json`/`policy-review.json`/`init-complete.json`/`repository-id` 自洽哈希核验文件是否被修改。若 `init-state.json` 缺失（partial）或损坏无法解析，记录 `corrupted_init_state` 并归入 `modified_managed`（默认拦截，仅 `--force` 允许按静态 `MANAGED_AI_FILES` 清理并绝不碰未知文件或历史）。
- **附属文件非托管与损坏判定**：
  - `AGENTS.md` 不存在或不含任何 `AIFLOW:MANAGED-RULES` 起止标记：视为非托管文件，原样保留、不阻塞、`--force` 不删。
  - `AGENTS.md` 出现单边标记、起止倒序、多个标记对或起止头格式非法（无法匹配正则 `^<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=([0-9a-f]{64}) -->$`）：记为 `agents_markers_corrupted`，**默认与 `--force` 下均拦截拒绝自动修改**（提示人工核对 `AGENTS.md`）。
  - `AGENTS.md` 恰有 1 对合法标记：计算区间正文 SHA-256 与标记内嵌 `<64hex>` 比对，一致则未修改、失配则记入 `modified_managed`（仅 `--force` 允许摘除该区块）。
  - `.github/workflows/ai-flow-python-gate.yml` 不存在或首行不以 `# Managed by aiflow init install (` 开头：视为非托管文件，原样保留、不阻塞、`--force` 不删。
  - 首行以 `# Managed by aiflow init install (` 开头但无法匹配合法托管头格式：记为 `ci_header_corrupted`，**默认与 `--force` 下均拦截拒绝删除**。
  - 首行匹配合法托管头：计算正文 SHA-256 与头内 `<64hex>` 比对，一致则未修改、失配则记入 `modified_managed`（仅 `--force` 允许删除）。
- **完整模式正交行为矩阵**（执行模式未传 `--dry-run` 时；传 `--dry-run` 时均零写返回 `status: "blocked" | "ready"` 及明细）：

| 发现条件 | 默认 | `--keep-history` | `--purge-history` | `+ --force`（可叠加前三者） |
|---|---|---|---|---|
| 符号链接 / 重解析点 / `st_nlink != 1` / 超条目上限 | 立即抛错拒绝 | 立即抛错拒绝 | 立即抛错拒绝 | 立即抛错拒绝 |
| 损坏 `AGENTS.md` 标记或损坏 CI 托管头 | 拒绝（`INITIALIZATION_UNINSTALL_BLOCKED`） | 拒绝 | 拒绝 | 仍拒绝（绝不误删损坏边界） |
| 存在 `.ai/tasks` 或 `.ai/mutations` 历史 | 拒绝（提示 `--keep-history` 或 `--purge-history`） | 允许：保留历史目录，卸载托管配置 | 允许：安全清理历史目录与托管配置 | 不改变历史处置权（仍须显式 `--keep-history` 或 `--purge-history`） |
| 存在已修改托管文件 / 区块 / CI 或损坏 `init-state.json` | 拒绝（列出路径，提示 `--force`） | 拒绝（列出路径，提示 `+ --force`） | 拒绝（列出路径，提示 `+ --force`） | 允许移除已修改托管对象（不删未知文件、不改变历史规则） |
| 存在 `.ai/` 未知非白名单文件/目录 | 拒绝（列出路径，提示默认防误删） | 保留未知对象不删除，继续卸载托管配置 | 拒绝（除非叠加 `--force`；即使 `--force` 也**保留未知对象不删除**） | 保留未知对象不删除，继续卸载允许范围 |

- **全量只读预检与安全逆序删除**：
  - 在删除任何单个文件之前，完成全量只读预检扫描：覆盖 `.ai/` 托管树、`.ai/tasks` 与 `.ai/mutations` 及其全部后代（强制硬上限 `MAX_PURGE_ENTRIES = 50_000` 防超大规模或异常目录）、`AGENTS.md` 与 `.github/workflows/ai-flow-python-gate.yml`；对每个目录与普通文件执行 `validate_plain_path`（明确拒绝符号链接、重解析点及普通文件 `st_nlink != 1`）。
  - 执行删除前对每个待删/待改目标再次 `lstat` 复核（非链接、非重解析点、普通文件 `st_nlink == 1`），并按确定逆序执行：
    1. 先撤销生效标记：`.ai/repository-id`、`.ai/.repository-id.pending`、`.ai/init-complete.json`；
    2. 再删除其余 `.ai/` 托管资源文件与 `.ai/policy-review.json`；
    3. 如 `purge_history=True`，按预检列表自底向上逐个 `os.unlink` / `os.rmdir` 清理 `.ai/tasks` 与 `.ai/mutations`；
    4. **最后删除 `.ai/init-state.json`**（确保中途若遇 I/O 失败，残余 `.ai/` 仍保留托管标记可继续安全重试卸载）；
    5. 对托管目录（`.ai/schemas`、`.ai/policy`、`.ai/templates`、`.ai`）仅在其确为空目录时执行 `os.rmdir`；
    6. 执行托管 `AGENTS.md` 摘除（原子替换或删空文件）与托管 CI 删除（若实际删除了托管 CI 且 `.github/workflows` / `.github` 为普通空目录则条件 `rmdir`）。
  - 注意：`--keep-history` 完成后 `.ai/init-state.json` 已被移除，剩余仅含历史目录的 `.ai/` 视为已卸载状态，后续再次运行 `uninstall` 将按非托管拒绝（`INITIALIZATION_UNMANAGED_INSTALLATION`），不二次自动清理历史。

### 5. 测试与文档

- `tests/unit/test_initialization_manage.py`：覆盖 `detect_python_layout` 全优先级与半显式/歧义分支、`install_initialization` 全路径（含仓外临时目录校验、附属冲突前置零残留、Node profile 拒绝 `--with-ci`/`--cov-target`、`review_attestation`）、`uninstall_initialization` 全正交矩阵（absent、非托管拒绝、损坏标记与损坏 CI 头在 `--force` 下仍拒绝、全量预检拦截 symlink/硬链接、逆序删除保底、未知文件永不删除）及 CLI 参数分派。
- `tests/unit/test_initialization.py` 与 `tests/unit/test_initialization_git.py`：补充可读诊断文案、脱敏（`.git/config` 不回显原文）及 `details` 断言，确认既有错误码零破坏。
- `tests/integration/test_external_python_verify.py`：使用独立外部 Python 仓库副本端到端验证：
  - 副本 A：`aiflow init install --with-agents --with-ci` → 跑通一条受治理任务 `start`/`facts`/`classify`/`freeze`/`verify`/`gate` → 验证 `uninstall --dry-run`、默认拦截、`uninstall --keep-history` 保留 `.ai/tasks/` 且干净移除托管配置/区块/CI、再次 `uninstall` 按非托管拒绝；
  - 副本 B：同流程跑通任务后执行 `uninstall --purge-history` 彻底清理，确认仓库恢复至接入前原状（含空 `.github/workflows`/`.github` 清理）。
- `docs/operations/initialization.md` 与 `docs/operations/adoption.md`：同步 `aiflow init install` / `uninstall` 用法、默认 `self-install` 治理边界、分档卸载矩阵与诊断说明。

## 非目标

- 不修改 `.ai/policy/*`、`.ai/schemas/*`、`.ai/templates/*`、`src/aiflow/initialization_windows.py`、`src/aiflow/initialization_posix.py`、`src/aiflow/resource_bundle.py`、`src/aiflow/verification.py` 或任何既有任务账本。
- 不改变 `init preview` / `apply` / `inspect` / `migration-plan` / `render-python-policy` 的既有输入输出契约或错误码。
- 不开放可编辑安装免打包直接读取源码仓 `.ai`（保持现有 wheel 内置资源与 `--bundle-root` 边界），不新增 Node 目标 CI 模板或通用非 Python/Node profile。
- 不在本实施 PR 修改 `README.md`、`CHANGELOG.md`、`docs/operations/maintenance-status.md` 或 `docs/operations/sdk-and-engine-plan.md`（均留待合并后的收尾文档 PR 同步）。

## 验收条件

1. `.\.venv\Scripts\python.exe -m pytest tests/unit/test_initialization_manage.py tests/unit/test_initialization.py tests/unit/test_initialization_git.py tests/unit/test_initialization_windows.py tests/unit/test_initialization_posix.py tests/unit/test_render_python_policy.py tests/unit/test_import_boundaries.py tests/unit/test_cli.py tests/integration/test_external_python_verify.py -q` 全部通过。
2. `.\.venv\Scripts\python.exe -m ruff check .`、`.\.venv\Scripts\python.exe -m ruff format --check .`、`.\.venv\Scripts\python.exe -m mypy` 与 `git diff --check` 全部退出 0。
3. 端到端集成测试在独立外部 Python 仓库副本上完整验证 `init install --with-agents --with-ci` → 真实治理任务通过 `verify` 与 `gate` → `init uninstall`（`--dry-run`、默认拒绝、`--keep-history` 保留历史、`--purge-history` 彻底清理）。
4. 正式本地原生 V1 `.\.venv\Scripts\python.exe -m aiflow verify TASK-0205 --actor implementer` 10/10 全项通过，核心分支覆盖率 >= 85%，diff coverage >= 90%。
5. 独立设计审核与实现审核最新结论均为 `APPROVE` 且无未关闭 critical/high 发现，`aiflow gate TASK-0205 --format json` 返回 exit 0（`"passed": true`）。

## 禁止动作

- 禁止破坏既有 `init` 底层子命令的错误码、安全校验或向 `.ai/` 写入未登记对象；禁止跨模块导入 `_private` 符号。
- 禁止在 `uninstall` 中使用不检查符号链接/重解析点/硬链接的盲目递归删除；禁止在未传 `--purge-history` 时删除 `.ai/tasks/` 或 `.ai/mutations/`，禁止删除非托管 `.ai/`、非托管 `AGENTS.md`、非托管 CI 文件、损坏标记文件或未知文件。
- 禁止在诊断信息中回显 `.git/config` 原始行文本或泄露敏感绝对路径/凭据。
- 禁止执行 `deploy`、`delete`、`secret_export`、`paid_external_call`，禁止绕过独立审核或 Gate 直接推送或合并。
- 禁止提交 `.ai/tasks/TASK-0205/logs/`、本机绝对路径、用户名或机器名；禁止触碰未在范围清单中的文件。

## 错误行为

- 所有初始化和卸载失败均 fail closed 并返回明确 `code`、人类可读 `message` 及脱敏结构化 `details`，绝不留下半完成状态（附属文件冲突与临时目录越界均在写入 `.ai/` 之前拒绝）。
- 无法唯一探测 Python 源码布局时抛出 `INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS`，列出候选项并提示使用 `--cov-target` 与 `--source`；参数互斥冲突抛出 `INITIALIZATION_OPTIONS_CONFLICT`；Node profile 传入 `--with-ci` 抛出 `INITIALIZATION_CI_PROFILE_UNSUPPORTED`；附属文件冲突抛出 `INITIALIZATION_MANAGED_FILE_CONFLICT`；临时目录落入目标仓抛出 `INITIALIZATION_TEMP_DIR_INSIDE_TARGET`。
- `uninstall` 遇到非托管 `.ai/` 抛出 `INITIALIZATION_UNMANAGED_INSTALLATION`；遇到符号链接/重解析点/硬链接抛出 `INITIALIZATION_PATH_LINK` / `INITIALIZATION_PATH_TYPE`；超预检条目上限抛出 `INITIALIZATION_INVENTORY_TOO_LARGE`；遇到历史、已修改托管对象、损坏标记或未知对象且未满足放行条件时抛出 `INITIALIZATION_UNINSTALL_BLOCKED` 并零删除；CLI 中 `--keep-history` 与 `--purge-history` 互斥由 `argparse` 以退出码 2 拒绝。

## 回滚

- 合入 `main` 前可在工作分支 `codex/fast-init-install-uninstall` 丢弃提交并删除分支；合入后可通过标准反向 PR（`git revert`）完整回滚全部改动，不涉及不可逆外部状态变更。
