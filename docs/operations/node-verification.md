# AI Flow Node 本地验证

对应普通 wheel 的封闭 profile `agent-bridge-node@1`（Policy `3.1.0`、evidence `3.1`）与 `agent-bridge-node@2`（Policy `3.2.0`、本地 V2），限 Windows x64、CPython 3.11、本地 NTFS。目标 Node CI、combined Gate 与真实 `agent-bridge` 接入仍待验收（见[维护收尾与待办](maintenance-status.md#版本与用途)）。

## 初始化与任务前置条件

Node 须显式提供只含四份完整同版本 Policy（`hard-rules.yaml`、`routing.yaml`、`verification-levels.yaml`、`permissions.yaml`）的 `--policy-candidate-root`，且根 `package.json` 须有非空 `name` 及 `check`/`build`/`test` 脚本，按[初始化用法](initialization.md)执行 `init preview`/`apply`（`@1` 拒绝 V2、`--check`、`--finalize` 与 `--ci`）。

## 显式准备材料与 V0/V1 运行

在 `.ai/tasks/TASK-ID/logs/node-payload/PREPARATION-ID/` 仅放置 `node/`（`node.exe`、`npm.cmd` 与完整官方 `node_modules/npm/`）及 `dependencies/node_modules/`（固定版本 Node `24.20.0`、npm `11.13.0`、Vitest/coverage-v8 `4.1.10`、Vite `8.2.1`），由普通安装 Python 调用 `prepare_node_materials(root, task_id, payload_root=...)` 生成不可覆盖 `node-prepared/<SHA256>/` 清单（20,000 项 / 512 MiB / 单文件 128 MiB 上限），再运行：

```text
python -m aiflow verify TASK-ID --actor <ACTOR> --node-materials <SHA256>
python -m aiflow status TASK-ID
python -m aiflow gate TASK-ID
```

- **V0 检查**：`contract`、`scope`、`smoke`、`node_build`、`node_check`、`diff_whitespace`。
- **V1 检查**：完整 V0 + `ts_coverage`、`ts_total_lines`（全部 tracked `src/local/**/*.ts` ≥ 85%）、`ts_diff_lines`（changed executable lines ≥ 90%，整数截断判定）。
- **进程与消费边界**：受限 Job Object 与净化环境（`--offline`、`vitest run --no-cache --configLoader=native`）；`recheck_node_evidence` 为唯一只读事实重核入口。

## Revision 2 local V2

`agent-bridge-node@2`（Policy `3.2.0`）支持普通安装本地 Node V2：初始化与材料准备后保存独立 Verifier context，生成单次 action 批准并运行五项 installed mutation pairs（原件保留于 `IMUT-*` 目录），随后：

```text
python -m aiflow verify TASK-ID --actor <VERIFIER> --node-materials <SHA256> --installed-mutations IMUT-<16-lowercase-hex>
python -m aiflow verify TASK-ID --actor <SAME-VERIFIER> --finalize
```

首条命令绑定空 Node 角色并写入不可变 pre evidence；记录独立 implementation review 后运行 `--finalize` 重放原件并定稿（不重跑 suite/mutation），失败或中断的 IMUT claim 不可复用。
