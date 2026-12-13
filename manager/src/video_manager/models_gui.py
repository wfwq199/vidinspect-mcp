"""Tkinter controls for the shared model registry and API Profile policy."""

from tkinter import messagebox, ttk
import tkinter as tk

from .backend import call_backend

LABELS = {"free": "Free Project", "paid": "Paid Project"}
KEY_PENDING = "正在测试已存密钥…"
MODEL_PENDING = "正在查询模型信息…"


class ModelsPanel:
    def __init__(self, app):
        self.app = app
        self.data = {}
        page = app.tab("模型与 API")
        keys = ttk.LabelFrame(page, text="API 密钥")
        keys.pack(fill="x")
        keyline = ttk.Frame(keys)
        keyline.pack(fill="x")
        self.key_profile = tk.StringVar(value="free")
        self.key = tk.StringVar()
        ttk.Combobox(keyline, textvariable=self.key_profile, values=tuple(LABELS), state="readonly",
                     width=8).pack(side="left", padx=(0, 8))
        ttk.Entry(keyline, textvariable=self.key, show="•", width=20).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(keyline, text="验证并保存新密钥", style="Primary.TButton", command=self.save_key).pack(side="left", padx=(0, 8))
        ttk.Button(keyline, text="测试已存密钥", command=self.test_key).pack(side="left")
        self.key_status = tk.StringVar(value="Free 和 Paid 需要使用不同项目的密钥。")
        ttk.Label(keys, textvariable=self.key_status, style="Muted.TLabel").pack(anchor="w", pady=(6, 0))
        self.key_result = tk.StringVar()
        self.key_revision = self.model_revision = 0
        self.key_profile.trace_add("write", self._reset_key_result)
        ttk.Label(keys, textvariable=self.key_result, style="Muted.TLabel").pack(anchor="w")
        policy = ttk.LabelFrame(page, text="默认项目与付费预算")
        policy.pack(fill="x", pady=12)
        for col in range(3):
            policy.columnconfigure(col, weight=1)
        self.values = {
            "daily_usd": tk.StringVar(value="0"), "monthly_usd": tk.StringVar(value="0"),
            "free_enabled": tk.BooleanVar(value=True), "paid_enabled": tk.BooleanVar(value=False),
            "default_api_profile": tk.StringVar(value="free"),
        }
        for col, title in enumerate(("默认项目", "每日预算（美元）", "每月预算（美元）")):
            ttk.Label(policy, text=title).grid(row=0, column=col, sticky="w", pady=(0, 4))
        ttk.Combobox(policy, textvariable=self.values["default_api_profile"], values=tuple(LABELS),
                     state="readonly", width=10).grid(row=1, column=0, sticky="ew", padx=(0, 12))
        for col, field in enumerate(("daily_usd", "monthly_usd"), 1):
            ttk.Entry(policy, textvariable=self.values[field], width=12).grid(row=1, column=col, sticky="ew", padx=(0, 12))
        self.policy_save = ttk.Button(policy, text="保存策略", style="Soft.TButton", command=self.save_policy, state="disabled")
        self.policy_save.grid(row=1, column=3, sticky="e")
        self.switches = {}
        self.policy_dirty = False
        self.policy_status = tk.StringVar(value="等待读取策略")
        for col, name in enumerate(LABELS):
            control = ttk.Checkbutton(policy, text=name.title(), variable=self.values[name + "_enabled"],
                                      style="Profile.TCheckbutton", state="disabled")
            control.grid(row=2, column=col, sticky="w", pady=6)
            self.switches[name] = control
        ttk.Label(policy, textvariable=self.policy_status, style="Blue.TLabel").grid(
            row=2, column=2, columnspan=2, sticky="w")
        for control in self.values.values():
            control.trace_add("write", self._policy_changed)
        ttk.Label(policy, style="Small.TLabel", text="0 表示不限额，单次费用可能超出预算。启用预算后费用未知会暂停 Paid，待结算时始终暂停 Paid。").grid(
            row=3, column=0, columnspan=4, sticky="w")
        models = ttk.LabelFrame(page, text="Gemini 模型")
        models.pack(fill="x", pady=(0, 10))
        picker = ttk.Frame(models)
        picker.pack(fill="x")
        self.profile = tk.StringVar(value="free")
        self.model = tk.StringVar(value="gemini-4-hydrogen")
        ttk.Combobox(picker, textvariable=self.profile, values=tuple(LABELS), state="readonly",
                     width=8).pack(side="left", padx=(0, 8))
        self.picker = ttk.Combobox(picker, textvariable=self.model, width=20)
        self.picker.pack(side="left", fill="x", expand=True, padx=(0, 8))
        for title, action in (("设为项目默认", self.set_default), ("查询模型信息", self.check_model),
                              ("启用 / 停用", self.toggle_model), ("添加", self.add_model)):
            ttk.Button(picker, text=title, command=action).pack(side="left", padx=(5, 0))
        self.model_status = tk.StringVar()
        ttk.Label(models, textvariable=self.model_status, style="Muted.TLabel", wraplength=620).pack(
            anchor="w", pady=(5, 0))
        for control in (self.profile, self.model):
            control.trace_add("write", self._reset_model_status)
        self._reset_model_status()
        header = ttk.Frame(page)
        header.pack(fill="x", pady=(0, 6))
        ttk.Label(header, text="模型列表与用量", style="Strong.TLabel").pack(side="left")
        ttk.Button(header, text="刷新", command=self.reload_policy).pack(side="right")
        self.view = self.app.text_area(page, height=4)

    @staticmethod
    def _matches(field, value, saved):
        if field in ("daily_usd", "monthly_usd"):
            try:
                return float(value) == saved
            except ValueError:
                return False
        return value == saved

    def _policy_changed(self, *_):
        if not self.data:
            return
        for name, switch in self.switches.items():
            enabled = self.values[name + "_enabled"].get()
            state = "已启用" if enabled else "已停用"
            note = "（每次需确认）" if name == "paid" else ""
            switch.configure(text=f"{name.title()}  {state}{note}", state="normal")
        saved = self.data["policy"]
        self.policy_dirty = any(not self._matches(field, control.get(), saved[field])
                                for field, control in self.values.items())
        status = "尚未保存" if self.policy_dirty else "策略已保存"
        default = self.values["default_api_profile"].get()
        if not self.values[default + "_enabled"].get():
            status += f" · 默认 {default.title()} 已停用"
        self.policy_status.set(status)

    def _reset_key_result(self, *_):
        if self.app.status.get() == KEY_PENDING:
            self.app.status.set("就绪")
        self.key_revision += 1
        self.key_result.set("")

    def _reset_model_status(self, *_):
        if self.app.status.get() == MODEL_PENDING:
            self.app.status.set("就绪")
        self.model_revision += 1
        self.model_status.set("查询仅获取模型信息。实际额度请在 Google AI Studio 查看。")

    def request(self, operation, payload=None, *, discard=False):
        # Snapshot the form before dispatch. A late reply must not replace newer edits.
        before = {field: control.get() for field, control in self.values.items()}
        keep = set()
        if self.data and operation == "model-overview" and not discard:
            saved = self.data["policy"]
            keep = {field for field, value in before.items() if not self._matches(field, value, saved[field])}

        def update(data):
            keep.update(field for field, value in before.items() if self.values[field].get() != value)
            self.display(data, keep=keep)
            if operation == "model-default":
                self.app.video.load_global_settings()

        self.app.submit("正在处理模型与 API 配置…",
                        lambda: call_backend(self.app.config, operation, payload), update, lane="models")

    def refresh(self):
        self.request("model-overview")

    def reload_policy(self):
        if self.policy_dirty and not messagebox.askyesno(
                "刷新策略", "放弃尚未保存的策略修改并重新读取？", parent=self.app.root):
            return
        self.request("model-overview", discard=True)

    def _policy_pending(self):
        if self.policy_dirty:
            self.app.status.set("请先保存策略或刷新以放弃修改，再进行此操作。")
        return self.policy_dirty

    @staticmethod
    def usd(value):
        return f"${value:.6f}" if value is not None else "未知"

    def display(self, data, *, keep=()):
        self._reset_model_status()
        self._reset_key_result()
        self.data = data
        self.app.video.credentials = data["profiles"]
        self.app.video.set_default_profile(data["policy"]["default_api_profile"])
        self.policy_save.configure(state="normal")
        for field, control in self.values.items():
            if field in keep:
                continue
            value = data["policy"][field]
            control.set("" if value is None else value)
        self._policy_changed()
        self.key_status.set(" · ".join(f"{name}: {'已配置' if data['profiles'][name] else '未配置'}"
                                     for name in ("free", "paid")))
        self.picker["values"] = tuple(entry["model_id"] for entry in data["models"])
        self.app.video.run_model_control.set_choices(self.picker["values"])
        lines = [f"{name.title()} 默认模型  {model}" for name, model in data["default_models"].items()]
        if data["duplicate_keys"]:
            lines.append("Free 与 Paid 密钥相同。请配置来自两个独立项目的密钥。")
        for item in data["models"]:
            lines.append(f"\n{item['model_id']}  {'本地已启用' if item['enabled'] else '本地已停用'}")
        tokens = lambda value: value if value is not None else "未知"
        for period, title in (("daily", "今日"), ("monthly", "本月")):
            funds = data["usage"].get("budget", {}).get(period, {})
            remaining = self.usd(funds.get("remaining_usd")) if funds.get("limit_usd") else "未设置"
            lines.append(f"\n{title}请求与费用估算 · Paid 距累计阈值 {remaining}")
            if not data["usage"][period]:
                lines.append("  暂无请求")
            for row in data["usage"][period]:
                lines.append(f"  {row['profile']} / {row['model']} · {row['requests']} 次"
                             f" · 输入 {tokens(row['input_tokens'])} / 输出 {tokens(row['output_tokens'])} / 总计 {tokens(row['total_tokens'])}"
                             f" · 配额错误 {row['quota_errors']} · {row['seconds'] or 0:.2f} 秒")
                lines.append(f"    按实际 Token 估算 {self.usd(row['estimated_cost_usd'])}"
                             f" · 费用未知 {row['unknown_cost_requests']} 次")
        self.app.set_text(self.view, "\n".join(lines))
        self.app.status.set("已保留尚未保存的策略修改。" if self.policy_dirty else "已更新模型与 API 信息。")

    def save_policy(self, **changes):
        if not self.data:
            self.app.status.set("请先读取模型与 API 配置。")
            return
        if changes and self._policy_pending():
            return
        saved = self.data["policy"]
        fields = {field: control.get() for field, control in self.values.items()}
        policy = {**saved, **fields, **changes}
        self.request("model-policy", {"policy": policy})

    def save_key(self):
        if self._policy_pending():
            return
        profile, key = self.key_profile.get(), self.key.get()
        if not key.strip():
            self.app.status.set("请先输入要保存的新密钥。")
            return
        if "models" in self.app.active:
            self.app.status.set("正在处理上一次操作，请稍后保存。")
            return
        self.key.set("")
        self.request("model-save-key", {"profile": profile, "key": key})

    def _query(self, operation, payload, result, revision, pending, message):
        # Even switching away and back invalidates an outstanding response.
        started = revision()

        def show_result(data):
            if started == revision():
                result.set(data["state"])
                self.app.status.set(message)

        def show_error(summary):
            if started == revision():
                self.app.status.set(summary)

        self.app.submit(pending, lambda: call_backend(self.app.config, operation, payload),
                        show_result, failed=show_error, lane="models")

    def test_key(self):
        if "models" in self.app.active and self.app.status.get() in (KEY_PENDING, MODEL_PENDING):
            return
        self._reset_key_result()
        self._query("model-test-key", {"profile": self.key_profile.get()},
                    self.key_result, lambda: self.key_revision, KEY_PENDING, "密钥测试完成。")

    def check_model(self):
        if "models" in self.app.active and self.app.status.get() in (KEY_PENDING, MODEL_PENDING):
            return
        self._reset_model_status()
        self._query("model-check", {"profile": self.profile.get(), "model": self.model.get()},
                    self.model_status, lambda: self.model_revision, MODEL_PENDING, "模型信息查询完成。")

    def set_default(self):
        if not self._policy_pending():
            self.request("model-default", {"profile": self.profile.get(), "model": self.model.get()})

    def toggle_model(self):
        model = self.model.get()
        disabled = set(self.data.get("policy", {}).get("disabled_models", []))
        disabled.symmetric_difference_update({model})
        self.save_policy(disabled_models=sorted(disabled))

    def add_model(self):
        models = self.data.get("policy", {}).get("custom_models", [])
        self.save_policy(custom_models=[*models, self.model.get()])
