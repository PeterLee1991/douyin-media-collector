# -*- coding: utf-8 -*-
"""配置读写。"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict


def _resolve_base_dir() -> Path:
    """数据目录的根。

    源码运行：项目根目录。
    打包运行（PyInstaller）：优先 exe 所在目录（便携版，数据跟着 exe 走）；
    该目录不可写（装进了 Program Files）就退到 %LOCALAPPDATA%\\DouyinCollector。
    环境变量 DOUYIN_COLLECTOR_HOME 可以强制指定。
    """
    env = (os.environ.get("DOUYIN_COLLECTOR_HOME") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        try:
            probe = exe_dir / ".dsc_write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return exe_dir
        except Exception:
            local = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
            return Path(local) / "DouyinCollector"
    return Path(__file__).resolve().parent.parent


BASE_DIR = _resolve_base_dir()
DATA_DIR = BASE_DIR / "data"
STATE_FILE = DATA_DIR / "browser_state.json"
COOKIE_FILE = DATA_DIR / "cookie.txt"
DB_FILE = DATA_DIR / "library.db"
CONFIG_FILE = DATA_DIR / "config.json"
LOG_DIR = DATA_DIR / "logs"
CACHE_DIR = DATA_DIR / "cache"

DEFAULT_SAVE_ROOT = str(Path.home() / "Videos" / "DouyinCollector")

DEFAULT_CONFIG: Dict[str, Any] = {
    "save_root": DEFAULT_SAVE_ROOT,
    "path_template": "{nickname}/{YYYY}-{MM}/{aweme_id}_{idx}.{ext}",
    "download_threads": 4,
    "video_quality": "auto",          # auto | bitrate | h264
    "image_format": "jpg",           # original | jpg | png | webp（图集图片保存格式）
    "save_cover": False,
    "save_meta": True,
    "save_avatar": False,
    "monitor_interval_min": 15,
    "monitor_jitter_sec": 90,
    "browser_channel": "chrome",
    "headless": False,
    "skip_existing": True,
    "max_items_per_run": 0,           # 0 = 不限
    "request_timeout": 40,
    "retry": 3,
    "scroll_pause_ms": 1600,
    "page_idle_rounds": 4,
    "chapter_download": False,
    "concurrent_authors": 1,
    "auto_open_folder": False,
    "keep_browser_open": True,
    "theme": "auto",                  # dark | light | auto（跟随系统）
    # 喜欢 / 收藏下载的存放方式：在存储根目录下按来源建「喜欢」「收藏」子目录，
    # 并可选分类层级（author_time | author | time | flat | main）
    "fav_own_folder": True,
    "fav_layout": "author_time",
}

_LOCK = threading.RLock()
_cache: Dict[str, Any] = {}


def ensure_dirs() -> None:
    for d in (DATA_DIR, LOG_DIR, CACHE_DIR):
        d.mkdir(parents=True, exist_ok=True)


def load_config() -> Dict[str, Any]:
    with _LOCK:
        if _cache:
            return dict(_cache)
        ensure_dirs()
        cfg = dict(DEFAULT_CONFIG)
        if CONFIG_FILE.exists():
            try:
                raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cfg.update({k: v for k, v in raw.items() if k in DEFAULT_CONFIG})
            except Exception:
                pass
        else:
            try:  # 首次运行落一份可编辑的默认配置
                CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
            except Exception:
                pass
        _cache.update(cfg)
        return dict(cfg)


def save_config(cfg: Dict[str, Any]) -> None:
    with _LOCK:
        ensure_dirs()
        clean = {k: cfg.get(k, DEFAULT_CONFIG[k]) for k in DEFAULT_CONFIG}
        CONFIG_FILE.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        _cache.clear()
        _cache.update(clean)


def get(key: str, default: Any = None) -> Any:
    return load_config().get(key, default)


def set_value(key: str, value: Any) -> None:
    cfg = load_config()
    cfg[key] = value
    save_config(cfg)


def save_root_resolved() -> Path:
    root = load_config().get("save_root") or DEFAULT_SAVE_ROOT
    p = Path(os.path.expandvars(os.path.expanduser(str(root))))
    p.mkdir(parents=True, exist_ok=True)
    return p
