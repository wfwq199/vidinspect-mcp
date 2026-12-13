"""Video analysis, keyframe and history pages for the desktop console."""

from __future__ import annotations

import shutil
import sqlite3
import json
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk

from .backend import call_backend
from .history import aggregate, export_csv, load_job, rows_in_period
from .workspace import InheritedChoice, BLUE, MUTED, FACE
from .video_settings import MODES, VIDEO_TYPES, Segment


def timecode(value: float | None) -> str:
    if value is None:
        return "未知"
    minutes, seconds = divmod(abs(value), 60)
    return f"{'-' if value < 0 else ''}{int(minutes):02d}:{seconds:06.3f}"


def visual_report(report: dict) -> str:
    requests = report.get("requests", [])
    generated = report.get("generate_requests", len(requests))
    rates = sorted({str(item["fps"]) for item in requests if item.get("fps") is not None})
    resolutions = sorted({item["resolution"] for item in requests if item.get("resolution")})
    report_tokens = [item["tokens"]["totalTokenCount"] for item in requests
                     if item.get("tokens") and item["tokens"].get("totalTokenCount") is not None]
    start, end = report.get("scope") or (None, None)
    heading = [
        f"范围 {timecode(start)}–{timecode(end)}  ·  原片 {report.get('duration') or '未知'} 秒  ·  原片 FPS {report.get('source_fps') or '未知'}",
        f"理论采样 {report.get('estimated_frames') if report.get('estimated_frames') is not None else '未知'} 帧  ·  计划窗口 {report.get('planned_windows', len(report.get('plan', [])))} 个",
    ]
    if "job_id" not in report:
        return "\n".join(heading)
    if effective := report.get("effective_analysis"):
        defaults = report["global_analysis_defaults"]
        requested = report["requested_analysis"]
        used_model = effective["gemini_video_model"] or "Local"
        if profile := effective.get("api_profile"):
            used_model = f"{profile.capitalize()} / {used_model}"
        sampler = f"{effective['video_fps']:g} FPS" if effective["video_fps"] is not None else "Local"
        method = effective.get("analysis_method")
        strategy = {"native": "原生分析", "fixed_segments": "固定物理分段", "local": "本地分析"}.get(method)
        if method == "fixed_segments":
            strategy += f" · 每段 {effective['segment_duration_sec']} 秒"
        heading.extend([
            "全局默认 · " + json.dumps(defaults, ensure_ascii=False),
            "本次指定 · " + (json.dumps(requested, ensure_ascii=False) if requested else "使用全局默认"),
            f"最终生效 · {used_model} · {sampler}"
            f" · {effective['media_resolution'] or '按 Profile'} · Thinking {effective['thinking_level'] or '按 Profile'}"
            + (f" · {strategy}" if strategy else ""),
        ])
        if method == "native":
            heading.append("原生分析的模型时间戳可能偏移。需要准确定位时，请用固定分段或指定时间窗复核。")
    heading += [
        f"本地分析抽帧 {report.get('local_analysis_frames', '未知')}  ·  Gemini 内部处理帧数未知",
        f"模型请求 {generated} 次  ·  报告章节 {report.get('chapter_count', '未知')} 个  ·  缓存命中 {report.get('cache_hits', '未知')} 段  ·  {report.get('elapsed', '未知')} 秒",
        f"实际请求 FPS {', '.join(map(str, rates)) or '本次无采样回执'}  ·  分辨率 {', '.join(resolutions) or '本次无回执'}",
        f"实际 Token {sum(report_tokens) if report_tokens else '不可获取'}（{len(report_tokens)}/{generated} 个请求返回）",
        "",
    ]
    if any(item.get("ledger_status") == "pending" for item in requests):
        heading.append("模型已返回结果，用量待补记。请核对账本，避免重复生成。")
    if profiles := report.get("api_profiles"):
        cost = report.get("estimated_cost_usd")
        heading.append(f"Profile {' / '.join(profiles)} · 本次估算 {'未知' if cost is None else f'${cost:.6f}'}")
    if report.get("adaptive"):
        for chunk in report.get("plan", []):
            line = f"{timecode(chunk['start'])}–{timecode(chunk['end'])} · {chunk['fps']:g} FPS"
            if chunk.get("profile"):
                line += f" · {chunk['profile']} · {chunk['model']}"
                if chunk.get("media_resolution"):
                    line += f" · {chunk['media_resolution']}"
                if chunk.get("thinking_level"):
                    line += f" · Thinking {chunk['thinking_level']}"
                if chunk.get("detail"):
                    line += f" · {chunk['detail']}"
                tokens = (chunk.get("tokens") or {}).get("totalTokenCount")
                if tokens is not None:
                    line += f" · {tokens} Token"
            if chunk.get("error"):
                line += f" · {chunk['error']['error_code']}"
            elif chunk.get("skipped"):
                line += " · 已停止该 Profile，本段未提交"
            heading.append(line)
        heading.append("")
    for part in report.get("segments", []):
        left, right = map(timecode, part["time"])
        heading.extend([f"{left}–{right}  ·  {part['fps']} FPS", part.get("summary") or "", part.get("audio") or "", ""])
    if state := report.get("analysis_status"):
        if "content_completed" in state:
            heading.append("内容分析完成" if state["content_completed"] else "内容分析部分完成")
        heading.append(" · ".join(["有内容" if state["content_available"] else "无有效内容",
                                   "时间已验证" if state["timeline_verified"] else "时间未验证",
                                   f"失败窗口 {state['failed_windows']}"]))
    if "analysis_coverage" in report and not report["analysis_coverage"]["complete"]:
        heading.append("时间轴覆盖不完整" if state else "分析部分完成")
        for a, b in report["analysis_coverage"]["unanalyzed_ranges"]:
            heading.append(f"未分析或未报告 · {timecode(a)}–{timecode(b)}")
    check = report.get("timeline_validation")
    if check and check["status"] != "valid":
        label = "仅已验证章节可检索" if check["status"] == "partial" else "时间轴无法用于检索"
        heading.append(f"{label} · {', '.join(check['issue_counts'])} · {check['diagnostic_id']}")
    if not check and report.get("timeline", []) and report.get("effective_analysis", {}).get("gemini_video_model"):
        heading.append("历史模型报告缺少时间轴校验记录，以下为原始记录。")
    if report.get("timeline", []):
        heading.extend(["时间轴", ""])
    for item in report.get("timeline", []):
        heading.extend([
            f"{timecode(item['start_sec'])}–{timecode(item['end_sec'])}", item["visual"],
            *[f"{label} · {item[key]}" for label, key in
              (("对白", "dialogue"), ("音频", "bgm_and_audio"), ("音画同步", "sync_notes"), ("推断", "inference_notes"))
              if item.get(key)], "",
        ])
    for original in report.get("original_texts", []):
        bounds = original["window"]
        label = "–".join(map(timecode, bounds)) if bounds else "原片"
        heading.extend(["", f"模型正文 · {label}（原文时间未验证）", original["text"]])
    for window in report.get("unverified_chapters", []):
        bounds = window.get("window")
        label = "–".join(map(timecode, bounds)) + " · 片内时间" if bounds else "原片时间"
        heading.append(f"未验证章节（按报告顺序） · {label}")
        for index, item in enumerate(window["chapters"], 1):
            timing = item["time_validation"]
            a, b = timing["original"]
            heading.extend(["", f"第 {index} 章 · 原始时间 {a}–{b}（未验证） · {timing.get('reason', '')}"])
            for field, title in (("visual", "画面"), ("dialogue", "对白"), ("bgm_and_audio", "音频"),
                                 ("sync_notes", "音画同步"), ("inference_notes", "推断")):
                if item.get(field):
                    heading.append(f"{title} · {item[field]}")
            if item.get("tags"):
                heading.append("标签 · " + "、".join(item["tags"]))
    return "\n".join(heading).strip()


class VideoPanel:
    def __init__(self, app):
        self.app = app
        self.source = tk.StringVar()
        self.run_model = tk.StringVar()
        self.run_profile = tk.StringVar()
        self.default_profile = None
        self.credentials = {}
        self.mode = tk.StringVar()
        self.content_type = tk.StringVar(value="普通视频")
        self.fps = tk.StringVar(value=1)
        self.resolution = tk.StringVar(value="medium")
        self.start = tk.StringVar()
        self.end = tk.StringVar()
        self.focus = tk.StringVar()
        self.adaptive = tk.BooleanVar()
        self.points = tk.StringVar()
        self.period = tk.StringVar(value="今天")
        self.probed = None
        self.result = None
        self.result_source = None
        self.frame_result = None
        self.preview_refs = []
        self.last_attempt = None
        self.defaults = None
        self.analysis_defaults = None
        self.build_analysis()
        self.build_frames()
        self.build_usage()
        self.build_global_settings()

    @property
    def config(self):
        return self.app.config

    def field(self, parent, label, var, *, values=None, width=12):
        field = ttk.Frame(parent)
        field.pack(side="left", padx=(0, 8), pady=4)
        ttk.Label(field, text=label).pack(anchor="w")
        if values is None:
            control = ttk.Entry(field, textvariable=var, width=width)
        elif values[0] == "":
            hint = "跟随默认" if var is self.run_profile else "使用项目默认模型"
            control = InheritedChoice(field, var, values[1:], width, hint)
        else:
            control = ttk.Combobox(field, textvariable=var, values=values, state="readonly", width=width)
        control.pack()
        return control

    def build_analysis(self):
        page = self.analysis_page = self.app.tab("视频分析")
        row = ttk.Frame(page)
        row.pack(fill="x", pady=(0, 10))
        ttk.Label(row, text="视频来源", style="Strong.TLabel", width=13).pack(side="left")
        self.source_entry = ttk.Entry(row, textvariable=self.source)
        self.source_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="选择文件", style="Soft.TButton", command=self.pick_video).pack(side="left", padx=(10, 0))
        line = ttk.Frame(page)
        line.pack(fill="x", pady=(0, 12))
        ttk.Label(line, text="关注点（选填）", style="Strong.TLabel", width=13).pack(side="left")
        ttk.Entry(line, textvariable=self.focus).pack(side="left", fill="x", expand=True)
        ttk.Button(line, text="清空此项", command=lambda: self.focus.set("")).pack(side="left", padx=(10, 0))
        model = ttk.Frame(page)
        model.pack(fill="x", pady=(0, 9))
        self.field(model, "本次 API", self.run_profile, values=("", "free", "paid"), width=11).bind(
            "<<ComboboxSelected>>", self.apply_profile_defaults)
        self.run_model_control = self.field(model, "本次模型", self.run_model, values=("",), width=25)
        self.route = tk.StringVar(value="正在读取默认项目…")
        ttk.Label(model, textvariable=self.route, style="Muted.TLabel", width=30, anchor="w").pack(
            side="left", padx=5, pady=(18, 0))
        ttk.Button(model, text="配置 API", command=lambda: self.app.workspace.show("模型与 API")).pack(
            side="right", pady=(18, 0))

        self.advanced = ttk.LabelFrame(page, text="画质和时间范围")
        primary = ttk.Frame(self.advanced)
        primary.pack(fill="x")
        self.field(primary, "画质预设", self.mode, values=tuple(MODES), width=10).bind("<<ComboboxSelected>>", self.apply_mode)
        self.field(primary, "视频类型", self.content_type, values=tuple(VIDEO_TYPES), width=10).bind(
            "<<ComboboxSelected>>", self.apply_category)
        self.field(primary, "采样 FPS", self.fps, width=7)
        self.field(primary, "分辨率", self.resolution, values=("low", "medium", "high"), width=9)
        ttk.Checkbutton(primary, text="固定分段", variable=self.adaptive).pack(side="left", padx=8, pady=(16, 0))
        secondary = ttk.Frame(self.advanced)
        secondary.pack(fill="x")
        self.field(secondary, "开始时间", self.start, width=10)
        self.field(secondary, "结束时间", self.end, width=10)
        for label in ("全片", "开头", "中间", "结尾"):
            ttk.Button(secondary, text=label, command=lambda choice=label: self.set_window(choice)).pack(
                side="left", padx=(0, 6), pady=(17, 0))
        ttk.Label(secondary, text="秒或 HH:MM:SS", style="Small.TLabel").pack(side="left", padx=4, pady=(17, 0))

        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(0, 12))
        self.expand = ttk.Button(bar, text="展开采样设置", command=self.toggle_options)
        self.expand.pack(side="left")
        self.sample_hint = tk.StringVar()
        ttk.Label(bar, textvariable=self.sample_hint, style="Muted.TLabel").pack(side="left", padx=12)
        for var in (self.fps, self.resolution, self.adaptive, self.start, self.end):
            var.trace_add("write", self.update_summary)
        self.run_profile.trace_add("write", self.update_summary)
        self.update_summary()
        self.tools = ttk.Frame(page)
        self.tools.pack(fill="x", pady=(0, 16))
        for title, action in (("开始分析", lambda: self.analyze("analyze")),
                              ("计算采样", lambda: self.analyze("probe-video")),
                              ("自动选画质", lambda: self.analyze("probe-video", recommend=True)),
                              ("重试上次", self.retry)):
            ttk.Button(self.tools, text=title, command=action,
                       style="Primary.TButton" if title == "开始分析" else "TButton").pack(side="left", padx=(0, 8))
        result = ttk.Frame(page)
        result.pack(fill="x", pady=(0, 8))
        ttk.Label(result, text="分析报告", style="Strong.TLabel").pack(side="left")
        ttk.Button(result, text="导出报告", command=self.export_report).pack(side="right")
        self.report_view = self.app.text_area(page, height=6)
        self.app.set_text(self.report_view, "")
        self.report_view.empty = empty = tk.Frame(self.report_view, bg="#f7f9fd")
        empty.place(relx=0.5, rely=0.5, anchor="center")
        tk.Label(empty, text="\ue8a5", font=("Segoe MDL2 Assets", 22), bg="#f7f9fd", fg=BLUE).pack()
        tk.Label(empty, text="报告将在这里显示", font=(FACE, 11, "bold"),
                 bg="#f7f9fd", fg="#283957").pack(pady=(7, 3))
        tk.Label(empty, text="选择「计算采样」可先查看时长和预计采样数，不调用 Gemini。",
                 bg="#f7f9fd", fg=MUTED).pack()

    def toggle_options(self):
        if self.advanced.winfo_manager():
            self.advanced.pack_forget()
            self.expand.configure(text="展开采样设置")
        else:
            self.advanced.pack(before=self.tools, fill="x", pady=(0, 12))
            self.expand.configure(text="收起采样设置")
        self.app.root.after_idle(self.app.workspace.resize)

    def update_summary(self, *_):
        scope = "全片" if not (self.start.get() or self.end.get()) else (
            f"{self.start.get()[:12] or '0'} – {self.end.get()[:12] or '结尾'}")
        mode = "固定分段" if self.adaptive.get() else "整段分析"
        self.sample_hint.set(f"{self.fps.get()[:10]} FPS   ·   {self.resolution.get()}   ·   {mode}   ·   {scope}")
        profile = self.run_profile.get() or self.default_profile
        if profile:
            title = "已选" if self.run_profile.get() else "默认"
            note = "需选择 paid 并确认" if not self.run_profile.get() else "提交时需确认"
            if self.credentials.get(profile) is False:
                note = "请先配置密钥"
            elif profile != "paid":
                note = ""
            self.route.set(f"{title} {profile.title()}" + (f"  ·  {note}" if note else ""))
        else:
            self.route.set("请先检查 API 配置")

    def set_default_profile(self, name):
        self.default_profile = name
        if not self.run_profile.get():
            self.apply_profile_defaults(event=True)
        self.update_summary()

    def pick_video(self):
        path = filedialog.askopenfilename(parent=self.app.root, filetypes=[
            ("视频文件", "*.mp4 *.webm *.mkv *.mov *.avi *.m4v"), ("所有文件", "*.*"),
        ])
        if path:
            self.source.set(path)

    def apply_mode(self, _=None):
        fps, resolution = MODES[self.mode.get()]
        self.fps.set(fps)
        self.resolution.set(resolution)

    def apply_category(self, _=None):
        fps = VIDEO_TYPES[self.content_type.get()]
        if fps:
            self.fps.set(fps)

    def get_payload(self):
        fields = {"fps": self.fps.get(), "resolution": self.resolution.get(), "adaptive": self.adaptive.get()}
        baseline = self.defaults or {"fps": 1, "resolution": "medium", "adaptive": False}
        try:
            fields["fps"] = float(fields["fps"])
        except ValueError:
            fields["fps"] = self.fps.get()
        overrides = {key: value for key, value in fields.items() if value != baseline[key]}
        if self.run_model.get():
            overrides["gemini_video_model"] = self.run_model.get()
        if self.run_profile.get():
            overrides["api_profile"] = self.run_profile.get()
        preset = self.mode.get() if MODES.get(self.mode.get()) == (fields["fps"], fields["resolution"]) else ""
        return {"source": self.source.get().strip(), "start": self.start.get(), "end": self.end.get(),
                "focus": self.focus.get(), "mode": preset, "category": self.content_type.get(), **overrides}

    def apply_profile_defaults(self, event=None):
        if self.analysis_defaults is None:
            return
        values = self.analysis_defaults
        profile = self.run_profile.get() or self.default_profile
        defaults = {**values, **values["profile_analysis"].get(profile, {})}
        overrides = self.get_payload() if event is not None else {}
        self.defaults = {
            "fps": defaults["video_fps"], "resolution": defaults["media_resolution"],
            "adaptive": defaults["adaptive_sampling"],
        }
        for key, variable in (("fps", self.fps), ("resolution", self.resolution), ("adaptive", self.adaptive)):
            variable.set(overrides.get(key, self.defaults[key]))

    def build_global_settings(self):
        page = self.app.tab("全局分析设置")
        form = ttk.Frame(page)
        form.pack(fill="x")
        for col, title in enumerate(("分析参数", "通用值", "Free  ·  免费", "Paid  ·  付费")):
            if col:
                form.columnconfigure(col, weight=1, uniform="values")
            ttk.Label(form, text=title, style="Blue.TLabel" if col == 1 else "Strong.TLabel").grid(
                row=0, column=col, sticky="w", padx=(0, 12), pady=(0, 9))
        self.global_fields = {"detail": tk.StringVar(), "adaptive_sampling": tk.BooleanVar()}
        self.profile_fields = {"free": {}, "paid": {}}
        rows = (
            ("gemini_video_model", "Gemini 模型", None),
            ("video_fps", "每秒采样帧数", None),
            ("media_resolution", "分辨率", ("low", "medium", "high")),
            ("thinking_level", "思考强度", ("auto", "minimal", "low", "medium", "high", "xhigh")),
            ("adaptive_sampling", "固定分段", ("启用", "关闭")),
            ("segment_duration_sec", "每段时长（秒）", None),
        )
        for row, (key, label, options) in enumerate(rows, 1):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", padx=(0, 22), pady=5)
            for col, fields in enumerate((self.global_fields, *self.profile_fields.values()), 1):
                if col == 1 and key == "gemini_video_model":
                    control = ttk.Label(form, text="按项目单独设置", style="Muted.TLabel")
                elif col == 1 and key == "adaptive_sampling":
                    control = ttk.Checkbutton(form, text="启用", variable=fields[key])
                else:
                    fields[key] = var = tk.StringVar()
                    if options and col > 1:
                        control = InheritedChoice(form, var, options, width=12)
                    elif options:
                        control = ttk.Combobox(form, textvariable=var, values=options,
                                               width=12, state="readonly")
                    else:
                        control = ttk.Entry(form, textvariable=var, width=12)
                control.grid(row=row, column=col, sticky="ew", padx=(0, 12 if col != 3 else 0), pady=5)
        ttk.Label(form, text="本地引擎详细程度").grid(row=7, column=0, sticky="w", padx=(0, 22))
        ttk.Combobox(form, textvariable=self.global_fields["detail"], state="readonly", width=12,
                     values=("low", "balanced", "high")).grid(row=7, column=1, sticky="ew", padx=(0, 12), pady=5)
        ttk.Label(form, text="仅适用于本地引擎", style="Small.TLabel").grid(row=7, column=2, columnspan=2, sticky="w")
        ttk.Label(page, text="auto 由模型决定思考强度。关闭固定分段后，每段时长不生效。",
                  style="Small.TLabel").pack(anchor="w", pady=(6, 12))
        box = ttk.LabelFrame(page, text="保存后预览")
        box.pack(fill="x")
        self.preview_defaults = {}
        for i, (profile, fields) in enumerate(self.profile_fields.items()):
            ttk.Label(box, text=profile.title(), style="Blue.TLabel", width=8).grid(row=i, column=0, sticky="w", pady=3)
            self.preview_defaults[profile] = tk.StringVar(value="等待读取配置")
            ttk.Label(box, textvariable=self.preview_defaults[profile], width=68).grid(row=i, column=1, sticky="w")
            for var in fields.values():
                var.trace_add("write", self.preview_preferences)
        for var in self.global_fields.values():
            var.trace_add("write", self.preview_preferences)
        toolbar = ttk.Frame(page)
        toolbar.pack(fill="x", pady=(16, 0))
        for title, command in (
            ("保存默认配置", lambda: self.load_global_settings("save-analysis-settings")),
            ("重新加载", self.load_global_settings),
            ("恢复默认设置", lambda: self.load_global_settings("reset-analysis-settings")),
        ):
            ttk.Button(toolbar, text=title, command=command, style="Primary.TButton" if title.startswith("保存")
                       else "TButton").pack(side="left", padx=(0, 9))
        ttk.Label(toolbar, text="保存后对 Manager 和 MCP 的新任务生效", style="Small.TLabel").pack(side="right")

    def preview_preferences(self, *_):
        for profile, fields in self.profile_fields.items():
            def value(key):
                return fields[key].get() or self.global_fields[key].get()
            enabled = value("adaptive_sampling") in (True, "启用")
            method = f"每 {value('segment_duration_sec')} 秒分段" if enabled else "整段分析"
            model = fields["gemini_video_model"].get() or "项目预设模型"
            if len(model) > 25:
                model = model[:24] + "…"
            self.preview_defaults[profile].set(
                f"{model}   ·   {value('video_fps')} FPS   ·   {value('media_resolution')}   ·   "
                f"思考 {value('thinking_level')}   ·   {method}")

    def load_global_settings(self, operation="analysis-settings"):
        from tkinter import messagebox

        payload = {}
        if operation == "save-analysis-settings":
            if self.analysis_defaults is None:
                self.app.status.set("请先读取全局分析配置。")
                return
            payload = {key: var.get() for key, var in self.global_fields.items()}
            payload["profile_analysis"] = {profile: {key: var.get() for key, var in fields.items()}
                                           for profile, fields in self.profile_fields.items()}
            for fields in payload["profile_analysis"].values():
                fields["adaptive_sampling"] = {"启用": True, "关闭": False}.get(fields["adaptive_sampling"])
        elif operation == "reset-analysis-settings" and not messagebox.askyesno(
            "恢复默认设置", "恢复 Manager 和 ChatGPT 插件的默认分析配置？", parent=self.app.root
        ):
            return

        def display(values):
            for key, var in self.global_fields.items():
                var.set(values[key])
            for profile, fields in self.profile_fields.items():
                defaults = values["profile_analysis"].get(profile, {})
                for key, var in fields.items():
                    value = defaults.get(key, "")
                    var.set({True: "启用", False: "关闭"}.get(value, "") if key == "adaptive_sampling" else value)
            self.analysis_defaults = values
            self.apply_profile_defaults()
            if operation != "analysis-settings":
                self.app.models.refresh()
            self.app.status.set({"analysis-settings": "已读取全局分析配置。",
                                 "save-analysis-settings": "全局配置已保存，对下一次分析生效。",
                                 "reset-analysis-settings": "已恢复全局默认设置。"}[operation])

        self.app.submit("正在处理全局分析配置…", lambda: call_backend(self.config, operation, payload),
                        display, lane="preferences")

    def set_window(self, choice):
        if choice == "全片":
            self.start.set("")
            self.end.set("")
            return
        if self.probed is None or self.probed[0] != self.source.get().strip() or not self.probed[1]:
            self.app.status.set("请先计算该视频的采样，以读取片长。")
            return
        duration = self.probed[1]
        width = duration / 3
        offset = {"开头": 0, "中间": (duration - width) / 2, "结尾": duration - width}[choice]
        self.start.set(f"{offset:.3f}")
        self.end.set(f"{min(offset+width, duration):.3f}")

    def retry(self):
        if self.last_attempt is None:
            self.app.status.set("暂无可重试的分析。")
        else:
            self.analyze("analyze", payload={**self.last_attempt, "force_refresh": True})

    def analyze(self, action, *, payload=None, recommend=False):
        from tkinter import messagebox

        payload = self.get_payload() if payload is None else payload
        if not payload["source"]:
            self.app.status.set("请选择视频文件或填写 URL。")
            return
        if action == "analyze" and not payload.get("api_profile") and self.default_profile == "paid":
            self.app.status.set("默认项目是 Paid，请在「本次 API」中明确选择 paid 或 free。")
            return
        if action == "analyze" and payload.get("api_profile") == "paid":
            model = payload.get("gemini_video_model") or "Paid 默认模型"
            if not messagebox.askyesno(
                "授权 Paid 视频分析", f"本次使用 {model}，按模型和实际 Token 用量计费。固定分段时各窗口分别发起请求。"
                "是否授权本次分析？", parent=self.app.root
            ):
                return
            payload["paid_authorized"] = True

        def display(report):
            self.probed = (payload["source"], report["duration"])
            if action == "analyze":
                self.result = report
                self.result_source = payload["source"]
            if recommend:
                suggestion = report["recommendation"]
                self.mode.set(suggestion["mode"])
                self.resolution.set(suggestion["resolution"])
                self.fps.set(suggestion["fps"])
                if report["scope"][1] is not None:
                    report["estimated_frames"] = sum(
                        Segment(w["start"], w["end"], suggestion["fps"]).frames for w in report["plan"])
            self.app.set_text(self.report_view, visual_report(report))
            if recommend:
                self.app.status.set("自动画质已应用。")
            elif action == "analyze":
                complete = report.get("analysis_status", {}).get("content_completed", True)
                self.app.status.set("内容分析完成。" if complete else "内容分析部分完成。")
            else:
                self.app.status.set("原片信息与理论采样已更新。")

        def run():
            return call_backend(self.config, action, payload)

        if "analysis" not in self.app.active and action == "analyze":
            self.last_attempt = payload.copy()
        self.app.submit("正在处理视频…", run, display, lane="analysis")

    def export_report(self):
        if not self.result:
            self.app.status.set("分析完成后可导出报告。")
            return
        dest = filedialog.asksaveasfilename(parent=self.app.root, defaultextension=".md")
        if dest:
            self.write_text(Path(dest), "# 视频分析报告\n\n" + visual_report(self.result))

    def write_text(self, path, text):
        try:
            path.write_text(text, encoding="utf-8")
            self.app.status.set("已导出。")
        except OSError:
            self.app.status.set("导出失败。")

    def build_frames(self):
        page = self.frame_page = self.app.tab("关键帧")
        line = ttk.Frame(page)
        line.pack(fill="x", pady=(0, 10))
        ttk.Label(line, text="视频来源", style="Strong.TLabel").pack(side="left", padx=(0, 8))
        ttk.Entry(line, textvariable=self.source).pack(side="left", fill="x", expand=True)
        ttk.Button(line, text="选择文件", command=self.pick_video).pack(side="left", padx=(8, 0))
        top = ttk.Frame(page)
        top.pack(fill="x", pady=(0, 8))
        ttk.Label(top, text="指定时间点").pack(side="left", padx=(0, 8))
        ttk.Entry(top, textvariable=self.points).pack(side="left", fill="x", expand=True)
        ttk.Button(top, text="提取指定帧", style="Primary.TButton", command=lambda: self.extract_frames(True)).pack(side="left", padx=6)
        ttk.Button(top, text="检测关键帧", command=lambda: self.extract_frames(False)).pack(side="left")
        ttk.Label(page, text="用逗号分隔时间点，例如 00:02.5, 00:08。按 Ctrl 选两帧作比较。",
                  style="Muted.TLabel").pack(anchor="w", pady=(0, 8))
        actions = ttk.Frame(page)
        actions.pack(fill="x", pady=(0, 8))
        for label, command in (
            ("放大", self.enlarge_frame), ("复析单帧", self.reanalyze_frame),
            ("导出所选帧", self.export_frames), ("导出拼图", self.export_grid),
        ):
            ttk.Button(actions, text=label, command=command).pack(side="left", padx=(0, 7))
        main = ttk.Frame(page)
        main.pack(fill="both", expand=True)
        self.frame_list = ttk.Treeview(main, columns=("type",), show="tree headings", selectmode="extended", height=6)
        self.frame_list.heading("#0", text="原视频时间")
        self.frame_list.heading("type", text="类型")
        self.frame_list.column("#0", width=110, stretch=False)
        self.frame_list.column("type", width=85, stretch=False)
        self.frame_list.pack(side="left", fill="y", padx=(0, 10))
        self.frame_list.bind("<<TreeviewSelect>>", lambda _: self.show_preview())
        self.frame_list.bind("<Double-1>", lambda _: self.enlarge_frame())
        self.preview = ttk.Frame(main)
        self.preview.pack(side="left", fill="both", expand=True)
        self.frame_text = self.app.text_area(page, height=6)
        self.app.set_text(self.frame_text, "选择视频后，输入时间点或点击「检测关键帧」。复析单帧使用视频分析页选择的 API。")

    def extract_frames(self, manual):
        payload = self.get_payload()
        if not payload["source"]:
            self.app.status.set("请先选择文件或填写视频链接。")
            return
        payload["points"] = self.points.get() if manual else ""
        if manual and not payload["points"].strip():
            self.app.status.set("请输入至少一个时间点。")
            return
        payload["analysis_id"] = self.result["job_id"] if self.result and self.result_source == payload["source"] else None

        self.app.submit("正在提取关键帧…",
                        lambda: call_backend(self.config, "keyframes", payload),
                        self.show_frames, lane="analysis")

    def show_frames(self, result):
        self.frame_result = result
        self.frame_list.delete(*self.frame_list.get_children())
        for index, frame in enumerate(result["frames"]):
            label = "场景切换" if frame.get("detected_cut") else "采样点"
            if frame.get("delta_sec"):
                label += f" · Δ {frame['delta_sec']:+.6f}s"
            self.frame_list.insert("", "end", iid=str(index), text=timecode(frame["timestamp_sec"]), values=(label,))
        if result["frames"]:
            self.frame_list.selection_set("0")
        self.show_preview()
        text = f"实际抽取 {result['frame_count']} 帧"
        if result.get("analysis_id"):
            text += f" · 已关联报告 #{result['analysis_id']}"
        self.app.set_text(self.frame_text, text)
        self.app.status.set("关键帧已更新。")

    def selected_frames(self):
        if self.frame_result:
            indices = sorted(map(int, self.frame_list.selection()))
            return [self.frame_result["frames"][index] for index in indices]
        return []

    def show_preview(self):
        from PIL import Image, ImageTk

        for child in self.preview.winfo_children():
            child.destroy()
        self.preview_refs.clear()
        frames = self.selected_frames()[:2]
        for frame in frames:
            try:
                with Image.open(frame["path"]) as image:
                    image.thumbnail((490 if len(frames) == 1 else 305, 240))
                    picture = ImageTk.PhotoImage(image)
            except OSError:
                self.app.status.set("预览文件不可读取。")
                continue
            self.preview_refs.append(picture)
            item = ttk.Frame(self.preview)
            item.pack(side="left", fill="both", expand=True)
            ttk.Label(item, image=picture).pack()
            ttk.Label(item, text=timecode(frame["timestamp_sec"])).pack()

    def enlarge_frame(self):
        from PIL import Image, ImageTk

        frames = self.selected_frames()
        if not frames:
            return
        try:
            with Image.open(frames[0]["path"]) as frame:
                frame.thumbnail((self.app.root.winfo_screenwidth() - 100, self.app.root.winfo_screenheight() - 120))
                window = tk.Toplevel(self.app.root)
                window.title(timecode(frames[0]["timestamp_sec"]))
                picture = ImageTk.PhotoImage(frame)
                label = ttk.Label(window, image=picture)
                label.image = picture
                label.pack(padx=8, pady=8)
        except OSError:
            self.app.status.set("关键帧不可读取。")

    def reanalyze_frame(self):
        from tkinter import messagebox

        frames = self.selected_frames()
        if len(frames) != 1:
            self.app.status.set("请选择一张帧图。")
            return
        payload = {"path": frames[0]["path"], "timestamp": frames[0]["timestamp_sec"], "focus": self.focus.get(),
                   "analysis_id": self.frame_result.get("analysis_id"), "api_profile": self.run_profile.get()}
        if not payload["api_profile"] and self.default_profile == "paid":
            self.app.status.set("默认项目是 Paid，请在视频分析页的「本次 API」中选择 paid 或 free。")
            return
        if payload["api_profile"] == "paid" and not messagebox.askyesno(
            "授权 Paid 静帧分析", "Paid 请求的费用取决于模型单价和实际 Token 用量。是否授权本次分析？",
            parent=self.app.root
        ):
            return

        def show(result):
            self.app.set_text(self.frame_text, result.get("summary") or "Gemini 返回空内容。")
            pending = any(item.get("ledger_status") == "pending" for item in result.get("requests", []))
            self.app.status.set("静帧分析完成，用量待补记。" if pending else "静帧分析完成。")

        payload["paid_authorized"] = payload["api_profile"] == "paid"
        self.app.submit("正在分析静帧…", lambda: call_backend(self.config, "analyze-frame", payload),
                        show, lane="analysis")

    def export_frames(self):
        frames = self.selected_frames()
        if not frames:
            return
        destination = filedialog.askdirectory(parent=self.app.root)
        if destination:
            try:
                for frame in frames:
                    path = Path(frame["path"])
                    target = Path(destination) / f"frame-{frame['timestamp_sec']:.3f}s{path.suffix}"
                    with path.open("rb") as source, target.open("xb") as output:
                        shutil.copyfileobj(source, output)
                self.app.status.set("所选帧已导出。")
            except OSError:
                self.app.status.set("部分关键帧无法导出，可能已有同名文件。")

    def export_grid(self):
        if self.frame_result and self.frame_result["grid"]:
            destination = filedialog.asksaveasfilename(parent=self.app.root, defaultextension=".png")
            if destination:
                try:
                    shutil.copyfile(self.frame_result["grid"], destination)
                    self.app.status.set("拼图已导出。")
                except OSError:
                    self.app.status.set("拼图导出失败。")

    def build_usage(self):
        page = self.app.tab("用量与历史")
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(0, 8))
        period_box = ttk.Combobox(bar, textvariable=self.period, values=("今天", "本周", "本月"), width=11,
                     state="readonly")
        period_box.pack(side="left", padx=(0, 7))
        ttk.Button(bar, text="刷新", command=self.refresh_history).pack(side="left", padx=(0, 7))
        ttk.Button(bar, text="导出 CSV", command=self.export_history).pack(side="left", padx=(0, 7))
        ttk.Button(bar, text="查看分析报告", command=self.open_record).pack(side="left")
        self.usage = tk.StringVar()
        ttk.Label(page, textvariable=self.usage, wraplength=730, justify="left").pack(anchor="w", pady=(0, 8))
        self.history = ttk.Treeview(page, columns=("time", "kind", "source", "windows", "requests", "chapters", "tokens", "secs"), show="headings")
        for key, width, title in (("time", 164, "时间"), ("kind", 90, "类型"), ("source", 190, "来源"),
                                  ("windows", 75, "计划窗口"), ("requests", 75, "模型请求"), ("chapters", 75, "报告章节"),
                                  ("tokens", 110, "实测 Token"), ("secs", 90, "用时（秒）")):
            self.history.heading(key, text=title)
            self.history.column(key, width=width-12)
        self.history.pack(fill="both", expand=True)
        self.history.bind("<Double-1>", lambda _: self.open_record())
        period_box.bind("<<ComboboxSelected>>", lambda _: self.refresh_history())

    def refresh_history(self):
        try:
            rows = rows_in_period(self.config.data_dir, self.period.get())
        except (OSError, sqlite3.Error):
            self.app.status.set("无法读取历史。")
            return
        total = aggregate(rows)
        rate = f"{total['cache_rate']:.1%}" if total["cache_rate"] is not None else "暂无"
        counts = " · ".join(f"{f'{key:g} FPS' if key is not None else 'FPS 未知'} × {value}"
                            for key, value in sorted(total["fps"].items(), key=lambda item: (item[0] is None, item[0])))
        modes = " · ".join(f"{key} × {value}" for key, value in sorted(total["modes"].items()))
        self.usage.set(
            f"视频 {total['videos']}  ·  时长 {total['duration']:.1f} 秒  ·  抽帧 {total['frames']}  ·  缓存命中 {rate}\n"
            f"Gemini 请求 {total['requests']}  ·  实测 Token {total['tokens'] if total['tokens'] is not None else '暂无'}"
            f"（{total['reported']} 个请求返回） ·  分析用时 {total['elapsed']:.1f} 秒\n" + "    ".join(filter(None, (modes, counts)))
        )
        if not rows:
            self.usage.set("这个时间段还没有分析记录。可切换时间范围，或在视频分析页开始新任务。")
        self.history.delete(*self.history.get_children())
        for row in rows:
            kind = {"video": "视频", "frames": "关键帧", "image": "静帧", "failed": "失败请求"}.get(row["kind"], row["kind"])
            self.history.insert("", "end", iid=str(row["id"]), values=(
                row["created"][:19].replace("T", " "), kind, row["source"],
                row["segments"], row["generate_requests"], row["chapter_count"],
                row["measured_tokens"] if row["measured_tokens"] != "" else "—", row["elapsed_sec"],
            ))

    def export_history(self):
        destination = filedialog.asksaveasfilename(parent=self.app.root, defaultextension=".csv")
        if destination:
            try:
                export_csv(Path(destination), rows_in_period(self.config.data_dir, self.period.get()))
                self.app.status.set("已导出所选周期的 CSV。")
            except (OSError, sqlite3.Error):
                self.app.status.set("CSV 导出失败。")

    def open_record(self):
        selected = self.history.selection()
        if not selected:
            self.app.status.set("请先选择一条历史记录。")
            return
        try:
            record = load_job(self.config.data_dir, int(selected[0]))
        except (OSError, sqlite3.Error, LookupError, ValueError):
            self.app.status.set("历史记录无法读取。")
            return
        if "segments" in record:
            self.result = record
            self.result_source = None
            self.app.workspace.show("视频分析")
            self.app.set_text(self.report_view, visual_report(record))
        elif "frames" in record:
            self.app.workspace.show("关键帧")
            self.show_frames(record)
        elif "summary" in record:
            self.app.status.set(f"静帧报告 #{record['job_id']}")
            popup = tk.Toplevel(self.app.root)
            popup.title("静帧报告")
            self.app.set_text(self.app.text_area(popup), record["summary"] or "Gemini 返回空内容。")
