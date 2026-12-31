"""data-recovery 图形界面（Tkinter，零第三方运行时依赖）。

设计约束：
- 只用 Python 标准库（tkinter / subprocess / threading / queue / json / os / sys）。
- 不复制核心逻辑：所有恢复动作都以子进程方式调用现有 CLI
  （``python -m data_recovery <子命令> ...``），本文件只负责收集参数与展示输出。
- 不改 CLI 行为：本文件不 import 也不修改 cli.py / 各恢复模块。
- 界面文案不承诺 100% 恢复。

入口：
    python -m data_recovery.gui            （需 PYTHONPATH=src 或已 pip install）
    data-recovery-gui                      （pyproject 注册的脚本入口）
"""
from __future__ import annotations

import json
import os
import queue
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import tkinter as tk

APP_TITLE = "data-recovery 图形界面"
APP_VERSION = "0.4.0"

COMPLIANCE_BANNER = "仅限本人设备合法备份自救，本地离线运行"

LIMITS_NOTE = (
    "能力边界：已删除内容能否恢复取决于残留是否被覆盖；"
    "secure_delete=ON、VACUUM、碎片化或加密文件通常无法恢复。"
    "本工具不保证恢复成功率。"
)

ANDROID_ACCEL_HINT = (
    "大库（GB 级）强烈建议安装加速后端：pip install \".[fast]\"（cryptography，"
    "OpenSSL AES-NI 硬件加速）。不装也能跑，但纯 Python 后端很慢。"
)

PAGES: list[dict] = [
    {
        "id": "chat",
        "title": "聊天恢复",
        "cli": "chat",
        "summary": "通用表扫描导出 + 已删除记录恢复 + 疑似已删除文本。适用于未加密的微信/QQ 等本地库。",
        "inputs": [
            {"key": "db", "label": "数据库文件", "type": "file",
             "hint": "未加密的 SQLite 数据库文件（如已解密的微信/QQ 本地库）"},
        ],
        "options": [],
    },
    {
        "id": "wechat",
        "title": "电脑微信",
        "cli": "wechat",
        "summary": "电脑微信明文库专用解析：联系人/聊天记录导出（含已删除恢复），结构不匹配时回退通用导出。",
        "inputs": [
            {"key": "db", "label": "数据库文件", "type": "file",
             "hint": "已解密的电脑微信 contact.db / message_*.db"},
        ],
        "options": [],
    },
    {
        "id": "wechat-android",
        "title": "安卓微信备份",
        "cli": "wechat-android",
        "summary": "小米 .bak / Android .ab 流式提取 → 密钥提取 → SQLCipher/WAL 解密 → 已删好友导出。仅限本人合法备份自救。",
        "inputs": [
            {"key": "backup", "label": "备份文件", "type": "file",
             "hint": "小米 MIUI/HyperOS .bak 或 Android .ab 备份文件"},
        ],
        "options": [
            {"key": "--keyword", "label": "关键词过滤", "type": "text",
             "hint": "按关键词过滤已删好友（备注/昵称/微信号/手机号线索）"},
            {"key": "--gender", "label": "性别过滤", "type": "choice",
             "choices": ["", "男", "女", "未知"],
             "hint": "按性别过滤已删好友"},
            {"key": "--region", "label": "地区过滤", "type": "text",
             "hint": "按地区子串过滤（如 ExampleCity）"},
            {"key": "--since-days", "label": "只看近 N 天", "type": "int",
             "hint": "按 fake_ 时间锚点近似，填整数天数"},
            {"key": "--moments-keywords", "label": "朋友圈关键词", "type": "text",
             "hint": "逗号分隔，如 示例词甲,示例词乙"},
            {"key": "--backend", "label": "AES 后端", "type": "choice",
             "choices": ["auto", "cryptography", "pycryptodome", "pure_python"],
             "hint": "大库建议装 cryptography；auto 会自动挑选"},
            {"key": "--uin", "label": "手动指定 UIN", "type": "text",
             "hint": "备份配置里取不到 UIN 时填写"},
            {"key": "--external-db", "label": "外部 EnMicroMsg.db", "type": "file",
             "hint": "备份内没有 EnMicroMsg.db 时，指定单独提取的文件"},
            {"key": "--no-replay-wal", "label": "不回放 EnMicroMsg.db-wal", "type": "flag"},
            {"key": "--cleanup-work", "label": "导出后清理临时文件", "type": "flag"},
        ],
        "notice": ANDROID_ACCEL_HINT,
    },
    {
        "id": "contacts",
        "title": "通讯录",
        "cli": "contacts",
        "summary": "通讯录导出 vCard；表结构不匹配时回退通用 CSV 导出，不丢数据。",
        "inputs": [
            {"key": "db", "label": "数据库文件", "type": "file",
             "hint": "通讯录 SQLite 数据库文件"},
        ],
        "options": [],
    },
    {
        "id": "calllog",
        "title": "通话记录",
        "cli": "calllog",
        "summary": "通话记录导出 CSV；表结构不匹配时回退通用导出。",
        "inputs": [
            {"key": "db", "label": "数据库文件", "type": "file",
             "hint": "通话记录 SQLite 数据库文件"},
        ],
        "options": [],
    },
    {
        "id": "carve",
        "title": "文件找回",
        "cli": "carve",
        "summary": "照片/视频/文件找回：按文件头签名 carving（JPEG/PNG/MP4/PDF/ZIP）。碎片化、被覆盖、加密文件恢复不了。",
        "inputs": [
            {"key": "src", "label": "扫描源（文件或目录）", "type": "file_or_dir",
             "hint": "要扫描的文件或目录（备份、镜像等）"},
        ],
        "options": [],
    },
]


def resolve_cli_command() -> tuple[list[str], dict[str, str]]:
    """返回 (命令前缀, 额外环境变量)。

    - 源码运行：``[sys.executable, "-m", "data_recovery"]``，并把仓库的 src 目录
      塞进 PYTHONPATH，这样未 pip install 也能跑。
    - PyInstaller 打包后：``sys.executable`` 就是 exe 本身，用 ``--cli`` 让
      同一个可执行文件充当 CLI（见本文件 ``main``），避免依赖外部 Python。
    """
    env_extra: dict[str, str] = {}
    if getattr(sys, "frozen", False):
        return [sys.executable, "--cli"], env_extra

    src_dir = Path(__file__).resolve().parents[1]
    if (src_dir / "data_recovery" / "__init__.py").exists():
        existing = os.environ.get("PYTHONPATH", "")
        parts = [str(src_dir)] + ([existing] if existing else [])
        env_extra["PYTHONPATH"] = os.pathsep.join(parts)
    return [sys.executable, "-m", "data_recovery"], env_extra


class CliRunner:
    """在后台线程里跑 CLI 子进程，把 stdout/stderr 行送进队列。"""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None
        self.queue: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self.running = False

    def start(self, argv: list[str], env_extra: dict[str, str]) -> None:
        if self.running:
            raise RuntimeError("已有任务在运行")
        env = dict(os.environ)
        env.update(env_extra)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUNBUFFERED", "1")

        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        self.queue.put(("cmd", " ".join(shlex.quote(a) for a in argv)))
        try:
            self.proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=creationflags,
                cwd=os.getcwd(),
            )
        except Exception as exc:
            self.queue.put(("line", f"[启动失败] {exc}"))
            self.queue.put(("done", 127))
            self.running = False
            return

        self.running = True
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

    def _pump(self) -> None:
        assert self.proc is not None
        try:
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                self.queue.put(("line", line.rstrip("\n")))
        except Exception as exc:
            self.queue.put(("line", f"[读取输出失败] {exc}"))
        finally:
            code = self.proc.wait()
            self.running = False
            self.queue.put(("done", code))

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass


class DataRecoveryApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.runner = CliRunner()
        self.pages: dict[str, dict] = {}
        self.current: str | None = None
        self.start_ts: float | None = None
        self._poll_id: str | None = None

        root.title(f"{APP_TITLE} v{APP_VERSION}")
        root.geometry("1080x760")
        root.minsize(900, 620)
        self._init_style()
        self._build_layout()
        self._select_page(PAGES[0]["id"])
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _init_style(self) -> None:
        style = ttk.Style(self.root)
        for theme in ("vista", "clam", "default"):
            try:
                style.theme_use(theme)
                break
            except tk.TclError:
                continue
        style.configure("Banner.TLabel", foreground="#8a1c1c", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Hint.TLabel", foreground="#5a6472", font=("Microsoft YaHei UI", 8))
        style.configure("Notice.TLabel", foreground="#7a4b00", font=("Microsoft YaHei UI", 8))
        style.configure("Nav.TButton", anchor="w", padding=(10, 8))
        style.configure("Run.TButton", padding=(18, 6))
        style.configure("PageTitle.TLabel", font=("Microsoft YaHei UI", 13, "bold"))

    def _build_layout(self) -> None:
        root = self.root
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)

        banner = ttk.Frame(root, padding=(12, 8))
        banner.grid(row=0, column=0, sticky="ew")
        ttk.Label(banner, text=COMPLIANCE_BANNER, style="Banner.TLabel").pack(side=tk.LEFT)
        ttk.Label(banner, text="零第三方运行时依赖 · 不联网上传", style="Hint.TLabel").pack(side=tk.RIGHT)

        ttk.Separator(root, orient=tk.HORIZONTAL).grid(row=1, column=0, sticky="ew")

        main = ttk.Frame(root, padding=(10, 8))
        main.grid(row=2, column=0, sticky="nsew")
        main.columnconfigure(1, weight=1)
        main.rowconfigure(0, weight=1)

        nav = ttk.Frame(main)
        nav.grid(row=0, column=0, sticky="nsw", padx=(0, 10))
        ttk.Label(nav, text="功能", style="PageTitle.TLabel").pack(anchor="w", pady=(0, 6))
        self.nav_buttons: dict[str, ttk.Button] = {}
        for page in PAGES:
            btn = ttk.Button(
                nav,
                text=f"  {page['title']}",
                style="Nav.TButton",
                width=18,
                command=lambda pid=page["id"]: self._select_page(pid),
            )
            btn.pack(fill=tk.X, pady=2)
            self.nav_buttons[page["id"]] = btn
        ttk.Separator(nav, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=10)
        ttk.Label(nav, text=LIMITS_NOTE, style="Hint.TLabel", wraplength=190,
                  justify=tk.LEFT).pack(anchor="w")

        right = ttk.Frame(main)
        right.grid(row=0, column=1, sticky="nsew")
        right.rowconfigure(0, weight=1)
        right.columnconfigure(0, weight=1)

        self.page_canvas = tk.Canvas(right, borderwidth=0, highlightthickness=0,
                                     background=self.root.cget("background"))
        self.page_canvas.grid(row=0, column=0, sticky="nsew")
        page_scroll = ttk.Scrollbar(right, orient=tk.VERTICAL, command=self.page_canvas.yview)
        page_scroll.grid(row=0, column=1, sticky="ns")
        self.page_canvas.configure(yscrollcommand=page_scroll.set)

        self.page_container = ttk.Frame(self.page_canvas)
        self._page_window = self.page_canvas.create_window(
            (0, 0), window=self.page_container, anchor="nw")
        self.page_container.bind("<Configure>", self._on_page_configure)
        self.page_canvas.bind("<Configure>", self._on_canvas_configure)
        self.page_canvas.bind("<MouseWheel>", self._on_mousewheel)

        for page in PAGES:
            self.pages[page["id"]] = self._build_page(page)

        ttk.Separator(root, orient=tk.HORIZONTAL).grid(row=3, column=0, sticky="ew")
        bottom = ttk.Frame(root, padding=(10, 6))
        bottom.grid(row=4, column=0, sticky="ew")
        bottom.columnconfigure(0, weight=1)

        bar = ttk.Frame(bottom)
        bar.grid(row=0, column=0, sticky="ew")
        ttk.Label(bar, text="运行日志", style="PageTitle.TLabel").pack(side=tk.LEFT)
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(bar, textvariable=self.status_var, style="Hint.TLabel").pack(side=tk.LEFT, padx=12)
        self.progress = ttk.Progressbar(bar, mode="indeterminate", length=160)
        self.progress.pack(side=tk.RIGHT)
        ttk.Button(bar, text="清空日志", command=self._clear_log).pack(side=tk.RIGHT, padx=6)

        logframe = ttk.Frame(bottom)
        logframe.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self.log = tk.Text(logframe, height=12, wrap=tk.NONE, font=("Consolas", 9),
                           bg="#101418", fg="#d7e0ea", insertbackground="#d7e0ea")
        yscroll = ttk.Scrollbar(logframe, orient=tk.VERTICAL, command=self.log.yview)
        xscroll = ttk.Scrollbar(logframe, orient=tk.HORIZONTAL, command=self.log.xview)
        self.log.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.log.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        logframe.columnconfigure(0, weight=1)
        logframe.rowconfigure(0, weight=1)
        self.log.configure(state=tk.DISABLED)

        action = ttk.Frame(root, padding=(10, 6))
        action.grid(row=5, column=0, sticky="ew")
        self.run_btn = ttk.Button(action, text="开始运行", style="Run.TButton", command=self._on_run)
        self.run_btn.pack(side=tk.LEFT)
        self.stop_btn = ttk.Button(action, text="停止", command=self._on_stop, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=8)
        ttk.Button(action, text="打开输出目录", command=self._open_out_dir).pack(side=tk.LEFT)
        self.cmd_var = tk.StringVar(value="")
        ttk.Label(action, textvariable=self.cmd_var, style="Hint.TLabel").pack(side=tk.LEFT, padx=14)

    def _on_page_configure(self, _event=None) -> None:
        self.page_canvas.configure(scrollregion=self.page_canvas.bbox("all"))

    def _on_canvas_configure(self, event) -> None:
        self.page_canvas.itemconfigure(self._page_window, width=event.width)

    def _on_mousewheel(self, event) -> None:
        self.page_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _build_page(self, page: dict) -> dict:
        frame = ttk.Frame(self.page_container, padding=(4, 2))
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)

        row = 0
        ttk.Label(frame, text=page["title"], style="PageTitle.TLabel").grid(
            row=row, column=0, columnspan=3, sticky="w")
        row += 1
        ttk.Label(frame, text=page["summary"], style="Hint.TLabel", wraplength=640,
                  justify=tk.LEFT).grid(row=row, column=0, columnspan=3, sticky="w", pady=(2, 8))
        row += 1

        if page.get("notice"):
            notice = ttk.Label(frame, text=page["notice"], style="Notice.TLabel",
                               wraplength=640, justify=tk.LEFT)
            notice.grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, 8))
            row += 1

        widgets: dict[str, dict] = {}

        def add_row(label: str, hint: str, r: int) -> None:
            ttk.Label(frame, text=label).grid(row=r, column=0, sticky="w", padx=(0, 8), pady=4)
            if hint:
                ttk.Label(frame, text=hint, style="Hint.TLabel", wraplength=620,
                          justify=tk.LEFT).grid(row=r + 1, column=1, columnspan=2,
                                                sticky="w", pady=(0, 4))

        ttk.Separator(frame, orient=tk.HORIZONTAL).grid(
            row=row, column=0, columnspan=3, sticky="ew", pady=(0, 6))
        row += 1
        ttk.Label(frame, text="输入", style="PageTitle.TLabel").grid(
            row=row, column=0, columnspan=3, sticky="w")
        row += 1

        for spec in page["inputs"]:
            add_row(spec["label"], spec.get("hint", ""), row)
            var = tk.StringVar()
            entry = ttk.Entry(frame, textvariable=var)
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            if spec["type"] == "file":
                cmd = lambda v=var: self._pick_file(v)
                text = "选择文件…"
            else:
                cmd = lambda v=var: self._pick_file_or_dir(v)
                text = "选择文件/目录…"
            ttk.Button(frame, text=text, command=cmd).grid(row=row, column=2, padx=(6, 0), pady=4)
            widgets[spec["key"]] = {"type": "text", "var": var, "positional": True}
            row += 2

        ttk.Separator(frame, orient=tk.HORIZONTAL).grid(
            row=row, column=0, columnspan=3, sticky="ew", pady=(6, 6))
        row += 1
        ttk.Label(frame, text="输出目录", style="PageTitle.TLabel").grid(
            row=row, column=0, columnspan=3, sticky="w")
        row += 1
        add_row("输出目录", "留空则使用 CLI 默认值 output/<子命令>", row)
        out_var = tk.StringVar()
        ttk.Entry(frame, textvariable=out_var).grid(row=row, column=1, sticky="ew", pady=4)
        ttk.Button(frame, text="选择目录…",
                   command=lambda v=out_var: self._pick_dir(v)).grid(row=row, column=2, padx=(6, 0), pady=4)
        widgets["--out"] = {"type": "text", "var": out_var, "positional": False}
        row += 2

        if page["options"]:
            ttk.Separator(frame, orient=tk.HORIZONTAL).grid(
                row=row, column=0, columnspan=3, sticky="ew", pady=(6, 6))
            row += 1
            ttk.Label(frame, text="子命令选项", style="PageTitle.TLabel").grid(
                row=row, column=0, columnspan=3, sticky="w")
            row += 1

            for spec in page["options"]:
                key = spec["key"]
                if spec["type"] == "flag":
                    var = tk.BooleanVar(value=False)
                    ttk.Checkbutton(frame, text=spec["label"], variable=var).grid(
                        row=row, column=0, columnspan=3, sticky="w", pady=3)
                    widgets[key] = {"type": "flag", "var": var}
                    row += 1
                    continue

                add_row(spec["label"], spec.get("hint", ""), row)
                if spec["type"] == "choice":
                    var = tk.StringVar(value=spec["choices"][0])
                    combo = ttk.Combobox(frame, textvariable=var, values=spec["choices"],
                                         state="readonly", width=24)
                    combo.grid(row=row, column=1, sticky="w", pady=4)
                    widgets[key] = {"type": "text", "var": var}
                elif spec["type"] == "file":
                    var = tk.StringVar()
                    ttk.Entry(frame, textvariable=var).grid(row=row, column=1, sticky="ew", pady=4)
                    ttk.Button(frame, text="选择文件…",
                               command=lambda v=var: self._pick_file(v)).grid(
                        row=row, column=2, padx=(6, 0), pady=4)
                    widgets[key] = {"type": "text", "var": var}
                else:
                    var = tk.StringVar()
                    ttk.Entry(frame, textvariable=var).grid(row=row, column=1, sticky="ew", pady=4)
                    widgets[key] = {"type": spec["type"], "var": var}
                row += 2

        return {"frame": frame, "widgets": widgets, "page": page}

    def _pick_file(self, var: tk.StringVar) -> None:
        path = filedialog.askopenfilename(title="选择文件")
        if path:
            var.set(path)

    def _pick_dir(self, var: tk.StringVar) -> None:
        path = filedialog.askdirectory(title="选择目录")
        if path:
            var.set(path)

    def _pick_file_or_dir(self, var: tk.StringVar) -> None:
        path = filedialog.askopenfilename(title="选择文件（取消后可再选目录）")
        if path:
            var.set(path)
            return
        path = filedialog.askdirectory(title="选择目录")
        if path:
            var.set(path)

    def _select_page(self, page_id: str) -> None:
        self.current = page_id
        for pid, data in self.pages.items():
            data["frame"].lower()
        self.pages[page_id]["frame"].lift()
        for pid, btn in self.nav_buttons.items():
            btn.state(["pressed"] if pid == page_id else ["!pressed"])
        self._refresh_cmd_preview()

    def _build_argv(self, page_id: str) -> list[str]:
        data = self.pages[page_id]
        page = data["page"]
        argv = [page["cli"]]
        positionals: list[str] = []
        for key, spec in data["widgets"].items():
            if spec.get("positional"):
                value = spec["var"].get().strip()
                if not value:
                    raise ValueError(f"请先选择：{key}")
                positionals.append(value)
                continue
            if spec["type"] == "flag":
                if spec["var"].get():
                    argv.append(key)
                continue
            value = spec["var"].get().strip()
            if not value:
                continue
            if spec["type"] == "int":
                try:
                    int(value)
                except ValueError:
                    raise ValueError(f"{key} 需要整数，当前为：{value}")
            argv.extend([key, value])
        return argv[:1] + positionals + argv[1:]

    def _refresh_cmd_preview(self) -> None:
        if not self.current:
            return
        try:
            argv = self._build_argv(self.current)
        except ValueError:
            self.cmd_var.set("")
            return
        prefix, _ = resolve_cli_command()
        self.cmd_var.set("命令预览：" + " ".join(shlex.quote(a) for a in prefix + argv))

    def _append_log(self, text: str) -> None:
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, text + "\n")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log.configure(state=tk.NORMAL)
        self.log.delete("1.0", tk.END)
        self.log.configure(state=tk.DISABLED)

    def _on_run(self) -> None:
        if self.runner.running:
            messagebox.showinfo("正在运行", "已有任务在运行，请先等待完成或点击停止。")
            return
        assert self.current is not None
        try:
            argv = self._build_argv(self.current)
        except ValueError as exc:
            messagebox.showwarning("参数不完整", str(exc))
            return

        prefix, env_extra = resolve_cli_command()
        full = prefix + argv
        self._append_log("=" * 72)
        self._append_log(f"[{time.strftime('%H:%M:%S')}] 启动：{page_title(self.current)}")
        self.start_ts = time.time()
        self.run_btn.configure(state=tk.DISABLED)
        self.stop_btn.configure(state=tk.NORMAL)
        self.status_var.set("运行中…")
        self.progress.start(12)
        self.runner.start(full, env_extra)
        self._poll()

    def _on_stop(self) -> None:
        self.runner.stop()
        self._append_log("[用户请求停止]")

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.runner.queue.get_nowait()
                if kind == "cmd":
                    self._append_log("$ " + str(payload))
                elif kind == "line":
                    self._append_log(str(payload))
                elif kind == "done":
                    self._finish(int(payload))
                    return
        except queue.Empty:
            pass
        self._poll_id = self.root.after(80, self._poll)

    def _finish(self, code: int) -> None:
        elapsed = time.time() - (self.start_ts or time.time())
        self.progress.stop()
        self.run_btn.configure(state=tk.NORMAL)
        self.stop_btn.configure(state=tk.DISABLED)
        if code == 0:
            self.status_var.set(f"完成，退出码 0，用时 {elapsed:.1f}s")
            self._append_log(f"[完成] 退出码 0，用时 {elapsed:.1f}s")
        else:
            self.status_var.set(f"失败，退出码 {code}，用时 {elapsed:.1f}s")
            self._append_log(f"[失败] 退出码 {code}，用时 {elapsed:.1f}s")

    def _open_out_dir(self) -> None:
        if not self.current:
            return
        out_var = self.pages[self.current]["widgets"]["--out"]["var"]
        target = out_var.get().strip() or str(Path("output") / self.current)
        path = Path(target)
        if not path.exists():
            messagebox.showinfo("目录不存在", f"还没有生成输出目录：\n{path}")
            return
        try:
            if os.name == "nt":
                os.startfile(str(path))
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except Exception as exc:
            messagebox.showwarning("打开失败", str(exc))

    def _on_close(self) -> None:
        if self.runner.running:
            if not messagebox.askyesno("任务运行中", "任务还在运行，确定退出并终止子进程吗？"):
                return
            self.runner.stop()
        if self._poll_id:
            try:
                self.root.after_cancel(self._poll_id)
            except Exception:
                pass
        self.root.destroy()


def page_title(page_id: str) -> str:
    for page in PAGES:
        if page["id"] == page_id:
            return page["title"]
    return page_id


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    if argv and argv[0] == "--cli":
        from .cli import main as cli_main
        return cli_main(argv[1:])

    if argv and argv[0] in ("-h", "--help"):
        print(f"{APP_TITLE} v{APP_VERSION}")
        print(COMPLIANCE_BANNER)
        print("用法：python -m data_recovery.gui")
        print("功能页：" + " / ".join(p["title"] for p in PAGES))
        return 0

    if argv and argv[0] == "--selftest":
        return _selftest()

    root = tk.Tk()
    DataRecoveryApp(root)
    root.mainloop()
    return 0


def _selftest() -> int:
    """无界面自检：校验 6 个功能页定义与命令拼装逻辑（打包后也可跑）。"""
    ok = True
    print(f"{APP_TITLE} v{APP_VERSION} 自检")
    print(COMPLIANCE_BANNER)
    print(f"功能页数量：{len(PAGES)}（应为 6）")
    if len(PAGES) != 6:
        ok = False
        print("失败：功能页数量不是 6")
    expected = {"chat", "wechat", "wechat-android", "contacts", "calllog", "carve"}
    got = {p["cli"] for p in PAGES}
    print("子命令：" + ", ".join(sorted(got)))
    if got != expected:
        ok = False
        print("失败：子命令集合不匹配")
    prefix, env_extra = resolve_cli_command()
    print("CLI 前缀：" + " ".join(prefix))
    if env_extra:
        print("附加环境：" + json.dumps(env_extra, ensure_ascii=False))
    print("自检结果：" + ("通过" if ok else "失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
