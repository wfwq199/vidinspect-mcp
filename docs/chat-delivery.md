# 在一个 Chat 入口交付公开 BV 视频

[English](#english) · [MCP 安装](../mcp/README.md#install-and-check) · [安全说明](../SECURITY.md)

**试验性功能。** 本地 SDK 能验证协议、取片和恢复。普通 Chat 是否主动选中工具、完整看听、在重启后保持登录以及自动续期，仍需在获准的实际连接上核验。独立 Python 服务可以先在本机安装。连接器独立部署，源码中没有附带节点身份或隧道服务。

## 选择入口

| 入口设置 | 裸 BV、完整 BV 链接，省略 engine 或传 default | 明确传 chatgpt |
| --- | --- | --- |
| off（缺省） | 原报告偏好 | 说明未启用 |
| explicit | 原报告偏好 | 交付符合条件的原片 |
| default | 直接交付符合条件的原片 | 交付符合条件的原片 |

只在独立项目的 `mcp/.env` 设置 `VIDEO_MCP_CHATGPT_DELIVERY`。启动入口忽略继承的项目配置。修改后重启该服务。原有上传、设置页面和环境工具需要保留时继续用原入口。专用入口只有 `inspect_video`、`probe_video`、`get_video_analysis_progress`、`read_timeline_chunk` 和 `zoom_in_frames`。它拒绝本地路径与已有的上传引用。STDIO、同进程的免认证回环仍用原工具集，不能签发。不同客户端接入同一主入口就共享它的默认值。

专用主入口不挂载上传和设置页面。此时附加的免认证回环仍列出八项工具，环境报告显示上传不可用、设置地址为空。调用上传会直接返回 `UPLOAD_PORTAL_UNAVAILABLE`，不会创建待上传任务。需要上传时使用已获准的普通服务。

要求模型自己看或听原声时传 `engine="chatgpt"`。本次用本地、Gemini 或自动选择报告引擎时分别传 `local`、`gemini` 或 `auto`。不改共享偏好。已有报告直接按 `cache_key` 和完整游标读。只查历史用 `probe_video(history_only=true)`，只看一帧用相同起止时间、`count=1` 和 `pad_sec=0`。固定分段按原计划、时间、媒体和授权续跑，已完成段直接回读。

## 安装与授权

1. 优先复用用户已确认且满足要求的独立 HTTPS 地址和 OAuth 状态。若需公网，先说明个人网络对外暴露、证书可能公开主机名、服务可达范围、持链下载和撤销方式。明确获准后才能开通转发、登录或保存专用节点身份。临时许可不包括常驻、开机启动或更改全局策略。
2. 按 MCP 安装说明准备独立工作目录和 Python 环境。工作目录保持在该项目的 `mcp`，激活虚拟环境。确保 FFmpeg、ffprobe、yt-dlp 可以运行。私有目录只给该服务账户使用。原项目和已配口令不要覆盖。
3. 用户已选择新专用入口时，在本机交互终端运行以下命令。安装助手将已确认的 HTTPS 源代入一次。已配置地址可省略。只在没有授权口令时由用户在本机隐蔽输入。需要保留报告优先时给配置命令加 `--mode explicit`。配置不启动服务或隧道。Windows 按启动时的大小写规则读取 `VIDEO_MCP_OAUTH_PASSCODE`。同名值冲突时保留正确的声明。助手与管理器共享写入保护，出现并发保存时保留外部修改，提示冲突。

```text
vidinspect-check --strict
python setup_chat.py https://video.example.invalid
vidinspect-mcp --transport streamable-http --host 127.0.0.1 --port 18246 --path /mcp --disable-local-files --stateless-http --json-response
```

`18246` 为示例独立空闲端口。主监听仅使用 OAuth 并保留 Host 校验。不要添加静态令牌、匿名选项或本地目录授权。使用同一个私有缓存目录，OAuth 状态文件保持单实例写入。无需 Gemini 密钥即可交付原片。

## 单个 Funnel 或已有受控 HTTPS 入口

无自有域名时可在已获准的独立 Tailscale 节点上试用单个 Funnel。使用节点对应的稳定 HTTPS 源。先在本机核对连接器帮助、当前节点身份、证书及 Funnel 权限。确认允许公开后，前台仅转发到上述有 OAuth 的回环主监听。例如连接器支持相应语法时，使用 `tailscale funnel --https=443 http://127.0.0.1:18246`。不要启用后台常驻。该部署示例尚待实际安装后重启验收。不会为缺失的授权自动改变网络策略。

已用受控 HTTPS 时，沿用符合下列条件的入口即可。保持原 Host，按原方法、路径、Range 和响应状态透传，不重写为本地 Host。关闭请求体记录、路径日志、缓存和诊断采样。仅删查询串仍会泄露票据。外层无法关闭记录时不要开放交付。服务只向以下路径提供功能。

- `/.well-known/oauth-protected-resource` 及其 `/mcp` 变体、`/.well-known/oauth-authorization-server`、`/.well-known/openid-configuration`
- `/oauth/register`、`/oauth/authorize`、`/oauth/token` 与受保护的 `/mcp`
- `/v/{ticket}/video.mp4` 的 GET、HEAD 和单段 Range

不要把免认证回环、设置、上传、缓存、管理或指标监听交给连接器。视频上游代理只影响下载，参见[代理和 DNS](../mcp/README.md#video-proxy-and-dns)。连接器使用自己的网络环境。独立排查入口证书、源站拒绝和视频代理问题。

在同一工作目录另开终端，用已保存的源运行 `vidinspect-check --check-chat --json`，也可由引导直接传入 `--check-chat <HTTPS源>`。检查全程不带凭据。预期 MCP 返回 401 并指向本源，资源发现和授权发现一致，未签发路径的 HEAD 收到带服务标记的 404。仅临时网络错误和网关 5xx 会在当前窗口内间隔 4 秒重试，仅重试未完成阶段，累计最多 30 轮、120 秒。达到时限时保留已完成记录和最后等待位置。证书错误、明确拒绝、协议或定义不符时检查失败阶段。普通检查不联网。服务若使用 `--path /tools/chat`，预检加 `--mcp-path /tools/chat`，客户端与入口允许列表也使用相同资源路径。MCP 必须返回与本入口匹配的 Bearer 质询。Chat 文本和 JSON 仅输出依赖名称、可用性和分阶段结果。遇到 `CONFIGURATION_UNREADABLE`，检查项目 .env 的读取权限、路径及 UTF-8 编码。遇到 `INVALID_ENDPOINT`，核对 HTTPS 源及 MCP 路径。遇到 `DEPENDENCY_CHECK_FAILED`，检查本机依赖是否可访问。普通环境报告可能含本机路径，勿直接分享。

首次安装为本项目建立单独的客户端连接。把该源的 `/mcp` 作为连接地址，使用 OAuth。只有新身份、旧授权已失效或客户端确需授权时才登录。工具定义变了或仍调用旧工具时，在原连接中刷新一次，再到新对话核对真实工具名和参数。刷新工具、令牌续期和重装连接是三件事。旧私密路径不能代替 OAuth 授权。

## 交付与恢复

- 支持完整匹配的 BV 号和 `www.bilibili.com`、`bilibili.com`、`m.bilibili.com` 上的标准 HTTP(S) 视频地址。可带单个正整数 `p`、既有跟踪参数和尾斜杠。未知或带访问凭据的查询停在下载前。短链和其他网站仍走原报告流程。显式原生失败不自动转报告。
- 只交付无需浏览器身份的 H.264 MP4。有声时需要 AAC。无声需来源明确确认。格式不兼容时停止，不自动重编码。关闭原生交付且未配置 Cookie 时保留原私有目录。浏览器配置不同的报告分别定位私有媒体，清空配置不会接管已知来自浏览器的副本。新目录 `public-bv/` 只保存经检查的匿名媒体和文件身份记录，禁止迁入旧文件。遇到权限错误或文件更换先检查私有缓存，保留原件。
- 匿名报告、固定分段和取帧优先选择可复用格式，下载器一次选流。文件与核验记录一同发布。只有 `verified/` 中有声或确认无声的兼容片可凭有效证明签发。`analysis/` 保留可分析的其他格式。`frames/` 仅供取帧。来源不明的平铺副本不能签发。
- 只清理视频时，空目录或仅有有效证明的目录可在同一下载锁下恢复。新文件必须重新核验。旧证明不能授予新文件音轨资格，旧链接继续失效。保留的证明如果记录了实际音轨或缺轨冲突，后来的单轨副本不能仅凭一份无声声明恢复资格。删除整个来源缓存会同时清除这份记录。遇到未知内容、权限问题或文件占用时保留原件，先排查本机缓存。
- `audio_analysis` 为 `analyzed` 表示已分析，`no_audio` 表示确认无声，`not_analyzed` 表示未分析。下载的普通链接和 BV 使用同一规则。实测存在音轨时可继续分析。若没有音轨，下载格式清单需明确全部无声。任一路声明有声或证据不足时，只能取帧，本地分析可返回提纲，Gemini 不提交新请求，原生入口不签发新链接。
- 系统把时长、画面、编码和音轨判断绑定到文件标识，保存在私有目录的 `source-tracks.json` 或匿名目录的 `video_low.json` 中。文件不变时复用这些事实，纯原生热命中不额外查询来源。标准 BV 下载会核对返回的 BV 与分 P。文件摘要和实测信息随同一份证明原子写入。匿名取片和取帧无需预读全片，首次需要核对内容时才补入摘要。摘要本身不能证明来源或音轨。同一来源的探测、字幕提纲或桌面预览取得明确有声声明时，会使当前无声证明失效。旧计划若绑定了另一种格式的无声片，执行新窗口前也会核对同一来源较新副本已有的音轨证据。这些入口不为确认音轨额外下载视频，纯历史查询也不会改变证明。匿名 BV 按分 P 区分，并与私有缓存分开。
- 暂无可绑定的证明或只剩反证时，来源目录中的空文件 `.audio-required` 只记录尚未解决的有声声明。补取失败、返回 403 或重启都不能解除冲突。重新取得有声片，或新元数据与下载清单都确认无声后，才能恢复完整使用。直接重试原请求即可。只有新片无音轨、下载清单明确无声、存在反证且本次尚未查过元数据时，才会在当前访问范围内补查一次并复用本次字节。
- 补声成功后，新的本地分析、Gemini 报告、分段和取帧优先复用有声片。私有目录的 `with-audio/` 只保存实际有声的补声件。补取的无声片与原件字节相同时只更新证明，字节不同时单独存放在 `silent/`。同类位置已被其他内容占用时，系统会用带数字后缀的目录保留新副本，分段计划记录实际位置。已保存的窗口仍可读取，不会自动重算。
- 执行未完成窗口或明确强刷时，先核对绑定位置、文件身份与音轨资格。计划记录实际使用的位置和访问范围。访问范围不符或仍缺轨时保留进度。原位置失效时可用原链接和原参数重建计划。原绑定仍合格时继续沿用，失效时只有来源、内容摘要与分析设置相同的合格副本才能恢复原键。内容改变会得到另一份计划。只提交所需且已授权的窗口，禁止自动重放付费请求。
- 每个窗口沿用原片的访问范围、身份和音轨判断。执行前检查所选 Profile 和模型，上传和生成前再检查可能已变化的条件。无声资格的判断与来源更新、新签发在同一把来源锁下排序，模型网络调用在锁外。若上传后才发现冲突，会尝试清理临时文件并停止生成。已开始的调用和已签发的有效票据不因后来的变化撤销。以原任务进度和实际回执为准。
- [桌面固定分段](../manager/README.md)与 MCP 都按本地最近确认的内容选择报告。只清理了视频时，保留的完整摘要能对应上同来源、同分 P、同访问范围和同参数的有效报告，就直接返回，重启也无需重下。普通命中不检查远端变化。证明失效或有更新反证时不得退回更早的片。历史键仍可直接读取。浏览器配置相同无法证明登录账号相同。
- 本地分析返回 `result_status=partial` 时使用本次 `markdown` 和 `warnings`。提纲最多 4096 字符，配置了更小正数时沿用该上限。每次刷新只解析当次下载的字幕。无新字幕时提纲会注明缺失，旧报告仍可用原键读取。对后台任务，用原 `task_id` 查询即可。终态回执按任务期限保留 7 天，可能包含字幕片段，请保持私有。没有本次报告键，已有成功报告不变。故障排除后可用原参数重试，勿自行改用其他引擎或重复付费请求。
- **入口可达**只说明无凭据检查通过。**media_ready** 说明已签发，尚未生成报告。**文件传输**要核对有效 GET、字节和接收情况。**理解完成**要以当前模型实际看到和听到的内容为准。服务器写出字节不能证明模型覆盖全片。
- 地址从签发起有效 300 秒，持有者可重复读取并保留整片。起止时间只指导观看。已开始的传输可以结束。中断后可用同一有效地址续读，过期或重启后按原输入重签。服务不重放请求。不要把地址贴给用户、写进报告或导出到日志。
- 模型在本轮继续观看，裸号默认简述全片。画面兼顾开头、关键动作和结尾，原声按返回音频块连续听取，完整游标续页，只补实际缺口。工具不可用、解码失败或听看中断时说明范围。客户端只有汇总时，覆盖率和画面间隔记为未知。

## 停止、撤销与回滚

默认访问令牌有效一小时，刷新令牌有效三十天，刷新成功时轮换。停转发只切断入口，停 Python 使内存票据失效，更改管理口令影响后续口令校验。三者都不会清除磁盘上未过期的授权。OAuth 文件损坏或不可读时启动会停止。先恢复读权限，或还原经批准、与该实例及资源匹配的可信状态，再启动服务。不要用空文件覆盖。

注册或换发令牌时收到 `503 temporarily_unavailable`，先排查私有状态目录的权限、占用和可用空间。保存失败的变更不会生效。保留原注册和有效授权，恢复写入后用原请求重试。授权码仍受原时限和进程生命周期限制。成功轮换后请使用新刷新令牌。

| 目标 | 处理与核验 |
| --- | --- |
| 暂停与恢复 | 停前台转发并核查入口已关闭。保留获准的节点身份、资源地址、注册和授权。仅重启转发器时，同一 Python 进程中的有效票据仍可使用。 |
| 整套重启 | 沿用原地址、资源路径、私有状态与缓存。验证旧票失效，用原输入重签，命中已核验媒体时无需重下。 |
| 临时身份销毁后重连 | 分别核对节点和 OAuth。注册仍在时可按原流程续期或重新授权。动态注册丢失且无可信匹配状态时，需由客户端重新注册并由本人授权。刷新工具和重用地址均不会重建注册。未知客户端仍会被拒绝。 |
| 永久撤销 | 先停转发和服务。当前服务端只能整实例重置，影响该实例所有动态注册与授权。取得相应范围的批准后，在停机状态下移除该实例私有缓存中的 `oauth_state.json`，防止旧副本再次恢复。单独撤销获准范围内的静态客户端配置、客户端连接及专用节点。重新启动后核验旧访问令牌、刷新令牌和票据均失效。未获整实例批准时保留状态并由本人决定。媒体、报告、历史与账本分别处理，已交付副本无法收回。 |

关闭专用入口时，设置 `VIDEO_MCP_CHATGPT_DELIVERY=off`，重启本项目并检查八项工具、历史与偏好。保留本项目私有数据。其他安装的配置和数据保持原样。

<a id="english"></a>
## English

This experimental listener lets the current client model retrieve a public BV video. A client with native video tools is required. Full Chat behavior and automatic renewal after deployment remain unverified.

1. Use a dedicated, private working directory and follow [MCP setup](../mcp/README.md#install-and-check). Use fresh credentials and a separate client registration. After the user chooses this mode, run the three commands above from `mcp` with the environment active. Pass the confirmed HTTPS origin once or use the existing setting. The local helper asks for a passcode only if one is absent. Add `--mode explicit` for report-first routing. Process variables override .env. Restart the service after edits.
2. Reuse a trusted HTTPS origin or, with separate approval, forward one dedicated Funnel to the OAuth-only loopback listener. Explain public reachability, certificate visibility, node retention and revocation before enabling it. Keep Host checks, preserve the external Host header and allow only the discovery, OAuth, MCP and media routes listed above. Disable proxy logging, body capture and caching. Never expose the anonymous listener or management pages.
3. Run `vidinspect-check --check-chat --json`. For a custom server path, pass the same path via `--mcp-path` and use it in the client and route allowlist. Only transient failures at the current stage are retried. The export keeps dependency availability and stage results, including partial progress at timeout. Ordinary environment reports may contain local paths. Expect a 401 Bearer challenge, matching resource and authorization metadata and a marked 404 for an unissued media HEAD. This sends no credentials. Connect to the configured resource (default `/mcp`) with OAuth. Refresh the existing connection once if the tool definitions changed. Verify a real call in a fresh conversation.
4. A bare BV uses the endpoint default. Specify `chatgpt` for direct delivery or `local`, `gemini` or `auto` for a single report request. Explicit native failures stop without switching. Use the report cache key, task ID or segment plan for existing work. Browser-authenticated copies and uploads never qualify for delivery. Compatible media requires H.264 MP4 and AAC when audible.
5. On `media_ready`, continue watching and listening. Never disclose the capability URL. It permits repeated full-file access for 300 seconds even with a viewing range. Use full cursors, fill only observed gaps and disclose any missing coverage. Check transport, receipt and model understanding separately.
6. Stop forwarding first. Stop Python to invalidate outstanding tickets. Keep an approved identity for resumption or revoke it separately. Switching to `off` and restarting restores the original tool set.

### Recovery and revocation

Use the project’s own `.env` and `VIDEO_MCP_OAUTH_PASSCODE`. Windows reads names case-insensitively. A competing save is preserved and reported as a conflict. With a dedicated listener the extra loopback endpoint lists eight tools, but has no upload or settings portal. Upload creation returns `UPLOAD_PORTAL_UNAVAILABLE` immediately.

Analysis can use additional decodable formats. Native delivery requires a matching proof in `verified/` for audio or confirmed silence. Flat public files are ineligible. If a video was removed and only its valid proof remains, a request that needs media fetches and verifies a fresh copy under the download lock. Earlier links stay invalid. Check unknown files and permission failures locally before retrying.

Local `audio_analysis` distinguishes `analyzed`, confirmed silence (`no_audio`) and `not_analyzed`. All downloaded URLs share the same track checks. Video without audio is eligible only when the download inventory confirms silence and there is no conflicting source information. Missing or uncertain audio limits the copy to frames. It cannot trigger a new Gemini generation or native link. Measured properties and the decision stay bound to the file in `source-tracks.json` for private media or `video_low.json` for public media. A canonical BV download must return the requested BV and part. The same atomic record holds the file digest when computed. Anonymous delivery and frame extraction skip the initial full-file hash. A digest alone proves neither source nor audio eligibility. Source probes, subtitle-only summaries and Manager previews can invalidate earlier silence. History-only queries leave it unchanged. Private and anonymous observations stay separate. When no proof can hold the conflict, an empty `.audio-required` file records it for the same source. Removing just the video, encountering a 403 or restarting leaves the conflict in effect. Recovery needs actual audio or fresh agreement on silence from both inventories. Retry the original operation directly. For a conflicting video-only download with a silent inventory, the service obtains missing metadata once in the same context and evaluates the same bytes. Removing the entire source cache also removes its evidence.

New requests prefer the repaired copy. In private storage only actual audio goes in `with-audio/`. Matching silent bytes reuse the original file. Different silent bytes get their own location. When a location is already occupied, numbered directories retain distinct copies. Saved windows can be read independently. A pending or refreshed window checks the bound copy before encoding. Rebuild the plan with the same URL and settings to recover a broken binding from identical qualified content. A change in content produces a different plan. Only submit authorized windows. An explicit refresh skips report reuse.

Private requests use separate locations for each configured browser selector. Clearing the setting restores the unconfigured location. The selector cannot identify accounts inside a browser. A saved key reads the historical result directly. A URL lookup uses the latest confirmed full digest for that source, part, access context and analysis settings. A match still works after the video is removed, without polling the site. A failed fetch cannot bring an earlier copy back into use.

The worker uses the chosen Profile and model. It checks live permission and media eligibility before each upload and generation. Source evidence, silent-media decisions and ticket issuance use the same source lock. Model calls run outside that lock. When eligibility changes after upload, the client attempts cleanup and stops before generation. Already started requests may finish. Existing tickets still follow the normal file and expiry checks. Review saved windows and actual receipts before continuing.

A refresh uses only subtitles obtained during that attempt. For `result_status=partial`, read the current `markdown` and `warnings` directly or query the original task ID. Task receipts retain up to 4096 characters of the outline for seven days. Protect any subtitle excerpts. A partial outcome has no report key and preserves previous successful reports.

Access tokens default to one hour. Refresh tokens last 30 days and rotate on use. Changing the owner passcode does not invalidate existing grants. If OAuth state cannot be read or parsed, restore access or a trusted matching state before restarting. Never replace it with an empty file. On a storage error during registration or token exchange, the server returns `503 temporarily_unavailable`. Restore write access and retry the original request while it is still valid. The previous refresh token remains valid until successful rotation or expiry.

| Goal | Actions and expected result |
| --- | --- |
| Pause | Stop forwarding and verify the public route is closed. Retain the approved identity, origin, resource path and OAuth state. Restarting only the forwarder preserves valid tickets in the same Python process. |
| Full restart | Preserve the private cache and grants. Old tickets fail. Reissue with the original input to reuse a verified copy. |
| Lost identity | Check node identity and OAuth registration separately. Renew or authorize an existing registration. If dynamic registration was lost and no approved matching state exists, the client must register again and the owner must authorize it. Refreshing tools or reusing the origin does not restore registration. Unknown clients are rejected. |
| Permanent revocation | Stop forwarding and Python first. Resetting server state affects **all grants and dynamic registrations on this instance**. Only with approval for that scope, remove the dedicated cache's `oauth_state.json` offline and prevent restoration from old backups. Separately retire authorized static client settings, client connections and the dedicated node. After restart verify rejection of old access tokens, refresh tokens and tickets. Decide separately on media, reports, history and accounting. Delivered copies cannot be recalled. |
