# VidInspect MCP

[![Tests](https://github.com/wfwq199/vidinspect-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/wfwq199/vidinspect-mcp/actions/workflows/ci.yml) ![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB) [![License MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

简体中文 · [English](README_EN.md) · [更新日志](CHANGELOG.md) · [安全策略](SECURITY.md)

**用你常用的 AI 助手看视频、整理时间线、回看关键帧。** 可在[本机](#接入本机-mcp-客户端)接入 Codex、Claude Desktop、Claude Code、Cursor 和 Antigravity，也可在 Windows 上单独使用 [Manager](#windows-管理器)。

[让 AI 帮我安装](#ai-辅助安装) · [手动安装](#获取源码和依赖) · [接入 ChatGPT 看原片](docs/chat-delivery.md) · [选择使用方式](#选择使用方式)

## v2.0.0 升级了什么

**无需自有域名也能接入 ChatGPT。** V2 提供了 [Tailscale Funnel 部署指南](docs/chat-delivery.md#单个-funnel-或已有受控-https-入口)。可用独立的 Tailscale 节点为 VidInspect 提供公网 HTTPS 地址，无需购买域名或配置 Cloudflare。使用时，运行 VidInspect 的电脑需保持在线，并通过 OAuth 授权 ChatGPT 访问。

**给助手一个 B 站 BV 号，现在有两种用法。**

- **普通入口可以直接用 BV 号。** v1.0.1 需要完整链接。现在发完整 BV 号就能查历史、取帧或生成报告。比如“帮我截取这个视频第 10 秒的画面，看看屏幕上写了什么”。取帧无需 Gemini 密钥。
- **ChatGPT 可以直接看画面、听原声（试验性）。** 在[专用入口](docs/chat-delivery.md)设为默认观看后，只发 BV 号就能让支持原生视频工具的模型看原片。也可以问“开头 30 秒里，音乐在哪个动作时停了？”无需手动下载、上传或配置 Gemini。指定分 P 时发带 `?p=2` 的完整链接。只支持无需登录且格式兼容的公开视频，首次安装默认关闭。

**长视频怎么接着看？** 在专用入口，下载中断后可在临时链接有效期内分段续传。VidInspect 会提示模型分批听取原声，按实际收到的音频片段记录进度，只补漏听的时段。工具调用成功并不能证明模型听完了全片。

| 使用场景 | v2.0.0 的处理方式 |
| --- | --- |
| 同一链接换了视频 | 发现换片后，不再把旧报告当成新片结果。清理视频文件后，若最新内容摘要完整且访问配置、分析参数都匹配，仍可直接读对应报告。复用报告时不会主动检查网站是否换片。 |
| 长视频分段分析中断 | 已完成的分段可以直接读。原文件失效后，用原链接和参数重建计划，取得内容相同、访问配置一致的合格视频后即可接着分析。 |
| 下载的视频缺音轨 | 无法确认原片无声时，仍可取帧，暂停新的 Gemini 分析和原片交付。补齐音轨后可直接重试原请求。 |
| 排队时停用了项目或模型 | 上传和生成前重新检查 Free / Paid 开关及模型状态。已发出的请求仍可能计费，重试前先查进度和用量。 |
| 远程授权保存失败 | OAuth 注册或令牌更新只有保存成功才会生效。写入失败时服务会报错，原有有效授权仍可用。 |

**从 v1.0.1 转用 V2 请装到新目录。** 保留旧安装，方便查阅历史。在 V2 中重新接入所需客户端，按需配置密钥，不导入旧授权、报告、分段计划或用量账本。[完整更新日志](CHANGELOG.md) · [报告复用与故障恢复](docs/chat-delivery.md#交付与恢复)

## AI 辅助安装

把下面这句话发给能在电脑上执行命令的助手。已有明确目标时，可以直接补一句“只装 Windows 管理器”或“让 ChatGPT 直接看公开 BV”。

~~~text
请按 https://github.com/wfwq199/vidinspect-mcp 的 README 帮我安装 VidInspect MCP 并验证能用。
~~~

只说“帮我安装”时，先用合成视频验证本机取帧，无需密钥或域名。本地引擎还能读取已有字幕、分析音量变化。需要听懂无字幕对白并生成报告时，可另选 Gemini。远程接入与 Gemini 可分别启用。

<details>
<summary>安装助手清单（用户无需复制）</summary>

1. **按已说明的目标安装。** 按[手动安装](#获取源码和依赖)准备独立目录、虚拟环境和 `mcp/.env`。使用发布附件时核对 SHA-256。保留其他安装和连接，遇到同名条目时为 V2 另取名称。不要默认开通公网、启用付费或创建快捷方式。
2. **只配置需要的入口。** 已明确本机客户端时，备份配置并按[示例](#接入本机-mcp-客户端)添加 `vidinspect_local`。只用 [Manager](#windows-管理器) 时跳过客户端配置。只用命令行时跳过桌面设置。要让 ChatGPT 看原片时直接按[专用入口指南](docs/chat-delivery.md)安装和验收。
3. **验证本机功能。** 运行 `vidinspect-check --strict`。用 FFmpeg 生成 6 秒画面变化且带提示音的测试视频。在本机客户端调用 `check_environment`，再用 `zoom_in_frames` 从前 5 秒取 4 帧，设 `pad_sec=0`，检查拼图。只用 Manager 时在“关键帧”页验证。客户端未指定或尚未重载时可用 SDK 验证，注明实际客户端待测，不猜测配置位置。
4. **交付实际结果。** 给出安装位置、启动方式、已验证的功能和一句带实际路径的用法。需重载时把实际路径填入验证指令。遇到需要用户输入口令、核对免费额度或网页授权的步骤，说明操作位置，请用户完成后回复以继续验收。只验证了取帧就说明这一点。未指定的选项简要提示一次即可，无需逐项追问。

</details>

<details>
<summary><strong>按需配置 Gemini Free</strong>（已安装的用户也可单独使用）</summary>

需要音视频理解时，把下面这段发给助手。在 [Google AI Studio](https://aistudio.google.com/apikey) 找到密钥所属项目，核对[当前计费状态](https://docs.cloud.google.com/billing/docs/how-to/verify-billing-enabled)和[模型额度](https://aistudio.google.com/rate-limit)。在 VidInspect 中选择 Free 本身不能保证免费。

~~~text
请帮我配置 VidInspect MCP 的 Gemini Free，保留其他设置。
请带我在 Google AI Studio 的 API Keys 页找到密钥所属项目，确认当前处于免费层级。
到 Google Cloud 的“结算”页核对该项目未启用计费，再到 AI Studio 的 Rate limits 页查看所选模型的免费额度。
若已启用计费或无法确认，暂停 Gemini 验证，不发请求。
指导我自己在 Windows 管理器“模型与 API”中选 free，或在 mcp/.env 填写 GEMINI_API_KEY_FREE。
不要在聊天中索取或显示密钥、完整配置。先说明验证会联络 Google，分析会上传测试片段，
征得我同意后再验证密钥或发送素材。按需重载配置，本次只用 Free，保留默认设置。
若没有测试视频，先生成 6 秒画面变化且带提示音的合成片段，尽量加入本地合成语音。
只提交一次测试视频，用 inspect_video 指定 engine=gemini 和 api_profile=free。
若 Manager 默认使用 Paid，仅在我明确同意本次使用 Free 后，才同时传 free_override_authorized=true。
仅用管理器时改在界面选择 free 并提交一次。若任务未完成，用原任务 ID 查询到结束，不重复提交。
核对报告与画面变化、提示音和实际语音。没有语音就标明对白未验证。
区分缓存命中、密钥验证和新报告生成。失败时说明原因，不自动重试、换模型或切换 Paid。
遇到 503 时，先建议稍后再试，或询问我是否换用当前项目有额度的其他免费模型。等我选择后再继续。
~~~

</details>

<details>
<summary><strong>可选 · 从 ChatGPT 远程访问</strong>（需在线主机、稳定的 HTTPS 地址和 OAuth）</summary>

先确认[账号和工作区允许添加 MCP](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)。说明对外开放的范围、数据去向和停用方式，获得授权后再部署。只转发受认证保护的主服务，禁用远程本机文件访问。口令在本机设置。

- **让模型看公开 BV 原片**用[专用入口](docs/chat-delivery.md)。可复用合适的 HTTPS 地址，没有自有域名时也可按指南试用独立 Tailscale Funnel（指南中的示例尚未验证重启后能否恢复）。`setup_chat.py` 只写配置，仍需启动服务和转发。用 `vidinspect-check --check-chat --json` 检查入口，再在 ChatGPT 中连接对应的 `/mcp` 并完成 OAuth 授权。
- **查报告、取帧或使用上传工具**可用[普通远程入口](mcp/README.md#remote-access)。已有合适的 HTTPS 地址就不需要 Cloudflare。使用 [Cloudflare Tunnel 固定地址](https://developers.cloudflare.com/tunnel/get-started/)时需要接入 Cloudflare 的域名。由 Manager 管理时按[计划任务说明](manager/README.md#计划任务)操作，避免重复安装服务。

**在实际客户端验收。** 普通入口用 `check_environment`。专用入口只有五个工具，不含环境检查或上传工具。已有带原声的公开视频时直接请模型描述一个具体画面和同时听到的声音。`media_ready` 只表示视频已可取用。没有样片时可调用 `probe_video(source="BV1aB3cD5eF7", history_only=true)`，空列表也表示查询成功，只能证明该工具可用。在手机上使用时，请在同一账号和工作区的新对话里按对应入口单独验证。

<details>
<summary>Cloudflare 排障</summary>

- [Quick Tunnel](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) 无需自备域名，但地址随机，且不支持 SSE，仅适合临时测试。

**Windows 隧道设置**　如果 Cloudflare 的 Continue 按钮是灰色的，先确认隧道已连接。已建隧道可从 [Routes 添加 Published application](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/) 并填写子域名。使用 Manager 时请先看[计划任务说明](manager/README.md#计划任务)。

</details>

</details>

## 选择使用方式

本机接入采用 STDIO，无需域名、公网部署或 OpenAI API 密钥。远程接入采用 Streamable HTTP。要让助手直接看图，客户端需能把工具返回的图片传给支持图片输入的模型。

| 我想做什么 | Gemini 密钥 | 连接方式 |
| --- | --- | --- |
| 看某一段的画面、辨认屏幕文字 | 无需 | 本机 MCP，通过 `zoom_in_frames` 返回图片 |
| 按字幕和音频特征整理时间线 | 无需 | 本机 MCP，使用本地引擎 |
| 结合画面和声音生成完整报告 | 需要 | 本机 MCP，使用 Gemini |
| 在 Windows 窗口里操作 | 预览和导出关键帧无需，生成视频报告需要 | 独立运行 [Manager](manager/README.md) |
| 在 ChatGPT 中直接看公开 BV、听原声 | 无需 | [专用入口](docs/chat-delivery.md)，需要 HTTPS、OAuth 和原生视频工具。可用 Tailscale Funnel，无需自有域名 |
| 从 ChatGPT 等远程客户端访问 | 取决于所用引擎 | [远程接入](mcp/README.md#remote-access)，需要客户端可访问的 HTTPS 地址和认证 |

Windows 建议把缓存放在本机私有的 NTFS 目录，避免使用 FAT32 或 exFAT。遇到 `MEDIA_CACHE_ACCESS_DENIED` 时，若提示文件被占用，关闭占用程序后再手动尝试。若提示权限不足，保留原文件并检查[视频缓存权限](mcp/README.md#media-cache-access)。

本机取帧不会调用 Gemini。客户端可能把图片发送给它使用的云端模型，处理私密视频前请先确认数据去向。网络视频仍可能需要下载。

![视频分析页，选择文件、画质和时间范围](docs/images/video-analysis.png)

### Gemini 网页端兼容性

- **B 站视频**可以直接传完整 BV 号，分析、历史查询和取帧共用服务端补全。Gemini 网页端的图片显示问题单独排查。
- **查看画面**时，`zoom_in_frames` 默认返回图片和时间戳。实测中，服务端已生成拼图，但 Gemini 网页端的助手只看到了时间戳和缓存路径。此时仍可读取分析报告。请让助手注明哪些描述来自报告，避免将其当作直接看图的结果。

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

选择对应客户端的示例，将两处路径换成实际**绝对路径**，保留其他服务器配置。客户端通过 STDIO 启动服务，无须另开服务器窗口。

- **Windows** 使用下方示例的路径格式。
- **macOS / Linux** 的解释器路径为 `/实际路径/mcp/.venv/bin/python`，脚本路径为 `/实际路径/mcp/stdio_server.py`。

**Claude Desktop / Cursor / Antigravity · JSON**

将 `vidinspect_local` 条目合并到客户端的 `mcpServers` 中。[Antigravity](https://antigravity.google/docs/mcp/) 的应用、IDE 和 CLI 使用 `mcp_config.json`。

~~~json
{
  "mcpServers": {
    "vidinspect_local": {
      "command": "C:/path/to/mcp/.venv/Scripts/python.exe",
      "args": ["C:/path/to/mcp/stdio_server.py"]
    }
  }
}
~~~

**Codex · TOML**

~~~toml
[mcp_servers.vidinspect_local]
command = "C:/path/to/mcp/.venv/Scripts/python.exe"
args = ["C:/path/to/mcp/stdio_server.py"]
~~~

**[Claude Code](https://code.claude.com/docs/en/mcp) · 命令行**

在要使用 VidInspect 的项目目录中运行，先按上方说明替换两处路径。

~~~sh
claude mcp add --transport stdio vidinspect_local -- "C:/path/to/mcp/.venv/Scripts/python.exe" "C:/path/to/mcp/stdio_server.py"
~~~

保存后重启客户端，让助手调用 `check_environment`。能收到环境报告就表示已经连通。若找不到工具，请检查[客户端配置和工作目录](mcp/README.md#connection-and-privacy)。

接入示例依据各客户端的 MCP 配置方式编写。项目已用 MCP SDK 验证本机连接和取帧，尚未逐一实测所有客户端。可用工具和图片显示效果取决于客户端版本、模型及工作区权限。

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
2. 保存后重启对应的 MCP 进程。本机 STDIO 用户可重启客户端。独立启动入口忽略继承的项目配置。命中 `NO_PROXY` 的域名会直连。其他地址优先用上述专用变量，再查 `HTTPS_PROXY` 或 `HTTP_PROXY`。
3. 即使使用代理，本机 DNS 仍须解析出公网地址。若提示地址受限，请检查视频、跳转及媒体域名的解析结果。Fake-IP 可能返回 `198.18.x.x` 等受限地址。可请网络管理员确认解析设置，或改用有权访问的本地文件。

[代理选择顺序及错误排查](mcp/README.md#video-proxy-and-dns) · 反馈问题时请保留错误码、阶段和诊断编号，勿公开代理凭据、完整链接或 `.env`。

## 八个工具

本机和普通远程入口列出以下八项工具。专用 Chat 入口只提供分析、查询、进度、回读和取帧，使用 `inspect_video` 交付原片。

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
    B -->|专用入口，公开 BV| F[当前模型看画面、听原声]
~~~

## 隐私和费用

- 同一可信 V2 项目下，Manager、本机 MCP 和远程服务可共用 Gemini 配置、付费预算和用量账本。桌面视频缓存单独保存。独立安装的账本各自统计，使用同一个计费项目也不会自动合并。
- 原生观看允许客户端读取整片，即使只问其中一段。临时链接有效期为 5 分钟，持有者可下载整片，请勿分享。
- Gemini 会收到提交的素材。仅处理有权分享的内容。Free 和 Paid 使用不同项目的密钥。Paid 初始关闭，使用前须明确确认。费用估算和预算限制无法保证最终账单上限。
- 共用缓存的授权账号可按链接发现历史报告。请按信任范围隔离实例和缓存。远程服务请启用认证，保留出站网址检查，切勿把免认证回环端口转发到公网。
- 遇到费用未知或待结算时，先查[排障说明](manager/README.md#paid-暂停后怎么排查)。请勿公开凭据、上传链接、报告或账本。

[开发与测试](CONTRIBUTING.md) · [MIT 许可证](LICENSE) · [服务端详细说明](mcp/README.md)
