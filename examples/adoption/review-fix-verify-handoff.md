# Review–Fix–Verify 轻量交接样例

用于在目标项目既有任务入口中组织可换工具的技术交接；这是待填文本样例，不是 AI Flow Schema、CLI 或第二套账本（现行 `review-record` Schema 不接受拟议字段）。

## 1. 交接请求（实施者）

```text
原任务：<既有任务/PR 引用> | 授权与边界：<允许范围、禁止动作>
仓库与版本：<repo> base=<SHA> candidate=<SHA/diff> dirty=<files|none>
规则来源：<实际读取的入口及版本> | 验收与已执行检查：<命令、被测版本、摘要>
审查关注点与预算：<限定文件、关注点、最多条数>
```

## 2. 审查结果（Reviewer）

```text
状态：<completed|incomplete|tool_unavailable|timeout> | 来源：<产品、引用，不可核实写 unknown>
覆盖与未审部分：<实际文件与限制>
Findings：<来源定位、file:line、证据/复现、影响、原始严重度、建议验证；无问题须明示并保留限制>
```

## 3. 修复交接（Fixer）与独立复核（Verifier）

```text
原 Finding 处理：<接受|拒绝|重复|延期及依据> | 修复前后：<before -> after SHA/diff>
允许范围与验证：<命令、被测版本、退出码、摘要、剩余未验证项>
独立复核：<不同会话/来源、逐 Finding 结论、最新新鲜度、可交接/仍阻塞（非 push/merge 授权）>
```

外部评论或 Finding resolved 不替代正式复核或 `aiflow review record` / `gate`；缺失模型/费用/人时一律保持 `unknown`。
