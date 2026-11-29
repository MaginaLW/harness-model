# Review Package

## 审核目标

裁决 `TASK-0207` 在提交 `f43593826bfb23e0757b77a279d6781fc58cbef1`（分支 `codex/init-upgrade`，基线 `7a6d12befe02d520c2d873f12964cdb8722d8826`；含 CI 单测前向修复提交 `f4359382`）上的实现是否完整满足冻结规格 `spec.md`（sha256: `97a212854c88255c504f6184d2d06b52d2418b91054638ff93dcf6303f969d65`）与全部质量门禁，可进入常设授权代码批准与 Gate 放行阶段。

## 背景

`v0.4.0` 已交付跨仓一键接入 `aiflow init install` 与分档安全卸载 `aiflow init uninstall`，但已初始化外部仓库在升级新版 `aiflow` 资源包或修复托管配置时仍缺少安全、非破坏性的升级命令（现有 `init inspect` / `migration-plan` 仅只读诊断，而 `init apply` 禁止对已产生历史的仓库重放）。本任务在 100% 保留既有 `init` 子命令、`.ai/init-state.json` 契约、版本号与导入边界的前提下，新增 `aiflow init upgrade`（`upgrade_initialization`）。

## 代码地图

- `src/aiflow/initialization.py`：保留既有全部函数与错误码不变，新增两个公共薄原语 `load_initialization_materials`（复用 `_profile`/`_project`/`_materials`）与 `build_initialization_payloads`（复用 `_profile`/`_identifier`/`_objects`/`_digest`/`_review`/`_payloads`），严格遵守 `test_import_boundaries.py` 跨模块公共符号导入契约。
- `src/aiflow/initialization_manage.py`：
  - 新增 `DEFAULT_UPGRADE_REVIEWER = "self-upgrade"`、`_stage_python_policy`（与 `install_initialization` 共用无标志位仓外临时策略渲染）、`_scan_ai_for_upgrade`（与 `uninstall` 对等的全量只读安全预检，含 `RUNTIME_DIRECTORIES` 大小写冲突校验）、`_parse_installed_state_for_upgrade`（严格结构校验同时支持旧版 `cli_version`/`bundle_version`/`policy_version` 与 `RESOURCE_KINDS` 子集，从已安装资源子集计算预期 `resources_sha256`）、`_safe_replace_verified` / `_safe_create_new` 及主入口 `upgrade_initialization`。
  - 扩展 `_inspect_agents_file`（返回保留原换行与标记外用户内容的 `upgraded_bytes`）与 `_inspect_ci_file`（返回 `raw` 与 LF 规范化 `normalized_bytes`），加固 `_atomic_replace_file`（`os.replace` 前二次 `validate_plain_path(path, directory=False)` 并在任何异常含 `AiflowError` 下清理 `.aiflow-tmp-*` 临时文件）。
- `src/aiflow/cli.py`：在 `init` 子解析器新增 `upgrade` 子命令（`--target`、`--profile`、`--bundle-root`、`--policy-candidate-root`、`--cov-target`、`--source`、`--reviewer`、`--dry-run`、`--force`），并在 `_dispatch_initialization` 分派至 `initialization_manage.upgrade_initialization`。
- `tests/unit/test_initialization_manage.py`：新增 7 组完整单测覆盖缺失/非托管（含本仓 `harness-model`）/半完成/损坏状态拒绝、幂等 `up_to_date`、旧版 `cli_version` + CRLF + 历史/未知文件保留、仅更新附属文件不扰动 `.ai/` 元数据、旧版子集新增 Schema（`added_files`）与未知路径占位硬拦截、6 类本地修改默认拦截与 `--force` 覆盖、损坏 `AGENTS.md` 标记与损坏 CI 头在 `--force` 下硬拦截、符号链接/硬链接/`.ai/TASKS` 大小写冲突/扫描上限/并发修改/`_atomic_replace_file` 竞态零残留、Node profile 必需候选策略及 `@1 -> @2` 升级与 CLI 分派。
- `tests/integration/test_external_python_verify.py`：新增基于真实构建 wheel（无 `--bundle-root`）的端到端测试 `test_built_wheel_init_upgrade_preserves_history_uuid_and_restores_governance`，完整验证外仓 `init install --with-agents --with-ci` → 真实受治理任务 `verify`/`gate` PASS 并合入关账产生 `MERGED` 历史 → 模拟 `0.3.3` 旧版安装并验证旧版 `status` 被 `INSTALLATION_VERSION_UNSUPPORTED` 拦截 → `init upgrade --dry-run` 零写 → `init upgrade` 升级且 UUID/历史/用户 `AGENTS.md` 内容 100% 保留 → `init inspect` 恢复 `complete` 且 `status`/`validate`/`list` 全通过 → 二次 `init upgrade` 幂等返回 `up_to_date` 零写。
- `docs/operations/initialization.md`、`docs/operations/adoption.md`、`docs/operations/sdk-and-engine-plan.md`、`CHANGELOG.md`（仅 `## Unreleased`）：同步 `aiflow init upgrade` 用法、布局提示、保守拦截与硬边界说明。

## 语义变更

- 新增子命令 `aiflow init upgrade` 与 API `upgrade_initialization`；所有既有 `init` 子命令（`preview`、`apply`、`inspect`、`migration-plan`、`render-python-policy`、`install`、`uninstall`）、`.ai/init-state.json` schema 及包/策略/资源包版本保持 100% 向后兼容。
- 严格遵守“同业务规则、同向演进、合并不增标志位”原则：`load_initialization_materials`、`build_initialization_payloads` 与 `_stage_python_policy` 均无模式标志位，容错与路径校验集中在不可信文件系统、JSON 与 CLI 输入边界。
- 落实设计审核 `REV-0001` 全部 4 条实现提醒：`_atomic_replace_file` 竞态失败清理 `.aiflow-tmp-*`、`resources_sha256` 按已安装资源子集计算、`.ai/TASKS` 等 `RUNTIME_DIRECTORIES` 大小写变体按冲突拦截且仅改附属文件时不扰动 `.ai/` 元数据、以及文档提示自定义 `--cov-target`/`--source`/`--policy-candidate-root` 仓升级前先核对 `--dry-run`。

## 风险

- **覆盖用户内容或破坏身份风险**：通过拒绝非托管 `.ai/`（含 `harness-model` 本仓）、拒绝半完成与损坏安装、硬拦截损坏标记/损坏 CI 头/新托管目标未知文件占位（`--force` 亦不可绕过）、永不写入 `.ai/repository-id` / `.ai/tasks/**` / `.ai/mutations/**` / 未知文件及写后复核 `.ai/repository-id` 字节共同缓解。
- **链接替换与中途失败风险**：通过全量只读预检（拒绝符号链接、重解析点、多硬链接、大小写冲突与超 50,000 条目）、写回前并发字节比对（`INITIALIZATION_READ_CHANGED`）、`_atomic_replace_file` 替换前二次 `validate_plain_path` 及异常清理临时文件，以及严格将 `.ai/init-complete.json` 置为 `.ai/` 最后写入文件共同缓解。
- **治理边界误解风险**：输出同时在顶层与 `review_attestation` 显式声明 `self_generated: true`、`independent_approval: false`（默认 `--reviewer self-upgrade`），不冒充独立人工审批。

## 证据

- **已验证结果（本地原生 V1 全量验证）**（`python -m aiflow verify TASK-0207 --actor implementer`，提交 `f43593826bfb23e0757b77a279d6781fc58cbef1`）：10/10 项必需检查全部 `passed`（`contract`、`scope`、`ruff_check`、`ruff_format_check`、`smoke`、`unit_tests`、`regression_tests`、`mypy`、`coverage_xml`、`diff_coverage`）。
  - `pytest`：`5,433 passed, 9 skipped`（耗时 `1820.40s` / `30m20s`）。
  - 核心分支覆盖率：`91%`（`>= 85%` 门禁）；`src/aiflow/initialization_manage.py` 分支覆盖率 `95%`，`src/aiflow/initialization.py` `90%`，`src/aiflow/cli.py` `95%`。
  - `diff_coverage`：**`98%`**（Total 322 行，Missing 6 行：`src/aiflow/cli.py` 100%，`src/aiflow/initialization.py` 100%，`src/aiflow/initialization_manage.py` 98.0%，远高于 `>= 90%` 门禁）。
  - 真实构建 wheel 端到端测试 `test_built_wheel_init_upgrade_preserves_history_uuid_and_restores_governance` 与全部 7 组新增单测通过。
- **首轮 Ubuntu CI 诊断与修复**：首轮推送 `94ac2ca4` 在 Ubuntu `ai-quality-gate`（[run 46260489002](https://github.com/MaginaLW/harness-model/actions/runs/46260489002)）通过 5,357/5,358 项测试，仅因 `actions/checkout@v7` 向 `ROOT/.git/config` 写入扩展头导致 `test_upgrade_rejects_missing_unmanaged_partial_corrupted_and_invalid_options` 中对 `ROOT` 的断言命中 `INIT_GIT_CONFIG_UNSUPPORTED`（早于 `.ai/` 检查）；前向提交 `f4359382` 在干净临时仓构建完整无标记 `.ai/` 目录（含 `policy`/`schemas`/`templates`/`repository-id`）确定性验证 `INITIALIZATION_UNMANAGED_INSTALLATION`，同时断言 `ROOT` fail-closed 拒绝（`INITIALIZATION_UNMANAGED_INSTALLATION` 或 `INIT_GIT_CONFIG_UNSUPPORTED`），核心代码零改动。
- **独立审核记录**：设计审核 `REV-0001`（`APPROVE`，`findings: []`，4 条非阻塞提醒已全部落实）；首轮实现审核 `REV-0002`（针对 `50d625ba`，`APPROVE`，`findings: []`）。
- **未验证场景**：远端 Ubuntu `ai-quality-gate` 对新候选 `f4359382` 将在复审与代码批准后推送 PR #263 由 GitHub Actions 执行。

## 审核问题

1. 非托管 `.ai/`（含 `harness-model`）、半完成/损坏安装拒绝、UUID/历史/未知文件不变量、全量预检与非跟随链接原子写入顺序是否完整满足 `spec.md`？
2. 默认保守拦截、`--force` 硬边界（损坏标记/损坏 CI 头/未知目标冲突）、旧版子集 `added_files` 与仅附属变更不扰动 `.ai/` 元数据是否均获充分测试且无回归？
3. 变更范围、导入边界、版本冻结与脱敏要求（零本机路径/用户名/秘密）是否严格满足？

### 交付边界五项自检

1. **目标与关键假设**：严格聚焦 `aiflow init upgrade` 安全非破坏性托管升级，假设所有外部仓库变更均须显式触发、保留身份与历史且不放宽任何链接/覆盖保护。
2. **标准库与既有复用**：完全复用标准库 `hashlib`/`json`/`os`/`stat`/`tempfile`/`uuid` 及既有 `initialization.py`（`_profile`/`_project`/`_materials`/`_objects`/`_review`/`_payloads`）与 `initialization_manage.py`（`detect_python_layout`、`render_python_policy`、`_inspect_agents_file`、`_inspect_ci_file`、`_write_new_exclusive`、`_atomic_replace_file`），零新增依赖。
3. **最简替代核对**：在既有 `initialization_manage.py` 中直接编排升级并在 `initialization.py` 仅导出两个薄公共函数，避免新建多余模块或扩展 `init-state.json` schema。
4. **新增抽象依据**：仅新增 `load_initialization_materials`、`build_initialization_payloads` 与 `_stage_python_policy` 消除与 `install`/`preview` 的重复实现，三者均无模式标志位；CLI 仅暴露规格要求的选项，零推测性开关。
5. **文件范围边界**：严格限定于 `allowed_scope` 内的 9 个文件及 `.ai/tasks/TASK-0207/**` 账本（不含 `logs/` 与 `build/`）。当前决策机会汇总：`S=0`、`Q=0`、`U=0`、`H=1`（独立设计审核 `REV-0001` 提供 4 条精准实现加固点并全数落地）。

## 推荐结论

`APPROVE`：实现严格满足冻结规格与 4 条设计审核建议，本地原生 V1 全量 10/10 检查通过（`5,433 passed, 9 skipped`，核心分支覆盖率 `91%`，`diff_coverage` `98%`），满足独立实现审核与常设授权代码批准条件。
