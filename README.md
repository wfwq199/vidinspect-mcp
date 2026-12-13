# VidInspect MCP

[![Tests](https://github.com/wfwq199/vidinspect-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/wfwq199/vidinspect-mcp/actions/workflows/ci.yml) ![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB) [![License MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

简体中文 · [English](README_EN.md) · [更新日志](CHANGELOG.md) · [安全策略](SECURITY.md)

**让 AI 助手按时间线解读视频，遇到关键细节时回看原始画面。** 输入视频链接或本地文件，助手可以查找已有报告，按时间提取关键帧，或用 Gemini 分析画面、对白、背景音乐和剪辑节奏。

**没有 Gemini 密钥也能开始。** 通过本机 MCP 提取画面，交给支持图片输入的客户端和模型查看。本机使用无须域名、公网部署或 OpenAI API 密钥。

## 选择使用方式

| 我想做什么 | Gemini 密钥 | 连接方式 |
| --- | --- | --- |
| 看某一段的画面、辨认屏幕文字 | 无需 | 本机 MCP，通过 `zoom_in_frames` 返回图片 |
| 按字幕和音频特征整理时间线 | 无需 | 本机 MCP，使用本地引擎 |
| 结合画面和声音生成完整报告 | 需要 | 本机 MCP，使用 Gemini |
| 在 Windows 窗口里操作 | 预览和导出关键帧无需，生成视频报告需要 | 独立运行 [Manager](manager/README.md) |
| 从 ChatGPT 等远程客户端访问 | 取决于所用引擎 | [远程接入](mcp/README.md#remote-access)，需要客户端可访问的 HTTPS 地址和认证 |

本机取帧不会调用 Gemini。客户端可能把图片发送给它使用的云端模型，处理私密视频前请先确认数据去向。网络视频仍可能需要下载。

![视频分析页，选择文件、画质和时间范围](docs/images/video-analysis.png)

## 获取源码和依赖

1. 用 Git 克隆仓库，或解压源码 ZIP 并在包含 `mcp` 和 `manager` 的目录打开终端。使用 Git 时执行以下命令。

   ~~~sh
   git clone https://github.com/wfwq199/vidinspect-mcp.git
   cd vidinspect-mcp
   ~~~

2. 安装 Python 3.11 或更高版本，推荐 3.12。Windows 管理器需要 Tkinter。首次安装依赖需要联网。
3. 如果还没有 FFmpeg，选择对应系统的命令。安装后重新打开终端，确认 `ffmpeg -version` 和 `ffprobe -version` 都能显示版本。

- [Windows · WinGet](https://github.com/microsoft/winget-pkgs/tree/master/manifests/g/Gyan/FFmpeg) — `winget install --id Gyan.FFmpeg --exact`
- [macOS · Homebrew](https://formulae.brew.sh/formula/ffmpeg) — `brew install ffmpeg`
- [Ubuntu · APT](https://packages.ubuntu.com/noble/ffmpeg) — `sudo apt update && sudo apt install ffmpeg python3-venv`

## 安装 VidInspect MCP

### Windows · PowerShell

如果安装的是 Python 3.11，把第一行的 `-3.12` 换成 `-3.11`。

~~~powershell
py -3.12 -m venv .\mcp\.venv
.\mcp\.venv\Scripts\python.exe -m pip install -e .\mcp
if (!(Test-Path .\mcp\.env)) { Copy-Item .\mcp\env_example.txt .\mcp\.env }
.\mcp\.venv\Scripts\vidinspect-check.exe --strict
~~~

### macOS / Linux

~~~sh
python3 -m venv mcp/.venv
mcp/.venv/bin/python -m pip install -e ./mcp
test -e mcp/.env || cp mcp/env_example.txt mcp/.env
mcp/.venv/bin/vidinspect-check --strict
~~~

`--strict` 检查核心依赖，不验证密钥或客户端连接。部分网站还需要 yt-dlp 或 Deno。只用桌面版可直接跳到 [Windows 管理器](#windows-管理器)。

网页能看，视频链接却打不开？请查看[在线视频代理与 DNS](#在线视频代理与-dns)。

## 接入本机 MCP 客户端

在客户端的 MCP 配置中加入对应条目，保留其他服务器。将两处路径换成实际**绝对路径**。客户端通过 STDIO 启动服务，无须另开服务器窗口。

- **Windows** 使用下方示例的路径格式。
- **macOS / Linux** 将 `command` 改为 `/实际路径/mcp/.venv/bin/python`，将 `args` 中的路径改为 `/实际路径/mcp/stdio_server.py`。

**Claude Desktop / Cursor · JSON**

~~~json
{
  "mcpServers": {
    "vidinspect": {
      "command": "C:/path/to/mcp/.venv/Scripts/python.exe",
      "args": ["C:/path/to/mcp/stdio_server.py"]
    }
  }
}
~~~

**Codex · TOML**

~~~toml
[mcp_servers.vidinspect]
command = "C:/path/to/mcp/.venv/Scripts/python.exe"
args = ["C:/path/to/mcp/stdio_server.py"]
~~~

保存后重启客户端，让助手调用 `check_environment`。能收到环境报告就表示已经连通。若找不到工具，请检查[客户端配置和工作目录](mcp/README.md#connection-and-privacy)。

### 第一次使用

**先试取帧，无需密钥。** 把下面的路径替换为一段至少 5 秒的本地视频。支持图片结果的客户端应能收到一张四帧拼图。

> 请用 `zoom_in_frames` 从 `C:/Videos/demo.mp4` 的前 5 秒取 4 帧，设 `pad_sec=0`，查看拼图后描述画面变化。不要调用 Gemini。

**再试时间线报告。** 在 `mcp/.env` 中按需修改已有配置，保存后重启客户端。密钥只保存在本机，切勿写进客户端示例或发到聊天中。

- 本地分析可设 `VIDEO_MCP_DEFAULT_ENGINE=local`，使用字幕和音频特征。
- Gemini 分析可保留默认的 `VIDEO_MCP_DEFAULT_ENGINE=auto`，在 `GEMINI_API_KEY_FREE=` 后填入 Free 项目的密钥。

> 先查这个视频有没有可用的历史报告。需要重新分析时按时间线整理主要内容，提取关键帧核对重要画面。未经确认不要使用付费 API。

默认手动查询进度。提交后可以问“分析到哪一步了？”，也可以一开始就要求助手等到完成。长报告可分段续读。

## Windows 管理器

安装完成后在项目根目录执行以下命令。桌面版无需接入 MCP 客户端或安装开机任务。

~~~powershell
if (!(Test-Path .\manager\manager.json)) { Copy-Item .\manager\manager.example.json .\manager\manager.json }
.\manager\start-manager.cmd
~~~

打开“关键帧”即可本地取帧。要生成视频报告，先在“模型与 API”中选择 free，验证并保存密钥。进入“视频分析”，选好文件后点击“计算采样”，确认时间范围再开始分析。单次选择优先于项目设置，项目参数留空时沿用通用值。

![通用、Free 和 Paid 参数及保存后预览](docs/images/analysis-settings.png)

## 在线视频代理与 DNS

本地文件取帧无须设置代理。若浏览器能看视频，MCP 却无法读取链接，请检查**运行 MCP 的电脑**。视频下载器不会自动读取 Windows 系统代理设置。

1. 如果需要上游代理，在 `mcp/.env` 中加入 `VIDEO_MCP_UPSTREAM_PROXY=http://127.0.0.1:7890`。这是示例，请换成实际的 HTTP 或 HTTPS 代理地址。仅支持 SOCKS 的端口不适用。
2. 保存后重启对应的 MCP 进程。本机 STDIO 用户可重启客户端。进程中已有的同名环境变量优先于文件。命中 `NO_PROXY` 的域名会直连。其他地址优先用上述专用变量，再查 `HTTPS_PROXY` 或 `HTTP_PROXY`。
3. 即使使用代理，本机 DNS 仍须解析出公网地址。若提示地址受限，请检查视频、跳转及媒体域名的解析结果。Fake-IP 可能返回 `198.18.x.x` 等受限地址。可请网络管理员确认解析设置，或改用有权访问的本地文件。

[代理选择顺序及错误排查](mcp/README.md#video-proxy-and-dns) · 反馈问题时请保留错误码、阶段和诊断编号，勿公开代理凭据、完整链接或 `.env`。

## 八个工具

| 工具 | 用途 |
| --- | --- |
| `check_environment` | 检查依赖、项目配置与运行环境 |
| `probe_video` | 根据视频查找旧报告，或读取视频元数据 |
| `inspect_video` | 分析视频、创建分段计划或执行指定片段 |
| `get_video_analysis_progress` | 查询已有任务或计划，不重复提交 |
| `read_timeline_chunk` | 读取缓存报告，可按时间范围或游标续读 |
| `zoom_in_frames` | 按时间取帧，返回单张图片或拼图 |
| `create_video_upload` | 创建临时私有上传链接 |
| `get_video_upload_status` | 确认上传状态，取得视频引用 |

## 数据流

~~~mermaid
flowchart LR
    A[MCP 客户端] -->|STDIO / HTTP| B[VidInspect MCP]
    W[Windows Manager] --> B
    B --> C[历史报告与关键帧]
    B --> D[本地字幕与音频特征]
    B --> E[Gemini 音视频分析]
    D --> C
    E --> C
~~~

## 隐私和费用

- Gemini 会收到提交的素材。仅处理有权分享的内容。Free 和 Paid 使用不同项目的密钥。Paid 初始关闭，使用前须明确确认。费用估算和预算限制无法保证最终账单上限。
- 共用缓存的授权账号可按链接发现历史报告。请按信任范围隔离实例和缓存。远程服务请启用认证，保留出站网址检查，切勿把免认证回环端口转发到公网。
- 遇到费用未知或待结算时，先查[排障说明](manager/README.md#paid-暂停后怎么排查)。请勿公开凭据、上传链接、报告或账本。

[开发与测试](CONTRIBUTING.md) · [MIT 许可证](LICENSE) · [服务端详细说明](mcp/README.md)
