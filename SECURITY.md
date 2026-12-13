# Security policy · 安全策略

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
