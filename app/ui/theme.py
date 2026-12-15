# -*- coding: utf-8 -*-
"""主题：深色 / 浅色 / 跟随系统。

模块级常量（BG/PANEL/FG/...）在 apply() 里被就地替换，所以其它模块
必须用 theme.BG 这种属性访问，不能 from .theme import BG。
"""
from __future__ import annotations

import os
import sys
import tkinter as tk
from tkinter import ttk
from typing import Callable, Dict, List, Optional

FONT = "Microsoft YaHei UI"
MONO = "Cascadia Mono"

_DARK: Dict[str, str] = {
    "bg": "#0d0e12",
    "panel": "#15161c",
    "panel2": "#1d1f27",
    "border": "#262832",
    "fg": "#e9e9ee",
    "muted": "#8a8c99",
    "accent": "#fe2c55",
    "accent_hi": "#ff5c7a",
    "accent_press": "#e02248",
    "accent_off_bg": "#4a1622",
    "accent_off_fg": "#8c6c74",
    "cyan": "#25f4ee",
    "ok": "#3ddc84",
    "warn": "#f5c542",
    "err": "#ff5f5f",
    "hover": "#2b2d38",
    "pressed": "#33353f",
    "off_bg": "#191a20",
    "off_fg": "#4c4e58",
    "sel_bg": "#3b1220",
    "sel_fg": "#ffffff",
    "head_hover": "#2a2c36",
    "tab_idle": "#1a1c23",
    "scroll": "#3a3d4a",
    "scroll_hover": "#4d5162",
    "time": "#5c5f6b",
    "row_on": "#201319",
}

_LIGHT: Dict[str, str] = {
    "bg": "#f2f3f5",
    "panel": "#ffffff",
    "panel2": "#eceef2",
    "border": "#d9dce2",
    "fg": "#1b1d22",
    "muted": "#6b7280",
    "accent": "#fe2c55",
    "accent_hi": "#ff5470",
    "accent_press": "#e02248",
    "accent_off_bg": "#fbd5dd",
    "accent_off_fg": "#eda9b6",
    "cyan": "#00a8a2",
    "ok": "#0e9152",
    "warn": "#a86800",
    "err": "#d22f26",
    "hover": "#e5e8ed",
    "pressed": "#d7dbe2",
    "off_bg": "#f4f5f7",
    "off_fg": "#b9bdc6",
    "sel_bg": "#ffe0e6",
    "sel_fg": "#1b1d22",
    "head_hover": "#e7eaef",
    "tab_idle": "#f7f8fa",
    "scroll": "#c9ced8",
    "scroll_hover": "#b3b9c6",
    "time": "#8b909c",
    "row_on": "#fff2f5",
}

PALETTES: Dict[str, Dict[str, str]] = {"dark": _DARK, "light": _LIGHT}

# 供其它模块 import 的大写别名
ALIASES: Dict[str, str] = {
    "BG": "bg",
    "PANEL": "panel",
    "PANEL2": "panel2",
    "BORDER": "border",
    "FG": "fg",
    "MUTED": "muted",
    "ACCENT": "accent",
    "ACCENT_HI": "accent_hi",
    "CYAN": "cyan",
    "OK": "ok",
    "WARN": "warn",
    "ERR": "err",
    "SEL_BG": "sel_bg",
    "SEL_FG": "sel_fg",
    "TIME": "time",
    "ROW_ON": "row_on",
}

_current = "dark"
_prev: Optional[Dict[str, str]] = None
_listeners: List[Callable[[], None]] = []


def _sync() -> None:
    pal = PALETTES[_current]
    g = globals()
    for name, key in ALIASES.items():
        g[name] = pal[key]


_sync()


# --------------------------------------------------------------------- 模式解析
def system_mode() -> str:
    """Windows 应用主题：AppsUseLightTheme 1=浅色 0=深色。"""
    if os.name == "nt":
        try:
            import winreg  # noqa: PLC0415

            path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path)
            try:
                val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            finally:
                winreg.CloseKey(key)
            return "light" if int(val) else "dark"
        except Exception:
            pass
    return "dark"


def resolve(mode: Optional[str]) -> str:
    m = (mode or "auto").strip().lower()
    if m in ("dark", "light"):
        return m
    return system_mode()


def current() -> str:
    return _current


def on_change(fn: Callable[[], None]) -> None:
    if fn not in _listeners:
        _listeners.append(fn)


def off_change(fn: Callable[[], None]) -> None:
    """注销监听（对话框销毁时用，避免监听器越积越多）。"""
    try:
        _listeners.remove(fn)
    except ValueError:
        pass


# --------------------------------------------------------------------- 应用
def apply(root: tk.Misc, mode: Optional[str] = None) -> str:
    """按 mode(dark/light/auto) 应用主题，返回实际生效的 dark/light。"""
    global _current, _prev
    target = resolve(mode)
    if target != _current:
        _prev = dict(PALETTES[_current])
        _current = target
        _sync()
    else:
        _prev = None

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass

    root.option_add("*Font", (FONT, 10))
    try:
        root.configure(bg=BG)
    except Exception:
        pass

    _build_style(style)

    if _prev:
        try:
            _retint(root, _prev)
        except Exception:
            pass
    for fn in list(_listeners):
        try:
            fn()
        except Exception:
            pass
    return _current


def _build_style(style: ttk.Style) -> None:
    style.configure(".", background=BG, foreground=FG, fieldbackground=PANEL2,
                    bordercolor=BORDER, darkcolor=PANEL, lightcolor=PANEL,
                    troughcolor=PANEL2, focuscolor=PANEL2,
                    selectbackground=ACCENT, selectforeground="#ffffff")

    style.configure("TFrame", background=BG)
    style.configure("Panel.TFrame", background=PANEL)
    style.configure("Card.TFrame", background=PANEL2)
    style.configure("TLabel", background=BG, foreground=FG)
    style.configure("Panel.TLabel", background=PANEL, foreground=FG)
    style.configure("Muted.TLabel", background=BG, foreground=MUTED)
    style.configure("MutedPanel.TLabel", background=PANEL, foreground=MUTED)
    style.configure("H1.TLabel", background=BG, foreground=FG, font=(FONT, 15, "bold"))
    style.configure("Accent.TLabel", background=BG, foreground=ACCENT, font=(FONT, 10, "bold"))
    style.configure("Ok.TLabel", background=BG, foreground=OK)
    style.configure("Warn.TLabel", background=BG, foreground=WARN)

    style.configure("TSeparator", background=BORDER)

    style.configure("TButton", background=PANEL2, foreground=FG, borderwidth=0,
                    focusthickness=0, focuscolor=PANEL2, padding=(13, 7), relief="flat")
    style.map("TButton",
              background=[("disabled", PALETTES[_current]["off_bg"]),
                          ("pressed", PALETTES[_current]["pressed"]),
                          ("active", PALETTES[_current]["hover"])],
              foreground=[("disabled", PALETTES[_current]["off_fg"])])
    style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                    font=(FONT, 10, "bold"), padding=(16, 8))
    style.map("Accent.TButton",
              background=[("disabled", PALETTES[_current]["accent_off_bg"]),
                          ("pressed", PALETTES[_current]["accent_press"]),
                          ("active", ACCENT_HI)],
              foreground=[("disabled", PALETTES[_current]["accent_off_fg"])])
    style.configure("Ghost.TButton", background=PANEL, foreground=MUTED, padding=(12, 6))
    style.map("Ghost.TButton",
              background=[("active", PALETTES[_current]["hover"])],
              foreground=[("active", FG)])
    style.configure("Tiny.TButton", background=PANEL2, foreground=MUTED, padding=(8, 4),
                    font=(FONT, 9))
    style.map("Tiny.TButton",
              background=[("active", PALETTES[_current]["hover"])],
              foreground=[("active", FG)])

    style.configure("TEntry", fieldbackground=PANEL2, foreground=FG, insertcolor=FG,
                    borderwidth=0, padding=7, relief="flat")
    style.map("TEntry",
              fieldbackground=[("disabled", PALETTES[_current]["off_bg"])],
              foreground=[("disabled", MUTED)])
    style.configure("TCombobox", fieldbackground=PANEL2, background=PANEL2, foreground=FG,
                    arrowcolor=MUTED, borderwidth=0, padding=5)
    style.map("TCombobox",
              fieldbackground=[("readonly", PANEL2)],
              foreground=[("readonly", FG)])
    style.configure("TSpinbox", fieldbackground=PANEL2, foreground=FG, arrowcolor=MUTED,
                    borderwidth=0, padding=5)
    _ind_bg = "#ffffff" if _current == "light" else BG
    _ind_edge = BORDER if _current == "light" else "#4a4e5c"
    _ind_fg = OK
    for _st in ("TCheckbutton", "TRadiobutton"):
        style.configure(_st, background=BG, foreground=FG, focuscolor=BG,
                        indicatorbackground=_ind_bg, indicatorforeground=_ind_fg,
                        upperbordercolor=_ind_edge, lowerbordercolor=_ind_edge)
        style.map(_st, background=[("active", BG)],
                  foreground=[("disabled", MUTED)],
                  indicatorbackground=[("selected", _ind_bg), ("active", _ind_bg)],
                  indicatorforeground=[("selected", _ind_fg)])
    style.configure("Panel.TCheckbutton", background=PANEL, foreground=FG, focuscolor=PANEL,
                    indicatorbackground=_ind_bg, indicatorforeground=_ind_fg,
                    upperbordercolor=_ind_edge, lowerbordercolor=_ind_edge)
    style.map("Panel.TCheckbutton", background=[("active", PANEL)],
              indicatorbackground=[("selected", _ind_bg), ("active", _ind_bg)],
              indicatorforeground=[("selected", _ind_fg)])

    style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG,
                    borderwidth=0, rowheight=44, relief="flat", font=(FONT, 11), indent=8)
    style.configure("Treeview.Heading", background=PANEL2, foreground=MUTED,
                    borderwidth=0, padding=(8, 7), font=(FONT, 9))
    style.map("Treeview.Heading", background=[("active", PALETTES[_current]["head_hover"])])
    style.map("Treeview",
              background=[("selected", SEL_BG)],
              foreground=[("selected", SEL_FG)])

    # 喜欢 / 收藏两栏：行更高，留出封面缩略图
    style.configure("Fav.Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG,
                    borderwidth=0, rowheight=52, relief="flat", font=(FONT, 10), indent=4)
    style.configure("Fav.Treeview.Heading", background=PANEL2, foreground=MUTED,
                    borderwidth=0, padding=(6, 6), font=(FONT, 9))
    style.map("Fav.Treeview.Heading",
              background=[("active", PALETTES[_current]["head_hover"])])
    style.map("Fav.Treeview",
              background=[("selected", SEL_BG)],
              foreground=[("selected", SEL_FG)])

    # 页签：去掉 client 的 2px 边框与 tab 边距，保证各页内容区左边缘一致
    try:
        style.layout("TNotebook", [("Notebook.client", {"sticky": "nswe", "border": "0"})])
    except Exception:
        pass
    style.configure("TNotebook", background=PANEL, borderwidth=0,
                    tabmargins=(2, 0, 0, 0), padding=0, bordercolor=PANEL)
    style.configure("TNotebook.Tab", background=PANEL2, foreground=MUTED,
                    padding=(20, 9), borderwidth=0,
                    lightcolor=PANEL2, darkcolor=PANEL2, bordercolor=PANEL2,
                    font=(FONT, 10))
    style.map("TNotebook.Tab",
              background=[("selected", PANEL), ("active", PALETTES[_current]["tab_idle"])],
              foreground=[("selected", FG), ("active", FG)],
              lightcolor=[("selected", PANEL), ("active", PALETTES[_current]["tab_idle"])],
              darkcolor=[("selected", PANEL), ("active", PALETTES[_current]["tab_idle"])],
              bordercolor=[("selected", PANEL),
                           ("active", PALETTES[_current]["tab_idle"])])

    style.configure("Accent.Horizontal.TProgressbar", background=ACCENT,
                    troughcolor=PANEL2, borderwidth=0, thickness=6)

    style.configure("Vertical.TScrollbar", background=PALETTES[_current]["scroll"],
                    troughcolor=PANEL, borderwidth=0, arrowsize=11, relief="flat")
    style.map("Vertical.TScrollbar",
              background=[("active", PALETTES[_current]["scroll_hover"])])
    style.configure("Horizontal.TScrollbar", background=PALETTES[_current]["scroll"],
                    troughcolor=PANEL, borderwidth=0, arrowsize=11)


# --------------------------------------------------------------------- 重绘
def _walk(widget):
    yield widget
    try:
        kids = widget.winfo_children()
    except Exception:
        return
    for c in kids:
        yield from _walk(c)


_OPTS = ("background", "foreground", "insertbackground", "selectbackground",
         "selectforeground", "activebackground", "activeforeground",
         "highlightbackground", "highlightcolor", "troughcolor")


def _retint(root: tk.Misc, old: Dict[str, str]) -> None:
    new = PALETTES[_current]
    rev = {}
    for k, v in old.items():
        if k in new:
            rev[str(v).lower()] = new[k]
    for w in _walk(root):
        for opt in _OPTS:
            try:
                cur = str(w.cget(opt))
            except Exception:
                continue
            if cur and cur.lower() in rev:
                try:
                    w.configure(**{opt: rev[cur.lower()]})
                except Exception:
                    pass
        if isinstance(w, tk.Text):
            for tag in w.tag_names():
                for opt in ("foreground", "background"):
                    try:
                        cur = str(w.tag_cget(tag, opt))
                    except Exception:
                        continue
                    if cur and cur.lower() in rev:
                        try:
                            w.tag_configure(tag, **{opt: rev[cur.lower()]})
                        except Exception:
                            pass
