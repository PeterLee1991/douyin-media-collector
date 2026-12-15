# -*- coding: utf-8 -*-
"""存储路径模板。

模板示例：

    {nickname}/{YYYY}-{MM}/{aweme_id}_{idx}.{ext}

可用变量：
    nickname  unique_id  sec_uid  desc  aweme_id  idx  ext  kind/type
    date(YYYY-MM-DD) YYYY year MM month DD day HH mm time(HHMMSS) quality
"""
from __future__ import annotations

import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from .models import Author, Aweme, Media

_ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t\x00-\x1f]')
_MULTI_SPACE = re.compile(r"\s+")

DEFAULT_TEMPLATE = "{nickname}/{YYYY}-{MM}/{aweme_id}_{idx}.{ext}"

# 设置里「路径预览」用的假想根目录，只用于拼示例，不落盘。
PREVIEW_ROOT = str(Path.home() / "Videos" / "DouyinCollector")

TEMPLATE_VARS = ["nickname", "unique_id", "sec_uid", "desc", "aweme_id", "idx", "ext",
                 "kind", "type", "quality", "date", "YYYY", "year", "MM", "month",
                 "DD", "day", "HH", "mm", "time"]

# (名称, 模板)。名称同时作为设置里的「保存格式」下拉项。
PRESETS = [
    ("按博主 + 年月（推荐）", "{nickname}/{YYYY}-{MM}/{aweme_id}_{idx}.{ext}"),
    ("按博主 + 日期", "{nickname}/{YYYY}-{MM}-{DD}/{aweme_id}_{idx}.{ext}"),
    ("按博主 + 年月 + 类型", "{nickname}/{YYYY}-{MM}/{type}/{aweme_id}_{idx}.{ext}"),
    ("按博主分类（不按月）", "{nickname}/{aweme_id}_{idx}.{ext}"),
    ("按年份归档", "{YYYY}/{nickname}/{aweme_id}_{idx}.{ext}"),
    ("按类型 + 年月", "{type}/{YYYY}-{MM}/{nickname}_{aweme_id}_{idx}.{ext}"),
    ("博主 + 文案 + 年月", "{nickname}/{YYYY}-{MM}/{aweme_id}_{desc}_{idx}.{ext}"),
    ("全部平铺", "{YYYY}-{MM}/{nickname}_{aweme_id}_{idx}.{ext}"),
]


# 喜欢 / 收藏下载：在存储根目录下按来源建的两级文件夹
FAV_DIRS = {"liked": "喜欢", "collected": "收藏"}

# 喜欢 / 收藏的分类方式（设置下拉的标签 → 值）
FAV_LAYOUTS = [
    ("博主 + 时间", "author_time"),
    ("仅按博主", "author"),
    ("仅按时间", "time"),
    ("全部平铺", "flat"),
    ("跟随主目录模板", "main"),
]

_FAV_TEMPLATES = {
    "author_time": "{nickname}/{YYYY}-{MM}/{aweme_id}_{idx}.{ext}",
    "author": "{nickname}/{aweme_id}_{idx}.{ext}",
    "time": "{YYYY}-{MM}/{aweme_id}_{idx}.{ext}",
    "flat": "{aweme_id}_{idx}.{ext}",
}


def fav_template(layout: str) -> str:
    """喜欢 / 收藏专用的目录模板；返回空串表示沿用主模板。"""
    return _FAV_TEMPLATES.get(str(layout or "").strip().lower(), "")


def fav_root(root: Path, source: str, own_folder: bool = True) -> Path:
    """喜欢 / 收藏的下载根：<存储根目录>\喜欢 或 \收藏。"""
    root = Path(root)
    if not own_folder:
        return root
    name = FAV_DIRS.get(str(source or "").strip().lower())
    return (root / name) if name else root


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def sanitize(name: str, max_len: int = 60) -> str:
    s = _ILLEGAL.sub("_", str(name or "")).strip(" ._")
    s = _MULTI_SPACE.sub(" ", s).strip()
    if len(s) > max_len:
        s = s[:max_len].rstrip(" ._")
    return s or "untitled"


def sanitize_filename(name: str, max_len: int = 150) -> str:
    s = _ILLEGAL.sub("_", str(name or "")).strip(" .")
    s = _MULTI_SPACE.sub(" ", s)
    if len(s) > max_len:
        stem, dot, ext = s.rpartition(".")
        if dot and len(ext) <= 6:
            s = stem[: max_len - len(ext) - 1].rstrip(" ._") + "." + ext
        else:
            s = s[:max_len].rstrip(" ._")
    return s or "untitled"


def _ts_parts(ts: int) -> Dict[str, str]:
    if not ts:
        ts = int(time.time())
    try:
        dt = datetime.fromtimestamp(ts)
    except Exception:
        dt = datetime.now()
    return {
        "date": dt.strftime("%Y-%m-%d"),
        "YYYY": dt.strftime("%Y"), "year": dt.strftime("%Y"),
        "MM": dt.strftime("%m"), "month": dt.strftime("%m"),
        "DD": dt.strftime("%d"), "day": dt.strftime("%d"),
        "HH": dt.strftime("%H"), "mm": dt.strftime("%M"),
        "time": dt.strftime("%H%M%S"),
    }


def _ctx(author: Author, aweme: Aweme, media: Media = None) -> Dict[str, str]:
    ctx: Dict[str, str] = {
        "nickname": sanitize(author.nickname or author.sec_uid[:12], 40),
        "unique_id": sanitize(author.unique_id or "no_id", 40),
        "sec_uid": sanitize(author.sec_uid, 40),
        "aweme_id": aweme.aweme_id,
        "desc": sanitize(aweme.desc, 30),
        "kind": aweme.kind,
        "type": aweme.kind,
        "idx": "01",
        "ext": media.ext if media else "mp4",
        "quality": (media.gear if media else "") or "",
    }
    ctx.update(_ts_parts(aweme.create_time))
    return ctx


def _template_segments(template: str) -> List[str]:
    tpl = (template or DEFAULT_TEMPLATE).replace("\\", "/")
    return [s for s in tpl.split("/") if s.strip()]


def build_dir(root: Path, template: str, author: Author, aweme: Aweme) -> Path:
    """只返回目录（跳过含 {ext} 的文件名段）。"""
    ctx = _ctx(author, aweme)
    path = Path(root)
    for seg in _template_segments(template):
        if "{ext}" in seg:
            continue
        try:
            out = seg.format_map(_SafeDict(ctx))
        except Exception:
            out = seg
        out = sanitize(out, 80)
        if out and out not in (".", ".."):
            path = path / out
    return path


def build_file_path(root: Path, template: str, author: Author, aweme: Aweme,
                    media: Media) -> Path:
    d = build_dir(root, template, author, aweme)
    ctx = _ctx(author, aweme, media)
    ctx["idx"] = f"{media.index:02d}" if media.index else "01"
    ext = media.ext

    last = ""
    for seg in _template_segments(template):
        if "{ext}" in seg:
            last = seg
    if last:
        try:
            fname = last.format_map(_SafeDict(ctx))
        except Exception:
            fname = ""
        fname = sanitize_filename(fname, 150)
        if fname and not fname.lower().endswith("." + ext.lower()):
            stem = fname.rsplit(".", 1)[0] if "." in fname else fname
            fname = f"{stem}.{ext}"
        if fname != "untitled":
            return d / fname

    if media.kind == "video":
        stem = aweme.aweme_id
    else:
        stem = f"{aweme.aweme_id}_{media.index:02d}"
    return d / f"{stem}.{ext}"


def preview(template: str, author_nickname: str = "示例博主",
            aweme_id: str = "7300000000000000000", idx: int = 1,
            kind: str = "video", desc: str = "示例标题",
            img_ext: str = "jpg") -> str:
    a = Author(sec_uid="MS4wLjABAAAAexample", nickname=author_nickname, unique_id="demo")
    aw = Aweme(aweme_id=aweme_id, sec_uid=a.sec_uid, desc=desc,
               create_time=int(time.time()), kind=kind)
    m = Media(index=idx, kind=kind, urls=["https://x/y.mp4"],
              save_ext=("mp4" if kind == "video" else img_ext))
    try:
        return str(build_file_path(Path(PREVIEW_ROOT), template, a, aw, m))
    except Exception:
        return template
