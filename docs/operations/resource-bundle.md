# AI Flow 资源包

普通 wheel 内置版本化资源包（15 份 Schema、四份待目标审核的 Policy `2.6.0` 种子与规格模板；规范化 UTF-8/LF 字节及 SHA-256 清单，资源版本 `1.0` 兼容 CLI `0.5.1`），只提供分发与只读校验 API，不自动创建目标 `.ai`、身份或授权。

## 构建与读取

使用隔离环境与锁定依赖（`pyproject.toml` 已配置 `[tool.uv] link-mode = "copy"`；可编辑安装不提供 `_bundled_resources`，分发验收须构建实际 wheel）：

```powershell
uv sync --locked --all-extras
.\.venv\Scripts\python.exe -m build --no-isolation --wheel --outdir "<EMPTY_WHEEL_DIR>"
.\.venv\Scripts\python.exe -m build --no-isolation --sdist --outdir "<EMPTY_SDIST_DIR>"
```

安装 wheel 后可在源码树外读取并校验完整清单（manifest ≤ 64 KiB、单文件 ≤ 1 MiB、总量 ≤ 4 MiB）：

```python
from importlib.resources import files
from aiflow.resource_bundle import read_bundle

manifest, resources = read_bundle(files("aiflow").joinpath("_bundled_resources"))
```

复用旧 `.venv` 遇到 `unknown RECORD path` 时按 [Quickstart](quickstart.md#环境自检与常见问题) 重装或新建 `.venv`；初始化入口见[非覆盖初始化](initialization.md)。
