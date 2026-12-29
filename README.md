# VidInspect MCP

[![Tests](https://github.com/wfwq199/vidinspect-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/wfwq199/vidinspect-mcp/actions/workflows/ci.yml) ![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB) [![License MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

简体中文 · [English](README_EN.md) · [更新日志](CHANGELOG.md) · [安全策略](SECURITY.md)

**让你常用的 AI 助手看视频、整理时间线、回看关键帧。** VidInspect MCP 可以[在本机接入](#接入本机-mcp-客户端) Claude Desktop、Claude Code、Codex、Cursor 和 Antigravity，也可以[远程接入](mcp/README.md#remote-access) ChatGPT 等支持 MCP 的客户端。

**无需 Gemini 密钥即可取帧。** 给助手一个视频链接或本地文件，让它按时间提取画面、根据字幕和音频特征整理时间线，或查找已有报告。需要结合画面、对白和背景音乐分析时，再启用 Gemini。

**在 Chat 中只发一个 BV 号**（试验性）。支持原生视频工具的当前模型可以通过[独立的 Chat 入口](docs/chat-delivery.md)取片、看画面和听原声。只接受公开 BV 视频。一次指定本地或 Gemini 不会改变后续默认值。首次安装默认关闭交付。

本地分析返回 `result_status=partial` 时，直接阅读本次提纲和警告。后台任务用原 `task_id` 取回结果。只有已保存的报告才有可读的 `cache_key`。刷新只使用当次获取的字幕。下载的在线影片缺少音轨且无法确认来源无声时，仍可取帧，完整分析与原生交付会停止。已保存的分段可直接读。待分析或强刷的分段需要原片仍合格。原片失效时，用原链接和参数重建计划，同内容可以恢复原进度。视频文件清理后，最新内容的完整摘要和同参数报告仍在时，按链接直接读取该报告。普通命中不主动探测远端换片。详见[交付与恢复](docs/chat-delivery.md#交付与恢复)。

按键读取的是保存时的报告。按链接分析时，系统会核对当前访问配置和已知片源。补声或换片后，旧报告仍可按键读取。浏览器配置切换或清空后，首次分析可能需要重新取片。来源的无声声明出现冲突时，可在原入口重试，无需先运行另一种分析。Free 和 Paid 均按实际提交时的启用状态执行。已发出的请求可能产生用量，请先核对回执和已完成分段。

## AI 辅助安装

如果用户已选择当前模型观看公开 BV，按[专用入口安装与验收](docs/chat-delivery.md)完成。为新项目建立独立连接与 OAuth。重启本项目时沿用已确认的接入信息。专用入口没有上传、设置或环境工具，依赖检查在本机执行。附加回环也无法签发上传链接。暂停、恢复注册和永久撤销请按[恢复说明](docs/chat-delivery.md#停止撤销与回滚)分别处理。下面的常规安装流程仍适用于原有入口。

把仓库链接和“帮我安装”发给能在电脑上运行命令的 AI 助手（如 Codex、Claude Code 或 Cursor），或直接复制下面这句话。

~~~text
请按 https://github.com/wfwq199/vidinspect-mcp 的 AI 安装引导帮我安装并验证，再带我确认是否需要 Gemini 和远程接入。
~~~

- **本机基础功能**无需密钥或域名。能取帧、读取已有字幕和分析音量变化。本地引擎不能听懂无字幕对白或辨认配乐。
- **Gemini 音视频分析**需要密钥，无需域名。适合结合画面、对白、语气和音乐生成报告。可用模型和免费额度取决于你的项目。
- **远程访问**与 Gemini 分开选择。只有从 ChatGPT 等客户端远程连接时，才需要按本指南准备稳定的 HTTPS 地址与认证。

**给安装助手**　只收到链接和“帮我安装”也按下方清单执行。取帧只是基础验证。通过后说明能做什么、还缺什么，主动询问是否需要 Gemini 和远程接入，不让用户再找提示词。用户已明确只需本机取帧时，验证后直接给出用法示例即可。[手动安装](#获取源码和依赖)

<details>
<summary>安装助手清单（用户无需复制）</summary>

1. **独立安装。** 核对本次完整源码包的 SHA-256，在新目录解压。为本项目单独配置 `mcp/.env`、管理器、缓存和客户端连接。保留其他安装，不导入它们的配置、授权、历史或用量。Paid 初始关闭。共用外部计费项目时，本地账本只反映本实例的用量。
2. **配置本机。** 按[安装步骤](#获取源码和依赖)补齐 Python、FFmpeg 和 ffprobe，在 `mcp/.venv` 安装依赖。Windows 上检查 Tkinter，配置[管理器](#windows-管理器)，为 `manager/start-manager.cmd` 创建桌面快捷方式。若客户端支持本机 MCP，备份配置后按[接入示例](#接入本机-mcp-客户端)用绝对路径添加 `vidinspect_local`，保留其他服务。
3. **验证取帧。** 运行 `vidinspect-check --strict`。用 FFmpeg 在独立目录生成 6 秒测试视频，包含画面变化和提示音，可用时加一句本地合成语音。不要读取私人视频。通过客户端调用 `check_environment`，再用 `zoom_in_frames` 从前 5 秒取 4 帧，设 `pad_sec=0`，确认收到拼图。仅用管理器时，在“关键帧”中验证取帧。
4. **需要重载时。** 说明如何重载或重启。可以用本地 SDK 预检，但仍要标明客户端待验证。把下面的占位符换成实际路径，给用户一句可直接复制到新对话的话：
   > 我已重启，请按 https://github.com/wfwq199/vidinspect-mcp 的 AI 安装引导继续，先用 VidInspect 的 `check_environment` 检查环境，再用 `zoom_in_frames` 验证 `<测试视频绝对路径>`，然后帮我确认是否需要 Gemini 和远程接入。
5. **主动引导。** 报告安装位置、启动方式、测试视频路径和实际验证结果。若只测了取帧，明确说明尚未验证音视频理解。询问：“需要听懂无字幕对白、分析音乐和画面吗？我可以继续帮你配置 Gemini Free，也可以先用本机功能。”同意就直接按下方 Gemini 步骤继续，拒绝则跳过。已有配置时先确认现状，勿覆盖密钥或默认项目。
6. **确认使用位置。** 若用户未说明，询问“只在这台电脑用，还是也想从 ChatGPT 远程访问？”即使跳过 Gemini 也能选择远程。仅在用户需要时按下方远程指南操作，不重复询问已有答案的问题。

**装好后给一句能直接试的用法。** 根据实际验证结果，把测试视频路径填进示例。仅用管理器时，给出对应的界面操作。

- 本机取帧已通过：“请从 `<测试视频绝对路径>` 的前 5 秒取 4 帧（`pad_sec=0`），描述画面变化，不调用 Gemini。”
- Gemini 已验证：“请读取 `<测试视频绝对路径>` 已生成的报告，按时间线讲讲画面和声音有什么变化，不重新提交分析。”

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
<summary><strong>可选 · 从 ChatGPT 远程访问</strong>（需要在线主机、稳定的 HTTPS 地址和认证）</summary>

先看 [ChatGPT 自定义 MCP 说明](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)，确认账号和工作区允许添加。运行 MCP 的电脑需保持开机联网。

**想在手机上使用？** 建议先在网页端添加并授权，再在手机上用同一账号和工作区新建对话，发送“请用 VidInspect 调用 `check_environment`，告诉我检查结果”。收到工具返回的环境报告即可确认手机端能调用。

- 已有可用的 HTTPS 地址就不必用 Cloudflare。用 [Cloudflare Tunnel 发布固定地址](https://developers.cloudflare.com/tunnel/get-started/) 需要已接入 Cloudflare 的域名，可以用现有域名的子域名。
- [Quick Tunnel](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) 无需自备域名，但地址随机，且不支持 SSE，仅适合临时测试。

~~~text
请按 VidInspect MCP 的 mcp/README.md 中 Remote access 一节，帮我接入 ChatGPT。
先确认我的账号有添加自定义 MCP 的入口，再检查现有 HTTPS 地址和运行环境。
如果需要 Cloudflare Tunnel，请列出域名、账号和可能的费用。不要代购或直接开放公网访问。
先说明部署方案、数据访问范围和关闭方法，等我确认后再部署。
由 Manager 托管隧道时，按 manager/README.md 的“计划任务”配置，避免重复安装系统服务。
切换到计划任务前，核对端口归属，仅停止本次安装启动的临时进程。
使用 OAuth 和 HTTPS，保留出站检查，禁用远程本地文件访问，不转发免认证端口。
指导我在本机设置私密口令，不在聊天中展示凭据。把正确的 /mcp 地址告诉我，
带我在 ChatGPT 网页端完成授权并调用 check_environment。只有收到工具结果才算连通。
若我还要在手机上使用，请指导我单独验证。无法验证时请如实说明。
~~~

**Windows 隧道设置**　如果 Cloudflare 的 Continue 按钮是灰色的，先确认隧道已连接。已建隧道可从 [Routes 添加 Published application](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/) 并填写子域名。使用 Manager 时请先看[计划任务说明](manager/README.md#计划任务)。

</details>

## 选择使用方式

本机接入采用 STDIO，无需域名、公网部署或 OpenAI API 密钥。远程接入采用 Streamable HTTP。要让助手直接看图，客户端需能把工具返回的图片传给支持图片输入的模型。

| 我想做什么 | Gemini 密钥 | 连接方式 |
| --- | --- | --- |
| 看某一段的画面、辨认屏幕文字 | 无需 | 本机 MCP，通过 `zoom_in_frames` 返回图片 |
| 按字幕和音频特征整理时间线 | 无需 | 本机 MCP，使用本地引擎 |
| 结合画面和声音生成完整报告 | 需要 | 本机 MCP，使用 Gemini |
| 在 Windows 窗口里操作 | 预览和导出关键帧无需，生成视频报告需要 | 独立运行 [Manager](manager/README.md) |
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
claude mcp add --transport stdio vidinspect -- "C:/path/to/mcp/.venv/Scripts/python.exe" "C:/path/to/mcp/stdio_server.py"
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

下表适用于原有模式。专用 Chat 入口只公布分析、查询、进度、回读和取帧五项工具。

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
