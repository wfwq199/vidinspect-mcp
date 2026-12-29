# VidInspect MCP 1.0.1

VidInspect MCP serves eight video tools by default over STDIO and Streamable HTTP. Gemini analyzes images and native audio. The local engine uses subtitles and audio energy without sending video to Gemini. A URL can still require network access. For frame evidence, read the actual decoded frames with `zoom_in_frames`.

### Experimental Chat delivery

See the [single-origin setup and rollback guide](../docs/chat-delivery.md#english). The dedicated OAuth listener exposes five tools. Set `VIDEO_MCP_CHATGPT_DELIVERY` in the dedicated working directory’s `.env`. Use `off` to retain the original listener, `explicit` to allow only an explicit `engine="chatgpt"`, or `default` to deliver eligible BV requests when the engine is omitted or set to `default`. Each listener has one default across clients. The shared report engine still accepts only auto, local and gemini.

The service expands a bare BV in `inspect_video`, `probe_video` and `zoom_in_frames`. Native delivery returns JSON text with `status=media_ready`, `engine=chatgpt`, `media_url`, `source_range_sec` and `next_action`. Continue viewing and listening in this turn. A time range guides the model and still grants the full file. Never echo the URL. Use the existing report flow below for local and Gemini requests. Existing fixed plans keep their bound copy. Read completed segments by cache key.

Run `vidinspect-check --check-chat` with a configured project origin or pass the confirmed HTTPS origin as its argument. `--json` includes the attempt, stage, HTTP status and RPC code where available. Pass the same resource path as the server with `--mcp-path` if customized. The Chat check omits local file paths. The default local check remains offline. The unauthenticated check cannot verify tool registration or client understanding.

With a dedicated Chat listener, its optional loopback endpoint cannot create upload tickets or link to settings. For local `result_status=partial`, use the returned `markdown` and `warnings`. A background task retains the same bounded outline for the normal seven-day task lifetime. It uses only subtitles from the current attempt, has no report key and preserves the earlier saved report. Ordinary URL downloads and private and anonymous BV downloads use the same audio checks. Conflicting audio declarations keep video-only copies limited to frames, including across restarts. One file record holds the measurements and the content digest when computed. Reusing the same copy avoids a new probe. Anonymous delivery alone needs no full-file hash. Probes, caption-only summaries and Manager previews can invalidate silence without downloading video. An outstanding conflict survives removal of the video alone and a failed replacement. New requests prefer the repaired copy. Check `audio_analysis` before reporting audio findings. Confirmed silence is `no_audio`. Missing or unexamined audio is `not_analyzed`. The client can repeat the original request after recovery. Do not switch engines or repeat a paid call automatically. See [recovery and revocation](../docs/chat-delivery.md#recovery-and-revocation).

### Saved reports and new submissions

Use `read_timeline_chunk(cache_key=...)` for the saved result. An analysis by URL checks the known copy within the current access context. The server retains earlier keys when the content changes. A normal hit does not poll the site. A cached report cannot establish that a site has kept the same video. After cleanup, the latest confirmed digest can still identify the matching report. Frame extraction, delivery and new model requests require eligible media.

A pinned window retains its original media and selection. The worker checks the live Profile and model. It checks media eligibility and permission before each file upload and generation. A metadata observation can invalidate a silent copy while a clip is being encoded. If a change occurs after upload, the client attempts cleanup and stops before generation. A request that already started may finish. Check the original task, saved windows and receipts before deciding whether to continue. Paid calls require the original authorization and current budget.

## Install and check

Start from a new project directory. Use its own `.env`, cache, grants and client entry. Launchers ignore inherited `VIDEO_MCP_*`, Gemini profile keys and model choices, and the browser cookie selector. Set these in this project’s `.env`. Paid starts disabled and the ledger covers this project alone.

Install FFmpeg and ffprobe. Install a JavaScript runtime such as Deno if required by the sites you use with yt-dlp. From the MCP source directory, create a virtual environment. The Windows example uses Python 3.12.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\vidinspect-check.exe
```

On macOS or Linux, create the environment with `python3 -m venv .venv` and use `.venv/bin/python` and `.venv/bin/vidinspect-check`. A built wheel can also be installed with `python -m pip install <wheel-path>`. Use the project directory as the working directory. For a new installation, copy `env_example.txt` to `.env` if no configuration exists. Restrict access to the file and cache. Never include them in an archive for distribution.

### macOS and Linux

From the mcp source directory, install FFmpeg with your package manager first. Use Python 3.11 or later.

~~~sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
test -e .env || cp env_example.txt .env
.venv/bin/vidinspect-check --strict
~~~

The default check prints a report. Add --strict to exit with code 1 if Python, FFmpeg, ffprobe, the MCP SDK, Pillow or google-genai is unavailable. A missing API key, yt-dlp or Deno alone does not fail this check. Check the PATH used by the actual client. A successful check does not validate credentials or model access.

## Connection and privacy

For a local client such as Codex, use STDIO with the project interpreter. Replace these example paths with your installation paths.

```toml
[mcp_servers.vidinspect_local]
command = "C:/path/to/mcp/.venv/Scripts/python.exe"
args = ["-m", "video_mcp.server", "--transport", "stdio"]
cwd = "C:/path/to/mcp"
```

### Claude Desktop and Cursor

For a local STDIO server, merge the vidinspect entry below into the mcpServers object in the [Claude Desktop configuration](https://py.sdk.modelcontextprotocol.io/get-started/real-host/) or [Cursor MCP configuration](https://cursor.com/guides/coding-agent-mcp). Use absolute paths and restart the client. This example uses the source checkout. The included launcher makes the mcp directory the working directory for .env and cache discovery. Keep credentials out of client JSON.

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

On macOS or Linux, replace command with /absolute/path/to/mcp/.venv/bin/python and the first argument with /absolute/path/to/mcp/stdio_server.py. Client support for images, uploads and approvals varies. Test the connection with check_environment before submitting media.

### Media cache access

On Windows, use a private local NTFS directory for `VIDEO_MCP_CACHE_DIR`. FAT32 and exFAT lack the access control lists needed for this setup. New downloads and private uploads (including subtitles and metadata) grant access to the Windows account running the process, SYSTEM and Administrators. This lets a desktop client and a scheduled service under the same account reuse media. Keep the cache private. Use separate cache directories for different accounts.

If `MEDIA_CACHE_ACCESS_DENIED` says the file is in use, close the application holding it and retry manually. Brief retries apply only to local file operations. No download or API call is repeated. Local `VIDEO_CACHE_DIAGNOSTIC` events include the operation and available OS error codes. Share only the diagnostic ID and error code when reporting an issue.

For a permissions error, check which account runs the server and whether it can read this video. For an inaccessible download, have the owner back it up and restore access to that file alone, or use a separate private cache for future downloads. Do not change permissions recursively or share the entire cache. A readable saved report does not prove that the media can be opened.

`FRAME_SAMPLING_FAILED` means FFmpeg could not sample frames. `MEDIA_PROCESSING_FAILED` means it could not prepare a segment. Check the source, FFmpeg and free disk space.

### Remote access

For a remote client, configure `VIDEO_MCP_PUBLIC_BASE_URL` with your HTTPS origin and set a strong `VIDEO_MCP_OAUTH_PASSCODE` privately. Forward the HTTPS origin to a loopback listener. A standalone example follows.

```powershell
.\.venv\Scripts\python.exe -m video_mcp.server --transport streamable-http --host 127.0.0.1 --port 8000 --path /mcp --disable-local-files
```

- Register your HTTPS origin plus `/mcp` with the client and select OAuth. The server publishes protected-resource and authorization-server metadata. It supports dynamic registration, PKCE S256, owner approval and refresh token rotation. A predefined client needs `VIDEO_MCP_OAUTH_CLIENT_ID` and its exact `VIDEO_MCP_OAUTH_CLIENT_REDIRECT_URI`. Use `VIDEO_MCP_OAUTH_CLIENT_SECRET` for a confidential client. `VIDEO_MCP_AUTH_TOKEN` configures a static Bearer credential.
- Keep Host and Origin validation enabled. Forward the correct Host header, allow streamed uploads, disable proxy response buffering for MCP and avoid logging query strings or authorization headers. HTTP denies arbitrary local paths by default. For a limited local directory, omit `--disable-local-files` and explicitly set `--allowed-media-dir`. The optional `--local-http-port` serves an unauthenticated loopback listener alongside an authenticated primary listener. Keep it private.
- Sign in at `/settings` before reading settings. The owner can save changes for subsequent requests. Runtime preferences live under the configured cache directory. Raw model output, OAuth state, submitted media and ledger data are private. Restrict local access. Remote reads apply the safety view.
- An upload URL contains a short-lived single-use ticket in the fragment. Treat the whole link as private. The browser sends the ticket in the upload header and requires the owner passcode in OAuth mode. Query-string credentials are rejected. A ticket defaults to 15 minutes. A completed upload cannot be consumed again. Upload one video with an optional SRT or VTT file.

## Tools and results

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

For local uploads, wait for a ready status before passing `upload:<id>` as the source. For `zoom_in_frames`, the default padding is two seconds. Pass `pad_sec=0` for strict frame bounds. Distinguish observed content from model inference. Do not cite unverified timestamps as verified.

### Reuse reports across conversations

The cache root can be a directory link or a Windows junction. History discovery skips redirected report entries and linked report files. Keep the cache private to trusted users.

Call probe_video with the video source and history_only=true before generating a report. This lookup does not contact the video site or Gemini. For redirected links, omit history_only to resolve the destination and fetch current metadata. Results list up to ten reports, newest first. Pass next_history_offset as history_offset for the next page. Read relevant entries with read_timeline_chunk using the returned cache_key. Compare the actual content, scope and age with the request. A complete window does not mean the entire video was analyzed. Verify visual details with zoom_in_frames as needed.

History belongs to the single-owner server cache. Clients sharing this cache can find reports for the same link across conversations. Use separate cache directories for independent users. Results omit prompts and raw content. A URL can change after analysis. Uploads require their original valid reference. Local files require a matching content and subtitle fingerprint, unavailable in older local reports. Discovery does not change exact analysis keys or authorize new Paid requests.

### Analysis and authorization

- Omit `engine` to inherit the selected default. Engine `auto` chooses Gemini when configured and otherwise selects local processing. `detail` applies to local analysis only. For Gemini, use `focus` for the subject and desired detail.
- `media_resolution` accepts `low`, `medium` or `high`. Omit it to inherit the setting. Built-in values are medium resolution, 1 FPS, automatic thinking and native analysis. Explicit parameters take precedence over Profile and global settings. Set `start_time` and `end_time` to focus on an interval.
- Use separate Free and Paid projects. Free is enabled by default and Paid is disabled. Both default models start at `gemini-4-hydrogen`. Configure them independently in Manager or with `GEMINI_VIDEO_MODEL_FREE` and `GEMINI_VIDEO_MODEL_PAID`. Omit `gemini_video_model` to use the Profile default. GPT and Codex need explicit approval for a specific override before passing that ID and `model_override_authorized=true`.
- For new MCP analyses, omit `api_profile` unless the user chooses a profile. When Manager defaults to Paid, ask before switching to Free. Only after the user chooses Free, pass `api_profile="free"` with `free_override_authorized=true`. Otherwise an explicit Free request returns `FREE_OVERRIDE_AUTHORIZATION_REQUIRED` before submission. A client with an older tool list may need to refresh it. The flag records the caller's assertion of consent. It cannot enable a disabled profile or authorize Paid.
- Use `probe_video` and `read_timeline_chunk` to read saved reports without new approval. A new `inspect_video` request could start generation even if a cached result is expected. Existing segment plans keep their original profile.
- Explain costs and obtain separate approval before using `api_profile="paid"` with `paid_authorized=true`. Keep both budget fields when enabling Paid. Positive daily and monthly thresholds apply to recorded cost estimates. A single request can cross a threshold. Zero disables that threshold. Pending Paid usage, unresolved costs under an active threshold or an unverifiable budget block new Paid requests. Check the ledger before resubmitting. No automatic model change, Paid fallback or retry occurs.

### Fast results, tasks and saved reports

ChatGPT can show separate activity labels for checking video information, analysis, progress checks, report reading and frame extraction. The client controls how it displays these labels. A completed progress check only means that the tool returned. Check the task status before treating the analysis as complete.

The tool descriptions guide the assistant to use manual checks by default. The client decides how to present shortcuts. Users can always ask for progress in the chat.

1. Use an immediate result directly. The server waits up to 0.7 seconds. If the task is queued or running, keep its `task_id`, acknowledge submission and end the turn. When the user asks for progress, call `get_video_analysis_progress(task_id=...)` once. Each call waits up to 15 seconds and returns early on success or failure. If still pending, report the current stage and end the turn. Only poll continuously when the user explicitly requests automatic checks or asks to wait until completion. Stop on a terminal result. Never resubmit to check progress.
2. To prepare physical windows, pass `adaptive_sampling=true` and optionally `segment_duration_sec` (default 120). Preparation can fetch media but makes no Gemini generation. Use the returned `analysis_key` and window list, either immediately or after task completion. Submit each authorized window with only that key and its one-based `segment_index`. Check coverage with `get_video_analysis_progress(analysis_key=...)`. The plan binds the media content, model and Profile. Saved windows remain readable even when the copy is gone. Pending or refreshed windows require a qualified copy at the recorded location. If it becomes unusable, prepare the plan again with the same source and settings. Identical verified bytes can restore the binding and keep prior results. Different content gets a separate plan.
3. Obtain approval before forcing a new generation with `force_refresh=true`. For a Paid window renew Paid authorization. For an explicitly overridden plan renew model authorization as well. Do not force-refresh plan creation.
4. Read a saved result with `read_timeline_chunk(cache_key=...)`. Omit both times for report order. Start without a cursor or offset. When `next_cursor` is present and non-null, pass it as `cursor` with the same key and time selection. Rebuild fields in path order using zero-based indices. Append text fragments at their Unicode offsets up to the reported length. For very small inline limits, start with `content_offset=0` and follow `next_content_offset` while concatenating `content_text`. The example retains `VIDEO_MCP_INLINE_CHAR_LIMIT=6000`.
5. Read verified coverage separately from available content. Unverified chapters and plain text can still be useful. Reports from this project can be read by their original IDs subject to authorization. A failed empty response is never a successful cache hit.

## Video proxy and DNS

These settings apply to video URL checks and downloads, including media and subtitle requests. The dedicated variable does not configure the Gemini SDK or the public MCP endpoint. Local file extraction needs no upstream proxy.

For a proxy running on the server machine, edit the project's `.env` and replace the example port with your HTTP or HTTPS proxy port. Restart the server after editing. Settings inherited by the process win over file entries with the same name.

~~~dotenv
VIDEO_MCP_UPSTREAM_PROXY=http://127.0.0.1:7890
~~~

The video fetcher uses the following order for each host. Windows system proxy settings alone do not configure it.

1. `NO_PROXY` matches comma-separated hosts and their subdomains. A match uses a direct connection. A wildcard `*` matches all hosts.
2. `VIDEO_MCP_UPSTREAM_PROXY` selects the upstream. Values `none`, `direct` or `off` request a direct connection.
3. For HTTPS targets, check `HTTPS_PROXY` then `HTTP_PROXY`. Reverse the order for HTTP targets. Lowercase versions of these standard variables are also recognized. With no match the connection is direct.

Direct and proxied requests use the same public-address checks. The server resolves each destination locally and opens a tunnel to a validated IP using CONNECT when using an upstream proxy. The proxy must support this even for HTTP targets. An upstream proxy cannot replace local DNS.

| Symptom | What to check |
| --- | --- |
| `OUTBOUND_TARGET_DENIED` | Check the original and redirected destinations. Even one restricted DNS answer can block a host. Fake-IP answers such as `198.18.x.x` are one possible cause. An internal URL is intentionally restricted. |
| `URL_PROBE_FAILED` | Check DNS on the server, then the proxy endpoint, permissions and support for CONNECT to a public IP. A timeout alone does not identify the cause. |
| `ACCESS_DENIED` with an outbound check warning | Media or subtitle hosts can differ from the original host. Check their DNS and proxy rules. For an unsupported proxy scheme, verify the HTTP or HTTPS port. |
| `MEDIA_HTTP_403` or `MEDIA_ACCESS_CONTEXT_REQUIRED` | Check access to the video on the source platform. These errors alone do not establish a proxy problem. |

When in doubt, use an authorized local file or private upload. Retain the diagnostic ID, error code and stage. Never post a full proxy URL, credentials, cookies, signed links or your environment file.

## Diagnostics

Keep the error code, stage and diagnostic ID. Match them to the local Manager logs and any saved request receipt. The optional DEBUG loggers `video_mcp.gemini_diagnostics` and `video_mcp.tool_diagnostics` may expose private upstream details. Keep debug output local. At `files_poll`, `GEMINI_FILE_PROCESSING_TIMEOUT` indicates a deadline and `GEMINI_FILE_PROCESSING_FAILED` indicates a provider failure.

## License

Released under the [MIT License](LICENSE).
