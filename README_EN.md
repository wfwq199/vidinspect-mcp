# VidInspect MCP

[![Tests](https://github.com/wfwq199/vidinspect-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/wfwq199/vidinspect-mcp/actions/workflows/ci.yml) ![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB) [![License MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

[简体中文](README.md) · English · [Changelog](CHANGELOG.md) · [Security](SECURITY.md)

**Use your AI assistant to explore videos, build timelines and inspect keyframes.** [Connect locally](#connect-a-local-mcp-client) with Codex, Claude Desktop, Claude Code, Cursor or Antigravity. On Windows, you can also use [Manager](#windows-manager) on its own.

[Install with an AI agent](#install-with-an-ai-agent) · [Manual setup](#get-the-source-and-dependencies) · [Watch in ChatGPT](docs/chat-delivery.md#english) · [Choose a workflow](#choose-how-to-use-it)

## What's new in v2.0.0

**Connect ChatGPT without owning a domain.** The V2 [Tailscale Funnel guide](docs/chat-delivery.md#english) explains how to use a dedicated Tailscale node to give VidInspect a public HTTPS address. No domain purchase or Cloudflare setup is required. Keep the host online while using VidInspect and authorize ChatGPT through OAuth.

**There are now two ways to use a Bilibili BV ID.**

- **Use the ID directly with the standard tools.** v1.0.1 required a full URL. You can now send the full BV ID to find reports, extract frames or request an analysis. Try “Show me the frame at 10 seconds. What does the text on screen say?” Frame extraction needs no Gemini key.
- **Let ChatGPT watch and listen directly (experimental).** Set the [dedicated endpoint](docs/chat-delivery.md#english) to deliver video by default. Send just the BV ID to a model with native video tools, or ask “In the first 30 seconds, what action coincides with the music stopping?” You don't need a Gemini key or a manual download or upload. For a specific part, send the full URL with `?p=2`, for example. Delivery is disabled by default. It requires a compatible public video available without signing in.

**What if a long video is interrupted?** On the dedicated endpoint, a download can resume in chunks while the link is valid. VidInspect instructs the model to listen in batches, track which intervals it actually received and fill only the gaps. A successful tool call alone cannot establish full audio coverage.

| Situation | What v2.0.0 does |
| --- | --- |
| The video at a URL changes | Once VidInspect detects a replacement, it stops returning the old report for the new video. After video cleanup, a complete digest of the latest known content and matching access and analysis settings can still identify the saved report. Cache hits don’t check the website for changes. |
| A long analysis stops between segments | Read the completed segments directly. If the file is gone, rebuild the plan with the original URL and settings. Resume once an eligible copy with identical content and matching access settings is available. |
| A download lacks audio | Unless the source is confirmed silent, frames remain available but new Gemini analysis and direct delivery stop. Retry the same request once the audio is restored. |
| You disable a profile or model while a job waits | VidInspect rechecks the Free or Paid profile and model before upload and generation. Requests already sent may incur charges. Check progress and usage before retrying. |
| Saving remote authorization fails | OAuth registrations and token updates take effect only after a successful save. On a write failure, the service reports an error and existing valid grants still work. |

**Coming from v1.0.1? Install V2 in a new directory.** Keep your old installation to read past reports. Reconnect the clients you need and configure keys only if required. V2 does not import earlier grants, reports, segment plans or usage records. [Full changelog](CHANGELOG.md) · [Report reuse and recovery](docs/chat-delivery.md#recovery-and-revocation)

## Install with an AI agent

Send this to an agent that can run commands on your computer. If you have a specific goal, add it, for example “Windows Manager only” or “Let ChatGPT watch public Bilibili videos directly.”

~~~text
Install VidInspect MCP and verify it works by following https://github.com/wfwq199/vidinspect-mcp/blob/main/README_EN.md
~~~

A simple install request starts with local frame extraction on a synthetic clip. No key or domain is needed. The local engine can also read available subtitles and measure volume changes. Choose Gemini for reports that interpret speech without subtitles. Remote access is a separate option.

<details>
<summary>Agent checklist (no need to copy)</summary>

1. **Follow the stated goal.** Use the [manual setup](#get-the-source-and-dependencies) to prepare a separate directory, virtual environment and `mcp/.env`. Verify SHA-256 when using a release asset. Preserve other installations and connections. Choose a distinct V2 name if an entry already exists. Leave public access, paid usage and desktop shortcuts off unless requested.
2. **Configure only the requested interface.** For a known local client, back up its configuration and [add vidinspect_local](#connect-a-local-mcp-client). Skip client setup for [Manager](#windows-manager) alone and desktop setup for CLI use. For direct viewing in ChatGPT, follow the [dedicated setup and verification guide](docs/chat-delivery.md#english).
3. **Test local features.** Run `vidinspect-check --strict`. Use FFmpeg to create a six-second test clip with changing visuals and a tone. In the local client call `check_environment`, then `zoom_in_frames` with `pad_sec=0`. Check the four-frame grid from the first five seconds. For Manager alone, use 关键帧 (Keyframes). If the client is unknown or needs a reload, you can test with the SDK. Mark the client as unverified and avoid guessing its settings.
4. **Report what worked.** Include the install path, how to start it, verified capabilities and one example with the actual path. If a reload is needed, fill in the actual path in the verification prompt. For manual steps such as entering a passcode, checking free quota or authorizing in a browser, show the user where to act and ask them to reply when ready to resume verification. Say when only frame extraction was tested. Mention optional features once without prompting for each one.

</details>

<details>
<summary><strong>Set up Gemini Free</strong> (also available after installation)</summary>

For audiovisual analysis, send the prompt below. Find the key's project in [Google AI Studio](https://aistudio.google.com/apikey), then check its [billing status](https://docs.cloud.google.com/billing/docs/how-to/verify-billing-enabled) and [model limits](https://aistudio.google.com/rate-limit). Selecting Free in VidInspect alone does not guarantee free usage.

~~~text
Help me configure Gemini Free for VidInspect MCP. Preserve other settings.
Help me find the key's project on the API Keys page in Google AI Studio and confirm its Free Tier.
Check that billing is off for that project in Google Cloud Billing. Check the model's free quota
under Rate limits in AI Studio. If billing is on or any check is inconclusive, stop before sending requests.
Guide me through selecting free in Windows Manager under 模型与 API (Models and API)
or setting GEMINI_API_KEY_FREE in mcp/.env. Never request or display keys or full settings in chat.
Explain that key validation contacts Google and analysis uploads the test clip.
Wait for my consent before either action. Reload as needed. Use Free for this test and preserve the defaults.
If needed, generate a six-second clip with changing visuals, a tone and local synthetic speech if available.
Submit it once using inspect_video with engine=gemini and api_profile=free.
If Manager defaults to Paid, include free_override_authorized=true only after I explicitly choose Free for this test.
For Manager alone, submit once through the free profile instead. Follow the original task ID until it finishes.
Compare the report with the visual changes, tone and any spoken words. If no speech, mark dialogue untested.
Distinguish a cache hit, key validation and a newly generated report.
Explain failures without retrying, switching models or using Paid automatically.
For a 503, offer to wait or use another model with free quota in my project. Wait for my choice.
~~~

</details>

<details>
<summary><strong>Optional · Connect from ChatGPT</strong> (online host, stable HTTPS address and OAuth required)</summary>

Check [account and workspace support for MCP](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt). Explain public exposure, data access and shutdown before obtaining approval to deploy. Forward only the authenticated service, disable remote access to local files and set the passcode locally.

- **For direct viewing of public BV videos**, use the [dedicated endpoint](docs/chat-delivery.md#english). Reuse a suitable HTTPS origin or try a dedicated Tailscale Funnel without your own domain. Recovery after a restart has yet to be verified for the Funnel example in the guide. `setup_chat.py` only writes configuration. Start the service and forwarding separately. Run `vidinspect-check --check-chat --json`, then connect ChatGPT to the corresponding `/mcp` URL and authorize with OAuth.
- **For reports, frames or upload tools**, use the [standard remote endpoint](mcp/README.md#remote-access). Cloudflare is optional if you already have HTTPS. [Publishing a fixed Cloudflare Tunnel address](https://developers.cloudflare.com/tunnel/get-started/) requires a domain connected to Cloudflare. When using [Manager scheduled tasks](manager/README.md#计划任务), avoid installing a duplicate service.

**Test in the actual client.** Call `check_environment` on the standard endpoint. The dedicated endpoint has five tools and omits environment checks and uploads. For a public video with audio, ask the model to describe a scene and the sound at that moment. `media_ready` only confirms availability. Without a sample, call `probe_video(source="BV1aB3cD5eF7", history_only=true)`. Even an empty list confirms that the query worked, but it doesn't test playback. For mobile use, repeat the appropriate test in a new chat under the same account and workspace.

<details>
<summary>Cloudflare troubleshooting</summary>

- [Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) require no domain but assign random addresses and lack SSE support. Use them only for temporary testing.

When using Windows Manager, skip `cloudflared service install`. If **Continue** is disabled, check that the tunnel has connected. For an existing tunnel, use [Routes → Add route → Published application](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/) to set the subdomain. Check the service and metrics ports separately.

</details>

</details>

## Choose how to use it

Local connections use STDIO and require no domain, public endpoint or OpenAI API key. Remote connections use Streamable HTTP. To inspect frames directly, your client must pass images from tool results to a model that accepts images.

| Goal | Gemini key | Connection |
| --- | --- | --- |
| Check a scene or read on-screen text | No | Local MCP with `zoom_in_frames` |
| Build a timeline from subtitles and audio features | No | Local MCP with the local engine |
| Analyze video and audio together | Yes | Local MCP with Gemini |
| Use the Windows desktop app | Only for video analysis, optional for frame previews and exports | Standalone [Manager](manager/README.md) with a Chinese interface |
| Watch and listen to a public BV video in ChatGPT | No | [Dedicated endpoint](docs/chat-delivery.md#english) with HTTPS, OAuth and native video tools. Tailscale Funnel works without your own domain. |
| Connect a remote client such as ChatGPT | Depends on the engine | [Remote access](mcp/README.md#remote-access) requires a reachable HTTPS endpoint and authentication |

Local frame extraction does not call Gemini. Your client may send frames to its own cloud model. Check how it handles images before sharing private media. Video URLs may require downloads.

![VidInspect MCP Manager with source, model and sampling options](docs/images/video-analysis.png)

On Windows, use a private local NTFS cache directory. Avoid FAT32 and exFAT. If `MEDIA_CACHE_ACCESS_DENIED` says the file is in use, close the application holding it and retry manually. For a permissions error, keep the original file and check [media cache access](mcp/README.md#media-cache-access).

### Gemini web app compatibility

- **Bilibili videos.** Pass the full BV ID directly to analysis, probe or frame extraction. The server expands it. Image display in the Gemini web app is a separate compatibility issue.
- **Viewing frames.** `zoom_in_frames` returns images and timestamps by default. In our test, the server created the contact sheets, but the assistant in the Gemini web app saw only metadata such as timestamps and cache paths. The analysis report was still available. Ask the assistant to label descriptions taken from the report so you can tell which frames it inspected directly.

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

Choose the example for your client and replace both paths with **absolute paths**. Keep any existing servers. The client launches VidInspect over STDIO.

- **Windows** uses the path format below.
- **macOS / Linux** users should use `/absolute/path/to/mcp/.venv/bin/python` for the interpreter and `/absolute/path/to/mcp/stdio_server.py` for the script.

**Claude Desktop / Cursor / Antigravity · JSON**

Merge the `vidinspect_local` entry into your client's `mcpServers` object. The [Antigravity](https://antigravity.google/docs/mcp/) app, IDE and CLI use `mcp_config.json`.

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

**[Claude Code](https://code.claude.com/docs/en/mcp) · Command line**

Replace both paths as described above and run this command in the project where you want to use VidInspect.

~~~sh
claude mcp add --transport stdio vidinspect_local -- "C:/path/to/mcp/.venv/Scripts/python.exe" "C:/path/to/mcp/stdio_server.py"
~~~

Save and restart the client. Ask your assistant to call `check_environment`. An environment report confirms the connection. If the tool is missing, check the [client configuration and working directory](mcp/README.md#connection-and-privacy).

These examples follow each client's MCP configuration format. We verified local connections and frame extraction with the MCP SDK. We haven't tested every client individually. Tool access and image support can vary by client version, model and workspace permissions.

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
2. Restart the MCP process or the local STDIO client. The entry point ignores inherited project settings. Hosts matching `NO_PROXY` connect directly. Otherwise the dedicated variable takes priority over `HTTPS_PROXY` and `HTTP_PROXY`.
3. Local DNS must return public addresses even with a proxy. For a restricted address warning, check the video, redirect and media domains. Fake-IP can return restricted addresses such as `198.18.x.x`. Ask your network administrator to check DNS or use an authorized local file.

See [proxy selection and troubleshooting](mcp/README.md#video-proxy-and-dns). Share the error code, stage and diagnostic ID only. Keep credentials, full URLs and `.env` private.

## Eight tools

Local and standard remote connections list all eight tools. The dedicated Chat endpoint exposes only analysis, probe, progress, report reading and frame extraction. It delivers video through `inspect_video`.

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
    B -->|Dedicated endpoint, public BV| F[Current model watches and listens]
~~~

## Privacy and costs

- Within one trusted V2 project, Manager, local MCP and the remote service can share Gemini settings, paid budgets and a usage ledger. Manager keeps its own video cache. Separate installations have separate ledgers even when they use the same billing project.
- Direct viewing gives the client access to the whole video, even for a question about one scene. Anyone with the temporary link can download the full file for five minutes. Keep the link private.
- Gemini receives submitted media. Only share authorized content. Use separate Free and Paid projects. Paid starts disabled and requires explicit approval. Estimated costs and budget thresholds cannot guarantee a billing ceiling.
- Authorized users sharing a cache can discover previous reports by URL. Isolate caches by trust group. Keep URL checks and authentication enabled. Never expose the optional unauthenticated loopback listener.
- Check the original task and billing records before retrying. Keep credentials, private upload links, reports and ledgers out of public issues.

[Development and testing](CONTRIBUTING.md) · [MIT license](LICENSE) · [Server reference](mcp/README.md)
