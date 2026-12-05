# Review Package

## 审核目标

裁决 `TASK-0212` 在 `codex/agent-text-prune-governed`（最新提交 `490cdc53ac020737f0d3f5b31bd523368e33b2e8`）上的修订实现是否完整解决了 `REV-0002` 的全部发现（`RF-001`..`RF-006`）并满足 `REVIEW / V1` 门禁要求，确认仅 `AGENTS.md`、`.ai/templates/ask.md`、`.ai/templates/review-package.md` 发生精简与加固修改。

## 背景

依据消融实验 `cond-C` 胜出方案与项目所有者 A02 选项 A 授权，仓库精简代理入口文本与提问/审核模板以降低冗余，同时保持全部治理约束与门禁边界不弱化。初次实现审核 `REV-0002`（`REQUEST_CHANGES`）指出初版压缩遗漏了部分常设授权限定条件、Agent 禁扩权条款、Non-bypass 规则、维护模式全量测试/口径以及模板细节；本轮修订提交 `490cdc53ac020737f0d3f5b31bd523368e33b2e8` 针对 `RF-001`..`RF-006` 逐项补齐限定条件并核实了所有引用的代码文件路径。

## 代码地图

- `AGENTS.md`：仓库级代理治理入口（UTF-8 LF 4,284 字节），指向 `.ai/policy/`、`python -m aiflow --help`、`.ai/templates/`、`src/aiflow/cli.py` 与 `.ai/policy/hard-rules.yaml`。
- `.ai/templates/ask.md`：受治理人工决策提问模板（保留 `A01` 编号、2—4 选项、6 个反引号字段及 `option_id`/`recommended` 约束与冻结要求）。
- `.ai/templates/review-package.md`：受治理审核包模板（保留 8 个必需章节、`## 审核问题` 下五项交付边界自检及 5 个推荐结论选项）。
- `tools/ci/resolve_task.py`：`build_parser()` 提供 `--route` 参数执行 PR 路由与变更范围校验。
- `tools/hooks/pre_command.py`：`check_pre_command()` 记录观察事件并返回允许/拒绝退出码，不执行外部命令亦不授权 `push`/`merge`。
- `src/aiflow/gate.py`、`src/aiflow/status_service.py`：仅检查 `spec`/`code` 批准、状态与证据新鲜度，不强制检查 `push`/`merge` 批准。
- `src/aiflow/mutation_evidence.py`：对 `_V2_MUTATION_ACTION_TYPE = "targeted_mutation_v2"` 实施单次消费代码强校验。

## 语义变更

本次变更不改变策略语义或运行时代码，针对 `REV-0002` 发现 `RF-001`..`RF-006` 的逐项修复如下：
- `RF-001`（`AGENTS.md`）：完整恢复 `spec`、local `action` 与 `code` 三类代签批准的前置条件、作用域限制与边界（`actor` 标签不证明所有者亲审；既有/未知任务禁令、用户限制、目标仓规则与更高工具权限继续有效；`spec` 仅授权范围实施而不授权外部动作或合并；local `action` 批准不使 Hooks 执行命令；`code` 需当前版本独立 `APPROVE` 与通过的 `verify`，由 Gate 决定合并就绪）。
- `RF-002`（`AGENTS.md`）：显式恢复“修改或撤销本节须项目所有者明确决定；Agent 不得自行扩大权限”，并在 Owner-only 列表中完整列明授权文件（本节、`.ai/policy/hard-rules.yaml`、`.ai/policy/permissions.yaml`、分支保护、仓库设置）及“削弱 CI 门禁或降低阈值”。
- `RF-003`（`AGENTS.md`）：完整恢复交付限定条件（单个已核对当前候选、不推其他 refs/tags、适用独立审核/验证/Gate、当前 PR head required checks 通过且目标仓规则允许、**CI 失败阻塞合并**、每次重核 repo/ref/version/conditions/task bans、后续 PR 提交 closeout），并在 Owner-only 列表中恢复 `unarchived work` 及私有材料传输的 `scope, recipient, and access permissions` 限制。
- `RF-004`（`AGENTS.md`）：新增 `## AI Flow Non-Bypass, Runtime Gap & Git`，显式恢复禁止绕过任务状态/允许范围/所需批准/验证门禁、禁止自降路由或验证等级、范围/风险/依赖/权限/规格/Policy 变化时必须升级/重分类、对 `REQUEST_CHANGES` 保留发现并在授权范围内修复与独立复审（不得忽略发现或降级严重度）、变更目标/接受未解风险/弱化门禁/超授权/阻塞决策时暂停上报。
- `RF-005`（`AGENTS.md`）：维护模式条款恢复 `full tests, 85% total/branch coverage & 90% diff coverage (src/aiflow)`（与 `pyproject.toml` / `AGENTS.md` 原基线一致）；治理面条款恢复“常设授权覆盖的常规 push/PR/merge 无须仅因交付外部性单独创建 task，治理面改动仍须走 AI Flow 并如实提供副作用事实”；`resolve_task.py --route` 及 Runtime gap 中的 4 个文件名均经直接读取仓库源码核实准确无误。
- `RF-006`（`.ai/templates/ask.md`、`.ai/templates/review-package.md`）：`ask.md` 恢复 `- \`option_id\`：稳定选项 ID。` 与 `- \`recommended\`：布尔值，最多一个选项为 true。`；`review-package.md` 在 `## 审核问题` 下恢复完整的五项交付边界自检（目标与关键假设、标准库与代码库既有复用、更简直接实现、新增抽象/分支依据、任务范围边界文件）。

## 风险

- **规范完整性与文本长度平衡风险**：补齐全部限定条款后 `AGENTS.md` 为 4,284 字节（UTF-8 LF），高于初版 2,500 字节上限假设。**缓解措施**：已验证全部实质约束完整无缺，后续任务（PR 3）将把 `tests/integration/test_doc_hygiene.py` 上限阈值同步调整为 `<= 4500`。
- **模板校验兼容性风险**：恢复模板详细条款可能影响契约测试。**缓解措施**：已通过 `test_templates_and_policy.py` 与完整 V1 测试套件验证。

## 证据

- **已验证**：
  - `python -m aiflow verify TASK-0212 --actor delivery-author` 在修订提交 `490cdc53ac020737f0d3f5b31bd523368e33b2e8` 上通过（`conclusion == "passed"`，10/10 V1 必需检查全部 `passed`：`contract`、`scope`、`ruff_check`、`ruff_format_check`、`smoke`、`unit_tests`、`regression_tests`、`mypy`、`coverage_xml`、`diff_coverage`）。
  - `python -m pytest tests/integration/test_templates_and_policy.py`（8 passed）及 `git diff --check` 通过。
  - 直接源码核查确认 `tools/ci/resolve_task.py`（`--route`）、`tools/hooks/pre_command.py`（仅记录观察并拒绝/允许，不执行或授权 `push`/`merge`）、`src/aiflow/gate.py`、`src/aiflow/status_service.py`、`src/aiflow/mutation_evidence.py`（`targeted_mutation_v2` 单次消费）与 `AGENTS.md` 描述一致。
  - `git diff --stat origin/main..490cdc53ac020737f0d3f5b31bd523368e33b2e8` 确认业务变更仅包含 `AGENTS.md`、`.ai/templates/ask.md`、`.ai/templates/review-package.md`。
- **未验证**：
  - GitHub 远端 PR 合并前的 `ai-quality-gate` 远端工作流运行结果（待推送并开 PR 后触发）。
  - 后续 PR 2（任务关闭）与 PR 3（安全面清理及 `test_doc_hygiene.py` 阈值更新）的远端运行结果。

## 审核问题

- `AGENTS.md` 是否已完整修复 `REV-0002` 中的 `RF-001`..`RF-005`（常设授权限定条件、Agent 禁扩权与所有者独占清单、交付条件与私有传输限制、AI Flow non-bypass 与 `REQUEST_CHANGES` 处理、维护模式全量测试/覆盖率口径及常设授权免单建交付 task 说明、经核实的源码路径引用）？
- `.ai/templates/ask.md` 与 `.ai/templates/review-package.md` 是否已完整修复 `RF-006`？
- 交付边界五项自检结论：
  1. 目标与关键假设是否清楚：是，基于 `cond-C`、A02 选项 A 及 `REV-0002` 修复需求，在压缩入口文本的同时完整保留全部治理约束。
  2. 是否已核实语言标准库与代码库既有复用机会：是，仅修订 Markdown 治理文档与模板并直接复用现有校验链路。
  3. 各修改模块是否存在更简单的直接实现：无，已是兼顾简洁性与零条款遗漏的最小文本实现。
  4. 新增抽象、分支或配置项是否均有当前明确依据：无新增代码抽象、分支或配置项。
  5. 是否只触及了任务范围边界内的文件：是，业务提交 `490cdc53ac020737f0d3f5b31bd523368e33b2e8` 仅触及 `AGENTS.md`、`.ai/templates/ask.md`、`.ai/templates/review-package.md`。

## 推荐结论

APPROVE

理由：`490cdc53ac020737f0d3f5b31bd523368e33b2e8` 已逐项解决 `REV-0002` 的全部 6 条发现（`RF-001`..`RF-006`），所有引用的源码路径已直接核实，10/10 V1 检查在当前提交上通过，变更严格限定在允许范围内且无敏感或本地路径信息。
