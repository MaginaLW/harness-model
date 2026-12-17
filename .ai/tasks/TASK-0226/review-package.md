# Review Package

## 审核目标

对 `TASK-0226`（分支 `codex/cli-p1-help-and-observe-encoding`，基准 `046637d8e0c57e141cd6865ae170db9e41cca668`，当前实现提交 `46c177eb082f9803590ff5b087468a98a3c22e36`）执行第 3 轮最终实现复审（`REV-0006`），确认严格满足重冻规范 `spec.md`（SHA-256 `70dfa39f26c48f2cb4c1255c75c32aa87de12017948102c779b67141e0156660`，设计审查经 `REV-0001`→`REV-0002`→`REV-0003 APPROVE` 闭环）并完整解决 `REV-0004`（`RF-005`–`RF-011`）与 `REV-0005`（`RF-012`/`RF-013`）全部发现，可进入 `code` 批准与本地 `aiflow gate`。

## 背景

此前只读 CLI 检视发现 3 类零破坏体验与健壮性缺口：
1. `src/aiflow/cli.py` 中 `_add_specs()` 使用 `spec.split(":")` 解析参数规格，含冒号的 `:h=` 帮助文本会被截断、冗余 `^+` 标记未被清理且未知 token 被静默忽略；同时绝大多数子命令参数缺失 `help` 文案。
2. `observe` 分支直接调用裸 `print(json.dumps(..., ensure_ascii=False, ...))`，在非 UTF-8 管道下存在编码崩溃、非 UTF-8 字节输出或代码页改写风险，且 `_write_line()` 未捕获未知编码 `LookupError`。
3. `init --help` 将推荐入口 `install`/`upgrade`/`uninstall` 排在底层子命令之后，且顶层 `resolve` 与 `review resolve` 缺少一眼区分提示。

## 代码地图

改动严格限定在 `TASK-0226` 白名单内的 3 个文件（`046637d8..46c177eb` 共 3 次提交，另含追加式任务账本 `.ai/tasks/TASK-0226/**`，不含忽略的 `logs/`）：
- `src/aiflow/cli.py`：
  - 新增 `_is_utf8_encoding()` 与 `_write_compact_json()`：UTF-8 或无 `encoding`（如 `io.StringIO`）直接 `target.write(ensure_ascii=False + "\n")`；非 UTF-8 或未知编码序列化为 `ensure_ascii=True` 紧凑 JSON，二进制底层流先 `target.flush()` 再直写 `target.buffer.write(ascii_line.encode("ascii"))` 并 `flush()`，纯文本无 `.buffer` 流直接 `target.write(ascii_line)`（不经过 `_write_line()`）；`observe` 分支改用 `_write_compact_json(serialize_observation_result(obs))`。
  - 在 `_write_line()` 中捕获 `LookupError`（`RF-010`），避免未知 `stderr` 编码导致 `cli.main(["observe"])` 在返回退出码 `1` 前抛出 `LookupError`。
  - 加固 `_add_specs()`：先以 `spec.partition(":h=")` 剥离尾部帮助文案，移除冗余 `^+`（`--evidence-ref`、`--source` 统一使用 `+`），未识别 token 抛出 `ValueError`。
  - 补全 `_CMD_TABLE`、`_REVIEW_TABLE`、`_INIT_TABLE`、`_CODEX_TABLE` 及 `verify`/`init uninstall` 互斥组全部参数的简明英文 `help` 文案，并按 `REV-0004` 与 `REV-0005` 逐项校准与运行时完全一致：
    - `RF-005`：`init uninstall` 的 `--keep-history`/`--purge-history` 均明确列出 `.ai/tasks` 与 `.ai/mutations`；
    - `RF-006`：`verify --finalize` 明确说明需基于已通过的 V2 证据与实现评审进行终结；
    - `RF-007`：`begin --reason` 明确说明重试 `FAILED` 任务时为必填非空参数（初始 `begin` 时忽略）；
    - `RF-008`：`verify` 的 `--actor`/`--reason`/`--output` 按本地 / `--ci` / `--abandon` / V2 CI 模式精确说明；
    - `RF-011` / `RF-013`：`start --recover` 明确限定为基于创建标记恢复被中断的任务创建（拒绝已创建的任务，并精确列出冲突参数 `--objective`、`--allow`、`--forbid-action`）；
    - `RF-012`：`verify --check` 明确警示在 V2 任务上要得到 `provisional` 结果须同时显式选择并通过 `targeted_mutation`，否则任务会转入 `FAILED`。
  - 重排 `_INIT_TABLE` 使推荐入口前置并保留既有测试断言描述串；明确区分顶层 `resolve` 与 `review resolve`。
- `tests/unit/test_cli.py`：新增 `test_add_specs_preserves_colons_in_help_and_rejects_unknown_tokens` 与 `test_all_subcommand_arguments_have_help_and_init_resolve_discoverability`，覆盖冒号帮助保留、未知/退役 token 拒绝、递归全子命令参数帮助完整性、`init --help` 排序（80 列）、`resolve`/`review resolve` 区分，以及 `RF-005`–`RF-009`、`RF-011`–`RF-013` 的精确短语断言。
- `tests/unit/test_cli_error_output.py`：新增 `test_observe_compact_json_encoding_contract`、`test_write_compact_json_text_only_and_unknown_codec_streams` 与 `test_observe_missing_args_survives_unknown_stderr_codec`（`RF-010`），覆盖 `utf-8`/`cp1252`/`gbk`/`cp037`/`utf-7` 二进制管道含 emoji 与不含 emoji（含 `+`）载荷的精确原始字节与 `json.loads(raw_bytes)` 无损还原、`io.StringIO`、未知编码纯文本流写入以及未知 `stderr` 编码下的 `observe` 缺参退出码 `1` 与诊断文案保留。

## 语义变更

1. `_add_specs()` 完整保留 `:h=` 中的冒号，并在遇到未定义或退役规格 token（含 `^+`）时 fail-fast 抛出 `ValueError`。
2. `observe` 在 UTF-8 与 `io.StringIO` 下保持逐字节不变的紧凑 JSON 输出；在所有非 UTF-8 二进制管道下直写 RFC 8259 合法的纯 ASCII 紧凑 JSON 字节；在未知编码纯文本流与未知 `stderr` 编码错误路径下均不抛出 `LookupError`。
3. 所有 CLI 子命令参数均具备与运行时语义严格一致的非空 `help` 文案，`init --help` 推荐命令前置，`resolve` 与 `review resolve` 帮助区分清晰；全部既有参数名、默认格式与退出码契约保持不变。

## 风险

- **风险 1（帮助文案重排或换行破坏既有 CLI 测试）**：**缓解**：保留 `tests/unit/test_cli.py` 断言的全部 `init` 子命令描述文本，在 `COLUMNS=80` 下实测通过，且全量 V1 测试 1,312 passed 零回归。
- **风险 2（非 UTF-8 管道直接写 `.buffer` 与上层缓冲区交错）**：**缓解**：写入 `.buffer` 前先调用 `target.flush()`，写入后再 `buf.flush()`，已在 `cp1252`/`gbk`/`cp037`/`utf-7` 全编码下通过精确字节级回归测试。

## 证据

### 已验证命令与结果（针对提交 `46c177eb082f9803590ff5b087468a98a3c22e36`）

- **完整 AI Flow V1 校验**（`uv run --locked python -m aiflow verify TASK-0226 --actor implementer`，见 `.ai/tasks/TASK-0226/evidence.json`）：**10/10 必需检查全部 `passed`**（`evidence_sha256: 7b929a2a4ddbc648378b272e0b5fab900291bcf26b8e4f98d986545b647060ee`）：
  - `contract` / `scope` / `ruff_check` / `ruff_format_check` / `smoke` / `mypy`（67 source files, 0 issues）：全部 `passed (0)`
  - `unit_tests` / `regression_tests` / `coverage_xml`：**`1,312 passed, 12 skipped`**；`src/aiflow` 综合覆盖率 **`93%`**（16,213 stmts / 5,042 branches）
  - `diff_coverage`：`passed (0)`，**`src/aiflow/cli.py` 差异覆盖率 `100%`（35/35 lines, 0 missing）**
- **聚焦单测与集成测试**：`uv run --locked python -m pytest tests/unit/test_cli.py tests/unit/test_cli_error_output.py tests/unit/test_observation_adapter.py tests/integration/test_cli_repository_root.py tests/integration/test_codex_permissions_cli.py -q`：`78 passed`。
- **独立设计评审闭环**：`REV-0001`（`RF-001`/`RF-002`）→ `REV-0002`（`RF-003`/`RF-004`）→ `REV-0003 APPROVE`（0 open findings）。
- **独立实现评审闭环**：`REV-0004`（`RF-005`–`RF-011`）→ `REV-0005`（确认 `RF-005`–`RF-011` 解决，提出 `RF-012`/`RF-013`）→ 修复提交 `46c177eb082f9803590ff5b087468a98a3c22e36` 与全量 V1 复验通过 → 进入 `REV-0006` 复审。

### 未验证场景

- 原生 Linux/POSIX 运行时与远端 GitHub Actions `ai-quality-gate`（本轮按要求止步本地 Gate 通过，暂未 `git push`）。
- 12 个本地环境条件跳过用例：4 个真实 Codex 权限运行测试（未设 `CODEX_TEST_BINARY`）、1 个 `PATH` 上 `codex` CLI 测试、6 个 Node/npm 外部材料测试（未设 `AIFLOW_NODE_TEST_MATERIALS`）及 1 个 Windows 不支持冒号文件名用例。

## 审核问题

1. 提交 `46c177eb082f9803590ff5b087468a98a3c22e36` 是否完整解决了 `REV-0005` 的 `RF-012` 与 `RF-013` 且严格符合重冻规范 `spec.md`？
2. V1 10/10 证据与 `evidence.json` 是否严格绑定当前提交 `46c177eb082f9803590ff5b087468a98a3c22e36`，且零越界改动与零本机路径/隐私泄露？

交付边界五项自检结论：
1. 目标与关键假设清楚：聚焦 CLI P1 三项零破坏体验与编码健壮性改进，并完成 `REV-0004` 与 `REV-0005` 全部运行时对齐修复。
2. 已核实标准库与既有复用机会：直接复用 `codecs.lookup`、`json.dumps`、`_write_line` 及既有 `test_cli.py` / `test_cli_error_output.py` 测试框架。
3. 实现最简直接：仅新增 2 个小型私有辅助函数、1 处 `except LookupError: pass` 守卫，并原地加固 `_add_specs` 与帮助表。
4. 新增辅助函数与守卫分支均有明确规范及 `RF-001`–`RF-013` 评审依据，无投机性抽象。
5. 仅触及 `allowed_scope` 内的 3 个文件与 `TASK-0226` 账本。

## 推荐结论

推荐 **APPROVE**。提交 `46c177eb082f9803590ff5b087468a98a3c22e36` 严格满足 `spec.md`（`REV-0003 APPROVE`）并完整解决 `REV-0004`（`RF-005`–`RF-011`）与 `REV-0005`（`RF-012`/`RF-013`），V1 全部 10/10 检查通过（`1,312 passed, 12 skipped`，`src/aiflow/cli.py` diff 覆盖率 `100%`，综合覆盖率 `93%`），满足记录 `code` 批准与本地 `aiflow gate` 放行条件。
