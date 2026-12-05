# AI 代码协同系统阶段一 MVP 实施目录

> 状态：已完成（Chapters 1–7 均已交付验收；完整逐任务历史清单保存于 Git 标签 `archive/pre-slim-80-b2eebdbf`）。

## 实施顺序与章节索引

| 顺序 | 章节 | 可审阅交付物 | 现行索引 / 记录 |
|---:|---|---|---|
| 1 | 工程基线与可执行契约 | `pyproject.toml`、`src/aiflow/` 骨架、`.ai/{schemas,policy,templates}`、`examples/scenarios/` | [阶段一验收矩阵](../../implementation/phase-01-acceptance-matrix.md) |
| 2 | 任务记录与状态核心 | `start/begin/status/close`、原子写与事件重放状态机 | [chapter-02](../../implementation/chapter-02-task-state.md) |
| 3 | 分流与验证等级引擎 | `classify`、表驱动 `AUTO/ASK/REVIEW/BLOCK`、`V0/V1` | [chapter-03](../../implementation/chapter-03-routing-verification.md) |
| 4 | 治理交互流程 | `freeze/answer/approve/escalate`、规格冻结与批准绑定 | [chapter-04](../../implementation/chapter-04-governance-workflows.md) |
| 5 | 验证与证据闭环 | `verify/gate`、子进程执行器、`evidence.json` 与失效规则 | [chapter-05](../../implementation/chapter-05-verification-evidence.md) |
| 6 | Agent、Hooks 与 CI 集成 | `AGENTS.md`、`ai-flow` Skill、薄 Hook、`ai-quality-gate.yml` | [chapter-06](../../implementation/chapter-06-agent-ci.md) |
| 7 | 试点验收与阶段一基线 | 四类试点证据（`PILOT-AUTO/ASK/REVIEW/BLOCK`）、`clean-checkout` 与基线矩阵 | [阶段一验收矩阵](../../implementation/phase-01-acceptance-matrix.md) |

## 核心工程约定（保留至今）

- Python >= 3.11，`src` 布局，标准库 `argparse` CLI，`yaml.safe_load` 读取 YAML，JSON 按稳定键排序写入，UTC ISO 8601 时间与 SHA-256 摘要，`.ai/repository-id` 标识仓库。
- 子进程使用参数数组与显式超时（禁止 shell 拼接）；任务记录通过同目录临时文件原子替换并先校验后追加 `events.jsonl`。
- 质量基线与覆盖率隔离命令以 [Quickstart](../../operations/quickstart.md#阶段二基线重放) 及现行 `pyproject.toml` / `.ai/policy/` 为准；本历史目录不授权自动执行外部高风险动作。
