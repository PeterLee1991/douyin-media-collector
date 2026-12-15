# -*- coding: utf-8 -*-
"""HTTP 下载器：断点续传、重试、多线路回退。"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

ProgressCb = Optional[Callable[[int, int], None]]


def make_session(cookie_header: str = "") -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://www.douyin.com/",
        "Connection": "keep-alive",
    })
    if cookie_header:
        s.headers["Cookie"] = cookie_header
    return s


class DownloadResult:
    __slots__ = ("ok", "size", "error", "skipped")

    def __init__(self, ok: bool, size: int = 0, error: str = "", skipped: bool = False):
        self.ok = ok
        self.size = size
        self.error = error
        self.skipped = skipped


def _wait_pause(pause, cancel=None, step: float = 0.2) -> bool:
    """暂停时阻塞等待；期间若取消则返回 False。"""
    while pause is not None and pause.is_set():
        if cancel is not None and cancel.is_set():
            return False
        time.sleep(step)
    return not (cancel is not None and cancel.is_set())


def download_file(session: requests.Session, urls: List[str], dest: Path,
                  timeout: int = 40, retry: int = 3,
                  cancel=None, on_progress: ProgressCb = None,
                  verify_size: bool = True, pause=None) -> DownloadResult:
    """按 urls 顺序尝试下载到 dest，支持 .part 断点续传、暂停与取消。

    pause 传入 threading.Event：置位时在分块循环里阻塞等待，清空后继续；
    cancel 置位时立即中止（优先于 pause），已写入的分片保留在 .part 供续传。
    """
    if not urls:
        return DownloadResult(False, error="no url")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")

    if dest.exists() and dest.stat().st_size > 0:
        return DownloadResult(True, dest.stat().st_size, skipped=True)

    last_err = ""
    for attempt in range(max(1, retry)):
        for url in urls:
            if cancel is not None and cancel.is_set():
                return DownloadResult(False, error="cancelled")
            try:
                have = part.stat().st_size if part.exists() else 0
                headers = {}
                if have:
                    headers["Range"] = f"bytes={have}-"
                if not _wait_pause(pause, cancel):
                    return DownloadResult(False, error="cancelled")
                with session.get(url, headers=headers, timeout=timeout, stream=True, allow_redirects=True) as r:
                    if r.status_code == 416 and have:
                        os.replace(part, dest)
                        return DownloadResult(True, dest.stat().st_size)
                    if r.status_code not in (200, 206):
                        last_err = f"HTTP {r.status_code}"
                        continue
                    total = 0
                    if r.status_code == 200:
                        have = 0
                        part.unlink(missing_ok=True)
                    cl = r.headers.get("Content-Length")
                    try:
                        total = int(cl) + have if cl else 0
                    except ValueError:
                        total = 0
                    mode = "ab" if (have and r.status_code == 206) else "wb"
                    done = have
                    t0 = time.time()
                    with open(part, mode) as f:
                        for chunk in r.iter_content(256 * 1024):
                            if cancel is not None and cancel.is_set():
                                f.close()
                                return DownloadResult(False, error="cancelled")
                            if pause is not None and pause.is_set():
                                try:
                                    f.flush()
                                except Exception:
                                    pass
                                if not _wait_pause(pause, cancel):
                                    f.close()
                                    return DownloadResult(False, error="cancelled")
                                t0 = time.time()
                            if not chunk:
                                continue
                            f.write(chunk)
                            done += len(chunk)
                            if on_progress and (time.time() - t0 > 0.25 or (total and done >= total)):
                                t0 = time.time()
                                on_progress(done, total)
                    size = part.stat().st_size
                    if verify_size and total and size < total:
                        last_err = f"incomplete {size}/{total}"
                        continue
                    if size <= 0:
                        last_err = "empty file"
                        part.unlink(missing_ok=True)
                        continue
                    os.replace(part, dest)
                    if on_progress:
                        on_progress(size, size)
                    return DownloadResult(True, size)
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
                time.sleep(1.2 * (attempt + 1))
    return DownloadResult(False, error=last_err or "unknown")


def fetch_bytes(session: requests.Session, url: str, timeout: int = 25) -> Optional[bytes]:
    try:
        r = session.get(url, timeout=timeout)
        if r.status_code == 200:
            return r.content
    except Exception:
        return None
    return None
