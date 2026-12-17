# Resolution — TASK-0223 (`spec_changed` for `initialization_windows.py:121` Guard)

## 触发原因

在 Windows `CPython 3.12.14` 真实端到端实测中，`aiflow init inspect` 已顺利通过（不再触发 `INIT_GIT_CHANGED`），随后 `aiflow init install` 命中 `src/aiflow/initialization_windows.py:121` 既有的 Windows 原生写后端版本守卫：`Initialization requires Windows x64 and CPython 3.11`（`code="INITIALIZATION_UNSUPPORTED"`，由 `tests/unit/test_initialization_windows.py:165,195` 锁定）。

## 处置方案

1. 保留 `src/aiflow/initialization_windows.py:121` 既有守卫不变，并将其显式列入 `spec.md` 非目标。
2. 保留工作树中已完成的 6 个白名单文件实现与测试改动（`preserve_and_reassess`）。
3. 精确修订 `spec.md` 验收条件 #2：
   - Windows `CPython 3.11.9`：`aiflow init inspect`、`init install --with-agents --with-ci`、`init upgrade --dry-run`、`observe_initialization_target`、`node_execution._read()` 与 `installed_mutations._mutate("MUT-V2-001", ...)` 全部通过；
   - Windows `CPython 3.12.14` 与 `3.13.15`（真实文件满足 `lstat().st_ctime_ns != fstat().st_ctime_ns`）：`aiflow init inspect`、`initialization_git.observe_initialization_target()`、`node_execution._read()` 与 `installed_mutations._mutate("MUT-V2-001", ...)` 全部通过，且 `aiflow init install` 返回既有 `INITIALIZATION_UNSUPPORTED` 而不再误报 `INIT_GIT_CHANGED`。
