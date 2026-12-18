# Review Package

## 审核目标

对 `TASK-0227`（分支 `codex/external-ci-pr-scope-hardening`，基准 `07b795651f64eee7347a619616aca1fa9fb416d3`，当前实现提交 `9667629b61d0b9a50add74456a1770b333ed498e`）执行第 5 轮独立最终实现复审（`REV-0011`），确认实现与测试严格满足已冻结规范 `spec.md`（SHA-256 `94f50cceda921f8c14a30a20f435bdcb6f3f90e7cab830d952c8cf11bc3f7f0e`，设计评审经 `REV-0001`–`REV-0006 APPROVE` 闭环，覆盖 `RF-001`–`RF-029` 与 `S-01`–`S-09`）并完整解决 `REV-0007`（`RF-030`–`RF-040`）、`REV-0008`（`RF-041`–`RF-045`）、`REV-0009`（`RF-046`–`RF-048`）与 `REV-0010`（`RF-049`）全部发现，且全部 V1 10/10 门禁及 `git diff --check` 实测通过，可进入 `code` 批准与本地 `aiflow gate`。

## 背景

此前只读审计发现便携外部 Python CI 模板（`EXTERNAL_PYTHON_CI_BODY` / `examples/adoption/external-python-ci.yml`）与 `src/aiflow/closeout_check.py` 存在以下治理与信任边界缺口：
1. Closeout PR 分支调用 `python -m aiflow.closeout_check` 时未拒绝 `.ai/tasks/<task_id>/` 之外的伴随代码变更；
2. 非 closeout PR 在外部 CI 中缺少基于真实 `base_sha...head_sha` 的全 PR 范围核验（可能遗漏前置提交、目标分支合入静默回滚、`ignore=all` 子模块指针改动、或 `AUTO` 路由下缓存命名越界路径）；
3. 原单作业模板将受控的 `aiflow` 运行环境与不可信 PR 测试代码放在同一作业内，且缺少 `AIFLOW_WHEEL_PATH` 隔离校验、NUL 分隔任务解析、反斜杠拒绝以及独立 Gate 作业的上游 verdict 真值表与 CI 证据一致性校核。

## 代码地图

改动严格限定在 `TASK-0227` 白名单内的 6 个文件（`07b79565..9667629b` 共 6 次实现提交，另含追加式任务账本 `.ai/tasks/TASK-0227/**`，不含忽略的 `logs/`）：
- `src/aiflow/closeout_check.py`：
  - 完整保留默认 `verify_closeout(..., reject_other_paths=False)`、`_load_task` 及 `verify_retained` 既有契约不变；
  - 新增统一严格异常归一化 `_STRICT_ERRORS`（覆盖 `YAMLError`/`JSONDecodeError`/`AiflowError`/`OSError`/`subprocess.TimeoutExpired`/`UnicodeError`/`LookupError`/`ArithmeticError`/`decimal.DecimalException`/`RuntimeError`/`AttributeError`/`TypeError`/`re.error`、`referencing` 异常 `CannotDetermineSpecification`/`NoInternalID`/`Unresolvable`/`UnknownDialect` 及 `jsonschema` 异常 `FormatError`/`SchemaError`/`UndefinedTypeCheck`/`UnknownType`/`ValidationError`）与 `_NormalizedArgumentParser`（`RF-032`/`RF-033`/`RF-038`/`RF-041`/`RF-042`/`RF-046`/`RF-047`），将全部严格执行路径（严格 closeout、`verify_implementation_range`、`verify_ci_evidence`）的异常与冲突/缺失 CLI 参数组合归一化为 `ValueError` 与退出码 `1`（保留 `--help` 退出码 `0`）；
  - 将 `verify_implementation_range` 与 `verify_ci_evidence` 的全部前置校验（含 `_task_dir` 与证据常规文件检查）移入 `schema_directory_context` 内部（`RF-039` / `S-08`）；
  - 新增 `verify_closeout(..., reject_other_paths=True)`、`verify_implementation_range(...)`（唯一 merge-base、祖先链、前置改动、`assess_scope(..., cache_patterns=())`、`AUTO` 单元作用域、`assess_governance_only_scope`、`pr_changed <= committed | attestation`）及 `verify_ci_evidence(...)`（常规文件检查、策略/计划完整性校验、`task_id` 三方一致、必需 check 完备性与 `exit_code == 0` / `timed_out is False`）。
- `src/aiflow/initialization_manage.py` 与 `examples/adoption/external-python-ci.yml`：
  - 逐字节同步升级为 3 作业架构（`ai-flow-preflight` → `ai-flow-verify` → `ai-flow-gate`）并附内联 `# Trust prerequisites` 注释（保护 `.github/workflows/**` 与配置受控 `vars.AIFLOW_WHEEL_PATH`）；
  - 隔离受控 `$RUNNER_TEMP/aiflow-venv` 与 `python -I`，对原始未 `strip()` 的 `AIFLOW_WHEEL_PATH` 执行严格校验（仅未设置或空字符串回退 `aiflow`，拒绝任意空白/前导尾随空白/相对路径/解析落入 checkout 或指向非法归档目标的路径别名/`file://`/选项注入，与 `S-06`/`RF-031`/`RF-045` 一致）；
  - 使用 `merge-base --all`、`--no-renames --ignore-submodules=none -z`、`^TASK-[0-9]{4,}$` 解析唯一任务，Job 2/Job 3 附着 PR head 分支与隔离 `TMPDIR`；
  - Job 3 强制上游 verdict 真值表、常规文件证据检查、`--verify-evidence` 一致性与绑定校核，通过后再执行 `aiflow gate`。
- `tests/unit/test_verify_closeout.py`：覆盖严格 closeout（含 `RF-032` 事件状态机错误、不存在 merge commit、深层嵌套 JSON `RecursionError` 归一化）、`verify_retained` 对 UTF-16 与任务目录内 `ignore=all` 子模块指针更新的兼容性（`RF-037`/`RF-044`）、严格边界 `CannotDetermineSpecification`/`UnknownDialect`/`UnknownType`/`re.error`/不存在仓库根/`subprocess.TimeoutExpired`/`multipleOf: 0` 数值约束 `ZeroDivisionError`/基于已验证通过夹具的 `mod.py`、`classification.json` 与 `logs` 独立符号链接环 `ELOOP` `RuntimeError` 归一化（`RF-041`/`RF-042`/`RF-046`/`RF-047`/`RF-049`）、`verify_implementation_range`（含前置 `ignore=all` 子模块、post-subject 常规 diff 隐藏断言、普通与缓存命名 `AUTO` 单元作用域、非十六进制 `base_commit`、缺失 `task.schema.json` 与畸形标签策略 YAML，`RF-033`/`RF-037`）、`verify_ci_evidence`（含深层嵌套 JSON 与非对象 schema，`RF-033`）以及完整/不完整冲突 CLI 参数回归（`RF-038`）。
- `tests/unit/test_initialization_manage.py`：覆盖模板与示例逐字节一致、全部 3 作业 checkout/env/Python `3.11`/producer step ID/输出赋值/双条受控 `-I` pip 安装命令/artifact 结构契约（`RF-036`/`RF-043`）、两处 `AIFLOW_WHEEL_PATH` 校验器空白/前导/尾随/嵌入空白拒绝（`RF-031`）、合法 `.ai/tasks/TASK-0001/` 前缀含文件名反斜杠及 `Ambiguous backslash` 诊断断言（`RF-048`）、含 missing/`skipped`/unexpected 值的可执行 Job 3 verdict 守卫（`RF-036`）、Job 2 渲染安装步骤真实参数记录（配置源与回退源，`RF-036`）、真实受控 `python -I` 在存在诱饵 `aiflow/` 包下的渲染 Bash 解析器执行（POSIX 另含内嵌换行路径，`RF-035`）以及跨作业隔离检查。
- `tests/integration/test_external_python_verify.py`：在两份独立 detached clone 上直接执行 `EXTERNAL_PYTHON_CI_BODY` 渲染出的 Job 2（`Attach PR head branch` + `Run portable CI verification`，初始 `TEMP`/`TMP`/`TMPDIR` 指向无关目录且 `RUNNER_TEMP` 为空）与 Job 3（`Attach PR head branch` + `Evaluate AI Flow merge gate`）Bash 步骤，并在传输产物后篡改 Job 2 checkout 验证 Job 3 独立通过（`RF-034`/`RF-035`）。

## 语义变更

1. 默认 `verify_closeout(..., reject_other_paths=False)` 与 `verify_retained` 保持向后兼容；便携外部 CI 显式启用 `--reject-other-paths` 后拒绝 `.ai/tasks/<task_id>/` 之外路径、criss-cross merge-base、被忽略子模块改动、非 UTF-8/畸形 `task.yaml` 并对全部严格边界错误归一化为 `ValueError`。
2. `closeout_check` 新增 `--implementation-range` 与 `--verify-evidence` 模式，所有参数冲突或缺失值组合均返回退出码 `1`（`--help` 返回 `0`）。
3. 托管外部 Python CI 模板升级为 3 作业信任边界隔离结构（`preflight` / `verify` / `gate`），通过 `aiflow init install --with-ci` 与 `aiflow init upgrade` 自动同步。

## 风险

- **风险 1（外部仓库未独立执行仓库侧信任前提）**：**缓解**：模板内联 `# Trust prerequisites` 明确声明仓库侧两项前置条件（保护 `.github/workflows/**` 防止 PR 修改工作流定义；配置受控 `vars.AIFLOW_WHEEL_PATH` 或使用默认 `aiflow`）。需注意：Job 3 的 `--verify-evidence` 与 `aiflow gate` 负责核验上传证据与当前任务/策略/计划的一致性与绑定关系，而 Job 2 仍是报告测试执行结果的产出来源（并非密码学执行证明）。
- **风险 2（Windows/跨平台行尾与子进程编码差异）**：**缓解**：全部 6 个提交文件统一为严格 LF 并通过 `git diff --check 07b79565..HEAD`（退出码 `0`）；测试显式传递 Git 身份、`core.autocrlf=false` 与 `encoding="utf-8", errors="replace"`，在 Windows 隔离环境下 1,319 项测试零警告通过。
- **风险 3（与既有 closeout/retained 流程回归）**：**缓解**：保留既有默认路径与兼容性测试（含 UTF-16 与任务目录内忽略子模块），全量测试套件 1,319 passed 零回归。

## 证据

### 已验证命令与结果（针对提交 `9667629b61d0b9a50add74456a1770b333ed498e`）

- **提交范围空白与行尾校验**（`git diff --check 07b795651f64eee7347a619616aca1fa9fb416d3..9667629b61d0b9a50add74456a1770b333ed498e`）：**退出码 `0`**（0 条诊断）。
- **完整 AI Flow V1 校验**（`uv run --locked python -m aiflow verify TASK-0227 --actor implementer`，见 `.ai/tasks/TASK-0227/evidence.json`）：**10/10 必需检查全部 `passed`**（`evidence_sha256: 26a98c28f36c272652d2f63400aece4606a8d7f4094e3d6316cd7a57cc3fd23d`）：
  - `contract` / `scope` / `ruff_check` / `ruff_format_check` / `smoke` / `mypy`（67 source files, 0 issues）：全部 `passed (0)`
  - `unit_tests` / `regression_tests` / `coverage_xml`：**`1,319 passed, 12 skipped`**（0 warnings）；`src/aiflow` 综合覆盖率 **`93%`**（16,426 stmts / 5,082 branches）
  - `diff_coverage`：`passed (0)`，总体差异覆盖率 **`95%`**（218/229 lines）：**`src/aiflow/closeout_check.py` `95.2%`**，**`src/aiflow/initialization_manage.py` `100%`**
- **独立设计评审闭环**：`REV-0001`–`REV-0005`（`RF-001`–`RF-029`）→ `REV-0006 APPROVE`（0 open findings，对应冻结 `spec_sha256: 94f50cceda921f8c14a30a20f435bdcb6f3f90e7cab830d952c8cf11bc3f7f0e`）。
- **独立实现评审闭环**：`REV-0007`（`RF-030`–`RF-040`）→ `REV-0008`（`RF-041`–`RF-045`）→ `REV-0009`（`RF-046`–`RF-048`）→ `REV-0010`（仅 1 项 Low 测试发现 `RF-049`）→ 修复提交 `9667629b61d0b9a50add74456a1770b333ed498e` + `git diff --check` 通过 + 全量 V1 10/10 复验通过 → 进入 `REV-0011` 复审。

### 未验证场景

- 原生 Linux GitHub Actions runner 端到端执行、内嵌换行 Git 路径的原生 POSIX 实测（Windows NTFS 不允许文件名包含换行符，已在 `test_initialization_manage.py` 中以 `os.name != "nt"` 条件分支及全平台 NUL 字节单测覆盖），以及远端 `git push` / PR 状态检查（本轮按指令止步本地 Gate 通过，暂未推送远端）。
- 12 个本地环境条件跳过用例：4 个真实 Codex 权限运行测试（未设 `CODEX_TEST_BINARY`）、1 个 `PATH` 上 `codex` CLI 测试、6 个 Node/npm 外部材料测试（未设 `AIFLOW_NODE_TEST_MATERIALS`）及 1 个 Windows 不支持冒号文件名用例。

## 审核问题

1. 提交 `9667629b61d0b9a50add74456a1770b333ed498e` 与本 `review-package.md` 是否完整解决了 `REV-0010` 的 `RF-049` 且严格符合冻结规范 `spec.md`？
2. `git diff --check 07b795651f64eee7347a619616aca1fa9fb416d3..9667629b61d0b9a50add74456a1770b333ed498e`、V1 10/10 证据与 `evidence.json` 是否严格绑定当前提交，且零越界改动与零本机路径/隐私泄露？

交付边界五项自检结论：
1. 目标与关键假设清楚：聚焦便携外部 Python CI 防旁路与 3 作业信任边界隔离，按 `spec.md` 冻结契约与 `REV-0007`–`REV-0010` 全部发现逐项落地。
2. 已核实标准库与既有复用机会：直接复用 `assess_scope`、`assess_governance_only_scope`、`parse_verification_plan`、`verification_for_task`、`schema_directory_context` 及既有测试基建。
3. 实现最简直接：改动集中在 3 个生产/模板文件与 3 个对应测试文件，无额外依赖或无关重构。
4. 每个新增校验函数、异常边界与回归用例均直接对应 `RF-001`–`RF-049` / `S-01`–`S-09`，无投机性抽象。
5. 严格限定在 6 个 `allowed_scope` 文件与 `TASK-0227` 追加式账本内。

## 推荐结论

在独立复审确认 `RF-049` 闭环的前提下，推荐 **APPROVE**。提交 `9667629b61d0b9a50add74456a1770b333ed498e` 严格满足冻结规范 `spec.md`（`REV-0006 APPROVE`），`git diff --check 07b79565..HEAD` 退出码 `0`，V1 全部 10/10 检查通过（`1,319 passed, 12 skipped`，0 warnings，`src/aiflow` 综合覆盖率 `93%`，差异覆盖率 `95%`），满足记录 `code` 批准与本地 `aiflow gate` 放行条件。
