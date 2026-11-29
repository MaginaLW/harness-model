# Changelog

本项目使用语义化版本。`0.1.0`、`0.2.0`、`0.3.0`、`0.3.1`、`0.3.2`、`0.3.3`、`0.4.0` 与 `0.5.0` 均固定本地可安装、可审计的源码基线；不代表
package 已发布到外部 registry。

## Unreleased

## 0.5.0 - 2026-11-29

### Changed

- 将源码包版本、运行期 `__version__`、`CLI_VERSION`、`uv.lock` 元数据、版本断言与发布文档从 `0.4.0` 提升至 `0.5.0`（TASK-0208，PR #265 / #266；经项目所有者授权，于 `5acd0322` 同步完成 `v0.5.0` annotated tag `a0927327` 与 [GitHub Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.5.0) 发布，并附带经独立审核的 `aiflow-0.5.0-py3-none-any.whl`、`aiflow-0.5.0.tar.gz` 与 `SHA256SUMS.txt` 资产）。

### Added

- 新增已初始化外部仓库的安全非破坏性升级命令 `aiflow init upgrade`（`upgrade_initialization` 与底层公共原语 `load_initialization_materials`、`build_initialization_payloads`），严格拒绝非托管 `.ai/`（含 `harness-model` 本仓）及半完成/损坏安装，全程执行全量只读安全预检（拒绝符号链接、重解析点、多硬链接、大小写冲突与超限目录）与非跟随链接原子替换（最后更新 `.ai/init-complete.json`）；默认拦截本地修改的托管资源/元数据/托管 `AGENTS.md` 区块/托管 CI 文件并支持 `--dry-run`、幂等 `up_to_date` 与 `--force`（损坏标记/损坏 CI 头/新托管路径未知文件占位在 `--force` 下仍硬拦截），同时严格保持 `.ai/repository-id`、`.ai/tasks/**`、`.ai/mutations/**` 及未知用户文件零修改（TASK-0207，PR #263 / #264）。

## 0.4.0 - 2026-11-29

### Changed

- 将源码包版本、运行期 `__version__`、`CLI_VERSION`、`uv.lock` 元数据、版本断言与发布文档从 `0.3.3` 提升至 `0.4.0`（TASK-0206，PR #259 / #260；经项目所有者授权，于 `3b6c7325` 同步完成 `v0.4.0` annotated tag `38c25e90` 与 [GitHub Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.4.0) 发布，并附带经独立审核的 `aiflow-0.4.0-py3-none-any.whl`、`aiflow-0.4.0.tar.gz` 与 `SHA256SUMS.txt` 资产）。

### Added

- 新增跨仓一键接入命令 `aiflow init install`、分档安全取消命令 `aiflow init uninstall` 及编排模块 `src/aiflow/initialization_manage.py`（TASK-0205，PR #256 / #257）：
  - 支持外部 Python 仓库 `pyproject.toml` 布局自动探测（显式参数 → `[tool.coverage.run].source` → `[project].name` 匹配 `src/<pkg>`/`lib/<pkg>`/`<pkg>` → `src/` 唯一子包，采用 `(st_dev, st_ino)` 物理去重与磁盘真实大小写解析，歧义或非法目录 fail-closed 报错），仓外临时目录渲染便携 Policy 并复用 `preview_initialization` / `apply_initialization` 完成非覆盖原子安装；支持 `--dry-run`、默认 `--reviewer self-install`（输出显式标明 `independent_approval: false`）以及可选 `--with-agents`（带正文 SHA-256 的 HTML 注释标记区块）与 `--with-ci`（带 SHA-256 托管头的外仓 Python CI 工作流），冲突均在写 `.ai/` 前前置拒绝。
  - `aiflow init uninstall` 强制拒绝非托管 `.ai/`、仅在静态硬编码白名单交集内执行移除、全量只读预检拦截符号链接/重解析点/多硬链接与超 50,000 条目目录，并提供正交分档（`--dry-run`、默认保守拦截历史/修改/未知文件、`--keep-history` 保留历史、`--purge-history` 自底向上安全清理历史、`--force` 移除已改托管对象但绝不删未知文件或损坏标记）及逆序删除（先撤销 `.ai/repository-id`，最后删 `.ai/init-state.json`）。
  - 为 `src/aiflow/initialization.py` 与 `src/aiflow/initialization_git.py` 补齐脱敏可读的前置失败诊断（保持全部既有 `INIT_*` / `INITIALIZATION_*` 错误码、`_plain`/`_inventory` 契约与 `.ai/init-state.json` 格式不变，`.git/config` 拒绝不回显配置行原文），并补充单元测试及内置 wheel 端到端闭环集成测试与运维文档（`initialization.md`、`adoption.md`）。

## 0.3.3 - 2026-11-28

### Changed

- 将源码包版本、运行期 `__version__`、`CLI_VERSION`、`uv.lock` 元数据、版本断言与发布文档从 `0.3.2` 提升至 `0.3.3`（TASK-0204，PR #252 / #253；经项目所有者授权，于 `bb20bc14` 同步完成 `v0.3.3` annotated tag `5ede3d2c` 与 GitHub Release 发布）。
- 将收尾与保留账本校验能力抽离至可安装模块 `src/aiflow/closeout_check.py`（自包含只读 `_git_bytes` 含 `GIT_OPTIONAL_LOCKS=0`、仅导入 `aiflow.*` 公共符号并通过 `schema_directory_context(root / SCHEMA_RELATIVE_DIRECTORY)` 从目标仓库加载 Schema），在 `src/aiflow/task_service.py` 公开 `is_subject_sync_staged_patch` 与 `require_merge_commit`（保留私有别名向后兼容），将 `tools/ci/verify_closeout.py` 收敛为兼容薄包装，并在 `tests/unit/test_verify_closeout.py` 补充直接 API 与 `python -m aiflow.closeout_check` 子进程便携性测试（TASK-0202，PR #247 / #248）。
- 在外仓 Python CI 参考工作流 [external-python-ci.yml](examples/adoption/external-python-ci.yml) 与运维文档（`adoption.md`、`initialization.md`）接入基于已安装包 `python -m aiflow.closeout_check` 的合入后 `MERGED` 收尾 PR 校验分支，并在 [test_external_python_verify.py](tests/integration/test_external_python_verify.py) 补充端到端验证（PR #249）。

### Fixed

- 为 `setup.py` 中 `ResourceEggInfo.finalize_options` 自建的 `build/aiflow-egg-info-*` 临时目录注册 `atexit` 安全清理函数 `_cleanup_owned_egg_base`（校验 `aiflow-egg-info-*` 前缀与 `build/` 父路径并复用 `_guard_metadata_path(path, inspect_children=True)`，自底向上 `os.unlink`/`os.rmdir` 删除自建目录且不触碰 `build/` 本身或兄弟目录），并在 `tests/integration/test_resource_bundle_distribution.py` 补充 wheel 构建与 PEP 517 元数据准备退出清理及兄弟目录保留回归测试（TASK-0203，PR #250 / #251）。
- 为 `src/aiflow/cli.py` 默认文本 stdout 与 stderr 输出新增 `_write_line(...)` 回退（仅对当前流编码无法表示的字符执行 `backslashreplace`，UTF-8 流与可编码字符 100% 字节一致，且保持 `aiflow observe` stdout、`atomic_write_json` 与规范摘要零变更），并在 `tests/unit/test_cli_error_output.py` 补充 `cp1252` / `gbk` / `utf-8` 流单测与子进程回归测试（TASK-0201，PR #245 / #246）。

## 0.3.2 - 2026-11-28

### Changed

- 将源码包版本、运行期 `__version__`、`CLI_VERSION`、`uv.lock` 元数据、版本断言与发布文档从 `0.3.1` 提升至 `0.3.2`（TASK-0200，PR #242 / #243；经项目所有者授权，于 `a0e8bb14` 同步完成 `v0.3.2` annotated tag `a978a134` 与 GitHub Release 发布）。
- 加固内置资源包 wheel 下的外仓 Python CI 便携端到端验证（含 `aiflow list` 闭环）、`external-python-ci.yml` 与运维接入文档，并对齐 `test_acceptance_traceability.py` mypy 入口断言（PR #239）。

### Added

- 补齐内置资源包构建 wheel 的外部 Python 仓库隔离端到端闭环验证（[test_external_python_verify.py](tests/integration/test_external_python_verify.py) 在源码树外构建并安装 `.whl`，不传 `--bundle-root` 跑通 `init render-python-policy`、`init preview`/`apply`/`inspect`、V1 验证、零写 `advise` 与 `gate PASS`），并新增外仓 Python CI 参考工作流 [external-python-ci.yml](examples/adoption/external-python-ci.yml) 及运维文档索引（PR #235）。
- 新增严格只读任务列表命令 `aiflow list`（`--all` 与可重复 `--state <STATE>` 互斥，支持 `--format {text,json}`，默认排除 `MERGED`、`counts_by_state` 统计全部已扫描有效任务），并在 `src/aiflow/status_service.py` 导出 `TaskListEntry`、`TaskListReport`（`schema_version="1.0"`、`kind="aiflow-task-list"`、`to_json()` 使用 `ensure_ascii=True`）与 `list_tasks`；兼容 `creation_failed.json`（`incomplete_tasks`）与空/仅含普通 `logs/` 子目录的历史任务目录（`logs_only_tasks`），对符号链接、重解析点、损坏/待物化任务及意外文件 fail closed，对 `.ai/` 保持零写入（TASK-0198，PR #236 / #237）。

### Fixed

- 将受影响 CLI stdout JSON 展示输出（`status_service.StatusSummary.to_json`、`gate.GateDecision.to_json` 与 `cli.py` 中 `review context` stdout、`review show --format json`、`advise --format json`）统一改为 `ensure_ascii=True`，并在 `tests/unit/test_cli_error_output.py` 补充单元测试与 `PYTHONIOENCODING=cp1252`/`gbk` 真实子进程编码回归测试，消除 Windows 非 UTF-8 管道下的 `UnicodeEncodeError`，同时保持规范摘要哈希、磁盘原子写与 `aiflow observe` stdout 契约零变更（TASK-0199，PR #240 / #241）。

## 0.3.1 - 2026-11-27

### Changed

- 将源码包版本、运行期 `__version__`、`CLI_VERSION`、`uv.lock` 元数据、版本断言与发布文档从 `0.3.0` 提升至 `0.3.1`（TASK-0197，PR #232 / #233；经项目所有者授权，于 `e9cbfe1c` 同步完成 `v0.3.1` annotated tag `ea6d5c37` 与 GitHub Release 发布）。

### Added

- 新增非覆盖候选策略渲染命令 `aiflow init render-python-policy`（`--output-dir`、`--cov-target`、可重复 `--source`、可选 `--bundle-root`），并在 `verification.py` 导出公共 `validate_coverage_target`；命令仅改写 `verification-levels.yaml` 中的 `--cov` 与 `aiflow.coverage_check --source` 参数、保持其余三份策略原字节与 `85%`/`90%` 门槛不变，在临时目录完成 Schema 与 `V0`/`V1`/`V2` 验证计划解析后原子创建输出目录并返回确定性 JSON 摘要，可直接接入 `init preview`/`apply`/`migration-plan` 与外部 Python 仓库验证闭环（TASK-0196，PR #227 / #228）。

## 0.3.0 - 2026-11-26

### Changed

- 将源码包版本、运行期 `__version__`、`CLI_VERSION`、`uv.lock` 元数据、版本断言与发布文档从 `0.2.0` 提升至 `0.3.0`（TASK-0195，PR #222 / #223 仅完成仓库内准备；随后经 W1/W2 文档与跨平台测试收口 PR #225 / #226 于 `c98faf9d` 同步完成 `v0.3.0` annotated tag `073ea8dd` 与 GitHub Release 发布）。
- 扩展跨仓 Python 验证支持：将核心覆盖率检查内核抽离至可安装的 `src/aiflow/coverage_check.py`（保留 `tools/ci/check_coverage.py` 兼容薄包装、延迟导入 `coverage`、公共 `validate_source_domain` 路径校验与硬编码 `85%`/`90%` 门槛），并支持 `verification.py` 解析安全 `--cov=<target>` 与 `-m aiflow.coverage_check --source ...`（TASK-0192，PR #216 / #217）。
- 完成第四轮（Batch 3）纯测试夹具运行时优化（`tests/**` 9 个模块引入模块级只读 Git/策略种子与 SHA-256 守卫、`_sign` 签名缓存及只读材料树复用；用例节点 ID 保持 5,172 == 5,172 1-to-1 对等，Windows 全量 `--cov-branch` 由 `2107.18s` 降至 `1707.88s` 且核心分支覆盖率保持 90%，Ubuntu `ai-quality-gate` 由 `9m19s` 降至 `5m12s`，PR #214）。
- 完成第三轮（Batch 2）纯测试夹具运行时优化（`tests/**` 11 个模块引入模块级只读种子与 SHA-256 守卫，并收敛 `test_installed_mutations.py` 冗余并发安装回放；用例节点 ID 保持 5,172 == 5,172 1-to-1 对等，核心分支覆盖率保持 90%，PR #212）。
- 将 `tools/` 全部门禁与 Hook 脚本纳入严格 `mypy` 检查（`pyproject.toml` 与 `verification-levels.yaml`），并将 `setup.py`、`MANIFEST.in` 与 `tools/hooks/**` 补入 `HARD-REVIEW-GOVERNANCE-SURFACE` 与 `AGENTS.md` 升级清单（`policy_version` 保持 `"2.6.0"`，TASK-0190，PR #207 / #208）。
- 完成第二轮纯测试夹具运行时优化（`tests/**` 5 个模块引入模块级只读种子与 SHA-256 守卫，用例节点 ID 保持 4,946 == 4,946 1-to-1 对等，显著压降 Windows 与 Ubuntu CI 全量耗时，PR #204）。
- 退场未接入核心运行时的 `tools/analysis/*` 外围分析脚本（11 个模块）及 18 个专属测试文件，将覆盖率与 strict `mypy` 收敛至单核心域 `src/aiflow`（保持 85% 总分支覆盖率与 90% diff coverage 门禁不变），并将 9 篇关联运维说明及示例夹具归档至 `docs/archive/operations/`（TASK-0156，PR #166 / #167）。
- 将 `git_context` 分支任务扫描改为 `git cat-file --batch` 批量读取并复用单次工作树状态，统一 `status_service` 与 `gate` 的策略、范围及原生 V2 证据新鲜度判定；同时归档 15 篇过期运维记录并精简 17 处 Windows 测试夹具消除 3000s 超时（TASK-0155，PR #164 / #165）。
- 退役 `aiflow external-review` 与 `aiflow verify --pytest-temp-root`，合并八处相同的 UTC 时间戳辅助函数；同步退役说明、Policy 2.5.0 治理面升级清单与当前维护状态，保留历史记录（TASK-0076）。
- active Policy 升至 `2.4.0`：V1/V2 的 pytest 检查共享一次完整覆盖率 pytest 执行（TASK-0072）。
- 精简 `src/aiflow`：YAML 读取加缓存、场景 runner 移到 tests、删除死代码（TASK-0073）。
- 新任务 ID 分配跳过其他分支已用的任务编号（TASK-0074）。
- 删除未接入的 runner、诊断与证据移交工具以及 `tools/gauntlet.py`。
- 精简文档入口，过程记录不再堆入入口文件。
- PR 只用 merge commit 合并，不改写已推送历史（AGENTS.md 规则 9）。
- 记录项目所有者 2026-10-10 授予的常设授权（AGENTS.md「常设授权」）：限定条件下 Agent 可自主推送、开 PR、合并并代为记录批准。

- 为维护模式补充升级清单：`.github/workflows/**`、`.ai/policy/**`、`.ai/schemas/**`、`src/aiflow/**`、`.gitignore` 与 `.gitattributes`、任务账本本身，以及任何有外部副作用或不可逆的动作，仍须走 AI Flow。标记本身是二值的，无法区分「改一行文档」与「改 CI 任务解析」——本轮的 TASK-0035 正属于后者，而 TASK-0036 的实现审核抓到了全部测试都放过的忽略规则漏洞；清单由入口文件契约测试强制，AGENTS.md 的行数上限相应放宽到 27。同时修正 `docs/operations/github-branch-protection.md` 中「所有者已结束自举、后续 PR 走正式路径」的过时表述。

- 项目所有者明确决定进入仓库维护模式：重建 `.ai/bootstrap-mode.yaml`（`mode: bootstrap_auto` / `status: active`），代码、配置、CI 或行为变更不再强制创建 AI Flow task。维护模式**只**解除任务账本的强制性——CI 质量门禁的每一项检查与阈值（完整测试、85% 总覆盖率、90% diff coverage、whitespace、Ruff、format、mypy）、`main` 分支保护、以及高风险动作必须单独获批的要求均不放松；既有任务记录、证据与日志仍是追加式的。`src/aiflow/**` 不含任何 bootstrap 感知，CLI 保持完全可用，风险较高或需要留痕的变更仍应主动走 AI Flow。CI 在 base SHA 上读取标记，因此本次进入 PR 自身仍走正式路径；恢复强制模式只需删除标记文件。

### Added

- 交付 POSIX/Linux `init apply` 后端 `src/aiflow/initialization_posix.py`（`PosixFilesystem` 强制 `O_NOFOLLOW | O_CLOEXEC`、严格子名称与路径校验、`link`/`unlink`/`fsync` 原子非覆盖发布及发布后 `volume`/`file_id`/`links == 1` 核验），在 `initialization.py` 按平台分派并保持 `WindowsFilesystem` monkeypatch 接缝（TASK-0193，PR #218 / #219）。
- 新增只读非评分命令 `aiflow advise <TASK-ID> [--format {text,json}]` 与 `src/aiflow/advisory_service.py`，基于原生 `status`/`gate`/`review`/`task` 服务组合生成确定性状态解释报告（固定 `probability_status="unestimated"`、`execution_allowed=False`、`permission_effect="none"`、`ledger_effect="none"`，字节级零写入 `.ai/`；TASK-0194，PR #220 / #221）。
- 交付 V2 定向变异检测归因实现与 schema `2.0`（`mutation_protocol`、`mutation_reporter`、`mutation_materials`、`mutation_process` 及 5 项定向变异锚点与失败归因，经独立 3 方 V2 14/14 验证与所有者授权 7 份脱敏披露合入 `main`，替代并关闭原候选 PR #186 / TASK-0175；TASK-0191，PR #209 / #210）。
- 保全 TASK-0031 失败轮的详细验证证据为 `.ai/tasks/TASK-0031/evidence-failed-20260901T001936Z.json`。该轮 `unit_tests`、`regression_tests`、`coverage_xml` 三项失败，其明细被 01:03:10 通过轮重写 `evidence.json` 时覆盖，此后仅存于一个 GitHub Desktop 创建的 stash，而其依附分支已在分支整理中删除。事件账本记录了失败这一事实，重试理由亦写明本意是保留失败证据，但目录中并无保留明细的文件。落盘副本与原件 SHA-256 逐位相同，TASK-0031 的既有记录一字未改。依据 REC-04「保留失败证据以供审计」与「失败不得被后续成功覆盖」。

- 阶段一 MVP 设计的核心设计原则新增「重复问题优先 CLI 化」：对规则明确、重复出现且需要一致回答或处理的诊断、治理和操作问题，优先沉淀为调用核心程序的统一 CLI 能力，命令应提供稳定契约、自动化测试和可审计输出；探索性、一次性或仍依赖语义判断的问题不强制 CLI 化。其后两条原则编号顺延，文字未变。

- `aiflow verify <TASK-ID> --abandon --actor <ACTOR> --reason "<WHY>"` 为被中断的验证运行提供确定性收尾：把没有产出任何结果的运行如实记为失败并迁移到 `FAILED`，随后按既有 REC-04 路径重试。此前一轮被中途终止的验证会把任务永久卡在 `VERIFYING`——`verify` 只接受 `IMPLEMENTING` 或重启状态，`begin` 只接受 `READY_TO_IMPLEMENT` 或 `FAILED`，唯一可达出口是抬高路由的 `escalate`。作废只追加事件并迁移状态，不写入、不修改也不删除任何 evidence 或运行日志；它不与 `--check`、`--finalize`、`--ci` 组合，要求非空 `--reason`，并拒绝任何不处于 `VERIFYING` 的任务，因此已经记录结果的运行不会被覆盖。对应恢复条目见故障恢复手册 REC-11。

### Fixed

- 修复隔离验证运行器 `process_runner._environment()` 在 Windows 下缺失 `ssh-keygen` 目录与 `ProgramData` 转发导致 `test_private_replay_receipt.py` 166 项用例报错的问题，并补充跨平台 `nt`/`posix` 单元测试，恢复原生 Windows `aiflow verify` 全量通过（TASK-0189，PR #205 / #206）。
- 收敛仓库卫生：为 Python 构建、分发、HTML 覆盖率与带后缀的 coverage 数据补充根级锚定的忽略规则，且不遮蔽 `.ai/tasks/**` 下的审计证据；把 AGENTS.md 确立为唯一共享 Agent 权威、CLAUDE.md 收敛为链接到它的受测 Claude 适配入口；在故障恢复手册记录运行期证据的追加式保留、有界清理与历史绝对路径例外。新增`tests/integration/test_repository_hygiene.py` 覆盖忽略规则契约的正负向路径，并扩展入口文件契约测试。不改变任何运行期行为，不重写历史审计记录。

- 修复 CI 任务解析在 base 分支前移后无法唯一确定任务的缺陷。`tools/ci/resolve_task.py` 原先用两点 `git diff base head` 比较两棵树，一旦 base 合入了另一个任务的记录，该任务目录会作为 head 侧变更出现，解析随即以「must identify exactly one .ai/tasks/TASK-* directory」失败——即使 head 完全没变。改为以 merge-base 起算的三点 `git diff base...head`，只反映本 PR 引入的变更。显式 `AI_FLOW_TASK_ID` 的优先级、零个或多个任务目录的拒绝路径与原错误文案均不变。

- active Policy 升至 `2.2.0`，将 V1/V2 完整回归与 coverage XML 的时限分别调整为 900 秒和 1200 秒，并将 `ai-quality-gate` job 上限调整为 90 分钟以覆盖 68.5 分钟的 V2 最大固定串行预算及安装、Gate 和 runner 波动；检查集合、命令、parser、required 状态、85% 总覆盖率和 90% diff coverage 门槛均保持不变。
- 修复正式 `pull_request` CI 在 detached SHA checkout 下的 branch binding：仅在 governance detection 后为 formal path 创建/覆盖以 `github.head_ref` 命名、显式指向 event head SHA 的 runner-local 分支，并校验前后 SHA/branch 与 ref 格式；不 fetch、不 push，bootstrap path 不变。
- 修复 hosted runner 的临时根不一致：仅 formal `Verify`/`Gate` 将 Python `TMPDIR` 显式绑定到 `${{ runner.temp }}`，使 run、evidence、Gate 与 artifact 同根；CLI strict-descendant 与 output containment 约束不放宽，bootstrap 和其他步骤不变。

## 0.2.0 - 2026-08-30

### Added

- 采用 MIT License，并以 PEP 639 的 `MIT` SPDX expression 和显式 license file 发布包元数据。
- 完成阶段二 Chapters 8–13：结构化 design/implementation review、V2 两阶段 evidence、独立 verifier、acceptance/integration、五项定向变异、运行期 observation、受限 Hook/CLI/CI parity 和真实 REVIEW 自举闭环。
- 新增阶段二六项输入验收矩阵、可重放证据索引、最终验收报告，以及 same/empty actor、survived mutation、越界升级和 stale review 的 fail-closed E2E。
- 新增阶段三进入输入；明确内部记录口径、真实 V3 用例和统一 telemetry contract 仍未满足，因此不授权阶段三实现。

### Changed

- 总体状态完成为 13/13 chapters、77/77 tasks、408/408 steps、24/24 exit checks；Quickstart 和 Recovery 增加历史/current readiness 区分、阶段二重放与矩阵漂移恢复。
- 阶段二历史验收完成时继续使用 package version `0.1.0`；本次审查收口由项目所有者将当前源码包提升为 `0.2.0`，明确结束 bootstrap 自举，并授权合并后创建 `v0.2.0` tag 与 GitHub Release；不发布 package registry。
- 自举 CI 改用固定 `uv 0.12.5` 验证并消费 `uv.lock`，以一次带分支覆盖率的完整 pytest 同时执行 85% 总覆盖率、90% diff coverage、PR 范围 whitespace、Ruff、format 与 mypy 门禁；普通 V1/V2 CI 复用同一锁定环境。
- 移除 bootstrap 标记并恢复正式 AI Flow 自用治理；退出 PR 继续依据目标分支的 active 标记执行质量门，后续 PR 在不更换 required check 名称的前提下进入 task resolution、`verify` 与 Gate。

### Fixed

- `aiflow status` 现在区分事件重放得到的历史 lifecycle state 与当前 `merge_readiness`；当 `APPROVED_FOR_MERGE` 的 classification、evidence 或 REVIEW approval 已失效时，明确报告 `reverification_required`，不再把唯一缺失条件显示为 `external_merge`。
- 将 `ai-quality-gate` 的总时限从 15 分钟提高到 35 分钟，覆盖历史 V2 约 20.5 分钟的实际验证时长及安装、Gate 和 runner 波动；修正阶段二 design/plan 与 Chapter 12 的完成状态漂移。
- Quickstart 与当前阶段二证据索引的手工 coverage 重放现在把 `.coverage` 与 XML 写入独立临时 run directory，并执行 85% 总覆盖率与 90% diff-cover 门槛；历史实施目录明确标注旧简写命令不可直接重放。
- 真实 Linux PR CI 现在按 TASK-0025 原始 CRLF 工作树条件重放历史 snapshot；clean-checkout 在 uv 环境不含 pip 时使用锁定工具链中的 uv 离线安装，并把 Actions 的 detached checkout 投影为绑定同一 SHA 的本地测试分支；平台专属进程与文件锁 API 保留运行时分支，同时可通过 Linux mypy；Quickstart 的 uv 依赖检查不再假定环境内存在 pip。
- GitHub workflow 的 checkout、Python 与 uv setup actions 已升级到官方 Node 24 运行时版本，消除 hosted runner 的 Node 20 弃用兼容警告。

### Known limitations

- TASK-0028 的 H1 REVIEW/V2/CI/Gate 只对原 subject/attestation 有效；当前记录正确为 `reverification_required`，阶段完成状态不刷新其 approval/evidence。
- actor 仍是 task-local 审计标签，不是人员、模型或外部身份认证；负向 mutation E2E 隔离 consumer 语义，完整 binding 由 integration/self-hosting suite 覆盖。
- 未证明跨平台 live Hook、所有客户端、IDE/GUI/remote Git、自由 shell、通用命令拦截或 OS sandbox；未实现 V3、模型路由、信任度、费用优化、资源调度或编排器。
- 除历史 single-use action 批准和范围明确的精确 task-owned worktree/OS-temp cleanup 外，不删除仓库或业务数据；本次所有者授权覆盖收尾分支 push、PR、`main` 保护、bootstrap 退出、PR 合并、`v0.2.0` tag 与 GitHub Release，不授权 deploy、凭据导出、付费调用、package registry publish、远端分支删除或其他外部动作。

## 0.1.0 - 2026-08-21

### 交付能力

- 唯一任务记录、事件重放和受控状态迁移。
- 基于可执行 Policy 的 AUTO、ASK、REVIEW、BLOCK 决策单元分流与 V0/V1 验证。
- ASK 选项/决定、REVIEW 规格/代码/单次动作批准，以及有证据的 BLOCK 恢复。
- 文件范围、禁止动作、commit 版本绑定、失效规则、统一 verify 和只读 Gate。
- GitHub Actions/工具薄适配层、本地/CI 一致门禁契约和脱敏 evidence。
- 可重放的 AUTO、ASK、REVIEW、BLOCK 黄金场景与四个隔离真实试点。
- Quickstart、八类故障恢复手册、十二项验收矩阵和干净检出端到端测试。

### 明确非目标

- 未实现 V2/V3、验收/变异测试编排、独立 Verifier 或多模型交叉验证。
- 未实现真实模型路由、信任度自动更新、资源调度或独立编排器。
- 未自动执行 push、merge、deploy、delete、package publish 或其他外部动作。
- 未宣称已在外部 GitHub 仓库启用分支保护；阶段一交付的是 workflow 和配置清单。

### 已知限制

- 阶段一验证强度只有 V0/V1，高风险工作仍必须 BLOCK 或等待后续能力。
- ASK 选项的实质语义差异仍需人工审阅；CLI 只强制结构和决定留痕。
- 初始决策单元的详细分类事实目前需在首次 classify 前写入 task record。
- Windows 无符号链接权限时，三个逃逸防护测试会显式 skip；其他平台约束测试仍执行。
- 阶段一试点是本地受控分支/worktree，没有验证 push、合并、部署或 package registry 行为。

### 从 0.1.0.dev0 迁移

- CLI 命令和参数保持不变；`python -m aiflow --version` 现返回 `0.1.0`。
- `.ai` Schema 和 Policy 仍为 `1.0`/`1.0.0`，本次无 task artifact 数据迁移。
- 旧 task 记录可读，但代码、spec、Policy 或 subject commit 变化后必须按原规则重分类/冻结/验证/批准，不得复用 stale evidence。
- 安装方式为 `python -m pip install -e ".[dev]"`；本地版本固定不授权发布 package。
