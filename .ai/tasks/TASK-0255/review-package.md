# TASK-0255 清理 process_runner 私有临时目录并统一 mutation_runner 树清理原语

## 审核目标

核对基线 `8a6a37d460a9a08a44d78af2be86d14aebc5a5bd` 至候选实施提交 `806422b15a4d1bab6b83a04459ca887c73b023b5` 的 4 文件改动：修复 `src/aiflow/process_runner.py` 每次验证子进程执行后未回收 `aiflow-check-*` 私有临时目录的泄漏问题，以创建期句柄/描述符持续锚定与内核对象绑定迭代删除原语替代路径式 `shutil.rmtree`，在 `src/aiflow/mutation_runner.py` 完整调用链统一复用并闭环工作树归属、受控清树、冻结注销与单调篡改锁存，同时修复 `_run_child_posix` 启动后进程组清空核验，并闭环 `REV-0011` 检出的 `RF-001`..`RF-005` 全部 5 项实现审查发现。

## 背景

既有 `process_runner._environment()` 为每次子进程验证创建 `aiflow-check-*` 临时目录后从未清理，且 `_run_child_posix` 在启动后异常或孤儿后代残留时缺乏进程组清空核验。`mutation_runner.py` 原先使用路径解析后 `shutil.rmtree` 与不加归属校验的 `git worktree remove --force`，存在路径解析漂移、多重硬链接只读属性误改及工作树归属混淆风险。本任务为未合入本地前序任务 `TASK-0251` 在最新 `main` 上的干净继任任务，经项目所有者拍板走方案 B 保留 4 文件范围（含 2 份紧耦合回归单测以维持全量测试与 85%/85%/90% 门槛），9 份解耦纯测试基础设施文件留待后续独立安全面 PR。

## 代码地图

- `src/aiflow/process_runner.py`：提供 `DirIdentity`、`PinnedDir`、公开共享辅助（`win_long_path`、`canonical_path`、`is_reparse_or_link`、`stat_identity`、`win_handle_identity`、`win_current_user_sid`、`win_private_dacl_sddl`、`win_set_protected_dacl`）、`create_private_dir`（Windows `D:P` 私有受保护 DACL + `0x00020081`/`0x00060081` 锚定与 `GetSecurityInfo` 核验；POSIX `0o700` + `O_CLOEXEC`）、`pin_existing_dir`、单次零重试 `verify_owned_child_dir` / `verify_owned_child_absent`、迭代无递归对象绑定 `remove_owned_tree`（含 `on_tampering` 观测回调、Windows `nNumberOfLinks == 1` 硬链接保护与空目录一次性 `del_h` 交接止损、POSIX 可信父守卫 + `O_PATH` 无按名改权 + 跨 `rmdir`/`EBUSY` 保持 `pin.fd` 打开），以及 `_confirm_posix_group_empty`、修复后的 `_run_child_posix` 与 `run_execution` fail-closed 清理守卫。
- `src/aiflow/mutation_runner.py`：全链路保留未解析路径，统一复用 `process_runner` 公开原语；排他预建并锚定 `ws`（`allow_write_dac=True`）、`hooks`、`scratch`、`wt`；`_git` 经 `Popen` 真实启动后触发 `on_spawn`；`git worktree add --detach --no-checkout` 返回 0 且完成双向 `.git` 与 `pin_existing_dir(<admin>)` 锚定后才确立 `owned_registration`；前置 `cleanup_unknown`（`MUTATION_PROCESS_CLEANUP_UNKNOWN`）最高优先级守卫，执行四分支清理表（`owned_registration == False` 仅允许 `require_empty=True` 回收空目录；受控 `remove_owned_tree` 成功后以 Windows `0x001600A9` 只读遍历 + `D;;0x00000006` 拒绝新建或 POSIX 非 root/无 `CAP_DAC_OVERRIDE` `0o500` 冻结 `ws`，双核验通过后才单项 `git worktree remove --force`）；维护单调 `main_tree_tampered` 锁存与快照取样前后双次完整 `_verify_owned_worktree_admin` / `verify_owned_child_absent` 复核。
- `tests/unit/test_process_runner.py`：更新 3 处紧耦合测试，并补充 Windows 实测（`D:P` DACL、>260 字符只读树、`mklink /J` 多重硬链接拒删、`del_h` 交接共享冲突 32 零重试止损、无 `pin` 首次打开重试）、Python 3.11 `BHFI` / 3.12+ `FileIdInfo` 跨版本身份、单次核验三返回值与优先级、POSIX 跨平台合成与原生测试及 `_run_child_posix` / `run_execution` 隔离回归。
- `tests/unit/test_mutation_runner.py`：更新紧耦合编排器与 `_git` 封装测试，并补充真实 Git + Windows 冻结/注销/恢复全链路实测、基线与变异双阶段 `MUTATION_PROCESS_CLEANUP_UNKNOWN` 守卫、`owned_registration == False` 非空拒删、Case 3 意外缺失/双向链接篡改、POSIX `<admin>` 同 inode 替换、Linux `CAP_DAC_OVERRIDE` / `euid == 0`、`on_tampering` 瞬逝入口、`expect_absent=True` 冻结失败后重建、取样期间仅改写 `gitdir` 回指与既有工作树漂移回归。

## 语义变更

1. `run_execution()` 现会在 `outcome.cleanup in ("confirmed", "not_started")` 时通过 `remove_owned_tree` 自动回收私有 `aiflow-check-*` 目录，并在 `finally` 无条件关闭锚定句柄/描述符；遇 `unknown` 或异常严格保留现场，清理异常绝不覆盖子进程或调用方结果。
2. `mutation_runner` 不再依赖路径式 `shutil.rmtree` 或未核验归属的 `git worktree remove --force`；树内文件清理全部交由受控对象原语完成，工作树注销仅在受控清树成功、冻结 `ws` 阻断重建且入口缺失与 `admin_pin` 双向核验均通过后执行。
3. 任意观测到的 `admin_pin`/管理目录/`gitdir` 篡改、清树 `on_tampering` 触发或受控清树后入口恢复均单调锁存 `main_tree_tampered = True` 并禁止从快照扣除该注册，在 `not cleanup_unknown` 下始终优先报 `MUTATION_MAIN_TREE_CHANGED`。
4. 共享的跨模块基础辅助以公开符号暴露于 `aiflow.process_runner`，满足 `tests/unit/test_import_boundaries.py` 边界契约；将 Windows 冻结 `ws` 允许掩码设为 `0x001600A9`（保留 `D;;0x00000006` 严格拒绝新建文件/目录）以兼容 CPython 3.11 `os.lstat` 获取真实 `(st_dev, st_ino)`。
5. `REV-0011` 修订闭环（`RF-001`..`RF-005`）：`process_runner._win_clear_children_iter` 改用 `os.path.join` 消除硬编码反斜杠；跨平台测试改用模块级 `_OsProxy`（零改写全局 `os.name`）并补齐 Linux 侧合成 Windows 分支（重解析点、多重硬链接、`require_empty`、`del_h` 失败及 `mutation_runner` NT 冻结/解冻/释放 `admin_pin`）；原生 Linux 深度锁定测试改为 4 层嵌套（`0o555`/`0o400`/`0o000`/`0o000`）使 `max_unlock_passes=1` 真实耗尽；`_create_detached_worktree` 显式返回 post-checkout 撤销标记使 `_run_one_mutation` `finally` 单调遵守 Branch 3 禁清树/禁注销约束；`run_targeted_mutations` 预检外层 `finally` 无条件关闭全部 `PinnedDir` 阻断任意 `BaseException` 句柄/fd 泄漏；测试父目录统一使用 `mode=0o700` 消除 Linux `umask 0002` 敏感性。

## 风险

- **操作系统内核边界（与冻结规格一致）**：POSIX 无按 fd 删除目录的 `frmdir(fd)` 系统调用，本实现通过可信排他/粘滞父守卫、跨 `rmdir`/`EBUSY` 持有 `O_CLOEXEC` `dir_fd` 与前后父路径核验收敛风险，但不承诺抵御同 UID 恶意并发在最后一次 `os.stat` 与 `os.rmdir` 间微秒窗口内的空目录替换；Windows 在冻结双核验通过、即将调用 `git worktree remove --force` 前释放 `admin_pin.handle` 以便 Git 删除 `<admin>`（若随后注销失败因句柄已释放则不扣除快照）。
- **回滚**：全部改动位于独立 `codex/*` 分支；合入后如需回滚，须通过受治理逆向 PR 仅撤销本任务 4 文件差异（保留追加式任务账本与后续无关改动），并披露 `aiflow-check-*` 临时目录将重新不再自动清理。

## 证据

- **已验证（全量本地 V1，10/10 项全绿）**：在工作树隔离 CPython `3.11.9` `.venv` 上对候选提交 `806422b15a4d1bab6b83a04459ca887c73b023b5` 执行 `python -m aiflow verify TASK-0255 --actor verifier`（运行记录 `run-20270101T022532883621Z`，见 `evidence.json`）：
  - `contract`（`aiflow validate TASK-0255`）、`scope`（`aiflow scope TASK-0255`）、`ruff_check`、`ruff_format_check`、`smoke`、`mypy`（68 源文件 0 错）全部通过。
  - `unit_tests` / `regression_tests` / `coverage_xml`：`1501 passed, 13 skipped, 0 failed`（包含 `test_import_boundaries.py`、`test_mutation_manifest_contract.py` 与全部 5 项 Windows 原生变异检测器测试）。
  - `diff_coverage`（`tools/ci/check_coverage.py`）：核心域综合覆盖率 **93%**（18675 语句、5872 分支，全部满足 ≥85% 门禁），差异覆盖率 **93%**（≥90%，`src/aiflow/mutation_runner.py` **95.9%**、`src/aiflow/process_runner.py` **92.7%**）；剔除 `windows_live` 的模拟 Linux 侧目标单测差异覆盖率亦达 **93%**（`mutation_runner.py` **95.6%**、`process_runner.py` **92.6%**）。
- **已验证（双模块真实引擎身份校验）**：在工作树隔离 `.venv` 中先显式导入 `aiflow.process_runner` 与 `aiflow.mutation_runner`，断言两者 `__file__` 分别指向候选工作树仓内相对路径 `src/aiflow/process_runner.py` 与 `src/aiflow/mutation_runner.py`，再对候选提交 `806422b15a4d1bab6b83a04459ca887c73b023b5` 的 `subject_materials` 执行只读 `loaded_engine_matches(root, mats)` 返回 **`True`**；5 份 `REVIEWED_INPUT_SHA256` 锁定文件零字节改动，无非白名单函数装饰器。
- **已验证（跨版本实测）**：除 CPython `3.11.9` 全量 V1 实测 `BHFI` 句柄身份与冻结 `ws` 路径外，亦在 CPython `3.12.14` 上实测 `FileIdInfo` 跨版本身份、`D:P` DACL、长路径、junction、多重硬链接与核心单测通过。
- **未验证**：本地为 Windows 环境，因此 `tests/unit/test_process_runner.py` 中的 1 项原生 Linux/POSIX `O_PATH`/`fchmod` 实测用例及 12 项需要外部工具/固定 Node 材料/POSIX 文件名的用例本地跳过（POSIX 逻辑已通过跨平台合成测试覆盖）；原生 Linux/POSIX 实测与远端 `ubuntu-latest` `ai-quality-gate`（含 Linux 差异覆盖率）将在推送候选分支创建 PR 后由必需检查实时验证。

## 审核问题

1. `src/aiflow/process_runner.py` 与 `src/aiflow/mutation_runner.py` 是否逐条忠实实现冻结 `spec.md`（含 `REV-0001`..`REV-0010` 全部关闭项），无未声明越界或回归？
2. Windows 冻结 `ws` DACL 允许掩码 `0x001600A9`（配合 `D;;0x00000006` 拒绝新建文件/目录）是否既解决 CPython 3.11 `os.lstat` 回退 `(0, 0)`，又确保无写/建/删子项权限泄漏？
3. `src/aiflow/process_runner.py` 公开共享符号与别名是否同时满足 `test_import_boundaries.py` 与 `loaded_engine_matches`（无非白名单装饰器、5 份锁定文件零改动）？
4. 所有句柄/描述符（`tdir_pin`、`troot_pin`、`ws_pin`、`parent_pin`、`hooks_pin`、`scratch_pin`、`wt_pin`、`admin_pin`）是否在成功、失败、`cleanup_unknown` 与异常路径下均无泄漏？
5. 两份紧耦合测试覆盖是否足以在 Windows 与 `ubuntu-latest` Linux CI 上均稳定通过三项覆盖率门槛（≥85% / ≥85% / ≥90%）？

## 推荐结论

APPROVE。候选提交 `806422b15a4d1bab6b83a04459ca887c73b023b5` 已闭环 `REV-0011` 全部 5 项发现，并通过本地全量 V1 验证（10/10 绿，1501 passed，综合 93%、差异 93%）与候选双模块 `loaded_engine_matches == True` 校验，严格限定于批准的 4 文件范围。独立实现复审、`code` 审批、Gate 与 PR 远端必需检查按治理流程逐项办理。
