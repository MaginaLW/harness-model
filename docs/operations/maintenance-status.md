# 维护收尾与待办

## 当前状态

**当前方向：仓库维护。** 规则以 [AGENTS.md](../../AGENTS.md) 为唯一权威，操作流程见[低干预工作方式](low-intervention.md)。入口治理与已授权维护收口已完成；Stage B、旧 mutation 加固、真实评分、自动审核、Desktop 附着、G 影子验收及 Phase 3/4 继续暂停（维护交付不自动解除暂停或降低门禁）。

### 版本与用途

| 对象 | 固定版本与状态 | 边界与说明 |
|---|---|---|
| 主线与发布基线 | `0.5.1`（[v0.5.1 Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.5.1)，`TASK-0211` [PR #280](https://github.com/MaginaLW/harness-model/pull/280) `e69222b3` / [PR #281](https://github.com/MaginaLW/harness-model/pull/281) `087ebb53` / [PR #282](https://github.com/MaginaLW/harness-model/pull/282) `22c0d5f5`，tag `dd2d5dc1`，附带 wheel/sdist/`SHA256SUMS.txt` 并完成隔离 `v0.5.0 -> v0.5.1` wheel 升级演练；历史发布见 [v0.5.0 Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.5.0)、[v0.4.0 Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.4.0)），active Policy `2.6.0`；`TASK-0209`（[PR #273](https://github.com/MaginaLW/harness-model/pull/273) / [PR #274](https://github.com/MaginaLW/harness-model/pull/274)，原 Draft [PR #272](https://github.com/MaginaLW/harness-model/pull/272) 已关闭）已合入 80.5% 仓库精简与 fail-closed 任务删除路由；`TASK-0210`（[PR #276](https://github.com/MaginaLW/harness-model/pull/276) / [PR #277](https://github.com/MaginaLW/harness-model/pull/277)）恢复锚点原件与[阶段二验收报告](../implementation/phase-02-acceptance-report.md)，补齐对称纯增恢复路由及实仓 `aiflow list`/全锚点 `validate`/文档链接防回归门禁，并由 [PR #278](https://github.com/MaginaLW/harness-model/pull/278) 补齐阶段二历史文档归档注记。 | 完整历史账本与收口归档永久保存于不可变 Git 标签 `archive/pre-slim-80-b2eebdbf`。 |
| 普通安装本地 Node V2 | `agent-bridge-node@2` / Policy `3.2.0` 已合入 `main`（[PR #147](https://github.com/MaginaLW/harness-model/pull/147)、[PR #148](https://github.com/MaginaLW/harness-model/pull/148)）。 | 目标 Node CI、combined Gate 与真实 `agent-bridge` 接入仍待验收；原候选 [PR #150](https://github.com/MaginaLW/harness-model/pull/150) 已按 A01-2 未合并关闭。 |
| 历史收尾与暂停线 | `agent-bridge` Stage B 探针 5 失败后封账停止；PR #194/#197/#186 等原候选已关闭；`TASK-0209` 已在主线清理未引用的历史 `.ai/tasks/TASK-*` 目录并保留锚点任务（`TASK-0001`/`TASK-0025`/`TASK-0028`、`TASK-0209`、`TASK-0210`、`TASK-0211`），本机 `Logs-only` 残留目录已核清归零（`logs_only_tasks: []`，独有本地 `MUTRUN`/`action-launch` 原件经 SHA-256 校验迁入 `.local/evidence/`）。 | 保留远端/本机锚点、`codex/repo-slim-80` 与 `archive/pre-slim-80-b2eebdbf` 不动；按需用 `aiflow list --state` 过滤。 |

## 剩余缺口与推进条件

- **Phase 1/2 能力已交付**：确定性分流、版本绑定证据、结构化审核、V2、独立 Verifier、required CI、`aiflow list`、`aiflow advise`、跨仓 `init install`/`upgrade`/`uninstall`/`render-python-policy`、`aiflow.coverage_check` 与 `aiflow.closeout_check` 已合入 `main`。
- **仍缺条件与暂停项**：
  - **签发与受保护回放**：`TASK-0188` 离线回放与生产签发继续 `HOLD`（恢复须更新 [verify_private_replay_receipt.py](../../tools/ci/verify_private_replay_receipt.py) 锁定的 Policy blob 摘要——当前主线 `98adcb4e...` 与原锁 `ec1511b2...` 已有漂移——并在 [private-replay-receipt.yml](../../.github/workflows/private-replay-receipt.yml) 登记签发人与专用 App）。
  - **真实观察与宿主接入**：缺自然任务独立裁定真值、人时/费用来源与 Desktop 受支持通道（[issue #55904](https://github.com/openai/codex/issues/55904)）；`T0/T1` 未设置。
  - **Phase 3/4 与旧加固**：Phase 3 仍为 `not_started`；Stage B、旧 mutation 加固与条件性能力（详见[两条路线](sdk-and-engine-plan.md)）恢复须由项目所有者明确目标、基线、风险与授权。
