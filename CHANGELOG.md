# Changelog

本项目使用语义化版本；各版本号固定本地可安装、可审计的源码基线（不代表已发布到外部 package registry）。

## Unreleased

## 0.5.0 - 2026-11-29

- **版本与发布**：源码包、`__version__`、`CLI_VERSION` 与 `uv.lock` 升至 `0.5.0` 并发布 [v0.5.0 Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.5.0)（`TASK-0208`）。
- **安全非破坏性升级**：新增 `aiflow init upgrade`（`upgrade_initialization`），严格拒绝非托管 `.ai/` 与半完成/损坏安装，执行只读安全预检（链接/多硬链接/大小写冲突/超限目录）与非跟随链接原子替换；默认拦截本地修改的托管对象并支持 `--dry-run` / `--force`，完整保留 `.ai/repository-id`、`.ai/tasks/**`、`.ai/mutations/**` 及未知文件（`TASK-0207`）。

## 0.4.0 - 2026-11-29

- **版本与发布**：升至 `0.4.0` 并发布 [v0.4.0 Release](https://github.com/MaginaLW/harness-model/releases/tag/v0.4.0)（`TASK-0206`）。
- **一键接入与分档卸载**：新增 `aiflow init install` 与 `aiflow init uninstall`（`src/aiflow/initialization_manage.py`，`TASK-0205`），支持外部 Python 仓库 `pyproject.toml` 布局自动探测、仓外渲染便携 Policy、可选 `--with-agents` / `--with-ci` 托管区块与工作流，以及 `--dry-run` / `--keep-history` / `--purge-history` / `--force` 分档安全卸载，同时补齐初始化脱敏前置诊断。

## 0.3.3 - 2026-11-28

- **版本与便携收尾校验**：升至 `0.3.3`（`TASK-0204`）；将收尾与保留账本校验抽离至可安装模块 `src/aiflow/closeout_check.py`（`TASK-0202`），并在 `examples/adoption/external-python-ci.yml` 接入 `MERGED` 收尾 PR 校验分支。
- **构建清理与输出编码修复**：为 `setup.py` 临时目录注册 `atexit` 安全清理 `_cleanup_owned_egg_base`（`TASK-0203`）；为 `cli.py` 默认文本流新增 `backslashreplace` 回退以兼容非 UTF-8 管道（`TASK-0201`）。

## 0.3.2 - 2026-11-28

- **版本与只读任务列表**：升至 `0.3.2`（`TASK-0200`）；新增严格只读 `aiflow list`（`src/aiflow/status_service.py`，`TASK-0198`），默认排除 `MERGED`、对 `.ai/` 零写入。
- **外仓闭环验证与 JSON ASCII 转义**：补齐内置 wheel 外仓端到端闭环验证与 `external-python-ci.yml`；CLI stdout JSON 展示输出统一 `ensure_ascii=True`（`TASK-0199`）。

## 0.3.1 - 2026-11-27

- **版本与便携策略渲染**：升至 `0.3.1`（`TASK-0197`）；新增非覆盖 `aiflow init render-python-policy`（`TASK-0196`），支持改写 `--cov=<target>` 与 `aiflow.coverage_check --source ...` 并保持 85%/90% 门槛与其余策略不变。

## 0.3.0 - 2026-11-26

- **跨仓验证与平台后端**：升至 `0.3.0`（`TASK-0195`）；抽离 `src/aiflow/coverage_check.py`（`TASK-0192`），交付 POSIX/Linux 原子非覆盖 `init apply` 后端 `src/aiflow/initialization_posix.py`（`TASK-0193`），新增只读非评分 `aiflow advise`（`TASK-0194`），并交付 V2 定向变异检测归因与 schema `2.0`（`TASK-0191`）。
- **治理与性能收敛**：将 `tools/` 纳入严格 `mypy` 与治理面升级清单（`TASK-0190`）；退场 `tools/analysis/*` 并收敛至单核心域 `src/aiflow`（`TASK-0156`）；修复 `resolve_task.py` 三点 diff 与 `process_runner` Windows 环境转发；启用仓库维护模式（`.ai/bootstrap-mode.yaml`）、常设授权（`AGENTS.md`）、`aiflow verify --abandon`（`REC-11`）、active Policy `2.6.0`（3000s 预算）以及 merge-commit-only 合并策略。

## 0.2.0 - 2026-08-30

- **阶段二交付**：完成 Chapters 8–13（结构化 design/implementation review、V2 两阶段 evidence、独立 Verifier、acceptance/integration、五项定向变异、运行期 observation、Hook/CLI/CI parity、真实 REVIEW 自举闭环与阶段二验收矩阵/证据索引）；采用 MIT License 并固定 `uv 0.12.5` + `uv.lock`；`aiflow status` 区分历史状态与当前 `merge_readiness`。
- **已知限制**：`TASK-0028` H1 仅绑定原 subject/attestation（当前为 `reverification_required`）；actor 为 task-local 审计标签；未提供 V3、自动模型路由或 OS 沙箱。

## 0.1.0 - 2026-08-21

- **阶段一 MVP**：交付唯一任务记录、事件重放状态机、表驱动 `AUTO` / `ASK` / `REVIEW` / `BLOCK` 分流、`V0` / `V1` 验证、范围/版本绑定与失效、GitHub Actions/薄 Hook 适配、四类黄金样例与试点、Quickstart 及 `REC-01`–`REC-08` 恢复手册。
