# Review Package

## 审核目标

裁决 `TASK-0205` 在提交 `55359ec5c3b4d6e7c3ff26d1a16744eff6077496`（分支 `codex/fast-init-install-uninstall`，基线 `f4ccd9bcc6e6127c2f426872d049f5d62be3d825`）上的实现是否完整满足冻结规格 `spec.md`（sha256: `234253a47cdcb6607feb24bf1dc4bc47ff1d76b6598ce18138d50668ea1d0ef2`）与全部质量门禁，可进入代码批准与 Gate 放行阶段。

## 背景

既有跨仓接入需要依次手工执行 `render-python-policy`、`preview`（UTF-8 无 BOM 重定向保存至仓外）、手写脚本拼装 `policy-review.json` 与 `apply`，且 CLI 缺少对称的安全取消/卸载命令，前置拒绝信息偏简略。本任务在完全保留底层 `preview`/`apply`/`inspect`/`migration-plan`/`render-python-policy` 契约和安全防线的前提下，新增一键接入 `aiflow init install`、分档安全卸载 `aiflow init uninstall`、Python 布局自动探测、可选托管 `AGENTS.md` 区块与外仓 Python CI 模板，并补齐脱敏可读的前置诊断。

## 代码地图

- `src/aiflow/initialization_manage.py`（新增）：`detect_python_layout`、`install_initialization`、`uninstall_initialization`、托管 `AGENTS.md` SHA-256 标记区块与外仓 Python CI 托管头模板渲染/校验逻辑；仅导入 `aiflow.*` 公开符号。
- `src/aiflow/initialization.py`：保留既有 `INITIALIZATION_*` 错误码及 `_plain`/`_inventory` 契约，为 `_error(...)` 补齐脱敏可读诊断，公开导出 `MANAGED_AI_FILES`、`validate_plain_path`、`read_bounded_file`。
- `src/aiflow/initialization_git.py`：保留既有 `INIT_*` 错误码与观测契约，为 `_fail(...)` 补齐缺失 `.git`、linked worktree、空 `HEAD`、`.git/config` 不支持语法（仅报相对文件名与指令类型、不回显原文）、超限与链接路径的可读诊断。
- `src/aiflow/cli.py`：在 `init` 子解析器新增 `install` 与 `uninstall`（`--keep-history` / `--purge-history` 互斥组），分派至 `initialization_manage`。
- `tests/unit/test_initialization_manage.py`（新增）、`tests/unit/test_initialization.py`、`tests/unit/test_initialization_git.py`：全面单元测试覆盖布局探测、一键接入、正交卸载矩阵、硬链接/符号链接预检、并发修改检测、逆序删除与诊断脱敏。
- `tests/integration/test_external_python_verify.py`：新增基于内置 wheel 的端到端测试，在两个独立外部 Python 仓库副本上完整验证 `init install --with-agents --with-ci` → 受治理 AUTO 任务 `verify`/`gate` PASS → `init uninstall`（`--dry-run`、默认拒绝、`--keep-history` 与二次拒绝、`--purge-history` 彻底清理恢复）。
- `docs/operations/initialization.md`、`docs/operations/adoption.md`：同步快速接入、分档取消、`self-install` 治理边界与诊断用法。

## 语义变更

- 新增子命令 `aiflow init install` 与 `aiflow init uninstall`；既有 `init preview`/`apply`/`inspect`/`migration-plan`/`render-python-policy` 的参数、输出格式、错误码与 `.ai/init-state.json` 契约保持 100% 兼容。
- `init install` 默认以 `--reviewer self-install` 生成与预览绑定的 `.ai/policy-review.json`，并在返回值与文档中显式标明 `self_generated: true` / `independent_approval: false`，不伪装独立人工批准。
- `init uninstall` 采用严格分层白名单、全量只读预检与先撤销 `.ai/repository-id`、最后删 `.ai/init-state.json` 的逆序删除；非托管 `.ai/`、非托管 `AGENTS.md`/CI、未知文件及损坏标记均受保护。
- 抽象克制核对：`initialization_manage.py` 独立编排高层接入/取消流程，不向 `initialization.py` 塞入状态标志位；`_finalize_detected_layout` 与 `_check_scan_limit` 仅抽取同类业务规则校验，防卫性检查集中在不可信文件系统、TOML 与 CLI 输入边界。

## 风险

- **误删风险**：通过非托管 `.ai/` 拒绝（`INITIALIZATION_UNMANAGED_INSTALLATION`）、静态硬编码白名单交集、全量只读预检（拒绝 symlink/reparse point/多硬链接及超 50,000 条目）、损坏标记在 `--force` 下仍拦截、`AGENTS.md` 写回前字节未变复核与逆序删除（最后删 `init-state.json`）共同缓解。
- **跨平台路径/大小写风险**：通过 `_existing_python_dir_with_identity` 读取真实磁盘目录名并以 `(st_dev, st_ino)` 去重，避免 Windows/macOS 大小写不敏感文件系统上的大写扁平包名误判。
- **诊断泄密风险**：`.git/config` 拒绝仅报告相对路径与行号/指令类型，严禁回显原始配置行（单测已覆盖含 token URL 的 `[include]` 用例）。

## 证据

- **已验证结果（本地原生 V1 全量验证）**（`python -m aiflow verify TASK-0205 --actor implementer`，提交 `55359ec5c3b4d6e7c3ff26d1a16744eff6077496`）：10/10 项必需检查全部 `passed`（`contract`、`scope`、`ruff_check`、`ruff_format_check`、`smoke`、`unit_tests`、`regression_tests`、`mypy`、`coverage_xml`、`diff_coverage`）。
  - `pytest`：`5,424 passed, 9 skipped`（耗时 `2304.55s`）。
  - 核心分支覆盖率：`91%`（`>= 85%` 门禁）；`src/aiflow/initialization_manage.py` 分支覆盖率 `94%`。
  - `diff_coverage`：`94%`（754 行改动，Missing 41 行，`>= 90%` 门禁）。
  - 真实内置 wheel 端到端集成测试 `test_built_wheel_one_step_install_governed_task_and_staged_uninstall` 通过。
- **独立审核记录**：
  - 设计审核：`REV-0001`（`REQUEST_CHANGES`，5 项发现 `RF-001`～`RF-005` 全部修订并已关闭）→ `REV-0002`（`APPROVE`，零发现）。
  - 实现审核：首轮独立预审（针对 `51c805d6`）提出 5 项发现（大写扁平包名去重、layout 推导异常收口、`AGENTS.md` 写回前并发校验与 `mkdir` 错误包装、保留 `_plain`/`_inventory` 错误码及策略诊断补测），按 REC-11 作废早期验证并全部修复于 `55359ec5`，复审通过（`REV-0003` `APPROVE`，零遗留发现）。
- **未验证场景**：远端 Ubuntu `ai-quality-gate`（含 POSIX 真实文件系统初始化测试）将在推送分支并开 PR 后由 GitHub Actions 执行。

## 审核问题

1. 卸载正交矩阵、非托管保护、损坏标记阻断、全量预检与逆序删除是否全部无漏洞落实？——已由独立实现审核确认。
2. 既有 `init` 底层命令错误码、`.ai/init-state.json` 契约与 `test_import_boundaries.py` 是否保持零破坏？——已由 5,424 项全量回归测试确认。

### 交付边界五项自检

1. **目标与关键假设**：明确针对用户确认的 A1（一键化 `install`/`uninstall`）、A2（分档安全卸载）、A3（Python 布局自动探测、可选托管 `AGENTS.md`/CI、清晰前置诊断），严守不破坏底层安全边界假设。
2. **标准库与既有复用**：复用标准库 `tomllib`/`tempfile`/`os.scandir`/`hashlib`，直接复用现有 `preview_initialization`、`apply_initialization`、`render_python_policy`、`resolve_initialization_root`、`validate_coverage_target`、`validate_source_domain`，零新增第三方依赖。
3. **最简替代核对**：采用内嵌 SHA-256 标记区块与托管头注释识别可选附属文件，避免在 `.ai/` 中新增额外 manifest 污染既有 `init-state.json` 契约。
4. **新增抽象依据**：独立新增 `initialization_manage.py` 承载高层编排，避免 `initialization.py` 过度膨胀；所有新选项均直接对应用户确认的 A1/A2/A3 需求。
5. **文件范围边界**：严格限定在 `allowed_scope` 的 10 个文件与 `.ai/tasks/TASK-0205/**` 账本（不含 `logs/`）。决策机会汇总：`S=1`（首轮一次性 `ask_question` 确认接入形态/卸载档位/外围摩擦 3 项业务方向）、`Q=0`、`U=0`、`H=2`（独立设计审核拦截 5 项规格缺口、独立实现预审拦截 Windows 大写包名歧义等 5 项真实边界缺陷）。

## 推荐结论

`APPROVE`：功能完整落地，设计及实现双阶段独立审核均为 `APPROVE` 且零未关闭发现，原生 V1 全量 10/10 检查通过（核心分支覆盖率 91%、diff coverage 94%），满足常设授权代码批准与 Gate 放行条件。
