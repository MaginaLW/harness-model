# Review Package

## 审核目标

对 `TASK-0224`（Issue `#320`，分支 `codex/fix-sdist-readme`，基准 `1ea3ef6981c3a8c44369e59830c05624e67e8b96`，实现提交 `591d15cddfbbcab617f06eaf67966c971b3d24ab`）执行最终实现审查（`REV-0003`），确认严格满足重新冻结后的规范 `spec.md`（SHA-256 `aeb1d549cf91c73c3cc178b8142e620244e129690d9a31be87bbc82b6a823143`，设计审查经 `REV-0001 RF-001 -> REV-0002 APPROVE` 闭环），并可进入 `code` 批准与 `aiflow gate`。

## 背景

`pyproject.toml:9` 已声明 `readme = "README.md"`，但 `setup.py:301` 的 `ResourceSdist.make_release_tree` 仅允许 `{"LICENSE", "pyproject.toml", "setup.py", "MANIFEST.in"}` 进入 `sdist`，主动剔除了 `README.md`。这导致从 `sdist` 重建 `wheel` 时触发 `SetuptoolsWarning: File '.../README.md' cannot be found`，且重建 `wheel` 的 `.dist-info/METADATA` 长描述变为空（`Description-Content-Type` 仍为 `text/markdown`）。

## 代码地图

改动严格限定在 `TASK-0224` 白名单内的 3 个文件（另含追加式任务账本 `.ai/tasks/TASK-0224/**`，不含忽略的 `logs/`）：
- `setup.py`：在 `ResourceSdist.make_release_tree` 将 `"README.md"` 加入 `root_files` 白名单；保留 `required` 种子清单校验不变，并在 staging（`os.mkdir(base_dir)`）前显式调用 `module._source_file(_SOURCE_ROOT, "README.md")` 且断言 `"README.md" in selected_names`（缺失时抛出 `ValueError("source distribution omits README.md")`），封闭 `REV-0001 RF-001` 指出的缺失/悬空符号链接绕过路径。
- `MANIFEST.in`：末尾补充 `include README.md`，保持声明清单与 `pyproject.toml` 及 `setup.py` 一致。
- `tests/integration/test_resource_bundle_distribution.py`：保留对外导出的 `_build`/`_installed_bundle`/`_source`/`_wheelhouse`/`_environment` 签名；在 `_build` 中断言零 `README.md` `cannot be found` 告警；新增 `_assert_sdist_readme` 与 `_assert_wheel_readme`（使用 `email.parser.Parser().parsestr(raw.decode("utf-8"))` 正确解析含非 ASCII UTF-8 字符的 `METADATA` 长描述）并在 `test_offline_distributions_editable_and_incomplete_sdist` 对 `direct`/`sdist`/`rebuilt` 执行唯一顶层 `README.md`、长描述匹配、资源清单一致与敏感内容排除断言；在 `test_setup_guards_links_and_cleanup` 补充缺失 `README.md` 与悬空符号链接 `README.md` 构建 `sdist` 的 fail-closed 负向回归断言。

## 语义变更

1. `sdist` 顶层稳定包含常规文件 `README.md`（与源文件字节一致），从 `sdist` 重建 `wheel` 不再出现 `README.md cannot be found` 告警，且 `.dist-info/METADATA` 长描述与直接构建 `wheel` 一致。
2. 当源树 `README.md` 缺失、被过滤出候选清单或为符号链接（含悬空符号链接）/重解析点/多硬链接时，`ResourceSdist.make_release_tree` 在 staging 前 fail-closed 拒绝。
3. 既有 `.ai` 种子资源精准清单、敏感内容排除与对外测试辅助函数签名保持完全不变。

## 风险

- **风险 1（UTF-8 与跨平台换行差异导致 METADATA 误报）**：**缓解**：通过 `raw.decode("utf-8")` + `email.parser.Parser().parsestr(...)` 解析并统一 `\r\n -> \n` 比对，已验证覆盖含非 ASCII UTF-8 字符的 `README.md` 且兼容 Windows CRLF 与 Linux LF。
- **风险 2（Windows 无符号链接权限导致悬空链接分支跳过）**：**缓解**：沿用同文件既有的 `try: symlink_to ... except OSError: pass` 模式，缺失 `README.md` 负向断言全平台无条件执行，悬空符号链接负向断言在 Linux CI（`ubuntu-latest`）与开启开发者模式的 Windows 环境必然执行。

## 证据

### 已验证命令与结果（针对提交 `591d15cddfbbcab617f06eaf67966c971b3d24ab`）

- **完整 AI Flow V1 校验**（`uv run --locked python -m aiflow verify TASK-0224 --actor implementer`，见 `.ai/tasks/TASK-0224/evidence.json`）：**10/10 必需检查全部 `passed`**（`evidence_sha256: 293be0d0ee0d8d84901b097a312840e0b4faab4a8eac4bd170f42296b55e090a`）：
  - `contract` / `scope` / `ruff_check` / `ruff_format_check` / `smoke` / `mypy`（67 source files, 0 issues）：全部 `passed (0)`
  - `unit_tests` / `regression_tests` / `coverage_xml`：**`1,293 passed, 12 skipped`**；`src/aiflow` 综合覆盖率 **`93%`**（16,184 stmts / 5,034 branches）
  - `diff_coverage`：`passed (0)`
- **独立隔离构建实测**：在临时 `--outdir` 执行 `python -m build --no-isolation` 构建 `sdist` 与 `wheel` 并从解包 `sdist` 重建 `wheel`，均返回退出码 `0`、零 `cannot be found` 告警，`direct` 与 `rebuilt` 的 `.dist-info/METADATA` 均满足 `Description-Content-Type: text/markdown` 且规范化后长描述长度 `12,660` 字符与源 `README.md` 完全一致；主仓工作树零污染。
- **聚焦分发集成测试**：`uv run --locked python -m pytest tests/integration/test_resource_bundle_distribution.py -q`：`2 passed`。
- **独立设计复审**：`REV-0001`（`RF-001`）→ 修订并重冻 `spec.md` → `REV-0002 APPROVE`（0 open findings）。

### 未验证场景

- 原生 Linux/POSIX 运行时执行（含悬空符号链接用例及 Windows 冒号文件名用例，推送 PR 后由 `ubuntu-latest` `ai-quality-gate` 执行）。
- 4 个真实 Codex 权限运行测试（未设 `CODEX_TEST_BINARY`）、6 个 Node/npm 外部材料测试（未设 `AIFLOW_NODE_TEST_MATERIALS`）及 2 个其他平台条件跳过用例。

## 审核问题

1. `setup.py`、`MANIFEST.in` 与 `tests/integration/test_resource_bundle_distribution.py` 的改动是否严格落实重新冻结的 `spec.md` 与 `REV-0001 RF-001` / `REV-0002` 设计契约？
2. V1 10/10 证据与 `evidence.json` 是否严格绑定当前提交 `591d15cddfbbcab617f06eaf67966c971b3d24ab`，且零越界改动与零隐私路径泄露？

交付边界五项自检结论：
1. 目标与关键假设清楚：聚焦修复 Issue `#320`（`ResourceSdist` 漏收 `README.md` 及其 fail-closed 守卫与 sdist/wheel 长描述回归验证）。
2. 已核实语言标准库与代码库既有复用机会：复用 `email.parser.Parser`、`module._source_file` 及既有 `test_resource_bundle_distribution.py` 构建测试路径。
3. 各修改模块均采用最简直接实现：仅 1 处白名单 + 3 行 fail-closed 守卫、1 行 `MANIFEST.in` 及 2 个紧凑测试断言辅助函数。
4. 新增辅助函数与守卫分支均有明确需求与 `RF-001` 审查依据，无投机性抽象或配置开关。
5. 仅触及 `allowed_scope` 内的 3 个文件与 `TASK-0224` 账本。

## 推荐结论

推荐 **APPROVE**。`591d15cd` 严格满足 `spec.md`（`REV-0002 APPROVE`），V1 全部 10/10 检查通过（`1,293 passed, 12 skipped`，`93%` 综合覆盖率，`diff_coverage` 通过）且经独立隔离 `python -m build --no-isolation` 实测确认零告警、长描述完全一致，满足记录 `code` 批准与 `aiflow gate` 放行条件。
