# Task Specification

## 目标

新增确定性 AI Flow Policy 到 Codex Custom Permissions 配置档与 Starlark Execpolicy 规则的离线投影器、配置冲突检查器及 `aiflow codex render|check` CLI 子命令（仅生成与预览，不在本仓库或任何宿主/外部 `.codex` 目录自动激活）。

## 范围

- 受控源码（2 个文件）：
  - `src/aiflow/codex_permissions.py`：复用 `aiflow.policy.load_policy_bundle`、`aiflow.errors.ContractError`、`aiflow.storage.is_reparse_or_symlink` 与标准库 `tomllib`/`json`/`pathlib`/`tempfile`/`shutil`，实现：
    - 常量 `CODEX_PROFILE_NAMES = ("aiflow-workspace", "aiflow-safe-surface", "aiflow-readonly")`、`DEFAULT_CODEX_PROFILE = "aiflow-workspace"`、`_CONTROL_PLANE_READONLY_PATHS = (".git", ".codex", ".ai/policy", ".ai/schemas", ".github", "AGENTS.md", "CLAUDE.md")`、`_SECRET_DENY_PATTERNS = (".env", ".env.*", "**/.env", "**/.env.*", "**/*.env", "**/*.pem", "**/*.key")`、`_ACTION_RULE_SPECS`（严格覆盖 `permissions.yaml` 六类受控动作：`push`, `merge`, `deploy`, `delete`, `secret_export`, `paid_external_call`）：
      - `push`（`standing_or_action`）：`["git", "push"]` 渲染为 `decision = "prompt"`，破坏性参数 `["git", "push", ["--force", "-f", "--force-with-lease", "--mirror", "--delete"]]` 渲染为 `decision = "forbidden"`；
      - `merge`（`standing_or_action`）：`["git", "merge"]` 与 `["gh", "pr", "merge"]` 渲染为 `decision = "prompt"`；
      - `deploy`（`action`）：`["gh", "release", ["create", "delete", "upload"]]`、`["twine", "upload"]`、`["npm", "publish"]` 渲染为 `decision = "forbidden"`；
      - `delete`（`action`）：`["rm", ["-rf", "-fr", "-r"]]`、`["git", "reset", "--hard"]`、`["git", "clean", ["-f", "-fd", "-fdx"]]`、`["git", "branch", "-D"]`、`["git", "tag", "-d"]` 渲染为 `decision = "forbidden"`；
      - `secret_export`（`action`）：`["gh", "auth", "token"]`、`["printenv"]` 渲染为 `decision = "forbidden"`；
      - `paid_external_call`（`action`）：`["curl"]`、`["wget"]` 渲染为 `decision = "prompt"`；
      - 每条 `prefix_rule` 均含 `match`、`not_match` 及引用 Policy `rule_id` 与 `required_approval` 的 `justification`，严禁生成 `decision = "allow"`。
    - `extract_governed_readonly_paths(policy: PolicyBundle) -> tuple[str, ...]`：读取 `HARD-REVIEW-GOVERNANCE-SURFACE` 规则 `impact_scope` `overlaps_paths`，规范化尾部 `/**`，拒绝空串、`..`、前导 `/`、`:`、`\` 或纯通配符模式（抛出 `ContractError(..., code="CODEX_POLICY_PATH_INVALID")`），合并 `(".git", ".codex")` 后去重排序返回。
    - `render_codex_config_toml(policy: PolicyBundle, *, default_profile: str = DEFAULT_CODEX_PROFILE) -> str`：校验 `default_profile` 属于 `CODEX_PROFILE_NAMES`（否则抛出 `ContractError(..., code="CODEX_PROFILE_INVALID")`），输出 `approval_policy = "on-request"`、`default_permissions = "<default_profile>"` 与 3 个 `[permissions.<name>]` profile（采用 `:minimal = "read"`、`[permissions.<name>.filesystem.":workspace_roots"]` 及 `[permissions.<name>.network] enabled = false`；其中 `aiflow-workspace` 对 `.` 为 `"write"` 且对受治理只读路径与控制面只读路径为 `"read"`；`aiflow-safe-surface` 对 `.` 为 `"write"` 且对所有受治理路径及控制面路径为 `"read"`；`aiflow-readonly` 对 `.` 为 `"read"`；全部 3 个 profile 均必须对 `_SECRET_DENY_PATTERNS` 全部 7 项密钥模式显式设置 `"deny"`）。自解析 `tomllib.loads` 并断言 `check_codex_config_conflicts(text) == ()`。严禁输出 `sandbox_mode`、`sandbox_workspace_write`、`model` 或 `model_reasoning_effort`。
    - `render_codex_execpolicy_rules(policy: PolicyBundle) -> str`：按 `(-int(r["priority"]), str(r["id"]))` 遍历 `permissions.yaml` `deny_automatic` 规则，渲染带纵深防御注释头的 Starlark `prefix_rule(...)` 块；若规则动作缺失映射则抛出 `ContractError(..., code="CODEX_PERMISSION_ACTION_UNSUPPORTED")`。
    - `check_codex_config_conflicts(config_toml_text: str) -> tuple[dict[str, str], ...]`：使用 `tomllib.loads` 解析（非法 TOML 抛出 `ContractError(..., code="CODEX_CONFIG_INVALID_TOML")`），返回按 `(code, message)` 排序的确定性告警元组（含 `code`、`severity`、`message`），检测：
      1. `CODEX_LEGACY_SANDBOX_CONFLICT`（`sandbox_mode` 或 `sandbox_workspace_write` 与 `default_permissions` 或 `permissions` 并存）
      2. `CODEX_MODEL_PINNED`（顶层或 `[agents]` 下出现 `model` 或 `model_reasoning_effort`）
      3. `CODEX_DEFAULT_PROFILE_UNDEFINED`（`default_permissions` 非内建 `:read-only`/`:workspace`/`:danger-full-access` 且未在 `[permissions]` 中定义）
      4. `CODEX_DEPRECATED_PROJECT_ROOTS_KEY`（任意 `[permissions.<name>.filesystem]` 下出现 `":project_roots"`）
      5. `CODEX_RELATIVE_PATH_OUTSIDE_WORKSPACE_ROOTS`（任意 `[permissions.<name>.filesystem]` 下直接出现非 `:`、非 `~/`、非绝对路径键）
      6. `CODEX_DANGEROUS_FULL_ACCESS`（`danger-full-access` / `:danger-full-access` 或 `approval_policy == "never"`）
    - `check_codex_config_file(config_path: Path) -> dict[str, Any]`：按完整错误契约安全读取并校验配置文件（缺失或非常规文件 -> `ContractError(..., code="CODEX_CONFIG_NOT_FOUND")`；文件或其已有祖先目录为符号链接/重解析点 -> `ContractError(..., code="CODEX_CONFIG_SYMLINK_FORBIDDEN")`；大小 `> 262_144` 字节 -> `ContractError(..., code="CODEX_CONFIG_TOO_LARGE")`；不可读 `OSError` -> `ContractError(..., code="CODEX_CONFIG_UNREADABLE")`；非法 UTF-8 -> `ContractError(..., code="CODEX_CONFIG_INVALID_UTF8")`；非法 TOML -> `ContractError(..., code="CODEX_CONFIG_INVALID_TOML")`），调用 `check_codex_config_conflicts` 返回 `{"schema_version": "1.0", "kind": "aiflow-codex-config-check", "passed": bool, "findings": [...]}`。
    - `render_codex_bundle(repository_root: Path, *, default_profile: str = DEFAULT_CODEX_PROFILE, dry_run: bool = True, output_dir: Path | None = None) -> dict[str, Any]` 与 `write_codex_bundle(...)`：通过 `load_policy_bundle` 加载当前仓库 Policy，构建 `config.toml`、`rules/aiflow-permissions.rules`、`manifest.json`（含 `activation_status: "prepared_only_not_activated"`，绝不含宿主绝对路径）。当 `dry_run=False` 时严格按以下优先级顺序执行检验与发布：
      1. **符号链接优先级检查**：要求显式提供 `output_dir`；在路径解析前先沿原始 `output_dir` 逐级执行 `lstat` 检验（含所有已有祖先组件与末端目标本身），一旦任何组件为符号链接或 Windows 重解析点/联接点（即使末端目标本身是一个已存在的符号链接），**优先**抛出 `ContractError(..., code="CODEX_EXPORT_SYMLINK_FORBIDDEN")`（优先于 `CODEX_EXPORT_EXISTS`）；
      2. **受保护路径禁止检查**：将安全路径解析为规范路径并对“原始路径及规范路径”统一校验，禁止路径或其任何祖先/路径段包含 `.codex`、`.ai`、`.git`（跨当前仓库、任意其他项目及全局路径统一生效），且禁止等于或位于 `$CODEX_HOME`、`~/.codex` 之内（`CODEX_EXPORT_TARGET_FORBIDDEN`）；
      3. **已存在目标检查**：`output_dir` 本身必须尚不存在（若 `output_dir` 已作为文件、空目录或非空目录存在，均直接拒绝并抛出 `ContractError(..., code="CODEX_EXPORT_EXISTS")`）；
      4. **跨平台无覆盖占位、FD 钉扎与可捕获错误回滚发布**：先检验并确保父目录存在（沿途组件同样无符号链接且不含 `.codex`/`.ai`/`.git`），在同父目录下的私有临时暂存目录 `.aiflow-codex-stage-*`（POSIX `dir_fd` 路径使用 `0o700` 与 `O_RDONLY | O_DIRECTORY | O_NOFOLLOW`、`O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW`）中完整写出全部 3 个文件（LF 换行）：进入 `os.open("rules", ...)` 前即记录 `rules_dir_created`，获取后记录 `rules_dir_id`；`_write_fd_text` 在 `os.open(..., O_CREAT | O_EXCL)` 打开每个暂存文件后记录 `staged_files[key]`（`(st_dev, st_ino)`）并置 `recorded = True`，若 `os.fstat(fd)` 抛出普通 `OSError` 或写入前发生可捕获异常而 `recorded` 仍为 `False`，则先在 `dir_fd` 上 `os.unlink` 该刚创建且尚未登记的暂存文件后再关闭并向上抛出，避免暂存目录残留导致 `rmdir` 失败。随后通过 `os.mkdir` 原语执行跨平台（Linux 与 Windows 均绝不覆盖已有空目录）**原子无覆盖占位创建**（若在预检后并发创建了空目录、非空目录、文件或符号链接，`os.mkdir` 原子失败于 `FileExistsError` -> 映射为 `ContractError(..., code="CODEX_EXPORT_EXISTS")`，完整保留该已有目录/文件不被替换）；占位成功后立即打开并验证目标目录属主与空目录属性（POSIX `dir_fd` 验证 `S_ISDIR`、`st_uid == os.geteuid()` 与 `os.listdir(dst_fd) == []`，路径回退分支验证 `S_ISDIR` 与非符号链接/重解析点）以绑定 `claimed_id`，再依次将暂存条目移入该新建 `output_dir`（`rules/`、`config.toml`，最后移入 `manifest.json`）。若写入、占位后验证或移入阶段发生任何可捕获异常（`Exception` / `KeyboardInterrupt`），回滚处理器按已记录的 `(st_dev, st_ino)` 身份校验后清除新建的 `output_dir`（未捕获 `claimed_id` 但 `claim_returned=True` 时经类型与属主/非符号链接复核后仅调用 `rmdir` 清理空占位目录；绝不触碰 `claim_returned=False` 的既有或并发外部目录），并**独立**执行暂存目录清理（`_cleanup_fd_dir` 在 `rules_dir_created=True` 且尚未取得 `rules_dir_id` 时清理 `rules` 空目录；即使目标目录 `rmdir` 失败，仍继续尝试清理暂存目录，并通过 `ContractError` 保留原始错误码同时附带 `cleanup error: ...` 诊断）；`finally` 块始终关闭文件描述符并在成功路径清理暂存目录。
         - **信任父目录前提与威胁模型边界（Python 标准库与 POSIX/Windows 限制）**：
           1. **受信任父目录与祖先目录要求（POSIX 与 Windows 共同适用）**：`0o700` 仅保护新建子目录自身内容，而目录项的 `rename`/`rmdir` 以及路径回退分支在 pre-identity `rmdir` 前仅检查目录类型与非符号链接/重解析点，均依赖所有相关父目录及祖先目录权限可信；本实现要求导出目标的所有既有父目录与祖先目录均为受信任目录（不存在不受信任的同级/其他主体拥有写、重命名、删除或替换目录项的权限），不支持在不可信共享可写父目录下防御跨主体替换竞争。
           2. **相邻系统调用窗口与单字节码中断边界**：Python 标准库不提供 `mkdir_and_open`、`unlink_if_inode`、`frmdir(fd)` 原语，也不存在原子 `CALL + STORE_FAST` 字节码；因此进程级实现防误撞、防符号链接/重解析点穿越及防身份不匹配误删，显式假设**不存在并发主体在相邻系统调用窗口（`os.mkdir -> os.open`、`os.stat -> os.unlink/os.rmdir` 及 pre-identity `rmdir`）内替换同名条目**，且假设**不在 `os.mkdir` 返回至赋值 `stage_created`/`rules_dir_created`/`claim_returned` 或 `os.open` 返回至进入 `_write_fd_text` 清理 `try` 块/赋值 `recorded` 的单字节码窗口内触发异步 `KeyboardInterrupt`**（强杀进程 `SIGKILL` 等不可捕获系统终止亦不在进程内清理保障范围内；若该罕见中断发生并遗留未登记条目，后续 `rmdir` 将返回清理错误诊断而非盲删未验证目录）。
      5. **预存工作记录与重评估范围（`RF-025`）**：在 `TASK-0215` 处于 `ESCALATED` 阶段且修订版规格尚未冻结前已提交并在账本中同步的 `7fa68b56c130a39053360e9ea92ed5e25d539534`（包含 `RF-020` 与 `RF-021` 改动），在本规格修订中明确登记为 `preserve_and_reassess` **预存工作**；本次设计审查与当前规格批准仅覆盖修订后规格冻结及批准进入实现（含 `begin` 后补齐 `_write_fd_text` `os.fstat` 失败清理及单测），**不**追溯授权 `7fa68b56` 为已验证或可合并状态——全部已提交改动（`47c2fcb0` + `7fa68b56` + `RF-023` 实现）必须共同重新走完 `begin` -> 全量 `V1` 验证 -> 独立实现审查 -> `code` 批准闭环。
  - `src/aiflow/cli.py`：保持 `_CMD_TABLE` 顺序（`classify` 在 `close` 之前）、`_INIT_TABLE` 全 8 项描述及现有 4 个 `_EPILOG` 分组完整不变（仅在 `Cross-Repo Init` 后追加 `  Codex Prep         : codex (render, check)`）；新增 `_CODEX_TABLE`（`render` 与 `check`）及 `_dispatch_codex`：
    - `aiflow codex render`：`--output-dir:p`、`--profile:=aiflow-workspace`、`--dry-run:*`、`--format:c=fmt:=json`，正常返回退出码 `0`。
    - `aiflow codex check`：`--config:!:p`、`--format:c=fmt:=json`，通过返回退出码 `0`，存在冲突告警返回退出码 `2`，输入/读取契约错误由 `AiflowError` 处理器输出非反射错误并返回退出码 `1`。
- 离线单元测试与本地 CLI 测试套件（3 个文件；全部运行于 Python `V1` `full_pytest` 线下测试套件，不涉及跨系统 V2 `integration_required` 外部部署验收）：
  - `tests/unit/test_codex_permissions.py`（覆盖 `codex_permissions.py` 全部函数、`_SECRET_DENY_PATTERNS` 7 项密钥模式在全部 3 个 profile 中的 `"deny"` 映射与代表路径匹配断言、6 类动作映射及 Starlark 解析验证、冲突检测器全 6 条规则、不可读/过大/符号链接/非法 UTF-8/非法 TOML 错误契约、跨任意项目 `.codex`/`.ai`/`.git` 与解析前原始路径组件符号链接/联接点拦截、末端符号链接优先返回 `CODEX_EXPORT_SYMLINK_FORBIDDEN`、已存在 `output_dir` 返回 `CODEX_EXPORT_EXISTS`；并发竞态测试在同一次调用中于 `os.mkdir` 前注入创建真实空目录并同时断言抛出 `CODEX_EXPORT_EXISTS` 与该空目录完好存活；回滚测试覆盖 `rules` 目录打开失败清理（`RF-020`）、暂存文件 `os.fstat` 普通 `OSError` 清理已创建未登记文件（`RF-023`）、`fd-pre-id-fail` 仅针对目标 `rmdir` 失败并将诊断透传调用方同时独立清理暂存目录（`RF-021`/`RF-024`）以及第一次成功移入新建 `output_dir` 后注入异常并断言 `output_dir` 与 `.aiflow-codex-stage-*` 暂存目录均被完全清除，`>= 95%` 分支/语句覆盖）
  - `tests/unit/test_cli.py`（补充 `codex --help` 列出 `render` 与 `check` 及 `_EPILOG` 包含 `Codex Prep` 的回归测试）
  - `tests/integration/test_codex_permissions_cli.py`（本地离线 CLI 端到端测试：通过 `aiflow codex render` 与 `aiflow codex check` 验收导出配置通过且无效控制配置返回退出码 `2`；当 `shutil.which("codex")` 存在时，额外运行离线 `codex execpolicy check --pretty --rules ... -- <tokens>` 验证全部 6 类受控动作的期望 `prompt`/`forbidden` 决策及未命中安全对照 `git status --short` 返回 `matchedRules == []`，并使用隔离临时 `CODEX_HOME` 与空标准输入 `input=""` 运行离线 `codex exec --strict-config --skip-git-repo-check` 验证合法配置零 TOML/schema 报错并在无提示词时立即离线退出而非法控制配置被拒绝，仅在 `shutil.which("codex") is None` 时跳过 `codex` 二进制本地契约测试）
- 任务账本：`.ai/tasks/TASK-0215/**`（不含忽略的 `logs/` 目录）。

## 非目标

- 不修改本仓库 `.codex/config.toml`，不创建 `.codex/hooks.json` 或 `.codex/rules/`，不触碰宿主 `~/.codex/`、`$CODEX_HOME` 或任何外部项目 `.codex/`。
- 不实现 `PreToolUse` hook 桥接或 `hooks.json` 导出（留待 `TASK-0216`）。
- 不发起任何网络模型推理或在线验收请求；`integration_required` 保持 `false`（仅本地离线 `V1` pytest 测试套件，非外部系统集成验收）。
- 不修改 `AGENTS.md`、`CLAUDE.md`、`.ai/policy/**`、`.ai/schemas/**`、`.github/**`、`pyproject.toml`、`uv.lock`、`README.md`、`CHANGELOG.md`、`docs/**`、`examples/**` 或 `tools/**`。
- 不弱化 `evaluate_readiness.py` F7 既有 CLI 帮助检查项或任何覆盖率/卫生门禁。

## 验收条件

1. `.venv\Scripts\python.exe -m aiflow codex render --dry-run --format json` 确定性返回 `config.toml`、`rules/aiflow-permissions.rules` 与 `manifest.json`（`activation_status == "prepared_only_not_activated"`），3 个 profile 均包含 `_SECRET_DENY_PATTERNS` 全部 7 项密钥 `"deny"` 规则，且不含 `sandbox_mode`、`sandbox_workspace_write`、`model`、`model_reasoning_effort`、`:project_roots`、`decision = "allow"` 或本机绝对路径。
2. `.venv\Scripts\python.exe -m aiflow codex render --output-dir <temp_dir>` 通过无覆盖目录占位与暂存移入写出 3 个文件（可捕获异常在回滚与暂存清理均成功时不遗留自有 `output_dir` 产物或 `.aiflow-codex-stage-*` 暂存目录；当某侧清理本身因 `OSError` 失败时，仍独立尝试清理另一侧并向调用方返回含清理诊断的 `ContractError`）；离线校验 `.venv\Scripts\python.exe -m aiflow codex check --config <temp_dir>/config.toml` 返回 `passed: true`（退出码 `0`），而含冲突或非法控制配置（如 `sandbox_mode`、`model`、`:project_roots`、`danger-full-access`）返回 `passed: false` 与结构化 `findings`（退出码 `2`）。
3. 导出至任意 `.codex` / `.ai` / `.git` 路径（跨当前仓库、外部项目或全局 `$CODEX_HOME` / `~/.codex`）、存在解析前符号链接/联接点的路径、或已存在的 `output_dir` 时均被拒绝（`CODEX_EXPORT_TARGET_FORBIDDEN` / `CODEX_EXPORT_SYMLINK_FORBIDDEN` / `CODEX_EXPORT_EXISTS`），并发空目录冲突不覆盖既有目录；可捕获中途中止在清理成功时不遗留自有 `output_dir` 产物或暂存目录，当目标 `rmdir` 失败（如 `RF-021` 注入故障）时仍独立尝试清理暂存目录并将目标删除失败诊断透传给调用方。
4. 在 `shutil.which("codex")` 可用环境，离线 `codex execpolicy check` 验证全部 6 类受控动作（`push` `prompt` 与强推 `forbidden`、`merge` `prompt`、`deploy` `forbidden`、`delete` `forbidden`、`secret_export` `forbidden`、`paid_external_call` `prompt`）与未命中安全对照 `git status --short`（`matchedRules == []`），且离线 `codex exec --strict-config --skip-git-repo-check`（空标准输入 `input=""`、隔离临时 `CODEX_HOME`）接受导出配置并拒绝非法控制配置。
5. `tests/unit/test_codex_permissions.py`、`tests/unit/test_cli.py`、`tests/integration/test_codex_permissions_cli.py` 及完整 AI Flow `V1` 验证（10/10 必需检查，含全量 pytest、`>=85%` 核心分支覆盖率、`>=90%` 变更覆盖率、`ruff check .`、`ruff format --check .`、`mypy`、`git diff --check`）、`evaluate_readiness.py` F7 检查与独立跨族设计/实现审查全部通过。

## 禁止动作

- `push`、`merge`、`deploy`、`delete`、`secret_export`、`paid_external_call`（禁用 `openai-api-mcp`）。
- 修改 `.codex/config.toml`、创建 `.codex/hooks.json` 或 `.codex/rules/`、或写入任何 `.codex/` / `~/.codex/` / `$CODEX_HOME`。
- 在 Starlark `.rules` 输出 `decision = "allow"`，或在 TOML 中输出 `sandbox_mode`、`model`、`model_reasoning_effort`。
- 使用 `shell=True`、不安全 `yaml.load`、待办占位符注释，或在受追踪文件中写入本机绝对路径或凭据前缀。

## 错误行为

- `check_codex_config_file` 对缺失/非常规文件（`CODEX_CONFIG_NOT_FOUND`）、符号链接/重解析点（`CODEX_CONFIG_SYMLINK_FORBIDDEN`）、超大文件（`CODEX_CONFIG_TOO_LARGE`）、不可读（`CODEX_CONFIG_UNREADABLE`）、非法 UTF-8（`CODEX_CONFIG_INVALID_UTF8`）与非法 TOML（`CODEX_CONFIG_INVALID_TOML`）统一抛出 `ContractError`（`AiflowError` 子类），CLI 输出结构化错误并返回退出码 `1`。
- 越界/非法 Policy 路径、不支持的 profile/action、禁止导出目标、覆盖既有文件或中途中止均抛出带稳定错误码的 `ContractError` 并回滚与独立清理暂存输出；当目标目录或暂存目录清理本身失败时，保留原始错误码并在 `ContractError` 消息中附带清理诊断（如 `cleanup error: ...`），同时仍保证另一侧独立执行清理尝试。
- `codex check` 发现配置冲突时输出结构化 findings 并返回退出码 `2`。
- 若路由分级不是 `REVIEW / V1` 或独立审查未给出 `APPROVE`，立即停止修复或上报阻塞，不跳过任何门禁。

## 回滚

- 本任务改动完全可逆，回滚严禁删除或改写 `.ai/tasks/TASK-0215/**` 追加式任务账本：
  - 合并前：移除新增文件 `src/aiflow/codex_permissions.py`、`tests/unit/test_codex_permissions.py`、`tests/integration/test_codex_permissions_cli.py`；针对共享文件 `src/aiflow/cli.py` 与 `tests/unit/test_cli.py`，从已核验归属 `TASK-0215` 的提交与未提交 hunk 构造反向补丁并先执行 `git apply --check -R`（如若分支上存在合并自 `main` 或其他无关改动且 hunk 发生重叠，立即停止并人工拆分处理，绝不直接对 `base_commit..HEAD` 整段反向回滚或覆盖工作区/暂存区无关修改）。
  - 合并后：在新受控任务中通过三方反向补丁撤销上述 5 个源码/测试文件上的合并 diff，保留 `.ai/tasks/TASK-0215/**` 追加式账本且不重写 Git 历史。
