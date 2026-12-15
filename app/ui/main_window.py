# -*- coding: utf-8 -*-
"""主窗口。"""
from __future__ import annotations

import os
import re
import time
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from collections import OrderedDict, deque
from tkinter import messagebox, ttk
from typing import Dict, List, Optional

from .. import db
from ..config import load_config, save_config, save_root_resolved
from ..engine import DL_DONE, DL_PROGRESS, DL_START, CollectEngine
from ..eventbus import EventBus
from . import theme
from .dialogs import (AddAuthorDialog, AwemeListDialog, CookieDialog, LinkDialog,
                      SettingsDialog)
from .widgets import (AvatarStore, CoverStore, HoverPreview, LogView, Tooltip, clear_text_metrics,
                     estimate_fit, fit_text, human_count, human_size, human_time, one_line)

CHECK_ON = "\u2611"
CHECK_OFF = "\u2610"
# 博主列表排序方式（第一项是默认值）
SORT_LABELS = ["关注先后", "昵称", "粉丝数", "作品数", "加入时间"]


def _brief(text, n: int = 12) -> str:
    """简介压成一行并截断，用于列表列。"""
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[:n] + "\u2026"


def _rank_text(rank) -> str:
    """关注序号（1 = 最近关注），未知序号显示空。

    列头已经写明是「序号」，值里不再重复 "#"，省出 6px 宽度。
    """
    try:
        n = int(rank or 0)
    except (TypeError, ValueError):
        n = 0
    return str(n) if n > 0 else ""


# 简介里的表情符号：Treeview 用的是系统 UI 字体，彩色 emoji 会渲染成黑色方块或
# 半个字形，宽度也算不准，直接把它们从列表文字里剔掉（提示气泡与详情里保留原样）。
_RE_EMOJI = re.compile(
    "["
    "\U0001F000-\U0001FAFF"   # 表情、符号、旗帜
    "\u2600-\u27BF"            # 晴雨、箭头、勾叉等杂项符号
    "\u2B00-\u2BFF"            # 方向箭头（截图里那种下箭头黑块）
    "\u2190-\u21FF"            # 普通箭头
    "\uFE0F\u200D\u20E3"      # 变体选择符、零宽连接、键帽
    "\u3030\u303D\u3297\u3299"
    "]",
    flags=re.UNICODE)


def _clean_sign(text) -> str:
    """压成一行并去掉 emoji，用于「简介」列（宽度有限，混排会挤成一团）。"""
    t = one_line(text)
    if not t:
        return ""
    t = _RE_EMOJI.sub("", t)
    t = re.sub(r"\s{2,}", " ", t)
    return t.strip(" \u00b7\u30fb|/\\-\u2014,\uFF5C:\uFF1A\u3010\u3011")


class MainWindow(tk.Tk):
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        theme.apply(self, self.cfg.get("theme"))
        theme.on_change(self._on_theme_changed)
        self.title("抖音博主媒体采集器  ·  Douyin Collector")
        self.geometry("1340x860")
        self.minsize(1120, 700)
        self.configure(bg=theme.BG)
        self.bus = EventBus()
        self.engine = CollectEngine(self.bus)
        self.avatars = AvatarStore(28)
        # 列表字体句柄：按像素宽度裁剪文字要用 measure，必须和 Treeview 实际字体一致
        self.fnt_main = tkfont.Font(root=self, font=(theme.FONT, 11))
        self.fnt_fav = tkfont.Font(root=self, font=(theme.FONT, 10))
        self.covers = CoverStore(72, 40)
        self.fav_hover: Dict[str, HoverPreview] = {}
        self._refit_jobs: Dict[str, str] = {}
        self._tips: Dict[str, Tooltip] = {}
        self._pending_events: List = []
        self._sel_dirty = False
        self._filter_job = None
        self._fit_cache: Dict = {}
        self._cw_cache: Dict = {}
        self._sign_job = None
        self._refit_pending = deque()
        self._refit_dirty = False
        self._ui_ready = False           # 窗口进入事件循环后才会便宜地 measure 字体
        self._sign_pending = deque()
        self._row_queue = OrderedDict()
        self._aw_queue = OrderedDict()
        self.fav_trees: Dict[str, ttk.Treeview] = {}
        self.fav_items: Dict[str, Dict[str, Dict]] = {"liked": {}, "collected": {}}
        self.fav_checked: Dict[str, set] = {"liked": set(), "collected": set()}
        self._fav_head: Dict[str, object] = {}
        self._cover_iids: Dict[str, set] = {}
        self._cover_wait: Dict[tuple, str] = {}

        self.authors: Dict[str, Dict] = {}
        self.checked: set = set()
        self._avatar_iids: Dict[str, set] = {}
        self._avatar_wait: Dict[str, str] = {}
        self._avatar_tick = 0
        self.dl_items: Dict[int, Dict] = {}
        self.jobs: Dict[str, Dict] = {}
        self._job_by_uid: Dict[str, str] = {}
        self._task_iid: Dict[int, str] = {}
        self.aweme_rows: int = 0
        self._busy = False
        self._monitoring = False
        self._dl_bytes = 0
        self._paused = False
        self._action_btns: List[ttk.Button] = []

        self._build()
        # 先把窗口画出来再做任何 font.measure：字体在窗口真正 update 之前
        # 每次 measure 要 1.5ms（字体表未初始化），update 之后只要 0.07ms，
        # 406 行简介的裁剪成本从 1.4s 降到 30ms。
        try:
            self.update_idletasks()
        except Exception:
            pass
        self._load_from_db()
        self._load_recent_awemes()
        self._refresh_stats()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(60, self._pump)
        self.after(6000, self._watch_theme)
        self.after(30, self._on_ui_ready)
        self.after(400, lambda: self.engine.call("refresh_login"))
        self.after(600, self._load_fav)
        self.log_view.log("欢迎使用抖音博主媒体采集器。先点右上角「扫码登录」或「导入 Cookie」。", "ok")

    # ================================================================== UI 构建
    def _build(self) -> None:
        self._build_header()

        self.status_bar = tk.Frame(self, bg=theme.PANEL, height=30)
        self.status_bar.pack(fill="x", side="bottom")
        self.status_bar.pack_propagate(False)
        self.lbl_stats = tk.Label(self.status_bar, text="", bg=theme.PANEL, fg=theme.MUTED,
                                  font=(theme.FONT, 9))
        self.lbl_stats.pack(side="left", padx=16)
        self.lbl_rate = tk.Label(self.status_bar, text="", bg=theme.PANEL, fg=theme.MUTED,
                                 font=(theme.FONT, 9))
        self.lbl_rate.pack(side="right", padx=16)

        body = ttk.Frame(self, padding=(14, 12, 14, 10))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=0, minsize=620)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        self._build_left(body)
        self._build_right(body)

    def _build_header(self) -> None:
        head = tk.Frame(self, bg=theme.PANEL, height=64)
        head.pack(fill="x", side="top")
        head.pack_propagate(False)

        brand = tk.Frame(head, bg=theme.PANEL)
        brand.pack(side="left", padx=(20, 0))
        tk.Label(brand, text="\u266a", bg=theme.PANEL, fg=theme.CYAN,
                 font=(theme.FONT, 17, "bold")).pack(side="left", padx=(0, 8))
        tk.Label(brand, text="抖音媒体采集器", bg=theme.PANEL, fg=theme.FG,
                 font=(theme.FONT, 13, "bold")).pack(side="left")

        right = tk.Frame(head, bg=theme.PANEL)
        right.pack(side="right", padx=16)

        ttk.Button(right, text="设置", style="Ghost.TButton",
                   command=self._open_settings).pack(side="right", padx=(6, 0))
        self.btn_theme = ttk.Button(right, text=self._theme_label(), style="Ghost.TButton",
                                    command=self._cycle_theme)
        self.btn_theme.pack(side="right", padx=(6, 0))
        ttk.Button(right, text="导入 Cookie", style="Ghost.TButton",
                   command=self._open_cookie).pack(side="right", padx=(6, 0))
        self.btn_dir = ttk.Button(right, text="\u76ee\u5f55 \u25be", style="Ghost.TButton",
                                  command=self._open_dir_menu, width=8)
        self.btn_dir.pack(side="right", padx=(6, 0))
        ttk.Button(right, text="\u2193 链接下载", style="Ghost.TButton",
                   command=self._open_link).pack(side="right", padx=(6, 0))
        ttk.Button(right, text="扫码登录", style="Accent.TButton",
                   command=self._do_login).pack(side="right", padx=(6, 0))
        ttk.Button(right, text="退出登录", style="Tiny.TButton",
                   command=lambda: self.engine.call("logout")).pack(side="right", padx=(6, 0))

        self.lbl_login = tk.Label(right, text="\u25cf 未登录", bg=theme.PANEL, fg=theme.MUTED,
                                  font=(theme.FONT, 10))
        self.lbl_login.pack(side="right", padx=(0, 14))

    def _build_left(self, parent) -> None:
        left = ttk.Frame(parent, style="Panel.TFrame", padding=(12, 12, 12, 12))
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))

        top = ttk.Frame(left, style="Panel.TFrame")
        top.pack(fill="x")
        ttk.Label(top, text="博主列表", style="Panel.TLabel",
                  font=(theme.FONT, 11, "bold")).pack(side="left")
        ttk.Button(top, text="+ 添加 / 采集", style="Tiny.TButton",
                   command=self._open_add).pack(side="right")
        ttk.Button(top, text="获取关注列表", style="Tiny.TButton",
                   command=self._do_following).pack(side="right", padx=(0, 6))

        srow = ttk.Frame(left, style="Panel.TFrame")
        srow.pack(fill="x", pady=(10, 8))
        self.sort_var = tk.StringVar(value=SORT_LABELS[0])
        self.cmb_sort = ttk.Combobox(srow, textvariable=self.sort_var, values=SORT_LABELS,
                                     state="readonly", width=8)
        self.cmb_sort.pack(side="right", padx=(8, 0))
        self.cmb_sort.bind("<<ComboboxSelected>>", lambda e: self._apply_filter())
        self.search_var = tk.StringVar()
        self._search_ph = "搜索昵称 / 抖音号"
        self._ph_active = False
        self.ent_search = tk.Entry(srow, textvariable=self.search_var, bd=0, relief="flat",
                                   bg=theme.PANEL2, fg=theme.MUTED, insertbackground=theme.FG,
                                   highlightthickness=1, highlightbackground=theme.BORDER,
                                   highlightcolor=theme.ACCENT, font=(theme.FONT, 10))
        self.ent_search.pack(side="left", fill="x", expand=True, ipady=5, ipadx=6)
        self.ent_search.bind("<FocusIn>", self._search_focus_in)
        self.ent_search.bind("<FocusOut>", self._search_focus_out)
        self.search_var.trace_add("write", lambda *a: self._schedule_filter())

        wrap = ttk.Frame(left, style="Panel.TFrame")
        wrap.pack(fill="both", expand=True)
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)

        self.tree = ttk.Treeview(wrap, columns=("sel", "rank", "stat", "sign", "prog", "mon"),
                                 show="tree headings", selectmode="extended")
        self.tree.heading("#0", text="博主", anchor="w")
        self.tree.heading("sel", text="\u2713", command=self._toggle_from_header)
        self.tree.heading("rank", text="序号")
        self.tree.heading("stat", text="粉丝 \u00b7 作品", anchor="e")
        self.tree.heading("sign", text="简介", anchor="w")
        self.tree.heading("prog", text="进度")
        self.tree.heading("mon", text="监控")
        # 列宽按「左栏 560px 也放得下」排：昵称列给足宽度，序号/勾选/进度/监控压到最窄，
        # 「简介」吃掉剩余空间 —— 原来 7 列各占一块，窄窗口下每列都只剩半截字，看着很乱。
        self.tree.column("#0", width=148, minwidth=124, stretch=False)
        self.tree.column("sel", width=26, minwidth=24, stretch=False, anchor="center")
        self.tree.column("rank", width=40, minwidth=36, stretch=False, anchor="center")
        self.tree.column("stat", width=108, minwidth=100, stretch=False, anchor="e")
        self.tree.column("sign", width=124, minwidth=96, stretch=True, anchor="w")
        self.tree.column("prog", width=46, minwidth=42, stretch=False, anchor="center")
        self.tree.column("mon", width=40, minwidth=36, stretch=False, anchor="center")
        self.tree.tag_configure("on", background=theme.ROW_ON)
        self.tree.tag_configure("p_run", foreground=theme.CYAN)
        self.tree.tag_configure("p_ok", foreground=theme.OK)
        self.tree.tag_configure("p_pause", foreground=theme.WARN)
        self.tree.tag_configure("p_bad", foreground=theme.ERR)
        self.tree.tag_configure("p_off", foreground=theme.MUTED)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<Button-3>", self._on_tree_right)
        self.tree.bind("<Double-1>", self._on_tree_double)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        # 列宽变化（拖表头 / 拉窗口）后重新按像素裁剪「简介」，并对超长内容给悬停提示
        self.tree.bind("<Configure>", lambda e: self._schedule_refit("main"), add="+")
        # 拖动列宽的过程中只重算视口内的行（松手后分片补齐），避免整表重排卡住
        self.tree.bind("<B1-Motion>",
                       lambda e: self._schedule_refit("main", 120, True), add="+")
        self.tree.bind("<ButtonRelease-1>", lambda e: self._schedule_refit("main"), add="+")
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.tree.bind(ev, lambda e: self._scroll_refit("main"), add="+")
        self._tips["main"] = Tooltip(self.tree, self._tip_main)
        # 头像悬停放大（头像是 100px 小图，放大到 180 看清脸就够）
        self.hover_author = HoverPreview(
            self.tree,
            lambda iid: str((self.authors.get(iid) or {}).get("avatar") or ""),
            zone=30, size=(180, 180), max_cache=16)

        self.detail_var = tk.StringVar(value="选中博主查看抖音号与简介")
        self.lbl_detail = tk.Label(left, textvariable=self.detail_var, bg=theme.PANEL,
                                   fg=theme.MUTED, font=(theme.FONT, 9), justify="left",
                                   anchor="w", wraplength=560)
        self.lbl_detail.pack(fill="x", pady=(10, 2))

        arow = ttk.Frame(left, style="Panel.TFrame")
        arow.pack(fill="x", pady=(4, 0))
        ttk.Button(arow, text="全选", style="Tiny.TButton",
                   command=lambda: self._set_all(True)).pack(side="left")
        ttk.Button(arow, text="反选", style="Tiny.TButton",
                   command=self._invert_all).pack(side="left", padx=6)
        ttk.Button(arow, text="清空", style="Tiny.TButton",
                   command=lambda: self._set_all(False)).pack(side="left")
        self.lbl_sel = ttk.Label(arow, text="已选 0", style="MutedPanel.TLabel")
        self.lbl_sel.pack(side="right")
        self._search_reset_ph()

    def _build_right(self, parent) -> None:
        right = ttk.Frame(parent)
        right.grid(row=0, column=1, sticky="nsew")

        acts = ttk.Frame(right)
        acts.pack(fill="x", pady=(0, 10))
        self.btn_collect = ttk.Button(acts, text="采集选中", style="Accent.TButton",
                                      command=self._collect_checked)
        self.btn_collect.pack(side="left")
        self.btn_latest = ttk.Button(acts, text="仅最新", style="Ghost.TButton",
                                     command=lambda: self._collect_checked(only_new=True))
        self.btn_latest.pack(side="left", padx=(8, 0))
        self.btn_all = ttk.Button(acts, text="全部博主", style="Ghost.TButton",
                                  command=self._collect_all)
        self.btn_all.pack(side="left", padx=(8, 0))
        self.btn_pause = ttk.Button(acts, text="\u2016 暂停", style="Ghost.TButton",
                                    command=self._toggle_pause)
        self.btn_pause.pack(side="left", padx=(8, 0))
        self.btn_stop = ttk.Button(acts, text="\u25a0 全部停止", style="Ghost.TButton",
                                   command=self._stop)
        self.btn_stop.pack(side="left", padx=(8, 0))
        self.btn_monitor = ttk.Button(acts, text="开启监控", style="Ghost.TButton",
                                      command=self._toggle_monitor)
        self.btn_monitor.pack(side="left", padx=(8, 0))
        self._action_btns = [self.btn_collect, self.btn_latest, self.btn_all,
                             self.btn_monitor]

        self.nb = ttk.Notebook(right)
        self.nb.pack(fill="both", expand=True)

        self.log_view = LogView(self.nb)
        self.nb.add(self.log_view, text="运行日志")

        dlf = ttk.Frame(self.nb, style="Panel.TFrame", padding=(12, 10, 12, 10))
        self.nb.add(dlf, text="下载进度")
        dlf.rowconfigure(1, weight=1)
        dlf.columnconfigure(0, weight=1)
        dbar = ttk.Frame(dlf, style="Panel.TFrame")
        dbar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        ttk.Button(dbar, text="\u25b6 继续", style="Tiny.TButton",
                   command=lambda: self._dl_pause_selected(False)).pack(side="left")
        ttk.Button(dbar, text="\u2016 暂停", style="Tiny.TButton",
                   command=lambda: self._dl_pause_selected(True)).pack(side="left", padx=(6, 0))
        ttk.Button(dbar, text="取消选中", style="Tiny.TButton",
                   command=self._dl_cancel_selected).pack(side="left", padx=(6, 0))
        ttk.Button(dbar, text="续传待下载", style="Tiny.TButton",
                   command=self._download_pending).pack(side="left", padx=(6, 0))
        ttk.Button(dbar, text="清空", style="Tiny.TButton",
                   command=self._dl_clear_done).pack(side="left", padx=(6, 0))
        self.lbl_dl = ttk.Label(dbar, text="", style="MutedPanel.TLabel")
        self.lbl_dl.pack(side="right")
        self.dl_tree = ttk.Treeview(dlf, columns=("pct", "files", "size", "state"),
                                    show="tree headings", selectmode="extended")
        self.dl_tree.heading("#0", text="博主 / 文件")
        self.dl_tree.heading("pct", text="进度")
        self.dl_tree.heading("files", text="文件")
        self.dl_tree.heading("size", text="已下载")
        self.dl_tree.heading("state", text="状态")
        self.dl_tree.column("#0", width=250, minwidth=170, stretch=True)
        self.dl_tree.column("pct", width=58, anchor="center", stretch=False)
        self.dl_tree.column("files", width=74, anchor="center", stretch=False)
        self.dl_tree.column("size", width=104, anchor="e", stretch=False)
        self.dl_tree.column("state", width=76, anchor="center", stretch=False)
        dsb = ttk.Scrollbar(dlf, orient="vertical", command=self.dl_tree.yview)
        self.dl_tree.configure(yscrollcommand=dsb.set)
        self.dl_tree.grid(row=1, column=0, sticky="nsew")
        dsb.grid(row=1, column=1, sticky="ns")
        self.dl_tree.tag_configure("ok", foreground=theme.OK)
        self.dl_tree.tag_configure("err", foreground=theme.ERR)
        self.dl_tree.tag_configure("run", foreground=theme.CYAN)
        self.dl_tree.tag_configure("pause", foreground=theme.WARN)
        self.dl_tree.tag_configure("cancel", foreground=theme.MUTED)
        self.dl_tree.bind("<Double-1>", self._on_dl_double)
        self.dl_tree.bind("<<TreeviewSelect>>", lambda e: self._sync_dl_label())
        self.dl_tree.bind("<Button-3>", self._on_dl_right)

        awf = ttk.Frame(self.nb, style="Panel.TFrame", padding=(12, 10, 12, 10))
        self.nb.add(awf, text="已入库作品")
        awf.rowconfigure(0, weight=1)
        awf.columnconfigure(0, weight=1)
        self.aw_tree = ttk.Treeview(awf, columns=("time", "kind", "n"),
                                    show="tree headings")
        self.aw_tree.heading("#0", text="作品描述")
        self.aw_tree.heading("time", text="发布时间")
        self.aw_tree.heading("kind", text="类型")
        self.aw_tree.heading("n", text="媒体数")
        self.aw_tree.column("#0", width=430, minwidth=200)
        self.aw_tree.column("time", width=140, anchor="center", stretch=False)
        self.aw_tree.column("kind", width=70, anchor="center", stretch=False)
        self.aw_tree.column("n", width=70, anchor="center", stretch=False)
        asb = ttk.Scrollbar(awf, orient="vertical", command=self.aw_tree.yview)
        self.aw_tree.configure(yscrollcommand=asb.set)
        self.aw_tree.grid(row=0, column=0, sticky="nsew")
        asb.grid(row=0, column=1, sticky="ns")
        self.aw_tree.bind("<Double-1>", self._on_aweme_double)

        self.nb.add(self._build_fav(self.nb), text="喜欢 / 收藏")

        prog = ttk.Frame(right)
        prog.pack(fill="x", pady=(10, 0))
        self.pbar = ttk.Progressbar(prog, mode="determinate", maximum=100,
                                    style="Accent.Horizontal.TProgressbar")
        self.pbar.pack(fill="x")
        self.lbl_prog = ttk.Label(prog, text="就绪", style="Muted.TLabel")
        self.lbl_prog.pack(anchor="w", pady=(4, 0))

    # ================================================================== 喜欢 / 收藏
    def _build_fav(self, parent) -> ttk.Frame:
        favf = ttk.Frame(parent, style="Panel.TFrame", padding=(12, 10, 12, 10))
        favf.rowconfigure(1, weight=1)
        favf.columnconfigure(0, weight=1)
        fbar = ttk.Frame(favf, style="Panel.TFrame")
        fbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Button(fbar, text="刷新喜欢", style="Tiny.TButton",
                   command=lambda: self._fav_refresh("liked")).pack(side="left")
        ttk.Button(fbar, text="刷新收藏", style="Tiny.TButton",
                   command=lambda: self._fav_refresh("collected")).pack(side="left", padx=(6, 0))
        ttk.Button(fbar, text="全选", style="Tiny.TButton",
                   command=self._fav_select_all).pack(side="left", padx=(6, 0))
        ttk.Button(fbar, text="清空勾选", style="Tiny.TButton",
                   command=self._fav_clear_sel).pack(side="left", padx=(6, 0))
        self.btn_fav_dl = ttk.Button(fbar, text="下载选中", style="Accent.TButton",
                                     command=self._do_fav_download)
        self.btn_fav_dl.pack(side="left", padx=(6, 0))
        self.lbl_fav = ttk.Label(fbar, text="喜欢 0 · 收藏 0", style="MutedPanel.TLabel")
        self.lbl_fav.pack(side="right")

        self.fav_pane = ttk.PanedWindow(favf, orient="horizontal")
        self.fav_pane.grid(row=1, column=0, sticky="nsew")
        self.fav_pane.add(self._build_fav_col(self.fav_pane, "liked"), weight=1)
        self.fav_pane.add(self._build_fav_col(self.fav_pane, "collected"), weight=1)
        return favf

    def _build_fav_col(self, parent, source: str) -> ttk.Frame:
        title = "我的喜欢" if source == "liked" else "我的收藏"
        wrap = ttk.Frame(parent, style="Panel.TFrame", padding=(4, 6, 6, 2))
        head = ttk.Frame(wrap, style="Panel.TFrame")
        head.pack(fill="x", pady=(0, 4))
        ttk.Label(head, text=title, style="Panel.TLabel",
                  font=(theme.FONT, 10, "bold")).pack(side="left")
        lbl = ttk.Label(head, text="0 条", style="MutedPanel.TLabel")
        lbl.pack(side="right")
        self._fav_head[source] = lbl

        box = ttk.Frame(wrap, style="Panel.TFrame")
        box.pack(fill="both", expand=True)
        tree = ttk.Treeview(box, columns=("sel", "desc", "author"),
                            show="tree headings", selectmode="extended",
                            style="Fav.Treeview")
        tree.heading("#0", text="封面")
        tree.heading("sel", text="\u2713",
                     command=lambda s=source: self._fav_toggle_header(s))
        tree.heading("desc", text="作品")
        tree.heading("author", text="作者")
        # 封面 72x40 + 树列内缩进，列宽必须留出余量，否则缩略图会盖住勾选列
        tree.column("#0", width=94, minwidth=90, stretch=False)
        tree.column("sel", width=28, minwidth=26, anchor="center", stretch=False)
        tree.column("desc", width=130, minwidth=90, anchor="w", stretch=True)
        tree.column("author", width=78, minwidth=66, anchor="w", stretch=False)
        sb = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        tree.tag_configure("queued", foreground=theme.CYAN)
        tree.tag_configure("done", foreground=theme.OK)
        tree.tag_configure("failed", foreground=theme.ERR)
        tree.bind("<Button-1>", lambda e, s=source: self._on_fav_click(s, e))
        tree.bind("<Double-1>", lambda e, s=source: self._on_fav_double(s, e))
        tree.bind("<Button-3>", lambda e, s=source: self._on_fav_right(s, e))
        tree.bind("<Configure>", lambda e, s=source: self._schedule_refit(s), add="+")
        tree.bind("<B1-Motion>",
                  lambda e, s=source: self._schedule_refit(s, 120, True), add="+")
        tree.bind("<ButtonRelease-1>", lambda e, s=source: self._schedule_refit(s), add="+")
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            tree.bind(ev, lambda e, s=source: self._scroll_refit(s), add="+")
        self._tips[source] = Tooltip(tree, lambda e, s=source: self._tip_fav(s, e))
        self.fav_trees[source] = tree
        # 悬停封面列弹大图：和作品列表共用同一套逻辑
        self.fav_hover[source] = HoverPreview(
            tree, lambda iid, s=source: self._fav_cover(s, iid),
            zone=88, max_cache=24)
        self._refit_jobs.pop(source, None)
        return wrap

    def _fav_cover(self, source: str, iid: str) -> str:
        item = (self.fav_items.get(source) or {}).get(iid) or {}
        return str(item.get("cover") or "")

    @staticmethod
    def _fav_date(ts) -> str:
        try:
            t = int(ts or 0)
        except (TypeError, ValueError):
            t = 0
        if t <= 0:
            return ""
        try:
            return time.strftime("%m-%d", time.localtime(t))
        except Exception:
            return ""

    def _fav_values(self, item: Dict, fast: bool = False) -> tuple:
        aid = item.get("aweme_id") or ""
        source = item.get("source") or "liked"
        on = aid in self.fav_checked.get(source, set())
        mark = "\u25a3 " if item.get("kind") == "images" else "\u25b6 "
        body = mark + (one_line(item.get("desc")) or aid)
        author = one_line(item.get("author_name"))
        tree = self.fav_trees.get(source)
        if tree is not None:
            body = self._fit(body, self._cell_px(tree, "desc"), self.fnt_fav, fast=fast)
            author = self._fit(author, self._cell_px(tree, "author"), self.fnt_fav, fast=fast)
        return (CHECK_ON if on else CHECK_OFF, body, author)

    def _load_fav(self) -> None:
        try:
            counts = db.fav_counts()
        except Exception:
            counts = {"liked": 0, "collected": 0}
        for source in ("liked", "collected"):
            tree = self.fav_trees.get(source)
            if tree is None:
                continue
            try:
                rows = db.list_fav(source, limit=400)
            except Exception:
                rows = []
            try:
                tree.delete(*tree.get_children())
            except Exception:
                pass
            self.fav_items[source] = {}
            for r in rows:
                self._fav_insert(source, r, fast=True)
        self._update_fav_label(counts)

    def _fav_insert(self, source: str, row: Dict, fast: bool = False) -> None:
        tree = self.fav_trees.get(source)
        if tree is None:
            return
        aid = str(row.get("aweme_id") or "")
        if not aid:
            return
        store = self.fav_items.setdefault(source, {})
        cur = store.get(aid) or {}
        item = {
            "aweme_id": aid,
            "source": source,
            "sec_uid": row.get("sec_uid") or cur.get("sec_uid") or "",
            "author_name": row.get("author_name") or cur.get("author_name") or "",
            "desc": row.get("desc") or cur.get("desc") or "",
            "cover": row.get("cover") or cur.get("cover") or "",
            "kind": row.get("kind") or cur.get("kind") or "video",
            "create_time": int(row.get("create_time") or cur.get("create_time") or 0),
            "n_media": int(row.get("n_media") or cur.get("n_media") or 0),
            "status": row.get("status") or cur.get("status") or "new",
        }
        store[aid] = item
        status = item["status"]
        tags = (status,) if status in ("queued", "done", "failed") else ()
        text = ""
        vals = self._fav_values(item, fast=fast)
        cover = item["cover"]
        ph = self.covers.get(cover) if cover else None
        if ph is None:
            ph = self.covers.placeholder()
        try:
            if tree.exists(aid):
                tree.item(aid, text=text, values=vals, tags=tags, image=ph or "")
            else:
                tree.insert("", "end", iid=aid, text=text, values=vals,
                            tags=tags, image=ph or "")
        except Exception:
            return
        if cover:
            # 只登记，等这行滚到视口再下载（_load_visible_covers）
            self._cover_wait[(source, aid)] = cover

    def _load_visible_covers(self) -> None:
        """收藏列表同样只下载视口内的封面。"""
        if not self._cover_wait:
            return
        if len(self._cover_wait) > 4000:
            self._cover_wait.clear()
            return
        for source, tree in self.fav_trees.items():
            kids = tree.get_children("")
            n = len(kids)
            if not n:
                continue
            i0, i1 = self._visible_span(tree, n, 8)
            for aid in kids[i0:i1]:
                cover = self._cover_wait.pop((source, aid), None)
                if not cover:
                    continue
                self.covers.request(cover)
                self._cover_iids.setdefault(cover, set()).add((source, aid))

    def _refresh_covers(self) -> None:
        for url, keys in list(self._cover_iids.items()):
            ph = self.covers.get(url)
            if ph is None:
                continue
            rest = set()
            for source, aid in keys:
                tree = self.fav_trees.get(source)
                if tree is None or not tree.exists(aid):
                    continue
                try:
                    tree.item(aid, image=ph)
                except Exception:
                    rest.add((source, aid))
            if rest:
                self._cover_iids[url] = rest
            else:
                self._cover_iids.pop(url, None)

    def _update_fav_label(self, counts: Dict = None) -> None:
        if counts is None:
            try:
                counts = db.fav_counts()
            except Exception:
                counts = {}
        liked = int(counts.get("liked") or 0)
        col = int(counts.get("collected") or 0)
        try:
            self.lbl_fav.configure(text="喜欢 %d · 收藏 %d" % (liked, col))
        except Exception:
            pass
        for source, n in (("liked", liked), ("collected", col)):
            lbl = self._fav_head.get(source)
            if lbl is not None:
                try:
                    lbl.configure(text="%d 条" % n)
                except Exception:
                    pass
        self._update_fav_dl_btn()

    def _fav_sel_count(self) -> int:
        return sum(len(self.fav_checked.get(s) or ()) for s in ("liked", "collected"))

    def _update_fav_dl_btn(self) -> None:
        n = self._fav_sel_count()
        try:
            self.btn_fav_dl.configure(text=("下载选中（%d）" % n) if n else "下载选中")
        except Exception:
            pass

    def _fav_refresh(self, source: str) -> None:
        name = "喜欢" if source == "liked" else "收藏"
        self.log_view.log("开始获取%s列表…" % name, "dim")
        self.lbl_prog.configure(text="正在获取%s列表…" % name)
        self.engine.call("fav", source=source)

    def _fav_toggle(self, source: str, iid: str) -> None:
        item = (self.fav_items.get(source) or {}).get(iid)
        if not item:
            return
        bag = self.fav_checked.setdefault(source, set())
        if iid in bag:
            bag.discard(iid)
        else:
            bag.add(iid)
        tree = self.fav_trees.get(source)
        if tree is not None and tree.exists(iid):
            try:
                tree.set(iid, "sel", CHECK_ON if iid in bag else CHECK_OFF)
            except Exception:
                pass
        self._update_fav_dl_btn()

    @staticmethod
    def _fav_name(source: str) -> str:
        return "喜欢" if source == "liked" else "收藏"

    def _fav_toggle_header(self, source: str) -> None:
        """点表头 ✓ 列：该栏已全选则清空，否则全选。"""
        ids = set((self.fav_items.get(source) or {}).keys())
        tree = self.fav_trees.get(source)
        if tree is None or not ids:
            return
        bag = set(self.fav_checked.get(source) or ())
        off = ids <= bag
        self.fav_checked[source] = set() if off else set(ids)
        mark = CHECK_OFF if off else CHECK_ON
        for iid in ids:
            if tree.exists(iid):
                try:
                    tree.set(iid, "sel", mark)
                except Exception:
                    pass
        self._update_fav_dl_btn()
        self.log_view.log("%s %s %d 条" % (
            "已取消勾选" if off else "已全选", self._fav_name(source), len(ids)), "dim")

    def _fav_select_all(self) -> None:
        total = 0
        for source in ("liked", "collected"):
            ids = set((self.fav_items.get(source) or {}).keys())
            self.fav_checked[source] = ids
            tree = self.fav_trees.get(source)
            if tree is None:
                continue
            for iid in ids:
                if tree.exists(iid):
                    try:
                        tree.set(iid, "sel", CHECK_ON)
                    except Exception:
                        pass
            total += len(ids)
        self._update_fav_dl_btn()
        if total:
            self.log_view.log("已全选喜欢 / 收藏共 %d 条" % total, "dim")
        else:
            self.log_view.log("喜欢 / 收藏列表还没有内容，先点刷新", "warn")

    def _fav_clear_sel(self) -> None:
        for source in ("liked", "collected"):
            self.fav_checked[source] = set()
            tree = self.fav_trees.get(source)
            if tree is None:
                continue
            for iid in tree.get_children():
                try:
                    tree.set(iid, "sel", CHECK_OFF)
                except Exception:
                    pass
        self._update_fav_dl_btn()
        if not self._fav_sel_count():
            self.log_view.log("已取消喜欢 / 收藏的全部勾选", "dim")

    def _do_fav_download(self) -> None:
        payload = []
        for source in ("liked", "collected"):
            ids = [i for i in (self.fav_checked.get(source) or set()) if i]
            if ids:
                payload.append((source, ids))
        if not payload:
            messagebox.showinfo("下载选中", "先在喜欢或收藏列表里勾选要下载的作品。", parent=self)
            return
        total = sum(len(v) for _, v in payload)
        self.log_view.log("开始下载勾选的 %d 个作品…" % total)
        self.lbl_prog.configure(text="正在加入下载队列…")
        for source, ids in payload:
            self.engine.call("fav_download", source=source, ids=ids, all=False)
        try:
            self.nb.select(1)
        except Exception:
            pass

    def _fav_download_one(self, source: str, iid: str) -> None:
        self.engine.call("fav_download", source=source, ids=[iid], all=False)
        self.lbl_prog.configure(text="已加入下载队列")

    def _fav_remove(self, source: str, iid: str) -> None:
        try:
            db.del_fav(source, [iid])
        except Exception as exc:  # noqa: BLE001
            self.log_view.log("从列表移除失败：%s" % exc, "warn")
            return
        (self.fav_items.get(source) or {}).pop(iid, None)
        (self.fav_checked.get(source) or set()).discard(iid)
        tree = self.fav_trees.get(source)
        if tree is not None and tree.exists(iid):
            try:
                tree.delete(iid)
            except Exception:
                pass
        self._update_fav_label()
        self.log_view.log("已从%s列表移除 1 条" % ("喜欢" if source == "liked" else "收藏"), "dim")

    def _open_fav_dir(self, source: str, iid: str) -> None:
        try:
            paths = db.files_of(iid)
        except Exception:
            paths = []
        if not paths:
            self.log_view.log("这条作品还没有下载好的文件", "warn")
            return
        self._reveal(paths[0])

    def _on_fav_click(self, source: str, event):
        tree = self.fav_trees.get(source)
        if tree is None:
            return None
        if tree.identify_column(event.x) != "#1":
            return None
        iid = tree.identify_row(event.y)
        if not iid:
            return None
        self._fav_toggle(source, iid)
        return "break"

    def _on_fav_double(self, source: str, event):
        tree = self.fav_trees.get(source)
        if tree is None:
            return None
        if tree.identify_column(event.x) == "#1":
            return None
        iid = tree.identify_row(event.y)
        if not iid:
            return None
        webbrowser.open("https://www.douyin.com/video/" + iid)
        return "break"

    def _fav_tip(self, source: str, iid: str) -> str:
        item = (self.fav_items.get(source) or {}).get(iid) or {}
        kind = "\u56fe\u96c6 " if item.get("kind") == "images" else "\u89c6\u9891 "
        when = self._fav_date(item.get("create_time"))
        n = int(item.get("n_media") or 0)
        head = kind + (("%dP \u00b7 " % n) if item.get("kind") == "images" and n else "")
        return head + (when + " \u00b7 " if when else "") + (item.get("desc") or "")

    def _on_fav_right(self, source: str, event):
        tree = self.fav_trees.get(source)
        if tree is None:
            return None
        iid = tree.identify_row(event.y)
        if not iid:
            return None
        try:
            tree.selection_set(iid)
        except Exception:
            pass
        item = (self.fav_items.get(source) or {}).get(iid) or {}
        menu = tk.Menu(self, tearoff=0, bg=theme.PANEL, fg=theme.FG,
                       activebackground=theme.ACCENT, activeforeground="#ffffff",
                       bd=0, relief="flat", font=(theme.FONT, 9))
        tip = self._fav_tip(source, iid)
        if tip:
            menu.add_command(label=_brief(tip, 30), state="disabled")
            menu.add_separator()
        menu.add_command(label="下载这个作品",
                         command=lambda: self._fav_download_one(source, iid))
        menu.add_command(label="在浏览器打开作品",
                         command=lambda: webbrowser.open("https://www.douyin.com/video/" + iid))
        if item.get("status") == "done":
            menu.add_command(label="打开文件所在目录",
                             command=lambda: self._open_fav_dir(source, iid))
        menu.add_separator()
        menu.add_command(label="从列表移除",
                         command=lambda: self._fav_remove(source, iid))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass
        return "break"

    def _on_fav_item(self, d: Dict) -> None:
        source = "collected" if str(d.get("source") or "").startswith("col") else "liked"
        n = 0
        for cell in d.get("items") or []:
            self._fav_insert(source, cell)
            n += 1
        if n:
            self._update_fav_label()

    def _on_fav_done(self, d: Dict) -> None:
        if d.get("error") == "not_logged_in":
            self.log_view.log("喜欢 / 收藏需要登录后才能读取，先扫码登录或导入 Cookie", "warn")
            self.lbl_prog.configure(text="未登录，无法读取喜欢 / 收藏")
            return
        if d.get("download"):
            self.lbl_prog.configure(text="已加入下载队列：%d 个文件" % int(d.get("queued") or 0))
            return
        counts = d.get("counts") or {}
        self._update_fav_label(counts)
        src = "喜欢" if str(d.get("source") or "").startswith("lik") else "收藏"
        self.lbl_prog.configure(text="%s列表：本次 %d 条，新增 %d 条" % (
            src, int(d.get("fetched") or 0), int(d.get("added") or 0)))

    def _on_fav_status(self, d: Dict) -> None:
        source = "collected" if str(d.get("source") or "").startswith("col") else "liked"
        status = str(d.get("status") or "")
        tree = self.fav_trees.get(source)
        for aid in d.get("ids") or []:
            aid = str(aid)
            item = (self.fav_items.get(source) or {}).get(aid)
            if not item:
                continue
            item["status"] = status
            if tree is not None and tree.exists(aid):
                try:
                    tree.item(aid, tags=(status,) if status in ("queued", "done", "failed") else ())
                except Exception:
                    pass

    # ================================================================== 数据/渲染
    def _load_from_db(self) -> None:
        try:
            rows = db.list_authors()
        except Exception as exc:  # noqa: BLE001
            self.log_view.log(f"读取数据库失败：{exc}", "error")
            rows = []
        for row in rows:
            uid = row.get("sec_uid")
            if not uid:
                continue
            self.authors[uid] = {
                "sec_uid": uid,
                "nickname": row.get("nickname") or uid[:10],
                "avatar": row.get("avatar") or "",
                "follower_count": row.get("follower_count") or 0,
                "aweme_count": row.get("aweme_count") or 0,
                "unique_id": row.get("unique_id") or "",
                "signature": row.get("signature") or "",
                "monitor": bool(row.get("monitor")),
                "source": row.get("source") or "manual",
                "follow_rank": int(row.get("follow_rank") or 0),
                "added_at": int(row.get("added_at") or 0),
            }
        self._rebuild_tree()
        if rows:
            self.log_view.log(f"已载入 {len(rows)} 个博主")

    def _load_recent_awemes(self) -> None:
        try:
            rows = db.recent_awemes(limit=200)
        except Exception:
            return
        for row in rows:
            aid = row.get("aweme_id")
            if not aid or self.aw_tree.exists(aid):
                continue
            kind = "视频" if row.get("kind") == "video" else "图集"
            self.aw_tree.insert("", "end", iid=aid, text=" " + (row.get("desc") or "-"),
                                values=(human_time(row.get("create_time") or 0), kind,
                                        row.get("n_media") or 0))
        self.aweme_rows = len(self.aw_tree.get_children(""))

    def _search_reset_ph(self) -> None:
        """输入框为空则显示灰色提示文字。"""
        if not (self.search_var.get() or "").strip():
            self._ph_active = True
            self.search_var.set(self._search_ph)
            self.ent_search.configure(fg=theme.MUTED)
            try:
                self.ent_search.icursor(0)
                self.ent_search.selection_clear()
            except Exception:
                pass

    def _search_focus_in(self, _e=None) -> None:
        if self._ph_active:
            self._ph_active = False
            self.search_var.set("")
            self.ent_search.configure(fg=theme.FG)

    def _search_focus_out(self, _e=None) -> None:
        self._search_reset_ph()

    def _search_text(self) -> str:
        return "" if self._ph_active else (self.search_var.get() or "").strip()

    def _match(self, d: Dict) -> bool:
        q = self._search_text().lower()
        if not q:
            return True
        return (q in (d.get("nickname") or "").lower()
                or q in (d.get("unique_id") or "").lower()
                or q in (d.get("sec_uid") or "").lower())

    def _avatar(self, uid: str, url: str, load: bool = False):
        """取某个博主的头像；没下载好时返回 None（由调用方给占位图）。

        load=False 只登记「等这行滚到视口再下载」，插入几百行时不会一次发出
        几百个网络请求（_load_visible_avatars 负责真正触发）。
        """
        if not url:
            return None
        ph = self.avatars.get(url)
        if ph is not None:
            return ph
        if load:
            self._avatar_iids.setdefault(url, set()).add(uid)
            self.avatars.request(url)
        else:
            self._avatar_wait[uid] = url
        return None

    def _load_visible_avatars(self) -> None:
        """只对视口内的行触发头像下载。"""
        if not self._avatar_wait:
            return
        kids = self.tree.get_children("")
        n = len(kids)
        if not n:
            return
        if len(self._avatar_wait) > 6000:       # 长时间运行后的陈旧登记，直接丢弃
            self._avatar_wait.clear()
            return
        i0, i1 = self._visible_span(self.tree, n, 12)
        for iid in kids[i0:i1]:
            url = self._avatar_wait.pop(iid, None)
            if not url or not self.tree.exists(iid):
                continue
            self._avatar_iids.setdefault(url, set()).add(iid)
            self.avatars.request(url)

    def _prog_cell(self, uid: str):
        """左列表「进度」列的 (文字, 颜色 tag)。"""
        jid = self._job_by_uid.get(uid) or ""
        j = self.jobs.get(jid) or {}
        st = str(j.get("state") or "")
        if not st:
            return "", ""
        pct = int(j.get("pct") or 0)
        if st == "done":
            return "\u5b8c\u6210", "p_ok"
        if st == "cancelled":
            return "\u5df2\u53d6\u6d88", "p_off"
        if st == "failed":
            return "\u5931\u8d25", "p_bad"
        if st == "paused":
            return "%d%%" % pct, "p_pause"
        if st in ("collect", "running"):
            return "%d%%" % pct, "p_run"
        return "", ""

    # ---------------------------------------------------------- 列宽自适应 / 悬停提示
    def _cell_px(self, tree, col: str, pad: int = 14) -> int:
        """某个列能放文字的像素宽度（扣掉单元格左右内边距）。"""
        try:
            return max(0, int(tree.column(col, "width")) - pad)
        except Exception:
            return 0

    def _font_cw(self, font):
        """某个字体里「一个汉字 / 一个西文字符」的大致宽度（只量一次）。"""
        key = id(font)
        hit = self._cw_cache.get(key)
        if hit:
            return hit
        try:
            cw = (float(font.measure("\u56fd")), float(font.measure("a")))
        except Exception:
            cw = (13.0, 7.0)
        self._cw_cache[key] = cw
        return cw

    def _fit(self, text, px: int, font, fast: bool = False) -> str:
        """按像素裁剪的缓存版（列表重绘/拖动时同一条文字只算一次）。

        fast=True 走估算（不量字），用于首帧几百行的批量填充；之后由
        可视区精算覆盖。估算结果不进缓存，免得把粗结果一直用下去。
        """
        if not text:
            return ""
        key = (id(font), int(px), text)
        if not fast:
            c = self._fit_cache
            hit = c.get(key)
            if hit is not None:
                return hit
            val = fit_text(text, px, font)
            if len(c) > 4000:
                c.clear()
            c[key] = val
            return val
        # 首帧不做裁剪：Treeview 自己会把超长文字裁在列里，先把字塞进去最快，
        # 等进了事件循环再由 _fill_signs / _refit_fav 逐屏补上省略号。
        return one_line(text)

    def _nick_cell(self, uid: str, d: Dict) -> str:
        """昵称列文字：去 emoji + 按像素裁剪加省略号。

        头像 28px 和行首缩进是固定占用，扣掉之后才是文字宽度；估算裁剪不走
        font.measure，几百行也不会拖慢首帧。
        """
        name = _clean_sign(d.get("nickname")) or uid[:10]
        px = self._cell_px(self.tree, "#0") - 40
        if px <= 0:
            return " " + name
        cj, asc = self._font_cw(self.fnt_main)
        out = estimate_fit(name, px, cj, asc)
        if out.endswith("\u2026"):
            # 别让省略号跟在半个括号 / 顿号后面（"爱丽丝神（…" 看着很难受）
            out = out[:-1].rstrip(" (\u3010[\u300a<\u300c\u300e\u201c\"'·\u3001,:\uff1a") + "\u2026"
        return " " + (out or name[:1])

    def _sign_cell(self, d: Dict) -> str:
        """简介列：去 emoji 后按列宽裁剪（连前导空格一起算，保证不越界）。"""
        txt = _clean_sign(d.get("signature"))
        if not txt:
            return ""
        return self._fit(txt, self._cell_px(self.tree, "sign"), self.fnt_main,
                         fast=not self._ui_ready)

    def _sign_cell_est(self, d: Dict) -> str:
        """不量字的估算版：滚动途中先用它顶上，停手后再换成精确版。"""
        text = _clean_sign(d.get("signature"))
        if not text:
            return ""
        cj, asc = self._font_cw(self.fnt_main)
        return estimate_fit(text, self._cell_px(self.tree, "sign") - 6, cj, asc)

    def _visible_span(self, tree, n: int, pad: int = 32):
        """按 yview 比例估算可见行区间（前后各扩 pad 行做缓冲）。"""
        if n <= 0:
            return 0, 0
        try:
            first, last = tree.yview()
        except Exception:
            return 0, n
        if last - first >= 0.999 and n > 80:
            # 还没布局（或列表整体不到一屏）：yview 恒为 (0,1)，
            # 按控件高度估算真正能看到的行数，别把几百行都当成可见。
            try:
                h = tree.winfo_height()
            except Exception:
                h = 0
            if h > 120:
                vis = max(1, h // 44)
                if vis < n:
                    return 0, min(n, vis + pad)
        i = int(first * n) - pad
        j = int(last * n) + pad + 1
        return max(0, min(i, n - 1)), min(n, j)

    def _scroll_refit(self, kind: str) -> None:
        """滚动时补算新进入视口的行（拖动留下未算的列宽、以及还没算的简介）。"""
        if self._refit_dirty:
            # 只在拖动过后补一次：平时滚动列宽没变，重复 set 纯属浪费。
            self._refit_dirty = False
            self._schedule_refit(kind, 80, True)
        if kind == "main" and self._sign_pending:
            # 滚动途中先用估算顶上（不量字，几乎零成本），
            # 手指停下来 260ms 后再换成精确裁剪，免得一滚一卡。
            self._fill_signs(fast=True)
            if self._sign_job:
                try:
                    self.after_cancel(self._sign_job)
                except Exception:
                    pass
            self._sign_job = self.after(420, self._sign_settle)

    def _schedule_refit(self, kind: str, delay: int = 160, visible_only: bool = False) -> None:
        """列宽变化后合并重排，避免拖动时每一像素都重算。

        visible_only=True 只算视口内的行（拖动过程中用），松手后再全量补齐。
        """
        old = self._refit_jobs.get(kind)
        if old:
            try:
                self.after_cancel(old)
            except Exception:
                pass
        if kind == "main":
            self._refit_jobs[kind] = self.after(
                delay, lambda v=visible_only: self._refit_main(v))
        else:
            self._refit_jobs[kind] = self.after(
                delay, lambda s=kind, v=visible_only: self._refit_fav(s, v))

    def _refit_main(self, visible_only: bool = False) -> None:
        self._refit_jobs.pop("main", None)
        kids = self.tree.get_children("")
        if not kids:
            return
        if visible_only or len(kids) > 60:
            # 只算看得见的行：几百行简介一次量完要一两秒，滚动时再按缓存逐屏补。
            i0, i1 = self._visible_span(self.tree, len(kids), 12)
            kids = kids[i0:i1]
        self._refit_pending.clear()
        self._refit_pending.extend(("main", iid) for iid in kids)
        self._refit_dirty = True
        self._refit_chunk()

    def _refit_fav(self, source: str, visible_only: bool = False) -> None:
        self._refit_jobs.pop(source, None)
        tree = self.fav_trees.get(source)
        if tree is None:
            return
        kids = tree.get_children("")
        if not kids:
            return
        if visible_only or len(kids) > 60:
            i0, i1 = self._visible_span(tree, len(kids), 12)
            kids = kids[i0:i1]
        self._refit_pending.clear()
        self._refit_pending.extend((source, iid) for iid in kids)
        self._refit_dirty = True
        self._refit_chunk()

    def _refit_chunk(self) -> None:
        """分片重排：每片约 8ms，列表几百行也不会把界面顶住。"""
        deadline = time.perf_counter() + 0.008
        q = self._refit_pending
        done = 0
        while q:
            kind, iid = q.popleft()
            if kind == "main":
                d = self.authors.get(iid)
                if d and self.tree.exists(iid):
                    try:
                        self.tree.set(iid, "sign", self._sign_cell(d))
                    except Exception:
                        pass
            else:
                tree = self.fav_trees.get(kind)
                item = (self.fav_items.get(kind) or {}).get(iid)
                if tree is not None and item and tree.exists(iid):
                    try:
                        tree.item(iid, values=self._fav_values(item))
                    except Exception:
                        pass
            done += 1
            if (done & 15) == 0 and time.perf_counter() > deadline:
                break
        if q:
            self.after(12, self._refit_chunk)
        else:
            self._refit_dirty = False

    def _tip_main(self, event):
        """博主列表：简介列被裁掉时提示完整签名。"""
        iid = self.tree.identify_row(event.y)
        if not iid:
            return "", None
        if self.tree.identify_column(event.x) != "#4":
            return "", None
        d = self.authors.get(iid) or {}
        full = _clean_sign(d.get("signature"))
        if not full:
            return "", None
        if self.fnt_main.measure(full) <= self._cell_px(self.tree, "sign"):
            return "", None
        head = one_line(d.get("nickname")) or iid[:10]
        uid = one_line(d.get("unique_id"))
        if uid:
            head += "   " + uid
        # 气泡里给原文（含 emoji），列里才用清洗版
        return head + "\n\n" + one_line(d.get("signature")), iid

    def _tip_fav(self, source: str, event):
        """喜欢 / 收藏：作品标题、作者被裁掉时提示全文。"""
        tree = self.fav_trees.get(source)
        if tree is None:
            return "", None
        iid = tree.identify_row(event.y)
        if not iid:
            return "", None
        item = (self.fav_items.get(source) or {}).get(iid)
        if not item:
            return "", None
        col = tree.identify_column(event.x)
        desc = one_line(item.get("desc"))
        author = one_line(item.get("author_name"))
        if col == "#2":
            if not desc:
                return "", None
            if self.fnt_fav.measure(desc) <= self._cell_px(tree, "desc"):
                return "", None
            return (desc + ("\n\n" + author if author else "")), iid
        if col == "#3":
            if not author or self.fnt_fav.measure(author) <= self._cell_px(tree, "author"):
                return "", None
            return author, iid
        return "", None

    def _sync_row(self, uid: str) -> None:
        d = self.authors.get(uid)
        if not d:
            return
        if not self._match(d):
            if self.tree.exists(uid):
                self.tree.delete(uid)
            return
        checked = uid in self.checked
        ptext, ptag = self._prog_cell(uid)
        vals = (CHECK_ON if checked else CHECK_OFF,
                _rank_text(d.get("follow_rank")),
                human_count(d.get("follower_count")) + "\u00b7" + human_count(d.get("aweme_count")),
                self._sign_cell(d),
                ptext,
                "\u25cf" if d.get("monitor") else "")
        text = self._nick_cell(uid, d)
        tags = (("on",) if checked else ()) + ((ptag,) if ptag else ())
        img = self._avatar(uid, d.get("avatar") or "")
        if self.tree.exists(uid):
            self.tree.item(uid, text=text, values=vals, tags=tags)
            if img is not None:
                self.tree.item(uid, image=img)
        else:
            # 新行先排队，由事件泵每帧批量插入，避免一次涌入上千行卡住界面
            self._row_queue[uid] = (text, vals, img, tags)

    def _sorted_authors(self):
        """按当前排序方式返回 [(sec_uid, 数据), ...]。"""
        key = self.sort_var.get() if hasattr(self, "sort_var") else SORT_LABELS[0]
        items = list(self.authors.items())
        if key == "昵称":
            items.sort(key=lambda kv: ((kv[1].get("nickname") or "").lower(), kv[0]))
        elif key == "粉丝数":
            items.sort(key=lambda kv: (-int(kv[1].get("follower_count") or 0), kv[0]))
        elif key == "作品数":
            items.sort(key=lambda kv: (-int(kv[1].get("aweme_count") or 0), kv[0]))
        elif key == "加入时间":
            items.sort(key=lambda kv: (-int(kv[1].get("added_at") or 0), kv[0]))
        else:
            # 关注先后：有关注序号的排前面，序号小的就是最近关注的
            items.sort(key=lambda kv: (
                0 if int(kv[1].get("follow_rank") or 0) > 0 else 1,
                int(kv[1].get("follow_rank") or 0),
                -int(kv[1].get("added_at") or 0),
                kv[0]))
        return items

    def _flush_rows(self, limit: int = 48) -> None:
        """把排队的新行按限量插入 Treeview。"""
        q = self._row_queue
        if not q:
            return
        for _ in range(min(limit, len(q))):
            try:
                uid, (text, vals, img, tags) = q.popitem(last=False)
            except KeyError:
                return
            try:
                if self.tree.exists(uid):
                    self.tree.item(uid, text=text, values=vals, image=img or "", tags=tags)
                else:
                    self.tree.insert("", "end", iid=uid, text=text, values=vals,
                                     image=img or "", tags=tags)
            except Exception:
                pass

    def _rebuild_tree(self) -> None:
        self._row_queue.clear()
        self._sign_pending.clear()
        # 窗口还没进入事件循环时 measure 一次要 1.5ms（字体表未初始化），
        # 这时先把简介列留空、插入行（3ms），再由 _fill_signs 分片补齐。
        quick = not self._ui_ready
        kids = self.tree.get_children("")
        if kids:
            self.tree.delete(*kids)     # 一次删除比逐个删快很多
        for uid, d in self._sorted_authors():
            if not self._match(d):
                continue
            checked = uid in self.checked
            ptext, ptag = self._prog_cell(uid)
            vals = (CHECK_ON if checked else CHECK_OFF,
                    _rank_text(d.get("follow_rank")),
                    human_count(d.get("follower_count")) + "\u00b7" + human_count(d.get("aweme_count")),
                    "" if quick else self._sign_cell(d),
                    ptext,
                    "\u25cf" if d.get("monitor") else "")
            img = self._avatar(uid, d.get("avatar") or "")
            self.tree.insert("", "end", iid=uid, text=self._nick_cell(uid, d),
                             values=vals, image=img or "",
                             tags=(("on",) if checked else ()) + ((ptag,) if ptag else ()))
            if quick:
                self._sign_pending.append(uid)
        # quick 模式下简介先原样塞进去（Treeview 会自己裁在列里），
        # 等窗口布局完、列宽 stretch 定下来再由 _on_ui_ready 补省略号。
        self._update_sel_label()
        self._update_detail()

    def _on_ui_ready(self) -> None:
        """窗口已经进入事件循环：此后 font.measure 才便宜。

        再等一小会儿，让 <Configure> 把各列的 stretch 宽度定下来，
        否则按构造期那套假列宽裁出来的省略号会偏短。
        """
        self._ui_ready = True
        self.after(180, self._after_ready_fill)

    def _after_ready_fill(self) -> None:
        if self._sign_pending:
            self._fill_signs()
        try:
            self._refit_main(True)
        except Exception:
            pass

    def _sign_settle(self) -> None:
        self._sign_job = None
        self._fill_signs()

    def _fill_signs(self, fast: bool = False) -> None:
        """补齐「简介」列：只算视口内的行，其余等滚动到再算。

        Tk 第一次量某个汉字的宽度要 1ms 左右，400 行简介一次算完要 2 秒；
        只算看得见的 20 来行就只要几十毫秒，滚动时再补。
        """
        q = self._sign_pending
        if not q:
            return
        kids = self.tree.get_children("")
        if not kids:
            self._sign_pending.clear()
            return
        i0, i1 = self._visible_span(self.tree, len(kids), 10)
        visible = set(kids[i0:i1])
        items = list(q)
        rest = deque()
        filled = []
        deadline = time.perf_counter() + 0.012
        n = 0
        for idx, uid in enumerate(items):
            if uid not in visible:
                rest.append(uid)
                continue
            d = self.authors.get(uid)
            if d and self.tree.exists(uid):
                try:
                    self.tree.set(uid, "sign",
                                  self._sign_cell_est(d) if fast else self._sign_cell(d))
                except Exception:
                    pass
            filled.append(uid)
            n += 1
            if (n & 7) == 0 and time.perf_counter() > deadline:
                rest.extend(items[idx + 1:])   # 超时的没算，别丢
                break
        self._sign_pending = rest
        if fast:
            # 估算只是顶一下，这些行还留在待办里，等停手后的精确轮次再刷一遍
            rest.extendleft(reversed(filled))
            return
        if self._sign_pending:
            self.after(16, self._fill_signs)

    def _schedule_filter(self, delay: int = 180) -> None:
        """输入搜索词时合并重建，避免每敲一个字都重刷整张表。"""
        if self._filter_job:
            try:
                self.after_cancel(self._filter_job)
            except Exception:
                pass
        self._filter_job = self.after(delay, self._apply_filter)

    def _apply_filter(self) -> None:
        self._filter_job = None
        self._rebuild_tree()

    def _upsert_author(self, data: Dict, auto_check: bool = True) -> None:
        uid = data.get("sec_uid")
        if not uid:
            return
        cur = self.authors.get(uid)
        is_new = cur is None
        if is_new:
            cur = {"sec_uid": uid, "nickname": "", "avatar": "", "follower_count": 0,
                   "aweme_count": 0, "unique_id": "", "signature": "", "monitor": False,
                   "source": "", "follow_rank": 0, "added_at": int(time.time())}
        for k in ("nickname", "avatar", "follower_count", "aweme_count", "unique_id",
                  "signature", "monitor", "source", "follow_rank"):
            v = data.get(k)
            if v is None:
                continue
            if k == "monitor":
                cur[k] = bool(v)
            elif k == "follow_rank":
                n = int(v or 0)
                if n > 0:
                    cur[k] = n
            elif k in ("follower_count", "aweme_count"):
                cur[k] = int(v or 0)
            else:
                cur[k] = str(v or cur.get(k) or "")
        self.authors[uid] = cur
        if is_new and auto_check:
            self.checked.add(uid)
        self._sync_row(uid)
        self._sel_dirty = True

    def _update_sel_label(self) -> None:
        self._sel_dirty = False
        total = len(self.authors)
        self.lbl_sel.configure(text=f"已选 {len(self.checked)} / {total}")

    def _on_tree_select(self, _e=None) -> None:
        self._update_sel_label()
        self._update_detail()

    def _update_detail(self) -> None:
        """左面板底部：当前选中博主的抖音号 / 粉丝 / 简介。"""
        try:
            sel = self.tree.selection()
        except Exception:
            sel = ()
        if not sel:
            try:
                self.detail_var.set("选中博主查看抖音号与简介")
            except Exception:
                pass
            return
        d = self.authors.get(sel[0]) or {}
        parts = []
        if d.get("nickname"):
            parts.append(str(d.get("nickname")))
        if d.get("unique_id"):
            parts.append("抖音号 " + str(d.get("unique_id")))
        if int(d.get("follower_count") or 0):
            parts.append(human_count(d.get("follower_count")) + " 粉")
        if int(d.get("aweme_count") or 0):
            parts.append(human_count(d.get("aweme_count")) + " 作品")
        head = "  ·  ".join(parts) or "资料未同步"
        sig = " ".join(str(d.get("signature") or "").split())
        if len(sig) > 96:
            sig = sig[:96] + "\u2026"
        try:
            self.detail_var.set(head + "\n简介：" + (sig or "（这位博主没有写简介）"))
        except Exception:
            pass

    def _refresh_stats(self) -> None:
        try:
            st = db.stats()
        except Exception:
            return
        self._update_stats(st)

    def _update_stats(self, st: Dict) -> None:
        txt = (f"博主 {st.get('authors', 0)}   ·   作品 {st.get('awemes', 0)}   ·   "
               f"文件 {st.get('files', 0)}   ·   待下载 {st.get('pending', 0)}")
        self.lbl_stats.configure(text=txt)
        if self._dl_bytes:
            self.lbl_rate.configure(text=f"本次已下载 {human_size(self._dl_bytes)}")

    # ================================================================== 交互
    def _on_tree_click(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid:
            return None
        col = self.tree.identify_column(event.x)
        if col == "#1":
            if iid in self.checked:
                self.checked.discard(iid)
            else:
                self.checked.add(iid)
            self._sync_row(iid)
            self._update_sel_label()
            return "break"
        if col == "#6":
            self._toggle_monitor_author(iid)
            return "break"
        return None

    def _on_tree_right(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        self.tree.selection_set(iid)
        d = self.authors.get(iid) or {}
        m = tk.Menu(self, tearoff=0, bg=theme.PANEL2, fg=theme.FG,
                    activebackground=theme.ACCENT, activeforeground="#ffffff",
                    bd=0, relief="flat", font=(theme.FONT, 9))
        m.add_command(label=("取消监控该博主" if d.get("monitor") else "监控该博主"),
                      command=lambda: self._toggle_monitor_author(iid))
        m.add_command(label="采集该博主全部作品", command=lambda: self._collect_one(iid))
        m.add_command(label="刷新资料", command=lambda: self.engine.call("profile", sec_uid=iid))
        m.add_separator()
        m.add_command(label="勾选", command=lambda: self._set_one(iid, True))
        m.add_command(label="取消勾选", command=lambda: self._set_one(iid, False))
        m.add_separator()
        m.add_command(label="查看作品列表", command=lambda: self._open_aweme_list(iid))
        m.add_command(label="在浏览器打开主页",
                      command=lambda: webbrowser.open(f"https://www.douyin.com/user/{iid}"))
        m.add_command(label="打开该博主保存目录",
                      command=lambda: self._open_author_dir(iid))
        m.add_separator()
        m.add_command(label="从列表移除", command=lambda: self._remove_author(iid))
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def _on_tree_double(self, event):
        """\u53cc\u51fb\u535a\u4e3b\u884c \u2192 \u5f39\u51fa\u4ed6\u7684\u4f5c\u54c1\u5217\u8868\uff0c\u52fe\u9009\u540e\u4e0b\u8f7d\u3002"""
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        self.tree.selection_set(iid)
        self._open_aweme_list(iid)

    def _on_aweme_double(self, event):
        iid = self.aw_tree.identify_row(event.y)
        if iid:
            webbrowser.open(f"https://www.douyin.com/video/{iid}")

    # ---------------------------------------------------------------- 作品列表
    def _open_aweme_list(self, uid: str) -> None:
        """双击 / 右键打开博主作品列表；本地没有就自动去抖音抓一次。"""
        if not uid:
            return
        d = self.authors.get(uid) or {}
        old = getattr(self, "dlg_aw", None)
        try:
            if old is not None and old.winfo_exists():
                old.destroy()
        except Exception:
            pass
        try:
            rows = db.list_awemes(uid)
            counts = db.file_counts(uid)
        except Exception as exc:
            self.log_view.log("读取本地作品失败：%s" % exc, "error")
            rows, counts = [], {}
        dlg = AwemeListDialog(
            self, uid, d.get("nickname") or "", rows,
            done_counts=counts, unique_id=d.get("unique_id") or "",
            on_refresh=lambda s: self.engine.call("aweme_list", sec_uid=s),
            on_download=lambda ids: self.engine.call(
                "download_awemes", ids=list(ids), sec_uid=uid),
            on_open_dir=self._open_author_dir)
        self.dlg_aw = dlg
        self.log_view.log("作品列表：%s（本地 %d 条）" % (
            d.get("nickname") or uid[:10], len(rows)), "dim")
        if not rows:
            self.after(260, dlg._refresh)

    def _awl_alive(self, uid: str = "") -> bool:
        dlg = getattr(self, "dlg_aw", None)
        try:
            if dlg is None or not dlg.winfo_exists():
                return False
        except Exception:
            return False
        return (not uid) or (dlg.sec_uid == uid)

    def _reload_aweme_list(self, uid: str) -> None:
        if not self._awl_alive(uid):
            return
        try:
            dlg = self.dlg_aw
            dlg.set_refreshing(False)
            dlg.set_rows(db.list_awemes(uid), db.file_counts(uid))
            d = self.authors.get(uid) or {}
            try:
                row = db.get_author(uid) or {}
                if row.get("nickname") and not d.get("nickname"):
                    d["nickname"] = row.get("nickname")
            except Exception:
                pass
        except Exception as exc:
            self.log_view.log("刷新作品列表失败：%s" % exc, "error")

    def _set_one(self, uid: str, on: bool) -> None:
        if on:
            self.checked.add(uid)
        else:
            self.checked.discard(uid)
        self._sync_row(uid)
        self._sel_dirty = True

    def _set_all(self, on: bool) -> None:
        if on:
            self.checked = {u for u, d in self.authors.items() if self._match(d)}
        else:
            self.checked.clear()
        self._rebuild_tree()

    def _invert_all(self) -> None:
        visible = {u for u, d in self.authors.items() if self._match(d)}
        self.checked = (self.checked - visible) | (visible - self.checked)
        self._rebuild_tree()

    def _toggle_from_header(self) -> None:
        """点表头 \u2713 \u5217\uff1a\u5df2\u5168\u9009\u5219\u6e05\u7a7a\uff0c\u5426\u5219\u5168\u9009\u3002"""
        visible = {u for u, d in self.authors.items() if self._match(d)}
        if visible and visible <= self.checked:
            self._set_all(False)
        else:
            self._set_all(True)

    def _toggle_monitor_author(self, uid: str) -> None:
        d = self.authors.get(uid)
        if not d:
            return
        on = not bool(d.get("monitor"))
        try:
            db.set_monitor(uid, on)
        except Exception as exc:  # noqa: BLE001
            self.log_view.log(f"设置监控失败：{exc}", "error")
            return
        d["monitor"] = on
        self._sync_row(uid)
        self.log_view.log(f"{'开启' if on else '关闭'}监控：{d.get('nickname')}",
                          "ok" if on else "warn")

    def _remove_author(self, uid: str) -> None:
        d = self.authors.get(uid) or {}
        if not messagebox.askyesno("移除博主",
                                   f"从列表中移除「{d.get('nickname') or uid[:10]}」？\n"
                                   "（已下载的文件不会删除）", parent=self):
            return
        try:
            db.delete_author(uid)
        except Exception:
            pass
        self.authors.pop(uid, None)
        self.checked.discard(uid)
        if self.tree.exists(uid):
            self.tree.delete(uid)
        self._update_sel_label()

    def _open_author_dir(self, uid: str) -> None:
        d = self.authors.get(uid) or {}
        root = save_root_resolved()
        name = (d.get("nickname") or "").strip()
        target = os.path.join(root, name) if name else root
        if not os.path.isdir(target):
            target = root
        self._open_path(target)

    def _open_dir(self) -> None:
        self._open_path(save_root_resolved())

    def _open_dir_menu(self) -> None:
        m = tk.Menu(self, tearoff=0, bg=theme.PANEL, fg=theme.FG,
                    activebackground=theme.ACCENT, activeforeground="#ffffff",
                    bd=0, relief="flat", font=(theme.FONT, 9))
        m.add_command(label="\u6253\u5f00\u4fdd\u5b58\u76ee\u5f55", command=self._open_dir)
        m.add_command(label="\u6574\u7406\u76ee\u5f55\uff08\u4fee\u590d\u5206\u7c7b\u8def\u5f84\uff09",
                      command=self._do_fix_dirs)
        m.add_command(label="\u8f6c\u6362\u56fe\u7247\u683c\u5f0f\uff08\u5df2\u4e0b\u8f7d\uff09",
                      command=self._do_convert_images)
        m.add_separator()
        m.add_command(label="\u6253\u5f00\u6570\u636e\u76ee\u5f55", command=self._open_data_dir)
        x = self.btn_dir.winfo_rootx()
        y = self.btn_dir.winfo_rooty() + self.btn_dir.winfo_height() + 2
        try:
            m.tk_popup(x, y)
        finally:
            m.grab_release()

    def _open_data_dir(self) -> None:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self._open_path(os.path.join(base, "..", "data"))

    def _open_path(self, path: str) -> None:
        try:
            os.makedirs(path, exist_ok=True)
            os.startfile(path)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            self.log_view.log(f"打开目录失败：{exc}", "error")

    # ================================================================== 动作
    def _do_login(self) -> None:
        self.engine.call("login_open", timeout=180)
        self.nb.select(0)
        if self.cfg.get("headless"):
            self.log_view.log("已开启无头模式：本次扫码登录会临时弹出浏览器窗口，"
                              "登录成功后窗口自动关闭、恢复无头采集", "warn")
        else:
            self.log_view.log("已启动浏览器，请在弹出的窗口里扫码登录抖音…", "warn")

    def _open_cookie(self) -> None:
        CookieDialog(self, on_import=lambda raw: self.engine.call("import_cookie", text=raw))

    def _open_add(self) -> None:
        def on_add(items: List[str], collect: bool):
            self.engine.call("add_author", items=items, collect=bool(collect))
            self.log_view.log("已提交 %d 个博主，正在解析%s…" % (
                len(items), "并采集" if collect else ""))
        AddAuthorDialog(self, on_add=on_add)

    def _open_link(self) -> None:
        def on_start(items: List[str], with_login: bool):
            self.engine.call("link", items=items, with_login=with_login)
            self.nb.select(0)
            self.log_view.log("已提交 %d 条链接，开始解析（%s）" % (
                len(items), "登录态" if with_login else "免登录"))
        LinkDialog(self, on_start=on_start)

    def _do_fix_dirs(self) -> None:
        root = save_root_resolved()
        if not messagebox.askyesno(
                "整理目录",
                "将按当前路径模板，把已下载的文件归位到对应博主的目录下，\n"
                "并同步更新数据库里的路径记录（文件名保持不变）。\n\n"
                "目标根目录：%s\n\n继续？" % root, parent=self):
            return
        self.engine.call("fix_dirs")
        self.nb.select(0)
        self.log_view.log("开始整理已下载文件…", "warn")

    def _do_convert_images(self) -> None:
        fmt = str(self.cfg.get("image_format") or "original").lower()
        if fmt in ("original", "raw", "none", ""):
            messagebox.showinfo("图片格式",
                                "当前设置是「原样保存（webp）」。\n"
                                "请先在「设置 → 图片格式」里选 JPG / PNG / WebP，再回来执行转换。",
                                parent=self)
            return
        if not messagebox.askyesno(
                "转换图片格式",
                "将把已下载的图片就地转换为 %s，替换原文件并同步更新数据库路径。\n"
                "图片较多时需要几分钟，期间可以继续采集。\n\n继续？" % fmt.upper(),
                parent=self):
            return
        self.engine.call("convert_images")
        self.nb.select(0)
        self.log_view.log("开始把已下载图片转换为 %s…" % fmt.upper(), "warn")

    def _open_settings(self) -> None:
        SettingsDialog(self, on_save=self._on_settings_saved)

    def _on_settings_saved(self, cfg: Dict) -> None:
        self.cfg = dict(cfg)
        self.engine.reload_config()
        if cfg.get("theme"):
            theme.apply(self, cfg.get("theme"))
            self._sync_theme_btn()
        self.log_view.log("设置已保存并生效", "ok")

    # ================================================================== 主题
    def _theme_label(self) -> str:
        mode = (self.cfg.get("theme") or "auto").lower()
        if mode == "light":
            return "\u2600 浅色"
        if mode == "dark":
            return "\u263e 深色"
        return "\u25d0 跟随系统"

    def _sync_theme_btn(self) -> None:
        try:
            self.btn_theme.configure(text=self._theme_label())
        except Exception:
            pass

    def _cycle_theme(self) -> None:
        order = ["dark", "light", "auto"]
        names = {"dark": "深色", "light": "浅色", "auto": "跟随系统"}
        cur = (self.cfg.get("theme") or "auto").lower()
        nxt = order[(order.index(cur) + 1) % 3] if cur in order else "dark"
        self.cfg["theme"] = nxt
        try:
            save_config(self.cfg)
        except Exception:
            pass
        theme.apply(self, nxt)
        self._sync_theme_btn()
        self.log_view.log(f"外观已切换为「{names[nxt]}」")

    def _on_theme_changed(self) -> None:
        """theme.apply 之后由 theme 回调：重刷不随 style 走的颜色。"""
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return
        try:
            self.configure(bg=theme.BG)
            self.status_bar.configure(bg=theme.PANEL)
            for w in (self.lbl_stats, self.lbl_rate, self.lbl_login):
                w.configure(bg=theme.PANEL)
        except Exception:
            pass
        try:
            self.dl_tree.tag_configure("ok", foreground=theme.OK)
            self.dl_tree.tag_configure("err", foreground=theme.ERR)
            self.dl_tree.tag_configure("run", foreground=theme.CYAN)
            self.dl_tree.tag_configure("pause", foreground=theme.WARN)
            self.dl_tree.tag_configure("cancel", foreground=theme.MUTED)
        except Exception:
            pass
        try:
            self.tree.tag_configure("on", background=theme.ROW_ON)
            self.tree.tag_configure("p_run", foreground=theme.CYAN)
            self.tree.tag_configure("p_ok", foreground=theme.OK)
            self.tree.tag_configure("p_pause", foreground=theme.WARN)
            self.tree.tag_configure("p_bad", foreground=theme.ERR)
            self.tree.tag_configure("p_off", foreground=theme.MUTED)
        except Exception:
            pass
        # 主题里字体/字号若变化，按像素裁剪的缓存必须失效
        try:
            clear_text_metrics()
        except Exception:
            pass
        self._fit_cache.clear()
        try:
            self.lbl_detail.configure(bg=theme.PANEL, fg=theme.MUTED)
        except Exception:
            pass
        for tree in (self.fav_trees or {}).values():
            try:
                tree.tag_configure("queued", foreground=theme.CYAN)
                tree.tag_configure("done", foreground=theme.OK)
                tree.tag_configure("failed", foreground=theme.ERR)
            except Exception:
                pass
        try:
            self.ent_search.configure(bg=theme.PANEL2,
                                      fg=theme.MUTED if self._ph_active else theme.FG,
                                      insertbackground=theme.FG,
                                      highlightbackground=theme.BORDER,
                                      highlightcolor=theme.ACCENT)
        except Exception:
            pass

    def _watch_theme(self) -> None:
        try:
            if (self.cfg.get("theme") or "auto").lower() == "auto":
                if theme.resolve("auto") != theme.current():
                    theme.apply(self, "auto")
                    self._on_theme_changed()
        except Exception:
            pass
        try:
            self.after(6000, self._watch_theme)
        except Exception:
            pass

    def _do_following(self) -> None:
        self.engine.call("following", limit=0)
        self.nb.select(0)

    def _collect_checked(self, only_new: bool = False) -> None:
        uids = [u for u in self.authors if u in self.checked]
        if not uids:
            messagebox.showinfo("提示", "请先在左侧勾选要采集的博主", parent=self)
            return
        self.engine.call("collect", uids=uids, limit=0,
                         first_page_only=bool(only_new), download=True)
        self.nb.select(0)

    def _collect_one(self, uid: str) -> None:
        self.engine.call("collect", uids=[uid], limit=0, first_page_only=False, download=True)
        self.nb.select(0)

    def _collect_all(self) -> None:
        uids = list(self.authors.keys())
        if not uids:
            messagebox.showinfo("提示", "列表里还没有博主", parent=self)
            return
        if not messagebox.askyesno("采集全部",
                                   f"将采集全部 {len(uids)} 个博主的作品，可能耗时较久。继续？",
                                   parent=self):
            return
        self.engine.call("collect", uids=uids, limit=0, first_page_only=False, download=True)
        self.nb.select(0)

    def _download_pending(self) -> None:
        n = self.engine.download_pending()
        self.log_view.log(f"续传：已重新排队 {n} 个文件" if n else "没有待下载的作品",
                          "ok" if n else "warn")
        self.nb.select(1)

    def _toggle_monitor(self) -> None:
        self._monitoring = not self._monitoring
        if self._monitoring:
            mons = [u for u, d in self.authors.items() if d.get("monitor")]
            if not mons:
                self.log_view.log("还没有博主开启监控：右键博主 → 监控该博主", "warn")
        self.engine.set_monitor(self._monitoring)
        self.btn_monitor.configure(text="停止监控" if self._monitoring else "开启监控")

    def _stop(self) -> None:
        """全部停止：采集、排队、正在下载的都取消。"""
        try:
            self.engine.stop_all()
        except Exception as exc:  # noqa: BLE001
            self.log_view.log("\u505c\u6b62\u5931\u8d25\uff1a" + str(exc), "error")
            return
        self._sync_pause_btn()
        if self._busy:
            self._set_busy(False)
        self.log_view.log("\u5df2\u5168\u90e8\u505c\u6b62\u91c7\u96c6\u4e0e\u4e0b\u8f7d", "warn")

    # ================================================================== 事件泵
    def _pump(self) -> None:
        """每帧限时处理事件，超时把剩余留到下一帧，避免一次刷屏冻住界面。"""
        budget = 0.010
        deadline = time.perf_counter() + budget
        try:
            pending = self._pending_events
            drew = 0
            while True:
                if not pending:
                    pending = self.bus.drain(240)
                    if not pending:
                        break
                rest = None
                for i, (kind, payload) in enumerate(pending):
                    try:
                        self._handle(kind, payload)
                    except Exception as exc:  # noqa: BLE001
                        self.log_view.log(f"界面处理 {kind} 出错：{exc}", "error")
                    drew += 1
                    if (drew & 7) == 0 and time.perf_counter() > deadline:
                        rest = pending[i + 1:]
                        break
                pending = rest or []
                if rest:
                    break
            self._pending_events = pending
            if self.avatars.pump(4):
                self._refresh_avatars()
            if self.covers.pump(8):
                self._refresh_covers()
            for hover in self.fav_hover.values():
                try:
                    hover.pump(1)
                except Exception:
                    pass
            if self.hover_author is not None:
                try:
                    self.hover_author.pump(1)
                except Exception:
                    pass
            self._flush_rows(48)
            self._flush_awemes(24)
            self._avatar_tick += 1
            if (self._avatar_tick % 3) == 0:
                self._load_visible_avatars()
                self._load_visible_covers()
            if self._sel_dirty:
                self._sel_dirty = False
                self._update_sel_label()
            if pending and len(pending) > 2000:
                # 积压过多时丢中间，只留最新的一批
                self._pending_events = pending[-500:]
                self.log_view.log("事件积压过多，已丢弃旧事件 %d 条" % (len(pending) - 500), "warn")
        except Exception:
            pass
        try:
            self.after(60, self._pump)
        except Exception:
            pass

    def _refresh_avatars(self) -> None:
        for url, uids in list(self._avatar_iids.items()):
            ph = self.avatars.get(url)
            if ph is None:
                continue
            for uid in list(uids):
                if self.tree.exists(uid):
                    try:
                        self.tree.item(uid, image=ph)
                    except Exception:
                        pass
            self._avatar_iids.pop(url, None)

    def _handle(self, kind: str, d: Dict) -> None:
        if kind == "log":
            self.log_view.log(d.get("text", ""), d.get("level", "info"))
        elif kind == "job_new":
            self._job_new(d)
        elif kind == "job_update":
            self._job_update(d)
        elif kind == "job_done":
            self._job_done(d)
        elif kind == "stats":
            self._update_stats(d)
        elif kind == "busy":
            self._set_busy(True, d.get("label") or "处理中…")
        elif kind == "idle":
            self._set_busy(False)
            if d.get("error"):
                self.log_view.log(f"任务结束（异常）：{d.get('error')}", "error")
        elif kind == "login_state":
            self._on_login_state(d)
        elif kind == "login_wait":
            self.lbl_prog.configure(
                text=f"等待扫码登录… {d.get('elapsed')}s / {d.get('total')}s")
        elif kind == "me":
            nick = d.get("nickname") or "已登录"
            self.lbl_login.configure(text=f"\u25cf {nick}", fg=theme.OK)
        elif kind == "following_item":
            self._upsert_author(d)
        elif kind == "following_done":
            self._on_following_done(d)
        elif kind == "author_update":
            self._upsert_author(d, auto_check=False)
        elif kind == "aweme_new":
            self._add_aweme_row(d)
        elif kind == "aweme_list_done":
            if self._awl_alive(str(d.get("sec_uid") or "")):
                self._reload_aweme_list(str(d.get("sec_uid") or ""))
            err = str(d.get("error") or "")
            if err == "not_logged_in":
                self.log_view.log("刷新作品列表需要登录抖音，请先在右上角「扫码登录」", "warn")
                if self._awl_alive():
                    self.dlg_aw.set_refreshing(False)
            elif err:
                self.log_view.log("刷新作品列表失败：%s" % err, "error")
            else:
                self.lbl_prog.configure(text="作品列表已更新：%d 条（新增 %d）" % (
                    int(d.get("count") or 0), int(d.get("new") or 0)))
        elif kind == "aweme_dl_done":
            self.lbl_prog.configure(text="勾选下载：%d 个作品，入队 %d 个文件%s" % (
                int(d.get("total") or 0), int(d.get("queued") or 0),
                ("，%d 个缺媒体地址" % int(d["missing"])) if d.get("missing") else ""))
        elif kind == "aweme_done":
            if self._awl_alive():
                try:
                    self.dlg_aw.mark_done(str(d.get("aweme_id") or ""))
                except Exception:
                    pass
        elif kind == "collect_progress":
            self._on_collect_progress(d)
        elif kind == "collect_done":
            self.pbar.stop()
            self.pbar.configure(mode="determinate", maximum=100, value=0)
            self.lbl_prog.configure(text="采集结束")
        elif kind == DL_START:
            self._dl_start(d)
        elif kind == DL_PROGRESS:
            self._dl_progress(d)
        elif kind == DL_DONE:
            self._dl_done(d)
        elif kind == "add_progress":
            idx = int(d.get("index") or 0)
            total = max(1, int(d.get("total") or 1))
            try:
                self.pbar.stop()
                self.pbar.configure(mode="determinate", maximum=total, value=idx)
            except Exception:
                pass
            self.lbl_prog.configure(text="解析博主 %d/%d：%s" % (
                idx, total, str(d.get("text") or "")[:40]))
        elif kind == "add_done":
            if d.get("ok"):
                self._rebuild_tree()
                self.lbl_prog.configure(text="已添加 %d 个博主%s" % (
                    len(d.get("sec_uids") or []),
                    "，开始采集" if d.get("collect") else ""))
            else:
                self.log_view.log("添加失败：抖音号 / 链接 / sec_uid 都没能解析成博主", "error")
                self.lbl_prog.configure(text="添加失败")
        elif kind == "link_progress":
            idx = int(d.get("index") or 0)
            total = max(1, int(d.get("total") or 1))
            try:
                self.pbar.stop()
                self.pbar.configure(mode="determinate", maximum=total, value=idx)
            except Exception:
                pass
            self.lbl_prog.configure(text="解析链接 %d/%d：%s" % (
                idx, total, str(d.get("text") or "")[:40]))
        elif kind == "link_done":
            ok = int(d.get("ok") or 0)
            total = int(d.get("total") or 0)
            self.lbl_prog.configure(text="链接解析结束：成功 %d / %d" % (ok, total))
            self.pbar.configure(mode="determinate", maximum=100, value=100 if total else 0)
        elif kind == "fix_progress":
            done = int(d.get("done") or 0)
            total = max(1, int(d.get("total") or 1))
            try:
                self.pbar.stop()
                self.pbar.configure(mode="determinate", maximum=total, value=done)
            except Exception:
                pass
            self.lbl_prog.configure(text="整理目录 %d/%d，已移动 %d" % (
                done, total, int(d.get("moved") or 0)))
        elif kind == "fix_done":
            self.lbl_prog.configure(text="整理完成：移动 %d，失败 %d" % (
                int(d.get("moved") or 0), int(d.get("failed") or 0)))
            self.pbar.configure(mode="determinate", maximum=100, value=100)
        elif kind == "convert_progress":
            done = int(d.get("done") or 0)
            total = max(1, int(d.get("total") or 1))
            try:
                self.pbar.stop()
                self.pbar.configure(mode="determinate", maximum=total, value=done)
            except Exception:
                pass
            self.lbl_prog.configure(text="转换图片 %d/%d：成功 %d，跳过 %d，失败 %d" % (
                done, total, int(d.get("ok") or 0), int(d.get("skip") or 0),
                int(d.get("failed") or 0)))
        elif kind == "convert_done":
            if d.get("empty"):
                self.lbl_prog.configure(text="没有需要转换的图片")
            else:
                self.lbl_prog.configure(text="图片转换完成：成功 %d，跳过 %d，失败 %d（%.1fs）" % (
                    int(d.get("ok") or 0), int(d.get("skip") or 0),
                    int(d.get("failed") or 0), float(d.get("sec") or 0)))
                self.pbar.configure(mode="determinate", maximum=100, value=100)
        elif kind == "fav_item":
            self._on_fav_item(d)
        elif kind == "fav_done":
            self._on_fav_done(d)
        elif kind == "fav_status":
            self._on_fav_status(d)

    def _on_login_state(self, d: Dict) -> None:
        stage = d.get("stage")
        ok = bool(d.get("logged_in"))
        if ok:
            if stage != "whoami":
                self.lbl_login.configure(text="\u25cf 已登录", fg=theme.OK)
                self.engine.call("whoami")
        else:
            self.lbl_login.configure(text="\u25cf 未登录", fg=theme.MUTED)
        if stage == "window_opened":
            self.log_view.log("浏览器已打开，请在窗口内扫码登录")

    def _on_following_done(self, d: Dict) -> None:
        err = d.get("error")
        if err == "not_logged_in":
            self.log_view.log("未登录，请先扫码登录或导入 Cookie", "error")
            messagebox.showwarning("需要登录", "获取关注列表需要登录抖音。\n请点右上角「扫码登录」或「导入 Cookie」。",
                                   parent=self)
            return
        authors = d.get("authors") or []
        if d.get("pruned"):
            keep = {a.get("sec_uid") for a in authors if a.get("sec_uid")}
            for uid, info in list(self.authors.items()):
                if info.get("source") == "following" and uid not in keep:
                    self.authors.pop(uid, None)
                    self.checked.discard(uid)
            self._rebuild_tree()
            self._refresh_stats()
        # 刷新关注列表后默认全选（与日志提示一致）
        for a in authors:
            uid = a.get("sec_uid") if isinstance(a, dict) else getattr(a, "sec_uid", "")
            if uid and uid in self.authors:
                self.checked.add(uid)
                self._sync_row(uid)
        self.log_view.log(f"关注列表同步完成，共 {len(authors)} 个博主（已默认全部勾选）", "ok")
        self._update_sel_label()

    def _add_aweme_row(self, d: Dict) -> None:
        aid = d.get("aweme_id")
        if not aid or aid in self._aw_queue or self.aw_tree.exists(aid):
            return
        kind = "视频" if (d.get("kind") == "video") else "图集"
        # 采集时一行一个事件，先排队再由事件泵每帧批量插到顶部（逐条插入顶部很贵）
        self._aw_queue[aid] = (" " + (d.get("desc") or "-"),
                               (human_time(d.get("create_time") or 0), kind,
                                d.get("n_media") or 0))

    def _flush_awemes(self, limit: int = 24) -> None:
        q = self._aw_queue
        if not q:
            return
        batch = []
        for _ in range(min(limit, len(q))):
            try:
                batch.append(q.popitem(last=False))
            except KeyError:
                break
        for aid, (text, values) in reversed(batch):
            try:
                if self.aw_tree.exists(aid):
                    continue
                self.aw_tree.insert("", 0, iid=aid, text=text, values=values)
                self.aweme_rows += 1
            except Exception:
                pass
        if self.aweme_rows > 800:
            kids = self.aw_tree.get_children("")
            if len(kids) > 800:
                self.aw_tree.delete(*kids[800:])
            self.aweme_rows = len(self.aw_tree.get_children(""))

    def _on_collect_progress(self, d: Dict) -> None:
        total = max(1, int(d.get("total") or 1))
        idx = int(d.get("index") or 0)
        try:
            self.pbar.stop()
            self.pbar.configure(mode="determinate", maximum=total, value=idx)
        except Exception:
            pass
        label = d.get("label") or ""
        extra = ""
        if d.get("new") is not None:
            extra = f"  新增 {d.get('new')} 条 / 排队 {d.get('queued', 0)} 个文件"
        self.lbl_prog.configure(text=f"采集 {idx}/{total}：{label}{extra}")

    # ---------------------------------------------------------------- 下载进度
    def _job_title(self, j: Dict) -> str:
        nick = str(j.get("nickname") or "\u672a\u547d\u540d")
        mode = str(j.get("mode") or "")
        return nick + ("  \u00b7  " + mode if mode else "")

    @staticmethod
    def _kid_task(iid):
        s = str(iid)
        if ":" not in s:
            return None
        try:
            return int(s.split(":", 1)[1])
        except ValueError:
            return None

    def _job_new(self, d: Dict) -> None:
        jid = str(d.get("jid") or "")
        if not jid:
            return
        j = {"jid": jid, "state": "collect", "pct": 0,
             "files_total": 0, "files_done": 0, "files_failed": 0,
             "bytes_done": 0, "bytes_total": 0,
             "awemes_total": 0, "awemes_done": 0}
        j.update({k: d.get(k) for k in ("sec_uid", "nickname", "mode", "state")
                  if d.get(k) is not None})
        self.jobs[jid] = j
        uid = str(j.get("sec_uid") or "")
        if uid:
            self._job_by_uid[uid] = jid
        if self.dl_tree.exists(jid):
            self.dl_tree.item(jid, text=" " + self._job_title(j))
        else:
            self.dl_tree.insert("", 0, iid=jid, text=" " + self._job_title(j),
                                values=("0%", "-", "-", "\u91c7\u96c6\u4e2d"), open=False)
        self._trim_jobs()
        if uid:
            self._sync_row(uid)
        self._sync_dl_label()

    def _trim_jobs(self) -> None:
        kids = self.dl_tree.get_children("")
        if len(kids) <= 60:
            return
        for jid in kids[60:]:
            st = str((self.jobs.get(jid) or {}).get("state") or "")
            if st in ("done", "cancelled", "failed", ""):
                self._drop_job_row(jid)

    def _drop_job_row(self, jid: str) -> None:
        j = self.jobs.get(jid) or {}
        uid = str(j.get("sec_uid") or "")
        if self._job_by_uid.get(uid) == jid:
            self._job_by_uid.pop(uid, None)
        try:
            for kid in list(self.dl_tree.get_children(jid)):
                tid = self._kid_task(kid)
                if tid is not None:
                    self.dl_items.pop(tid, None)
                    self._task_iid.pop(tid, None)
                self.dl_tree.delete(kid)
            if self.dl_tree.exists(jid):
                self.dl_tree.delete(jid)
        except Exception:
            pass
        self.jobs.pop(jid, None)
        if uid:
            self._sync_row(uid)

    def _sync_job_row(self, jid: str) -> None:
        j = self.jobs.get(jid) or {}
        if not j or not self.dl_tree.exists(jid):
            return
        st = str(j.get("state") or "")
        pct = int(j.get("pct") or 0)
        n = int(j.get("files_done") or 0)
        fl = int(j.get("files_failed") or 0)
        t = int(j.get("files_total") or 0)
        at = int(j.get("awemes_total") or 0)
        ad = int(j.get("awemes_done") or 0)
        if t:
            files = "%d / %d" % (min(n + fl, t), t)
        elif at:
            files = "%d / %d \u6761" % (ad, at)
        else:
            files = "-"
        label = {"collect": "\u91c7\u96c6\u4e2d", "running": "\u4e0b\u8f7d\u4e2d",
                 "paused": "\u5df2\u6682\u505c", "cancelled": "\u5df2\u53d6\u6d88",
                 "done": "\u5df2\u5b8c\u6210", "failed": "\u5931\u8d25"}.get(st, st or "-")
        tag = {"done": "ok", "failed": "err", "cancelled": "cancel",
               "paused": "pause", "running": "run", "collect": "run"}.get(st, "")
        try:
            self.dl_tree.item(jid, text=" " + self._job_title(j),
                              values=("%d%%" % pct, files,
                                      human_size(int(j.get("bytes_done") or 0)), label),
                              tags=(tag,) if tag else ())
        except Exception:
            pass

    def _job_update(self, d: Dict) -> None:
        jid = str(d.get("jid") or "")
        j = self.jobs.get(jid)
        if not j:
            return
        for k in ("state", "pct", "files_total", "files_done", "files_failed",
                  "bytes_done", "bytes_total", "awemes_total", "awemes_done", "secs"):
            if d.get(k) is not None:
                j[k] = d.get(k)
        self._sync_job_row(jid)
        uid = str(j.get("sec_uid") or "")
        if uid:
            self._sync_row(uid)
        self._sync_dl_label()
        self._sync_pause_btn()

    def _job_done(self, d: Dict) -> None:
        jid = str(d.get("jid") or "")
        j = self.jobs.get(jid)
        if not j:
            return
        st = str(d.get("state") or j.get("state") or "done")
        j["state"] = st
        if st == "done":
            j["pct"] = 100
        for k in ("files_done", "files_failed"):
            if d.get(k) is not None:
                j[k] = d.get(k)
        self._sync_job_row(jid)
        uid = str(j.get("sec_uid") or "")
        if uid:
            self._sync_row(uid)
        self._sync_dl_label()
        self._sync_pause_btn()

    def _sync_dl_label(self) -> None:
        act = [j for j in self.jobs.values()
               if j.get("state") in ("collect", "running", "paused")]
        if not act:
            txt = ""
        else:
            n = sum(int(j.get("files_done") or 0) for j in act)
            fl = sum(int(j.get("files_failed") or 0) for j in act)
            txt = "\u8fdb\u884c\u4e2d %d \u00b7 \u5b8c\u6210 %d \u00b7 \u5931\u8d25 %d" % (
                len(act), n, fl)
        try:
            self.lbl_dl.configure(text=txt)
        except Exception:
            pass

    def _dl_start(self, d: Dict) -> None:
        try:
            tid = int(d.get("id"))
        except (TypeError, ValueError):
            return
        if tid in self.dl_items:
            return
        jid = str(d.get("jid") or "")
        parent = jid if (jid and self.dl_tree.exists(jid)) else ""
        iid = ("%s:%d" % (parent, tid)) if parent else ("dl%d" % tid)
        self.dl_tree.insert(parent, "end", iid=iid,
                            text="   " + str(d.get("name") or ""),
                            values=("0%", "-", "-", "\u7b49\u5f85"))
        self.dl_items[tid] = {"iid": iid, "total": 0, "done": 0, "path": "",
                              "name": str(d.get("name") or "")}
        self._task_iid[tid] = iid
        if parent:
            kids = self.dl_tree.get_children(parent)
            if len(kids) > 400:
                for kid in kids[400:]:
                    t2 = self._kid_task(kid)
                    if t2 is not None:
                        self.dl_items.pop(t2, None)
                        self._task_iid.pop(t2, None)
                    self.dl_tree.delete(kid)

    def _dl_progress(self, d: Dict) -> None:
        try:
            tid = int(d.get("id"))
        except (TypeError, ValueError):
            return
        st = self.dl_items.get(tid)
        if st is None:
            return
        st["total"] = int(d.get("total") or 0)
        st["done"] = int(d.get("done") or 0)
        pct = int(st["done"] * 100 / st["total"]) if st["total"] else 0
        if st["total"]:
            size = human_size(st["done"]) + " / " + human_size(st["total"])
        else:
            size = human_size(st["done"])
        try:
            self.dl_tree.item(st["iid"], values=("%d%%" % pct, "-", size, "\u4e0b\u8f7d\u4e2d"),
                              tags=("run",))
        except Exception:
            pass

    def _dl_done(self, d: Dict) -> None:
        try:
            tid = int(d.get("id"))
        except (TypeError, ValueError):
            return
        st = self.dl_items.get(tid)
        ok = bool(d.get("ok"))
        cancelled = bool(d.get("cancelled"))
        size = int(d.get("size") or 0)
        self._dl_bytes += size
        if st is not None:
            st["path"] = str(d.get("path") or "")
            if d.get("name"):
                st["name"] = str(d.get("name"))
            if ok:
                vals, tag = ("100%", "-", human_size(size), "\u5b8c\u6210"), "ok"
            elif cancelled:
                vals, tag = ("-", "-", human_size(size), "\u5df2\u53d6\u6d88"), "cancel"
            else:
                vals, tag = ("-", "-", human_size(size), "\u5931\u8d25"), "err"
            try:
                if self.dl_tree.exists(st["iid"]):
                    self.dl_tree.item(st["iid"], values=vals, tags=(tag,))
            except Exception:
                pass
        self.lbl_rate.configure(text="\u672c\u6b21\u5df2\u4e0b\u8f7d " + human_size(self._dl_bytes))

    # ---------------------------------------------------------------- 进度页签操作
    def _selected_jids(self) -> List[str]:
        out: List[str] = []
        for iid in self.dl_tree.selection():
            jid = str(iid).split(":", 1)[0]
            if jid and self.jobs.get(jid) and jid not in out:
                out.append(jid)
        return out

    def _any_paused(self) -> bool:
        return any(j.get("state") == "paused" for j in self.jobs.values())

    def _sync_pause_btn(self) -> None:
        try:
            self.btn_pause.configure(
                text="\u25b6 \u7ee7\u7eed" if self._any_paused() else "\u2016 \u6682\u505c")
        except Exception:
            pass

    def _dl_pause_selected(self, pause: bool) -> None:
        jids = self._selected_jids()
        if jids:
            n = 0
            for jid in jids:
                n += self.engine.pause_jobs(jid, pause)
            self.log_view.log(("\u5df2\u6682\u505c %d \u4e2a\u4efb\u52a1" if pause
                               else "\u5df2\u7ee7\u7eed %d \u4e2a\u4efb\u52a1") % len(jids),
                              "warn" if pause else "ok")
        else:
            n = self.engine.pause_jobs("", pause)
            if not n:
                self.log_view.log("\u6ca1\u6709\u6b63\u5728\u4e0b\u8f7d\u7684\u4efb\u52a1" if pause
                                  else "\u6ca1\u6709\u6682\u505c\u4e2d\u7684\u4efb\u52a1", "warn")
            else:
                self.log_view.log("\u5df2\u6682\u505c\u5168\u90e8\u4e0b\u8f7d" if pause
                                  else "\u5df2\u7ee7\u7eed\u5168\u90e8\u4e0b\u8f7d",
                                  "warn" if pause else "ok")
        self._sync_pause_btn()

    def _toggle_pause(self) -> None:
        pause = not self._any_paused()
        n = self.engine.pause_jobs("", pause)
        self._sync_pause_btn()
        if not n:
            self.log_view.log("\u6ca1\u6709\u6b63\u5728\u4e0b\u8f7d\u7684\u4efb\u52a1\u53ef\u4ee5\u6682\u505c" if pause
                              else "\u6ca1\u6709\u6682\u505c\u4e2d\u7684\u4efb\u52a1", "warn")
        else:
            self.log_view.log("\u5df2\u6682\u505c\u5168\u90e8\u4e0b\u8f7d" if pause
                              else "\u5df2\u7ee7\u7eed\u5168\u90e8\u4e0b\u8f7d",
                              "warn" if pause else "ok")

    def _dl_cancel_selected(self) -> None:
        sel = self.dl_tree.selection()
        if not sel:
            self.log_view.log("\u5148\u5728\u5217\u8868\u91cc\u9009\u4e2d\u8981\u53d6\u6d88\u7684\u4efb\u52a1"
                              "\uff08\u535a\u4e3b\u884c\u53d6\u6d88\u6574\u6279\uff0c\u6587\u4ef6\u884c\u53d6\u6d88\u5355\u4e2a\uff09",
                              "warn")
            return
        jobs_done: List[str] = []
        files = 0
        for iid in sel:
            tid = self._kid_task(iid)
            if tid is None:
                jid = str(iid)
                if self.jobs.get(jid):
                    self.engine.cancel_job(jid)
                    jobs_done.append(jid)
            else:
                self.engine.cancel_task(tid)
                files += 1
        parts = []
        if jobs_done:
            parts.append("\u53d6\u6d88 %d \u4e2a\u4efb\u52a1" % len(jobs_done))
        if files:
            parts.append("\u53d6\u6d88 %d \u4e2a\u6587\u4ef6" % files)
        self.log_view.log(("\u5df2" + "\uff0c".join(parts)) if parts else "\u6ca1\u6709\u53ef\u53d6\u6d88\u7684\u4efb\u52a1",
                          "warn")

    def _dl_clear_done(self) -> None:
        n = 0
        for jid in list(self.dl_tree.get_children("")):
            st = str((self.jobs.get(jid) or {}).get("state") or "")
            if st in ("done", "cancelled", "failed", ""):
                self._drop_job_row(jid)
                n += 1
        self.log_view.log("\u5df2\u6e05\u7a7a %d \u6761\u5df2\u7ed3\u675f\u8bb0\u5f55" % n, "dim")
        self._sync_dl_label()

    def _on_dl_double(self, event):
        iid = self.dl_tree.identify_row(event.y)
        if not iid:
            return
        tid = self._kid_task(iid)
        if tid is None:
            try:
                self.dl_tree.item(iid, open=not bool(self.dl_tree.item(iid, "open")))
            except Exception:
                pass
            return
        st = self.dl_items.get(tid) or {}
        self._reveal(st.get("path") or "")

    def _reveal(self, path: str) -> None:
        if not path or not os.path.exists(path):
            self.log_view.log("\u627e\u4e0d\u5230\u6587\u4ef6\uff1a" + (path or "\uff08\u5c1a\u672a\u843d\u76d8\uff09"),
                              "warn")
            return
        try:
            import subprocess
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        except Exception as exc:  # noqa: BLE001
            self.log_view.log("\u6253\u5f00\u6587\u4ef6\u4f4d\u7f6e\u5931\u8d25\uff1a" + str(exc), "error")

    def _on_dl_right(self, event):
        iid = self.dl_tree.identify_row(event.y)
        if not iid:
            return
        self.dl_tree.selection_set(iid)
        tid = self._kid_task(iid)
        m = tk.Menu(self, tearoff=0, bg=theme.PANEL2, fg=theme.FG,
                    activebackground=theme.ACCENT, activeforeground="#ffffff",
                    bd=0, relief="flat", font=(theme.FONT, 9))
        if tid is None:
            jid = str(iid)
            j = self.jobs.get(jid) or {}
            paused = (j.get("state") == "paused")
            m.add_command(label=("\u7ee7\u7eed\u8be5\u4efb\u52a1" if paused else "\u6682\u505c\u8be5\u4efb\u52a1"),
                          command=lambda: self._pause_job(jid, not paused))
            m.add_command(label="\u53d6\u6d88\u8be5\u4efb\u52a1", command=lambda: self._cancel_job_ui(jid))
            uid = str(j.get("sec_uid") or "")
            if uid:
                m.add_separator()
                m.add_command(label="\u6253\u5f00\u8be5\u535a\u4e3b\u4e3b\u9875",
                              command=lambda: webbrowser.open("https://www.douyin.com/user/" + uid))
                m.add_command(label="\u6253\u5f00\u8be5\u535a\u4e3b\u4fdd\u5b58\u76ee\u5f55",
                              command=lambda: self._open_author_dir(uid))
        else:
            st = self.dl_items.get(tid) or {}
            m.add_command(label="\u53d6\u6d88\u8fd9\u4e2a\u6587\u4ef6",
                          command=lambda: self.engine.cancel_task(tid))
            m.add_command(label="\u6253\u5f00\u6587\u4ef6\u4f4d\u7f6e",
                          command=lambda: self._reveal(st.get("path") or ""))
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def _pause_job(self, jid: str, pause: bool) -> None:
        n = self.engine.pause_jobs(jid, pause)
        self.log_view.log(("\u5df2\u6682\u505c\u4efb\u52a1" if pause else "\u5df2\u7ee7\u7eed\u4efb\u52a1") if n
                          else "\u8be5\u4efb\u52a1\u5df2\u7ed3\u675f", "warn" if pause else "ok")
        self._sync_pause_btn()

    def _cancel_job_ui(self, jid: str) -> None:
        j = self.jobs.get(jid) or {}
        self.engine.cancel_job(jid)
        self.log_view.log("\u5df2\u53d6\u6d88\u4efb\u52a1\uff1a" + str(j.get("nickname") or ""), "warn")

    # ================================================================== 状态
    def _set_busy(self, on: bool, label: str = "") -> None:
        self._busy = on
        state = "disabled" if on else "normal"
        for b in self._action_btns:
            try:
                b.configure(state=state)
            except Exception:
                pass
        try:
            if on:
                self.pbar.configure(mode="indeterminate")
                self.pbar.start(14)
                if label:
                    self.lbl_prog.configure(text=label)
            else:
                self.pbar.stop()
                self.pbar.configure(mode="determinate", maximum=100, value=0)
                self.lbl_prog.configure(text="就绪")
        except Exception:
            pass

    # ================================================================== 关闭
    def _on_close(self) -> None:
        if self._busy:
            if not messagebox.askyesno("退出", "当前有任务在运行，确定退出？", parent=self):
                return
        try:
            self.engine.set_monitor(False)
        except Exception:
            pass
        try:
            self.engine.stop_all()
        except Exception:
            pass
        try:
            self.engine.shutdown()
        except Exception:
            pass
        try:
            self.avatars.shutdown()
        except Exception:
            pass
        for hover in list(self.fav_hover.values()):
            try:
                hover.destroy()
            except Exception:
                pass
        self.fav_hover.clear()
        if self.hover_author is not None:
            try:
                self.hover_author.destroy()
            except Exception:
                pass
            self.hover_author = None
        try:
            self.covers.shutdown()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


def run() -> None:
    app = MainWindow()
    app.mainloop()
