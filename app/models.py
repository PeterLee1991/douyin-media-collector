# -*- coding: utf-8 -*-
"""数据模型与抖音 JSON 解析。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# media_type: 4 = 视频, 2/68/... = 图集（有 images 字段即为图集）
AWEME_TYPE_VIDEO = "video"
AWEME_TYPE_IMAGES = "images"


def _first_url(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ""
    for key in ("url_list", "urlList"):
        urls = obj.get(key) or []
        for u in urls:
            if u:
                return str(u)
    return ""


def _urls_of(obj: Any) -> List[str]:
    if not isinstance(obj, dict):
        return []
    out: List[str] = []
    for key in ("url_list", "urlList", "download_url_list", "downloadUrlList"):
        for u in obj.get(key) or []:
            if u and u not in out:
                out.append(str(u))
    return out


@dataclass
class Media:
    index: int
    kind: str                 # video / image
    urls: List[str] = field(default_factory=list)
    width: int = 0
    height: int = 0
    size: int = 0
    bitrate: int = 0
    gear: str = ""
    codec: str = ""
    save_ext: str = ""       # 用户选择的保存格式（图片），空 = 按 URL 嗅探

    @property
    def url(self) -> str:
        return self.urls[0] if self.urls else ""

    @property
    def ext(self) -> str:
        if self.kind == "video":
            return self.save_ext or "mp4"
        if self.save_ext:
            return self.save_ext
        low = self.url.lower().split("?")[0]
        for ext in (".jpeg", ".jpg", ".png", ".webp", ".gif", ".heic"):
            if low.endswith(ext):
                return ext.lstrip(".")
        return "jpg"

    @property
    def pixels(self) -> int:
        return max(0, self.width) * max(0, self.height)


@dataclass
class Author:
    sec_uid: str
    nickname: str = ""
    unique_id: str = ""
    avatar: str = ""
    signature: str = ""
    follower_count: int = 0
    aweme_count: int = 0
    uid: str = ""
    source: str = "manual"
    monitor: bool = False
    last_sync: int = 0
    follow_rank: int = 0     # 关注列表里的先后序号：1 = 最近关注，0 = 未知（手动添加等）

    @property
    def display(self) -> str:
        return self.nickname or self.unique_id or self.sec_uid[:16]


@dataclass
class Aweme:
    aweme_id: str
    sec_uid: str
    desc: str = ""
    create_time: int = 0
    kind: str = AWEME_TYPE_VIDEO
    cover: str = ""
    duration: int = 0
    statistics: Dict[str, Any] = field(default_factory=dict)
    medias: List[Media] = field(default_factory=list)

    @property
    def n_media(self) -> int:
        return len(self.medias)


def _codec_tag(play_addr: Dict[str, Any], item: Dict[str, Any] = None) -> str:
    item = item or {}
    if item.get("is_h265") or item.get("is_bytevc1"):
        return "hevc"
    if item.get("is_h264"):
        return "h264"
    for u in play_addr.get("url_list") or []:
        lu = str(u).lower()
        if "hvc1" in lu or "bytevc1" in lu or "hevc" in lu:
            return "hevc"
        if "avc1" in lu or "h264" in lu:
            return "h264"
    return ""


def video_candidates(video: Dict[str, Any]) -> List[Media]:
    """把 video 节点展开成候选清晰度列表。"""
    cands: List[Media] = []
    seen: set = set()

    def push(urls, w, h, size, bitrate, gear, codec):
        urls = [u for u in urls if u]
        if not urls:
            return
        key = urls[0].split("?")[0]
        if key in seen:
            return
        seen.add(key)
        cands.append(Media(index=0, kind="video", urls=urls,
                           width=int(w or 0), height=int(h or 0),
                           size=int(size or 0), bitrate=int(bitrate or 0),
                           gear=str(gear or ""), codec=str(codec or "")))

    vw = video.get("width") or 0
    vh = video.get("height") or 0

    for item in video.get("bit_rate") or []:
        if not isinstance(item, dict):
            continue
        pa = item.get("play_addr") or {}
        push(_urls_of(pa),
             pa.get("width") or vw, pa.get("height") or vh,
             pa.get("data_size") or 0, item.get("bit_rate") or 0,
             item.get("gear_name") or "", _codec_tag(pa, item))

    for key, gear in (("play_addr_h264", "source_h264"),
                      ("play_addr", "source"),
                      ("play_addr_265", "source_hevc"),
                      ("download_addr", "download")):
        obj = video.get(key)
        if isinstance(obj, dict):
            push(_urls_of(obj),
                 obj.get("width") or vw, obj.get("height") or vh,
                 obj.get("data_size") or 0,
                 obj.get("bit_rate") or video.get("bit_rate_total") or 0,
                 gear, _codec_tag(obj))
    return cands


def pick_best_video(video: Dict[str, Any], prefer: str = "auto") -> Optional[Media]:
    cands = video_candidates(video)
    if not cands:
        return None
    if prefer == "h264":
        h264 = [c for c in cands if c.codec == "h264"]
        pool = h264 or cands
        pool.sort(key=lambda c: (c.pixels, c.bitrate, c.size), reverse=True)
        return pool[0]
    if prefer == "bitrate":
        cands.sort(key=lambda c: (c.bitrate, c.pixels, c.size), reverse=True)
        return cands[0]
    # auto: 分辨率优先，同分辨率比码率
    cands.sort(key=lambda c: (c.pixels, c.bitrate, c.size), reverse=True)
    return cands[0]


def parse_images(images: List[Dict[str, Any]]) -> List[Media]:
    out: List[Media] = []
    for i, img in enumerate(images or []):
        if not isinstance(img, dict):
            continue
        urls = _urls_of(img)
        if not urls:
            continue
        # 原图通常是不带 ~tplv 处理参数的那条，放到最前面
        raw = [u for u in urls if "~tplv" not in u]
        ordered = raw + [u for u in urls if u not in raw]
        out.append(Media(index=i + 1, kind="image", urls=ordered,
                         width=int(img.get("width") or 0),
                         height=int(img.get("height") or 0),
                         size=int(img.get("data_size") or 0)))
    return out


def parse_aweme(raw: Dict[str, Any], prefer_quality: str = "auto",
                author_hint: Optional[Author] = None) -> Optional[Aweme]:
    if not isinstance(raw, dict):
        return None
    aweme_id = str(raw.get("aweme_id") or raw.get("awemeId") or "").strip()
    if not aweme_id:
        return None
    author = raw.get("author") or {}
    sec_uid = str(author.get("sec_uid") or (author_hint.sec_uid if author_hint else ""))
    video = raw.get("video") or {}
    images = raw.get("images") or []

    medias: List[Media] = []
    if images:
        medias = parse_images(images)
        kind = AWEME_TYPE_IMAGES
    else:
        best = pick_best_video(video, prefer_quality)
        medias = [best] if best else []
        kind = AWEME_TYPE_VIDEO

    cover = _first_url(video.get("cover")) or _first_url(video.get("origin_cover"))
    if not cover and images:
        cover = _first_url(images[0]) if isinstance(images[0], dict) else ""

    stat = raw.get("statistics") or {}
    return Aweme(
        aweme_id=aweme_id,
        sec_uid=sec_uid,
        desc=str(raw.get("desc") or "").strip(),
        create_time=int(raw.get("create_time") or 0),
        kind=kind,
        cover=cover,
        duration=int((video.get("duration") or 0) // 1000) if video.get("duration") else 0,
        statistics={k: stat.get(k) for k in ("digg_count", "comment_count", "collect_count", "share_count", "play_count")
                    if isinstance(stat, dict)},
        medias=medias,
    )


def parse_author(raw: Dict[str, Any], source: str = "manual") -> Optional[Author]:
    if not isinstance(raw, dict):
        return None
    sec_uid = str(raw.get("sec_uid") or "").strip()
    if not sec_uid:
        return None
    avatar = _first_url(raw.get("avatar_larger")) or _first_url(raw.get("avatar_thumb")) \
        or _first_url(raw.get("avatar_medium"))
    return Author(
        sec_uid=sec_uid,
        nickname=str(raw.get("nickname") or "").strip(),
        unique_id=str(raw.get("unique_id") or raw.get("short_id") or "").strip(),
        avatar=avatar,
        signature=str(raw.get("signature") or "").strip(),
        follower_count=int(raw.get("follower_count") or 0),
        aweme_count=int(raw.get("aweme_count") or 0),
        uid=str(raw.get("uid") or ""),
        source=source,
    )
