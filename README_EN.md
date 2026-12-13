# VidInspect MCP

[![Tests](https://github.com/wfwq199/vidinspect-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/wfwq199/vidinspect-mcp/actions/workflows/ci.yml) ![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB) [![License MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

[简体中文](README.md) · English · [Changelog](CHANGELOG.md) · [Security](SECURITY.md)

**Ask your AI assistant for a video timeline, then check the original frames behind a claim.** Give it a link or a local file. It can reuse a saved report, extract frames at specific times or use Gemini to analyze visuals, speech, music and editing.

**Start without a Gemini key.** A local MCP server can pass frames to a client and model that accept images. Local use requires no domain, public endpoint or OpenAI API key.

## Choose how to use it

| Goal | Gemini key | Connection |
| --- | --- | --- |
| Check a scene or read on-screen text | No | Local MCP with `zoom_in_frames` |
| Build a timeline from subtitles and audio features | No | Local MCP with the local engine |
| Analyze video and audio together | Yes | Local MCP with Gemini |
| Use the Windows desktop app | Only for video analysis, optional for frame previews and exports | Standalone [Manager](manager/README.md) with a Chinese interface |
| Connect a remote client such as ChatGPT | Depends on the engine | [Remote access](mcp/README.md#remote-access) requires a reachable HTTPS endpoint and authentication |

Local frame extraction does not call Gemini. Your client may send frames to its own cloud model. Check how it handles images before sharing private media. Video URLs may require downloads.

![VidInspect MCP Manager with source, model and sampling options](docs/images/video-analysis.png)

## Get the source and dependencies

1. Run the commands below to clone the repository. If you downloaded the source ZIP, extract it and open a terminal in the directory containing both `mcp` and `manager`.

   ~~~sh
   git clone https://github.com/wfwq199/vidinspect-mcp.git
   cd vidinspect-mcp
   ~~~

2. Install Python 3.11 or later. We recommend 3.12. Windows Manager requires Tkinter. The initial dependency installation needs internet access.
3. If you need FFmpeg, pick the command for your system. Reopen the terminal and confirm that both `ffmpeg -version` and `ffprobe -version` print a version.

- [Windows · WinGet](https://github.com/microsoft/winget-pkgs/tree/master/manifests/g/Gyan/FFmpeg) — `winget install --id Gyan.FFmpeg --exact`
- [macOS · Homebrew](https://formulae.brew.sh/formula/ffmpeg) — `brew install ffmpeg`
- [Ubuntu · APT](https://packages.ubuntu.com/noble/ffmpeg) — `sudo apt update && sudo apt install ffmpeg python3-venv`

## Install VidInspect MCP

### Windows PowerShell

For Python 3.11, replace `-3.12` with `-3.11` in the first line.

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

`--strict` checks core dependencies. It does not verify API keys or client connectivity. Some sites also require yt-dlp or Deno. Desktop users can skip to [Windows Manager](#windows-manager).

If links only work in your browser, see [Video proxy and DNS](#video-proxy-and-dns).

## Connect a local MCP client

Merge the matching entry into your client's MCP settings. Keep any existing servers. Replace both paths with **absolute paths**. The client launches the server over STDIO.

- **Windows** uses the path format below.
- **macOS / Linux** users should set `command` to `/absolute/path/to/mcp/.venv/bin/python` and the path in `args` to `/absolute/path/to/mcp/stdio_server.py`.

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

Save and restart the client. Ask your assistant to call `check_environment`. An environment report confirms the connection. If the tool is missing, check the [client configuration and working directory](mcp/README.md#connection-and-privacy).

### Try it

**Extract frames without a key.** Substitute the path to a local video at least five seconds long. Clients that support image results should receive a single grid of four frames.

> Use `zoom_in_frames` to extract four frames from the first five seconds of `C:/Videos/demo.mp4`. Set `pad_sec=0`. Look at the grid and describe what changes. Do not call Gemini.

**Try a timeline report.** Edit the existing values in `mcp/.env`, save and restart the client. Keep keys out of chat and client configuration files.

- For subtitles and audio features, set `VIDEO_MCP_DEFAULT_ENGINE=local`.
- For Gemini analysis, keep the default `VIDEO_MCP_DEFAULT_ENGINE=auto` and enter your Free project key after `GEMINI_API_KEY_FREE=`.

> Check for a saved report first. If needed, analyze this video, summarize it by timestamp and verify the important visuals with keyframes. Ask before using Paid.

Progress checks are manual by default. Ask for an update after submission, or ask the assistant to wait until completion from the start. Large reports support paged reads.

## Windows Manager

After installation, run these commands from the repository root. You can use Manager without an MCP client or scheduled tasks.

~~~powershell
if (!(Test-Path .\manager\manager.json)) { Copy-Item .\manager\manager.example.json .\manager\manager.json }
.\manager\start-manager.cmd
~~~

Open **关键帧** (Keyframes) to extract frames locally. To generate a report, open **模型与 API** (Models and API), select free and verify and save your key. In **视频分析** (Video analysis), pick a file and use **计算采样** (Estimate sampling) before starting. Single-run options override profile settings. Empty fields inherit the shared values.

![Shared, Free and Paid settings with a preview of effective defaults](docs/images/analysis-settings.png)

## Video proxy and DNS

Local frame extraction needs no proxy. If a video plays in your browser but the link fails in MCP, check the **machine running the server**. The video fetcher does not automatically read Windows system proxy settings.

1. To use an upstream proxy, add `VIDEO_MCP_UPSTREAM_PROXY=http://127.0.0.1:7890` to `mcp/.env`. Replace the example with your HTTP or HTTPS proxy address. A SOCKS-only port will not work.
2. Restart the MCP process or the local STDIO client. Existing process variables take precedence over the same keys in the file. Hosts matching `NO_PROXY` connect directly. Otherwise the dedicated variable takes priority over `HTTPS_PROXY` and `HTTP_PROXY`.
3. Local DNS must return public addresses even with a proxy. For a restricted address warning, check the video, redirect and media domains. Fake-IP can return restricted addresses such as `198.18.x.x`. Ask your network administrator to check DNS or use an authorized local file.

See [proxy selection and troubleshooting](mcp/README.md#video-proxy-and-dns). Share the error code, stage and diagnostic ID only. Keep credentials, full URLs and `.env` private.

## Eight tools

| Tool | Use |
|---|---|
| `inspect_video` | Analyze a source, prepare a fixed plan or request one planned window. |
| `probe_video` | Find prior reports for the same source and inspect metadata. Set history_only=true for offline lookup. |
| `get_video_analysis_progress` | Query one task ID or one analysis plan key. |
| `read_timeline_chunk` | Read an authorized report by cache key, optionally within a time range. |
| `zoom_in_frames` | Read time-stamped frames as a grid or separate images. JPEG is the default. PNG is optional. |
| `create_video_upload` | Issue a private browser upload link. |
| `get_video_upload_status` | Check readiness and obtain the uploaded source reference. |
| `check_environment` | Check dependencies, configured profiles and transport settings. |

## Data flow

~~~mermaid
flowchart LR
    A[MCP client] -->|STDIO / HTTP| B[VidInspect MCP]
    W[Windows Manager] --> B
    B --> C[Reports and frames]
    B --> D[Local subtitles and audio features]
    B --> E[Gemini video and audio]
    D --> C
    E --> C
~~~

## Privacy and costs

- Gemini receives submitted media. Only share authorized content. Use separate Free and Paid projects. Paid starts disabled and requires explicit approval. Estimated costs and budget thresholds cannot guarantee a billing ceiling.
- Authorized users sharing a cache can discover previous reports by URL. Isolate caches by trust group. Keep URL checks and authentication enabled. Never expose the optional unauthenticated loopback listener.
- Check the original task and billing records before retrying. Keep credentials, private upload links, reports and ledgers out of public issues.

[Development and testing](CONTRIBUTING.md) · [MIT license](LICENSE) · [Server reference](mcp/README.md)
