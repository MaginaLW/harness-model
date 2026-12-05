# 应用自管 SDK 与完整引擎跨仓初始化方案

本文记录两条互不依赖路线的边界与验收要求，当前状态以[维护收尾与待办](maintenance-status.md)为准。

## 应用自管 SDK 客户端

首版薄 Python 客户端（`src/aiflow/sdk_review.py`，可选依赖 `uv sync --extra dev --extra sdk`）支持“固定候选 commit + 显式 `docs/**` 输入 → 单次只读审核 → 返回结构化结果与受限回执”，默认关闭且不发现/附着已有 Desktop 会话，不授权写操作、真实评分或后台常驻。

```console
python -m aiflow.sdk_review --candidate <CANDIDATE-SHA> --reference <REFERENCE-SHA> --document docs/<DOC>.md --reference-document docs/<REF>.md --question "<QUESTION>" --output build/sdk-review/run-1
```

- 仅当明确传入 `--execute`（及可选 `--global-instructions-sha256`）时才在只读/无工具网络预设下启动单次 Codex SDK `0.163.0` turn（120 秒上限）；`aiflow review context --stage implementation` 另提供默认关闭的 `--sdk-review-enable-once` 可选节点。
- 返回结果与 token 用量仅作材料，不自动创建正式 review、批准或执行授权（详见 [Hooks](hooks.md)）。

## 完整引擎跨仓初始化

面向外部仓库的一键安装、升级、卸载、便携 Policy 渲染与 Node 本地 V0/V1/V2 已交付（见[初始化用法](initialization.md)、[资源包](resource-bundle.md)、[Node 验证](node-verification.md)）；目标仓须使用自己的 `.ai/repository-id`、治理模式与 CI 质量门（参考 [external-python-ci.yml](../../examples/adoption/external-python-ci.yml)），不复制本仓身份、历史账本或维护标记。真实 `agent-bridge` 目标应用、目标 Node CI 与 combined Gate 仍待另行验收。
