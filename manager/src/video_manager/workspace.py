"""Window layout and scrollable workspace shared by the desktop pages."""

import tkinter as tk
from tkinter import ttk, font

from . import __version__

WHITE = "#ffffff"
CANVAS = "#f5f7fb"
INK = "#172339"
MUTED = "#586981"
BLUE = "#3254d3"
TINT = "#eaf0ff"
LINE = "#dbe2ed"
FACE = "Microsoft YaHei UI"

# Navigation order is independent of the order in which panels are constructed.
GROUPS = (
    ("工作区", (("视频分析", "\ue714", "选择本地文件或粘贴链接，生成带时间线的视频报告。"),
              ("关键帧", "\ue91b", "按时间提取画面，或自动检测关键帧。"),
              ("用量与历史", "\ue81c", "按时间查看本机记录，双击一条记录打开报告。"))),
    ("偏好设置", (("模型与 API", "\ue8d7", "首次使用 Gemini 时，先选择项目并保存密钥。"),
                ("全局分析设置", "\ue9e9", "本次设置优先。Free 和 Paid 可单独调整，未填写的采样参数沿用通用值。"))),
    ("运行管理", (("系统概览", "\ue7f8", "查看 Windows 任务和连接状态。仅在本机分析时，无需启动这两项服务。"),
                ("日志", "\ue9d5", "查看最近 600 条记录。导出前请检查是否含有私人信息。"))),
)


def styles(root):
    theme = ttk.Style(root)
    theme.theme_use("clam")
    base = (FACE, 10)
    root.option_add("*Font", "{Microsoft YaHei UI} 10")
    root.option_add("*TCombobox*Listbox.font", "{Microsoft YaHei UI} 10")
    theme.configure(".", background=WHITE, foreground=INK, font=base,
                    bordercolor=LINE, darkcolor=LINE, lightcolor=LINE, focuscolor=BLUE)
    for name, color, size, weight in (("Muted", MUTED, 10, "normal"), ("Small", MUTED, 9, "normal"),
                                      ("Strong", INK, 10, "bold"), ("Blue", BLUE, 10, "bold")):
        theme.configure(name+".TLabel", foreground=color, font=(FACE, size, weight))
    theme.configure("TLabelframe", borderwidth=1, relief="solid", padding=(12, 9))
    theme.configure("TLabelframe.Label", font=(FACE, 10, "bold"), foreground=INK)
    for style, bg, fg, edge, hover in (
        ("TButton", "#f0f3f9", INK, LINE, "#f1f5ff"),
        ("Primary.TButton", BLUE, WHITE, BLUE, "#2341b4"),
        ("Soft.TButton", TINT, BLUE, TINT, "#dce6ff"),
    ):
        theme.configure(style, padding=(12, 7), width=0, relief="flat", borderwidth=1, focusthickness=1,
                        background=bg, foreground=fg, bordercolor=edge, lightcolor=bg, darkcolor=bg,
                        focuscolor=fg)
        colors = [("disabled", "#eff2f7"), ("pressed", hover), ("active", hover)]
        theme.map(style, background=colors, lightcolor=colors, darkcolor=colors,
                  bordercolor=[("disabled", LINE), ("active", BLUE)],
                  foreground=[("disabled", "#828ea3"), ("!disabled", fg)])
    for name in ("TEntry", "TCombobox"):
        theme.configure(name, padding=(7, 6), arrowsize=13, foreground=INK, background=WHITE,
                        fieldbackground=WHITE, bordercolor="#cbd5e4", darkcolor=WHITE, lightcolor=WHITE)
        theme.map(name, fieldbackground=[("disabled", CANVAS), ("readonly", WHITE)],
                  background=[("readonly", WHITE)], foreground=[("readonly", INK)],
                  bordercolor=[("focus", BLUE), ("active", "#96a8cc")],
                  selectbackground=[("!focus", WHITE)], selectforeground=[("!focus", INK)])
    theme.map("TCheckbutton", background=[("active", WHITE)], indicatorbackground=[("selected", BLUE)],
              indicatorforeground=[("selected", WHITE)])
    # Clam draws an X for selection. Keep its layout and use the Windows check mark.
    indicator = "Profile.Checkbutton.indicator"
    native = "vista" if "vista" in theme.theme_names() else "winnative"
    if native in theme.theme_names():
        if indicator not in theme.element_names():
            theme.element_create(indicator, "from", native, "Checkbutton.indicator")
        layout = theme.layout("TCheckbutton")
        children = layout[0][1]["children"]
        children[0] = (indicator, children[0][1])
        theme.layout("TCheckbutton", layout)
        theme.layout("Profile.TCheckbutton", layout)
    theme.configure("Treeview", fieldbackground=WHITE, rowheight=font.Font(root, font=base).metrics("linespace")+14)
    theme.configure("Treeview.Heading", background=CANVAS, foreground=MUTED, padding=(6, 7), relief="flat")
    theme.map("Treeview", background=[("selected", TINT)], foreground=[("selected", BLUE)])
    theme.configure("TScrollbar", background=LINE, troughcolor=CANVAS, arrowsize=12, borderwidth=0,
                    gripcount=0, arrowcolor=MUTED)


class Workspace:
    def __init__(self, app):
        self.app = app
        root = app.root
        styles(root)
        root.configure(background=LINE)
        self.nav, self.pages = {}, {}
        self.current = None
        rail = tk.Frame(root, bg=WHITE, padx=12, pady=18)
        rail.pack(side="left", fill="y", padx=(0, 1))
        brand = tk.Frame(rail, bg=WHITE)
        brand.pack(fill="x", padx=7, pady=(4, 16))
        mark = tk.Canvas(brand, background=WHITE, width=38, height=38, highlightthickness=0)
        mark.pack(side="left", padx=(0, 10))
        mark.create_oval(1, 1, 37, 37, fill=BLUE, outline="")
        mark.create_polygon(15, 10, 28, 19, 15, 28, fill=WHITE)
        tk.Label(brand, text="VidInspect", font=("Segoe UI", 14, "bold"), bg=WHITE, fg=INK).pack(anchor="w")
        tk.Label(brand, text="MCP Manager", font=("Segoe UI", 10), bg=WHITE, fg=MUTED).pack(anchor="w")
        tk.Label(rail, text=f"v{__version__}", font=("Segoe UI", 10), fg=MUTED, bg=WHITE).pack(
            side="bottom", anchor="w", padx=13)
        for group, items in GROUPS:
            ttk.Label(rail, text=group, style="Small.TLabel").pack(anchor="w", padx=12, pady=(14, 4))
            for title, glyph, hint in items:
                row = tk.Frame(rail, bg=WHITE, padx=12, pady=8, cursor="hand2",
                               takefocus=True, highlightthickness=1, highlightbackground=WHITE,
                               highlightcolor=BLUE)
                row.pack(fill="x", pady=1)
                icon = tk.Label(row, text=glyph, font=("Segoe MDL2 Assets", 12), bg=WHITE, fg=MUTED)
                icon.pack(side="left", padx=(0, 11))
                label = tk.Label(row, text=title, bg=WHITE, fg=INK, anchor="w", width=12)
                label.pack(side="left")
                self.nav[title] = (row, icon, label, hint)
                for widget in (row, icon, label):
                    widget.bind("<Button-1>", lambda _, name=title: self.show(name))
                    widget.bind("<Enter>", lambda _, name=title: self.paint(name, True))
                    widget.bind("<Leave>", lambda _, name=title: self.paint(name))
                for key in ("<Return>", "<space>"):
                    row.bind(key, lambda _, name=title: self.show(name))
        body = tk.Frame(root, bg=CANVAS)
        body.pack(fill="both", expand=True)
        footer = tk.Frame(body, bg=CANVAS)
        footer.pack(side="bottom", fill="x", padx=24, pady=10)
        tk.Label(footer, textvariable=app.status, font=(FACE, 9), anchor="w", justify="left",
                 bg=CANVAS, fg=MUTED, width=1, wraplength=750).pack(fill="x")
        header = tk.Frame(body, bg=CANVAS)
        header.pack(fill="x", padx=24, pady=(18, 14))
        self.title = tk.Label(header, font=(FACE, 18, "bold"), fg=INK, bg=CANVAS)
        self.title.pack(anchor="w")
        self.hint = tk.Label(header, font=(FACE, 10), bg=CANVAS, fg=MUTED)
        self.hint.pack(anchor="w", pady=(3, 0))
        border = tk.Frame(body, bg=LINE, padx=1, pady=1)
        border.pack(fill="both", expand=True, padx=24)
        self.canvas = c = tk.Canvas(border, highlightthickness=0, background=WHITE, width=1, height=1)
        self.sy = ttk.Scrollbar(border, command=c.yview)
        self.sx = ttk.Scrollbar(border, orient="horizontal", command=c.xview)
        c.configure(yscrollcommand=self.sy.set, xscrollcommand=self.sx.set)
        border.columnconfigure(0, weight=1)
        border.rowconfigure(0, weight=1)
        c.grid(row=0, column=0, sticky="nsew")
        self.slot = c.create_window(0, 0, anchor="nw")
        c.bind("<Configure>", self.resize)
        root.bind("<MouseWheel>", self.scroll, add="+")
        root.bind("<Control-Tab>", self.next_page, add="+")

    def next_page(self, event):
        names = list(self.nav)
        self.show(names[(names.index(self.current)+1) % len(names)])
        self.nav[self.current][0].focus_set()
        return "break"

    def scroll(self, event):
        if isinstance(event.widget, (tk.Text, ttk.Treeview, ttk.Combobox)):
            return
        if self.sy.winfo_ismapped() and event.widget.winfo_toplevel() == self.app.root:
            self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def page(self, title):
        page = ttk.Frame(self.canvas, padding=(20, 18))
        self.pages[title] = page
        page.bind("<Configure>", self.resize)
        return page

    def resize(self, event=None):
        if self.current is None:
            return
        c, p = self.canvas, self.pages[self.current]
        w, h = c.winfo_width(), c.winfo_height()
        rw, rh = p.winfo_reqwidth(), p.winfo_reqheight()
        if rh > h:
            self.sy.grid(row=0, column=1, sticky="ns")
        else:
            self.sy.grid_remove()
        if rw > w:
            self.sx.grid(row=1, column=0, sticky="ew")
        else:
            self.sx.grid_remove()
        c.itemconfigure(self.slot, width=max(w, rw), height=max(h, rh))
        c.configure(scrollregion=(0, 0, max(w, rw), max(h, rh)))

    def paint(self, title, hover=False):
        row, icon, label, _ = self.nav[title]
        active = self.current == title
        color = TINT if active else CANVAS if hover else WHITE
        row.configure(bg=color, highlightbackground=color)
        icon.configure(bg=color, fg=BLUE if active else MUTED)
        label.configure(bg=color, fg=BLUE if active else INK, font=(FACE, 10, "bold" if active else "normal"))

    def show(self, title):
        if self.current == title:
            return
        previous, self.current = self.current, title
        if previous:
            self.paint(previous)
        self.paint(title)
        self.title.configure(text=title)
        self.hint.configure(text=self.nav[title][-1])
        self.canvas.itemconfigure(self.slot, window=self.pages[title])
        self.canvas.yview_moveto(0)
        self.canvas.xview_moveto(0)
        self.canvas.after_idle(self.resize)
        if title == "用量与历史":
            self.app.video.refresh_history()
        elif title == "日志":
            self.app.load_log()


class InheritedChoice(ttk.Combobox):
    """Map an explicit inherit option to the existing empty API value."""

    def __init__(self, parent, variable, values, width, hint="沿用通用值"):
        self.hint = hint
        self.variable = variable
        self.visible = tk.StringVar(value=variable.get() or hint)
        super().__init__(parent, textvariable=self.visible, width=width, state="readonly")
        self.set_choices(values)
        self.visible.trace_add("write", self.changed)
        variable.trace_add("write", self.sync)

    def set_choices(self, values):
        self["values"] = (self.hint, *values)

    def changed(self, *_):
        selected = self.visible.get()
        self.variable.set("" if selected == self.hint else selected)

    def sync(self, *_):
        value = self.variable.get() or self.hint
        if self.visible.get() != value:
            self.visible.set(value)
