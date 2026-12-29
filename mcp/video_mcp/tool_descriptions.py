"""Descriptions published in the MCP tool list."""

INSPECT_VIDEO_DESCRIPTION = """分析视频的画面、对白、声音和剪辑。通常只传 source（视频链接或完整 BV 号）和 focus（想了解什么、要多详细），其余参数沿用默认值。
示例：{"source":"视频链接","focus":"按剧情顺序总结，重点解释结尾人物为什么离开。"}

后台任务默认手动查询
- 返回 queued 或 running 时保留原 task_id，简短回复“已提交后台分析，稍后可发‘查询进度’。”随即结束本轮，不等待、不主动查进度。若支持快捷回复，可建议“查询分析进度及完整报告”。
- 用户询问进度时，用原 task_id 调用 get_video_analysis_progress 一次。仍未完成就简报当前阶段并结束本轮。遇到任务冲突也沿用已有任务，不重复提交。
- 仅当用户明确要求“等到完成”或“自动查询”时，才用原 task_id 连续查询。保留工具活动提示，不额外等待、不反复发正文。成功或失败就停止续查。

怎么开始
- 已有 cache_key 就直接用 read_timeline_chunk 读报告。否则先用 probe_video(source=..., history_only=true) 查历史；短链接用默认模式。用户明确要求重新分析时可跳过查找。
- 按键读取保存时的报告。已知补声、换片或访问配置变化时，不能用旧报告说明当前内容。需要当前分析时按链接提交，仍受原授权范围约束。
- 有匹配报告先读正文，结合保存时间、分析范围和当前问题判断。分段完整不代表全片完整。够用就注明沿用历史报告，缺画面先抽帧核实。仅在没有合适报告、内容不足或用户要求重做时才发起分析，新的付费请求仍须单独授权。
- 本地文件先用 create_video_upload 让用户上传，再用 get_video_upload_status 返回的 source_ref 作为 source。
- 只看一段时加 start_time 和 end_time，例如 00:01:20 到 00:02:00。看清快速动作可提高 video_fps，可能增加耗时和费用。
- Gemini 的详细程度写进 focus。仅需字幕和音频能量时可用 engine="local"，detail 仅适用于本地引擎。

收到结果后先看状态
- result_status=partial 时直接用本次 markdown 和 warnings，说明缺失内容。没有本次报告键，不读旧报告代替，不自动重试。
- 普通摘要可直接使用文字报告。需要更多细节时用 read_timeline_chunk(cache_key=...)。
- 深入分析视频、动作、画面文字或剪辑时，主动用 zoom_in_frames 查看真实画面，对照报告，按需分段补查。区分直接观察和报告内容，静帧不能验证对白。
- 分析不完整要说明缺失范围。时间轴覆盖率不代表定位准确，未核实的时间戳不能当作精确时间。失败时说明 error 和可用的 diagnostic_id，中断后先核对报告和用量。
- Free 因限流、配额不足或服务繁忙（如 503）失败时，可建议稍后再试、本地分析，或征得同意后换用当前项目有额度的其他免费模型。不要自动重试或换模型。若用户未拒绝付费且 Paid 未禁用，主动提示可另试 Paid。未确认配置时说明“若已启用”。说明可能收费且不保证成功，单独获准后才能提交。

长视频需要逐段细看时
1. 在首次请求中加 adaptive_sampling=true，可用 segment_duration_sec 设置每段秒数。创建计划可能下载视频，不调用 Gemini。
2. 拿到 analysis_key 和分段列表后，按授权范围逐段调用 inspect_video(analysis_key=..., segment_index=1)。段号从 1 开始，沿用计划设置。创建计划不代表分析完成。
3. 用 get_video_analysis_progress(analysis_key=...) 查看哪些段已完成。已完成的段用返回的 cache_key 直接读报告，不重复提交。原片失效或缺轨时先保留进度。来源恢复后用原链接和参数重建计划，同内容可恢复原键。

授权与费用
- 用户未指定方案时省略 api_profile，沿用 Manager 默认设置，不要自行指定 Free。默认 Paid 时先说明费用影响，请用户选择 Paid、可用的 Free 或本地分析。收到授权提示就停下来询问。
- 仅当用户明确选择本次使用 Free 时，才传 api_profile="free" 和 free_override_authorized=true。拒绝付费不代表同意 Free。付费须先说明范围与费用影响，单独获准后才传 api_profile="paid" 和 paid_authorized=true，遵守 Manager 预算。
- 换模型须说明具体模型并另获同意，再传 gemini_video_model 和 model_override_authorized=true。指定 thinking_level 也要获得授权。
- force_refresh=true 会重新分析。刷新付费分段须再次获准并传 paid_authorized=true。计划指定了替换模型时，刷新还需传 model_override_authorized=true。
- 排队或分段期间停用 Profile、模型或发现无声证明失效时，尚未开始的提交会停止。先核对原任务、已完成范围和用量。来源恢复后可在原入口重试，无需先调用另一引擎。
- 遇错不自动重试、换模型或切换 Free/Paid。同一计划不混用 Free 和 Paid。有本次生成回执时报告 Token 用量和可用的费用估算，缓存命中不计为新生成。"""

READ_TIMELINE_DESCRIPTION = (
    "读取视频分析报告、警告和细节，不调用 Gemini。不知道 cache_key 时先用 probe_video 查找。首次只传 cache_key，按报告顺序读取。"
    "若 next_cursor 非空，下次把它原样传给 cursor，保持同一 cache_key 和时间范围。"
    "同一字段的分片按 path 归组，按 Unicode 字符偏移拼接至 length，数组下标从 0 开始。"
    "旧版仅返回 next_content_offset 时，把它传给 content_offset，依次拼接 content_text。"
    "可用 start_time 和 end_time 筛选已核实的章节或分段。整片分析中未核实的内容仍按报告顺序返回，"
    "可能超出所选范围，引用时间点前请核实。"
)


def inspect_description(mode: str, *, portal_available: bool = True) -> str:
    if mode == "off" and portal_available:
        return INSPECT_VIDEO_DESCRIPTION
    reports = "\n".join(line for line in INSPECT_VIDEO_DESCRIPTION.splitlines() if "create_video_upload" not in line)
    if mode == "off":
        return reports
    first = ("只发 BV 号或 B 站完整 BV 视频链接时，省略 engine，直接调用本工具，默认由你观看，无须先查报告。"
             if mode == "default" else
             "只发 BV 号或视频链接时，省略 engine，按下文的报告流程先查历史，沿用报告偏好。")
    return first + """明确要求你自己看或听原声时用 engine="chatgpt"，仅支持无需登录的公开 BV 及单个分 P。
本次指定 local、gemini 或报告自动选择 auto 时只覆盖这一次。只查历史、读报告、查进度或取帧时直接使用对应工具。
准确取一帧用 zoom_in_frames，起止时间相同、count=1、pad_sec=0。
收到 media_ready 后本轮继续观看。通常先将 media_url 指向的视频下载到工作环境，再用原生视频工具读取元数据、看画面和听原声。下载中断时可在链接有效期内分段续传。不要展示临时链接或要求用户手动下载、上传。
只发 BV 时简述全片。按内容选画面，兼顾开头、关键动作和结尾。
有原声时在要求的范围内连续听取。长视频分批读取音频，避免一次累积过多分页导致输出截断。每批先理解内容，记录实际收到的音频块覆盖的时段，再用返回的完整游标续页。调用成功不代表收齐音频，只补实际缺口。无法看听或未完成的部分请说明。
不要自行换引擎。原片交付只传 source、engine、focus 和起止时间。时间限制观看范围，链接仍可读取整片。

以下仅适用于本地或 Gemini 报告流程。
""" + reports
