# Review Package · TASK-0203

## 审核目标

对 `TASK-0203`（分支 `codex/setup-egg-info-cleanup`，基线 `d403284fecb943b45304a7614c32fdb6961d3671`，实现提交 `c316c2530730a6bdacabca638eeedb4b4bb27dba`）进行独立实现审核（`REV-0002` / `--stage implementation`）：裁决在 `setup.py` 中为 `ResourceEggInfo.finalize_options` 自建的 `build/aiflow-egg-info-*` 临时目录增加进程退出安全清理机制、并在 `tests/integration/test_resource_bundle_distribution.py` 中补充回归测试的实现是否严格符合冻结规格与仓库 V1 质量门禁。

## 背景

`setup.py` 中的 `ResourceEggInfo.finalize_options` 通过 `tempfile.mkdtemp(prefix="aiflow-egg-info-", dir=build_root)` 创建隔离的临时 `egg-base` 目录以避免 `setuptools` 复用源码树中的 `src/aiflow.egg-info`，但在构建 wheel 或执行 PEP 517 元数据准备（`prepare_metadata_for_build_wheel`）子进程退出后不会自动清理该临时目录，导致多次构建后在 `build/` 下持续累积 `aiflow-egg-info-*` 残留目录。同时，清理逻辑必须严格保持现有符号链接/目录联接/硬链接防护与 `build/` 下其他兄弟目录不受任何影响。

## 代码地图

仅修改以下 2 个非账本文件（`git diff d403284fecb943b45304a7614c32fdb6961d3671..c316c2530730a6bdacabca638eeedb4b4bb27dba`）：
- `setup.py`（+29 行）：
  - 导入标准库 `atexit`（第 5 行）。
  - 新增 `_cleanup_owned_egg_base(path: Path) -> None`（第 52-76 行）：
    - 若 `not os.path.lexists(path)` 则幂等返回；
    - 校验 `path.name.startswith("aiflow-egg-info-")` 且 `path.parent == Path(__file__).parent.absolute() / "build"`，否则抛出 `ValueError`；
    - 调用 `_guard_metadata_path(path, inspect_children=True)` 校验目标及其全部祖先与后代路径（拒绝符号链接、Windows 重解析点/目录联接、非目录/非常规文件或 `st_nlink != 1` 的硬链接）；
    - 按 `sorted((path, *path.rglob("*")), key=lambda entry: entry.parts, reverse=True)` 自底向上逐项校验 `lstat()` 非链接/重解析点后分别执行 `os.rmdir` / `os.unlink`（忽略 `FileNotFoundError`），不删除 `build/` 本身或任何兄弟目录。
  - 在 `ResourceEggInfo.finalize_options` 中紧接 `self._owned_egg_base = tempfile.mkdtemp(prefix="aiflow-egg-info-", dir=build_root)` 之后注册 `atexit.register(_cleanup_owned_egg_base, Path(self._owned_egg_base))`（第 92 行）。
  - `_guard_metadata_path`、`_guard_source_tree`、`ResourceDistInfo`、`ResourceWheel`、`ResourceBuild` 与 `ResourceSdist` 均原样保留未改动。
- `tests/integration/test_resource_bundle_distribution.py`（+34 行）：
  - 新增 `@pytest.mark.parametrize("mode", ["wheel", "pep517_metadata"])` 回归测试 `test_egg_info_temp_directories_cleaned_on_exit_preserving_siblings`（第 1949-1980 行）：基于 `synthetic_source` 预先创建 `build/preserve-sibling/marker.txt`，分别运行 `_build(..., "wheel", ...)` 与 PEP 517 `setuptools.build_meta.prepare_metadata_for_build_wheel`，断言子进程退出后 `build/aiflow-egg-info-*` 数量为 0，且 `build/preserve-sibling/marker.txt` 及其内容保持完好。

## 语义变更

- **自建临时 `egg-base` 退出清理**：仅由当前进程 `ResourceEggInfo.finalize_options` 创建并注册的 `build/aiflow-egg-info-*` 目录会在 Python 进程退出时经由 `atexit` 安全自底向上删除。
- **防护与隔离保持不变**：路径归属校验与 `_guard_metadata_path(path, inspect_children=True)` 在清理前再次生效，发现符号链接、目录联接或硬链接时拒绝删除并抛出 `ValueError`；`build/` 目录本身及其他兄弟目录/缓存目录不被触碰。

## 风险

- **跨平台 CI 交叉验证待运行**：本机 V1 在 Windows 原生环境完成（9 项既定平台/外置 Node 用例跳过），远端 Ubuntu `ai-quality-gate` 将在推送 PR 后执行。

## 证据

- **已验证结果**：正式本地原生 V1 验证（`python -m aiflow verify TASK-0203 --actor setup-author`，记录于 `.ai/tasks/TASK-0203/evidence.json`，绑定 `subject_commit: c316c2530730a6bdacabca638eeedb4b4bb27dba`）10/10 项全部 `passed`（`contract`、`scope`、`ruff_check`、`ruff_format_check`、`smoke`、`unit_tests`、`regression_tests`、`mypy`、`coverage_xml`、`diff_coverage`）。
- **测试与覆盖率实测**：`5404 passed, 9 skipped in 1668.69s (0:27:48)`；核心分支覆盖率 `91%`（门槛 >= `85%`）；`diff_coverage` 通过（exit 0，`src/aiflow/` 无变更行）。
- **静态检查与专项回归**：`ruff check .`、`ruff format --check .`（876 文件）、`mypy`（65 个源文件零错误）、`uv lock --check`、`git diff --check`、目标分布与外部验证测试集（`142 passed in 130.76s`）及格式化后新增用例回归（`2 passed`）全部通过。
- **复现命令**：`python -m aiflow verify TASK-0203 --actor setup-author`。
- **仍未验证的场景**：GitHub Actions Ubuntu `ai-quality-gate` 远端 CI（将在推送 PR 后运行）。

## 审核问题

请独立审核者明确裁决以下问题：
1. `git diff d403284fecb943b45304a7614c32fdb6961d3671..c316c2530730a6bdacabca638eeedb4b4bb27dba` 是否严格限定在规格批准的 2 个文件（`setup.py` 与 `tests/integration/test_resource_bundle_distribution.py`），且完全未修改或削弱 `_guard_metadata_path`、`_guard_source_tree`、`ResourceDistInfo`、`ResourceWheel`、`ResourceBuild` 或 `ResourceSdist`？
2. `_cleanup_owned_egg_base` 是否严格校验 `aiflow-egg-info-*` 前缀、`Path(__file__).parent.absolute() / "build"` 父路径及 `_guard_metadata_path(path, inspect_children=True)`，仅自底向上移除自建目录而不触碰 `build/` 本身或兄弟目录？
3. `tests/integration/test_resource_bundle_distribution.py` 新增回归测试与 `evidence.json`（10/10 `passed`，`5404 passed, 9 skipped`，core `91%`）是否有效绑定当前 `subject_commit` `c316c2530730a6bdacabca638eeedb4b4bb27dba` 并满足冻结规格验收条件？

交付边界五项自检结论：
1. **目标与关键假设是否清楚**：是；目标是安全清理 `ResourceEggInfo.finalize_options` 自建的 `build/aiflow-egg-info-*` 临时目录，关键假设是仅清理当前进程通过 `atexit` 注册且通过前缀/父目录/`_guard_metadata_path` 校验的自建目录。
2. **是否已核实语言标准库与代码库既有复用机会**：是；直接复用标准库 `atexit`、`os.unlink`/`os.rmdir` 与既有 `_guard_metadata_path(path, inspect_children=True)`，测试复用 `synthetic_source`、`_build` 与 `_environment`。
3. **各修改模块是否存在更简单的直接实现**：无；单一 `_cleanup_owned_egg_base` 辅助函数配合 `atexit.register` 已是满足全部安全边界的最简实现。
4. **新增抽象、分支或配置项是否均有当前明确依据**：是；未引入任何配置项或额外模块，全部校验分支均直接对应规格要求的安全与边界保护。
5. **是否只触及了任务范围边界内的文件**：是；业务与测试变更严格限于 `setup.py` 与 `tests/integration/test_resource_bundle_distribution.py`，账本记录仅位于 `.ai/tasks/TASK-0203/**`（不含 `logs/`）。

## 推荐结论

`APPROVE` — 实现严格符合冻结规格与范围边界，所有防护契约保持未动，V1 全部 10/10 项检查通过（`5404 passed, 9 skipped`，core `91%`），无未解决 critical/high 风险。
