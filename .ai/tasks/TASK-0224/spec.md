# Task Specification — TASK-0224

## 目标

修复 Issue `#320`：将 `README.md` 纳入 `setup.py` 中 `ResourceSdist.make_release_tree` 的 `root_files` 白名单并在 staging 前显式执行 fail-closed 存在性与路径安全校验，在 `MANIFEST.in` 显式声明 `include README.md`，同时在 `tests/integration/test_resource_bundle_distribution.py` 复用现有发行构建测试补充 `sdist` 顶层唯一 `README.md`、零 `README.md cannot be found` 告警、缺失/悬空符号链接 `README.md` 拒绝及直接构建 / `sdist` 重建 wheel `.dist-info/METADATA` UTF-8 长描述一致性回归断言，保持既有资源精准清单、安全链接校验与敏感内容排除契约不变。

## 范围

- 允许修改的文件（严格限定于 `task.yaml` 的 3 个 `allowed_scope` 文件）：
  1. `setup.py`：在 `ResourceSdist.make_release_tree`（约 301 行）将 `"README.md"` 加入 `root_files` 白名单（`{"LICENSE", "README.md", "pyproject.toml", "setup.py", "MANIFEST.in"}`）；在保留 `required` 种子清单校验不变的基础上，于 staging（`os.mkdir(base_dir)`）前显式调用 `module._source_file(_SOURCE_ROOT, "README.md")` 并断言 `"README.md"` 存在于规范化后的 `selected` 集合中（否则抛出 `ValueError("source distribution omits README.md")`），从而即使 setuptools 在进入 `make_release_tree` 前过滤掉缺失文件或悬空符号链接，`sdist` 仍严格 fail-closed 拒绝；继续对其余选中文件逐一调用 `module._source_file`；其余构建命令保持不变。
  2. `MANIFEST.in`：在末尾补充 `include README.md`，使源码包声明清单与 `pyproject.toml`（`readme = "README.md"`）及 `setup.py` 白名单保持一致。
  3. `tests/integration/test_resource_bundle_distribution.py`：
     - 保持对外被其他测试复用的辅助函数签名（`_build`、`_installed_bundle`、`_source`、`_wheelhouse`、`_environment`）不变；
     - 在 `_build` 中检查构建输出 `stdout + stderr` 不含 `README.md` 与 `cannot be found` 组合告警；
     - 使用 `email.parser.Parser().parsestr(raw.decode("utf-8"))` 解析 wheel `.dist-info/METADATA`（避免 `BytesParser` 在无 MIME charset 头时破坏 `README.md` 非 ASCII UTF-8 字符），在 `test_offline_distributions_editable_and_incomplete_sdist` 中补充断言：
       - `sdist` 顶层存在唯一 `README.md`（常规文件且全归档无重复），字节内容与源 `README.md` 完全一致，且所有常规文件均不含仓库身份 `identity`；
       - 直接构建（`direct`）与从 `sdist` 重建（`rebuilt`）的 wheel 均不含仓库身份 `identity`、`_bundled_resources` 清单与字节完全一致，且唯一 `.dist-info/METADATA` 的 `Description-Content-Type == "text/markdown"`、长描述非空且规范化换行（`\r\n -> \n`）后与源 `README.md` 一致；
       - 保留既有资源精确清单、敏感内容排除、editable 构建与不完整 `sdist` 拒绝断言不变。
     - 在 `test_setup_guards_links_and_cleanup` 中补充负向回归测试：
       - 删除源树 `README.md` 后构建 `sdist` 必须非零失败并拒绝（`resource path is unavailable`）；
       - 将源树 `README.md` 替换为指向不存在目标的悬空符号链接（沿用同测试既有 `try: symlink_to ... except OSError: pass` 跨平台模式，在支持符号链接的环境与 Linux CI 必然执行）后构建 `sdist` 必须非零失败并抛出 `resource path contains a link or reparse point`。

## 非目标

- 不修改 `src/aiflow/**`、`pyproject.toml`、`README.md`、`uv.lock`、`AGENTS.md`、`.ai/policy/*`、`.ai/bootstrap-mode.yaml`、`setup.py` 的 `required` 种子清单或其他构建类。
- 不新增模块文件或第三方依赖，不发版打 tag 或创建 GitHub Release，不修改历史任务账本。

## 验收条件

1. 聚焦集成测试 `uv run --locked python -m pytest tests/integration/test_resource_bundle_distribution.py -q` 通过；独立临时目录执行 `python -m build --no-isolation` 构建 `sdist` 与 `wheel` 并从 `sdist` 重建 `wheel` 均零 `README.md cannot be found` 告警且 `METADATA` 长描述非空匹配。
2. `uv run --locked ruff check .`、`uv run --locked ruff format --check .`、`uv run --locked mypy`、`git diff --check` 全部通过。
3. `uv run --locked python -m aiflow verify TASK-0224 --actor implementer`（V1 全量 10/10 必需检查，含全量测试、`>=85%` 总/分支覆盖率、diff 覆盖率、`mypy`、Ruff）全部通过。
4. 独立跨家族设计审查与实现审查均为 `APPROVE`（0 open findings），本地 `aiflow gate TASK-0224` 与远端 Linux `ai-quality-gate` CI 全部通过。

## 禁止动作

- 禁止修改 `allowed_scope` 之外的任何文件或历史任务账本。
- 禁止弱化 `ResourceSdist` 白名单、链接/硬链接安全校验或敏感内容排除断言。
- 禁止弱化 CI 门禁、跳过独立审查、调用付费外部 API、推送 tag 或直接推送 `main`。

## 错误行为

- 若 `README.md` 缺失、被 setuptools 过滤出候选清单，或为符号链接（含悬空符号链接）、Windows 重解析点或非单硬链接普通文件，`ResourceSdist.make_release_tree` 必须在 staging 前 fail-closed 拒绝，不得生成缺失 `README.md` 的 `sdist`。
- 若 `sdist` 缺失 `README.md`、出现重复 `README.md`、构建输出含 `README.md` `cannot be found` 告警，或直接/重建 wheel 的 `.dist-info/METADATA` 长描述为空、缺失 `text/markdown` 类型或规范化后与源 `README.md` 不一致，回归测试必须失败。

## 回滚

- 本任务仅限分支 `codex/fix-sdist-readme` 内的 3 个文件，无外部副作用。
- 合入前可直接丢弃分支或 `git revert`；合入 `main` 后可通过单个 `git revert -m 1 <merge_commit>` 完整恢复。
