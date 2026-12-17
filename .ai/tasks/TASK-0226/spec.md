# Task Specification — TASK-0226

## 目标

完成 CLI P1 零破坏体验打磨：加固 `src/aiflow/cli.py` 中 `_add_specs` 的参数规格解析并补全子命令参数帮助文案；修复 `observe` 在非 UTF-8 管道下的编码崩溃、未知编码二次查找及非 UTF-8 字节改写风险，确保非 UTF-8 二进制管道始终直写 RFC 8259 合法的纯 ASCII 紧凑 JSON 字节；优化 `init --help` 子命令顺序（推荐命令前置）并在帮助中明确区分 `resolve` 与 `review resolve`。全程保持既有参数接口、退出码及 UTF-8 / `StringIO` 输出逐字节兼容。

## 范围

- 允许修改的文件（严格限定于以下 3 个 `allowed_scope` 文件）：
  1. `src/aiflow/cli.py`：
     - 加固 `_add_specs`：先用 `spec.partition(":h=")` 切分尾部 `help` 文案，避免帮助文本含冒号时被误切；清理冗余 `^+` 标记（`--evidence-ref` 与 `--source` 统一使用 `+`）；对未识别规格 token 抛出 `ValueError`（fail-fast）。
     - 补全 `_CMD_TABLE`、`_REVIEW_TABLE`、`_INIT_TABLE`、`_CODEX_TABLE` 及 `verify` / `init uninstall` 互斥组缺失的参数 `help` 文案（英文简洁风格，与现有帮助一致），重点标明：可重复参数（如 `--allow`/`--forbid-action`/`--evidence-ref`/`--check`/`--source`）、`start --recover` 互斥约束、`init install/upgrade/uninstall` 与 `codex render` 默认写盘（`--dry-run` 预览）而 `codex activate/rollback` 默认预览（`--apply` 写盘）；以及 `verify` 的退出码说明须准确限定（解决 `REV-0001 RF-001`）：退出码 `0` 表示验证命令执行完成（常规/收尾路径已记录验证证据；而 `--abandon` 成功时会记录 `FAILED` 状态且不创建或更新 `evidence.json`），最终通过/拒绝判定仍以报告结论与 `aiflow gate` 为准。
     - 新增内部辅助函数 `_is_utf8_encoding(encoding)` 与 `_write_compact_json(obj, *, stream=None)`（解决 `REV-0001 RF-002`、`REV-0002 RF-003`、`REV-0002 RF-004`），且**不经由 `_write_line()` 转发**以避免对未知编码二次调用 `text.encode(enc)` 触发 `LookupError`：
       - `_is_utf8_encoding(encoding)`：仅当 `encoding` 缺失/为空（如 `io.StringIO`）或 `codecs.lookup(encoding).name == "utf-8"` 时返回 `True`；捕获 `LookupError` 返回 `False`。
       - 当 `_is_utf8_encoding(enc)` 为 `True`（UTF-8 或无 `encoding` 的内存文本流）时：直接调用 `target.write(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")`，保持 UTF-8 与 `StringIO` 输出逐字节不变。
       - 当 `_is_utf8_encoding(enc)` 为 `False`（任意非 UTF-8 编码，如 `cp1252`、`gbk`、`cp037`、`utf-7`、`utf-8-sig` 或未知编码名）时：序列化 `ascii_line = json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n"`；若目标流存在底层二进制缓冲区（`buf := getattr(target, "buffer", None)` 非 `None`），则先 `target.flush()` 再直接向 `buf.write(ascii_line.encode("ascii"))` 写入并 `buf.flush()`，彻底绕过 `cp037`（EBCDIC）、`utf-7`（`+` 被改写为 `+-`）及 `cp1252`/`gbk` 非 UTF-8 编码转换；若为无 `.buffer` 的纯文本流（如声明未知编码名的自定义文本流），则直接 `target.write(ascii_line)`，不触发任何二次编码查找。
       - 将 `observe` 分支的裸 `print(obs_out)` 替换为 `_write_compact_json(serialize_observation_result(obs))`。
     - 调整 `_INIT_TABLE` 行序，将 `install`、`upgrade`、`uninstall` 置于 `inspect`、`preview`、`migration-plan`、`apply`、`render-python-policy` 之前（与 `_EPILOG` 一致），且逐字保留 `tests/unit/test_cli.py` 已断言的各子命令描述文本。
     - 在顶层 `resolve` 帮助摘要保留原句并补充区分提示（`(use 'review resolve' for review findings)`），在 `review resolve` 帮助摘要明确对象为评审发现（`append a finding-resolution revision to a structured review`）。
  2. `tests/unit/test_cli.py`：
     - 新增 `_add_specs` 单测：验证 `:h=` 含冒号时文案完整保留，验证非法 token 与已移除的 `^+` 标记抛出 `ValueError`。
     - 新增帮助文案回归测试：遍历 `build_parser()` 全部子命令确认参数均具非空 `help`、校验 `init --help` 推荐命令顺序位于底层命令之前、校验 `resolve` 与 `review resolve` 区分文案及 `start`/`verify`（含退出码 `0`、`--abandon` 不更新 `evidence.json` 例外与 `aiflow gate` 判定说明）/`init install`/`codex render`/`codex activate`/`codex rollback` 的关键易错提示。
  3. `tests/unit/test_cli_error_output.py`：
     - 复用既有流编码测试框架，新增 `observe` 编码回归测试（覆盖 `RF-002`/`RF-003`/`RF-004`）：
       - 覆盖二进制底层管道 `utf-8`、`cp1252`、`gbk`、`cp037`、`utf-7`，同时测试含非 BMP 字符的 `UNICODE_PAYLOAD`（`"中文目标 🎯"`）与不含 emoji 的代表性载荷（如 `"café+1"`、`"中文目标+1"`，验证 `cp1252`/`gbk`/`cp037` 与 `utf-7` 中 `+` 字符均不被破坏）：
         - `utf-8` 下原始字节逐字节等于 `json.dumps(..., ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"`；
         - `cp1252`、`gbk`、`cp037`、`utf-7` 下原始字节逐字节等于 `json.dumps(..., ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"`，且直接调用 `json.loads(raw_bytes) == payload`；
       - 覆盖无 `.buffer` 且声明未知编码名（如 `"unknown-codec"`）的纯文本流完整写入：验证零 `LookupError` 且写入精确的 ASCII 紧凑 JSON；
       - 覆盖 `io.StringIO`（`encoding=None`）路径：验证保留 `ensure_ascii=False` 紧凑 JSON 输出。

## 非目标

- 不改变任何命令名、参数名、必填/互斥规则、默认输出格式或退出码（保持无参 `aiflow` 静默返 0、`verify` 失败返 0、`observe` 缺参返 1、既有 stderr 格式不变）。
- 不修改 `src/aiflow/cli.py` 以外的源码模块、`.ai/policy/*`、`.ai/schemas/*`、`.ai/templates/*`、CI 配置或依赖，不修改历史任务账本。

## 验收条件

1. 聚焦单测 `uv run --locked python -m pytest tests/unit/test_cli.py tests/unit/test_cli_error_output.py tests/unit/test_observation_adapter.py tests/integration/test_cli_repository_root.py tests/integration/test_codex_permissions_cli.py -q` 全部通过。
2. `uv run --locked ruff check .`、`uv run --locked ruff format --check .`、`uv run --locked mypy`、`git diff --check` 全部通过。
3. `uv run --locked python -m aiflow verify TASK-0226 --actor implementer`（V1 全量 10/10 必需检查，含全量测试、`>=85%` 总/分支覆盖率、`>=90%` diff 覆盖率、`mypy`、Ruff）全部通过。
4. 独立设计与实现评审均为 `APPROVE`（0 open critical/high findings），本地 `aiflow gate TASK-0226` 全部通过。

## 禁止动作

- 禁止修改 `allowed_scope` 之外的任何文件或历史任务账本。
- 禁止改动既有 CLI 退出码或破坏 `observe` 在 UTF-8 下的字节级紧凑 JSON 契约。
- 禁止弱化 CI 门禁、跳过独立评审、调用 `paid_external_call`、推送 tag 或直接推送 `main`。

## 错误行为

- `_add_specs` 遇到未定义规格 token 时必须立即抛出 `ValueError`，不得静默忽略。
- `observe` 在任何目标流编码（含未知编码与 `cp037`/`utf-7`）下均不得抛出未捕获的 `UnicodeEncodeError` 或 `LookupError`，亦不得向二进制管道输出无法被 `json.loads(raw_bytes)` 无损解析的非 UTF-8 或被改写的 JSON 字节流。

## 回滚

- 本任务仅限分支 `codex/cli-p1-help-and-observe-encoding` 内 3 个文件，无外部副作用或持久化格式变更。
- 合入前可直接丢弃分支或 `git revert`；合入 `main` 后可通过单个 `git revert -m 1 <merge_commit>` 完整恢复。
