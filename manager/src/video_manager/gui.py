"""Tkinter desktop console. Service and network work runs off the UI thread."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import json
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .workspace import Workspace, INK, LINE, BLUE
from .config import Config
from .events import event_dir
from .operations import OperationError, perform_control, service_checks


class ManagerApp:
    def __init__(self, root: tk.Tk, config: Config, *, refresh: bool = True):
        self.root = root
        self.config = config
        self.executor = ThreadPoolExecutor()
        self.status = tk.StringVar(value="就绪")
        self.log_name = tk.StringVar(value="mcp")
        self.active = set()
        self.closing = False

        root.title("VidInspect MCP Manager")
        root.geometry(f"{min(1140, root.winfo_screenwidth()-40)}x{min(760, root.winfo_screenheight()-96)}")
        root.minsize(810, 580)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.workspace = Workspace(self)
        self.build_overview()
        self.build_logs()
        from .video_gui import VideoPanel
        from .models_gui import ModelsPanel

        self.video = VideoPanel(self)
        self.models = ModelsPanel(self)
        self.workspace.show("视频分析")

        if refresh:
            root.after(150, lambda: self.refresh_overview(full=True))
            if self.config.python.is_file():
                root.after(0, self.video.load_global_settings)
                root.after(0, self.models.refresh)
            else:
                messagebox.showwarning(
                    "VidInspect MCP Manager",
                    "找不到后端 Python。请先按 README 创建 mcp 下的 .venv，或检查 manager.json 中的 project 和 python 路径。",
                    parent=root,
                )
            root.after(6000, self.poll)

    def tab(self, title):
        return self.workspace.page(title)

    @staticmethod
    def text_area(parent, *, height: int = 7):
        area = ttk.Frame(parent)
        area.pack(fill="both", expand=True)
        view = tk.Text(area, height=height, width=32, wrap="word", background="#f7f9fd", highlightthickness=1, highlightbackground=LINE, highlightcolor=BLUE, foreground=INK,
                       borderwidth=0, padx=12, pady=10, relief="flat", undo=False)
        scroll = ttk.Scrollbar(area, orient="vertical", command=view.yview)
        view.configure(yscrollcommand=scroll.set)
        view.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        return view

    @staticmethod
    def set_text(view, value: str):
        if hasattr(view, "empty"):
            view.empty.place_forget()
        view.configure(state="normal")
        view.delete("1.0", "end")
        view.insert("1.0", value)
        view.configure(state="disabled")

    def build_overview(self):
        page = self.tab("系统概览")
        controls = ttk.Frame(page)
        controls.pack(fill="x", pady=(0, 16))
        controls.columnconfigure(1, weight=1)
        self.task_status = {}
        for row, (name, part) in enumerate((("MCP 服务", "mcp"), ("Cloudflare 隧道", "tunnel"),
                                           ("全部服务", "all"))):
            ttk.Label(controls, text=name, style="Strong.TLabel", width=18).grid(row=row, column=0, sticky="w")
            if part != "all":
                state = self.task_status[part] = tk.StringVar(value="等待检查")
                ttk.Label(controls, textvariable=state, style="Muted.TLabel").grid(row=row, column=1, sticky="w")
            else:
                ttk.Button(controls, text="完整健康检查", style="Primary.TButton",
                           command=lambda: self.refresh_overview(full=True)).grid(row=row, column=1, sticky="w")
            for col, (label, action) in enumerate((("启动", "start"), ("重启", "restart"), ("停止", "stop")), 2):
                ttk.Button(controls, text=label, width=6, command=lambda a=action, p=part: self.control(a, p)).grid(
                    row=row, column=col, padx=(8, 0), pady=4
                )
        area = ttk.Frame(page)
        area.pack(fill="both", expand=True)
        self.health = ttk.Treeview(area, columns=("readout",), selectmode="browse", show="tree headings")
        self.health.heading("#0", text="检查项", anchor="w")
        self.health.heading("readout", text="状态", anchor="w")
        self.health.column("#0", width=220, stretch=False)
        self.health.column("readout", width=470, stretch=True)
        scroll = ttk.Scrollbar(area, orient="vertical", command=self.health.yview)
        self.health.configure(yscrollcommand=scroll.set)
        self.health.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    def build_logs(self):
        tab = self.tab("日志")
        toolbar = ttk.Frame(tab)
        toolbar.pack(fill="x", pady=(0, 10))
        ttk.Label(toolbar, text="日志来源", style="Strong.TLabel").pack(side="left", padx=(0, 12))
        picker = ttk.Combobox(toolbar, textvariable=self.log_name, state="readonly", width=12,
                              values=("mcp", "tunnel", "manager", "analysis"))
        picker.pack(side="left", padx=(0, 8))
        picker.bind("<<ComboboxSelected>>", lambda _: self.load_log())
        for label, callback in (("刷新", self.load_log), ("导出", self.export_log), ("清理", self.clear_log)):
            ttk.Button(toolbar, text=label, command=callback).pack(side="left", padx=(0, 8))
        self.log = self.text_area(tab)
        self.set_text(self.log, "")

    def log_paths(self) -> list[Path]:
        component = self.log_name.get()
        logs = event_dir(self.config.data_dir)
        return [logs / f"{component}.previous.log", logs / f"{component}.log"]

    def load_log(self):
        lines = []
        for path in self.log_paths():
            if not path.is_file():
                continue
            try:
                with path.open(encoding="utf-8", errors="replace") as stream:
                    for line in stream:
                        try:
                            item = json.loads(line)
                            lines.append(f"{item['time']}  {item['event']}")
                        except (ValueError, KeyError):
                            continue
            except OSError:
                self.status.set("日志读取失败。")
        self.set_text(self.log, "\n".join(lines[-600:]) or "暂无日志。")
        self.log.see("end")

    def export_log(self):
        self.load_log()
        destination = filedialog.asksaveasfilename(parent=self.root, defaultextension=".txt")
        if destination:
            try:
                Path(destination).write_text(self.log.get("1.0", "end-1c"), encoding="utf-8")
                self.status.set("所显示的日志已导出。")
            except OSError:
                self.status.set("日志导出失败。")

    def clear_log(self):
        if not messagebox.askyesno("清理日志", f"清理 {self.log_name.get()} 的当前和上一份日志？", parent=self.root):
            return
        try:
            for path in self.log_paths():
                path.unlink(missing_ok=True)
            self.load_log()
            self.status.set("日志已清理。")
        except OSError:
            self.status.set("日志正在使用，请稍后重试。")

    @property
    def busy(self):
        return "service" in self.active

    def submit(self, message, action, done=None, failed=None, *, lane="service"):
        if self.closing:
            return
        if lane in self.active:
            self.status.set("正在执行上一项操作。")
            return
        self.active.add(lane)
        if message:
            self.status.set(message)
        future = self.executor.submit(action)

        def complete():
            if not future.done():
                self.root.after(100, complete)
                return
            self.active.discard(lane)
            if self.closing:
                if not self.active:
                    self.close()
                return
            try:
                result = future.result()
            except Exception as exc:
                summary = str(exc) if isinstance(exc, OperationError) else f"操作失败（{type(exc).__name__}）。"
                if failed:
                    failed(summary)
                else:
                    self.status.set(summary)
                return
            if done:
                done(result)
            else:
                self.status.set(str(result))

        self.root.after(100, complete)

    def refresh_overview(self, *, full=False):
        def display(result):
            for part, label in (("mcp", "MCP 任务"), ("tunnel", "Cloudflare 任务")):
                if label in result:
                    self.task_status[part].set(result[label])
            for label, readout in result.items():
                if self.health.exists(label):
                    self.health.item(label, values=(readout,))
                else:
                    self.health.insert("", "end", iid=label, text=label, values=(readout,))
            if full:
                self.status.set(f"检查完成 · {datetime.now():%H:%M:%S}")

        self.submit("正在检查服务…" if full else None, lambda: service_checks(self.config, full=full), display)

    def poll(self):
        if self.closing:
            return
        if self.workspace.current == "日志":
            self.load_log()
        if not self.busy:
            self.refresh_overview()
        self.root.after(8000, self.poll)

    def control(self, operation, component):
        if operation in ("stop", "restart"):
            name = {"all": "全部服务", "mcp": "MCP 服务", "tunnel": "Cloudflare 隧道"}[component]
            verb = "停止" if operation == "stop" else "重启"
            if not messagebox.askyesno("确认操作", f"{verb}{name}可能中断正在进行的请求。继续吗？", parent=self.root):
                return
        def done(result):
            self.status.set(result)
            self.root.after(700, lambda: self.refresh_overview() if not self.busy else None)

        self.submit("正在操作任务…", lambda: perform_control(self.config, operation, component), done)

    def close(self):
        if self.active:
            if not self.closing and messagebox.askyesno(
                "关闭管理器", "后台操作仍在进行。是否在操作结束后关闭窗口？", parent=self.root
            ):
                self.closing = True
                self.status.set("等待后台操作结束后关闭…")
            return
        self.executor.shutdown(wait=False)
        self.root.destroy()


def launch(config: Config, *, smoke_test: bool = False):
    root = tk.Tk()
    ManagerApp(root, config, refresh=not smoke_test)
    if smoke_test:
        root.after(300, root.destroy)
    root.mainloop()
