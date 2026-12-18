# Changelog

本项目使用语义化版本；各版本号固定本地可安装、可审计的源码基线（不代表已发布到外部 package registry）。

## Unreleased

- **便携外部 Python CI 防旁路与 3 作业信任边界加固（`TASK-0227`，`PR #329`）**：在 `src/aiflow/closeout_check.py` 完整保留默认 `verify_closeout(..., reject_other_paths=False)`、`_load_task` 与 `verify_retained` 既有契约不变，新增严格模式 `--reject-other-paths`、`--implementation-range`、`--verify-evidence` 与 `schema_directory_context` 全路径包裹，强制唯一 merge-base、`--no-renames --ignore-submodules=none -z`、字面量反斜杠拒绝、`AUTO` 单元作用域（无缓存豁免）、post-subject 纯治理范围及权威 CI 证据计划一致性校核，并通过 `_STRICT_ERRORS` 与 `_NormalizedArgumentParser` 将严格边界异常与冲突/缺失 CLI 参数组合归一化为 `ValueError` 与退出码 `1`（保留 `--help` 退出码 `0`）；在 `src/aiflow/initialization_manage.py` 与 `examples/adoption/external-python-ci.yml` 逐字节同步升级为 3 作业架构（`ai-flow-preflight` → `ai-flow-verify` → `ai-flow-gate`）并附 `# Trust prerequisites` 说明，隔离 `$RUNNER_TEMP/aiflow-venv` 与 `python -I`，对原始未 `strip()` 的 `AIFLOW_WHEEL_PATH` 严格校验，使用 NUL 分隔 `^TASK-[0-9]{4,}$` 解析唯一任务，并在 Job 3 强制上游 verdict 真值表与 `--verify-evidence` 后再执行 `aiflow gate`；配套补齐单测与渲染 Bash 集成测试。经独立跨家族设计评审 `REV-0001..REV-0006 APPROVE` 与实现复审 `REV-0007..REV-0011 APPROVE`（闭环 `RF-001..RF-049` / `S-01..S-09`，0 项未决）、V1 `10/10`（`1,319 passed`，`src/aiflow` 综合覆盖率 `93%`，diff 覆盖率 `95%`）、`aiflow gate` 与 Linux `ai-quality-gate` 合入（`4df1838e`）并完成 `MERGED` 收尾。
- **CLI 帮助体系加固与 `observe` 非 UTF-8 管道编码安全（`TASK-0226`，`PR #327`）**：在 `src/aiflow/cli.py` 加固 `_add_specs`（`partition(":h=")` 保留冒号帮助、清理退役 `^+` 标记、非法 token 立即抛 `ValueError`），补全全部子命令参数与互斥组英文帮助并严格对齐运行时约束（涵盖 `verify` 退出码 `0` / `--abandon` / `--finalize` / `--check` V2 要求、`start --recover` 中断创建标记与精确冲突清单、`begin --reason` 重试必填与 `init uninstall` `.ai/tasks`+`.ai/mutations` 历史范围），将 `init --help` 推荐命令前置并区分 `resolve` 与 `review resolve`；新增 `_is_utf8_encoding` 与 `_write_compact_json` 使 `observe` 在 UTF-8/`StringIO` 逐字节不变的同时对非 UTF-8 二进制管道直写 RFC 8259 纯 ASCII 字节，并在 `_write_line` 捕获 `LookupError`。经独立跨家族设计/实现复审 `REV-0001..REV-0006 APPROVE`（闭环 `RF-001..RF-013`，0 项未决）、V1 `10/10`（`1,312 passed`，`src/aiflow/cli.py` diff 覆盖率 `100%`，综合覆盖率 `93%`）、`aiflow gate` 与 Linux `ai-quality-gate` 合入（`58f2d3d8`）并完成 `MERGED` 收尾。

## 0.6.2 - 2026-12-17

- **版本基线升级（`TASK-0225`）**：源码包、`__version__`、`CLI_VERSION`、`uv.lock`、`README.md` 及展示回退标签由 `0.6.1` 升级至 `0.6.2`，收敛纳入 `TASK-0223`（`PR #321` / `#322`、Issues `#319` / `#317`，Windows CPython 3.12+ 跨 `lstat`/`fstat` 文件身份校验修复）与 `TASK-0224`（`PR #323` / `#324`、Issues `#320` / `#318`，`ResourceSdist` 与 `MANIFEST.in` `README.md` 打包修复），`POLICY_VERSION` 保持 `2.6.0`、`BUNDLE_VERSION` 保持 `1.0`，第三方依赖零变更；`v0.6.2` annotated tag 与 GitHub Release 留待合入 `main` 后由项目所有者执行。
- **源码包 `README.md` 白名单与长描述回归修复（`TASK-0224`，`PR #323` / `#320`）**：在 `setup.py` 的 `ResourceSdist.make_release_tree` 将 `"README.md"` 纳入 `root_files` 白名单并在 staging 前无条件执行 `module._source_file(_SOURCE_ROOT, "README.md")` 与规范化 `selected` 成员校验（闭环 `REV-0001 RF-001`，拒绝缺失文件及悬空符号链接），在 `MANIFEST.in` 补充 `include README.md`，并在 `tests/integration/test_resource_bundle_distribution.py` 补充构建零 `README.md cannot be found` 告警、`sdist` 顶层唯一 `README.md` 字节一致性、直接/重建 `wheel` `.dist-info/METADATA` UTF-8 Markdown 长描述一致性及缺失/悬空符号链接负向回归断言。经独立跨家族设计/实现复审 `REV-0001..REV-0003 APPROVE`（0 项未决）、V1 `10/10`（`1,293 passed`，`src/aiflow` 综合覆盖率 `93%`）、独立隔离 `python -m build --no-isolation` 实测、`aiflow gate` 与 Linux `ai-quality-gate` 合入并完成 `MERGED` 收尾。
- **Windows CPython 3.12+ 跨 `lstat`/`fstat` 文件身份校验修复（`TASK-0223`，`PR #321` / `#319`）**：修复 `src/aiflow/initialization_git.py`（`_file_facts`）、`src/aiflow/node_execution.py`（`_read_with_stat` / `_read` / `_same_identity_across_apis`）与 `src/aiflow/installed_mutations.py`（`MUT-V2-001` `_mutate`）在 Windows `CPython 3.12+`/`3.13+` 上因 `lstat().st_ctime_ns`（CreationTime）与 `fstat().st_ctime_ns`（ChangeTime）语义差异导致的稳定文件误报；保留 `_identity()` / `_metadata_identity()`、同源 `st_ctime_ns` 严格校验、POSIX 严格语义、Python 3.11 / 既有 mock 回退与 `initialization_windows.py:121` 写后端守卫不变，并经 `_read_with_stat` 封闭 `MUT-V2-001` 读后写前替换窗口。经独立跨家族设计/实现复审 `REV-0001..REV-0004 APPROVE`（0 项未决）、V1 `10/10`（`1,293 passed`，`src/aiflow` 综合覆盖率 `93%`）、真实 Windows `CPython 3.11.9` / `3.12.14` / `3.13.15` 端到端实测、`aiflow gate` 与 Linux `ai-quality-gate` 合入并完成 `MERGED` 收尾。

## 0.6.1 - 2026-12-17

- **版本基线升级（`TASK-0222`）**：源码包、`__version__`、`CLI_VERSION`、`uv.lock`、`README.md` 及展示回退标签由 `0.6.0` 升级至 `0.6.1`，收敛纳入 `TASK-0220`（Codex 切档首次快照保留与跨层诊断）与 `TASK-0221`（未启动验证漂移检测原语与 `REC-12`），`POLICY_VERSION` 保持 `2.6.0`、`BUNDLE_VERSION` 保持 `1.0`，第三方依赖零变更；`v0.6.1` annotated tag 与 GitHub Release 留待合入 `main` 后由项目所有者执行。
- **未启动验证漂移检测原语（`TASK-0221`，`PR #313` / `#293`）**：在 `aiflow status`（`src/aiflow/status_service.py`）向后兼容新增 `verification_run_state`（7 值闭集）与 `verification_drift_reason`（`VERIFICATION_NOT_STARTED_*`），覆盖全部 5 个活动非 `VERIFYING` 状态并保持 `StatusSummary` 17/18 参构造与 19 键 JSON 契约；在 `aiflow advise`（`src/aiflow/advisory_service.py`）透出漂移状态并按 Fail-Closed 守卫阻断冲突的 finalize/merge/sync 指引（含 `subject_sync_ineligible`、删除后未暂存恢复路径复核、`net_revert_to_subject`、Node 3.2.0 V2 恢复路径及 `FAILED` 强制升级标记独立保留 `failed_escalation_required`）；在 `EvidenceReason` / `.ai/schemas/observation.schema.json` 追加 `"not_started"` 并将 `observation_service.py` 收紧至 `read_task_record_strict`（挂起 `task.yaml.next` 零写拒绝）；配套在 `docs/operations/recovery.md` 新增 `REC-12`。经独立设计审查 `REV-0006 APPROVE`、独立实现复审 `REV-0017 APPROVE`（0 项未决）、V1 `10/10`（`1,290 passed`，`src/aiflow` 综合覆盖率 `92%`，diff 覆盖率 `99%`）、`aiflow gate` 与 `ai-quality-gate` 合入并完成 `MERGED` 收尾。
- **Codex 自定义权限（TASK-0220）**。同一激活周期内多次切档共用首次快照，回滚核对收据、备份和当前内容，写入失败时尝试补偿。修正权限配置类型和扫描深度校验，增加 `check --user-config` 跨层诊断。本仓库忽略本地回执和备份，新增可选的 App Server 与 Windows MXC 测试。默认档和受治理路径的写权限保持不变。

## 0.6.0 - 2026-12-12

- **版本基线升级（`TASK-0219`）**：源码包、`__version__`、`CLI_VERSION`、`uv.lock`、`README.md` 及展示回退标签由 `0.5.2` 升级至 `0.6.0`，汇总纳入 `TASK-0218` 与文档同步（`PR #306` / `PR #307`），`POLICY_VERSION` 保持 `2.6.0`、`BUNDLE_VERSION` 保持 `1.0`，第三方依赖零变更；`v0.6.0` annotated tag 与 GitHub Release 留待合入 `main` 后由项目所有者执行。
- **仓库级 Codex 权限受控激活与原子回滚（`TASK-0218`，`PR #304`，收尾 `PR #305`）**：在 `src/aiflow/codex_permissions.py` 与 `src/aiflow/cli.py` 新增 `aiflow codex activate` 与 `aiflow codex rollback` 子命令（默认 `--dry-run`，需显式 `--apply` 落盘，保留 `render` 的 `prepared_only_not_activated` 离线契约）；写入边界严格限定于 `<repo_root>/.codex/` 白名单路径（拒绝宿主机 `~/.codex`、`$CODEX_HOME`、`.ai`、`.git`、符号链接、Windows verbatim 逃逸与仓库外路径，`CODEX_ACTIVATION_TARGET_FORBIDDEN`）；采用 TOML 双分块受管合并（`ROOT` 置于首个表头前、`PERMISSIONS` 置于文末）+ 合并前/后 `tomllib.loads` 与 `check_codex_config_conflicts` 双校验（`CODEX_MANAGED_BLOCK_CORRUPTED` / `CODEX_CONFIG_CONFLICT`），并实现不可变前置备份、同目录 staging/`fsync`/`os.replace` 原子发布、异常自动回滚（`CODEX_ACTIVATION_FAILED`）及回滚前漂移/备份哈希校验（`CODEX_ROLLBACK_DRIFT_DETECTED` / `CODEX_ROLLBACK_BACKUP_CORRUPTED`）；经独立设计复审 `REV-0001 APPROVE` 与独立实现审查 `REV-0002 APPROVE`（`0` open findings）、V1 `10/10`（`1,253 passed`，`src/aiflow` 综合覆盖率 `92%`，diff 覆盖率 `96%`）、真实 `codex` CLI 集成测试 `38/38 passed`、`aiflow gate` 与 `ai-quality-gate` 合入（`e5335c06`）并完成 `MERGED` 收尾（`c7312180`）。

## 0.5.2 - 2026-12-11

- **版本基线升级（`TASK-0217`）**：源码包、`__version__`、`CLI_VERSION`、`uv.lock`、`README.md` 及展示回退标签由 `0.5.1` 升级至 `0.5.2`（`POLICY_VERSION` 保持 `2.6.0`、`BUNDLE_VERSION` 保持 `1.0`，第三方依赖零变更）；`v0.5.2` annotated tag 与 GitHub Release 留待合入 `main` 后由项目所有者执行。
- **Fail-Closed 内核微加固（`TASK-0216`，`PR #299`，收尾 `PR #300`）**：将 `src/aiflow/gate.py` 中 `GateFacts` 的 16 个正向证明布尔字段默认值由 `True` 收紧为 `False`（R-1）；明确文档化并回归验证 `tools/hooks/pre_command.py` 在 `PERMISSION-DEFAULT-DENY` 路径上零账本写入、不依赖任务解析且始终返回退出码 `2` 的 Fail-Closed 契约（R-2）；将 `src/aiflow/status_service.py` 中 `_merge_readiness` 默认参数收紧为 `False`、`summarize_task` 三处就绪判定由 `is not False` 收紧为 `is True`、`_evidence_status` V2 事实判定由 `is False` 收紧为 `is not True`（R-3）；经独立设计审查 `REV-0001 APPROVE` 与独立实现审查 `REV-0002 APPROVE`（`0` open findings）、V1 `10/10`（`1,248 passed`，`src/aiflow` 综合覆盖率 `92%`，diff 覆盖率 `100%`）、`aiflow gate` 与 `ai-quality-gate` 合入（`6307e3ed`）并完成 `MERGED` 收尾（`179e9fd6`）。
- **离线 Codex 权限配置与冲突检查（`TASK-0215`，`PR #296`，收尾 `PR #297`）**：新增 `src/aiflow/codex_permissions.py` 与 `aiflow codex render|check` 子命令，将 AI Flow Policy 确定性投影为 3 档 Codex 自定义权限 profile 与 Starlark `execpolicy` 规则（6 类受控动作仅映射为 `prompt`/`forbidden`，7 条敏感路径拒绝规则），并提供离线 TOML 冲突检查（覆盖 `[agents]`、`[[agents]]`、`[[agents.entries]]`）与防符号链接/受保护目录污染/Windows 路径重定向的原子预览导出（`activation_status: "prepared_only_not_activated"`，绝不自动激活或改写宿主机 Codex 目录）；经独立实现复审 `REV-0019 APPROVE`（关闭 `RF-048..RF-053`，`0` open findings）、V1 `10/10`（`1,245 passed`，`src/aiflow` 综合覆盖率 `92%`，满足 `>=85%` 总/分支覆盖率与 `>=90%` 变更覆盖率）、`aiflow gate` 与 `ai-quality-gate` 合入（`676b7459`）并完成 `MERGED` 收尾（`df72ec5a`）。
- **Wave 2A Layer 4 首屏 CLI 体验与包元数据修缮（`TASK-0214`，PR #294 及本收尾 PR）**：按生命周期重排 `aiflow --help` 命令表并增加四分组 `epilog`，补齐 `aiflow init --help` 全部 8 项单行帮助说明；修复终态 `MERGED` 任务在 `aiflow advise` 误报 `Gate: REJECT` / `stop_out_of_scope` 的缺陷（保留 `gate_err` 与非空 `missing_conditions` 可见性及完整 `--format json` 契约），在 `aiflow status` 标注 `(historical — task MERGED)` 与最新非空 `Merge commit`，在 `aiflow list` 按显示宽度右对齐变长任务 ID 并正确处理 CJK 双宽与 Unicode 组合字符；在 `pyproject.toml` 关联 `readme = "README.md"` 及 `keywords`/`classifiers`/`[project.urls]`（保持 `0.5.1`、`MIT`、`uv.lock` 与 `addopts = "-ra"` 不变）。经独立跨家族设计复审 `REV-0008 APPROVE` 与实现复审 `REV-0011 APPROVE`（完整留痕并闭环 `REV-0001..REV-0010` 全部发现）、V1 10/10 必需检查（1,218 passed、`src.aiflow` 核心分支覆盖率 85.19%、变更覆盖率 98%）、`aiflow gate` 与 `ai-quality-gate` 合入并完成 `MERGED` 收尾。
- **Wave 2A 安全面展示控制面与 60 秒离线演示（PR #292，task-free）**：升级 `README.md` v2（证据条、Mermaid 治理架构图、真实拦截案例 `TASK-0212` / `TASK-0209` / `PILOT-BLOCK`、跨仓安装与 v1.0 范围边界表）与 `docs/operations/quickstart.md`（保留 2 处 `verify-command` 锚点）；新增 `examples/showcase/evaluate_readiness.py`（`F1..F7` 实时客观评分卡）、`examples/showcase/run_demo.py`（三幕零宿主机写入离线演示）与 `examples/showcase/build_dashboard.py`（零 CDN 单文件四标签页 HTML 审阅控制面与 25 行里程碑摘要），并配套 `tests/integration/test_showcase_demo.py` 与 `tests/integration/test_showcase_dashboard.py`。
- **移除 `S / Q / U / H` 与 `A01` 残留并修复 Quickstart 断引（`TASK-0213`，PR #288 / PR #289；PR #290）**：受治理任务 `TASK-0213`（PR #288 / PR #289）经独立设计/实现审核（`REV-0001` / `REV-0002` `APPROVE`）、V1 10/10 验证与 `ai-quality-gate` 合入并完成 `MERGED` 收尾，移除 `.ai/templates/ask.md` 残留的 `A01` 提问编号要求；随后安全面 PR #290（task-free）将 `docs/operations/quickstart.md` 中 3 处已删运维文档断引更新为 `python -m aiflow init --help`，清理 `tests/integration/test_doc_hygiene.py` 中 2 条已删 `2026-08-01` 豁免项，并新增活动文档/模板的退役术语与已删文档引用防回归测试。
- **面向代理文本审计、实证盲测消融与治理面精简（`TASK-0212`，PR #284 / PR #285）**：完成 `AGENTS.md`（`12,845 B -> 4,284 B` LF，保留实质常设授权、所有者专属与不绕过边界）及 `.ai/templates/{ask.md,review-package.md}` 精简，经独立跨家族设计/实现审核（`REV-0001` `APPROVE`、`REV-0002` `REQUEST_CHANGES` 留痕并闭环、`REV-0003` `APPROVE`）、V1 10/10 验证与 `ai-quality-gate` 合入并完成 `MERGED` 收尾。
- **安全文档/技能修剪与可执行卫生门禁（PR #286，task-free）**：依据 18 轮盲测消融实证裁决（`cond-C` 胜出，71/72 份非代码文件在基线从未被打开），删除 `.agents/skills/ai-flow/SKILL.md` 及 18 份未锁定散文文档/示例（保留全部 30 份测试锁定历史/试点/模板文件及 `examples/adoption/external-python-ci.yml`、`examples/scenarios/README.md`），精简 `README.md` 与 `.codex/config.toml`；新增 `tests/integration/test_doc_hygiene.py`（隐私/本地路径、无新增日期文档、`.codex/config.toml`、AST `shell=True`/安全 `yaml.load`、`AGENTS.md <= 4500 B` 字节预算与防未验证技能回流）及 `test_cli_error_output.py` / `test_tool_wrappers.py` 失败模式测试。

## 0.5.1 - 2026-12-05

- **版本与发布（`TASK-0211`，PR #280 / PR #281）**：源码包、`__version__`、`CLI_VERSION` 与 `uv.lock` 升至 `0.5.1`（`POLICY_VERSION` 保持 `2.6.0`、`BUNDLE_VERSION` 保持 `1.0`，第三方依赖零变更），完成 `v0.5.0 -> v0.5.1` 隔离 wheel 升级演练与版本契约同步；经项目所有者授权于 `087ebb53` 创建并推送 `v0.5.1` annotated tag（`dd2d5dc1`）及 [v0.5.1 Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.5.1)，附带 `aiflow-0.5.1-py3-none-any.whl`、`aiflow-0.5.1.tar.gz` 与 `SHA256SUMS.txt`。
- **锚点任务完整性、文档链接与归档注记修复（`TASK-0210`，PR #276 / PR #277；P1-A PR #278）**：从不可变归档标签 `archive/pre-slim-80-b2eebdbf` 原样恢复 `TASK-0001`（`events.jsonl`、`spec.md`）、`TASK-0025`（`REV-0046` 审核上下文）、`TASK-0028`（`events.jsonl`、`spec.md` 与两份审核上下文）及 [阶段二验收报告](docs/implementation/phase-02-acceptance-report.md)，修复主仓 `aiflow list` / `aiflow validate` 失败及 6 处相对 Markdown 死链，并在 4 份阶段二历史文档补充 `archive/pre-slim-80-b2eebdbf` 归档来源注记（终态基线 `91,325` 行 / `452` 文件，维持 `<= 91,587` 精简红线）；同步在 `tools/ci/resolve_task.py` 对称补充 fail-closed 历史锚点纯增恢复路由（限 `MERGED`/`APPROVED_FOR_MERGE` 且 `task.yaml` 未改动，须活动候选 `allowed_scope` 显式覆盖且禁止 `**`），并在 `tests/integration/test_list_command.py`、`tests/integration/test_github_workflow.py` 与 `tests/integration/test_agent_entry_files.py` 补齐实仓与链接防回归检查。
- **仓库精简与 V2 治理合入（`TASK-0209`，PR #273 / PR #274）**：保持全部功能、`MUT-V2-001`–`MUT-V2-005` 守卫与 85%/90% 覆盖率门禁不变，全仓由 460,446 行 / 2,994 文件精简至 89,619 行 / 423 文件（-80.54%），完整历史由不可变标签 `archive/pre-slim-80-b2eebdbf` 保全；同步修复 `tests/unit/test_mutation_runner.py` 跨平台替换收据测试（使用 `.replace(...original)` 保留原 inode 占用以防 Linux inode 复用）。
- **CI 路由历史任务删除支持（`tools/ci/resolve_task.py`）**：`classify_pr` 改用 `--no-renames --name-status -z` 区分纯删除（`all(status == "D")`）的历史 `.ai/tasks/TASK-*` 路径，仅在存在唯一活动实施任务且其 `allowed_scope` 明确覆盖所有被删路径（禁止 `**`）时放行；混合修改、未授权删除与早于 `task_base` 删除保持 fail-closed 拒绝，并补齐 `tests/integration/test_github_workflow.py` 回归测试。

## 0.5.0 - 2026-11-29

- **版本与发布**：源码包、`__version__`、`CLI_VERSION` 与 `uv.lock` 升至 `0.5.0` 并发布 [v0.5.0 Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.5.0)（`TASK-0208`）。
- **安全非破坏性升级**：新增 `aiflow init upgrade`（`upgrade_initialization`），严格拒绝非托管 `.ai/` 与半完成/损坏安装，执行只读安全预检（链接/多硬链接/大小写冲突/超限目录）与非跟随链接原子替换；默认拦截本地修改的托管对象并支持 `--dry-run` / `--force`，完整保留 `.ai/repository-id`、`.ai/tasks/**`、`.ai/mutations/**` 及未知文件（`TASK-0207`）。

## 0.4.0 - 2026-11-29

- **版本与发布**：升至 `0.4.0` 并发布 [v0.4.0 Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.4.0)（`TASK-0206`）。
- **一键接入与分档卸载**：新增 `aiflow init install` 与 `aiflow init uninstall`（`src/aiflow/initialization_manage.py`，`TASK-0205`），支持外部 Python 仓库 `pyproject.toml` 布局自动探测、仓外渲染便携 Policy、可选 `--with-agents` / `--with-ci` 托管区块与工作流，以及 `--dry-run` / `--keep-history` / `--purge-history` / `--force` 分档安全卸载，同时补齐初始化脱敏前置诊断。

## 0.3.3 - 2026-11-28

- **版本与便携收尾校验**：升至 `0.3.3`（`TASK-0204`）；将收尾与保留账本校验抽离至可安装模块 `src/aiflow/closeout_check.py`（`TASK-0202`），并在 `examples/adoption/external-python-ci.yml` 接入 `MERGED` 收尾 PR 校验分支。
- **构建清理与输出编码修复**：为 `setup.py` 临时目录注册 `atexit` 安全清理 `_cleanup_owned_egg_base`（`TASK-0203`）；为 `cli.py` 默认文本流新增 `backslashreplace` 回退以兼容非 UTF-8 管道（`TASK-0201`）。

## 0.3.2 - 2026-11-28

- **版本与只读任务列表**：升至 `0.3.2`（`TASK-0200`）；新增严格只读 `aiflow list`（`src/aiflow/status_service.py`，`TASK-0198`），默认排除 `MERGED`、对 `.ai/` 零写入。
- **外仓闭环验证与 JSON ASCII 转义**：补齐内置 wheel 外仓端到端闭环验证与 `external-python-ci.yml`；CLI stdout JSON 展示输出统一 `ensure_ascii=True`（`TASK-0199`）。

## 0.3.1 - 2026-11-27

- **版本与便携策略渲染**：升至 `0.3.1`（`TASK-0197`）；新增非覆盖 `aiflow init render-python-policy`（`TASK-0196`），支持改写 `--cov=<target>` 与 `aiflow.coverage_check --source ...` 并保持 85%/90% 门槛与其余策略不变。

## 0.3.0 - 2026-11-26

- **跨仓验证与平台后端**：升至 `0.3.0`（`TASK-0195`）；抽离 `src/aiflow/coverage_check.py`（`TASK-0192`），交付 POSIX/Linux 原子非覆盖 `init apply` 后端 `src/aiflow/initialization_posix.py`（`TASK-0193`），新增只读非评分 `aiflow advise`（`TASK-0194`），并交付 V2 定向变异检测归因与 schema `2.0`（`TASK-0191`）。
- **治理与性能收敛**：将 `tools/` 纳入严格 `mypy` 与治理面升级清单（`TASK-0190`）；退场 `tools/analysis/*` 并收敛至单核心域 `src/aiflow`（`TASK-0156`）；修复 `resolve_task.py` 三点 diff 与 `process_runner` Windows 环境转发；启用仓库维护模式（`.ai/bootstrap-mode.yaml`）、常设授权（`AGENTS.md`）、`aiflow verify --abandon`（`REC-11`）、active Policy `2.6.0`（3000s 预算）以及 merge-commit-only 合并策略。

## 0.2.0 - 2026-08-30

- **阶段二交付**：完成 Chapters 8–13（结构化 design/implementation review、V2 两阶段 evidence、独立 Verifier、acceptance/integration、五项定向变异、运行期 observation、Hook/CLI/CI parity、真实 REVIEW 自举闭环与阶段二验收矩阵/证据索引）；采用 MIT License 并固定 `uv 0.12.5` + `uv.lock`；`aiflow status` 区分历史状态与当前 `merge_readiness`。
- **已知限制**：`TASK-0028` H1 仅绑定原 subject/attestation（当前为 `reverification_required`）；actor 为 task-local 审计标签；未提供 V3、自动模型路由或 OS 沙箱。

## 0.1.0 - 2026-08-21

- **阶段一 MVP**：交付唯一任务记录、事件重放状态机、表驱动 `AUTO` / `ASK` / `REVIEW` / `BLOCK` 分流、`V0` / `V1` 验证、范围/版本绑定与失效、GitHub Actions/薄 Hook 适配、四类黄金样例与试点、Quickstart 及 `REC-01`–`REC-08` 恢复手册。
