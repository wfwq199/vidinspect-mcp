# Contributing · 参与开发

## Development setup · 开发环境

Use a clean checkout with Python 3.11+ (3.12 recommended), FFmpeg and ffprobe. Manager requires Windows and Tkinter. Do not develop in a live installation. Keep personal configuration and credentials outside the checkout.

在干净副本中执行以下命令。安装依赖时可能需要联网，测试无需真实 API 密钥。不要在运行中的实例里执行测试。

~~~sh
python -m venv mcp/.venv
~~~

Windows PowerShell

~~~powershell
.\mcp\.venv\Scripts\python.exe -m pip install -e ".\mcp[dev]"
.\mcp\.venv\Scripts\python.exe qa/run.py
~~~

macOS / Linux

~~~sh
mcp/.venv/bin/python -m pip install -e './mcp[dev]'
mcp/.venv/bin/python qa/run.py
~~~

The runner tests MCP on every platform and Manager on Windows. Use --suite mcp or --suite manager for a subset. Tests use loopback ports and fixture media. The Python audit hook in qa/sitecustomize.py blocks selected non-loopback Python socket operations. It is not a network sandbox for external binaries. Never put real credentials or private video links in fixtures.

## Changes · 修改约定

- Keep package dependencies in [pyproject.toml](mcp/pyproject.toml). Run pip install -r requirements.txt from the mcp directory only.
- Try new models through the Manager custom model list first. For a built-in model, check project availability, parameter support and authorization in both profiles. Keep changes to defaults explicit.
- Add verified prices in [gemini_prices.json](mcp/video_mcp/gemini_prices.json) with their effective date, source and units. Prices alone do not enable a model. Leave costs unknown if the rate or token counts cannot be verified. Cover budget and receipt handling with synthetic tests.
- Include regression tests and update user-facing help, both READMEs and the relevant changelog. Report the OS, Python version, test command and any untested surfaces.
- See [SECURITY.md](SECURITY.md) for private reporting. Do not include credentials, reports, cookies, ticketed URLs or databases in a pull request.

新增模型先在管理器中试用自定义模型。定价表仅用于费用估算。变更默认值或权限时，请说明影响，使用模拟数据补充预算和授权测试。提交时注明平台、Python 版本、测试结果和未验证范围，更新中英文说明。

## Releases · 发布

Use the source root containing mcp, manager and qa. Keep validation logs and build environments outside it. Before publishing, verify the project name and repository URL, activate a private reporting channel and inspect the archive. Distribute source ZIPs and SHA-256 files as release assets. Avoid committing generated bundles.
