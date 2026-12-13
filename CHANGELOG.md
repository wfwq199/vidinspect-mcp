# VidInspect MCP

## 1.0.0

- 并发首次打开用量账本时，若 SQLite 短暂忙碌，仅重试启用 WAL 的操作，不重复记账或调用 API。
- 补充中英文视频代理配置说明与 DNS 排障提示，网络连接和出站检查规则保持不变。
- 中英文快速入门包含本机客户端接入、无 Gemini 密钥取帧示例和 Windows 管理器操作。
- 提供八个 MCP 工具，支持 Gemini 音视频分析、本地字幕和音频特征分析、历史报告、时间线与关键帧。
- 提供 Windows 桌面管理器，支持分项目配置、预算提示、历史记录和启动失败提示。
- 支持 Python 3.11 及以上，提供严格环境检查、跨平台测试入口和 MIT 许可。

See the [server notes](mcp/CHANGELOG.md) and [Manager notes](manager/CHANGELOG.md) for component details.
