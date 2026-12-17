# Task Specification — TASK-0223

## 目标

修复 Issue `#319`：消除 Windows CPython `3.12+` / `3.13+` 下跨 `lstat`/`fstat` 比对 `st_ctime_ns`（`lstat` 返回 CreationTime、`fstat` 返回 ChangeTime，而双侧 `st_birthtime_ns` 均为 CreationTime）导致的稳定文件身份校验误报，覆盖 `src/aiflow/initialization_git.py`、`src/aiflow/node_execution.py` 与 `src/aiflow/installed_mutations.py` 三处受影响模块，同时完整保留同源 TOCTOU 防护、POSIX `st_ctime_ns` 严格比对、Python 3.11 / 既有 `SimpleNamespace` mock 兼容性与 `_identity()` / `_metadata_identity()` 契约不变。

## 范围

- 允许修改的文件（严格限定于 `task.yaml` 的 6 个 `allowed_scope` 文件）：
  1. `src/aiflow/initialization_git.py`：在 `_file_facts()` 附近新增窄用途私有辅助函数（`_is_windows`、`_valid_birthtime_ns`、`_same_api_birthtime_matches`、`_cross_api_time_matches`、`_same_api_stat_matches`、`_cross_api_stat_matches`），将四快照身份校验拆分为同源严格比对（`before↔current`、`opened↔after` 保留全部 6 项含 `st_ctime_ns` 及 `st_birthtime_ns` 一致性）与跨源比对（`before↔opened` 比对 `st_dev`/`st_ino`/`st_size`/`st_mtime_ns`/`st_nlink` + `_cross_api_time_matches`），保持异常码 `INIT_GIT_CHANGED` 不变。
  2. `src/aiflow/node_execution.py`：保持 `_identity()` 输出字段与 `_metadata_identity()`（`1806–1825` 行）语义完全不变；新增窄用途私有辅助函数（`_is_windows`、`_valid_birthtime_ns`、`_same_api_birthtime_matches`、`_cross_api_time_matches`、`_same_identity_across_apis`）及 `_read_with_stat()`（返回 `(bytes, before_stat)` 供 `_read()` 与 `installed_mutations._mutate()` 复用）；更新 `_read_with_stat()` 使开句柄检查使用 `_same_identity_across_apis(before, opened)`，读后句柄检查同时核对同源 `opened↔after`（含 `ctime_ns` 与 `birthtime_ns`）及跨源 `before↔after`，读后路径检查核对同源 `before↔current`（含 `ctime_ns` 与 `birthtime_ns`）。
  3. `src/aiflow/installed_mutations.py`：更新 `_mutate()` 的 `MUT-V2-001` 路径，改为经 `node._read_with_stat(path)` 一次性获取源码字节与已验证读取基线 `read_info`（消除读源码与建写入基线之间的替换窗口），在打开读写句柄后使用 `node._same_identity_across_apis(read_info, opened)` 校验，并在写入前补充一次同源路径复核（`node._identity(current) == node._identity(read_info)` 且 `node._same_api_birthtime_matches(read_info, current)`），任一不符在零字节写入前抛出 `Identity changed`。
  4. `tests/unit/test_initialization_git.py`：补充 Windows（`_is_windows -> True`）与 POSIX（`_is_windows -> False`）双分支 `_file_facts` 身份校验测试，覆盖稳定文件跨源 `ctime_ns` 分叉且 `birthtime_ns` 一致放行、Python 3.11 / 无 `birthtime` 回退、同源 `fstat`/`lstat` `ctime_ns` 漂移拒绝、跨源 `birthtime_ns` 不匹配 / 单侧缺失 / 非法值（`0`/`-1`/`True`/`None`）拒绝，以及 POSIX 下跨源 `ctime_ns` 分叉拒绝。
  5. `tests/unit/test_node_v0_outputs.py`：保留既有 `_metadata_identity` 测试（`854–935` 行）不变，补充 `_read()` 与 `_same_identity_across_apis()` 在 Windows 与 POSIX 下的放行与各类同源/跨源漂移及异常 `birthtime_ns` 拒绝回归测试。
  6. `tests/unit/test_installed_mutation_transactions.py`：补充 `_mutate("MUT-V2-001", ...)` 在 Windows 跨源 `ctime_ns` 分叉且 `birthtime_ns` 一致时成功写入，以及在“读源码后、打开写入句柄前被替换”与“打开写入句柄后路径漂移”两类场景下均抛出 `ContractError("Identity changed")` 且对目标文件零字节修改的回归测试。

- 跨源时间校验契约（Fail-Closed）：
  - POSIX（`not _is_windows()`）：始终严格比较 `first.st_ctime_ns == second.st_ctime_ns`。
  - Windows（`_is_windows()`）：
    - 双侧均缺失 `st_birthtime_ns`（Python 3.11 与既有 mock）：回退严格比较 `first.st_ctime_ns == second.st_ctime_ns`。
    - 仅单侧缺失 `st_birthtime_ns`：返回 `False`（拒绝）。
    - 任一侧 `st_birthtime_ns` 非严格正整数（`type(v) is not int or v <= 0`，排斥 `bool`/`None`/负值/`0`）：返回 `False`（拒绝）。
    - 双侧均为有效正整数时比较 `b1 == b2`。

## 非目标

- 不修复 Issue `#320`（`setup.py` / `MANIFEST.in` 漏收 `README.md` 留待独立任务处理）。
- 不修改 `src/aiflow/initialization_windows.py`（保留既有 Windows 写后端 CPython 3.11 守卫 `INITIALIZATION_UNSUPPORTED` 不变）、`initialization.py`、`mutation_evidence.py`、`codex_permissions.py`、`AGENTS.md`、`.ai/policy/*`、`.ai/bootstrap-mode.yaml`、`pyproject.toml` 或 `uv.lock`。
- 不新增模块文件或第三方依赖，不创建或推送 Git tag 及 GitHub Release。

## 验收条件

1. 聚焦单元测试、Ruff 检查与格式、`mypy --strict` 全部通过（0 错误、0 `# type: ignore`）。
2. 在真实 Windows `CPython 3.11.9`、`3.12.14` 与 `3.13.15` 三个版本上完成端到端实测（主仓工作树零污染）：
   - `CPython 3.11.9`：`aiflow init inspect`、`init install --with-agents --with-ci`、`init upgrade --dry-run`、`initialization_git.observe_initialization_target()`、`node_execution._read()` 与 `installed_mutations._mutate("MUT-V2-001", ...)` 全部通过；
   - `CPython 3.12.14` 与 `3.13.15`（真实文件满足 `lstat().st_ctime_ns != fstat().st_ctime_ns`）：`aiflow init inspect`、`initialization_git.observe_initialization_target()`、`node_execution._read()` 与 `installed_mutations._mutate("MUT-V2-001", ...)` 全部通过，且 `aiflow init install` 按既有设计返回 `INITIALIZATION_UNSUPPORTED`（`Initialization requires Windows x64 and CPython 3.11`）而不再误报 `INIT_GIT_CHANGED`。
3. `uv run --locked python -m aiflow verify TASK-0223 --actor implementer`（V1 全量 10/10 必需检查，含全量测试、`>=85%` 总/分支覆盖率、`>=90%` diff 覆盖率、`mypy --strict`、Ruff）全部通过。
4. 独立跨家族设计审查与实现审查均为 `APPROVE`（0 open findings），本地 `aiflow gate TASK-0223` 与远端 Linux `ai-quality-gate` CI 全部通过。

## 禁止动作

- 禁止全局删除 `st_ctime_ns` 或修改 `_identity()` / `_metadata_identity()` 输出结构。
- 禁止修改 `allowed_scope` 之外的任何文件或历史任务账本。
- 禁止弱化 CI 门禁、跳过独立审查、创建/推送 tag 或 Release，或发起付费外部 API 调用。

## 错误行为

- 任何单侧缺失或非法的 `st_birthtime_ns`、任何同源 `st_ctime_ns` 变化、任何跨源不变量变化或写前路径漂移，均必须 fail-closed 拒绝且不得写入目标文件。
- 若真实 3.12/3.13 实测暴露 `allowed_scope` 之外的新 `lstat`/`fstat` 失败点，必须按 AI Flow 流程 `escalate` 扩大范围并重新冻结规格。

## 回滚

- 本任务仅限分支 `codex/fix-win-py312-stat-ctime` 内的 3 个源码文件与 3 个单元测试文件，无外部副作用。
- 合入前可直接丢弃分支或 `git revert`；合入 `main` 后可通过单个 `git revert -m 1 <merge_commit>` 完整恢复。
