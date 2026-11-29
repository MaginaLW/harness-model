# AI Flow 非覆盖初始化

[PR #140](https://github.com/MaginaLW/harness-model/pull/140) 引入 Python 非覆盖初始化；[PR #143](https://github.com/MaginaLW/harness-model/pull/143) 增加 Node profile 和本地 V0/V1。

普通 wheel 提供 `init install`、`upgrade`、`uninstall`、`preview`、`apply`、`inspect`、`migration-plan` 与 `render-python-policy`，支持 `native-python-v1`、`agent-bridge-node@1` 与 `agent-bridge-node@2`。目标均须是已有提交的普通 Git 工作树，首次接入尚无 `.ai`。Python profile 要求 Python 源码及 `[project].name`，根目录不能有 `package.json`；Node profile 要求根 `package.json` 的非空 name 和 check/build/test 脚本，以及显式输入的四份完整 `3.1.0`（`@1`）或 `3.2.0`（`@2`，本地 Node V2）Policy。写入支持 Windows x64（CPython 3.11、本地 NTFS）及 POSIX / Linux（CPython >= 3.11）；[Node 本地 V0/V1](node-verification.md)与[普通安装的本地 Node V2](node-verification.md#revision-2-local-v2)已提供，真实 agent-bridge 采用另行交付。

可从 [GitHub Releases](https://github.com/MaginaLW/harness-model/releases) 获取附带 `SHA256SUMS.txt` 的普通 wheel，或按[资源包说明](resource-bundle.md)从源码构建并安装。可编辑安装没有内置资源，不会隐式读取源码仓 `.ai`（离线或源码环境可通过 `--bundle-root` 显式传入已校验资源包目录）。运行材料中的绝对路径只保存在本地，手工预览和审核文件放在目标仓之外。

## 快速接入与安全取消（推荐）

面向外部 Python 仓库的一键接入与对称卸载封装了上述底层安全原语，省去手工渲染策略、仓外保存预览与手拼 `policy-review.json` 的步骤，同时保持全部防覆盖、防链接与前置诊断约束不变：

```text
# 先零写入预览自动探测结果与将创建的文件
python -m aiflow init install --target <TARGET> --with-agents --with-ci --dry-run

# 一键原子接入 .ai/，并可选托管 AGENTS.md 规则区块与外仓 Python CI 工作流
python -m aiflow init install --target <TARGET> --with-agents --with-ci
```

- **Python 布局自动探测**：未传 `--policy-candidate-root` 时，按 `显式 --cov-target/--source` → `pyproject.toml` 的 `[tool.coverage.run].source` → `[project].name` 对应 `src/<pkg>`/`lib/<pkg>`/`<pkg>` → `src/` 唯一子包的顺序自动解析并在仓外临时目录渲染便携 Policy；遇到多包或歧义时 fail-closed 列出候选项，提示显式传入 `--cov-target` 与 `--source`。
- **治理边界**：`init install` 默认以 `--reviewer self-install` 生成与本次预览摘要绑定的 `.ai/policy-review.json`，返回值明确标示 `independent_approval: false`；它只绑定本地初始化输入，不替代目标仓库规则要求的独立人工审批（需要独立线下审核时请继续使用下文 `preview` + `apply`）。
- **可选托管附属文件**：`--with-agents` 以带正文 SHA-256 的 HTML 注释标记（`<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=... -->`）非覆盖创建或追加到 `AGENTS.md`；`--with-ci` 仅支持 `native-python-v1`，以带 SHA-256 托管头的注释非覆盖创建 `.github/workflows/ai-flow-python-gate.yml`。两者的冲突均在写入 `.ai/` 之前前置拒绝，绝不留下半完成现场。

**快速安全取消 / 分档卸载：**

```text
# 零写入查看将被删除、保留或拦截的原因
python -m aiflow init uninstall --target <TARGET> --dry-run

# 尚未产生历史且未修改托管文件时，一键恢复至接入前状态
python -m aiflow init uninstall --target <TARGET>

# 已有任务/变异历史（.ai/tasks 或 .ai/mutations）时二选一显式处置：
python -m aiflow init uninstall --target <TARGET> --keep-history    # 仅卸载托管配置，完整保留历史与未知文件
python -m aiflow init uninstall --target <TARGET> --purge-history   # 经全量安全预检后彻底清理历史与托管配置
```

- **安全边界**：`uninstall` 拒绝触碰无初始化标记的非托管 `.ai/` 仓库（如 `harness-model` 本仓），绝不删除非托管 `AGENTS.md`、非托管同名 CI 文件或 `.ai/` 内未知文件；托管文件被修改或 `init-state.json` 损坏时默认拒绝并列出路径，须显式加 `--force` 方可移除已改托管对象（损坏的 `AGENTS.md` 标记或损坏 CI 托管头在 `--force` 下仍拒绝删除，以防误伤用户文件）。
- **预检与逆序删除**：任何删除前先完成全量只读预检（拒绝符号链接、重解析点、多硬链接及超 50,000 条目目录），执行时先撤销 `.ai/repository-id`、最后删除 `.ai/init-state.json` 再清理空目录。使用 `--keep-history` 后 `.ai/init-state.json` 已被移除，剩余历史目录不再被二次 `uninstall` 自动删除。

**托管资源安全升级（`aiflow init upgrade`）：**

```text
# 先零写入查看升级计划、待更新/新增文件、保留项与拦截原因
python -m aiflow init upgrade --target <TARGET> --dry-run

# 无本地修改时安全升级已托管资源（若无需变更则零写入返回 status: "up_to_date"）
python -m aiflow init upgrade --target <TARGET>

# 存在本地修改的托管文件且确认以规范目标版本覆盖时显式传入 --force
python -m aiflow init upgrade --target <TARGET> --force
```

- **保留不变量**：`init upgrade` 严格拒绝非托管 `.ai/`（如 `harness-model` 本仓）及半完成或元数据损坏的安装；无论是否传入 `--force`，绝不修改 `.ai/repository-id`（UUID 保持原字节），绝不触碰 `.ai/tasks/**`、`.ai/mutations/**`、未知用户文件及非托管 `AGENTS.md`/CI，也不会自动创建原先未安装的 `AGENTS.md` 或 CI 工作流。
- **保守默认拦截与硬边界**：若已安装的托管 `.ai/` 资源、`init-state.json`/`policy-review.json`/`init-complete.json`、托管 `AGENTS.md` 区块或托管 CI 工作流正文偏离记录 SHA-256，默认模式零写入拦截（`--dry-run` 返回 `status: "blocked"`，非 `--dry-run` 抛出 `INITIALIZATION_UPGRADE_BLOCKED` 并列出 `modified_managed_files`），须显式传 `--force` 方可覆盖已改托管对象（`AGENTS.md` 仍保留标记外的全部用户内容）。损坏的 `AGENTS.md` 标记、损坏的 CI 托管头以及占据新托管目标路径的未知文件在 `--force` 下仍硬拦截，绝不覆盖或删除。
- **布局与 Profile 提示**：未传 `--profile` 时沿用已安装 `init-state.json` 的 profile（禁止 Python 与 Node 跨生态原地切换；Node profile 须显式传入 `--policy-candidate-root`）。对 `native-python-v1`，未传 `--policy-candidate-root` 时复用 `init install` 相同的布局自动探测在仓外临时目录渲染便携 Policy；若目标仓当初以自定义 `--cov-target`/`--source` 或 `--policy-candidate-root` 初始化，升级时应传入相同参数并先用 `--dry-run` 核对差异。
- **治理边界与写入顺序**：与 `init install` 对称，默认以 `--reviewer self-upgrade` 生成规范化 `.ai/policy-review.json` 并同步更新 `.ai/init-state.json` 与 `.ai/init-complete.json`（输出明确标示 `self_generated: true`、`independent_approval: false`）；全程采用全量只读预检（拒绝符号链接、重解析点、多硬链接、大小写冲突与超限目录）和非跟随链接原子替换，最后更新 `.ai/init-complete.json` 以保证中途失败可安全恢复。

## 底层手动流程：预览与审核

```text
python -m aiflow init preview --target <TARGET> --profile native-python-v1
```

Node profile 必须显式使用候选 Policy：

```text
python -m aiflow init preview --target <TARGET> --profile agent-bridge-node@1 --policy-candidate-root <POLICY_DIR>
```

Node 候选目录只能包含完整同版本的 `hard-rules.yaml`、`routing.yaml`、`verification-levels.yaml`、`permissions.yaml`，只有 verification Policy 声明 Node profile。Node 不使用默认 Python 种子；apply 同时传入同一 `--policy-candidate-root <POLICY_DIR>`，migration-plan 同时传入 Node profile 和该目录。

预览输出单个 JSON 对象，本身不写文件。调用者将原始 JSON 以 UTF-8、无 BOM 保存到 `<PREVIEW_JSON>`，核对目标 Git 根、HEAD、清单、拟建 UUID、资源和四份 Policy 的哈希。Windows PowerShell 的默认重定向可能使用其他编码，保存时须明确编码。若需采用候选 Policy，四份文件必须同目录、完整且相互兼容，给 preview/apply 同时传入 `--policy-candidate-root <POLICY_DIR>`；默认种子仅供审阅，不是目标授权。

取得目标规则要求的内容审核后，创建审核 JSON。字段必须精确对应原预览：

```python
decision = {
    "schema_version": "1.0",
    "kind": "aiflow-policy-review",
    "preview_sha256": preview["preview_sha256"],
    "repository_id": preview["repository_id"],
    "profile": preview["profile"],
    "policy_version": preview["policy"]["policy_version"],
    "policies": [
        {"path": item["path"], "sha256": item["sha256"]} for item in preview["policy"]["files"]
    ],
    "reviewer": "<REVIEWER_LABEL>",
    "outcome": "APPROVE",
}
```

将结果以 UTF-8、无 BOM 保存为目标仓外的 `<REVIEW_JSON>`。摘要和 reviewer 标签只绑定输入，不认证审核人或产生执行权限；不得凭生成此 JSON 代替实际批准。

## 应用、恢复和检查

```text
python -m aiflow init apply --target <TARGET> --preview <PREVIEW_JSON> --policy-review <REVIEW_JSON>
python -m aiflow init inspect --target <TARGET>
python -m aiflow init migration-plan --target <TARGET> --profile native-python-v1
```

apply 重核原预览和材料，只创建固定清单内的新对象，以最后无覆盖发布 `repository-id` 标识完成。`.ai` 内未知文件、无法对应同一预览的安装、链接、资源或 Git 基线变化会拒绝；不会覆盖或清理现场。安装不复制源仓身份、历史、维护模式或授权。

中断后保留原预览、审核和全部现场，再执行相同 apply；只有精确可验证的 partial 才会补建缺项并保留同一 UUID。完成重放不写字节或时间戳。不要删除 pending/state 来制造全新安装，不要对有历史的仓重复应用旧预览。普通治理命令会拒绝未完成或资源已改变的新式安装；完整安装允许创建和读取目标自己的 task 历史，但产生历史后旧预览的 apply 会拒绝。legacy 无安装标记仓保持原行为。

inspect 和 migration-plan 只报告状态、文件差异与历史存在性，不自动恢复、迁移或删除。升级 Python 包不会暗改目标 Policy 或 Schema。未知或修改后的对象需要目标负责人按当前规则处理。

Windows 句柄在创建和身份发布期间保持对象保护；祖先目录仅需 TRAVERSE/READ_ATTRIBUTES，不要求系统 Temp 的 LIST_DIRECTORY。实际目标根和安装目录保留目录访问与共享约束。

POSIX / Linux 使用持有目录文件描述符（`dir_fd`）及 `O_NOFOLLOW | O_CLOEXEC`（目录附加 `O_DIRECTORY`，新建文件附加 `O_CREAT | O_EXCL`）拒绝符号链接和既有对象覆盖，并通过同目录 `link`、`unlink` 与 `fsync` 原子无覆盖发布 `.ai/repository-id` 后复核对象标识（`st_dev`、`st_ino` 与 `st_nlink == 1`）。POSIX 不提供 Windows 风格打开句柄共享排他锁，不防备同用户并发写入。

初始化只校验固定验证合同的结构，不准备工具或依赖、不探测 Node/npm、不运行 suite，也不证明目标验证已可执行。Node 本地 V0/V1 须显式准备绑定材料并完成任务验证、审核批准及 Gate，见[Node 验证](node-verification.md)。普通安装的本地 Node V2（`agent-bridge-node@2`）已在 `main` 交付（见[Revision 2 local V2](node-verification.md#revision-2-local-v2)）；目标 Node CI、combined Gate、真实 `agent-bridge` 接入以及 installed 外仓 Python V2 当前仍未验收／不受支持。

这些边界不提供整棵 Git 工作树的原子锁、恶意同用户代码沙箱或断电事务保证。完整跨仓步骤见[接入方案](sdk-and-engine-plan.md#完整引擎跨仓初始化)。

## 外部 Python 仓库便携验证

默认内置的 `native-python-v1` 种子 Policy（`2.6.0`）面向本仓 `src/aiflow` 与 `tools/ci/check_coverage.py`。外部 Python 仓库通过 `TASK-0192` 交付的便携 Python 验证接入时，可使用非覆盖渲染命令从内置或指定资源包直接生成四份同版本候选 Policy，再在 `init preview`、`init apply` 与 `init migration-plan` 中传入 `--policy-candidate-root <POLICY_DIR>`（按上文保存目标仓外的 `<PREVIEW_JSON>` 与 `<REVIEW_JSON>`）：

```text
python -m aiflow init render-python-policy --output-dir <POLICY_DIR> --cov-target <COV_TARGET> --source <SOURCE_DIR>
```

- `--output-dir` 必须指向尚不存在的新目录（不可含 `..` 遍历，且父目录须为真实普通目录，拒绝符号链接、重解析点或既有目标）。
- `--cov-target` 须满足覆盖率目标白名单（如 `sample_pkg` 或 `src/sample_pkg`）；`--source` 至少传一次且可重复指定多个仓库内相对源码目录（如 `--source src/pkg_a --source src/pkg_b`），按首次出现顺序去重。
- 可选 `--bundle-root <BUNDLE_DIR>` 用于可编辑安装或离线指定已校验资源包目录。
- 渲染仅改写 `verification-levels.yaml` 中测试命令的 `--cov=aiflow` 为 `--cov=<COV_TARGET>`，并将 `diff_coverage` 改写为 `["{python}", "-m", "aiflow.coverage_check", "--run-dir", "{run_dir}", "--base", "{base_commit}", "--source", ...]`；其余三份策略（`hard-rules.yaml`、`routing.yaml`、`permissions.yaml`）、允许命令/环境变量及 `85%` / `90%` 覆盖率门槛均保持原字节不变。
- 命令先在临时目录以资源包 Schema 完成四份策略与 `V0` / `V1` / `V2` 验证计划的完整解析校验，再原子创建 `<POLICY_DIR>` 并以非覆盖模式写入规范化 UTF-8/LF 文件，最后输出确定性 JSON 摘要（`schema_version`、`kind`、`policy_version`、`semantic_sha256`、`cov_target`、`sources`、`files`）。
- 目标 CI 可参考[外仓 Python CI 参考工作流](../../examples/adoption/external-python-ci.yml)接入 `aiflow validate`、`aiflow verify --ci` 与 `aiflow gate`，并在合入后的 `MERGED` 收尾 PR 中直接通过已安装包的 `python -m aiflow.closeout_check` 校验账本收尾（按 `aiflow status <TASK-ID> --format json` 的只读 `current_state` 分流）；不得复制本仓 `tools/ci/resolve_task.py` 或 `.ai/bootstrap-mode.yaml`。
