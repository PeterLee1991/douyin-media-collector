# -*- coding: utf-8 -*-
"""抖音博主媒体采集器 —— 启动入口。

用法：
    python main.py              启动图形界面
    python main.py --selftest   打印运行环境自检信息后退出（打包排障用）
    python main.py --selftest --browser   额外启动一次浏览器验证 Playwright
"""
from __future__ import annotations

import os
import sys
import time
import traceback


def _app_dir() -> str:
    """源码运行时是项目根；打包后是 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


sys.path.insert(0, _app_dir())


def _patch_std() -> None:
    """windowed 打包时没有 stdout / stderr，任何 print 都会炸。"""
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            try:
                setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
            except Exception:
                pass


def _fatal(msg: str) -> None:
    _patch_std()
    try:
        print(msg)
    except Exception:
        pass
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("抖音媒体采集器 · 启动失败", msg)
        root.destroy()
    except Exception:
        pass


def _crash_log(text: str) -> str:
    """把崩溃信息写到 data/crash.log（exe 目录优先，退 %LOCALAPPDATA%）。"""
    stamp = "=== " + time.strftime("%Y-%m-%d %H:%M:%S") + " ===\n" + text + "\n"
    bases = [_app_dir(), os.environ.get("LOCALAPPDATA") or "",
             os.environ.get("TEMP") or ""]
    for base in bases:
        if not base:
            continue
        try:
            d = os.path.join(base, "data")
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, "crash.log")
            with open(p, "a", encoding="utf-8") as f:
                f.write(stamp)
            return p
        except Exception:  # noqa: BLE001
            continue
    return ""


def selftest(with_browser: bool = False) -> int:
    _patch_std()
    print("FROZEN", bool(getattr(sys, "frozen", False)))
    print("EXE", sys.executable)
    print("PYTHON", sys.version.split()[0])
    print("MEIPASS", getattr(sys, "_MEIPASS", ""))
    from app import config
    print("BASE_DIR", config.BASE_DIR)
    print("DATA_DIR", config.DATA_DIR)
    ok_write = True
    try:
        config.ensure_dirs()
        probe = config.DATA_DIR / ".selftest"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except Exception as exc:  # noqa: BLE001
        ok_write = False
        print("DATA_WRITE_FAIL", exc)
    print("DATA_WRITABLE", ok_write)
    cfg = config.load_config()
    print("CONFIG_KEYS", len(cfg), "save_root", cfg.get("save_root"))
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        root.update()
        print("TK", root.tk.call("info", "patchlevel"))
        root.destroy()
    except Exception as exc:  # noqa: BLE001
        print("TK_FAIL", exc)
    try:
        import PIL
        print("PILLOW", PIL.__version__)
    except Exception as exc:  # noqa: BLE001
        print("PIL_FAIL", exc)
    try:
        from playwright._impl._driver import compute_driver_executable
        driver = compute_driver_executable()
        parts = driver if isinstance(driver, (list, tuple)) else (driver,)
        print("DRIVER", parts)
        print("DRIVER_EXISTS", all(os.path.exists(str(p)) for p in parts))
    except Exception as exc:  # noqa: BLE001
        print("DRIVER_FAIL", exc)
    if with_browser:
        try:
            from app.browser import BrowserSession
            b = BrowserSession(cfg)
            b.ensure()
            print("BROWSER", b._channel, "alive", b.alive())
            b.close()
        except Exception as exc:  # noqa: BLE001
            print("BROWSER_FAIL", exc)
    return 0


def probe() -> int:
    """打包排障：分阶段构造界面，定位原生崩溃点。"""
    _patch_std()

    def p(msg: str) -> None:
        print("PROBE", msg, flush=True)

    try:
        import tkinter as tk
        p("import tkinter")
        root = tk.Tk()
        p("tk.Tk")
        root.geometry("400x300")
        root.update()
        p("update")
        from app.ui import theme
        theme.apply(root, "light")
        p("theme.apply")
        from app.ui.widgets import AvatarStore, CoverStore
        p("import widgets")
        from app.ui.main_window import MainWindow
        p("import MainWindow")
        win = MainWindow()
        p("MainWindow()")
        win.update()
        p("win.update")
        win.after(1200, win.destroy)
        win.mainloop()
        p("mainloop exit")
        return 0
    except BaseException:  # noqa: BLE001
        import traceback
        p("EXC\n" + traceback.format_exc())
        return 1


def main() -> int:
    _patch_std()
    args = [a.lower() for a in sys.argv[1:]]
    if "--selftest" in args:
        return selftest("--browser" in args)
    if "--probe" in args:
        return probe()
    try:
        import tkinter  # noqa: F401
    except Exception:
        _fatal("缺少 tkinter，无法启动图形界面。")
        return 1
    try:
        from app.ui.main_window import run
        run()
        return 0
    except BaseException:  # noqa: BLE001
        tb = traceback.format_exc()
        path = _crash_log(tb)
        _fatal(tb[-1400:] + (("\n\n详细日志：\n" + path) if path else ""))
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        _patch_std()
        traceback.print_exc()
        if not getattr(sys, "frozen", False):
            try:
                input("\n启动失败，按回车退出…")
            except Exception:
                pass
        else:
            _fatal(traceback.format_exc(limit=3))
        sys.exit(1)
