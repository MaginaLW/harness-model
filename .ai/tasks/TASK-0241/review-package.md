# TASK-0241 实施审核 · 2026-12-26

## 审核目标

确认基于最新 `main@03cf2a94` 建单的 `TASK-0241` 已在严格 6 文件 `allowed_scope` 内完整实现外仓 Python 接入的三项兼容性改造：移除渲染后外部 `hard-rules.yaml` 中的 `src/aiflow/**`、在便携 3-Job CI 模板支持 `vars.AIFLOW_PYTHON_VERSION`（默认 `3.11` 且强制 `>=3.11` 正式版）、在 `ai-flow-verify` 依赖安装中同时兼容 `[project.optional-dependencies].dev` 与 PEP 735 `[dependency-groups].dev`。

## 背景

既有本地 WIP `TASK-0240` 基于旧基线 `a1a4cb70`；`main` 现已合入 `03cf2a94` 并启用严格分支保护，同时 `scope.py` 对 `base_commit..subject_commit` 采用两点 diff。为不向旧基线任务分支合并 `main` 且不破坏历史本地 WIP，本任务基于 `main@03cf2a94` 独立建单并完整走通 `REVIEW / V1` 治理与独立审查。

## 代码地图

- `src/aiflow/initialization.py`：新增 `_render_hard_rules_policy()` 并在 `render_python_policy()` 中对 `hard-rules.yaml` 渲染去重移除 `src/aiflow/**`，不就地修改解析对象列表，保留 `_validate_python_policy()` 全量校验。
- `src/aiflow/initialization_manage.py` 与 `examples/adoption/external-python-ci.yml`：同步更新受管便携 CI 模板体与示例文件，在三个 Job 加入 `${{ vars.AIFLOW_PYTHON_VERSION || '3.11' }}` 与逐字节一致的 `python -I -c` 版本校验，并在 `ai-flow-verify` Step 3 加入标准库 `tomllib` 只读 `pyproject.toml` 探测与 `both`/`group`/`extra`/`none` 4 分支安装映射。
- `tests/unit/test_render_python_policy.py`：新增正常渲染顺序、`codex_permissions` 只读路径兼容、YAML 锚点防就地修改及全量负向异常单测。
- `tests/unit/test_initialization_manage.py`：新增示例与受管模板逐字节同步、三 Job 步骤顺序与脚本一致性、版本校验正负向用例、PEP 735 `pyproject.toml` 探测正负向用例，以及改造假 `python` 包装后实跑 `v_steps[3]["run"]` 的 4 模式安装与隔离验证。
- `tests/integration/test_external_python_verify.py`：补验跨仓 `init install` 后 `.ai/policy/hard-rules.yaml` 与 `aiflow codex render --dry-run` 均不含 `src/aiflow`。

## 语义变更

- 外仓 `render_python_policy()` 输出的 `hard-rules.yaml` 不再包含仅属 `harness-model` 本仓的 `src/aiflow/**`，其余 12 条通用治理面路径顺序不变；`routing.yaml`、`permissions.yaml` 与本仓 `.ai/policy/` 保持不变。
- `external-python-ci-v1` 在未设置 `vars.AIFLOW_PYTHON_VERSION` 时默认保持 `"3.11"`，设置后在三 Job 均要求 `>=3.11` 正式版且无空白/非法格式并与运行解释器版本前缀一致。
- `ai-flow-verify` Step 3 在升级 `pip` 后探测 `pyproject.toml` 并按 `both`/`group`/`extra`/`none` 选择安装命令，对符号链接、非普通文件、UTF-8 BOM、畸形 TOML、非表节、同节重复归一化 `dev` 键与非列表 `dev` 条目均 fail-closed 中止。

## 风险

- `ai-flow-verify` 的 `group`/`both` 模式依赖升级后的 `pip>=25.1` 支持 `--group` 参数；模板先执行 `python -m pip install --upgrade pip`，但离线或锁定旧版 `pip` 环境需用户自行保证 `pip` 版本。
- 未锁死单次 workflow run 期间维护者修改 `vars.AIFLOW_PYTHON_VERSION` 造成的跨 Job 漂移（与 `vars.AIFLOW_WHEEL_PATH` 既有信任前提一致）。
- 不扩大权限边界、不放宽任何覆盖率/静态检查门槛、不修改本仓策略或历史任务账本。

## 证据

- 已验证：定向回归 `test_render_python_policy.py`、`test_initialization_manage.py`、`test_external_python_verify.py`、`test_doc_hygiene.py`、`test_process_runner.py` 64 项全绿；`ruff check .`、`ruff format --check .`、`mypy`、`git diff --check` 全绿。
- 已验证：实现提交 `dbacfe3a` 首次本地 `V1` 暴露 1 项与本任务无关的 Windows `taskkill` 既有偶发竞态（`test_timeout_kills_child_process_tree`），失败证据已保留在 `c14dc5bd`；经 3 次最小环境分支覆盖率探针全通（`7.41s`–`7.50s`）后按 `REC-04` 对未改动实现重跑完整本地 `V1`，[正式证据](evidence.json) `10/10` 必需检查全部通过（Windows CPython 3.11.9：`1365 passed, 12 skipped`，耗时 23 分 34 秒；核心综合覆盖率 `93%`、行覆盖率 `94.55%`、分支覆盖率 `87.21%`、差异覆盖率 `100%`（`src/aiflow/initialization.py` 24/24 行））。
- 已验证：独立设计审查 [REV-0001](reviews/REV-0001-r0001.json) 为 `APPROVE`（0 未决发现）；`aiflow validate TASK-0241` 与 `aiflow scope TASK-0241` 均通过。
- 未验证：本机 Windows Python 3.11.9 环境附带 `pip 24.0`（不支持 `--group`），未在本地真实执行 `pip install -e . --group dev` 与 `pip install -e ".[dev]" --group dev` 联网安装（本地通过假 `python` 包装实跑渲染脚本覆盖了 `tomllib` 探测、4 分支路由与错误拒收，真实 `pip>=25.1` 与原生 Linux `ubuntu-latest` 运行将由远端 CI 与外仓实测覆盖）；此外本地跳过 12 项依赖外部 `codex` 二进制、Node 测试材料包及 POSIX 冒号文件名的平台/外部环境用例。

## 审核问题

- `_render_hard_rules_policy()` 在遭遇畸形 YAML、YAML 锚点别名、非字符串元素或重复/缺失 `src/aiflow/**` 时，是否全部 fail-closed 为 `INITIALIZATION_BUNDLE_OR_POLICY_INVALID` 且不写输出目录？
- 便携 CI 模板中三处 `AIFLOW_PYTHON_VERSION` 校验与 `ai-flow-verify` 的 `pyproject.toml` 探测脚本是否与 `examples/adoption/external-python-ci.yml` 逐字节同步、满足 `test_doc_hygiene` 且保留 `$RUNNER_TEMP` 子 shell 隔离？
- `subject_commit`（`dbacfe3a`）及其后的治理提交是否严格符合 `allowed_scope`、无敏感路径泄露，且完整 `V1` 证据与未验证边界披露诚实充分？

自检确认了任务目标假设、现有实现复用（复用 `UniqueKeyLoader`、`_validate_python_policy`、标准库 `tomllib` 与既有 3-Job 模板结构）、无多余抽象或新依赖，全部业务改动严格限定于 6 个范围文件。

## 推荐结论

APPROVE。完整 `V1` 验证（`10/10`）与覆盖率门禁全部通过，经独立实现审查确认无未决严重/高危发现后可记录 `code` 批准并进入 Gate 与 PR 交付。
