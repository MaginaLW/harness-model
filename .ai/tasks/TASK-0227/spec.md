# Task Specification — TASK-0227

## 目标

加固外部 Python 仓库使用的便携 CI（`aiflow init install --with-ci` 生成的 `.github/workflows/ai-flow-python-gate.yml` 及对应便携校验模块 `src/aiflow/closeout_check.py`），完整闭环 `REV-0001`（`RF-001`–`RF-007`）、`REV-0002`（`RF-008`–`RF-013`）、`REV-0003`（`RF-014`–`RF-019`）、`REV-0004`（`RF-020`–`RF-026`）、`REV-0005`（`RF-027`–`RF-029`）及补充契约要求（`S-01`–`S-09`）：
1. **保持默认路径严格向后兼容（`RF-018`、`RF-025`）**：
   - `verify_closeout(..., reject_other_paths=False)` 保持既有 `_load_task` 解码与 `git diff --no-renames --name-only -z fork head -- d` 行为完全不变；
   - `verify_retained(...)` 保持既有 `_load_task` 解码与 `git diff --no-renames --name-status -z fork head -- d` 成对状态解析行为完全不变；
   - 确保 `harness-model` 本仓 `tools/ci/verify_closeout.py` 与既有调用方零回归。
2. **opt-in 严格收尾校验（`reject_other_paths=True` / `--reject-other-paths`）**：要求目标分支与 PR head 间存在唯一 merge base（`RF-002`），使用严格 UTF-8 + YAML 异常归一加载器 `_load_task_strict`（`RF-007`、`RF-012`、`RF-017`、`RF-023`、`S-05`），使用 `--no-renames --ignore-submodules=none --name-only -z` 并拒绝原始路径字面反斜杠 `\`（`RF-003`、`RF-010`），禁止收尾 PR 对 `.ai/tasks/<TASK-ID>/{task.yaml,events.jsonl}` 之外任何路径（含 `ignore=all` 子模块 gitlink）的改动。
3. **便携实施范围校验（`verify_implementation_range` / `--implementation-range`）**：
   - 将整个 `verify_implementation_range` 函数体绑定于 `with schema_directory_context(root / SCHEMA_RELATIVE_DIRECTORY):` 内，使 schema 解析不依赖调用方工作目录（`S-08`）；
   - 使用 `_load_task_strict` 强制 UTF-8 解码并将 `YAMLError`、`AiflowError`、`UnicodeDecodeError`、`AttributeError`、`KeyError`、`TypeError`、`IndexError`、`OverflowError`、`RecursionError` 统一归一为 `ValueError`（`RF-007`、`RF-012`、`RF-017`、`RF-023`、`S-05`）；
   - 正则匹配前显式检查 `base_commit`/`subject_commit` 为 `str`（拒绝 `null`，`RF-012`）并满足 `base_commit <= subject_commit <= head` 祖先链；
   - 强制目标分支与 `head` 及 `base_commit` 均存在唯一 merge base（`RF-002`），全部 diff 启用 `--no-renames --ignore-submodules=none --name-only -z` 并拒绝字面反斜杠（`RF-003`、`RF-010`）；
   - 校验 `merge-base(base, base_commit)..base_commit` 无前置变更；对 `base_commit..subject_commit` 以 `assess_scope(..., cache_patterns=())` 校验 `allowed_scope`，并在任务有效路由为 `AUTO` 时对未完成 AUTO 决策单元的并集 `impact_scope` 同样使用 `assess_scope(..., cache_patterns=())`（禁用缓存豁免，`RF-016`、`S-01`）；对 `subject_commit..head` 以 `assess_governance_only_scope` 校验仅含本任务治理路径（`RF-008`）；且校验 `merge-base(base, head)..head` 的每一条路径均被 `committed | attestation` 覆盖（`RF-001`）。
4. **便携 CI 证据计划完整性校验（`verify_ci_evidence` / `--verify-evidence`，`RF-014`、`RF-021`、`S-02`、`S-03`、`S-04`）**：
   - 拒绝缺失/非正则/符号链接证据文件，显式 UTF-8 解析并在 `schema_directory_context(root / SCHEMA_RELATIVE_DIRECTORY)` 内校验 `evidence.json` 满足契约；
   - 严格校验 `task["task_id"] == task_id`、`cls["task_id"] == task_id` 与 `ev["task_id"] == task_id` 三者全部等于已解析的任务 ID（`S-04`），且 `ev["mode"] == "ci"`、`ev["conclusion"] == "passed"`；
   - 计算 `task_verif = verification_for_task(task, policy)`，**独立拒绝非空 `task_verif.blocking_reasons`**（防止策略弱化导致 `verification_for_task` 阻断却仍产出有效计划，`RF-021`），并校验 `expected_level = cls.get("effective_verification_level")` 等于 `task_verif.verification_level` 且等于 `ev["verification_level"]`；
   - 通过可信 `aiflow` 包自身的 `parse_verification_plan(policy, VerificationContext(repository_root=root, task_id=task_id, base_commit=tbase, subject_commit=subj, python=sys.executable, run_id="ci-evidence-check"), level=expected_level, tool_available=lambda _argv: True)`（不启动外部命令、不依赖开发工具）推导权威计划检查集合并校验 `plan.valid and not plan.blocking_reasons`（`S-02`）；
   - 校验 `ev["checks"]` 无重复 `check_id`、集合精确等于 `{chk.check_id for chk in plan.checks}`、每项 `required` 与 `chk.required` 一致、所有 `required: true` 检查状态为 `passed`，且所有 `status == "passed"` 的 Python 检查必须满足 `exit_code == 0` 且 `timed_out is False`（`S-03`）。
5. **3-Job 独立 VM 工作流、精确输出/环境变量映射与受信任来源规则（`EXTERNAL_PYTHON_CI_BODY` / `examples/adoption/external-python-ci.yml`，`RF-004`、`RF-005`、`RF-009`、`RF-011`、`RF-013`、`RF-015`、`RF-019`、`RF-020`、`RF-022`、`RF-024`、`S-06`、`S-07`）**：
   - **托管工作流体内嵌前置条件注记（`RF-019`、`S-06`）**：在 `EXTERNAL_PYTHON_CI_BODY` 中紧随 `name: ai-flow-python-gate` 之后写入内嵌 YAML 注释（确保随 `aiflow init install --with-ci` 一并安装到外部仓库，同时保持 `name: ai-flow-python-gate` 为首个非注释行以兼容字节锁测试），明确两项接入前提：① 接入方须在仓库/组织设置中独立保护 `.github/workflows/**`（如 Rulesets / CODEOWNERS / 维护者必审），因为 3-Job 独立 VM 仅在工作流定义本身受保护时成立；② 配置 `vars.AIFLOW_WHEEL_PATH` 为受信任包规格、`https://` wheel URL 或位于 PR 检出目录之外的绝对 `.whl`/`.tar.gz` 路径（未配置时从 `$RUNNER_TEMP` 回退安装索引包 `"aiflow"`）。
   - **两干净 Job（Job 1 与 Job 3）统一的 `AIFLOW_WHEEL_PATH` 校验规则（`S-06`）**：
     - 显式绑定 `env: AIFLOW_WHEEL_PATH: ${{ vars.AIFLOW_WHEEL_PATH }}` 与 `WORKSPACE_ROOT: ${{ github.workspace }}`；
     - 空/未设回退 `"aiflow"`；拒绝任意空白字符、`-` 开头标志或含 `file:`（大小写不敏感）；
     - 允许 `https://...` URL，以及不以 `.whl`/`.tar.gz`/`.zip` 结尾的纯 PEP 508 包规格（`^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._,-]+\])?([=<>!~]=?[A-Za-z0-9._*+-]+(,[=<>!~]=?[A-Za-z0-9._*+-]+)*)?$`）；
     - 其余本地路径必须为绝对路径，经 `Path(raw).resolve(strict=True)` 解析全部符号链接/别名后必须是已存在的常规 `.whl`/`.tar.gz` 文件，且必须满足 `not resolved.is_relative_to(Path(os.environ["WORKSPACE_ROOT"]).resolve())`；
     - 在 `$RUNNER_TEMP/aiflow-venv` 创建隔离虚拟环境，从 `cd "$RUNNER_TEMP"` 执行 `"$venv_dir/bin/python" -I -m pip install -- "$spec"`，并向 `$GITHUB_OUTPUT` 写入 `spec=$spec` 与 `python=$venv_dir/bin/python`。
   - **任务解析与 `AI_FLOW_TASK_ID` 覆盖规则矩阵（`RF-006`、`RF-013`、`RF-024`）**：
     - 经 `git merge-base --all "$BASE_SHA" "$HEAD_SHA"` 强制唯一 40 位 `fork_sha`（0 个或 `>=2` 个 merge base 均失败）；
     - 读取 `git diff --no-renames --ignore-submodules=none --name-only -z "$fork_sha" "$HEAD_SHA" -- .ai/tasks/` 的 NUL 分隔 UTF-8 路径：拒绝任何含字面反斜杠 `\` 的路径，拒绝任何长度 `<3` 或第 3 段不匹配 `^TASK-[0-9]{4,}$` 的 `.ai/tasks/` 路径，去重排序得到 `found`；
     - 当 `AI_FLOW_TASK_ID` 未设置或为空白时：`len(found) == 1` 则选中 `found[0]`；`len(found) == 0` 或 `len(found) >= 2`（含跨任务重命名）一律拒绝；
     - 当 `AI_FLOW_TASK_ID` 非空（去首尾空白得 `explicit`）时：必须匹配 `^TASK-[0-9]{4,}$`（否则拒绝如 `TASK-ABC`、`TASK-1`、含空白/路径字符）；若 `found` 为空或 `set(found) == {explicit}` 则选中 `explicit`；若 `found` 非空且 `set(found) != {explicit}`（如 PR 改动了其他任务或跨任务重命名）一律拒绝。
   - **Job 1 `ai-flow-preflight`**（独立干净 VM，零 PR 代码安装；**所有可信 Python 调用——包括引导校验、`venv`/`pip`、任务解析器、`status` 与 JSON 提取、`validate`、`--reject-other-paths` 与 `--implementation-range`——均强制使用 `-I` 隔离模式**，`RF-027`）：
     - 显式声明作业输出 `outputs`（`RF-020`、`RF-022`）：
       - `task_id: ${{ steps.task.outputs.task_id }}`
       - `task_state: ${{ steps.task.outputs.task_state }}`
       - `aiflow_spec: ${{ steps.verifier.outputs.spec }}`
     - 步骤与精确 `env:` 绑定：
       1. `actions/checkout@v7`（`fetch-depth: 0`、`ref: ${{ github.event.pull_request.head.sha }}`）
       2. `actions/setup-python@v7`（`python-version: "3.11"`）
       3. `Install trusted aiflow verifier`（`id: verifier`，`env`: `AIFLOW_WHEEL_PATH: ${{ vars.AIFLOW_WHEEL_PATH }}`、`WORKSPACE_ROOT: ${{ github.workspace }}`；全程使用 `python -I` 与 `"$venv_dir/bin/python" -I`）
       4. `Resolve task and attach PR head branch`（`id: task`，`env`: `AI_FLOW_TASK_ID: ${{ vars.AI_FLOW_TASK_ID }}`、`AIFLOW_PYTHON: ${{ steps.verifier.outputs.python }}`、`BASE_SHA: ${{ github.event.pull_request.base.sha }}`、`HEAD_SHA: ${{ github.event.pull_request.head.sha }}`、`PR_HEAD_REF: ${{ github.head_ref }}`；任务解析、`aiflow status` 与 JSON 提取均使用 `"$AIFLOW_PYTHON" -I`）
       5. `Validate task artifacts`（`env`: `AIFLOW_PYTHON: ${{ steps.verifier.outputs.python }}`、`TASK_ID: ${{ steps.task.outputs.task_id }}`；执行 `"$AIFLOW_PYTHON" -I -m aiflow validate "$TASK_ID"`）
       6. `Verify post-merge task closeout`（`if: steps.task.outputs.task_state == 'MERGED'`，`env`: `AIFLOW_PYTHON: ${{ steps.verifier.outputs.python }}`、`BASE_SHA: ${{ github.event.pull_request.base.sha }}`、`HEAD_SHA: ${{ github.event.pull_request.head.sha }}`、`TASK_ID: ${{ steps.task.outputs.task_id }}`，执行 `"$AIFLOW_PYTHON" -I -m aiflow.closeout_check ... --reject-other-paths`）
       7. `Verify PR implementation range`（`if: steps.task.outputs.task_state != 'MERGED'`，`env`: `AIFLOW_PYTHON: ${{ steps.verifier.outputs.python }}`、`BASE_SHA: ${{ github.event.pull_request.base.sha }}`、`HEAD_SHA: ${{ github.event.pull_request.head.sha }}`、`TASK_ID: ${{ steps.task.outputs.task_id }}`，执行 `"$AIFLOW_PYTHON" -I -m aiflow.closeout_check --implementation-range ...`，`RF-022`、`S-07`）
   - **Job 2 `ai-flow-verify`**（`needs: ai-flow-preflight`，`if: needs.ai-flow-preflight.outputs.task_state != 'MERGED'`，独立执行 VM）：
     - 步骤与精确 `env:` 绑定：
       1. `actions/checkout@v7`（`fetch-depth: 0`、`ref: ${{ github.event.pull_request.head.sha }}`）
       2. `actions/setup-python@v7`（`python-version: "3.11"`）
       3. `Attach PR head branch`（`env`: `HEAD_SHA: ${{ github.event.pull_request.head.sha }}`、`PR_HEAD_REF: ${{ github.head_ref }}`，`RF-015`）
       4. `Install target repository dependencies`（`env`: `AIFLOW_INSTALL_SPEC: ${{ needs.ai-flow-preflight.outputs.aiflow_spec }}`，确保即使 `vars.AIFLOW_WHEEL_PATH` 未设置也由 Job 1 已校验输出回退为 `"aiflow"` 而非空串，并在 `(cd "$RUNNER_TEMP" && python -m pip install -- "$AIFLOW_INSTALL_SPEC")` 中安装，`RF-020`）
       5. `Run portable CI verification`（`env`: `TASK_ID: ${{ needs.ai-flow-preflight.outputs.task_id }}`、`TMPDIR: ${{ runner.temp }}`，显式 `mkdir -p "$RUNNER_TEMP/aiflow"` 并运行 `python -I -m aiflow verify "$TASK_ID" --ci --ci-run-dir "$RUNNER_TEMP/aiflow" --output "$RUNNER_TEMP/aiflow/evidence.json"`，`RF-011`、`S-07`）
       6. `Upload CI verification evidence`（`actions/upload-artifact@v4`，`name: aiflow-ci-evidence`，`path: ${{ runner.temp }}/aiflow/evidence.json`，`if-no-files-found: error`，`retention-days: 1`）
   - **Job 3 `ai-flow-gate`**（`needs: [ai-flow-preflight, ai-flow-verify]`，`if: always()`，独立干净 VM，零 PR 代码安装；所有 Python 调用均强制使用 `-I` 隔离模式，`RF-027`）：
     - 步骤与精确 `env:` 绑定：
       1. `Enforce upstream job verdicts`（`env`: `PREFLIGHT_RESULT: ${{ needs.ai-flow-preflight.result }}`、`VERIFY_RESULT: ${{ needs.ai-flow-verify.result }}`、`TASK_STATE: ${{ needs.ai-flow-preflight.outputs.task_state }}`；**精确通过真值表（`RF-028`）**：① `PREFLIGHT_RESULT` 在任何情况下都必须严格等于 `"success"`（拒绝 `failure`/`cancelled`/`skipped`/空值/未知值）；② `TASK_STATE` 必须非空；③ 当 `TASK_STATE == "MERGED"` 时，`VERIFY_RESULT` 必须严格等于 `"skipped"`（拒绝 `failure`/`cancelled`/`success`/空值/未知值）；④ 当 `TASK_STATE != "MERGED"` 时，`VERIFY_RESULT` 必须严格等于 `"success"`（拒绝 `skipped`/`failure`/`cancelled`/空值/未知值））
       2. 以下全部步骤均加条件 `if: needs.ai-flow-preflight.outputs.task_state != 'MERGED'`：
          - `actions/checkout@v7`（`fetch-depth: 0`、`ref: ${{ github.event.pull_request.head.sha }}`）
          - `actions/setup-python@v7`（`python-version: "3.11"`）
          - `Attach PR head branch`（`env`: `HEAD_SHA: ${{ github.event.pull_request.head.sha }}`、`PR_HEAD_REF: ${{ github.head_ref }}`，`RF-015`）
          - `Install trusted aiflow verifier`（`id: verifier`，`env`: `AIFLOW_WHEEL_PATH: ${{ vars.AIFLOW_WHEEL_PATH }}`、`WORKSPACE_ROOT: ${{ github.workspace }}`，`S-06`）
          - `Download CI verification evidence`（`actions/download-artifact@v4`，`name: aiflow-ci-evidence`，`path: ${{ runner.temp }}/aiflow-artifact`）
          - `Evaluate AI Flow merge gate`（`env`: `AIFLOW_PYTHON: ${{ steps.verifier.outputs.python }}`、`TASK_ID: ${{ needs.ai-flow-preflight.outputs.task_id }}`，`RF-022`）：检验 `$ev` 为常规非符号链接文件，先运行 `"$AIFLOW_PYTHON" -I -m aiflow.closeout_check --verify-evidence --task "$TASK_ID" --evidence "$ev"`，再运行 `"$AIFLOW_PYTHON" -I -m aiflow gate "$TASK_ID" --evidence "$ev" --format json`。

## 范围

严格限定于以下 6 个 `allowed_scope` 文件（及追加式任务账本 `.ai/tasks/TASK-0227/**`）：

1. `src/aiflow/closeout_check.py`：
   - 导入 `COMMIT_PATTERN`（`aiflow.task_service`）、`parse_decision_units`（`aiflow.decision_units`）、`load_policy_bundle`（`aiflow.policy`）、`route_task`（`aiflow.routing`）、`assess_governance_only_scope` / `assess_scope`（`aiflow.scope`）、`read_task_json`（`aiflow.storage`）、`VerificationContext` / `parse_verification_plan`（`aiflow.verification`）与 `verification_for_task`（`aiflow.verification_level`）。
   - **保留既有 `_load_task(root, rev, d)` 原样不变**，仅供默认 `verify_closeout(..., reject_other_paths=False)` 与 `verify_retained` 使用（`RF-018`、`RF-025`）。
   - 新增 `_parse_task_yaml_strict(raw: bytes, label: str)`（显式 UTF-8 解码 + `yaml.safe_load` + `require_valid_contract("task", task)`，捕获 `(yaml.YAMLError, AiflowError, UnicodeDecodeError, AttributeError, KeyError, TypeError, IndexError, OverflowError, RecursionError, Unresolvable)` 统一抛出 `ValueError`，`RF-007`、`RF-012`、`RF-017`、`RF-023`、`RF-029`、`S-05`）、`_load_task_strict`、`_load_worktree_task_strict`、`_parse_nul_paths`（`RF-010`）、`_merge_bases`（`RF-002`）、`_diff_paths`（`RF-003`）与 `_is_ancestor`。
   - 扩展 `verify_closeout(root, base, head, task_id, *, reject_other_paths: bool = False)`：`False` 保持既有 `--name-only` 与 `_load_task` 逻辑不变；`True` 强制唯一 merge base、`--ignore-submodules=none`、拒绝字面反斜杠、拒绝任务外路径并使用 `_load_task_strict`（同时将 `Unresolvable` 等 schema 解析失败归一为 `ValueError`，`RF-029`）。
   - 新增 `verify_implementation_range(root, base, head, task_id)`：全程包裹在 `with schema_directory_context(root / SCHEMA_RELATIVE_DIRECTORY):`（`S-08`）内，完成 `_load_task_strict`、仓库归属、`isinstance(..., str)` 校验 `base_commit`/`subject_commit` 与祖先链、双唯一 merge base、前置 diff 为空、`committed` `assess_scope(..., cache_patterns=())`、AUTO 路由未完成单元并集 `assess_scope(..., cache_patterns=())`（`RF-016`、`S-01`）、`attestation` `assess_governance_only_scope`（`RF-008`）以及 `pr_changed <= committed | attestation`（`RF-001`），将 `AiflowError` 与 `Unresolvable` 均归一为 `ValueError`（`RF-029`）。
   - 新增 `verify_ci_evidence(root: Path, task_id: str, evidence_path: Path) -> None`：包裹在 `with schema_directory_context(root / SCHEMA_RELATIVE_DIRECTORY):` 内，校验非符号链接常规文件、UTF-8 JSON 与 `evidence` 契约、`task["task_id"] == cls["task_id"] == ev["task_id"] == task_id`（`S-04`）、`mode == "ci"`、`conclusion == "passed"`、`task_verif = verification_for_task(task, policy)` 且 `not task_verif.blocking_reasons`（`RF-021`）、`expected_level == task_verif.verification_level == ev["verification_level"]`，调用 `parse_verification_plan(..., tool_available=lambda _argv: True)` 推导权威计划检查并校验 `plan.valid and not plan.blocking_reasons`（`S-02`；将 `parse_verification_plan` 与 schema 解析抛出的 `AiflowError`/`Unresolvable`/`IndexError`/`KeyError`/`TypeError` 均归一为 `ValueError`，`RF-029`），校验 `ev["checks"]` 无重复、集合与 `required` 标志完全匹配、必需检查均为 `passed` 且所有 `passed` 检查均满足 `exit_code == 0` 与 `timed_out is False`（`S-03`）。
   - 扩展 `main(argv: Sequence[str] | None = None) -> int`（`S-09`）：`--retained`、`--implementation-range`、`--verify-evidence`、`--reject-other-paths` 均声明为普通布尔参数，在 `try:` 内统一校验所有模式冲突与参数配对，一律抛出 `ValueError` 并返回退出码 `1`（保留 `--help` 返回 `0`）。
2. `src/aiflow/initialization_manage.py`：
   - 以原始三引号 `EXTERNAL_PYTHON_CI_BODY = r"""..."""` 实现上述 3-Job 架构（含内嵌 `# Trust prerequisites` 注释、Job 1 `outputs: {task_id, task_state, aiflow_spec}`、Job 1/Job 3 `AIFLOW_WHEEL_PATH` 校验器、Job 2 `AIFLOW_INSTALL_SPEC` 绑定、Job 2/Job 3 全历史检出与 `Attach PR head branch`、Job 2 `TMPDIR: ${{ runner.temp }}` + `mkdir -p "$RUNNER_TEMP/aiflow"`、Job 3 `Enforce upstream job verdicts` + `--verify-evidence` + `gate`），保持 `external-python-ci-v1` 托管头格式不变。
3. `examples/adoption/external-python-ci.yml`：
   - 非注释 YAML 主体（自 `name: ai-flow-python-gate` 起）与 `EXTERNAL_PYTHON_CI_BODY` 逐字节完全一致，并同步更新顶部导言注释。
4. `tests/unit/test_verify_closeout.py`：
   - 分别测试默认 `verify_closeout(..., reject_other_paths=False)`、`verify_retained` 与严格 `reject_other_paths=True`（含 `CHANGELOG.md`、UTF-16 `task.yaml`、`ignore=all` gitlink，`RF-018`、`RF-025`）。
   - 覆盖 `RF-001`、`RF-002`（criss-cross 双 merge base）、`RF-003` + `RF-008`（`ignore=all` gitlink 在收尾/前置/`tbase..subj` 越界/`subj..head` 提交后均拦截且普通 `git diff` 漏报）、`RF-010`（字面反斜杠原始 NUL 字节）、`RF-016` + `S-01`（AUTO 单元作用域拦截常规与缓存命名如 `vendor/third.pyc` gitlink，并放行被单元范围覆盖的路径）、`S-08`（从 `root` 外部 cwd 调用 `verify_implementation_range`）。
   - 独立断言 Python API (`pytest.raises(ValueError)`) 与 CLI (`returncode == 1` 且无 `Traceback`)：`RF-007`/`RF-012`/`RF-017`/`RF-023`/`RF-029`/`S-05`（UTF-16、损坏 YAML、`!!timestamp null`、`!!bool no_such_value`、`!!int ''`、`!!float _`、`goal: "\UFFFFFFFF"`、600 层嵌套序列、`base_commit: null`/非十六进制、`subject_commit: null`、缺失 `decision-unit.schema.json` 触发 `Unresolvable`、以及 `unit_tests` 命令仅含 `["{python}"]` 触发 `parse_verification_plan` `IndexError`）。
   - 独立覆盖 `verify_ci_evidence`（`RF-014`、`RF-021`、`S-02`、`S-03`、`S-04`）：完整 V1 通过；缺失检查（1/10）、重复 `check_id`、`ev.task_id` 不匹配、`cls.task_id` 单独不匹配、策略删减 `diff_coverage`、策略将 `contract` 设为 `required: false` 触发 `verification_for_task.blocking_reasons`、`diff_coverage` 设 `required: false`、`passed` 检查附带 `exit_code: 1` / `exit_code: None` / `timed_out: True`、`mode != "ci"`、`conclusion != "passed"`、符号链接 `evidence.json` 均拒绝。
   - 覆盖 `S-09`：子进程断言每一组冲突模式对均返回退出码 `1`，且 `--help` 返回 `0`。
5. `tests/unit/test_initialization_manage.py`：
   - 完整断言 3-Job 结构、内嵌 `# Trust prerequisites` 注释、Job 1 `outputs`（`task_id`/`task_state`/`aiflow_spec`）、精确步骤顺序、`needs`、互斥 `if:`、全部精确 `env:` 绑定（含 Job 1 range、Job 2 `AIFLOW_INSTALL_SPEC` 与 `TMPDIR: ${{ runner.temp }}`、Job 3 `AIFLOW_PYTHON`/`TASK_ID`，`RF-020`、`RF-022`、`S-07`）、`fetch-depth: 0`、Job 2 & Job 3 `Attach PR head branch`、`mkdir -p "$RUNNER_TEMP/aiflow"`、产物上传/下载、`--verify-evidence` 先于 `gate`、`-I`、`merge-base --all`、`--no-renames`、`--ignore-submodules=none`、`-z`、`^TASK-[0-9]{4,}$`。
   - 实测提取的 `AIFLOW_WHEEL_PATH` 校验器（含未设置回退 `"aiflow"`、配置外部 `.whl`、以及拒绝指向 `WORKSPACE_ROOT` 的外部符号链接别名，`RF-020`、`S-06`）、Job 2 渲染安装参数（分别测试配置源与未配置回退 `"aiflow"`）、NUL 分隔任务解析器（含嵌入换行符、字面反斜杠、`TASK-ABC`、`TASK-1`、跨任务重命名、0/多候选、合法/畸形/冲突 `AI_FLOW_TASK_ID`）、`Enforce upstream job verdicts` 守卫脚本（验证 `(success, skipped, MERGED)` 与 `(success, success, APPROVED_FOR_MERGE)` 双成功路径并拒绝 failed/cancelled/skipped-on-non-MERGED/missing/unexpected，`RF-028`）、完整渲染 Bash `Resolve task and attach PR head branch` 步骤（覆盖非 ASCII 路径、换行符路径及在 PR 检出根目录放置同名 `aiflow/` 诱饵包验证 `-I` 隔离生效，`RF-024`、`RF-027`）及 `RF-009` 隔离回归。
6. `tests/integration/test_external_python_verify.py`：
   - 在 `test_built_wheel_external_repo_ci_list_and_closeout` 中验证 `--implementation-range`、`--reject-other-paths`，并在两个独立 detached-HEAD 检出副本上以无关初始 `TEMP`/`TMP`/`TMPDIR` 环境变量端到端执行渲染后的 Job 2（`Attach PR head branch` + 干净空 `$RUNNER_TEMP` 下的 `Run portable CI verification`）与 Job 3（`Attach PR head branch` + `--verify-evidence` + `aiflow gate`）（`RF-011`、`RF-015`、`S-07`）。

## 非目标

- 不修改本仓 `.github/workflows/ai-quality-gate.yml`、`tools/ci/resolve_task.py`、`tools/ci/verify_closeout.py`、`.ai/policy/*`、`AGENTS.md` 或任何历史任务账本。
- 不改变 `verify_closeout(..., reject_other_paths=False)` 与 `verify_retained` 的默认行为，也不改变 `external-python-ci-v1` 托管文件头格式。
- 不在本任务中配置远端仓库 Rulesets/分支保护，也不处理任务 B。

## 验收条件

1. 聚焦测试 `uv run --locked python -m pytest tests/unit/test_verify_closeout.py tests/unit/test_initialization_manage.py tests/integration/test_external_python_verify.py tests/integration/test_doc_hygiene.py -q` 全部通过。
2. `uv run --locked ruff check .`、`uv run --locked ruff format --check .`、`uv run --locked mypy`、`git diff --check` 全部通过。
3. 完整 V1 校验 `uv run --locked python -m aiflow verify TASK-0227 --actor implementer`（10/10 必需检查，含全量测试、`>=85%` 总/分支覆盖率、`>=90%` diff 覆盖率）全部通过。
4. 独立设计与实现评审均为 `APPROVE`（0 open critical/high findings），本地 `uv run --locked python -m aiflow gate TASK-0227 --format json` 返回 `"passed": true`。

## 禁止动作

- 禁止修改 `allowed_scope` 之外的任何文件或历史任务账本。
- 禁止调用外部付费 API（`paid_external_call`）、弱化 CI 门禁、跳过独立评审、推送 tag 或直接推送 `main`。

## 错误行为

- 严格加载与计划解析路径（`_parse_task_yaml_strict`、`verify_closeout(..., reject_other_paths=True)`、`verify_implementation_range`、`verify_ci_evidence`）在 `task.yaml` 缺失、非 UTF-8（含 UTF-16）、YAML 语法/标签构造/溢出/递归异常、schema 解析异常（`Unresolvable`）、`parse_verification_plan` 解析异常（`IndexError`/`KeyError`/`TypeError`/`AiflowError`）或契约不合法时必须统一抛出 `ValueError`（CLI 返回 `1` 且无未捕获 `Traceback`）。
- `verify_closeout(..., reject_other_paths=True)`、`verify_implementation_range` 与 `verify_ci_evidence` 在任意前置条件、范围、验证决策阻断、计划、证据或参数组合不合法时必须 fail-closed 抛出 `ValueError`（CLI 统一返回退出码 `1`，包括全部冲突模式组合，`--help` 保持退出码 `0`）。

## 回滚

- 本任务仅限分支 `codex/external-ci-pr-scope-hardening` 内 6 个文件，无持久化 schema 破坏性变更。
- 合入前可直接丢弃分支或 `git revert`；合入 `main` 后可通过单个 `git revert -m 1 <merge_commit>` 完整恢复。
