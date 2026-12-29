# Security policy · 安全策略

## Experimental Chat delivery · 试验性原片交付

Use a single-user, OAuth-only loopback service behind one explicitly approved HTTPS origin. Keep the Host check enabled. Only expose the paths in the [deployment guide](docs/chat-delivery.md#english). Disable access logging and request capture at every proxy and diagnostic exporter. The path itself is a bearer credential. A recipient can repeatedly download and keep the entire file during the 300-second window, including when only a time interval was requested.

仅允许来源可确认的匿名公开 BV 进入 `public-bv/`。禁止把旧缓存、登录态媒体或上传文件迁入该目录。私有状态只允许本实例写入，禁止把 .env、OAuth 状态、日志、缓存或取件地址放进工单和诊断包。怀疑链接泄露时立即停止转发并停止该 Python 服务，按需撤销对应授权与节点。已交付副本无法追回。

不同浏览器配置分别定位私有媒体。同一配置中的账号变化无法由配置名识别，配置摘要也不能隔离有权读取同一实例历史的人。不同信任范围应继续分开实例和目录。

Browser settings separate media selections. A setting cannot identify the signed-in account. Its digest does not isolate report history between users of a shared instance. Keep separate instances and storage for separate trust boundaries.

Registration and token rotation take effect only after the OAuth state file is replaced. On a storage failure the server returns HTTP 503. Preserve the existing state and restore access to the private directory. Task receipts can include a redacted subtitle excerpt for seven days. Keep them private.

Stopping Python revokes media tickets. Unexpired OAuth grants survive a restart or owner passcode change. Follow [instance-wide revocation](docs/chat-delivery.md#recovery-and-revocation) only within the authorized scope.

注册或换发令牌遇到写入失败时，服务返回 HTTP 503。修复私有目录的读写权限并保留原状态。任务回执可能含脱敏后的字幕片段，按原任务期限保存 7 天，请勿对外分享。

停止服务后，未过期的 OAuth 授权仍保存在私有状态中。整实例撤销会影响所有连接，操作前请核对[授权范围和恢复方式](docs/chat-delivery.md#停止撤销与回滚)。

## Scope · 支持范围

Security reports are welcome for the latest 1.0.x release of the MCP server, Windows Manager and their packaging scripts. Include the affected version, transport and operating system.

本项目受理最新 1.0.x 版本服务端、Windows 管理器和打包脚本的安全报告。请注明版本、连接方式和操作系统。

## Private reporting · 私密报告

1. On the repository’s Security page, use **Report a vulnerability** if available. If the button is absent, request a private channel from the maintainer without describing the vulnerability in public. Do not open a public issue or pull request containing details.
2. Share the affected component, impact and minimal steps using synthetic data. Remove tokens, cookies, account names, private URLs, media, raw reports and databases. If a secret was disclosed, revoke or rotate it first.
3. Allow time for a private review and coordinate disclosure with the maintainer.

在仓库的 Security 页面使用 **Report a vulnerability**。如未开放此功能，请先向维护者索取私密渠道，公开留言只说明需要私下联系。请勿公开漏洞细节。私下提供影响、受影响的组件和脱敏复现步骤即可。凭据若已泄露，请先撤销或轮换，再协调披露时间。

## Deployment boundaries · 部署边界

- Anyone authorized to use the same report cache may find prior reports by video URL. Separate deployments and cache directories for different trust groups.
- Never forward the optional unauthenticated loopback port. Protect the public endpoint with HTTPS and authentication. Protect local settings and backups with file permissions.
- Review [Manager data handling](manager/SECURITY.md) and [HTTP configuration](mcp/README.md#connection-and-privacy) before deployment.

共用缓存的授权用户可以按视频链接发现历史报告。请按信任范围隔离实例与缓存。请勿把免认证回环端口转发到公网，也不要将工作目录中的凭据、日志和备份上传到仓库。
