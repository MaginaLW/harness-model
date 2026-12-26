# Task Specification

## 目标

修复外仓 Python 接入的三项实测兼容性阻塞：在渲染外部 Python Policy 时从 `hard-rules.yaml` 移除仅属 `harness-model` 本仓的 `src/aiflow/**`；在托管便携 CI 模板中支持仓库变量 `vars.AIFLOW_PYTHON_VERSION`（默认 `3.11`，严格校验 `>=3.11` 正式版）；在 `ai-flow-verify` 依赖安装中通过标准库 `tomllib` 与升级后的 `pip` 同时兼容 `[project.optional-dependencies].dev` 与 PEP 735 `[dependency-groups].dev`。

## 范围

本任务基于最新 `main`（`03cf2a94`）独立建单并继承已闭环的设计契约，接替基于旧基线 `a1a4cb70` 的未合并本地 WIP `TASK-0240`，以满足 `main` 严格分支保护与 `scope.py` 两点 diff 范围完整性要求（不将 `main` 合并进旧基线任务分支，亦不修改或删除历史本地 WIP）。

允许修改仅限任务 `allowed_scope` 声明的 6 个文件：

- `src/aiflow/initialization.py`
- `src/aiflow/initialization_manage.py`
- `examples/adoption/external-python-ci.yml`
- `tests/unit/test_render_python_policy.py`
- `tests/unit/test_initialization_manage.py`
- `tests/integration/test_external_python_verify.py`

具体行为边界：

1. **外仓 `hard-rules.yaml` 渲染（`src/aiflow/initialization.py`）**：
   - 在 `render_python_policy()` 中新增 `_render_hard_rules_policy(raw_bytes: bytes) -> bytes`，以 `yaml.load(..., Loader=_pol.UniqueKeyLoader)` 解析种子 `hard-rules.yaml`，并将解析/解码期 `(UnicodeError, yaml.YAMLError, RecursionError)` 统一包装为 `INITIALIZATION_BUNDLE_OR_POLICY_INVALID`。
   - 校验根文档为 `dict` 且 `rules` 为 `list`；定位唯一规则 `id == "HARD-REVIEW-GOVERNANCE-SURFACE"` 及其唯一 `field == "impact_scope"`、`operator == "overlaps_paths"` 条件，校验其 `value` 为非空 `list` 且其中**所有元素均为非空 `str`**（避免非字符串元素穿透到后续 Schema 校验改变错误码）。
   - 校验 `"src/aiflow/**"` 在 `value` 中**恰好出现 1 次**（拒绝缺失或重复出现）；禁止就地 `list.remove()`，改为构造新列表 `[item for item in value if item != "src/aiflow/**"]` 写回 `cond["value"]`（防止 YAML 锚点/别名共享列表被连带修改），保持其余通用治理面路径顺序不变并校验新列表非空。
   - 不将外仓业务包目录写入 `HARD-REVIEW-GOVERNANCE-SURFACE`，保持外仓低风险业务改动的 `AUTO` 分流与 `codex_permissions.extract_governed_readonly_paths()` 兼容。
   - 保留 `routing.yaml` 与 `permissions.yaml` 与种子包逐字节一致，继续用 `_validate_python_policy()` 对全部 4 份渲染 Policy 做完整 Schema 与跨文件校验；`harness-model` 本仓 `.ai/policy/hard-rules.yaml` 保持不变。

2. **外仓便携 CI Python 版本支持（`src/aiflow/initialization_manage.py` 与 `examples/adoption/external-python-ci.yml`）**：
   - 在 `ai-flow-preflight`（Step 1）、`ai-flow-verify`（Step 1）、`ai-flow-gate`（Step 2）三个 Job 的 `actions/setup-python@v7` 步骤中，将 `python-version` 更新为 `${{ vars.AIFLOW_PYTHON_VERSION || '3.11' }}`，未配置时与原 `"3.11"` 完全一致。
   - 锁定三个 Job 的版本校验宿主步骤与执行顺序，三处均传入 `AIFLOW_PYTHON_VERSION: ${{ vars.AIFLOW_PYTHON_VERSION }}` 并执行逐字节一致的独立 `python -I -c` 校验语句：
     - `ai-flow-preflight` Step 2（`Install trusted aiflow verifier`）与 `ai-flow-gate` Step 4（`Install trusted aiflow verifier`）：在 `spec=$(python -I -c ...)` 与 `venv` 创建**之前**执行，确保不污染 `spec` stdout 且与 `AIFLOW_WHEEL_PATH` 校验互不干扰；
     - `ai-flow-verify` Step 3（`Install target repository dependencies`）：在 `python -m pip install --upgrade pip` 及不可信 PR 依赖安装**之前**执行（不放入 Step 2 以保留无 venv PATH 隔离测试兼容性，亦不延迟至 Step 4）。
   - 版本校验脚本规则：允许空字符串（走默认 `3.11`）；非空值不作 `strip()`，须先显式拒绝任何空白字符（`any(ch.isspace() for ch in raw)`，覆盖尾随 `\n`/`\r\n`）并使用 `re.fullmatch(r"3\.(?:1[1-9]|[2-9][0-9])(?:\.(?:0|[1-9][0-9]*))?", raw)` 校验（仅使用单反斜杠原始字符串，满足 `test_doc_hygiene` 对 `examples/` 禁止双反斜杠的约束）；始终要求 `sys.version_info >= (3, 11)` 与 `sys.version_info.releaselevel == "final"`，并在 `raw` 非空时校验 `sys.version_info[:len(parts)] == parts`。
   - 更新工作流顶部注释说明可选 `vars.AIFLOW_PYTHON_VERSION` 与 PEP 735 `[dependency-groups].dev`；保持 `EXTERNAL_PYTHON_CI_BODY` 与 `examples/adoption/external-python-ci.yml` 逐字节同步，保留 `template: external-python-ci-v1` 受管头与现有 Job/Step 索引结构不变。

3. **外仓便携 CI 依赖安装支持 PEP 735 `[dependency-groups].dev`（`src/aiflow/initialization_manage.py` 与 `examples/adoption/external-python-ci.yml`）**：
   - 在 `ai-flow-verify` Step 3（`Install target repository dependencies`）完成版本校验与 `python -m pip install --upgrade pip` 后，以独立 `python -I -c` 脚本使用标准库 `tomllib` 只读解析仓库根目录 `pyproject.toml`：
     - 先用 `os.lstat` + `stat.S_ISREG` 拒绝符号链接、目录及非普通文件，打开时在支持 `os.O_NOFOLLOW` 的 POSIX 平台上附带 `O_NOFOLLOW` 并严格按 UTF-8 解码后交 `tomllib.loads`（拒绝 UTF-8 BOM、非法 UTF-8 及语法错误）。
     - `[project]`、`[project.optional-dependencies]`、`[dependency-groups]` 缺省（`None`）均视为未定义（合法）；仅当存在且非 `dict` 时拒绝。
     - 组/extra 名称归一化遵循 PEP 503/685/735 公式 `re.sub(r"[-_.]+", "-", key).lower() == "dev"`：同节内单一大小写变体（如 `Dev`）合法，同节内 `>= 2` 个键归一化为 `"dev"` 时拒绝；命中的 `dev` 条目必须为 `list`，其中 `[dependency-groups].dev` 允许包含 PEP 735 `{include-group = "..."}` 内联表项（不得错误按全 `str` 拒绝）。
   - 按探测输出映射安装命令，其余任何输出由 `case "$install_mode"` 默认分支非零拒绝：
     - `both`（同时存在 optional-dependencies `dev` 与 dependency-groups `dev`）→ `python -m pip install -e ".[dev]" --group dev`；
     - `group`（仅存在 dependency-groups `dev`）→ `python -m pip install -e . --group dev`；
     - `extra`（仅存在 optional-dependencies `dev`）→ `python -m pip install -e ".[dev]"`；
     - `none`（两者均不存在）→ `python -m pip install -e .`（后续 `aiflow verify --ci` 仍对缺失验证工具 fail-closed）。
   - 保持在 `$RUNNER_TEMP` 子 shell 内安装 `$AIFLOW_INSTALL_SPEC` 的隔离行为不变。

## 非目标

- 不锁死单次 workflow run 期间维护者中途手动修改 `vars.AIFLOW_PYTHON_VERSION` 造成的跨 Job 漂移（与 Job 3 重读 `vars.AIFLOW_WHEEL_PATH` 的维护者信任前提一致）。
- 不修改私有仓云端触发机制，不将 Windows 自托管 runner 或 `paths-ignore` 豁免塞入 3-Job 模板（私仓纯本地用法说明留待独立安全面文档 PR 补充）。
- 不新增 `aiflow init` CLI 选项、不引入动态 CI 模板引擎、不新增外部 GitHub Action（如 `setup-uv`）或新增第三方 Python 依赖。
- 不放宽 V0/V1 质量门槛（不新增跳过 `mypy` 或 `ruff format` 的开关），不修改 `POLICY_VERSION`（`2.6.0`）、`BUNDLE_VERSION`（`1.0`）或发行版本号。
- 不修改 `harness-model` 本仓 `.ai/policy/`、`docs/`、既有 WIP 工作树或无关模块。

## 验收条件

1. `tests/unit/test_render_python_policy.py` 验证：渲染结果中 `hard-rules.yaml` 移除 `src/aiflow/**` 并保留其余治理面路径顺序、`routing.yaml`/`permissions.yaml` 与种子包逐字节一致、`codex_permissions.extract_governed_readonly_paths()` 可正常解析且不含 `src/aiflow`；负向覆盖缺失规则、重复规则、缺失条件、非字符串/空字符串元素、重复 `"src/aiflow/**"`、缺失 `"src/aiflow/**"`、移除后为空、YAML 解析/递归异常，全部 fail-closed 抛出 `INITIALIZATION_BUNDLE_OR_POLICY_INVALID` 且不写输出目录。
2. `tests/unit/test_initialization_manage.py` 验证：`examples/adoption/external-python-ci.yml` 与 `EXTERNAL_PYTHON_CI_BODY` 逐字节同步且通过 `test_doc_hygiene`；三 Job 均使用 `${{ vars.AIFLOW_PYTHON_VERSION || '3.11' }}` 且提取的 `AIFLOW_PYTHON_VERSION` 校验脚本在三 Job 间逐字节一致且位于预期步骤顺序；实跑校验器覆盖空值、当前运行 `3.11+` 正式版，以及 `"3.11\n"`、`"3.11\r\n"`、`"3.11 "`、`" 3.11"`、`"   "`、`"3.12.01"`、`"3.10"`、`"2.7"`、`"3.12-dev"`、版本不匹配与非 `final` 预发布版本拒绝；实跑提取的 `pyproject.toml` 探测脚本覆盖 `extra`/`group`/`both`/`none`、大小写变体 `Dev`、缺省 `[project]`、含 `{include-group = "..."}` 的 PEP 735 `dev` 组，以及缺失/符号链接/UTF-8 BOM/坏 TOML/非表节/重复归一化 `dev` 键/非列表 `dev` 值拒绝；改造假 `python` 包装测试使 `-I -c` 转发真实 `sys.executable`、`-m pip` 仅记录不执行，在带 `pyproject.toml` 夹具的目录实跑渲染后 `v_steps[3]["run"]` 验证 4 种安装模式、错误拒绝及 `$RUNNER_TEMP` 子 shell 隔离；`init upgrade` 对旧托管 CI 模板升级仍正常工作。
3. `tests/integration/test_external_python_verify.py` 验证：跨仓 `init install` 后 `.ai/policy/hard-rules.yaml` 不含 `src/aiflow/**`、`aiflow codex render --dry-run` 不含 `src/aiflow`，且全套 3-Job 渲染脚本与外仓闭环继续全绿。
4. 完整 `REVIEW / V1` 门禁通过：`10/10` 检查全绿、`src/aiflow` 综合与分支覆盖率 `>=85%`、diff 覆盖率 `>=90%`、`ruff check`、`ruff format --check`、`mypy`、`git diff --check`、独立设计审查与独立实现审查均为 `APPROVE`（0 未决严重/高危）、`aiflow gate` 返回 `PASS` 及远端 `ai-quality-gate` 通过（同时记录在无 `pip>=25.1` 的本地环境是否对 `pip install -e . --group dev` 做了实机校验，并在 `ubuntu-latest` CI 或隔离环境如实披露证据边界）。

## 禁止动作

禁止执行 `deploy`、`delete`、`secret_export`、`paid_external_call`；禁止修改 `allowed_scope` 之外的源码、策略或历史任务账本；禁止削弱覆盖率/静态检查/信任边界门槛或绕过独立审查与验证。

## 错误行为

- 种子 `hard-rules.yaml` 解码/YAML 解析/递归异常、缺失或重复 `HARD-REVIEW-GOVERNANCE-SURFACE` 规则、缺失或重复 `overlaps_paths` 条件、列表含非字符串或空字符串元素、`"src/aiflow/**"` 出现次数不为 `1` 或移除后列表为空时，`_render_hard_rules_policy` 必须抛出 `INITIALIZATION_BUNDLE_OR_POLICY_INVALID` 且不写输出目录。
- `AIFLOW_PYTHON_VERSION` 含任何空白字符（含 `\n`/`\r`）、前导零、非法格式、低于 `3.11`、与实际运行 Python 版本不一致，或运行解释器低于 `3.11` / 非 `final` 正式版时，版本校验脚本必须以非零退出码立即中止。
- `pyproject.toml` 缺失、为符号链接/目录/非普通文件、含 UTF-8 BOM、编码或 TOML 语法错误、节存在且非表、同节归一化 `dev` 键重复或 `dev` 值非列表时，依赖探测脚本必须以非零退出码立即中止；`case "$install_mode"` 对任何未知输出默认非零退出。
- 发生范围、风险或策略变化时立即停止实施并按规则升级重新分类。

## 回滚

本任务所有改动均位于独立 `codex/*` 分支且完全可逆：合入前可直接废弃分支或保留失败证据；合入后可通过标准受治理逆向 PR 从 `base_commit` 恢复上述 6 个文件，并保持 `init upgrade` 向前/向后兼容契约不变。
