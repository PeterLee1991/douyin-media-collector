# -*- coding: utf-8 -*-
"""图片格式转换：把抖音图集下载下来的 webp 转成 JPG / PNG / WebP。

抖音图集的原图 URL 基本都带 ~tplv-...:q75.webp 处理参数，直接下载得到 webp。
这里用 Pillow 做一次本地转码，让用户可以自选保存格式。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Tuple

try:
    from PIL import Image, ImageOps
    PIL_OK = True
except Exception:  # noqa: BLE001
    Image = ImageOps = None  # type: ignore
    PIL_OK = False

TARGETS = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}
EXT_OF = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}
SUPPORTED = ("jpg", "png", "webp")
ORIGINAL = ("original", "raw", "none", "")

JPEG_QUALITY = 92
WEBP_QUALITY = 95


def ext_for(key: str, default: str = "") -> str:
    """把用户设置归一化成扩展名；original / 空 / 非法值 → default。"""
    k = str(key or "").strip().lower()
    if k in ORIGINAL:
        return default
    return EXT_OF.get(TARGETS.get(k, ""), default)


def fmt_of(key: str) -> str:
    """把用户设置归一化成 PIL 格式名（JPEG / PNG / WEBP），非法返回空串。"""
    return TARGETS.get(str(key or "").strip().lower(), "")


def sniff(path: Path) -> str:
    """返回真实图片格式（JPEG / PNG / WEBP / GIF …），读不出来返回空串。"""
    if not PIL_OK:
        return ""
    try:
        with Image.open(str(path)) as im:
            return str(im.format or "").upper()
    except Exception:  # noqa: BLE001
        return ""


def needs_convert(path: Path, key: str) -> bool:
    """扩展名与目标格式不一致就需要转换（不读文件内容，快）。"""
    fmt = fmt_of(key)
    if not fmt:
        return False
    return Path(path).suffix.lower() != "." + EXT_OF[fmt]


def convert(src: Path, key: str, dst: Path = None) -> Tuple[bool, str]:
    """把 src 转成 key 指定的格式，返回 (ok, err)。

    dst 为空时就地转换（同目录、同 stem）；给了 dst 则写到 dst（源文件删除）。
    已是目标格式时不重编码，只按需要改名。
    """
    fmt = fmt_of(key)
    if not fmt:
        return False, "unsupported: %s" % (key,)
    src = Path(src)
    try:
        if not src.exists() or src.stat().st_size <= 0:
            return False, "file missing"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:120]
    if not PIL_OK:
        return False, "Pillow 未安装"

    target = Path(dst) if dst else src.with_suffix("." + EXT_OF[fmt])
    tmp = target.with_name(target.stem + ".__t." + EXT_OF[fmt])
    try:
        with Image.open(str(src)) as im:
            if str(im.format or "").upper() == fmt:
                if str(target) != str(src):
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(str(src), str(target))
                return True, ""
            try:
                if int(getattr(im, "n_frames", 1) or 1) > 1:
                    im.seek(0)
            except Exception:  # noqa: BLE001
                pass
            try:
                im = ImageOps.exif_transpose(im)
            except Exception:  # noqa: BLE001
                pass
            alpha = im.mode in ("RGBA", "LA", "PA") or (
                im.mode == "P" and "transparency" in (im.info or {}))
            if fmt == "JPEG":
                if alpha:
                    rgba = im.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[-1])
                    out = bg
                else:
                    out = im.convert("RGB")
                out.save(str(tmp), "JPEG", quality=JPEG_QUALITY, optimize=True,
                         subsampling=0, progressive=True)
            elif fmt == "PNG":
                out = im.convert("RGBA") if alpha else im.convert("RGB")
                out.save(str(tmp), "PNG", optimize=True)
            else:
                out = im.convert("RGBA") if alpha else im.convert("RGB")
                out.save(str(tmp), "WEBP", quality=WEBP_QUALITY, method=6)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(str(tmp), str(target))
        if str(target) != str(src):
            try:
                src.unlink()
            except Exception:  # noqa: BLE001
                pass
        return True, ""
    except Exception as exc:  # noqa: BLE001
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:  # noqa: BLE001
            pass
        return False, "%s: %s" % (type(exc).__name__, str(exc)[:120])
