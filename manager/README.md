# VidInspect MCP Manager 1.0.1

Windows 桌面管理器可以独立分析视频，也可以管理 MCP 和 Cloudflare Tunnel 的计划任务。Setup 包提供管理器、脚本和说明，Source 包还包含管理器测试。两个包都需要另行准备配套的 MCP 项目和 Python 环境。

## 安装与启动

1. 将管理器与配套的 `mcp` 项目放在同一父目录下，按 MCP 的 README 安装依赖。在 Windows 上使用带 Tkinter 的 Python 3.11 或更高版本（推荐 3.12）、pywin32、FFmpeg 和 ffprobe。网络视频还需要 yt-dlp。
2. 首次使用时将 `manager.example.json` 复制为 `manager.json`。检查 `project` 和 `data_dir`。默认项目为 `../mcp`，默认解释器为项目下的 `.venv/Scripts/python.exe`。其他目录可通过 `python` 字段指定解释器。已有配置请先备份。
3. 双击 `start-manager.cmd` 或用项目解释器执行 `manager.py`。桌面分析无须先注册开机任务。系统概览用于查看服务、依赖和端口。日志可在本机查看或导出。
4. 使用远端服务前，替换示例 HTTPS 域名和隧道名称，在 MCP 项目中私下配置 OAuth 口令。隧道配置文件与令牌文件仅选其一。管理器默认让 MCP 监听回环地址的 8765 端口，路径为 `/mcp`，禁止通过 HTTP 直接访问本地路径。可选的 `local_http_port` 是额外的免认证回环端口，默认关闭，不要将其转发到公网。

### 双击后无法启动

- 若控制台提示缺少解释器，检查同级 mcp 目录中的 .venv 和 Tkinter。自定义安装请检查 manager.json 的 project 和 python 字段以及系统 Python 启动器。
- 若提示配置无效，请对照 manager.example.json 检查 JSON 引号、反斜杠、端口和路径。保留原配置备份，不要把配置内容粘贴到公开 Issue。
- 可在管理器目录运行以下命令，仅检查窗口能否启动。窗口会自动关闭，不启动计划任务。

~~~powershell
..\mcp\.venv\Scripts\python.exe -B manager.py --smoke-test
~~~

## 第一次使用

1. 在左侧打开“模型与 API”。选择 free，粘贴自己的 Gemini API 密钥，点击“验证并保存新密钥”。验证会访问模型列表。日后点击“测试已存密钥”可检查已保存的密钥。
2. 回到“视频分析”，选文件或粘贴视频链接。点击“计算采样”查看时长与预估帧数，或直接点击“开始分析”。远程视频可能需要联网。“开始分析”会向 Gemini 发送素材，请确认有权分享。
3. 点击“展开采样设置”可调整本次画质和时间范围。切换到“用量与历史”可按周期查找记录。用 Ctrl+Tab 可切换页面。
4. 需要长期调整时，打开“全局分析设置”。通用值同时用于 Free 和 Paid。只希望 Paid 用 2 FPS 时，保留通用 1 FPS，在 Paid 列填写 2，核对下方预览后保存。将 Paid 的帧数清空即可恢复继承。模型按项目单独设置。

## 视频与关键帧

- 在“视频分析”中选择本机视频、URL 或有效上传引用。可指定起止时间与关注点。“计算采样”读取元数据并估算采样数。“自动选画质”根据界面中的推荐类型、时长和源帧率给出可调整的参数。
- “全局分析设置”支持 FPS、分辨率、固定分段、切片时长和思考强度。内置值为 1 FPS、中等分辨率、整片分析。开启固定分段后，默认窗口长 120 秒。单次选择优先于 Profile 和全局设置，修改默认值对后续任务生效。
- 桌面分析在后台处理，结果区显示生效的 Profile 和模型、采样估算、回执及覆盖情况。未验证章节和纯文本可继续阅读。可导出 Markdown 报告。关键帧可预览、比较、导出或再次分析。静帧使用 Paid 也需要确认。
- MCP 客户端命中缓存或快速完成时直接读取结果。只有进行中的任务才需要按任务 ID 查询。完成的固定计划直接提供窗口信息。详细报告可按游标续读，旧偏移方式仍可用。

### 在线视频链接打不开

若浏览器能打开视频，管理器却无法读取，请在管理器所用项目的 `.env` 中核对 `VIDEO_MCP_UPSTREAM_PROXY` 和 `NO_PROXY`。Windows 系统代理不会自动填入此项。使用代理时仍需本机 DNS 返回公网地址。出现地址受限提示，可检查是否启用了 Fake-IP，或使用有权访问的本地文件。修改后重新打开管理器。若还运行着独立 MCP 服务，配置变更需重启该服务才会生效。不要分享 `.env` 或代理凭据。

## 模型与费用

“模型与 API”用于分别配置 Free 和 Paid，查询模型信息和查看预算。两个 Profile 的初始模型均为 `gemini-4-hydrogen`。桌面单次选模选择“使用项目默认模型”时沿用相应默认模型。手动选择后直接使用该模型，不再重复询问。Paid 初始关闭。即使默认项目是 Paid，仍需在“本次 API”中明确选择 paid 并确认费用。GPT 或 Codex 指定换模仍须单独授权。

“查询模型信息”只读取所选项目下的模型资料，不发起生成请求。查到模型、本地已启用、密钥已配置都不能证明有生成权限或免费额度。请在 [AI Studio](https://aistudio.google.com/rate-limit) 核对该项目的额度。修改项目开关后点击“保存策略”，确认状态变为“策略已保存”。默认项目停用时请自行选择可用项目。

保存密钥、设置默认模型或修改模型列表前，请先保存策略。后台更新会保留你新输入的值。要撤销未保存的修改，请点击“刷新”并确认放弃。

Windows 建议使用本机私有的 NTFS 目录保存缓存。提示文件被占用时，关闭占用程序后再手动尝试。提示访问受限时，请检查运行账户及对应视频文件的读取权限，保留原件。不要修改整个缓存目录的访问权限。

Paid 日、月正阈值按已记录的费用估算累计。单次请求可能跨过阈值，零表示关闭对应阈值。存在尚未结算的 Paid 请求或预算无法核实时，新的 Paid 请求会被拦截。启用 Paid 时请保留日、月预算字段。缺失字段也可能影响共享配置的读取。Token 和费用估算以可用回执为准，最终账单请在服务商处核对。

换钥会先调用 Models API 验证密钥。写入时使用文件锁、原子替换及读回检查。已有 `.env` 的上一个版本保存到项目的 `.manager-backups/dotenv-previous.bak`，沿用原文件访问权限。旧版带时间戳的备份仍保留。请阅读 [安全说明](SECURITY.md)。

### Paid 暂停后怎么排查

先查看“模型与 API”的用量、原任务回执和“日志”中的诊断编号，按时间和项目核对服务商账单。请先查原任务，避免重复计费。

| 提示 | 原因与处理 |
| --- | --- |
| 费用未知（unresolved cost） | 例如请求超时或收到 HTTP 503 后，账本可能缺少费用估算，不能据此认定免费。启用的日预算或月预算只检查各自当前周期。将某一项设为 0 会同时关闭该项限额和未知费用检查，另一项仍独立生效。核实费用后再决定是否调整。 |
| 待结算（pending） | 可能仍在处理，或请求结束后未能写回账本。即使日、月预算均为 0，仍会暂停 Paid。先等待原任务结束，若持续存在，请保留回执和账本并联系维护者排查。 |
| 达到预算（reached） | 已记录的费用估算达到限额。可等待相应周期结束，或在确认可接受的支出后调整预算。 |

Manager 暂无手动结算入口。请勿直接删除或修改缓存目录中的 `gemini_usage.sqlite3`。反馈问题时只提供脱敏的时间、错误码和诊断编号，避免上传密钥、账本或原始报告。

## 计划任务

- 使用 Manager 管理 Cloudflare Tunnel 时，不要再运行网页上的 `cloudflared service install`。在本机妥善保存令牌文件，填写 `tunnel_token_file`，不要把令牌发到聊天。Continue 灰色时先检查连接。已有隧道可从 Routes → Add route → Published application 填写子域名，服务指向本机 MCP 端口。
- 切换到计划任务前，仅停止本次安装启动的临时进程。确认端口归属，不要停止已有的其他服务。
- 多实例请分别检查 `port`（默认 8765）、`tunnel_metrics_port`（默认 49312）及可选的 `local_http_port`。独立设置 `public_base_url`、数据目录和缓存。令牌模式使用各自的 `tunnel_token_file`，配置文件模式检查 `tunnel_config` 和 `tunnel_name`。两套 VidInspect 默认任务名相同，仅修改端口无法让两套同名计划任务共存。

仅在需要开机运行时安装。两项任务分别为 `VidInspect MCP Manager - MCP` 和 `VidInspect MCP Manager - Cloudflare`。管理器只操作名称、标记、解释器和启动参数均匹配的任务，不接管其他名称的旧任务。若旧实例仍在运行，请将新版放在独立目录中，并分开配置端口、数据目录、缓存和隧道。

在管理器目录中执行以下预览命令。确认配置后，向相应命令添加 `-Apply` 才执行安装或卸载。非交互任务注册可能需要 Windows 账户凭据及相应权限。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install-tasks.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\uninstall-tasks.ps1
```

## 生成发布包、升级及回滚

在管理器目录运行 `python scripts/release.py package`，核对 `dist` 内的两个 ZIP 和 `SHA256SUMS.txt`。以下命令中的路径和校验值需要换成对应归档的实际值。升级和回滚默认预览差异，确认后添加 `--apply`。

```powershell
python scripts/release.py backup
python scripts/release.py upgrade --archive C:\path\to\Setup.zip --sha256 <SHA256>
python scripts/release.py rollback --archive C:\path\to\saved-backup.zip --sha256 <SHA256>
```

程序替换前会在 `data/release-backups` 中保存 ZIP 和 SHA-256。替换失败时恢复原程序文件。该流程不管理 `manager.json`、项目密钥、报告、账本、Windows 任务和私人部署文档。回滚旧快照时，仅恢复受管程序文件，保留本机现有的内部文档。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。分发本软件或其重要部分时，请保留版权声明和许可声明。
