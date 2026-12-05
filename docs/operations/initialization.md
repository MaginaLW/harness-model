# AI Flow 非覆盖初始化

普通 wheel 提供 `init install`、`upgrade`、`uninstall`、`preview`、`apply`、`inspect`、`migration-plan` 与 `render-python-policy`，支持 `native-python-v1`、`agent-bridge-node@1` 与 `agent-bridge-node@2`。目标须为已有 Git 提交且尚无 `.ai` 的普通工作树；支持 Windows x64（CPython 3.11、本地 NTFS）与 POSIX / Linux（CPython >= 3.11）。可编辑安装不内置资源（离线或源码环境可通过 `--bundle-root` 指定已校验[资源包](resource-bundle.md)目录）。

## 快速接入、升级与安全卸载（推荐）

```text
python -m aiflow init install --target <TARGET> --with-agents --with-ci --dry-run
python -m aiflow init install --target <TARGET> --with-agents --with-ci
python -m aiflow init upgrade --target <TARGET> --dry-run
python -m aiflow init upgrade --target <TARGET>
python -m aiflow init uninstall --target <TARGET> --dry-run
python -m aiflow init uninstall --target <TARGET> [--keep-history | --purge-history] [--force]
```

- **`init install`**：自动探测 Python 布局（`--cov-target/--source` → `pyproject.toml` `[tool.coverage.run].source` → `[project].name` 匹配 → `src/` 唯一子包，歧义时 fail-closed），在仓外临时目录渲染便携 Policy 并原子写入 `.ai/`；默认 `--reviewer self-install`（输出显式标明 `independent_approval: false`）。`--with-agents` 与 `--with-ci` 使用带 SHA-256 校验的托管区块/头，冲突前置拒绝。
- **`init upgrade`**：拒绝非托管 `.ai/` 与损坏安装；全量只读预检（拒绝符号链接、重解析点、多硬链接、大小写冲突与超限目录）后非跟随链接原子替换并最后更新 `.ai/init-complete.json`。默认拦截本地修改的托管对象（需显式 `--force`），绝不修改 `.ai/repository-id`、`.ai/tasks/**`、`.ai/mutations/**` 及未知文件（损坏标记与占路径的未知文件即使 `--force` 也硬拦截）。
- **`init uninstall`**：拒绝非托管 `.ai/`；有历史时须显式选择 `--keep-history` 或 `--purge-history`，先撤销 `.ai/repository-id` 再删 `.ai/init-state.json`，绝不删除未知文件或损坏标记。

## 底层手动流程：预览、审核与应用

```text
python -m aiflow init preview --target <TARGET> --profile <native-python-v1|agent-bridge-node@1|agent-bridge-node@2> [--policy-candidate-root <POLICY_DIR>]
python -m aiflow init apply --target <TARGET> --preview <PREVIEW_JSON> --policy-review <REVIEW_JSON> [--policy-candidate-root <POLICY_DIR>]
python -m aiflow init inspect --target <TARGET>
python -m aiflow init migration-plan --target <TARGET> --profile <PROFILE> [--policy-candidate-root <POLICY_DIR>]
```

- `preview` 零写入输出预览 JSON（保存为目标仓外无 BOM UTF-8 `<PREVIEW_JSON>`）；内容审核后保存含 `schema_version`、`kind: "aiflow-policy-review"`、`preview_sha256`、`repository_id`、`profile`、`policy_version`、`policies`、`reviewer`、`outcome: "APPROVE"` 的 `<REVIEW_JSON>`。
- `apply` 重核预览与材料后非覆盖创建，最后发布 `.ai/repository-id`；中断后仅可凭原预览/审核恢复精确 partial，不得删 `init-state.json` 重装。Node profile 与本地 V0/V1/V2 见[Node 验证](node-verification.md)。

## 外部 Python 仓库便携验证

```text
python -m aiflow init render-python-policy --output-dir <POLICY_DIR> --cov-target <COV_TARGET> --source <SOURCE_DIR> [--bundle-root <BUNDLE_DIR>]
```

- `--output-dir` 须为尚不存在的新路径（拒绝 `..` 与链接）；仅改写 `verification-levels.yaml` 的 `--cov=<COV_TARGET>` 与 `aiflow.coverage_check --source ...`，保持其余三份 Policy 与 `85%`/`90%` 门槛不变，在临时目录完成 Schema/V0/V1/V2 解析后原子写入并输出摘要。
- 目标 CI 参考 [external-python-ci.yml](../../examples/adoption/external-python-ci.yml) 接入 `validate`、`verify --ci`、`gate` 与 `python -m aiflow.closeout_check`（严禁复制本仓 `tools/ci/resolve_task.py` 或 `.ai/bootstrap-mode.yaml`）。
