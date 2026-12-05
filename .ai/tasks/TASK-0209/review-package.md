# TASK-0209 Review Package

## 审核目标

对 `TASK-0209` 在分支 `codex/repo-slim-80-governed`（`subject_commit: c9b34e4cf720ebb878cbee1647b110fa5a351770`，`base_commit: b2eebdbfe09837961a5c7c60ac99fad73883d5a6`）上的实现与 V2 预审证据进行独立实现审核（`REV-0002`）：

1. 确认 80% 仓库瘦身候选（源于 `3d595b82740432032574bc5d326cbbeccee9f92d`）在 9 项授权范围边界内完整落地，全仓受跟踪总行数 `88,401 <= 91,587`（较基线 460,446 行缩减 `80.80%`），且 5 个 `REVIEWED_INPUT_SHA256` 锚点文件、`.github/**`、`.ai/policy/**`、`.ai/schemas/**`、`pyproject.toml`、`uv.lock` 均未修改。
2. 确认 `tools/ci/resolve_task.py` 的失效封闭（fail-closed）任务删除路由修复及 `tests/integration/test_github_workflow.py` 新增回归测试正确、无冗余抽象或范围外改动。
3. 确认独立验证者产出的 `evidence.json`（14/14 检查通过、5/5 `MUT-V2-001..005` `killed`）及 7 份拟纳入跟踪的 V2 变异/回执 JSON 不含本机路径、用户名、主机名或凭据。

## 背景

历史候选 `codex/repo-slim-80`（`3d595b82740432032574bc5d326cbbeccee9f92d`）已将仓库从 460,446 行裁减 80% 以上（清理历史 `.ai/tasks/TASK-*` 日志与冗余文档，保留 36 个锚点任务文件与 42 份核心文档），但在原 PR #272 上因 `tools/ci/resolve_task.py` 对 `.ai/tasks/TASK-*` 全量/部分删除直接调用 `_task_at_commit(root, head, tid)` 而阻塞在 `Resolve PR governance`。本任务 `TASK-0209` 在洁净基线 `b2eebdbfe09837961a5c7c60ac99fad73883d5a6` 上按 `REVIEW / V2` 流程重新交付该瘦身候选，并补充失效封闭的任务删除路由与集成回归测试，以在合并后替代并关闭 PR #272（同时保持 `codex/repo-slim-80` 与 `archive/pre-slim-80-b2eebdbf` 原封不动）。

## 代码地图

- `tools/ci/resolve_task.py`（较 `3d595b82` 净增 `+60/-7` 行；较 `b2eebdbf` 为 `204` 行变更）：
  - 新增 `_git_path_statuses(root, base, head)`：执行 `git diff --no-renames --name-status -z {base}...{head} --`，校验 NUL 分隔字段数为偶数且 `(status, path)` 均非空。
  - 新增 `_scope_covers(allowed, paths)`：要求 `allowed` 为非空字符串列表且不含 `"**"`（去除空白后也不得为 `"**"`），逐路径复用 `aiflow.scope.matches_scope` 校验并捕获 `ContractError` 返回 `False`。
  - 更新 `classify_pr(root, base, head, explicit=None)`：按 `tid` 分组 `.ai/tasks/(TASK-...)/` 变更；仅当 `all(st == "D" for st, _ in task_entries)` 时计入 `deleted_tasks` 与 `deleted_paths` 并跳过 `_task_at_commit`；将 `deleted_paths` 纳入 `needs_task`；拒绝 `selected in deleted_tasks`；当 `deleted_paths` 非空时强制 `selected is not None and selected in cands` 且 `_scope_covers(recs[selected].get("allowed_scope"), deleted_paths)`。`resolve_task_id` 与 `verify_implementation_range` 保持不变。
- `tests/integration/test_github_workflow.py`（较 `3d595b82` 新增 `+136/-1` 行）：
  - 新增 `_setup_deletion_repo`、 `test_task_deletion_routing_authorized_and_mixed`、`test_task_deletion_routing_fail_closed_cases` 与 `test_git_path_statuses_rejects_malformed_output`。
- 仓库瘦身内容（与 `3d595b82` 一致）：
  - 受跟踪文件数 `397`（`c9b34e4c` 含 `TASK-0209` 初始账本 7 文件，较 `3d595b82` 的 390 文件仅多 `TASK-0209`）；受跟踪总行数 `88,401`。

## 语义变更

- **失效封闭的任务删除路由**：原先 `classify_pr` 仅基于 `--name-only` 读取 `head` 处的 `task.yaml`，无法区分“全量/部分删除旧任务”与“缺失 `task.yaml` 的损坏分支”。改造后：
  - 纯 `"D"` 变更的任务（含整目录删除如 `TASK-0002` 与部分日志裁剪如 `TASK-0001`/`TASK-0025`/`TASK-0028`）进入 `deleted_tasks` 与 `deleted_paths`，不再误判为 `closeouts`/`retained`/`cands`。
  - 即使 `bootstrap_active=True`，只要存在 `deleted_paths`，`needs_task` 即为 `True`，必须存在唯一/显式指定的活跃实现候选 `selected in cands`，且 `selected` 的 `allowed_scope` 必须精确覆盖所有 `deleted_paths`（禁止通配符 `"**"` 与越界/非法模式）。
  - 混有 `"D"` 与 `"M"` 的任务变更仍走原有 `_task_at_commit` 分类，保持 closeout/retained 语义不变；在 `task_base` 之前发生的任务删除继续由 `verify_implementation_range` 阻断。
- **复用与边界核验**：`_scope_covers` 直接复用 `aiflow.scope.matches_scope` 与 `aiflow.errors.ContractError`，未重复实现 glob 匹配逻辑；容错与输入校验仅设于 Git CLI 输出解析（`_git_path_statuses`）及不可信 `allowed_scope` 配置边界（`_scope_covers`）；未新增开关标志位或多余抽象层。

## 风险

1. **大范围删除误伤核心契约文件**：已核验 5 个 `REVIEWED_INPUT_SHA256` 锚点文件及 `.ai/policy/**`、`.ai/schemas/**`、`pyproject.toml`、`uv.lock` 均与基线 `b2eebdbf` 一致，且完整测试与 5/5 靶向变异全部通过。
2. **显式任务绕过或前移删除**：已通过 `selected in deleted_tasks`、非候选 `APPROVED_FOR_MERGE` 拒绝及 `verify_implementation_range` 前置范围检查三重拦截，并有对应集成回归测试覆盖。
3. **本机隐私路径或无关日志入库**：后续仅随账本 `git add -f` 7 个授权 V2 JSON 文件（`logs/action-launch-31ac4e812007c236537fb6fdadbbdcb03602e81cce87e22dd19a3786f566c3c7.json`、`logs/MUTRUN-20261205T031425Z-66f3c80c9fb693d0/targeted-mutation/evidence.json` 及 `logs/MUTRUN-20261205T031425Z-66f3c80c9fb693d0/targeted-mutation/logs/MUT-V2-001..005.json`），不提交 `logs/run-*/`、`action-consumption.lock` 或 `.coverage`。

## 证据

- **已验证结果（`subject_commit: c9b34e4cf720ebb878cbee1647b110fa5a351770`，`actor: independent-verifier`）**：
  - `uv run --locked python -m aiflow verify TASK-0209 --actor independent-verifier` -> 退出码 0，状态 `WAITING_FOR_FINAL_REVIEW`，`schema_version: "2.0"`，`verification_level: "V2"`，`phase: "pre_implementation_review"`，`conclusion: "passed"`，`14/14` 项检查 `passed`，`unverified_scenarios: []`。
  - 全量 pytest：`1191 passed, 7 skipped in 1031.60s`。
  - 覆盖率：核心分支覆盖率 `85.12%`（`3747/4402`，>= 85%），核心行覆盖率 `93.85%`（`13741/14641`），综合 `92%`；Diff Coverage `95%`（`8002` 行中仅 `324` 行缺失，>= 90%）。
  - 靶向变异（`MUTRUN-20261205T031425Z-66f3c80c9fb693d0`）：`5/5`（`MUT-V2-001`..`MUT-V2-005`）全部 `killed`；`mutation_evidence_sha256: 815fd2d2cacc381ff18b610ffdc9ccb693f1d07440002880286d15918ce094db`；`verification_snapshot_sha256: 0f50a9399c821c3edc11c35644f824679d04b42f901180ebb98844405065c306`。
  - 静态与契约检查：`ruff check .`、`ruff format --check .`、`mypy`、`pytest -q tests/integration/test_github_workflow.py`（17 passed）、`5/5 REVIEWED_INPUT_SHA256`、`5/5 mutation_bytes AST`、`subject_materials` CRLF 校验与 `loaded_engine_matches` 全部通过；全仓受跟踪行数 `88,401 <= 91,587`。
- **复现命令**：
  - `uv run --locked python -m aiflow verify TASK-0209 --actor independent-verifier`
  - `uv run --locked python -m pytest -q tests/integration/test_github_workflow.py`
  - `uv run --locked ruff check . && uv run --locked ruff format --check . && uv run --locked mypy`
- **仍未验证的场景**：
  - 独立实现审核 `REV-0002`、`--finalize`、常设授权 `code` 批准、完整本地 CI 模拟（`resolve_task.py --route`、`aiflow validate`/`scope`/`gate`、`--ci` 模式及 `check_coverage.py`）、GitHub PR `ai-quality-gate` 与 closeout PR 收尾。

## 审核问题

1. `tools/ci/resolve_task.py` 对全量/部分任务删除的分组判定（`all(st == "D")`）、`needs_task` 纳入、`selected in deleted_tasks` 拒绝及 `_scope_covers` 校验是否严格失效封闭？
2. `tests/integration/test_github_workflow.py` 新增回归测试是否充分覆盖授权全量+部分删除、维护模式未授权删除、越界/`**`/非法 glob、混改 `D+M`、显式已删除/非候选任务以及 `task_base` 前置删除场景？
3. `evidence.json`、7 份拟公开 V2 JSON 及本审核包是否满足零本机路径、零用户名/主机名、零凭据且 5 个 `REVIEWED_INPUT_SHA256` 锚点文件保持未修改？

**交付边界五项自检结论**：
1. **目标与关键假设是否清楚**：是，基于 `b2eebdbf` 吸纳 `3d595b82` 瘦身候选并修复 `resolve_task.py` 任务删除路由，全部假设均以实测 Git 与 CLI 状态核验。
2. **是否已核实语言标准库与代码库既有复用机会**：是，`_scope_covers` 直接复用 `aiflow.scope.matches_scope` 与 `aiflow.errors.ContractError`，`-z` 解析沿用 `git_bytes` 与 `TASK_PATTERN`。
3. **各修改模块是否存在更简单的直接实现**：否，仅在 `tools/ci/resolve_task.py` 增加两个小辅助函数与 `classify_pr` 分支，保持 `resolve_task_id` 与 `verify_implementation_range` 原样。
4. **新增抽象、分支或配置项是否均有当前明确依据**：是，未新增任何配置项或多余抽象；新增分支均直接对应任务删除失效封闭契约与安全边界。
5. **是否只触及了任务范围边界内的文件**：是，全部变更严格位于 9 项 `allowed_scope` 内（`aiflow scope TASK-0209` 通过），`codex/repo-slim-80`、`archive/pre-slim-80-b2eebdbf`、`.github/**`、`.ai/policy/**`、`.ai/schemas/**`、`pyproject.toml`、`uv.lock` 及 5 项 `REVIEWED_INPUT_SHA256` 文件均未修改。（`S=0 / Q=0 / U=0 / H=1`：按授权完成 V2 全流程护栏。）

## 推荐结论

建议结论：**APPROVE**（`c9b34e4cf720ebb878cbee1647b110fa5a351770` 在 9 项授权范围内达成 >80% 仓库瘦身并完成失效封闭的任务删除路由与测试加固，V2 14/14 检查、覆盖率阈值与 5/5 靶向变异全部通过，无阻断性缺陷）。
