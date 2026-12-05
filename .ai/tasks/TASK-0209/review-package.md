# TASK-0209 Review Package (Round 2)

## 审核目标

对 `TASK-0209` 在分支 `codex/repo-slim-80-governed`（`subject_commit: bd0aaf2e7504c6dcd29e0ae1d0f91d84d6c4d52b`，`base_commit: b2eebdbfe09837961a5c7c60ac99fad73883d5a6`）上的第二轮实现与 V2 预审证据进行独立实现审核（`REV-0003`）：

1. 确认在首轮 `c9b34e4cf720ebb878cbee1647b110fa5a351770` 与收紧上下文 commit `934b5d5b31a15235f5b24c69f2af95b24ea71e06` 基础上，仅针对 PR #273 Linux CI 暴露的 `tests/unit/test_mutation_runner.py:215` 替换回执 inode 复用问题作出 1 行测试修复，无任何 9 项 `allowed_scope` 之外的改动，5 个 `REVIEWED_INPUT_SHA256` 锚点文件及 `.github/**`、`.ai/policy/**`、`.ai/schemas/**`、`pyproject.toml`、`uv.lock` 均保持未修改。
2. 确认 `tools/ci/resolve_task.py` 的失效封闭任务删除路由修复及 `tests/integration/test_github_workflow.py` 新增回归测试保持不变且完整有效。
3. 确认独立验证者第二轮产出的 `evidence.json`（14/14 检查通过、5/5 `MUT-V2-001..005` `killed`）及拟随账本跟踪的 7 份 Round-2 V2 JSON 不含本机路径、用户名、主机名或凭据。

## 背景

在首轮交付推送至 PR #273 后，`ubuntu-latest` CI 的 `Resolve PR governance`、`Attach exact PR head branch` 与 `Validate contracts` 均通过，`Verify and Gate` 运行完整 pytest 时 `1164 passed, 33 skipped`，仅 `tests/unit/test_mutation_runner.py::test_runner_authorization_and_tampering` 失败（`MUTATION_EVIDENCE_BINDING_STALE` != `MUTATION_ACTION_REQUIRED`）。原因是 `3d595b82` 重构时在 `case == "replaced"` 分支使用 `a2.receipt_path.unlink()` 后紧接着 `write_text(...)`，Linux `tmpfs`/`ext4` 可立即复用已释放的 inode（`st_ino`），使 `_consume_runner_authorization` 中的 `(st.st_dev, st.st_ino)` 校验穿透至 `_validate_authoritative_runner_launch`。本轮按协调者批准执行 1 行修复，将 `unlink()` 恢复为 `b2eebdbf` 原有的 `.replace(a2.receipt_path.with_suffix(".original"))` 以保持原 inode 占用，并完成第二轮独立 V2 正式验证。

## 代码地图

- `tests/unit/test_mutation_runner.py`（较 `934b5d5b` 仅修改第 215 行 `+1/-1`）：
  - `test_runner_authorization_and_tampering` 中 `elif case == "replaced":` 将 `a2.receipt_path.unlink()` 改为 `a2.receipt_path.replace(a2.receipt_path.with_suffix(".original"))`，随后 `a2.receipt_path.write_text("# forged\n", encoding="utf-8")`。
- `tools/ci/resolve_task.py` 与 `tests/integration/test_github_workflow.py`（较 `c9b34e4c` 保持不变）：
  - `_git_path_statuses`、`_scope_covers`、`classify_pr` 任务删除失效封闭路由及 17 个集成测试。
- `subject_commit`（`bd0aaf2e7504c6dcd29e0ae1d0f91d84d6c4d52b`）受跟踪全仓行数为 `89,184`（`<= 91,587`）；第二轮最终提交前将对新生成的两份上下文 JSON 执行规范单行化以持续保持全仓 `<= 91,587`。

## 语义变更

- **测试确定性加固（无生产代码语义变更）**：`tests/unit/test_mutation_runner.py` 不属于 5 个 `REVIEWED_INPUT_SHA256` 锚点文件，且本次仅把第 215 行的文件替换方式改回 `main`（`b2eebdbf`）既有的 `.replace(...original)` 语义，使被替换的伪造回执在 Linux 与 Windows 下都必定获得全新 inode，避免同一目录内 `unlink`+`create` 触发 inode 复用竞态；`_consume_runner_authorization` 生产代码逻辑未作任何修改。
- **既有治理语义保持**：`tools/ci/resolve_task.py` 与 `src/aiflow/**` 自 `c9b34e4c` 起零改动。

## 风险

1. **第二轮产物与首轮记录共存的审计清晰度**：保留首轮 `action-v2-targeted-mutation-01.json`、`REV-0001`/`REV-0002` 及 `MUTRUN-20261205T031425Z-66f3c80c9fb693d0` 原件不动，第二轮以追加式写入 `action-v2-targeted-mutation-02.json`、`REV-0003` 及 `MUTRUN-20261205T041917Z-81f209623cd7bda8`。
2. **上下文 JSON 行数膨胀**：提交第二轮账本前按既定规范对新生成的 `review-contexts/<new>.json` 与 `verifier-contexts/b353b0b5f723f64987c801b530efa142d8cb1a24a9942e178cdc10d50f331841.json` 压缩为单行 UTF-8 LF JSON（`json.loads(new) == json.loads(old)`），保持总行数 `<= 91,587`。
3. **本机隐私路径或无关日志入库**：仅 `git add -f` 第二轮授权的 7 份 V2 JSON（`logs/action-launch-ae4d3ac10ee317dee6ef0f3fb32aa25ab571910726506e923806ad71c4cf4b3e.json`、`logs/MUTRUN-20261205T041917Z-81f209623cd7bda8/targeted-mutation/evidence.json` 及 `logs/MUTRUN-20261205T041917Z-81f209623cd7bda8/targeted-mutation/logs/MUT-V2-001..005.json`），绝不纳入 `logs/run-*/`、`action-consumption.lock` 或 `.coverage`。

## 证据

- **已验证结果（Round 2，`subject_commit: bd0aaf2e7504c6dcd29e0ae1d0f91d84d6c4d52b`，`actor: independent-verifier`）**：
  - `uv run --locked python -m aiflow verify TASK-0209 --actor independent-verifier` -> 退出码 0，状态 `WAITING_FOR_FINAL_REVIEW`，`schema_version: "2.0"`，`verification_level: "V2"`，`phase: "pre_implementation_review"`，`conclusion: "passed"`，`14/14` 项检查 `passed`，`unverified_scenarios: []`。
  - 全量 pytest：`1191 passed, 7 skipped in 1302.00s`；定向 `tests/unit/test_mutation_runner.py` 25 passed。
  - 覆盖率：核心分支覆盖率 `85.12%`（`3747/4402`，>= 85%），核心行覆盖率 `93.85%`（`13741/14641`），综合 `92%`；Diff Coverage `95%`（`8002` 行中仅 `324` 行缺失，>= 90%）。
  - 靶向变异（`MUTRUN-20261205T041917Z-81f209623cd7bda8`）：`5/5`（`MUT-V2-001`..`MUT-V2-005`）全部 `killed`；`mutation_evidence_sha256: 50ec7ef489aef6644dc151032683f8c091d90ac4a1dbff782cb55eb4a2fa3498`；`verification_snapshot_sha256: 3fe11a67555e3501dbc4533e2131970047dfad0fe1be3cca5aba43f38726e927`；`verifier_context_sha256: b353b0b5f723f64987c801b530efa142d8cb1a24a9942e178cdc10d50f331841`。
  - 静态与材料核验：`ruff check` / `ruff format --check`、`5/5 REVIEWED_INPUT_SHA256`、`subject_materials`（280 份，`cbf1f25856663ebcff764fb0f39c183d9428de6e4f12eb1acf2ad94101d07105`）CRLF 校验与 `loaded_engine_matches` 均为 `True`。
- **复现命令**：
  - `uv run --locked python -m aiflow verify TASK-0209 --actor independent-verifier`
  - `uv run --locked python -m pytest -q tests/unit/test_mutation_runner.py`
- **仍未验证的场景**：
  - 独立实现审核 `REV-0003`、`--finalize`、常设授权 `code` 批准、两份新上下文 JSON 单行化后的 `validate`/`scope`/`gate`/`resolve_task.py --route`、GitHub PR #273 `ubuntu-latest` `ai-quality-gate` 复跑及后续 closeout PR 收尾。

## 审核问题

1. `tests/unit/test_mutation_runner.py:215` 改为 `.replace(a2.receipt_path.with_suffix(".original"))` 是否准确消除了 Linux inode 复用竞态且未改变生产授权逻辑或 5 个 `REVIEWED_INPUT_SHA256` 锚点？
2. Round-2 `evidence.json`（14/14 通过、5/5 `MUT-V2-001..005` `killed`）、`MUTRUN-20261205T041917Z-81f209623cd7bda8` 日志与 `action-launch-ae4d3ac1...json` 是否满足零本机路径、零用户名/主机名、零凭据？
3. 本轮追加式记录是否保持了 `TASK-0209` 全链路可追溯性？

**交付边界五项自检结论**：
1. **目标与关键假设是否清楚**：是，针对 PR #273 Linux CI 实测失败根因执行最小 1 行测试修复并完成第二轮全量 V2 验证。
2. **是否已核实语言标准库与代码库既有复用机会**：是，直接恢复基线 `b2eebdbf` 已验证的 `Path.replace` 语义，无新增代码。
3. **各修改模块是否存在更简单的直接实现**：否，1 行改动已是最简方案。
4. **新增抽象、分支或配置项是否均有当前明确依据**：是，零新增抽象、分支或配置项。
5. **是否只触及了任务范围边界内的文件**：是，仅修改 `tests/unit/test_mutation_runner.py` 与 `.ai/tasks/TASK-0209/**`（均在 `allowed_scope` 内），`5/5 REVIEWED_INPUT_SHA256` 与受保护文件全部保持原样。（`S=1 / Q=0 / U=0 / H=1`：CI 失败按规则暂停上报并依批准执行第二轮修复。）

## 推荐结论

建议结论：**APPROVE**（`bd0aaf2e7504c6dcd29e0ae1d0f91d84d6c4d52b` 仅含 1 行精确测试修复，Round-2 V2 14/14 检查、覆盖率阈值及 5/5 靶向变异全部通过，无阻断性缺陷）。
