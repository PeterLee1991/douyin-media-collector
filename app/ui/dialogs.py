# -*- coding: utf-8 -*-
"""对话框：设置 / Cookie 导入 / 添加博主。"""
from __future__ import annotations

import os
import time
import webbrowser
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable, Dict, List, Optional

from .. import imagefmt, paths
from ..config import DEFAULT_CONFIG, load_config, save_config
from . import theme
from .widgets import CoverStore, HoverPreview, ScrollArea


def _center(win: tk.Toplevel, w: int, h: int) -> None:
    win.update_idletasks()
    sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
    x = max(0, (sw - w) // 2)
    y = max(0, (sh - h) // 3)
    win.geometry(f"{w}x{h}+{x}+{y}")


def _abs_under(root: str, path: str) -> str:
    """把 paths.preview 返回的示例根目录前缀换成真实根目录。"""
    rel = str(path or "")
    pre_root = str(paths.PREVIEW_ROOT)
    for pre in (pre_root, pre_root.replace("\\", "/")):
        if rel.startswith(pre):
            rel = rel[len(pre):]
            break
    rel = rel.lstrip("\\/")
    base = str(root or "").rstrip("\\/")
    return (base + "\\" + rel) if rel else base


class BaseDialog(tk.Toplevel):
    def __init__(self, master, title: str, w: int = 640, h: int = 520):
        super().__init__(master)
        self.title(title)
        self.configure(bg=theme.BG)
        self.transient(master)
        self.resizable(True, True)
        # 屏幕装不下时按可用高度收缩，避免下半截被截在屏幕外
        sh = self.winfo_screenheight()
        sw = self.winfo_screenwidth()
        h = max(420, min(h, sh - 140))
        w = max(380, min(w, sw - 80))
        self.win_w, self.win_h = w, h
        self.minsize(min(420, w), min(300, h))
        _center(self, w, h)
        self.result = None
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(60, self._grab)

    def _grab(self):
        try:
            self.grab_set()
            self.focus_force()
        except Exception:
            pass

    def _on_close(self):
        try:
            self.grab_release()
        except Exception:
            pass
        self.destroy()

    def _footer(self, parent, ok_text: str = "保存") -> ttk.Frame:
        bar = ttk.Frame(parent)
        bar.pack(fill="x", side="bottom", pady=(10, 0))
        ttk.Button(bar, text="取消", style="Ghost.TButton", command=self._on_close).pack(side="right", padx=(8, 0))
        ttk.Button(bar, text=ok_text, style="Accent.TButton", command=self._ok).pack(side="right")
        return bar

    def _ok(self):
        self._on_close()


class SettingsDialog(BaseDialog):
    def __init__(self, master, on_save: Callable[[Dict], None] = None):
        super().__init__(master, "设置", 780, 980)
        self.cfg = load_config()
        self.on_save = on_save
        self.vars: Dict[str, tk.Variable] = {}

        wrap = ttk.Frame(self)
        wrap.pack(fill="both", expand=True)
        head = ttk.Frame(wrap, padding=(24, 14, 24, 4))
        head.pack(fill="x")
        self._head = head
        ttk.Label(head, text="设置", style="H1.TLabel").pack(anchor="w")
        ttk.Label(head, text="修改后立即生效，采集与下载会读取新配置。",
                  style="Muted.TLabel").pack(anchor="w", pady=(2, 0))

        # 底部按钮条先 pack 到底部：窗口再矮也固定可见，不参与滚动
        foot = ttk.Frame(wrap, padding=(24, 4, 24, 10))
        foot.pack(side="bottom", fill="x")
        self._foot = foot
        self._footer(foot, "保存")

        self.scroll = ScrollArea(wrap, on_width=self._on_scroll_width)
        self.scroll.pack(fill="both", expand=True)

        body = ttk.Frame(self.scroll.inner, padding=(24, 4, 24, 8))
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        row = 0

        # 存储根目录
        ttk.Label(body, text="存储根目录").grid(row=row, column=0, sticky="w", pady=3)
        box = ttk.Frame(body)
        box.grid(row=row, column=1, sticky="ew", pady=6)
        box.columnconfigure(0, weight=1)
        self.vars["save_root"] = tk.StringVar(value=self.cfg.get("save_root", ""))
        ttk.Entry(box, textvariable=self.vars["save_root"]).grid(row=0, column=0, sticky="ew")
        ttk.Button(box, text="浏览", style="Tiny.TButton",
                   command=self._pick_dir).grid(row=0, column=1, padx=(8, 0))
        self.vars["save_root"].trace_add("write", lambda *a: self._update_preview())
        row += 1

        # 目录结构（预设 + 自定义模板）
        ttk.Label(body, text="目录结构").grid(row=row, column=0, sticky="w", pady=6)
        frow = ttk.Frame(body)
        frow.grid(row=row, column=1, sticky="ew", pady=6)
        frow.columnconfigure(0, weight=1)
        self.cb_preset = ttk.Combobox(frow, state="readonly",
                                      values=[p[0] for p in paths.PRESETS] + ["自定义"])
        self.cb_preset.grid(row=0, column=0, sticky="ew")
        self.cb_preset.bind("<<ComboboxSelected>>", self._on_preset)
        ttk.Button(frow, text="恢复默认", style="Tiny.TButton",
                   command=self._reset_template).grid(row=0, column=1, padx=(8, 0))
        row += 1

        ttk.Label(body, text="格式模板").grid(row=row, column=0, sticky="w", pady=(0, 3))
        self.vars["path_template"] = tk.StringVar(
            value=self.cfg.get("path_template", paths.DEFAULT_TEMPLATE))
        ent = ttk.Entry(body, textvariable=self.vars["path_template"])
        ent.grid(row=row, column=1, sticky="ew", pady=(0, 6))
        self.vars["path_template"].trace_add("write", lambda *a: self._update_preview())
        row += 1

        ttk.Label(body, text="保存预览").grid(row=row, column=0, sticky="nw", pady=(0, 6))
        pb = ttk.Frame(body)
        pb.grid(row=row, column=1, sticky="ew", pady=(0, 2))
        pb.columnconfigure(0, weight=1)
        self.preview_var = tk.StringVar()
        self.lbl_preview = ttk.Label(pb, textvariable=self.preview_var, style="Muted.TLabel",
                                     justify="left", wraplength=516, font=(theme.FONT, 8))
        self.lbl_preview.grid(row=0, column=0, sticky="w")
        self.hint_var = tk.StringVar()
        self.lbl_hint = ttk.Label(pb, textvariable=self.hint_var, style="Muted.TLabel",
                                  justify="left")
        self.lbl_hint.grid(row=1, column=0, sticky="w", pady=(4, 0))
        row += 1

        ttk.Label(body, text="可用变量").grid(row=row, column=0, sticky="nw", pady=(0, 6))
        self.lbl_vars = ttk.Label(body, text=" / ".join(paths.TEMPLATE_VARS), style="Muted.TLabel",
                                  wraplength=516, justify="left", font=(theme.FONT, 8))
        self.lbl_vars.grid(row=row, column=1, sticky="w", pady=(0, 10))
        row += 1

        # 清晰度
        ttk.Label(body, text="视频清晰度").grid(row=row, column=0, sticky="w", pady=6)
        self.vars["video_quality"] = tk.StringVar(value=self.cfg.get("video_quality", "auto"))
        qbox = ttk.Frame(body)
        qbox.grid(row=row, column=1, sticky="w", pady=6)
        for text, val in (("自动（分辨率优先）", "auto"), ("码率优先", "bitrate"), ("优先 H.264", "h264")):
            ttk.Radiobutton(qbox, text=text, value=val, variable=self.vars["video_quality"]).pack(side="left", padx=(0, 14))
        row += 1

        # 图片格式
        ttk.Label(body, text="图片格式").grid(row=row, column=0, sticky="w", pady=6)
        self.vars["image_format"] = tk.StringVar(
            value=str(self.cfg.get("image_format") or DEFAULT_CONFIG["image_format"]))
        ibox = ttk.Frame(body)
        ibox.grid(row=row, column=1, sticky="w", pady=6)
        for text, val in (("原样（webp）", "original"), ("JPG（推荐）", "jpg"),
                          ("PNG（无损）", "png"), ("WebP", "webp")):
            ttk.Radiobutton(ibox, text=text, value=val,
                            variable=self.vars["image_format"],
                            command=self._update_preview).pack(side="left", padx=(0, 12))
        row += 1
        ttk.Label(body, text="视频始终保存为原始 mp4；JPG 会把透明区域铺成白底。",
                  style="Muted.TLabel", font=(theme.FONT, 8)).grid(
            row=row, column=1, sticky="w", pady=(0, 4))
        row += 1

        # 喜欢 / 收藏下载
        ttk.Label(body, text="喜欢 / 收藏下载").grid(row=row, column=0, sticky="nw", pady=(12, 4))
        fv = ttk.Frame(body)
        fv.grid(row=row, column=1, sticky="ew", pady=(12, 4))
        fv.columnconfigure(2, weight=1)
        self.vars["fav_own_folder"] = tk.BooleanVar(
            value=bool(self.cfg.get("fav_own_folder", True)))
        ttk.Checkbutton(fv, text="在存储根目录下按来源建「喜欢」「收藏」文件夹",
                        variable=self.vars["fav_own_folder"],
                        command=self._update_fav_preview).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(fv, text="分类方式").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self._rev_layout = {v: n for n, v in paths.FAV_LAYOUTS}
        self.fav_layout_var = tk.StringVar(
            value=self._rev_layout.get(str(self.cfg.get("fav_layout") or "author_time"), "博主 + 时间"))
        self.cb_fav_layout = ttk.Combobox(fv, state="readonly", width=18,
                                          textvariable=self.fav_layout_var,
                                          values=[n for n, _ in paths.FAV_LAYOUTS])
        self.cb_fav_layout.grid(row=1, column=1, sticky="w", pady=(6, 0), padx=(10, 0))
        self.cb_fav_layout.bind("<<ComboboxSelected>>", lambda *a: self._update_fav_preview())
        self.lbl_fav = ttk.Label(fv, text="", style="Muted.TLabel", justify="left",
                                 wraplength=500, font=(theme.FONT, 8))
        self.lbl_fav.grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))
        row += 1

        # 外观
        ttk.Label(body, text="外观主题").grid(row=row, column=0, sticky="w", pady=6)
        self.vars["theme"] = tk.StringVar(value=self.cfg.get("theme", "auto"))
        tbox = ttk.Frame(body)
        tbox.grid(row=row, column=1, sticky="w", pady=6)
        for text, val in (("深色", "dark"), ("浅色", "light"), ("跟随系统", "auto")):
            ttk.Radiobutton(tbox, text=text, value=val,
                            variable=self.vars["theme"]).pack(side="left", padx=(0, 14))
        row += 1

        # 数值项
        nums = [
            ("下载线程", "download_threads", 1, 16),
            ("监控间隔（分钟）", "monitor_interval_min", 1, 1440),
            ("单次每博主上限（0=不限）", "max_items_per_run", 0, 100000),
            ("滚动等待（毫秒）", "scroll_pause_ms", 400, 8000),
        ]
        for label, key, lo, hi in nums:
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", pady=6)
            self.vars[key] = tk.StringVar(value=str(self.cfg.get(key, DEFAULT_CONFIG[key])))
            sp = ttk.Spinbox(body, from_=lo, to=hi, textvariable=self.vars[key], width=10)
            sp.grid(row=row, column=1, sticky="w", pady=6)
            row += 1

        # 浏览器
        ttk.Label(body, text="浏览器内核").grid(row=row, column=0, sticky="w", pady=6)
        self.vars["browser_channel"] = tk.StringVar(value=self.cfg.get("browser_channel", "chrome"))
        ttk.Combobox(body, textvariable=self.vars["browser_channel"],
                     values=["chrome", "msedge", "chromium"], state="readonly",
                     width=14).grid(row=row, column=1, sticky="w", pady=6)
        row += 1

        # 开关
        self.vars["save_cover"] = tk.BooleanVar(value=bool(self.cfg.get("save_cover")))
        self.vars["save_meta"] = tk.BooleanVar(value=bool(self.cfg.get("save_meta", True)))
        self.vars["skip_existing"] = tk.BooleanVar(value=bool(self.cfg.get("skip_existing", True)))
        self.vars["headless"] = tk.BooleanVar(value=bool(self.cfg.get("headless")))
        self.vars["auto_open_folder"] = tk.BooleanVar(value=bool(self.cfg.get("auto_open_folder")))
        sw = ttk.Frame(body)
        sw.grid(row=row, column=0, columnspan=2, sticky="w", pady=(6, 0))
        for text, key in (("保存封面", "save_cover"), ("保存作品信息(.json/.txt)", "save_meta"),
                          ("跳过已下载文件", "skip_existing"),
                          ("无头模式（采集时不显示浏览器窗口；扫码登录会临时显示）", "headless"),
                          ("完成后打开文件夹", "auto_open_folder")):
            ttk.Checkbutton(sw, text=text, variable=self.vars[key]).pack(anchor="w", pady=1)

        self._wrap_labels = [self.lbl_preview, self.lbl_vars, self.lbl_fav]
        self._update_preview()
        self.scroll.bind_wheel()
        self.scroll.bind_keys()
        self.scroll.scroll_to_top()
        self.minsize(560, 420)
        self.after(80, lambda: self._on_scroll_width(
            self.scroll.canvas.winfo_width() or (self.win_w - 40)))
        self.after(140, self._fit_height)

    def _fit_height(self) -> None:
        """屏幕装得下时把窗口高度收到内容刚好：不出现多余的滚动条。"""
        try:
            self.update_idletasks()
            need = (self._head.winfo_reqheight() + self._foot.winfo_reqheight()
                    + self.scroll.inner.winfo_reqheight() + 8)
            limit = self.winfo_screenheight() - 140
            h = max(420, min(need, limit))
            if abs(h - self.winfo_height()) <= 2:
                return
            w = self.winfo_width() or self.win_w
            x = max(0, (self.winfo_screenwidth() - w) // 2)
            y = max(0, (self.winfo_screenheight() - h) // 3)
            self.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            pass

    def _on_scroll_width(self, w: int) -> None:
        """宽度变化时同步说明文字的换行宽度，窄窗下不横向溢出。"""
        wrap_len = max(240, int(w) - 215)
        for lbl in getattr(self, "_wrap_labels", []):
            try:
                lbl.configure(wraplength=wrap_len)
            except Exception:
                pass

    def _pick_dir(self):
        cur = self.vars["save_root"].get() or str(Path.home())
        d = filedialog.askdirectory(initialdir=cur, title="选择存储根目录")
        if d:
            self.vars["save_root"].set(d)
            self._update_preview()

    # ---------------------------------------------------------------- 保存格式
    @staticmethod
    def _preset_map() -> Dict[str, str]:
        return {name: tpl for name, tpl in paths.PRESETS}

    def _sync_preset(self) -> None:
        tpl = (self.vars["path_template"].get() or "").strip()
        for name, value in paths.PRESETS:
            if value == tpl:
                self.cb_preset.set(name)
                return
        self.cb_preset.set("自定义")

    def _on_preset(self, _e=None) -> None:
        tpl = self._preset_map().get(self.cb_preset.get())
        if tpl:
            self.vars["path_template"].set(tpl)
        self._update_preview()

    def _reset_template(self) -> None:
        self.vars["path_template"].set(paths.DEFAULT_TEMPLATE)
        self._update_preview()

    # ------------------------------------------------- 喜欢 / 收藏下载目录
    def _fav_layout_value(self) -> str:
        return dict(paths.FAV_LAYOUTS).get(self.fav_layout_var.get(), "author_time")

    def _update_fav_preview(self) -> None:
        if not hasattr(self, "lbl_fav"):
            return
        root = (self.vars["save_root"].get() or "").strip() or str(paths.PREVIEW_ROOT)
        own = bool(self.vars["fav_own_folder"].get())
        tpl = paths.fav_template(self._fav_layout_value()) or (
            (self.vars["path_template"].get() or "").strip() or paths.DEFAULT_TEMPLATE)
        img_key = self.vars["image_format"].get() if "image_format" in self.vars else "jpg"
        img_ext = imagefmt.ext_for(img_key, default="webp") or "webp"
        try:
            sample = paths.preview(tpl, author_nickname="示例博主",
                                   aweme_id="7300000000000000000", idx=1,
                                   kind="video", img_ext=img_ext)
        except Exception:
            sample = ""
        lines = []
        for src in ("liked", "collected"):
            base = str(paths.fav_root(Path(root), src, own))
            lines.append(_abs_under(base, sample))
        self.lbl_fav.configure(text="\n".join(lines))

    def _update_preview(self) -> None:
        self._update_fav_preview()
        tpl = (self.vars["path_template"].get() or "").strip()
        self._sync_preset()
        if not tpl:
            self.preview_var.set("（模板为空，将使用默认格式）")
            self.hint_var.set("")
            return
        root = (self.vars["save_root"].get() or "").strip() or str(paths.PREVIEW_ROOT)
        img_key = self.vars["image_format"].get() if "image_format" in self.vars else "jpg"
        img_ext = imagefmt.ext_for(img_key, default="webp")
        lines = []
        try:
            for label, aid, idx, kind in (("视频", "7300000000000000000", 1, "video"),
                                          ("图集", "7300000000000000001", 3, "images")):
                p = paths.preview(tpl, author_nickname="示例博主", aweme_id=aid, idx=idx,
                                  kind=kind, img_ext=img_ext)
                lines.append("%s  %s" % (label, _abs_under(root, p)))
        except Exception as exc:  # noqa: BLE001
            lines.append("模板无法解析：%s" % exc)
        self.preview_var.set("\n".join(lines))
        if "{ext}" not in tpl:
            self.hint_var.set("⚠ 缺少 {ext}，会退回 aweme_id.ext 命名")
            self.lbl_hint.configure(foreground=theme.ERR)
        elif "{" not in tpl:
            self.hint_var.set("⚠ 模板里没有变量，文件会互相覆盖")
            self.lbl_hint.configure(foreground=theme.WARN)
        else:
            self.hint_var.set("✔ 格式可用，保存后立即生效")
            self.lbl_hint.configure(foreground=theme.OK)

    def _ok(self):
        cfg = load_config()
        try:
            cfg["save_root"] = self.vars["save_root"].get().strip()
            cfg["path_template"] = self.vars["path_template"].get().strip() or DEFAULT_CONFIG["path_template"]
            cfg["video_quality"] = self.vars["video_quality"].get()
            cfg["image_format"] = self.vars["image_format"].get()
            cfg["theme"] = self.vars["theme"].get()
            cfg["fav_own_folder"] = bool(self.vars["fav_own_folder"].get())
            cfg["fav_layout"] = self._fav_layout_value()
            cfg["download_threads"] = max(1, min(16, int(float(self.vars["download_threads"].get() or 4))))
            cfg["monitor_interval_min"] = max(1, int(float(self.vars["monitor_interval_min"].get() or 15)))
            cfg["max_items_per_run"] = max(0, int(float(self.vars["max_items_per_run"].get() or 0)))
            cfg["scroll_pause_ms"] = max(400, int(float(self.vars["scroll_pause_ms"].get() or 1600)))
            cfg["browser_channel"] = self.vars["browser_channel"].get()
            cfg["save_cover"] = bool(self.vars["save_cover"].get())
            cfg["save_meta"] = bool(self.vars["save_meta"].get())
            cfg["skip_existing"] = bool(self.vars["skip_existing"].get())
            cfg["headless"] = bool(self.vars["headless"].get())
            cfg["auto_open_folder"] = bool(self.vars["auto_open_folder"].get())
        except ValueError:
            messagebox.showwarning("提示", "数值项请填写整数", parent=self)
            return
        save_config(cfg)
        if self.on_save:
            self.on_save(cfg)
        self._on_close()


class CookieDialog(BaseDialog):
    def __init__(self, master, on_import: Callable[[str], None] = None):
        super().__init__(master, "导入 Cookie", 680, 420)
        self.on_import = on_import
        wrap = ttk.Frame(self, padding=(24, 20, 24, 12))
        wrap.pack(fill="both", expand=True)
        ttk.Label(wrap, text="导入登录 Cookie", style="H1.TLabel").pack(anchor="w")
        ttk.Label(wrap, text=(
            "在已登录抖音的浏览器里按 F12 → Network → 任意 douyin.com 请求 → "
            "复制 Request Headers 里的 Cookie 整行粘贴到下面。\n"
            "必含 sessionid / sid_tt，导入后即可获取关注列表与完整作品。"),
            style="Muted.TLabel", wraplength=610, justify="left").pack(anchor="w", pady=(4, 12))

        box = ttk.Frame(wrap)
        box.pack(fill="both", expand=True)
        self.text = tk.Text(box, bg=theme.PANEL2, fg=theme.FG, bd=0, relief="flat",
                            insertbackground=theme.FG, wrap="char", height=10,
                            font=(theme.MONO, 9), padx=10, pady=8)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        self.text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.text.focus_set()
        self._footer(wrap, "导入")

    def _ok(self):
        raw = self.text.get("1.0", "end").strip()
        if not raw:
            messagebox.showinfo("提示", "请先粘贴 Cookie", parent=self)
            return
        if self.on_import:
            self.on_import(raw)
        self._on_close()


class AddAuthorDialog(BaseDialog):
    def __init__(self, master, on_add: Callable[[List[str], bool], None] = None):
        super().__init__(master, "添加 / 采集博主", 640, 480)
        self.on_add = on_add
        wrap = ttk.Frame(self, padding=(24, 20, 24, 12))
        wrap.pack(fill="both", expand=True)
        ttk.Label(wrap, text="添加 / 采集博主", style="H1.TLabel").pack(anchor="w")
        ttk.Label(wrap, text=(
            "每行一个，支持下面任意写法：\n"
            "    \u00b7 抖音号（博主主页上的那串，例如 12345678）\n"
            "    \u00b7 主页链接  https://www.douyin.com/user/MS4w...\n"
            "    \u00b7 分享短链  https://v.douyin.com/xxxx/\n"
            "    \u00b7 sec_uid（MS4wLjAB 开头）"),
                  style="Muted.TLabel", wraplength=580, justify="left").pack(anchor="w", pady=(4, 12))
        box = ttk.Frame(wrap)
        box.pack(fill="both", expand=True)
        self.text = tk.Text(box, bg=theme.PANEL2, fg=theme.FG, bd=0, relief="flat",
                            insertbackground=theme.FG, wrap="word", height=10,
                            font=(theme.MONO, 9), padx=10, pady=8)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        self.text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.text.focus_set()
        self.var_collect = tk.BooleanVar(value=True)
        ttk.Checkbutton(wrap, text="添加后立即采集该博主的全部作品",
                        variable=self.var_collect).pack(anchor="w", pady=(10, 0))
        self._footer(wrap, "添加")

    def _ok(self):
        raw = self.text.get("1.0", "end").strip()
        items = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if not items:
            messagebox.showinfo("提示", "请先填写抖音号、博主链接或 sec_uid", parent=self)
            return
        if self.on_add:
            self.on_add(items, bool(self.var_collect.get()))
        self._on_close()


class LinkDialog(BaseDialog):
    """链接下载：整段分享文案或多行链接，默认免登录解析。"""

    def __init__(self, master, on_start: Callable[[List[str], bool], None] = None):
        super().__init__(master, "链接下载", 720, 540)
        self.on_start = on_start
        wrap = ttk.Frame(self, padding=(24, 20, 24, 12))
        wrap.pack(fill="both", expand=True)
        ttk.Label(wrap, text="链接下载", style="H1.TLabel").pack(anchor="w")
        ttk.Label(wrap, text=(
            "每行一个抖音链接，也可以直接粘贴整段分享文案（会自动识别其中的链接）。\n"
            "支持视频、图集、主页作品链接和 v.douyin.com 短链；默认不需要登录。"),
            style="Muted.TLabel", wraplength=650, justify="left").pack(anchor="w", pady=(4, 12))

        box = ttk.Frame(wrap)
        box.pack(fill="both", expand=True)
        self.text = tk.Text(box, bg=theme.PANEL2, fg=theme.FG, bd=0, relief="flat",
                            insertbackground=theme.FG, wrap="word", height=12,
                            font=(theme.MONO, 9), padx=10, pady=8)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        self.text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.text.focus_set()

        self.var_login = tk.BooleanVar(value=False)
        ttk.Checkbutton(wrap, text="使用已登录状态打开（部分私密/受限作品需要）",
                        variable=self.var_login).pack(anchor="w", pady=(10, 0))

        bar = ttk.Frame(wrap)
        bar.pack(fill="x", side="bottom", pady=(10, 0))
        ttk.Button(bar, text="关闭", style="Ghost.TButton",
                   command=self._on_close).pack(side="right", padx=(8, 0))
        ttk.Button(bar, text="开始下载", style="Accent.TButton",
                   command=self._ok).pack(side="right")

    def _ok(self):
        raw = self.text.get("1.0", "end").strip()
        items = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if not items:
            messagebox.showinfo("提示", "请先粘贴要下载的链接或分享文案", parent=self)
            return
        if self.on_start:
            self.on_start(items, bool(self.var_login.get()))
        self._on_close()

class AwemeListDialog(BaseDialog):
    """博主作品列表：勾选后下载。关注列表与手工添加的博主都走这里。"""

    KIND_LABELS = ["全部", "视频", "图集"]
    BATCH = 250

    def __init__(self, master, sec_uid: str, nickname: str, rows: List[Dict],
                 done_counts: Optional[Dict[str, int]] = None,
                 unique_id: str = "",
                 cover_store=None,
                 on_refresh: Callable[[str], None] = None,
                 on_download: Callable[[List[str]], None] = None,
                 on_open_dir: Callable[[str], None] = None):
        title = (nickname or sec_uid[:12]) + " \u00b7 作品列表"
        super().__init__(master, title, 1000, 700)
        self.sec_uid = sec_uid or ""
        self.nickname = nickname or ""
        self.on_refresh = on_refresh
        self.on_download = on_download
        self.on_open_dir = on_open_dir
        self._rows: List[Dict] = []
        self._vis: List[Dict] = []
        self.done_counts: Dict[str, int] = {}
        self.checked: set = set()
        self._gen = 0
        self._refreshing = False
        self._own_store = cover_store is None
        self.cover_store = cover_store if cover_store is not None else CoverStore(72, 40)
        self._img_done: set = set()
        self._cover_top = -1
        self._cover_timer = None
        self.hover = None          # 悬停放大图，等 tree 建好再挂
        self._row_map: Dict[str, Dict] = {}

        wrap = ttk.Frame(self, padding=(20, 16, 20, 10))
        wrap.pack(fill="both", expand=True)

        head = ttk.Frame(wrap)
        head.pack(fill="x")
        left = ttk.Frame(head)
        left.pack(side="left", fill="x", expand=True)
        uid = ("  " + unique_id) if unique_id else ""
        ttk.Label(left, text=(nickname or sec_uid[:12]) + uid,
                  style="H1.TLabel").pack(anchor="w")
        self.lbl_head = ttk.Label(left, text="作品 0 \u00b7 已下载 0", style="Muted.TLabel")
        self.lbl_head.pack(anchor="w", pady=(2, 0))
        ttk.Button(head, text="打开该博主目录", style="Tiny.TButton",
                   command=self._open_dir).pack(side="right", padx=(8, 0))

        tools = ttk.Frame(wrap)
        tools.pack(fill="x", pady=(12, 8))
        self.btn_refresh = ttk.Button(tools, text="刷新列表", style="Accent.TButton",
                                      command=self._refresh)
        self.btn_refresh.pack(side="left")
        ttk.Button(tools, text="全选", style="Tiny.TButton",
                   command=self._toggle_all).pack(side="left", padx=(8, 0))
        ttk.Button(tools, text="反选", style="Tiny.TButton",
                   command=self._invert).pack(side="left", padx=(6, 0))
        ttk.Button(tools, text="只选未下载", style="Tiny.TButton",
                   command=self._only_pending).pack(side="left", padx=(6, 0))
        ttk.Button(tools, text="清空", style="Tiny.TButton",
                   command=self._clear).pack(side="left", padx=(6, 0))

        self.var_kind = tk.StringVar(value=self.KIND_LABELS[0])
        cb = ttk.Combobox(tools, textvariable=self.var_kind, width=6,
                          values=self.KIND_LABELS, state="readonly")
        cb.pack(side="right")
        cb.bind("<<ComboboxSelected>>", lambda e: self._apply_filter())
        self.var_kw = tk.StringVar()
        ent = tk.Entry(tools, textvariable=self.var_kw, width=18, bg=theme.PANEL2,
                       fg=theme.FG, insertbackground=theme.FG, bd=0, relief="flat",
                       highlightthickness=1, highlightbackground=theme.BORDER,
                       highlightcolor=theme.ACCENT, font=(theme.FONT, 9))
        ent.pack(side="right", padx=(0, 8))
        ent.bind("<KeyRelease>", lambda e: self._apply_filter())
        ttk.Label(tools, text="筛选", style="Muted.TLabel").pack(side="right", padx=(0, 6))

        foot = ttk.Frame(wrap)
        foot.pack(fill="x", side="bottom", pady=(10, 0))
        self.lbl_sel = ttk.Label(foot, text="已选 0 / 共 0", style="Muted.TLabel")
        self.lbl_sel.pack(side="left")
        ttk.Button(foot, text="关闭", style="Ghost.TButton",
                   command=self._on_close).pack(side="right", padx=(8, 0))
        ttk.Button(foot, text="下载选中", style="Accent.TButton",
                   command=self._download).pack(side="right")

        box = ttk.Frame(wrap)
        box.pack(fill="both", expand=True)
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        cols = ("sel", "date", "kind", "media", "like", "state")
        self.tree = ttk.Treeview(box, columns=cols, show="tree headings",
                                 selectmode="extended")
        self.tree.heading("#0", text="作品描述")
        self.tree.heading("sel", text="\u2713", command=self._toggle_all)
        self.tree.heading("date", text="发布")
        self.tree.heading("kind", text="类型")
        self.tree.heading("media", text="媒体")
        self.tree.heading("like", text="点赞")
        self.tree.heading("state", text="状态")
        self.tree.column("#0", width=460, minwidth=260, stretch=True)
        self.tree.column("sel", width=36, minwidth=32, anchor="center", stretch=False)
        self.tree.column("date", width=94, minwidth=80, anchor="center", stretch=False)
        self.tree.column("kind", width=58, minwidth=50, anchor="center", stretch=False)
        self.tree.column("media", width=64, minwidth=56, anchor="center", stretch=False)
        self.tree.column("like", width=72, minwidth=62, anchor="e", stretch=False)
        self.tree.column("state", width=96, minwidth=84, anchor="w", stretch=False)
        self.tree.tag_configure("done", foreground=theme.OK)
        self.tree.tag_configure("part", foreground=theme.WARN)
        self.tree.tag_configure("queued", foreground=theme.CYAN)
        self.tree.tag_configure("failed", foreground=theme.ERR)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<Double-1>", self._on_double)
        self.tree.bind("<Button-3>", self._on_right)
        self.hover = HoverPreview(self.tree, self._hover_url,
                                  zone=self.HOVER_ZONE, max_cache=24)

        self.lbl_empty = ttk.Label(box, text="本地暂无作品，点「刷新列表」从抖音抓取",
                                   style="Muted.TLabel", anchor="center")
        self.set_rows(rows or [], done_counts or {})

    # ------------------------------------------------------------ 数据
    @staticmethod
    def _date_text(ts) -> str:
        try:
            t = int(ts or 0)
        except (TypeError, ValueError):
            t = 0
        if t <= 0:
            return ""
        try:
            return time.strftime("%Y-%m-%d", time.localtime(t))
        except Exception:
            return ""

    @staticmethod
    def _num_text(n) -> str:
        try:
            v = int(n or 0)
        except (TypeError, ValueError):
            v = 0
        if v >= 100000000:
            return "%.1f亿" % (v / 100000000.0)
        if v >= 10000:
            return "%.1f万" % (v / 10000.0)
        return str(v)

    @staticmethod
    def _clip(text: str, n: int = 46) -> str:
        s = " ".join(str(text or "").split())
        if len(s) <= n:
            return s
        return s[:n] + "\u2026"

    def _state_of(self, row: Dict) -> str:
        aid = str(row.get("aweme_id") or "")
        n = int(row.get("n_media") or 0)
        got = int(self.done_counts.get(aid, 0))
        status = str(row.get("status") or "")
        if status == "no_media":
            return "无地址"
        if n > 0 and got >= n:
            return "已下载"
        if got > 0:
            return "部分 %d/%d" % (got, n)
        if status in ("queued", "downloading", "pending", "partial"):
            return "排队中"
        if status == "failed":
            return "失败"
        if not (row.get("has_payload") or row.get("payload")):
            return "无地址"
        return "未下载"

    def _values(self, row: Dict) -> tuple:
        aid = str(row.get("aweme_id") or "")
        kind = "图集" if row.get("kind") == "images" else "视频"
        n = int(row.get("n_media") or 0)
        media = ("%d 张" % n) if row.get("kind") == "images" else ("%d 个" % n)
        return ("\u2611" if aid in self.checked else "\u2610",
                self._date_text(row.get("create_time")), kind, media,
                self._num_text(row.get("digg")), self._state_of(row))

    def _tag_of(self, row: Dict) -> tuple:
        st = self._state_of(row)
        if st == "已下载":
            return ("done",)
        if st.startswith("部分"):
            return ("part",)
        if st == "排队中":
            return ("queued",)
        if st == "失败":
            return ("failed",)
        return ()

    def _insert(self, row: Dict) -> None:
        aid = str(row.get("aweme_id") or "")
        if not aid:
            return
        text = self._clip(row.get("desc"))
        if not text:
            text = ("图集 " if row.get("kind") == "images" else "视频 ") + aid
        opts = {"text": " " + text, "values": self._values(row),
                "tags": self._tag_of(row)}
        img = self._image_for(row)
        if img:
            opts["image"] = img
        try:
            if self.tree.exists(aid):
                self.tree.item(aid, **opts)
            else:
                self.tree.insert("", "end", iid=aid, **opts)
        except Exception:
            pass

    # ------------------------------------------------------------ 封面缩略图
    def _image_for(self, row: Dict):
        """封面：下好了给真图，没下好用灰底占位，保证每行缩略图位置一致（文字不跳）。"""
        url = str(row.get("cover") or "")
        if not url or self.cover_store is None:
            return None
        return self.cover_store.get(url) or self.cover_store.placeholder()

    def _schedule_covers(self) -> None:
        if self._cover_timer is None and self.cover_store is not None:
            try:
                self._cover_timer = self.after(80, self._pump_covers)
            except Exception:
                self._cover_timer = None

    def _pump_covers(self) -> None:
        """只给看得见的那几十行下封面，滚到哪下到哪。"""
        self._cover_timer = None
        store = self.cover_store
        if store is None:
            return
        if self._own_store:
            try:
                store.pump(10)
            except Exception:
                pass
        if self.hover is not None:
            self.hover.pump(2)
        try:
            n = len(self._vis)
            if n:
                first = self.tree.yview()[0] if self.tree.yview() else 0.0
                top = int(first * n)
                lo = max(0, top - 3)
                hi = min(n, top + 30)
                if self._cover_top < 0 or abs(top - self._cover_top) > 3:
                    self._cover_top = top
                    for r in self._vis[lo:hi]:
                        url = str(r.get("cover") or "")
                        if url:
                            store.request(url)
                for r in self._vis[lo:hi]:
                    aid = str(r.get("aweme_id") or "")
                    url = str(r.get("cover") or "")
                    if not aid or not url or aid in self._img_done:
                        continue
                    ph = store.get(url)
                    if ph is None:
                        continue
                    self._img_done.add(aid)
                    if self.tree.exists(aid):
                        try:
                            self.tree.item(aid, image=ph)
                        except Exception:
                            pass
        except Exception:
            pass
        self._schedule_covers()

    # ------------------------------------------------------------ 悬停放大图
    HOVER_ZONE = 88      # #0 列左边这么多像素算缩略图热区

    def _hover_url(self, iid: str) -> str:
        row = self._row_map.get(iid) or {}
        return str(row.get("cover") or "")

    def destroy(self) -> None:
        if self.hover is not None:
            self.hover.destroy()
            self.hover = None
        if self._cover_timer is not None:
            try:
                self.after_cancel(self._cover_timer)
            except Exception:
                pass
            self._cover_timer = None
        if self._own_store and self.cover_store is not None:
            try:
                self.cover_store.shutdown()
            except Exception:
                pass
        try:
            super().destroy()
        except Exception:
            pass

    def set_rows(self, rows: List[Dict], done_counts: Dict[str, int] = None) -> None:
        self._rows = [r for r in (rows or []) if r.get("aweme_id")]
        self.done_counts = dict(done_counts or {})
        keep = {str(r.get("aweme_id")) for r in self._rows}
        self.checked = {c for c in self.checked if c in keep}
        self._img_done = set()
        self._cover_top = -1
        self._apply_filter()
        self._schedule_covers()

    def mark_done(self, aweme_id: str) -> None:
        aid = str(aweme_id or "")
        for r in self._rows:
            if str(r.get("aweme_id")) == aid:
                self.done_counts[aid] = int(r.get("n_media") or 1)
                r["status"] = "done"
                if self.tree.exists(aid):
                    self._insert(r)
                break
        self._sync_counts()

    def mark_queued(self, ids: List[str]) -> None:
        want = set(ids or [])
        for r in self._rows:
            aid = str(r.get("aweme_id") or "")
            if aid in want:
                r["status"] = "queued"
                if self.tree.exists(aid):
                    self._insert(r)
        self._sync_counts()

    # ------------------------------------------------------------ 渲染
    def _match(self, row: Dict) -> bool:
        k = self.var_kind.get()
        is_img = row.get("kind") == "images"
        if k == "视频" and is_img:
            return False
        if k == "图集" and not is_img:
            return False
        kw = (self.var_kw.get() or "").strip().lower()
        if kw and kw not in str(row.get("desc") or "").lower():
            return False
        return True

    def _apply_filter(self) -> None:
        self._gen += 1
        gen = self._gen
        try:
            kids = self.tree.get_children("")
            if kids:
                self.tree.delete(*kids)
        except Exception:
            pass
        self._vis = [r for r in self._rows if self._match(r)]
        self._row_map = {str(r.get("aweme_id")): r for r in self._vis}
        if not self._vis:
            self._show_empty(True)
            self._sync_counts()
            return
        self._show_empty(False)
        self._fill_batch(gen, 0)

    def _show_empty(self, on: bool) -> None:
        try:
            if on:
                self.lbl_empty.place(relx=0.5, rely=0.5, anchor="center")
            else:
                self.lbl_empty.place_forget()
        except Exception:
            pass

    def _fill_batch(self, gen: int, start: int) -> None:
        if gen != self._gen:
            return
        batch = self._vis[start:start + self.BATCH]
        for row in batch:
            self._insert(row)
        nxt = start + len(batch)
        if nxt < len(self._vis):
            self.after(1, lambda: self._fill_batch(gen, nxt))
        else:
            self._sync_counts()

    def _row_of(self, aid: str):
        for r in self._rows:
            if str(r.get("aweme_id")) == aid:
                return r
        return None

    def _sync_counts(self) -> None:
        total = len(self._vis)
        all_done = sum(1 for r in self._rows if self._state_of(r) == "已下载")
        try:
            self.lbl_sel.configure(text="已选 %d / 共 %d" % (len(self.checked), total))
            extra = ("（当前筛选 %d 条）" % total) if total != len(self._rows) else ""
            self.lbl_head.configure(text="作品 %d \u00b7 已下载 %d%s"
                                    % (len(self._rows), all_done, extra))
        except Exception:
            pass

    # ------------------------------------------------------------ 交互
    def _toggle(self, iid: str) -> None:
        if not iid:
            return
        if iid in self.checked:
            self.checked.discard(iid)
        else:
            self.checked.add(iid)
        row = self._row_of(iid)
        if row is not None:
            self._insert(row)
        self._sync_counts()

    def _visible_ids(self) -> List[str]:
        return [str(r.get("aweme_id")) for r in self._vis if r.get("aweme_id")]

    def _toggle_all(self) -> None:
        ids = self._visible_ids()
        if ids and all(i in self.checked for i in ids):
            for i in ids:
                self.checked.discard(i)
        else:
            self.checked.update(ids)
        for i in ids:
            row = self._row_of(i)
            if row is not None:
                self._insert(row)
        self._sync_counts()

    def _invert(self) -> None:
        for i in self._visible_ids():
            if i in self.checked:
                self.checked.discard(i)
            else:
                self.checked.add(i)
        for r in self._vis:
            self._insert(r)
        self._sync_counts()

    def _only_pending(self) -> None:
        self.checked = {str(r.get("aweme_id")) for r in self._vis
                        if self._state_of(r) not in ("已下载", "无地址")}
        for r in self._vis:
            self._insert(r)
        self._sync_counts()

    def _clear(self) -> None:
        self.checked.clear()
        for r in self._vis:
            self._insert(r)
        self._sync_counts()

    def _on_click(self, event):
        if self.hover is not None:
            self.hover.stop()
        col = self.tree.identify_column(event.x)
        iid = self.tree.identify_row(event.y)
        if not iid:
            return None
        if col == "#1":
            self._toggle(iid)
            return "break"
        return None

    def _on_double(self, event):
        iid = self.tree.identify_row(event.y)
        if iid:
            self._toggle(iid)
        return "break"

    def _on_right(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        self.tree.selection_set(iid)
        m = tk.Menu(self, tearoff=0, bg=theme.PANEL2, fg=theme.FG,
                    activebackground=theme.ACCENT, activeforeground="#ffffff",
                    bd=0, relief="flat", font=(theme.FONT, 9))
        m.add_command(label=("取消勾选" if iid in self.checked else "勾选"),
                      command=lambda: self._toggle(iid))
        m.add_separator()
        m.add_command(label="在浏览器打开该作品",
                      command=lambda: webbrowser.open("https://www.douyin.com/video/" + iid))
        m.add_command(label="只下载该作品", command=lambda: self._download_ids([iid]))
        m.add_separator()
        m.add_command(label="打开该博主目录", command=self._open_dir)
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    # ------------------------------------------------------------ 动作
    def _download(self) -> None:
        ids = [i for i in self._visible_ids() if i in self.checked]
        if not ids:
            messagebox.showinfo("提示", "请先勾选要下载的作品", parent=self)
            return
        self._download_ids(ids)

    def _download_ids(self, ids: List[str]) -> None:
        if not ids:
            return
        if self.on_download:
            self.on_download(list(ids))
        self.mark_queued(ids)
        try:
            self.lbl_sel.configure(text="已提交 %d 个作品 \u00b7 进度见主窗口「下载进度」"
                                   % len(ids))
        except Exception:
            pass

    def _refresh(self) -> None:
        if self._refreshing:
            return
        self.set_refreshing(True)
        if self.on_refresh:
            self.on_refresh(self.sec_uid)

    def set_refreshing(self, on: bool) -> None:
        self._refreshing = bool(on)
        try:
            self.btn_refresh.configure(text="刷新中\u2026" if on else "刷新列表",
                                       state=("disabled" if on else "normal"))
        except Exception:
            pass
        if on and not self._rows:
            try:
                self.lbl_empty.configure(text="正在从抖音抓取作品列表\u2026")
                self._show_empty(True)
            except Exception:
                pass

    def _open_dir(self) -> None:
        if self.on_open_dir:
            self.on_open_dir(self.sec_uid)


