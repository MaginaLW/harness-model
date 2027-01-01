# AI Flow Quickstart

本指南从干净 `git clone` 开始，先用 **30 秒安装 + 60 秒离线实证演示与控制面板** 直观验证 `aiflow` 核心护栏，再提供跨仓库一键接入与底层手工参考。整个过程只在当前克隆或临时沙箱内运行，不执行 commit、push、merge、deploy 或外部动作。要求 Python >= 3.11；推荐使用根 `uv.lock` 建立可复现环境，或回退至标准 `venv` + `pip`。外部已有仓库请用 `python -m aiflow init --help` 初始化，勿复制本仓身份、账本或维护标记。

<!-- required-path: pyproject.toml -->
<!-- required-path: .ai/policy/routing.yaml -->
<!-- required-path: tests/unit/test_specification.py -->
<!-- verify-command: python -m aiflow --help -->
<!-- verify-command: python -m pytest tests/unit/test_specification.py -q -->

## 1. 30 秒可复现安装（推荐 `uv.lock`）

`uv sync --locked --all-extras` 会在仓库内创建或更新 `.venv`，并在 `pyproject.toml` 与 `uv.lock` 不一致时失败。显式调用项目解释器可避免误用系统 Python。

### PowerShell

```powershell
git clone <REPOSITORY-URL> harness-model
Set-Location harness-model
uv lock --check
uv sync --locked --all-extras
uv pip check --python .\.venv\Scripts\python.exe
.\.venv\Scripts\python.exe -m aiflow --help
```

### macOS/Linux

```sh
git clone <REPOSITORY-URL> harness-model
cd harness-model
uv lock --check
uv sync --locked --all-extras
uv pip check --python .venv/bin/python
.venv/bin/python -m aiflow --help
```

<details>
<summary>无 uv 时的标准 venv + pip 安装</summary>

PowerShell：

```powershell
git clone <REPOSITORY-URL> harness-model
Set-Location harness-model
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m aiflow --help
```

macOS/Linux：

```sh
git clone <REPOSITORY-URL> harness-model
cd harness-model
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m pip check
.venv/bin/python -m aiflow --help
```

</details>

完成安装后，CLI 可从 Git 工作树根或内部子目录调用；内部任务、Policy、模板与 Schema 来自 `<root>/.ai`，用户输入/输出相对路径仍以调用目录为准。

## 2. 60 秒离线实证演示与控制面板（零宿主写入）

无需手写任何 JSON，先在隔离临时 Git 沙箱中亲眼看三幕硬核治理证明（Act 1 `BLOCK` 零篡改 SHA-256、Act 2 `TASK-0212` 审查拦截与 `GATE_EVIDENCE_STALE`、Act 3 单次 OS-inode 凭据防重放与 `5/5` 关键防线变异体全杀），再打开本地单文件 HTML 交互控制面板：

### PowerShell

```powershell
# 1) 离线三幕实证演示（默认完整运行，或加 --fast 4 秒内跨平台回放；零修改宿主仓库）
.\.venv\Scripts\python.exe examples/showcase/run_demo.py

# 2) 生成单文件离线 HTML 控制面板（build/local/aiflow-dashboard.html）与 25 行增量摘要
.\.venv\Scripts\python.exe examples/showcase/build_dashboard.py --open

# 3) 查看可机检 v1.0 冻结评分卡（7 项二元门禁）
.\.venv\Scripts\python.exe examples/showcase/evaluate_readiness.py --format json
```

### macOS/Linux

```sh
.venv/bin/python examples/showcase/run_demo.py
.venv/bin/python examples/showcase/build_dashboard.py --open
.venv/bin/python examples/showcase/evaluate_readiness.py --format json
```

## 3. 一条命令预览接入外部 Python 仓库

```sh
# 只读预览（不写入任何文件）
python -m aiflow init install --target /path/to/your-python-repo --with-agents --with-ci --dry-run

# 实际安装 .ai/ 策略、受管 AGENTS.md 治理区块与便携 GitHub Actions CI
python -m aiflow init install --target /path/to/your-python-repo --with-agents --with-ci

# 后续升级或干净卸载
python -m aiflow init upgrade   --target /path/to/your-python-repo
python -m aiflow init uninstall --target /path/to/your-python-repo --keep-history
```

参考便携 CI 配置：[external-python-ci.yml](../../examples/adoption/external-python-ci.yml)；完整子命令见 `python -m aiflow init --help`。

## 4. 离线准备 Codex 权限配置与冲突检查（不自动激活）

将当前 AI Flow Policy 确定性投影为 Codex 自定义权限 profile 与 Starlark `execpolicy` 规则，或对已有 Codex TOML 配置执行离线冲突检查：

```sh
# 1. 只读 JSON 预览（不写入任何文件）
python -m aiflow codex render --dry-run --format json

# 2. 原子导出预览产物到显式目录（不自动激活）
python -m aiflow codex render --output-dir <DIR> --profile aiflow-workspace

# 3. 离线检查已有 Codex TOML 配置冲突
python -m aiflow codex check --config <PATH-TO-CONFIG.TOML>
```

> 说明：所有导出产物均处于 `prepared_only_not_activated` 状态，绝不会自动激活或改写仓库 `.codex/config.toml`、用户 `~/.codex` 或 `$CODEX_HOME`。

### 选择权限档与退出

| 仓库权限档 | 普通文档和测试 | 受治理源码、任务账本、授权文件 |
| --- | --- | --- |
| `aiflow-readonly` | 只读 | 只读 |
| `aiflow-safe-surface` | 可读写 | 只读 |
| `aiflow-workspace`（默认） | 可读写 | 只读 |

两个可写档当前权限相同。`.git` 和 `.codex` 保持只读，`.codex/.aiflow-backups` 在三个档均设为拒绝读写，不能靠切档获得提交、读取备份或写入任务账本的权限。三个档都关闭沙箱网络，保留七条敏感文件拒绝规则。`glob_scan_max_depth = 6` 限制递归扫描深度，更深层的匹配没有保证。

受治理源码编辑、桌面试用与多工作根隔离仍待验证。后续方案见[Codex「自定义」权限接入计划与验收标准](../superpowers/plans/codex-custom-permissions.md)（待审）。

在目标仓库根目录先预览。下面的命令均不写文件。最后一条用于已有项目配置的场景，只有显式传入 `--user-config` 才会读取指定的用户层文件。

```sh
python -m aiflow codex activate --profile aiflow-readonly --format json
python -m aiflow codex check --config .codex/config.toml --user-config <USER-CONFIG.TOML>
```

跨层混用旧沙箱设置和新权限表时，检查返回 `CODEX_CROSS_LAYER_SANDBOX_CONFLICT` 警告、`passed=false` 和退出码 2。实际选档需要在受信任项目的新会话中核实。`already_activated` 只说明文件内容一致。

仅在获准写入目标仓库时，给 `activate` 追加 `--apply`。切档后先运行 `python -m aiflow codex rollback` 预览，再用 `python -m aiflow codex rollback --apply` 一次恢复本周期首次激活前的内容，原先不存在的文件会移除。旧版激活只能恢复收据和备份可证明的快照。发现文件漂移或备份损坏时先保留现场。可捕获的写入失败会尝试补偿，断电或强制终止后需要人工核对。

本仓库忽略 `.codex/.aiflow-activation-receipt.json` 和 `.codex/.aiflow-backups/`。备份可能含个人配置，请勿强制加入 Git。配置和 `.codex/rules/aiflow-permissions.rules` 仍会出现在 Git 差异中，提交前逐项检查。其他仓库需要自行核对忽略规则。

### 在临时仓库验证 Codex 后端

以下 PowerShell 示例使用本机 Codex 可执行文件、临时仓库和独立的 `CODEX_HOME`，不发送模型请求。已在 Codex 0.177.1 与 0.177.3 验证。App Server 用临时会话检查默认档和三个显式档位，Windows 测试从临时沙箱日志确认 MXC 完成执行，并核对普通文档、受治理目录、测试 `.env`、`.codex/config.toml` 可读对照及 `.codex/.aiflow-backups` 真实备份的读/覆写/新建拒绝。缺少可执行文件设置或 MXC 不可用时，检查跳过的原因，跳过项不算实测通过。

```powershell
$env:CODEX_TEST_BINARY = (Get-Command codex.exe -CommandType Application).Source
.\.venv\Scripts\python.exe -m pytest tests/integration/test_codex_permissions_runtime.py -q -rs
```

## 环境自检与常见问题

```powershell
uv lock --check
uv sync --locked --all-extras --dry-run
.\.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
uv pip check --python .\.venv\Scripts\python.exe
.\.venv\Scripts\python.exe -m pytest tests/unit/test_specification.py -q
```

- `No module named aiflow` 表示命中了系统 Python，改用项目 `.venv` 解释器。
- `uv sync --locked` 报锁文件过期时，先运行 `uv lock --check`，勿擅自移除 `--locked`。
- 复用旧 `.venv` 遇 `ValueError: unknown RECORD path`（例如曾用 `pip` 安装的依赖在 `.dist-info/RECORD` 留下 `__pycache__`）时，新建 `.venv` 或运行 `uv sync --locked --all-extras --reinstall-package <包名>`。

---

## 底层手工参考：无外部动作最小任务闭环

如需逐步体验底层 CLI 账本与 fail-closed Gate：

1. 创建仅允许修改本地演示文档的任务并记录输出的 `TASK-ID`：

```powershell
python -m aiflow start --objective "演示受控的本地文档变更" --allow "docs/quickstart-demo.md" --forbid-action push --forbid-action merge --forbid-action deploy --forbid-action delete
```

2. 在 `freeze` 与首次 `classify` 前，将以下风险事实保存为本地 UTF-8 `build/local/facts.json`（`build/` 已忽略，勿提交），预览并录入 `DU-001`：

```json
{
  "scope": {"clear": true},
  "impact": {"level": "low"},
  "protections": {"verified_backup": true, "dry_run": true},
  "verification": {"automatic": true, "tools_missing": false},
  "impact_categories": ["documentation"],
  "controlled_actions": [],
  "business_direction_count": 1,
  "change_characteristics": {
    "mechanical": false,
    "behavior_changed": false,
    "code_modified": false,
    "interaction_scope": "local",
    "regression_risk": false,
    "error_detectability": "high"
  }
}
```

```console
python -m aiflow facts <TASK-ID> --decision-unit DU-001 --input build/local/facts.json --actor quickstart --dry-run
python -m aiflow facts <TASK-ID> --decision-unit DU-001 --input build/local/facts.json --actor quickstart
```

3. 分类并查看只读状态（预期 route 为 `AUTO`；触及治理面则至少为 `REVIEW`；遇 `BLOCK` 按[恢复手册](recovery.md)处理）：

```sh
python -m aiflow classify <TASK-ID> --actor quickstart
python -m aiflow status <TASK-ID> --format json
python -m aiflow list --format json
```

4. 运行 Gate 观察安全拒绝（未实施/提交/验证前应返回非零退出码及 `passed: false`）：

```sh
python -m aiflow gate <TASK-ID> --format json
```

## 分类前风险事实录入

`facts` 仅接受 `current_state=NEW`、尚无冻结规格/分类记录或待物化 `task.yaml.next` 的任务，且当前仓库、分支与 HEAD 须匹配绑定。输入须为非空本地 UTF-8 JSON object，只可整体替换允许的 DU 顶层风险字段（`scope`、`impact`、`protections`、`verification`、`impact_categories`、`controlled_actions`、`business_direction_count`、`change_characteristics`、`verification_requirements`、`reversibility`、`external_side_effects`、`permission_requirements`）；拒绝重复键、未知字段、非有限数值与缺项。`--dry-run` 零写入；正常有变化应用追加 `risk_facts_recorded` 事件并物化 `task.yaml`。

## 只读 observation 与 advise

- **`observe`**：`python -m aiflow observe <TASK-ID> --input <CURRENT-OBSERVATION.json> --mode dry-run`（仅接受绑定当前版本的 `source: "cli"` 输入且禁止 `--actor`；有效结论固定 exit 2 且 `execution_allowed: false`，契约或绑定错误 exit 1）。

### 用 `advise` 查看任务状态和阻断原因

`advise` 默认输出文本。需要读取缺失条件、下一步建议和证据引用时，可以用一条命令取得单行 JSON。

```bash
python -m aiflow advise TASK-0252 --format compact
```

把 `TASK-0252` 换成目标任务编号。先看 `lifecycle_state` 和 `native_constraints.missing_conditions`，再按顺序查看 `advice_items` 中的 `suggested_next_step`、`requires_human` 和 `evidence_refs`。同一条件可能要求先升级或暂停复核。任务处于 `BLOCKED` 或 `ESCALATED` 时，精简输出还会保留每项的 `reason`。

`native_constraints.gate_passed` 的值为 `true`、`false` 或 `null`，其中 `null` 表示无法判定。合并状态以 `lifecycle_state` 为准，已合并任务无需重跑 Gate。需要完整版本绑定、解释和评分状态（`probability_status="unestimated"`）时改用 `--format json`。

`advise` 只读且不评分，对 `.ai/` 零写入。两种 JSON 格式中，`execution_allowed` 始终为 `false`。查询成功不授予执行权限。`compact` 在 UTF-8 管道中直接输出 Unicode，在其他编码下使用 ASCII 转义。任务缺失等领域错误会写入标准错误流，包含 `code` 和 `message`，退出码为 `1`。

一次查询中，`advise` 会在读取任务状态和评估 Gate 时分别检查仓库。遇到以下情况，命令以 `1` 退出，标准输出为空。`json` 和 `compact` 会把错误码写入标准错误流。

- `ADVISE_GIT_DRIFT` 表示两次观测不一致。检查当前分支、HEAD、工作区和暂存区的变化，等状态稳定后重新查询。
- `ADVISE_GIT_RECHECK_FAILED` 表示第二次读取 Git 状态失败。先确认 Git 能正常读取当前仓库，再重新查询。

## REVIEW 双阶段审核与 V2 验证

- **任务判定与授权**：是否需要 task 及常设授权范围以 [AGENTS.md](../../AGENTS.md) 为唯一权威。
- **JSON 错误与编码**：`list`、`status`、`advise`、`gate`、`review show` 在 `--format json` 下遇到领域错误向 stderr 输出 `{code, message}` JSON 并退出 `1`（Gate 未通过输出 stdout JSON 并退出 `2`）；JSON 输出统一 ASCII 转义以兼容 Windows 管道。
- **双阶段审核与关闭**：设计审核（`review context --stage design` → `review record` → `approve --type spec`）后实施并 `sync`/`verify`；实现审核（`review context --stage implementation` → `review record` → `approve --type code`，可按需指定 `--authorization-mode direct_human|standing_delegation`）。外部合并完成后运行 `python -m aiflow close <TASK-ID> --result merged --merge-commit <MERGE-SHA> --actor <INTEGRATOR>`。
- **V2 独立 Verifier**：V2 `--actor` 为 trim 后精确比较的 task-local 标签，不可与最近 `implementation_started`/`implementation_retried` actor 相同。完整顺序为 `verify --actor <VERIFIER>`（生成 pre evidence）→ `review context/record --stage implementation` → `verify --actor <VERIFIER> --finalize` → `approve --type code` → `gate`。
- 现行 Policy `2.6.0` 的**共享覆盖率检查**包括完整 pytest（3000 秒上限）与 `tools/ci/check_coverage.py`。核心域 `src/aiflow` 的综合和分支覆盖率各须达到 85%，变更覆盖率须达到 90%。子进程临时根按 `TMPDIR`、`TEMP`、`TMP` 顺序校验绝对普通目录（拒绝符号链接/reparse point）。

## 阶段二基线重放

阶段二的入口区分历史绑定（`historical/immutable`：原 subject/attestation 绑定的 review、evidence、mutation artifact、receipt 与 Gate）与当前投影（`current projection`：Chapter 状态与基线检查）；历史 `APPROVED_FOR_MERGE` 在新 `HEAD` 上显示 `merge_readiness: reverification_required` 属预期行为，详目见[阶段二验收矩阵](../implementation/phase-02-acceptance-matrix.md)和[阶段二证据索引](../implementation/phase-02-evidence-index.md)。

```powershell
.\.venv\Scripts\python.exe -m pytest tests/integration/test_acceptance_traceability.py -q
.\.venv\Scripts\python.exe -m pytest tests/acceptance/test_phase_02_self_hosting.py tests/integration/test_phase_02_self_hosting.py tests/e2e/test_phase_02_self_hosting_scenario.py tests/e2e/test_phase_02_negative_self_hosting.py -q
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
.\.venv\Scripts\python.exe -m mypy
git diff --check
```

覆盖率命令须将数据库和 XML 写入操作系统临时目录的独立 run directory（不写入仓库根）：

```powershell
$runId = "harness-model-quality-{0}" -f ([guid]::NewGuid().ToString("N"))
$runDir = Join-Path ([System.IO.Path]::GetTempPath()) $runId
$coverageFile = Join-Path $runDir ".coverage"
$coverageXml = Join-Path $runDir "coverage.xml"
$baseCommit = (git merge-base HEAD origin/main).Trim()
New-Item -ItemType Directory -Force -Path $runDir | Out-Null
$env:COVERAGE_FILE = $coverageFile
try {
    .\.venv\Scripts\python.exe -m pytest -q --cov=aiflow --cov-branch --cov-report=term-missing --cov-report="xml:$coverageXml"
    if ($LASTEXITCODE -ne 0) { throw "coverage pytest failed with exit $LASTEXITCODE" }
    .\.venv\Scripts\python.exe tools/ci/check_coverage.py --run-dir $runDir --base $baseCommit
    if ($LASTEXITCODE -ne 0) { throw "coverage checks failed with exit $LASTEXITCODE" }
}
finally {
    Remove-Item Env:COVERAGE_FILE -ErrorAction SilentlyContinue
}
```

检查器从 `$runDir/.coverage` 生成 `coverage-core.xml`。核心域须同时满足三项条件，综合覆盖率不低于 85%，总分支覆盖率不低于 85%，相对 `$baseCommit` 的变更覆盖率不低于 90%。

外部 Python 仓库使用 `python -m aiflow.coverage_check --run-dir <run_dir> --base <base_commit> --source src/<target_pkg>`（安装与配置命令见 `python -m aiflow init --help`）。重复传入 `--source` 时，每个源码域都须分别达标。

两个入口都用 XML 根节点的 `branches-covered` 和 `branches-valid` 精确判断分支覆盖率。例如，命中 17/20 个分支恰好达标。若报错显示 `(1/2)`，请补测未执行的分支，再重新采集覆盖率。启用分支采集且确实没有可测分支时，`0/0` 可通过分支检查，综合和变更覆盖率仍须达标。缺少分支数据或计数无效会导致检查失败。

确认无需保留诊断信息后，仅以精确路径 `Remove-Item -LiteralPath $runDir -Recurse` 删除本次临时目录。重放历史 attestation 须在对应精确提交的隔离 checkout 中运行索引记录的命令与原 artifact，不改写旧 commit/hash，也不将 V2 扩大解释为 V3 或模型路由。
