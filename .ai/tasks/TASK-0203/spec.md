# Task Specification · TASK-0203

## 目标

在基线 `d403284fecb943b45304a7614c32fdb6961d3671`（分支 `codex/setup-egg-info-cleanup`）上，为 `setup.py` 中 `ResourceEggInfo.finalize_options` 自建的 `build/aiflow-egg-info-*` 临时目录增加进程退出时的安全清理机制，并在 `tests/integration/test_resource_bundle_distribution.py` 中补充回归测试，确保构建 wheel 或执行 PEP 517 元数据准备在子进程退出后不会残留 `build/aiflow-egg-info-*` 临时目录，同时保持所有符号链接/目录联接/硬链接防护与 `build/` 下已有兄弟目录完全不受影响。

## 范围

仅允许修改以下 2 个文件（以及 `.ai/tasks/TASK-0203/**` 治理账本，不含 `logs/`）：
- `setup.py`：
  - 导入标准库 `atexit`。
  - 新增 `_cleanup_owned_egg_base(path: Path) -> None`：
    - 若 `not os.path.lexists(path)` 则直接返回；
    - 校验 `path.name.startswith("aiflow-egg-info-")` 且 `path.parent == Path(__file__).parent.absolute() / "build"`；
    - 调用既有 `_guard_metadata_path(path, inspect_children=True)` 校验目标及其全部祖先与后代路径（一旦发现任何符号链接、Windows 重解析点/目录联接、非目录/非常规文件或硬链接文件即抛出 `ValueError` 并拒绝删除）；
    - 仅自底向上删除 `path` 本身（按逆序遍历顺序对常规文件执行 `os.unlink`、对目录执行 `os.rmdir`，忽略 `FileNotFoundError`），绝不删除或修改 `build/` 目录本身及其下任何兄弟目录。
  - 在 `ResourceEggInfo.finalize_options` 中紧接 `self._owned_egg_base = tempfile.mkdtemp(prefix="aiflow-egg-info-", dir=build_root)` 之后调用 `atexit.register(_cleanup_owned_egg_base, Path(self._owned_egg_base))`。
  - 所有符号链接、目录联接（reparse point）与硬链接校验逻辑（`_guard_metadata_path`、`_guard_source_tree`），以及 `ResourceDistInfo`、`ResourceWheel`、`ResourceBuild`、`ResourceSdist` 均严格保持不变。
- `tests/integration/test_resource_bundle_distribution.py`：
  - 新增回归测试，基于 `synthetic_source` 验证在存在预置兄弟目录（例如 `build/preserve-sibling/marker.txt`）时执行 wheel 构建与 PEP 517 `prepare_metadata_for_build_wheel` 并在子进程退出后，源树 `build/` 下不残留任何 `aiflow-egg-info-*` 目录，且预置兄弟目录及其文件内容保持完好不变。

## 非目标

- 不修改或削弱 `setup.py` 中的 `_guard_metadata_path`、`_guard_source_tree`、`ResourceDistInfo`、`ResourceWheel`、`ResourceBuild`、`ResourceSdist` 或 `build/rb-*` 缓存目录行为。
- 不清理非当前进程 `ResourceEggInfo.finalize_options` 自建的历史残留目录、`build/` 本身或 `build/` 下其他兄弟目录。
- 不修改 `src/aiflow/**`、`tools/**`、`.github/**`、`CHANGELOG.md`、`docs/**`、`.ai/policy/*` 或 `.ai/schemas/*`。
- 不新增外部依赖、配置项、环境变量开关或额外模块拆分。

## 验收条件

1. 目标测试集合全部通过：
   `.\.venv\Scripts\python.exe -m pytest tests/integration/test_resource_bundle_distribution.py tests/unit/test_resource_bundle.py tests/integration/test_external_python_verify.py -q`（包含新增的 `build/aiflow-egg-info-*` 退出清理与 `build/` 兄弟目录保留回归测试）。
2. 锁文件与静态检查全部通过：
   `uv lock --check`、`.\.venv\Scripts\python.exe -m ruff check .`、`.\.venv\Scripts\python.exe -m ruff format --check .`、`.\.venv\Scripts\python.exe -m mypy` 与 `git diff --check`。
3. 防护契约未退化：
   `_guard_metadata_path`、`_guard_source_tree` 及所有符号链接/目录联接/硬链接拒绝测试保持原样并通过。
4. 本地原生完整 V1 验证 `.\.venv\Scripts\python.exe -m aiflow verify TASK-0203 --actor setup-author` 10/10 项全通过（核心分支覆盖率 >= 85%，diff coverage >= 90%）。
5. 独立设计审核（`REV-0001`）与实现审核（`REV-0002`）结论均为 `APPROVE` 且无未关闭 critical/high 发现，`aiflow gate TASK-0203 --format json` 返回 `"passed": true`（exit 0）。

## 禁止动作

- 禁止修改 `setup.py` 和 `tests/integration/test_resource_bundle_distribution.py` 之外的业务/测试/文档/治理文件。
- 禁止削弱或绕过 `_guard_metadata_path`、`_guard_source_tree`、`ResourceDistInfo`、`ResourceWheel`、`ResourceBuild`、`ResourceSdist` 中的任何符号链接、目录联接或硬链接校验。
- 禁止使用 `shutil.rmtree` 或任何可能触及 `build/` 本身、`build/` 兄弟目录或跨符号链接目标的清理逻辑。
- 禁止执行 `deploy`、`delete`、`secret_export`、`paid_external_call` 或绕过独立审核/Gate 直接合并。
- 禁止提交 `.ai/tasks/TASK-0203/logs/` 或在 tracked 文件及提交记录中写入本机绝对路径、用户名或机器名。

## 错误行为

- 当待清理路径的父目录不是 `Path(__file__).parent.absolute() / "build"`、目录名不以 `aiflow-egg-info-` 开头、或 `_guard_metadata_path(path, inspect_children=True)` 检测到符号链接、重解析点/目录联接、非目录/非常规文件或硬链接（`st_nlink != 1`）时，`_cleanup_owned_egg_base` 必须抛出 `ValueError` 并拒绝删除任何内容。
- 当目标路径在清理前或清理过程中已不存在（`not os.path.lexists(path)` 或 `FileNotFoundError`）时，安全跳过且不删除 `build/` 或任何兄弟目录。
- 源树或元数据输出路径存在符号链接或目录联接时，现有 `setup.py` 构建与元数据准备命令仍须在写入或清理前失败退出并保持外部目标完好。

## 回滚

- 合入 `main` 前可在工作分支 `codex/setup-egg-info-cleanup` 回退或丢弃提交并删除分支；合入 `main` 后可通过标准反向 PR（`git revert`）完整回滚 `setup.py` 与 `tests/integration/test_resource_bundle_distribution.py` 两处改动，无不可逆外部状态或数据格式迁移。
