# VidInspect MCP

[![Tests](https://github.com/wfwq199/vidinspect-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/wfwq199/vidinspect-mcp/actions/workflows/ci.yml) ![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB) [![License MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

[简体中文](README.md) · English · [Changelog](CHANGELOG.md) · [Security](SECURITY.md)

**Analyze videos, build timelines and inspect keyframes with your preferred AI assistant.** Use VidInspect MCP [locally](#connect-a-local-mcp-client) with Claude Desktop, Claude Code, Codex, Cursor and Antigravity, or [remotely](mcp/README.md#remote-access) with ChatGPT and other MCP clients.

**Extract frames without a Gemini key.** Give your assistant a video URL or local file. Ask it to pull frames by timestamp, build a timeline from subtitles and audio features or find a saved report. Enable Gemini when you want to analyze visuals, speech and music together.

**Send a BV ID in Chat** (experimental). A [dedicated OAuth endpoint](docs/chat-delivery.md#english) can deliver a public Bilibili video to the current model for viewing and listening when the client provides video tools. A one-time request for local analysis or Gemini leaves subsequent defaults unchanged. Fresh installs start with delivery off.

When local analysis returns `result_status=partial`, read the outline and warnings in the response. For background work, use the original `task_id`. A partial outline has no report key and uses only subtitles from this attempt. Downloaded videos without audio remain available for frame extraction. Full analysis and native delivery require an audio track or confirmed source silence. Saved windows remain readable. New work on a window requires an eligible copy of the original content. If the binding breaks, rebuild the plan with the same link and parameters to recover progress for identical content. If the video was cleaned up, the latest confirmed digest and matching analysis settings still identify the saved report. A cache hit does not check for remote changes. See [result recovery](docs/chat-delivery.md#recovery-and-revocation).

Reading by key returns the saved report. Analysis by URL checks the configured access context and the locally known copy. A repaired soundtrack or a replacement video can produce a separate report. Switching or clearing the browser setting may require one fresh download. If the audio declarations conflicted, retry through the same entry point after recovery. Free and Paid both honor disabling a Profile or model before submission. Check receipts and completed windows before retrying because a request already sent may incur usage.

## Install with an AI agent

If the user has chosen native viewing, follow the [dedicated setup guide](docs/chat-delivery.md#english). Set up a separate connection and OAuth for this project. Reuse them on restart. Run environment checks locally. The extra loopback listener cannot issue uploads in this configuration. See [recovery and revocation](docs/chat-delivery.md#recovery-and-revocation) for the scope of a reset. Uploads, settings and the environment tool are absent on that listener. The standard instructions below apply to existing installations.

Send the repository link and “Install this for me” to an agent that can run commands on your computer, such as Codex, Claude Code or Cursor. Or copy this sentence.

~~~text
Follow the AI setup guide at https://github.com/wfwq199/vidinspect-mcp/blob/main/README_EN.md to install and test VidInspect MCP, then help me decide whether to add Gemini and remote access.
~~~

- **Local tools** need no key or domain. Extract frames, read existing subtitles and measure changes in volume. The local engine cannot interpret speech without subtitles or identify music.
- **Gemini analysis** requires a key but no domain. It can combine visuals, speech, tone and music in a report. Available models and free quotas depend on your project.
- **Remote access** is independent of Gemini. A stable HTTPS endpoint and authentication are needed for the remote setup described here, including ChatGPT.

**For the installing agent** — Follow the checklist even if the user only sends the repository URL and asks for installation. Frame extraction is the first check. Explain what works and what remains, then offer the next steps without asking the user to find another prompt. If they explicitly want local frames only, go straight to the usage example after verification. [Manual installation](#get-the-source-and-dependencies)

<details>
<summary>Agent checklist (no need to copy)</summary>

1. **Install separately.** Verify the SHA-256 of the source bundle and extract it to a new directory. Use a fresh `mcp/.env`, Manager configuration, cache and client connection. Leave other installations, credentials, grants and reports alone. Paid starts disabled. The local ledger tracks only this instance, even when several installations share a billing project.
2. **Configure locally.** Follow the [installation steps](#get-the-source-and-dependencies) for Python, FFmpeg, ffprobe and `mcp/.venv`. On Windows, check Tkinter, configure [Manager](#windows-manager) and create a desktop shortcut to `manager/start-manager.cmd`. If the client supports local MCP, back up its settings and [add vidinspect_local](#connect-a-local-mcp-client) using absolute paths. Keep other servers intact.
3. **Verify frames.** Run `vidinspect-check --strict`. Use FFmpeg to create a six-second clip in a separate directory with changing visuals and a tone. Add a short phrase using local speech synthesis if available. Avoid private videos. In the client, call `check_environment`, then `zoom_in_frames` with `pad_sec=0`. Verify a grid of four frames from the first five seconds. For Manager alone, use 关键帧 (Keyframes).
4. **If a reload is needed**, explain how to reload or restart. An SDK check can verify the server while the client remains unverified. Replace the placeholder with the actual path and give the user this sentence for a new chat:
   > I've restarted. Continue the setup at https://github.com/wfwq199/vidinspect-mcp/blob/main/README_EN.md. Run VidInspect's `check_environment`, then test `zoom_in_frames` on `<absolute path to test clip>`. Help me decide whether to add Gemini and remote access.
5. **Offer analysis.** Report the installation path, launch steps, test clip path and verified results. If only frames were tested, say audiovisual understanding is unverified. Ask “Do you want to analyze speech without subtitles, music and visuals together? I can help set up Gemini Free or keep just the local tools.” If accepted, follow the Gemini section below. Otherwise skip it. Check existing settings first and preserve keys and project defaults.
6. **Confirm where to use it.** If the user hasn't said, ask “Will you use it only on this computer, or also remotely from ChatGPT?” Remote access also works with the local engine. Follow the remote guide below only if requested. Skip questions already answered.

**Finish with one example the user can try.** Choose one that matches what you verified and fill in the actual test clip path. For Manager alone, show the equivalent steps in the app.

- Local frames verified — “Extract four frames from the first five seconds of `<absolute path to test clip>` with `pad_sec=0` and describe what changes. Don't call Gemini.”
- Gemini verified — “Read the saved report for `<absolute path to test clip>` and describe how the visuals and sound change over time. Don't submit a new analysis.”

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
<summary><strong>Optional · Connect from ChatGPT</strong> (online host, stable HTTPS address and authentication required)</summary>

Check [OpenAI's custom MCP guide](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt) and your account and workspace permissions first. Keep the computer running MCP online.

**Want to use your phone?** Add and authorize the connection on the web first. On your phone, open a new chat in the same account and workspace and ask “Use VidInspect to call `check_environment` and show me the results.” An environment report from the tool confirms mobile access for your setup.

- If you already have a suitable HTTPS endpoint, Cloudflare is optional. [Publishing a fixed address through Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/get-started/) requires a domain connected to Cloudflare. A subdomain of an existing domain works.
- [Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) require no domain but assign random addresses and lack SSE support. Use them only for temporary testing.

When using Windows Manager, skip `cloudflared service install`. If **Continue** is disabled, check that the tunnel has connected. For an existing tunnel, use [Routes → Add route → Published application](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/) to set the subdomain. Check the service and metrics ports separately.

~~~text
Help me connect VidInspect MCP to ChatGPT using the Remote access section in mcp/README.md.
First confirm that my account can add a custom MCP server. Check my existing HTTPS endpoint and host.
If I need Cloudflare Tunnel, list the domain, account and possible costs. Do not buy anything or expose a service yet.
Explain the deployment, what data it can access and how to turn it off. Wait for my approval before deployment.
If Manager runs the tunnel, avoid installing a second system service. Stop only this setup’s temporary processes before starting scheduled tasks.
Use OAuth and HTTPS, keep outbound checks enabled, disable remote access to local files
and never forward an unauthenticated port. Guide me through setting the passcode locally. Keep credentials out of chat.
Give me the correct /mcp URL. Walk me through authorization on ChatGPT web and call check_environment.
Confirm connectivity only after a tool response. If I want mobile access, help me test it separately.
Report anything you could not verify.
~~~

</details>

## Choose how to use it

Local connections use STDIO and require no domain, public endpoint or OpenAI API key. Remote connections use Streamable HTTP. To inspect frames directly, your client must pass images from tool results to a model that accepts images.

| Goal | Gemini key | Connection |
| --- | --- | --- |
| Check a scene or read on-screen text | No | Local MCP with `zoom_in_frames` |
| Build a timeline from subtitles and audio features | No | Local MCP with the local engine |
| Analyze video and audio together | Yes | Local MCP with Gemini |
| Use the Windows desktop app | Only for video analysis, optional for frame previews and exports | Standalone [Manager](manager/README.md) with a Chinese interface |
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
claude mcp add --transport stdio vidinspect -- "C:/path/to/mcp/.venv/Scripts/python.exe" "C:/path/to/mcp/stdio_server.py"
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

The table describes the original mode. The dedicated Chat endpoint exposes only analysis, probe, progress, report reading and frame extraction.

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
