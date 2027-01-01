# TASK-0258 实施审核 · 2027-01-01

## 审核目标

核对基于 `main@532edcefd9aac778ab07a81584a43b36e5849c02` 至候选实施提交 `5c1752a299f9fe83be191b7aabe24ea199257549`（账本同步头 `a37aa8a20c7ce8c253a90b97d7178b21df924075`）的 7 个强耦合版本文件改动：确认 `aiflow` 发布基线完整、一致地从 `0.6.3`（`4 - Beta`）升级至 `1.0.0`（`5 - Production/Stable`），`uv.lock` 严格仅含 `aiflow` 版本号 `+1/-1` 单行变更、第三方依赖零漂移、`POLICY_VERSION = "2.6.0"` 与 `BUNDLE_VERSION = "1.0"` 及 `.ai/bootstrap-mode.yaml`（`active`）均未改动，且严格遵守 `AGENTS.md` 安全面与治理面分离要求（不触碰 `CHANGELOG.md`、`docs/superpowers/plans/codex-custom-permissions.md`、`README.md` 其余正文及任何 tag/Release）。

## 背景

本任务基于已合入 `main@532edcefd9aac778ab07a81584a43b36e5849c02` 的全部前置工作（涵盖自 `v0.6.3` 以来的 `TASK-0245`–`TASK-0257` 及 `PR #350`–`#376`，含 `.codex/.aiflow-backups` 三档拒绝加固），执行纯受治理面的 `v1.0.0` 源码基线升级。解耦的 `CHANGELOG.md` `## 1.0.0` 归档、`README.md` 的 `v1.0 Scope Firewall` 与最新工程足迹叙述刷新、`docs/superpowers/plans/codex-custom-permissions.md` 延迟注记留待本任务实施 PR 与收尾 PR 均合入 `main` 后通过独立安全面 PR 交付；`v1.0.0` Git tag 与 GitHub Release 留待全部 PR 合入后由项目所有者办理。

## 代码地图

7 个文件共 `+11/-11` 行（全量位于冻结 `allowed_scope` 内）：

- `pyproject.toml`（+2/-2）：`[project].version` 由 `"0.6.3"` 升级至 `"1.0.0"`；分类器由 `"Development Status :: 4 - Beta"` 升级至 `"Development Status :: 5 - Production/Stable"`；其余字段不变。
- `uv.lock`（+1/-1）：通过 `uv lock` 同步本地可编辑包 `aiflow` 版本由 `"0.6.3"` 更新至 `"1.0.0"`；第三方依赖零变动。
- `src/aiflow/__init__.py`（+1/-1）：`__version__` 由 `"0.6.3"` 升级至 `"1.0.0"`。
- `src/aiflow/resource_bundle.py`（+1/-1）：`CLI_VERSION` 由 `"0.6.3"` 升级至 `"1.0.0"`；保持 `POLICY_VERSION = "2.6.0"` 与 `BUNDLE_VERSION = "1.0"` 不变。
- `tests/unit/test_cli.py`（+2/-2）：L27–L28 版本契约断言由 `"0.6.3"` 更新至 `"1.0.0"`。
- `tests/unit/test_resource_bundle.py`（+2/-2）：L272–L273 版本一致性夹具由 `"0.6.3"` 更新至 `"1.0.0"`。
- `README.md`（+2/-2）：仅更新 `tests/integration/test_doc_hygiene.py::test_version_metrics_and_gate_counts_match_source` 强制校验的 L7（`` `v1.0.0` · Policy `2.6.0` ``）与 L76（`v1.0.0 · Policy 2.6.0`）2 处版本字面量，不改动 `README.md` 其他正文或表格。

## 语义变更

- CLI 运行时（`aiflow --version`）、Python 包元数据（`importlib.metadata.version("aiflow")`、`aiflow.__version__`）、锁文件（`uv.lock`）及便携种子资源清单（`resource_bundle.CLI_VERSION`）均统一声明 `1.0.0`。
- PyPI 成熟度分类器由 `4 - Beta` 切换为 `5 - Production/Stable`。
- 策略与协议版本（`POLICY_VERSION = "2.6.0"`、`BUNDLE_VERSION = "1.0"`、`SCHEMA_VERSION = "1.0"`）、维护模式（`.ai/bootstrap-mode.yaml` `active`）以及全部 CLI/Gate/Verification 行为均保持向后兼容、零逻辑变动。

## 风险

- **分发版本耦合面**：若后续独立构建（`python -m build`）或外部安装中存在未纳入本批 7 文件的硬编码版本号，可能引发元数据不一致；已通过全仓 `git grep -n '0\.6\.3' -- ':!.ai/tasks/' ':!CHANGELOG.md'`（0 命中）及非 root Linux 完整 V1（`1,480 passed`）排查确认无遗漏活跃引用。
- **回滚（严格非破坏性）**：合入前保留分支与追加式 `.ai/tasks/TASK-0258/**` 账本，仅可通过 `git revert` 反向提交撤销实现；合入 `main` 后如需退回 `0.6.3`，须另立受治理任务仅将上述 7 文件恢复为 `0.6.3` 与 `4 - Beta`（并同步 `uv.lock`），完整保留历史追加式账本。

## 证据

- **已验证（独立设计审查与规格冻结）**：`REV-0001`（`REQUEST_CHANGES`，发现 `RF-001` 指出实施期 `evaluate_readiness.py` F1 `zero_inflight_tasks` 预期措辞偏差）→ 修订 `spec.md` 并重冻（完整 64 位 `spec_sha256: 79ef3ac0903f747653e5da89be839da16fcba40d4d179d6fb0f5975f37e9b0a8`）→ `REV-0002`（`codex-cli-0.177.3/served_model_unknown`，`APPROVE`，0 发现）→ 按常设授权登记 `spec` 批准。
- **已验证（本机 Win64 低负载版本、锁文件与定向门禁，CPython 3.11.9）**：
  - `uv lock`、`uv lock --check`、`uv sync --locked --all-extras` 通过；`git diff --numstat 532edcefd9aac778ab07a81584a43b36e5849c02..5c1752a299f9fe83be191b7aabe24ea199257549 -- uv.lock` 严格为 `1 1 uv.lock`（仅 `aiflow 0.6.3 -> 1.0.0`），第三方依赖零变更；
  - `python -m aiflow --version` 精确输出 `aiflow 1.0.0`；`git grep -n '0\.6\.3' -- ':!.ai/tasks/' ':!CHANGELOG.md'` 返回退出码 `1`（0 命中）；
  - 定向测试 `pytest tests/unit/test_cli.py tests/unit/test_resource_bundle.py tests/integration/test_doc_hygiene.py tests/integration/test_agent_entry_files.py tests/integration/test_showcase_dashboard.py -q`：`52 passed in 23.03s`；
  - `ruff check .`、`ruff format --check .`（334 文件）、`mypy`（68 源文件 0 错）、`aiflow validate TASK-0258`、`aiflow scope TASK-0258` 全绿；
  - `git diff --check 532edcefd9aac778ab07a81584a43b36e5849c02..5c1752a299f9fe83be191b7aabe24ea199257549` 与 `532edcefd9aac778ab07a81584a43b36e5849c02..a37aa8a20c7ce8c253a90b97d7178b21df924075` 均零告警；`tools/ci/resolve_task.py --base main --head HEAD --route` 返回 `bootstrap_active=true`、`task_id=TASK-0258`；
  - `python examples/showcase/evaluate_readiness.py --format json` 逐项解析：`F2`–`F7` 全部 `PASS`，`F1` 除 `zero_inflight_tasks == false`（唯一在途任务为 `TASK-0258`，`retained_superseded_blocked: ["TASK-0246", "TASK-0248", "TASK-0256"]`）外其余 8 项布尔门禁全为 `true`。
- **已验证（外部隔离非 root Linux CPython 3.11 Colab CPU 完整 V1，10/10 全绿）**：
  - 上传仅含 17 个公开跟踪文件的隔离 `git bundle`（覆盖区间 `532edcefd9aac778ab07a81584a43b36e5849c02..a37aa8a20c7ce8c253a90b97d7178b21df924075`，绑定候选提交 `subject_commit=5c1752a299f9fe83be191b7aabe24ea199257549` 与同步头 `HEAD=a37aa8a20c7ce8c253a90b97d7178b21df924075`；`18,480 B`，完整 64 位 `SHA-256: 93a7b90dcb7e84333b6071d069f4fe0415d42ad146654b6358661560695bcac9`，零 `.local/`/凭据）至独立新建命名会话 `harness-v100-cpu`（未触碰任何外部并行会话，执行完毕立即单独停止释放）；
  - 非 root 用户 `aiflowv1` 下运行 `uv run --locked python -m aiflow verify TASK-0258 --actor implementer`（运行目录 `logs/run-20270101T160027549909Z`，见 [evidence.json](evidence.json)）`10/10` 必需检查全绿：`1,480 passed, 39 skipped in 19m28s`；核心综合覆盖率 **`93%`**（`18,678` 语句、`5,874` 分支）、独立校验 `coverage-core.xml` **`line-rate=94.39%`、`branch-rate=87.16%` (`5120/5874 >= 85%`)**、`diff_coverage` **`100%` (2/2 行，覆盖 `src/aiflow/__init__.py` 与 `src/aiflow/resource_bundle.py`)**、`mypy` 68 源文件 0 错；
  - 下载归档包（`663,471 B`，完整 64 位 `SHA-256: b208445761b2e4abeb2e97c4a9683d2af916f403c1a4213903242c51ba0df0d2`）经 31 文件 `SHA256SUMS.txt` 逐项校验、既有账本逐字节一致及 `events.jsonl` 严格只追加（`seq=13..15`）核验后落盘本地。
- **未验证**：本地 Windows 未运行全量 1,500+ 套件（受本机 `<=50%` 负载规则约束，由 Colab 非 root Linux 完成全量 V1，Windows 侧以 52 项定向回归与静态门禁补齐）；远端 `ubuntu-latest` `ai-quality-gate` 将在推送实施 PR 后实时复验；完整 `evaluate_readiness.py` `7/7 PASS`（`READY_TO_FREEZE_V1_0_0`）将在收尾 PR 合入 `main` 且 `TASK-0258` 闭环 `MERGED` 后执行复核；解耦安全面文档（`CHANGELOG.md`、`README.md` 范围防火墙与工程足迹、`codex-custom-permissions.md`）与隔离 `python -m build` 产物冒烟将在后续独立步骤执行。

## 审核问题

1. `5c1752a299f9fe83be191b7aabe24ea199257549` 对 7 个 `allowed_scope` 文件的改动是否忠实实现冻结规格 `79ef3ac0903f747653e5da89be839da16fcba40d4d179d6fb0f5975f37e9b0a8`，`uv.lock` 严格 `+1/-1` 且未越界触碰任何解耦文档、政策文件、历史账本或 tag/Release？
2. Colab 回收的 `evidence.json`（`10/10 passed`、核心 `93%`、分支 `87.16%`、差异 `100%`）、只追加 `events.jsonl` 及本地定向回归 / `evaluate_readiness.py` JSON 解析证据是否完备、真实且前后一致？
3. 本任务全部新增/修改账本是否零本机绝对路径、零机器名/用户名、零凭据，满足 `aiflow gate TASK-0258` 与远端 `ai-quality-gate` 要求？

## 推荐结论

APPROVE。候选实现 `5c1752a299f9fe83be191b7aabe24ea199257549` 严格限定在 7 个强耦合版本文件（+11/-11 行，`uv.lock` 严格 +1/-1），完整保持 `POLICY_VERSION = "2.6.0"`、`BUNDLE_VERSION = "1.0"` 与维护模式不变，已通过本机定向回归（52/52）、静态检查及外部隔离非 root Linux Colab 完整 V1（10/10，核心 93%、分支 87.16%、差异 100%），经独立实施审查确认 0 未决严重/高危发现后可登记 `code` 批准并进入 Gate 与实施/收尾 PR 交付。
