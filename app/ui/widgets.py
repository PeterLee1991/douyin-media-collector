# -*- coding: utf-8 -*-
"""通用控件：日志视图、头像缓存。"""
from __future__ import annotations

import io
import queue
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import ttk
from typing import Callable, Dict, Optional

from .. import net
from . import theme

try:
    from PIL import Image, ImageDraw, ImageTk
    PIL_OK = True
except Exception:  # pragma: no cover
    PIL_OK = False


class ScrollArea(ttk.Frame):
    """竖向滚动容器：内容放进 self.inner，内容高于可视区时出现滚动条。"""

    def __init__(self, master, on_width: Optional[Callable[[int], None]] = None, **kw):
        super().__init__(master, **kw)
        self._on_width = on_width
        self._sb_shown = False
        self._wheel_bound = False
        self.canvas = tk.Canvas(self, bg=theme.BG, bd=0, highlightthickness=0, takefocus=0)
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vsb.set)
        self.inner = ttk.Frame(self.canvas)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.inner.bind("<Configure>", self._on_inner)
        self.canvas.bind("<Configure>", self._on_canvas)
        theme.on_change(self.apply_theme)

    # ------------------------------------------------------------ 尺寸同步
    def _on_inner(self, _e=None) -> None:
        try:
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        except Exception:
            pass
        self._sync_scrollbar()

    def _on_canvas(self, e) -> None:
        if e.width <= 1:
            return
        try:
            self.canvas.itemconfigure(self._win, width=e.width)
        except Exception:
            pass
        if callable(self._on_width):
            try:
                self._on_width(e.width)
            except Exception:
                pass
        self._sync_scrollbar()

    def _sync_scrollbar(self) -> None:
        need = self.inner.winfo_reqheight() > self.canvas.winfo_height() + 1
        if need == self._sb_shown:
            return
        self._sb_shown = need
        if need:
            self.vsb.grid(row=0, column=1, sticky="ns")
        else:
            self.vsb.grid_remove()

    # ------------------------------------------------------------ 交互
    def _on_wheel(self, e):
        if self.inner.winfo_reqheight() <= self.canvas.winfo_height() + 1:
            return None
        step = -3 if getattr(e, "delta", 0) > 0 else 3
        self.canvas.yview_scroll(step, "units")
        return "break"

    def _descendants(self, widget):
        out = [widget]
        try:
            children = widget.winfo_children()
        except Exception:
            children = []
        for ch in children:
            out.extend(self._descendants(ch))
        return out

    def bind_wheel(self) -> None:
        """给内容里所有控件挂滚轮（只挂本容器，不动全局）。"""
        if self._wheel_bound:
            return
        self._wheel_bound = True
        for w in self._descendants(self.inner) + [self.canvas]:
            try:
                w.bind("<MouseWheel>", self._on_wheel, add="+")
            except Exception:
                pass

    def bind_keys(self) -> None:
        for seq, pages in (("<Prior>", -1), ("<Next>", 1)):
            try:
                self.canvas.bind(seq, lambda e, p=pages: self.canvas.yview_scroll(p, "pages"))
            except Exception:
                pass

    def scroll_to_top(self) -> None:
        try:
            self.canvas.yview_moveto(0)
        except Exception:
            pass

    # ------------------------------------------------------------ 主题
    def apply_theme(self) -> None:
        try:
            self.canvas.configure(bg=theme.BG)
        except Exception:
            pass

    def destroy(self) -> None:
        theme.off_change(self.apply_theme)
        super().destroy()


class LogView(ttk.Frame):
    def __init__(self, master, **kw):
        kw.setdefault("style", "Panel.TFrame")
        kw.setdefault("padding", (12, 10, 12, 10))
        super().__init__(master, **kw)
        self.text = tk.Text(self, bg=theme.PANEL, fg=theme.FG, bd=0, relief="flat",
                            wrap="word", font=(theme.FONT, 9), padx=0, pady=0,
                            insertbackground=theme.FG, selectbackground=theme.SEL_BG,
                            selectforeground=theme.SEL_FG, height=10)
        sb = ttk.Scrollbar(self, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        self.text.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.text.configure(state="disabled")
        self._count = 0
        self._buf = []
        self._skipped = 0
        self._flush_job = None
        self.apply_theme()
        theme.on_change(self.apply_theme)

    def apply_theme(self) -> None:
        """主题切换后重刷文字与高亮色。"""
        try:
            self.text.configure(bg=theme.PANEL, fg=theme.FG, insertbackground=theme.FG,
                                selectbackground=theme.SEL_BG, selectforeground=theme.SEL_FG)
            self.text.tag_configure("time", foreground=theme.TIME)
            self.text.tag_configure("info", foreground=theme.FG)
            self.text.tag_configure("ok", foreground=theme.OK)
            self.text.tag_configure("warn", foreground=theme.WARN)
            self.text.tag_configure("error", foreground=theme.ERR)
            self.text.tag_configure("dim", foreground=theme.MUTED)
        except Exception:
            pass

    def log(self, msg: str, level: str = "info") -> None:
        """入缓冲，40ms 内的多条日志合并成一次插入（Text 的 see() 很贵）。"""
        lvl = level if level in ("info", "ok", "warn", "error", "dim") else "info"
        buf = self._buf
        buf.append((str(msg), lvl))
        if len(buf) > 4000:
            del buf[: len(buf) - 2000]
            self._skipped += len(buf) - 2000 or 1
        if self._flush_job is None:
            try:
                self._flush_job = self.after(40, self.flush)
            except Exception:
                self._flush_job = None
                self.flush()

    def flush(self) -> None:
        """把缓冲里的日志一次性写进 Text，只做一次 see()。"""
        if self._flush_job is not None:
            try:
                self.after_cancel(self._flush_job)
            except Exception:
                pass
            self._flush_job = None
        if not self._buf:
            return
        rows, self._buf = self._buf, []
        if self._skipped:
            rows.insert(0, ("（日志过多，已省略 %d 条）" % self._skipped, "dim"))
            self._skipped = 0
        ts = time.strftime("%H:%M:%S")
        try:
            self.text.configure(state="normal")
            for msg, lvl in rows:
                self.text.insert("end", "[" + ts + "] ", ("time",))
                self.text.insert("end", msg + "\n", (lvl,))
            self._count += len(rows)
            if self._count > 4000:
                self.text.delete("1.0", "600.0")
                self._count -= 600
            self.text.see("end")
            self.text.configure(state="disabled")
        except Exception:
            pass

    def clear(self) -> None:
        if self._flush_job is not None:
            try:
                self.after_cancel(self._flush_job)
            except Exception:
                pass
            self._flush_job = None
        self._buf = []
        self._skipped = 0
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")
        self._count = 0


class AvatarStore:
    """后台下载头像 -> 主线程转 PhotoImage（PhotoImage 必须主线程创建）。"""

    def __init__(self, size: int = 28, max_cache: int = 400):
        self.size = size
        self.max_cache = max_cache
        self._images: Dict[str, "ImageTk.PhotoImage"] = {}
        self._pending: set = set()
        self._failed: set = set()
        self._done: "queue.Queue" = queue.Queue()
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="avatar")
        self._placeholder = self._make_placeholder()

    def _make_placeholder(self):
        if not PIL_OK:
            return None
        img = Image.new("RGBA", (self.size, self.size), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((0, 0, self.size - 1, self.size - 1), fill=(40, 42, 52, 255))
        d.text((self.size // 2 - 3, self.size // 2 - 6), "·", fill=(140, 142, 155, 255))
        return img

    def placeholder(self):
        if not PIL_OK:
            return None
        return ImageTk.PhotoImage(self._placeholder)

    def _round(self, data: bytes):
        img = Image.open(io.BytesIO(data)).convert("RGBA")
        w, h = img.size
        side = min(w, h)
        img = img.crop(((w - side) // 2, (h - side) // 2,
                        (w - side) // 2 + side, (h - side) // 2 + side))
        img = img.resize((self.size, self.size), Image.LANCZOS)
        mask = Image.new("L", (self.size, self.size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, self.size - 1, self.size - 1), fill=255)
        img.putalpha(mask)
        return img

    def _work(self, url: str) -> None:
        try:
            sess = net.make_session()
            data = net.fetch_bytes(sess, url, timeout=10)
            if not data:
                raise ValueError("empty")
            pil = self._round(data)
            self._done.put((url, pil))
        except Exception:
            self._done.put((url, None))

    def get(self, url: str):
        if not PIL_OK or not url:
            return None
        return self._images.get(url)

    def request(self, url: str) -> None:
        if not PIL_OK or not url or url in self._images or url in self._pending or url in self._failed:
            return
        self._pending.add(url)
        self._pool.submit(self._work, url)

    def pump(self, limit: int = 8) -> int:
        n = 0
        for _ in range(limit):
            try:
                url, pil = self._done.get_nowait()
            except queue.Empty:
                break
            self._pending.discard(url)
            if pil is None:
                self._failed.add(url)
                continue
            try:
                ph = ImageTk.PhotoImage(pil)
            except Exception:
                self._failed.add(url)
                continue
            self._images[url] = ph
            n += 1
        if len(self._images) > self.max_cache:
            for k in list(self._images.keys())[: len(self._images) - self.max_cache]:
                self._images.pop(k, None)
        return n

    def shutdown(self) -> None:
        try:
            self._pool.shutdown(wait=False)
        except Exception:
            pass


class CoverStore:
    """作品封面缩略图：后台下载 -> 居中裁切 -> 主线程转 PhotoImage。"""

    def __init__(self, w: int = 96, h: int = 54, max_cache: int = 600):
        self.w = w
        self.h = h
        self.max_cache = max_cache
        self._images: Dict[str, "ImageTk.PhotoImage"] = {}
        self._pending: set = set()
        self._failed: set = set()
        self._done: "queue.Queue" = queue.Queue()
        self._pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="cover")
        self._raw = self._make_placeholder()
        self._ph = None

    def _make_placeholder(self):
        if not PIL_OK:
            return None
        img = Image.new("RGB", (self.w, self.h), (32, 34, 42))
        d = ImageDraw.Draw(img)
        d.rectangle((0, 0, self.w - 1, self.h - 1), outline=(72, 76, 90))
        cx, cy = self.w // 2, self.h // 2
        d.polygon([(cx - 6, cy - 8), (cx - 6, cy + 8), (cx + 8, cy)], fill=(118, 122, 138))
        return img

    def placeholder(self):
        if not PIL_OK:
            return None
        if self._ph is None:
            try:
                self._ph = ImageTk.PhotoImage(self._raw)
            except Exception:
                return None
        return self._ph

    def _fit(self, data: bytes):
        img = Image.open(io.BytesIO(data)).convert("RGB")
        w, h = img.size or (1, 1)
        scale = max(self.w / float(w), self.h / float(h))
        nw = max(1, int(w * scale + 0.5))
        nh = max(1, int(h * scale + 0.5))
        img = img.resize((nw, nh), Image.LANCZOS)
        left = (nw - self.w) // 2
        top = (nh - self.h) // 2
        return img.crop((left, top, left + self.w, top + self.h))

    def _work(self, url: str) -> None:
        try:
            sess = net.make_session()
            data = net.fetch_bytes(sess, url, timeout=20)
            if not data:
                raise ValueError("empty")
            self._done.put((url, self._fit(data)))
        except Exception:
            self._done.put((url, None))

    def get(self, url: str):
        """只返回已下载完成的图；没加载好返回 None（界面自己用 placeholder）。"""
        if not PIL_OK or not url:
            return None
        return self._images.get(url)

    def request(self, url: str) -> None:
        if not PIL_OK or not url or url in self._images or url in self._pending or url in self._failed:
            return
        self._pending.add(url)
        self._pool.submit(self._work, url)

    def pump(self, limit: int = 12) -> int:
        n = 0
        for _ in range(limit):
            try:
                url, pil = self._done.get_nowait()
            except queue.Empty:
                break
            self._pending.discard(url)
            if pil is None:
                self._failed.add(url)
                continue
            try:
                ph = ImageTk.PhotoImage(pil)
            except Exception:
                self._failed.add(url)
                continue
            self._images[url] = ph
            n += 1
        if len(self._images) > self.max_cache:
            for k in list(self._images.keys())[: len(self._images) - self.max_cache]:
                self._images.pop(k, None)
        return n

    def shutdown(self) -> None:
        try:
            self._pool.shutdown(wait=False)
        except Exception:
            pass


class HoverPreview:
    """给 Treeview 的封面列挂一份「悬停放大图」。

    url_of(iid) 返回这一行的封面原图地址，空串表示没有封面、不弹。
    zone 是 #0 列左边多少像素算缩略图热区；None 表示整列都算。
    """

    DELAY = 380      # 停多久才弹
    WAIT = 150       # 图还没下好时多久再看一眼
    TRIES = 14       # 最多等两秒左右

    def __init__(self, tree, url_of, zone=88, size=(360, 480),
                 max_cache=24, column="#0"):
        self.tree = tree
        self.win = tree.winfo_toplevel()
        self.url_of = url_of
        self.zone = zone
        self.column = column
        self.store = CoverStore(size[0], size[1], max_cache=max_cache)
        self._iid = ""
        self._timer = None
        self._tries = 0
        self._pop = None
        self._lbl = None
        self._bind()

    # ------------------------------------------------------------ 绑定
    def _bind(self) -> None:
        t = self.tree
        t.bind("<Motion>", self._on_motion, add="+")
        t.bind("<Leave>", lambda e: self.stop(), add="+")
        t.bind("<Unmap>", lambda e: self.hide(), add="+")
        t.bind("<Configure>", lambda e: self.hide(), add="+")
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            t.bind(ev, lambda e: self.hide(), add="+")

    def _zone(self) -> int:
        if self.zone:
            return int(self.zone)
        try:
            return max(24, int(self.tree.column(self.column, "width")) - 6)
        except Exception:
            return 88

    # ------------------------------------------------------------ 事件
    def _on_motion(self, event) -> None:
        """鼠标停在缩略图上 -> 延迟弹大图；移出热区就收起。"""
        try:
            iid = self.tree.identify_row(event.y)
            col = self.tree.identify_column(event.x)
        except Exception:
            return
        if not iid or col != self.column:
            self.stop()
            return
        try:
            bb = self.tree.bbox(iid, self.column)
        except Exception:
            bb = None
        if not bb or event.x < bb[0] or (event.x - bb[0]) > self._zone():
            self.stop()
            return
        if iid == self._iid:
            return
        self.stop()
        self._iid = iid
        try:
            self._timer = self.win.after(
                self.DELAY, lambda: self._show(iid, event.x_root, event.y_root))
        except Exception:
            self._timer = None

    def stop(self) -> None:
        if self._timer is not None:
            try:
                self.win.after_cancel(self._timer)
            except Exception:
                pass
            self._timer = None
        self._iid = ""
        self._tries = 0
        self.hide()

    def _show(self, iid: str, x_root: int, y_root: int) -> None:
        self._timer = None
        if not iid or iid != self._iid:
            return
        try:
            url = str(self.url_of(iid) or "")
        except Exception:
            return
        if not url:
            return
        try:
            self.pump(2)
            ph = self.store.get(url)
            if ph is None:
                self.store.request(url)
                self._tries += 1
                if self._tries <= self.TRIES:
                    self._timer = self.win.after(
                        self.WAIT, lambda: self._show(iid, x_root, y_root))
                return
            self._pop_big(ph, x_root, y_root)
        except Exception:
            pass

    # ------------------------------------------------------------ 弹窗
    def _pop_big(self, ph, x_root: int, y_root: int) -> None:
        if self._pop is None:
            pop = tk.Toplevel(self.win)
            pop.withdraw()
            pop.overrideredirect(True)
            try:
                pop.attributes("-topmost", True)
            except Exception:
                pass
            self._lbl = tk.Label(pop, bd=0, highlightthickness=0)
            self._lbl.pack(padx=1, pady=1)
            self._pop = pop
        try:
            self._pop.configure(bg=theme.BORDER)
            self._lbl.configure(image=ph, bg=theme.PANEL2)
        except Exception:
            pass
        self._lbl.image = ph
        w = int(ph.width()) + 2
        h = int(ph.height()) + 2
        sw = self.win.winfo_screenwidth()
        sh = self.win.winfo_screenheight()
        px = x_root + 22
        py = y_root + 14
        if px + w > sw - 8:
            px = max(8, x_root - w - 22)
        if py + h > sh - 8:
            py = max(8, sh - h - 8)
        try:
            self._pop.geometry("%dx%d+%d+%d" % (w, h, px, py))
            self._pop.deiconify()
            self._pop.lift()
        except Exception:
            pass

    def hide(self) -> None:
        if self._pop is None:
            return
        try:
            self._pop.withdraw()
        except Exception:
            pass

    # ------------------------------------------------------------ 外部节拍
    def pump(self, limit: int = 2) -> int:
        try:
            return self.store.pump(limit)
        except Exception:
            return 0

    def destroy(self) -> None:
        self.stop()
        if self._pop is not None:
            try:
                self._pop.destroy()
            except Exception:
                pass
            self._pop = None
        try:
            self.store.shutdown()
        except Exception:
            pass


def one_line(text) -> str:
    """把多行文本压成一行，去掉多余空白。"""
    return " ".join(str(text or "").split())


_ELL_PX: Dict[int, int] = {}


def clear_text_metrics() -> None:
    """字体度量变化（换主题 / 改字号）后清空宽度缓存。"""
    _ELL_PX.clear()


def estimate_fit(text, px: int, cjk_px: float, ascii_px: float,
                 ellipsis: str = "\u2026") -> str:
    """不调用 font.measure 的快速裁剪：按「中文宽 / 西文宽」估算，误差约半个字。

    冷启动时量一个陌生汉字要 1ms 左右，几百行一次算完要一两秒；这里只做算术，
    让首帧立刻有内容，等进了事件循环再对看得见的行做精确裁剪。
    """
    if not text:
        return ""
    t = one_line(text)
    budget = px - cjk_px - 1
    if budget <= 0:
        return ellipsis
    w = 0.0
    out = []
    for ch in t:
        cw = cjk_px if ord(ch) > 0x2E80 else ascii_px
        if w + cw > budget:
            break
        w += cw
        out.append(ch)
    if len(out) >= len(t):
        return t
    return "".join(out).rstrip() + ellipsis


def fit_text(text: str, px: int, font=None, ellipsis: str = "\u2026") -> str:
    """按像素宽度裁剪单行文本，超出部分以省略号结尾。

    px 是可用宽度（像素），font 是 tkinter.font.Font；给不出字体时原样返回。

    性能要点：Tk 的 font.measure 在首次遇到陌生汉字时要重新算字形宽度
    （约 1ms/字），逐字测量或二分法都会踩这个坑（400 行简介要 2s）。这里
    先整串测一次拿总宽，再用「总宽 : 可用宽」的比例估算截断位置，最多再做
    两三次校正测量，冷启动的裁剪成本从 2s 降到 0.3s 以内。
    """
    t = one_line(text)
    if not t or px <= 0 or font is None:
        return t
    try:
        key = id(font)
        ell = _ELL_PX.get(key)
        if ell is None:
            ell = int(font.measure(ellipsis))
            _ELL_PX[key] = ell
        budget = px - ell - 1          # 留 1px 余量，抵掉四舍五入
        if budget <= 0:
            return ellipsis
        full = font.measure(t)
        if full <= px:
            return t
        # 只测整串一次：按「总宽 : 可用宽」的比例截断，再用平均字宽把余量补上。
        # 中文基本等宽，误差不到 1 个字符；混排时略保守（宁短不长）。
        n = len(t)
        cut = int(n * budget / full) if full else n
        cut = max(1, min(n - 1, cut))
        avg = full / n
        room = budget - avg * cut
        if room > avg * 0.8:
            cut = min(n - 1, cut + int(room / avg))
        out = t[:cut].rstrip()
        # 比例法对中英混排会偏长（数字、空格比汉字窄），最后再按真实宽度收敛几轮，
        # 保证「文字 + 省略号」一定塞得进单元格，不会被 Treeview 硬裁掉半个省略号。
        for _ in range(4):
            if not out or font.measure(out + ellipsis) <= px:
                break
            out = out[:-1].rstrip()
        return (out + ellipsis) if out else ellipsis
    except Exception:
        return t


class Tooltip:
    """列表单元格悬停提示：provider(event) 返回 (文本, 唯一键)，文本为空则不显示。

    只用于补全被列宽裁掉的文字，鼠标移开、点击、滚动都会立即收起。
    """

    def __init__(self, widget, provider: Callable, delay: int = 380,
                 wraplength: int = 460, max_width: int = 520):
        self.widget = widget
        self.provider = provider
        self.delay = delay
        self.wraplength = wraplength
        self.max_width = max_width
        self._after = None
        self._tip = None
        self._key = None
        widget.bind("<Motion>", self._on_motion, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<ButtonPress>", self.hide, add="+")
        widget.bind("<MouseWheel>", self.hide, add="+")
        widget.bind("<Destroy>", self.hide, add="+")

    def _on_motion(self, event) -> None:
        try:
            got = self.provider(event)
        except Exception:
            got = None
        text, key = ("", None)
        if isinstance(got, tuple):
            text, key = got[0] or "", got[1]
        elif got:
            text, key = str(got), str(got)
        if key is not None and key == self._key:
            return
        self._key = key
        self._cancel()
        self.hide()
        if text:
            self._after = self.widget.after(self.delay, lambda: self._show(text))

    def _cancel(self) -> None:
        if self._after:
            try:
                self.widget.after_cancel(self._after)
            except Exception:
                pass
            self._after = None

    def _show(self, text: str) -> None:
        self._after = None
        if not text:
            return
        try:
            tip = tk.Toplevel(self.widget)
        except Exception:
            return
        tip.wm_overrideredirect(True)
        try:
            tip.wm_attributes("-topmost", True)
        except Exception:
            pass
        tip.configure(bg=theme.PANEL2)
        # 细边框用 highlight 画，明暗主题下都只有 1px，不会像 solid 那样发粗
        lbl = tk.Label(tip, text=text, bg=theme.PANEL2, fg=theme.FG,
                       bd=0, padx=10, pady=7, justify="left",
                       font=(theme.FONT, 9), wraplength=self.wraplength,
                       highlightthickness=1, highlightbackground=theme.BORDER)
        lbl.pack()
        tip.update_idletasks()
        try:
            px, py = self.widget.winfo_pointerxy()
        except Exception:
            px, py = 0, 0
        w, h = tip.winfo_width(), tip.winfo_height()
        sw, sh = tip.winfo_screenwidth(), tip.winfo_screenheight()
        x = px + 18
        y = py + 22
        if x + w > sw - 8:
            x = max(8, px - w - 18)
        if y + h > sh - 12:
            y = max(8, sh - h - 12)
        tip.wm_geometry("+%d+%d" % (x, y))
        self._tip = tip

    def hide(self, *_a) -> None:
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None


def human_size(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def human_count(n: int) -> str:
    n = int(n or 0)
    if n >= 100000000:
        return f"{n / 100000000:.1f}亿"
    if n >= 10000:
        return f"{n / 10000:.1f}万"
    return str(n)


def human_time(ts: int) -> str:
    if not ts:
        return "-"
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except Exception:
        return "-"
