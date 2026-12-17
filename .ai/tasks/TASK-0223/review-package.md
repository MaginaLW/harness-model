# Review Package

## 审核目标

对 `TASK-0223`（Issue `#319`，分支 `codex/fix-win-py312-stat-ctime`，基准 `5f54648b2556cd66a881dffb467fa5dcf0ffc375`，实现提交 `b83fb1a2f25d1ba31984cb0cd46f06706c27eed6`）执行最终实现审查（`REV-0004`），确认严格满足重新冻结后的规范 `spec.md`（SHA-256 `87312765d28fe55fa20b13bac1a77689c3628d7cc9665bb775af885290f84710`，设计审查经 `REV-0001 -> REV-0002 APPROVE -> spec_changed -> REV-0003 APPROVE` 闭环），并可进入 `code` 批准与 `aiflow gate`。

## 背景

在 `v0.6.1` 验证及外部独立审计中发现：Windows `CPython 3.12+` / `3.13+` 上 `lstat().st_ctime_ns` 返回 NTFS CreationTime、`fstat().st_ctime_ns` 返回 NTFS ChangeTime（双侧 `st_birthtime_ns` 均为 CreationTime），导致 `initialization_git._file_facts`、`node_execution._read` 与 `installed_mutations._mutate("MUT-V2-001")` 对未改动稳定文件误报 `INIT_GIT_CHANGED` / `Material file changed while opening` / `Identity changed`。本任务在严格保持 fail-closed TOCTOU 防护、POSIX 严格语义与既有 `initialization_windows.py:121` CPython 3.11 写后端守卫的前提下修复上述三处跨 API 身份比对。

## 代码地图

改动严格限定在 `TASK-0223` 白名单内的 6 个文件（另含追加式任务账本 `.ai/tasks/TASK-0223/**`，不含忽略的 `logs/`）：
- `src/aiflow/initialization_git.py`：新增 `_is_windows`、`_valid_birthtime_ns`、`_same_api_birthtime_matches`、`_cross_api_time_matches`、`_same_api_stat_matches`、`_cross_api_stat_matches`，在 `_file_facts()` 拆分同源（`before↔current`、`opened↔after` 保留全 6 字段含 `st_ctime_ns` 与 `st_birthtime_ns`）与跨源（`before↔opened`）比对。
- `src/aiflow/node_execution.py`：保留 `_identity()` 输出结构与 `_metadata_identity()`（`1806–1825` 行）语义不变；新增 `_same_identity_across_apis()` 与 `_read_with_stat()`（返回 `(bytes, before_stat)`），更新 `_read()` 复用 `_read_with_stat()` 并对同源与跨源快照分别执行严格校验。
- `src/aiflow/installed_mutations.py`：更新 `_mutate("MUT-V2-001", path)` 经 `node._read_with_stat(path)` 绑定读取基线 `read_info`（消除读源码与打开写入句柄之间的替换窗口），打开读写句柄后执行 `node._same_identity_across_apis(read_info, opened)` 并在写入前补充同源路径复核（`node._identity(current) == node._identity(read_info)` 且 `node._same_api_birthtime_matches(read_info, current)`）。
- `tests/unit/test_initialization_git.py`、`tests/unit/test_node_v0_outputs.py`、`tests/unit/test_installed_mutation_transactions.py`：覆盖 Windows 与 POSIX 双分支、稳定文件跨源 `ctime_ns` 分叉放行、Python 3.11 / 无 `birthtime` 回退、同源 `ctime_ns`/`birthtime_ns` 漂移拒绝、单侧缺失与非法 `birthtime_ns`（`0`/`-1`/`True`/`None`）拒绝，以及 `MUT-V2-001` 读后写前替换与开句柄后路径漂移零字节写入断言。

## 语义变更

1. Windows `CPython 3.12+` / `3.13+` 上稳定文件的跨 `lstat`/`fstat` 身份校验不再因 `st_ctime_ns` 语义差异误报；同源 `fstat`/`lstat` 的 `st_ctime_ns` 漂移与跨源不变量/`st_birthtime_ns` 异常仍严格 fail-closed 拒绝。
2. POSIX 平台保持跨源与同源 `st_ctime_ns` 严格一致校验；Python 3.11 与无 `st_birthtime_ns` 的 mock 回退原严格比较；`_identity()`、`_metadata_identity()` 与 `initialization_windows.py:121` 写后端守卫保持完全不变。
3. `MUT-V2-001` 写入前同时绑定到源字节读取基线 `read_info`，封闭读后替换窗口。

## 风险

- **风险 1（跨平台 diff 覆盖率缺口）**：**缓解**：三份单测均通过 `_is_windows` 覆盖 Windows 与 POSIX 双分支，确保本地 Windows 与远端 Linux CI 均满足 `>=90%` diff 覆盖率。
- **风险 2（非法/单侧 `st_birthtime_ns` 放行）**：**缓解**：`_valid_birthtime_ns` 使用 `type(value) is int and value > 0` 排斥 `bool`/`None`/`0`/负值，单侧缺失直接返回 `False`，且均有单元测试锁定。

## 证据

### 已验证命令与结果（针对提交 `b83fb1a2f25d1ba31984cb0cd46f06706c27eed6`）

- **完整 AI Flow V1 校验**（`uv run --locked python -m aiflow verify TASK-0223 --actor implementer`，见 `.ai/tasks/TASK-0223/evidence.json`）：**10/10 必需检查全部 `passed`**（`evidence_sha256: b54835b5b03ac3425f6fac48db7399752244a85829ac9fae34183745c7417c36`）：
  - `contract` / `scope` / `ruff_check` / `ruff_format_check` / `smoke` / `mypy`（67 source files, 0 issues）：全部 `passed (0)`
  - `unit_tests` / `regression_tests` / `coverage_xml`：**`1,293 passed, 12 skipped`**；`src/aiflow` 综合覆盖率 **`93%`**（16,184 stmts / 5,034 branches）
  - `diff_coverage`：`passed (0)`（变更行满足 `>=90%` 门禁）
- **真实 Windows 三版本端到端实测**（离线 wheel + 隔离临时目录，主仓工作树零污染）：
  - `CPython 3.11.9`：`observe_initialization_target`、`aiflow init inspect`、`init install --with-agents --with-ci`、`init upgrade --dry-run`、`node._read`、`MUT-V2-001` 全部通过（`ctime_diverged=False`）。
  - `CPython 3.12.14`：`ctime_diverged=True` 实证下，`observe_initialization_target`、`aiflow init inspect`、`node._read`、`MUT-V2-001` 全部通过，`init install` 按既有设计返回 `INITIALIZATION_UNSUPPORTED` 且不再误报 `INIT_GIT_CHANGED`。
  - `CPython 3.13.15`：`ctime_diverged=True` 实证下，`observe_initialization_target`、`aiflow init inspect`、`node._read`、`MUT-V2-001` 全部通过，`init install` 按既有设计返回 `INITIALIZATION_UNSUPPORTED` 且不再误报 `INIT_GIT_CHANGED`。
- **独立设计复审**：`REV-0001`（`RF-001`）→ `REV-0002 APPROVE` → `spec_changed`（`resolution.md`）→ `REV-0003 APPROVE`（0 open findings）。

### 未验证场景

- 原生 Linux/POSIX 运行时执行与 Windows 冒号文件名用例（推送 PR 后由 `ubuntu-latest` `ai-quality-gate` 执行）。
- 3 个真实 Codex 权限运行测试（未设 `CODEX_TEST_BINARY`）、6 个 Node/npm 外部材料测试（未设 `AIFLOW_NODE_TEST_MATERIALS`）及 2 个其他平台条件跳过用例。
- Issue `#320`（`setup.py` / `MANIFEST.in` 漏收 `README.md`，属独立非目标任务）。

## 审核问题

1. 3 个受影响源码模块（`initialization_git.py`、`node_execution.py`、`installed_mutations.py`）是否严格落实重新冻结的 `spec.md` 与 `REV-0002`/`REV-0003` 设计契约？
2. `MUT-V2-001` 是否通过 `_read_with_stat` 彻底封闭读后写前替换窗口，且测试明确断言目标文件零字节修改？
3. V1 10/10 证据与 `evidence.json` 是否严格绑定当前提交 `b83fb1a2f25d1ba31984cb0cd46f06706c27eed6`，且零越界改动与零隐私路径泄露？

## 推荐结论

推荐 **APPROVE**。`b83fb1a2` 严格符合 `spec.md`（`REV-0003 APPROVE`），V1 全部 10/10 检查通过（`1,293 passed, 12 skipped`，`93%` 综合覆盖率，`diff_coverage` 通过）且经真实 Windows CPython `3.11.9`/`3.12.14`/`3.13.15` 端到端验证通过，满足记录 `code` 批准与 `aiflow gate` 放行条件。
