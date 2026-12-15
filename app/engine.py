# -*- coding: utf-8 -*-
"""采集/下载/监控调度引擎。

线程模型：
- collector 线程：独占 Playwright（sync API 必须固定线程），串行处理命令
- downloader 线程池：纯 requests 下载
- monitor 线程：定时把「监控博主」的增量采集命令塞进 collector 队列
"""
from __future__ import annotations

import json
import os
import queue
import random
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import db, imagefmt, paths
from .browser import BrowserError, BrowserSession
from .config import COOKIE_FILE, STATE_FILE, ensure_dirs, load_config, save_root_resolved
from .eventbus import EventBus
from .models import Author, Aweme, Media
from .net import DownloadResult, download_file, make_session

DL_START = "dl_start"
DL_PROGRESS = "dl_progress"
DL_DONE = "dl_done"


class DlJob:
    """一次「采集 / 下载某博主」的任务，用于进度显示与暂停、取消。

    state: collect 采集中（陆续入队）/ running 下载中 / paused 已暂停
           cancelled 已取消 / done 已完成 / failed 出错
    """

    def __init__(self, jid: str, sec_uid: str, nickname: str, mode: str):
        self.jid = jid
        self.sec_uid = sec_uid
        self.nickname = nickname
        self.mode = mode
        self.state = "collect"
        self.awemes_total = 0
        self.awemes_done = 0
        self.files_total = 0
        self.files_done = 0
        self.files_failed = 0
        self.bytes_done = 0
        self.bytes_total = 0
        self.started_at = time.time()
        self.finished_at = 0.0
        self.cancel = threading.Event()
        self.pause = threading.Event()
        self.files: Dict[int, Dict[str, Any]] = {}
        self.submitting = True
        self._last_emit = 0.0

    @property
    def pct(self) -> int:
        """整体进度：已完成文件 + 当前批次已下载字节的估算。"""
        if self.state == "done":
            return 100
        total = self.files_total
        if total <= 0:
            if self.awemes_total > 0:
                return min(99, int(self.awemes_done * 100 / self.awemes_total))
            return 0
        done = self.files_done + self.files_failed
        base = done * 100.0 / total
        if self.bytes_total > 0:
            # 正在下载的这批文件按字节比例细化，每个文件占 100/total 的份额
            ratio = min(1.0, self.bytes_done / float(self.bytes_total))
            base += ratio * (100.0 / total)
        return max(0, min(99, int(base)))


class CollectEngine:
    def __init__(self, bus: EventBus):
        ensure_dirs()
        db.init()
        self.bus = bus
        self.cfg: Dict[str, Any] = load_config()
        self.session: Optional[BrowserSession] = None
        self._q: "queue.Queue" = queue.Queue()
        self._stop = threading.Event()
        self._collect_cancel = threading.Event()
        self._thread = threading.Thread(target=self._run, name="collector", daemon=True)
        self._thread.start()
        self._pool: Optional[ThreadPoolExecutor] = None
        self._dl_lock = threading.RLock()
        self._dl_seq = 0
        self._aweme_left: Dict[str, int] = {}
        self._aweme_dest: Dict[str, str] = {}   # aweme_id -> 本批下载的目标目录
        self._monitor_thread: Optional[threading.Thread] = None
        self._monitor_stop = threading.Event()
        self._busy_kind = ""
        self._tls = threading.local()
        self._conv_thread: Optional[threading.Thread] = None
        # 下载任务（按博主聚合）与暂停/取消注册表
        self._jobs: Dict[str, DlJob] = {}
        self._job_by_uid: Dict[str, str] = {}
        self._job_seq = 0
        self._dl_job: Dict[int, str] = {}
        self._dl_cancel: Dict[int, threading.Event] = {}
        self._futures: Dict[int, Any] = {}

    # ------------------------------------------------------------------ 基础
    def log(self, text: str, level: str = "info") -> None:
        self.bus.emit("log", {"text": text, "level": level, "ts": time.time()})

    def emit_stats(self) -> None:
        try:
            self.bus.emit("stats", db.stats())
        except Exception:
            pass

    def _pool_get(self) -> ThreadPoolExecutor:
        if self._pool is None:
            n = max(1, int(self.cfg.get("download_threads") or 4))
            self._pool = ThreadPoolExecutor(max_workers=n, thread_name_prefix="dl")
        return self._pool

    def _http(self):
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = make_session(self.session.cookie_header() if self.session else "")
            self._tls.session = sess
        return sess

    def _browser(self) -> BrowserSession:
        if self.session is None:
            self.session = BrowserSession(self.cfg, log=lambda m: self.log(m))
        if self.session.alive():
            self.session.cfg = dict(self.cfg)
        return self.session

    def reload_config(self) -> None:
        self.cfg = load_config()
        if self._pool is not None:
            try:
                self._pool.shutdown(wait=False)
            except Exception:
                pass
            self._pool = None
        if self.session:
            self.session.cfg = dict(self.cfg)

    # ------------------------------------------------------------------ 命令入口
    def call(self, name: str, **kwargs) -> None:
        self._q.put((name, kwargs))

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            name, kwargs = item
            try:
                getattr(self, "_cmd_" + name)(**kwargs)
            except BrowserError as exc:
                self.log(str(exc), "error")
                self.bus.emit("idle", {"kind": name, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self.log(f"{name} 失败：{type(exc).__name__}: {exc}", "error")
                self.bus.emit("idle", {"kind": name, "error": str(exc)})
            finally:
                self.emit_stats()

    def _cmd_noop(self, **kw) -> None:
        pass

    # ------------------------------------------------------------------ 登录
    def _cmd_login_open(self, **kw) -> None:
        b = self._browser()
        cfg_headless = bool(self.cfg.get("headless"))
        # 扫码登录必须有可见窗口：即使开了无头，也临时以有头启动，登录完成后再恢复
        if cfg_headless:
            b.set_headless(False)
            self.log("已开启无头模式：本次扫码登录会临时显示浏览器窗口，登录完成后自动恢复", "dim")
        b.ensure()
        b.open_login()
        self.bus.emit("login_state", {"logged_in": b.is_logged_in(), "stage": "window_opened"})
        ok = self.login_wait(timeout=int(kw.get("timeout") or 180))
        if ok and cfg_headless:
            b.set_headless(None)
            self.log("登录完成，已恢复无头模式（后续采集不再显示浏览器窗口）", "dim")
        if ok:
            self.call("whoami")

    def login_wait(self, timeout: int = 180) -> bool:
        b = self._browser()
        self.log("等待扫码登录…（在浏览器窗口里完成）")

        def tick(elapsed, total):
            if elapsed % 5 == 0:
                self.bus.emit("login_wait", {"elapsed": elapsed, "total": total})
        ok = b.wait_login(timeout=timeout, tick=tick)
        self.bus.emit("login_state", {"logged_in": ok, "stage": "checked"})
        self.log("登录成功" if ok else "登录未完成", "ok" if ok else "warn")
        return ok

    def _cmd_refresh_login(self, **kw) -> None:
        b = self._browser()
        if not b.alive():
            self.bus.emit("login_state", {"logged_in": False, "stage": "no_browser"})
            return
        self.bus.emit("login_state", {"logged_in": b.is_logged_in(), "stage": "checked"})

    def _cmd_import_cookie(self, text: str = "", **kw) -> None:
        b = self._browser()
        b.ensure()
        n = b.import_cookie_string(text)
        ok = b.is_logged_in()
        self.bus.emit("login_state", {"logged_in": ok, "stage": "cookie_imported", "count": n})
        self.log(f"Cookie 导入完成：{n} 条，登录状态={'已登录' if ok else '未登录'}", "ok" if ok else "warn")
        if ok:
            self.call("whoami")

    def _cmd_logout(self, **kw) -> None:
        """退出登录：清掉浏览器 Cookie 并关闭浏览器，再删掉落盘的登录态文件。

        只清 Cookie 不够——storage_state 里还有 localStorage（uid、昵称等），
        所以退出时连 browser_state.json 与 cookie.txt 一起删掉，下次启动按未登录处理。
        """
        b = self._browser()
        if b.alive():
            try:
                b._context.clear_cookies()
            except Exception:
                pass
            try:
                b.close()
            except Exception:
                pass
        for p in (STATE_FILE, COOKIE_FILE):
            try:
                if p.exists():
                    p.unlink()
            except Exception:
                pass
        self.bus.emit("login_state", {"logged_in": False, "stage": "logout"})
        self.log("已清除登录状态")

    def _cmd_whoami(self, **kw) -> None:
        b = self._browser()
        if not b.alive():
            b.ensure()
        if not b.is_logged_in():
            return
        su = b.self_sec_uid()
        if not su:
            return
        author, items, _ = b.fetch_user(su, limit=0, first_page_only=True)
        if author and author.sec_uid:
            db.upsert_author(author)
            self.bus.emit("me", {"sec_uid": author.sec_uid, "nickname": author.nickname,
                                 "avatar": author.avatar})
        # 顺手刷新已保存博主的登录态
        self.bus.emit("login_state", {"logged_in": True, "stage": "whoami"})

    # ------------------------------------------------------------------ 关注列表
    def _cmd_following(self, limit: int = 0, **kw) -> None:
        b = self._browser()
        if not b.alive():
            b.ensure()
        if not b.is_logged_in():
            self.log("未登录，无法获取关注列表", "warn")
            self.bus.emit("following_done", {"authors": [], "error": "not_logged_in"})
            return
        self.bus.emit("busy", {"kind": "following", "label": "获取关注列表…"})
        authors = b.fetch_following(limit=limit, cancel=self._collect_cancel,
                                    on_item=lambda a: self.bus.emit("following_item", {
                                        "sec_uid": a.sec_uid, "nickname": a.nickname,
                                        "avatar": a.avatar, "follower_count": a.follower_count,
                                        "aweme_count": a.aweme_count, "unique_id": a.unique_id,
                                        "signature": a.signature,
                                        "source": a.source, "follow_rank": a.follow_rank,
                                    }))
        for a in authors:
            got = db.get_author(a.sec_uid)
            if got:
                a.monitor = bool(got.get("monitor"))
                a.source = got.get("source") or a.source
            db.upsert_author(a)
        self.log(f"关注列表获取完成：{len(authors)} 个博主", "ok")
        pruned = 0
        if getattr(b, "following_complete", False) and authors:
            try:
                pruned = db.prune_following([a.sec_uid for a in authors])
            except Exception as exc:  # noqa: BLE001
                self.log(f"清理已取关博主失败：{exc}", "warn")
            if pruned:
                self.log(f"已清理 {pruned} 个取关/失效的博主", "dim")
        self.bus.emit("following_done", {"authors": [a.__dict__ for a in authors],
                                        "pruned": pruned})
        self.bus.emit("idle", {"kind": "following"})

    # ------------------------------------------------------------------ 喜欢 / 收藏
    @staticmethod
    def _fav_cell(aw: Aweme, au: Optional[Author] = None) -> Dict[str, Any]:
        return {"aweme_id": aw.aweme_id, "sec_uid": aw.sec_uid,
                "author_name": (au.nickname if au else "") or "",
                "avatar": (au.avatar if au else "") or "",
                "desc": aw.desc, "cover": aw.cover, "kind": aw.kind,
                "create_time": aw.create_time, "n_media": len(aw.medias),
                "duration": aw.duration}

    def _cmd_fav(self, source: str = "liked", limit: int = 0, **kw) -> None:
        """抓「我喜欢」或「我的收藏」，入库并发给界面。"""
        source = "collected" if str(source).lower().startswith("col") else "liked"
        label = "喜欢" if source == "liked" else "收藏"
        b = self._browser()
        if not b.alive():
            b.ensure()
        if not b.is_logged_in():
            self.log("未登录，无法获取%s列表" % label, "warn")
            self.bus.emit("fav_done", {"source": source, "fetched": 0, "added": 0,
                                       "counts": db.fav_counts(), "error": "not_logged_in"})
            self.bus.emit("idle", {"kind": "fav"})
            return
        lim = int(limit or 0) or int(self.cfg.get("max_items_per_run") or 0) or 300
        self._collect_cancel.clear()
        self.bus.emit("busy", {"kind": "fav", "label": "获取%s列表…" % label})
        buf: List[Any] = []
        stat = {"added": 0}

        def flush() -> None:
            if not buf:
                return
            cells = []
            for aw, au in buf:
                cells.append(self._fav_cell(aw, au))
                try:
                    if db.upsert_fav(aw, source, au):
                        stat["added"] += 1
                except Exception as exc:  # noqa: BLE001
                    self.log("写入%s列表失败：%s" % (label, exc), "warn")
            del buf[:]
            self.bus.emit("fav_item", {"source": source, "items": cells})

        def on_item(aw: Aweme, au: Optional[Author] = None) -> None:
            buf.append((aw, au))
            if len(buf) >= 20:
                flush()

        items: List[Aweme] = []
        try:
            fn = b.fetch_liked if source == "liked" else b.fetch_collected
            items = fn(limit=lim, cancel=self._collect_cancel, on_item=on_item,
                       on_log=lambda m: self.log(m, "dim"))
        except Exception as exc:  # noqa: BLE001
            self.log("获取%s列表失败：%s" % (label, exc), "error")
        finally:
            try:
                flush()
            except Exception:
                pass
        counts = db.fav_counts()
        self.log("%s列表同步完成：本次 %d 条，新增 %d 条，本地共 %d 条"
                 % (label, len(items), stat["added"], counts.get(source, 0)), "ok")
        self.bus.emit("fav_done", {"source": source, "fetched": len(items),
                                   "added": stat["added"], "counts": counts})
        self.bus.emit("idle", {"kind": "fav"})

    def _cmd_fav_download(self, source: str = "", ids: List[str] = None,
                          all: bool = False, **kw) -> None:
        """把喜欢 / 收藏里的条目加入下载队列。"""
        src = str(source or "").strip().lower()
        ids = [str(i) for i in (ids or []) if i]
        rows: List[Dict[str, Any]] = []
        if ids:
            for aid in ids:
                for s in ([src] if src else db.fav_of(aid)):
                    r = db.fav_item(aid, s)
                    if r:
                        rows.append(r)
        else:
            for s in ([src] if src else ["liked", "collected"]):
                rows.extend(db.list_fav(s, limit=0 if all else 300))
        if not rows:
            self.log("没有可下载的条目", "warn")
            self.bus.emit("idle", {"kind": "fav"})
            return
        jobs: Dict[str, DlJob] = {}
        for r in rows:
            s = str(r.get("source") or src or "liked")
            if s not in jobs:
                nm = "我的喜欢" if s == "liked" else "我的收藏"
                jobs[s] = self._job_begin("fav:" + s, nm, "喜欢 / 收藏")
                jobs[s].submitting = True
        self.bus.emit("busy", {"kind": "fav", "label": "加入下载队列…"})
        queued = 0
        seen = set()
        for r in rows:
            s = str(r.get("source") or src or "liked")
            job = jobs.get(s)
            try:
                aw = db.rebuild_fav(r)
            except Exception:
                aw = None
            if not aw or not aw.aweme_id:
                continue
            if aw.aweme_id in seen:
                continue
            seen.add(aw.aweme_id)
            author = db.fav_author(r)
            if not author.sec_uid:
                author.sec_uid = "fav_" + s
            if not author.nickname:
                author.nickname = "未知作者"
            try:
                froot, ftpl = self._fav_storage(s)
                directory = str(paths.build_dir(froot, ftpl, author, aw))
                db.upsert_aweme(aw, status="pending", directory=directory)
            except Exception as exc:  # noqa: BLE001
                self.log("入库失败：%s" % exc, "warn")
                continue
            q = self._enqueue_downloads(aw, author, job, root=froot, tpl=ftpl)
            if q:
                queued += q
                db.set_fav_status(s, [aw.aweme_id], "queued")
                self.bus.emit("fav_status", {"source": s, "ids": [aw.aweme_id], "status": "queued"})
            else:
                db.set_fav_status(s, [aw.aweme_id], "done")
                self.bus.emit("fav_status", {"source": s, "ids": [aw.aweme_id], "status": "done"})
        for s, job in jobs.items():
            job.submitting = False
            try:
                self._maybe_finish(job)
            except Exception:
                pass
        self.log("已把 %d 个文件加入下载队列" % queued, "ok")
        self.bus.emit("fav_done", {"queued": queued, "download": True, "counts": db.fav_counts()})
        self.bus.emit("idle", {"kind": "fav"})

    # ------------------------------------------------------------------ 采集
    def _cmd_collect(self, uids: List[str] = None, limit: int = 0,
                     first_page_only: bool = False, download: bool = True,
                     silent: bool = False, **kw) -> None:
        uids = list(uids or [])
        if not uids:
            self.bus.emit("idle", {"kind": "collect"})
            return
        self._collect_cancel.clear()
        b = self._browser()
        b.ensure()
        total = len(uids)
        self.bus.emit("busy", {"kind": "collect", "label": f"采集 {total} 个博主…"})
        if not silent:
            self.log(f"开始采集 {total} 个博主（{'仅最新' if first_page_only else '全部作品'}）")

        for i, uid in enumerate(uids, 1):
            if self._collect_cancel.is_set():
                self.log("采集已取消", "warn")
                break
            row = db.get_author(uid) or {}
            label = row.get("nickname") or uid[:12]
            job = self._job_begin(uid, label, "仅最新" if first_page_only else "全部")
            self.bus.emit("collect_progress", {"index": i, "total": total, "sec_uid": uid,
                                               "label": label, "count": 0})
            try:
                author, items, meta = b.fetch_user(
                    uid, limit=limit, first_page_only=first_page_only,
                    cancel=self._collect_cancel,
                    on_log=lambda m, l="info": self.log(m, l))
            except BrowserError as exc:
                self.log(f"[{label}] {exc}", "error")
                job.submitting = False
                self._job_finish(job, "cancelled" if job.cancel.is_set() else "failed")
                continue
            except Exception as exc:  # noqa: BLE001
                self.log(f"[{label}] 采集失败：{type(exc).__name__}: {exc}", "error")
                job.submitting = False
                self._job_finish(job, "cancelled" if job.cancel.is_set() else "failed")
                continue

            author.source = row.get("source") or author.source
            author.monitor = bool(row.get("monitor"))
            # 接口没给昵称时，用库里已有的昵称补上，避免目录退化成 sec_uid
            if not author.nickname:
                author.nickname = str(row.get("nickname") or "").strip()
            if not author.unique_id:
                author.unique_id = str(row.get("unique_id") or "").strip()
            db.upsert_author(author)
            self.bus.emit("author_update", {
                "sec_uid": author.sec_uid, "nickname": author.nickname, "avatar": author.avatar,
                "follower_count": author.follower_count, "aweme_count": author.aweme_count,
                "unique_id": author.unique_id, "signature": author.signature,
                "monitor": author.monitor,
            })

            new_n = 0
            dl_n = 0
            with self._dl_lock:
                job.awemes_total = max(job.awemes_total, len(items))
            for aw in items:
                if self._collect_cancel.is_set() or job.cancel.is_set():
                    break
                if not self._wait_pause(job):
                    break
                directory = str(paths.build_dir(save_root_resolved(),
                                                self.cfg.get("path_template", ""),
                                                author, aw))
                is_new = db.upsert_aweme(aw, status="pending", directory=directory)
                if is_new:
                    new_n += 1
                    self.bus.emit("aweme_new", {
                        "aweme_id": aw.aweme_id, "sec_uid": aw.sec_uid,
                        "desc": aw.desc[:60], "kind": aw.kind,
                        "create_time": aw.create_time, "n_media": aw.n_media,
                        "cover": aw.cover,
                    })
                if download:
                    dl_n += self._enqueue_downloads(aw, author, job)
                with self._dl_lock:
                    job.awemes_done += 1
                self._job_emit(job)
            db.touch_sync(uid)
            self.log(f"[{label}] 作品 {len(items)} 条，新增 {new_n} 条，加入下载 {dl_n} 个文件", "ok")
            self.bus.emit("collect_progress", {"index": i, "total": total, "sec_uid": uid,
                                               "label": label, "count": len(items),
                                               "new": new_n, "queued": dl_n})
            job.submitting = False
            if job.cancel.is_set() or self._collect_cancel.is_set():
                self._job_finish(job, "cancelled")
            else:
                self._maybe_finish(job)

        self.bus.emit("collect_done", {"total": total})
        self.bus.emit("idle", {"kind": "collect"})
        self.emit_stats()

    def _cmd_aweme_list(self, sec_uid: str = "", refresh: bool = True, **kw) -> None:
        """刷新某个博主的作品列表：只入库，不下载。"""
        if not sec_uid:
            self.bus.emit("aweme_list_done", {"sec_uid": "", "ok": 0, "count": 0, "new": 0})
            return
        row = db.get_author(sec_uid) or {}
        label = row.get("nickname") or sec_uid[:12]
        b = self._browser()
        if not b.alive():
            b.ensure()
        if not b.is_logged_in():
            self.log("未登录，无法刷新作品列表，请先在「登录」里扫码或导入 Cookie", "warn")
            self.bus.emit("aweme_list_done", {"sec_uid": sec_uid, "ok": 0, "count": 0,
                                              "new": 0, "error": "not_logged_in"})
            self.bus.emit("idle", {"kind": "aweme_list"})
            return
        self._collect_cancel.clear()
        self.bus.emit("busy", {"kind": "aweme_list", "label": "刷新作品列表…"})
        self.log(f"[{label}] 开始刷新作品列表（只入库，不下载）")
        try:
            author, items, meta = b.fetch_user(
                sec_uid, limit=0, first_page_only=False, cancel=self._collect_cancel,
                on_log=lambda m, l="dim": self.log(m, l))
        except BrowserError as exc:
            self.log(f"[{label}] {exc}", "error")
            self.bus.emit("aweme_list_done", {"sec_uid": sec_uid, "ok": 0, "count": 0,
                                              "new": 0, "error": str(exc)})
            self.bus.emit("idle", {"kind": "aweme_list"})
            return
        except Exception as exc:  # noqa: BLE001
            self.log(f"[{label}] 刷新作品列表失败：{type(exc).__name__}: {exc}", "error")
            self.bus.emit("aweme_list_done", {"sec_uid": sec_uid, "ok": 0, "count": 0,
                                              "new": 0, "error": str(exc)})
            self.bus.emit("idle", {"kind": "aweme_list"})
            return

        author.source = row.get("source") or author.source
        author.monitor = bool(row.get("monitor"))
        if not author.nickname:
            author.nickname = str(row.get("nickname") or "").strip()
        if not author.unique_id:
            author.unique_id = str(row.get("unique_id") or "").strip()
        db.upsert_author(author)
        self.bus.emit("author_update", {
            "sec_uid": author.sec_uid, "nickname": author.nickname, "avatar": author.avatar,
            "follower_count": author.follower_count, "aweme_count": author.aweme_count,
            "unique_id": author.unique_id, "signature": author.signature,
            "monitor": author.monitor,
        })

        new_n = 0
        for aw in items:
            try:
                directory = str(paths.build_dir(save_root_resolved(),
                                                self.cfg.get("path_template", ""),
                                                author, aw))
            except Exception:
                directory = ""
            try:
                if db.upsert_aweme(aw, status="new", directory=directory):
                    new_n += 1
            except Exception as exc:  # noqa: BLE001
                self.log(f"写入作品 {aw.aweme_id} 失败：{exc}", "warn")
        db.touch_sync(sec_uid)
        self.log(f"[{label}] 作品 {len(items)} 条，新增 {new_n} 条（只入库，未下载）", "ok")
        self.bus.emit("aweme_list_done", {
            "sec_uid": sec_uid, "ok": len(items), "count": len(items), "new": new_n,
            "pages": int((meta or {}).get("pages") or 0), "error": "",
        })
        self.bus.emit("idle", {"kind": "aweme_list"})
        self.emit_stats()

    def _cmd_download_awemes(self, ids: List[str] = None, sec_uid: str = "", **kw) -> None:
        """按作品 id 下载：直接用库里缓存的直链，不重新抓页面。"""
        seq: List[str] = []
        for i in (ids or []):
            s = str(i or "").strip()
            if s and s not in seq:
                seq.append(s)
        if not seq:
            self.bus.emit("aweme_dl_done", {"total": 0, "queued": 0, "missing": 0})
            self.bus.emit("idle", {"kind": "aweme_dl"})
            return

        job = None
        queued = 0
        missing = 0
        no_url: List[str] = []
        for aid in seq:
            row = db.get_aweme(aid)
            aw = db.rebuild_aweme(row) if row else None
            if aw is None:
                missing += 1
                no_url.append(aid)
                continue
            au_row = db.get_author(row.get("sec_uid") or sec_uid) or {}
            author = Author(sec_uid=aw.sec_uid or str(row.get("sec_uid") or sec_uid),
                            nickname=str(au_row.get("nickname") or ""),
                            unique_id=str(au_row.get("unique_id") or ""))
            if not author.nickname:
                author.nickname = author.sec_uid[:12]
            if job is None:
                job = self._job_begin(author.sec_uid,
                                      "%s · 勾选 %d 个作品" % (author.nickname, len(seq)),
                                      "按作品")
                with self._dl_lock:
                    job.awemes_total = max(job.awemes_total, len(seq))
            try:
                directory = str(paths.build_dir(save_root_resolved(),
                                                self.cfg.get("path_template", ""),
                                                author, aw))
            except Exception:
                directory = ""
            try:
                db.set_aweme_status(aid, "queued", directory)
            except Exception:
                pass
            queued += self._enqueue_downloads(aw, author, job)
            with self._dl_lock:
                job.awemes_done += 1
            self._job_emit(job)

        if missing:
            self.log("有 %d 个作品没有可用的媒体地址（%s），请点「刷新列表」重新获取"
                     % (missing, "、".join(no_url[:3])), "warn")
        if job is not None:
            job.submitting = False
            if job.cancel.is_set():
                self._job_finish(job, "cancelled")
            else:
                self._maybe_finish(job)
        self.log("勾选下载：作品 %d 个，入队 %d 个文件，%d 个缺媒体地址"
                 % (len(seq), queued, missing), "ok" if queued else "warn")
        self.bus.emit("aweme_dl_done", {"sec_uid": sec_uid, "ids": seq,
                                        "total": len(seq), "queued": queued,
                                        "missing": missing})
        self.bus.emit("idle", {"kind": "aweme_dl"})
        self.emit_stats()

    def _cmd_profile(self, sec_uid: str = "", **kw) -> None:
        if not sec_uid:
            return
        b = self._browser()
        b.ensure()
        author, items, _ = b.fetch_user(sec_uid, first_page_only=True)
        if author:
            row = db.get_author(sec_uid) or {}
            author.monitor = bool(row.get("monitor"))
            db.upsert_author(author)
            self.bus.emit("author_update", {
                "sec_uid": author.sec_uid, "nickname": author.nickname, "avatar": author.avatar,
                "follower_count": author.follower_count, "aweme_count": author.aweme_count,
                "unique_id": author.unique_id, "signature": author.signature,
                "monitor": author.monitor,
            })
        self.bus.emit("idle", {"kind": "profile"})

    def _cmd_add_by_url(self, text: str = "", **kw) -> None:
        """兼容旧入口：单条文本走统一的添加流程。"""
        self._cmd_add_author(text=text, **kw)

    def _local_sec_by_id(self, ident: str) -> str:
        """已入库的抖音号 -> sec_uid 精确匹配（关注列表同步过之后直接命中）。"""
        t = str(ident or "").strip().lstrip("@")
        if not t:
            return ""
        try:
            for row in db.list_authors():
                if str(row.get("unique_id") or "").lower() == t.lower():
                    return str(row.get("sec_uid") or "")
        except Exception:  # noqa: BLE001
            return ""
        return ""

    def _cmd_add_author(self, items: Optional[List[str]] = None, text: str = "",
                        collect: bool = False, **kw) -> None:
        """解析 主页链接 / 分享短链 / sec_uid / 抖音号 并加入博主列表。

        抖音号（如 12345678）会走搜索页解析成 sec_uid；解析成功后可按需立刻采集。
        """
        chunks: List[str] = []
        for x in (items or []):
            s = str(x or "").strip()
            if s:
                chunks.append(s)
        for ln in str(text or "").splitlines():
            s = ln.strip()
            if s:
                chunks.append(s)
        if not chunks:
            self.bus.emit("idle", {"kind": "add_author"})
            return

        b = self._browser()
        b.ensure()
        total = len(chunks)
        self.bus.emit("busy", {"kind": "add_author", "label": "解析博主…"})
        secs: List[str] = []
        failed = 0
        for i, raw in enumerate(chunks, 1):
            self.bus.emit("add_progress", {"index": i, "total": total, "text": raw[:48]})
            # 先把已入库的抖音号做精确匹配，省掉一次搜索页往返
            sec = self._local_sec_by_id(raw)
            if sec:
                self.log("本地已收录该抖音号，直接使用：%s" % raw, "dim")
            else:
                try:
                    sec = b.resolve_sec_uid(raw, cancel=self._collect_cancel,
                                            on_log=lambda m, l="info": self.log(m, l))
                except Exception as exc:  # noqa: BLE001
                    self.log("解析 %s 失败：%s" % (raw[:30], exc), "error")
                    sec = ""
            if not sec:
                failed += 1
                continue
            got = db.get_author(sec) or {}
            author = None
            try:
                author = b.fetch_profile_quick(sec, on_log=lambda m, l="info": self.log(m, l))
            except Exception:  # noqa: BLE001
                author = None
            if author is None:
                author = Author(sec_uid=sec)
            author.sec_uid = author.sec_uid or sec
            author.source = got.get("source") or "manual"
            author.monitor = bool(got.get("monitor"))
            author.follow_rank = int(got.get("follow_rank") or 0)
            if not author.nickname:
                author.nickname = str(got.get("nickname") or "")
            if not author.unique_id:
                author.unique_id = str(got.get("unique_id") or "")
            db.upsert_author(author)
            self.bus.emit("author_update", {
                "sec_uid": author.sec_uid, "nickname": author.nickname,
                "avatar": author.avatar, "follower_count": author.follower_count,
                "aweme_count": author.aweme_count, "unique_id": author.unique_id,
                "signature": author.signature,
                "monitor": author.monitor, "source": author.source,
                "follow_rank": author.follow_rank,
            })
            self.log("已添加博主：%s%s" % (
                author.display,
                ("（抖音号 %s）" % author.unique_id) if author.unique_id else ""), "ok")
            if sec not in secs:
                secs.append(sec)
        if secs and collect:
            self.log("开始采集新添加的 %d 个博主" % len(secs))
            self.call("collect", uids=secs)
        else:
            self.bus.emit("idle", {"kind": "add_author"})
        self.bus.emit("add_done", {"ok": bool(secs), "sec_uids": secs,
                                   "failed": failed, "total": total,
                                   "collect": bool(collect)})

    # ------------------------------------------------------------------ 链接下载
    def _cmd_link(self, text: str = "", items: Optional[List[str]] = None,
                  with_login: bool = False, **kw) -> None:
        """解析分享链接/文案并下载；with_login=False 时不依赖登录态。"""
        chunks: List[str] = []
        for c in list(items or []):
            chunks.append(str(c or ""))
        if text:
            chunks.insert(0, str(text))
        lines: List[str] = []
        for chunk in chunks:
            for ln in chunk.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                ln = ln.strip()
                if ln:
                    lines.append(ln)
        if not lines:
            self.log("没有可解析的链接", "warn")
            self.bus.emit("idle", {"kind": "link"})
            return
        b = self._browser()
        b.ensure()
        total = len(lines)
        self.bus.emit("busy", {"kind": "link", "label": "链接下载（%d 条）…" % total})
        self.log("开始解析 %d 条链接（%s）" % (total, "登录态" if with_login else "免登录"))
        ok_n = 0
        link_jobs: List[DlJob] = []
        for i, line in enumerate(lines, 1):
            self.bus.emit("link_progress", {"index": i, "total": total, "text": line[:60]})
            try:
                aw, au, err = b.fetch_aweme_by_url(
                    line, with_login=with_login,
                    on_log=lambda m, l="info": self.log(m, l))
            except Exception as exc:  # noqa: BLE001
                self.log("[%d/%d] 解析异常：%s: %s" % (i, total, type(exc).__name__, exc), "error")
                continue
            if not aw:
                self.log("[%d/%d] %s（%s）" % (i, total, err or "解析失败", line[:40]), "error")
                continue
            au = au or Author(sec_uid=aw.sec_uid)
            if not au.sec_uid:
                au.sec_uid = aw.sec_uid
            if not au.nickname:
                row = db.get_author(au.sec_uid) or {}
                au.nickname = str(row.get("nickname") or "").strip()
            au.source = au.source or "link"
            db.upsert_author(au)
            directory = str(paths.build_dir(save_root_resolved(),
                                            self.cfg.get("path_template", ""), au, aw))
            is_new = db.upsert_aweme(aw, status="pending", directory=directory)
            job = self._job_begin(au.sec_uid, au.nickname or au.sec_uid[:10], "链接")
            with self._dl_lock:
                job.awemes_total = max(job.awemes_total, 1)
            if job not in link_jobs:
                link_jobs.append(job)
            n = self._enqueue_downloads(aw, au, job)
            with self._dl_lock:
                job.awemes_done += 1
            self._job_emit(job)
            ok_n += 1
            self.bus.emit("aweme_new", {
                "aweme_id": aw.aweme_id, "sec_uid": aw.sec_uid,
                "desc": aw.desc[:60], "kind": aw.kind,
                "create_time": aw.create_time, "n_media": aw.n_media,
                "cover": aw.cover,
            })
            self.log("%s [%d/%d] %s · %s，%s %d 个文件" % (
                "✔" if (aw.medias and n) else "·", i, total,
                au.nickname or au.sec_uid[:12], aw.aweme_id,
                ("新增" if is_new else "已存在") + "，入队", n), "ok" if n else "dim")
        for j in link_jobs:
            j.submitting = False
            if j.cancel.is_set():
                self._job_finish(j, "cancelled")
            else:
                self._maybe_finish(j)
        self.log("链接解析完成：成功 %d / %d 条" % (ok_n, total), "ok" if ok_n else "warn")
        self.bus.emit("link_done", {"ok": ok_n, "total": total})
        self.bus.emit("idle", {"kind": "link"})
        self.emit_stats()

    # ------------------------------------------------------------------ 目录整理
    def _cmd_fix_dirs(self, dry_run: bool = False, **kw) -> None:
        """按当前模板把已下载文件归位到对应博主目录（只搬文件，不整体搬月份目录）。"""
        root = save_root_resolved()
        tpl = self.cfg.get("path_template") or paths.DEFAULT_TEMPLATE
        rows = db.iter_files_for_repair()
        total = len(rows)
        if not total:
            self.log("库里没有已下载的文件记录，无需整理")
            self.bus.emit("fix_done", {"total": 0, "moved": 0, "failed": 0})
            self.bus.emit("idle", {"kind": "fixdirs"})
            return
        self.bus.emit("busy", {"kind": "fixdirs", "label": "整理目录（%d 个文件）…" % total})
        self.log("开始按博主整理已下载文件：%d 个（%s）" % (total, "预演" if dry_run else "实际移动"))
        moved = same = missing = failed = 0
        path_updates: List[tuple] = []
        dir_map: Dict[str, str] = {}
        # 喜欢 / 收藏条目要回到各自的子目录，不能一律按主模板搬
        try:
            fav_map = db.fav_source_map()
            fav_names = db.fav_author_map()
        except Exception:
            fav_map, fav_names = {}, {}
        fav_own = bool(self.cfg.get("fav_own_folder", True))
        fav_split = fav_own or str(self.cfg.get("fav_layout") or "author_time") != "main"
        for i, r in enumerate(rows, 1):
            try:
                src = Path(r.get("path") or "")
                if not r.get("path") or not src.exists():
                    missing += 1
                    continue
                _aid = str(r.get("aweme_id") or "")
                au = Author(sec_uid=str(r.get("sec_uid") or ""),
                            nickname=str(r.get("nickname") or "")
                                     or str(fav_names.get(_aid) or ""),
                            unique_id=str(r.get("unique_id") or ""))
                aw = Aweme(aweme_id=_aid, sec_uid=au.sec_uid,
                           create_time=int(r.get("create_time") or 0),
                           kind=str(r.get("aweme_kind") or "video"))
                d_root, d_tpl = root, tpl
                fav_src = fav_map.get(aw.aweme_id) if fav_split else ""
                if fav_src:
                    d_root, d_tpl = self._fav_storage(fav_src)
                dest_dir = paths.build_dir(d_root, d_tpl, au, aw)
                dest = dest_dir / src.name
                dir_map[aw.aweme_id] = str(dest_dir)
                if src.parent == dest_dir or str(src.parent).lower() == str(dest_dir).lower():
                    same += 1
                    continue
                if dry_run:
                    moved += 1
                    continue
                dest_dir.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    try:
                        if dest.stat().st_size == src.stat().st_size:
                            src.unlink()
                            path_updates.append((str(dest), r["fid"]))
                            moved += 1
                            continue
                        dest.unlink()
                    except Exception:
                        pass
                shutil.move(str(src), str(dest))
                path_updates.append((str(dest), r["fid"]))
                moved += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                if failed <= 20:
                    self.log("整理失败 %s：%s" % (Path(r.get("path") or "").name, exc), "error")
            if i % 300 == 0:
                self.bus.emit("fix_progress", {"done": i, "total": total, "moved": moved})
                self.log("整理进度 %d/%d，已移动 %d" % (i, total, moved), "dim")
        meta_moved = 0
        if not dry_run:
            try:
                db.update_file_paths(path_updates)
                db.set_aweme_dirs([(d, k) for k, d in dir_map.items()])
                meta_moved = self._organize_meta(root)
            except Exception as exc:  # noqa: BLE001
                self.log("写回数据库失败：%s" % exc, "error")
            removed = self._prune_empty_dirs(root)
            if removed:
                self.log("清掉 %d 个空目录" % removed, "dim")
        if meta_moved:
            self.log("一并移动 %d 个说明/元数据文件（.json/.txt）" % meta_moved, "dim")
        self.log("整理完成：移动 %d，已在正确位置 %d，源文件缺失 %d，失败 %d" % (
            moved, same, missing, failed), "ok" if not failed else "warn")
        self.bus.emit("fix_done", {"total": total, "moved": moved, "same": same,
                                   "missing": missing, "failed": failed})
        self.bus.emit("idle", {"kind": "fixdirs"})
        self.emit_stats()

    def _organize_meta(self, root: Path) -> int:
        """把散落的 {aweme_id}.json / .txt 说明文件归到作品所属目录。

        不依赖数据库里的旧目录记录，直接按文件名里的作品 id 反查目标目录，
        所以重复执行安全（已在正确位置就跳过）。
        """
        dirs = db.aweme_dirs()
        if not dirs:
            return 0
        n = 0
        for cur, dirnames, filenames in os.walk(str(root)):
            base = Path(cur)
            if base.name.lower() in ("data", "cache", "logs"):
                dirnames[:] = []
                continue
            for fn in filenames:
                low = fn.lower()
                if low.endswith(".json"):
                    stem = fn[:-5]
                elif low.endswith(".txt"):
                    stem = fn[:-4]
                else:
                    continue
                if not stem.isdigit():
                    continue
                target = dirs.get(stem) or ""
                if not target:
                    continue
                dest_dir = Path(target)
                if str(dest_dir).lower() == str(base).lower():
                    continue
                try:
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest = dest_dir / fn
                    if dest.exists():
                        dest.unlink()
                    shutil.move(str(base / fn), str(dest))
                    n += 1
                except Exception:
                    pass
        return n

    def _prune_empty_dirs(self, root: Path) -> int:
        """自底向上删除空目录（不删根）。"""
        gone = 0
        try:
            for cur, dirs, files in os.walk(str(root), topdown=False):
                p = Path(cur)
                if p == root:
                    continue
                try:
                    if not any(p.iterdir()):
                        p.rmdir()
                        gone += 1
                except Exception:
                    pass
        except Exception:
            pass
        return gone
    def _cmd_stop_collect(self, **kw) -> None:
        self._collect_cancel.set()
        self.log("已请求停止采集")

    # ------------------------------------------------------------------ 任务
    def _job_begin(self, sec_uid: str, nickname: str, mode: str) -> DlJob:
        """取得（或新建）该博主的下载任务；同一博主运行中则复用。"""
        with self._dl_lock:
            cur = self._job_by_uid.get(sec_uid)
            job = self._jobs.get(cur) if cur else None
            if job is not None and job.state in ("collect", "running", "paused"):
                job.mode = mode
                job.submitting = True
                return job
            self._job_seq += 1
            job = DlJob("job%d" % self._job_seq, sec_uid, nickname, mode)
            self._jobs[job.jid] = job
            self._job_by_uid[sec_uid] = job.jid
            ended = [k for k, v in self._jobs.items()
                     if v.state in ("done", "cancelled", "failed")]
            for k in ended[:max(0, len(self._jobs) - 50)]:
                dead = self._jobs.pop(k, None)
                if dead is not None and self._job_by_uid.get(dead.sec_uid) == k:
                    self._job_by_uid.pop(dead.sec_uid, None)
        self.bus.emit("job_new", {"jid": job.jid, "sec_uid": sec_uid,
                                  "nickname": nickname or sec_uid[:10], "mode": mode})
        self._job_emit(job, force=True)
        return job

    def job_get(self, jid: str) -> Optional[DlJob]:
        with self._dl_lock:
            return self._jobs.get(jid)

    def jobs_snapshot(self) -> List[Dict[str, Any]]:
        with self._dl_lock:
            return [{"jid": j.jid, "sec_uid": j.sec_uid, "nickname": j.nickname,
                     "mode": j.mode, "state": j.state, "pct": j.pct,
                     "files_total": j.files_total, "files_done": j.files_done,
                     "files_failed": j.files_failed} for j in self._jobs.values()]

    def _job_payload(self, job: DlJob) -> Dict[str, Any]:
        job.bytes_done = sum(int(i.get("done") or 0) for i in job.files.values())
        job.bytes_total = sum(int(i.get("total") or 0) for i in job.files.values())
        now = time.time()
        return {"jid": job.jid, "sec_uid": job.sec_uid, "nickname": job.nickname,
                "mode": job.mode, "state": job.state, "pct": job.pct,
                "files_total": job.files_total, "files_done": job.files_done,
                "files_failed": job.files_failed, "bytes_done": job.bytes_done,
                "bytes_total": job.bytes_total, "awemes_total": job.awemes_total,
                "awemes_done": job.awemes_done,
                "secs": int(max(0.0, (job.finished_at or now) - job.started_at))}

    def _job_emit(self, job: Optional[DlJob], force: bool = False) -> None:
        if job is None:
            return
        now = time.time()
        if not force and now - job._last_emit < 0.2:
            return
        job._last_emit = now
        with self._dl_lock:
            payload = self._job_payload(job)
        self.bus.emit("job_update", payload)

    def _job_finish(self, job: Optional[DlJob], state: str = "done") -> None:
        if job is None:
            return
        with self._dl_lock:
            if job.state in ("done", "failed"):
                return
            was = job.state
            job.state = state
            job.finished_at = time.time()
            payload = self._job_payload(job)
        self.bus.emit("job_update", payload)
        self.bus.emit("job_done", {"jid": job.jid, "state": state,
                                   "files_done": job.files_done,
                                   "files_failed": job.files_failed})
        label = job.nickname or job.sec_uid[:10]
        if state == "done":
            extra = ("，失败 %d" % job.files_failed) if job.files_failed else ""
            self.log("[%s] 下载完成：%d 个文件%s" % (label, job.files_done, extra),
                     "warn" if job.files_failed else "ok")
        elif state == "cancelled":
            if was != "cancelled":
                self.log("[%s] 任务已取消" % label, "warn")
        elif state == "failed":
            self.log("[%s] 任务失败" % label, "error")

    def _maybe_finish(self, job: Optional[DlJob]) -> None:
        """所有已入队文件都处理完、且不再提交新文件时，收尾任务。"""
        if job is None or job.submitting:
            return
        with self._dl_lock:
            left = job.files_total - job.files_done - job.files_failed
            st = job.state
        if left <= 0 and st in ("collect", "running", "paused"):
            self._job_finish(job, "done")

    def _wait_pause(self, job: Optional[DlJob]) -> bool:
        """任务处于暂停时阻塞；返回 False 表示已取消。"""
        if job is None:
            return True
        while job.pause.is_set():
            if job.cancel.is_set():
                return False
            time.sleep(0.2)
        return not job.cancel.is_set()

    def pause_jobs(self, jid: str = "", pause: bool = True) -> int:
        """暂停 / 继续下载任务；jid 为空表示全部。返回受影响的任务数。"""
        with self._dl_lock:
            if jid:
                job = self._jobs.get(jid)
                targets = [job] if job is not None else []
            else:
                targets = [j for j in self._jobs.values()
                           if j.state in ("collect", "running", "paused")]
        n = 0
        for job in targets:
            if job is None or job.state in ("done", "cancelled", "failed"):
                continue
            if pause:
                job.pause.set()
                with self._dl_lock:
                    job.state = "paused"
            else:
                job.pause.clear()
                with self._dl_lock:
                    job.state = "running" if job.files_total else "collect"
            self._job_emit(job, force=True)
            n += 1
        return n

    def cancel_job(self, jid: str = "") -> int:
        """取消下载任务（jid 为空 = 全部）；排队中的直接作废，在下包的立即中断。"""
        with self._dl_lock:
            if jid:
                job = self._jobs.get(jid)
                jobs = [job] if job is not None else []
            else:
                jobs = [j for j in self._jobs.values()
                        if j.state in ("collect", "running", "paused")]
            pairs = [(j, [t for t, jj in self._dl_job.items() if jj == j.jid])
                     for j in jobs]
        n = 0
        for job, tids in pairs:
            job.pause.clear()
            job.cancel.set()
            with self._dl_lock:
                job.state = "cancelled"
                job.finished_at = time.time()
            for tid in tids:
                ev = self._dl_cancel.get(tid)
                if ev is not None:
                    ev.set()
                with self._dl_lock:
                    fut = self._futures.get(tid)
                dropped = False
                try:
                    dropped = bool(fut is not None and fut.cancel())
                except Exception:
                    dropped = False
                if dropped:
                    name = ""
                    with self._dl_lock:
                        info = job.files.get(tid)
                        if info is not None:
                            info["state"] = "cancelled"
                            name = str(info.get("name") or "")
                        job.files_done += 1
                        self._dl_job.pop(tid, None)
                        self._dl_cancel.pop(tid, None)
                        self._futures.pop(tid, None)
                    self.bus.emit(DL_DONE, {"id": tid, "ok": False, "cancelled": True,
                                            "name": name, "jid": job.jid})
            self._job_emit(job, force=True)
            self.bus.emit("job_done", {"jid": job.jid, "state": "cancelled",
                                       "files_done": job.files_done,
                                       "files_failed": job.files_failed})
            self.log("[%s] 已取消该任务" % (job.nickname or job.sec_uid[:10]), "warn")
            n += 1
        return n

    def cancel_task(self, task_id: int) -> bool:
        """取消单个文件下载。"""
        tid = int(task_id)
        with self._dl_lock:
            ev = self._dl_cancel.get(tid)
            jid = self._dl_job.get(tid, "")
            fut = self._futures.get(tid)
            job = self._jobs.get(jid)
        if ev is not None:
            ev.set()
        dropped = False
        try:
            dropped = bool(fut is not None and fut.cancel())
        except Exception:
            dropped = False
        if dropped and job is not None:
            name = ""
            with self._dl_lock:
                info = job.files.get(tid)
                if info is not None:
                    info["state"] = "cancelled"
                    name = str(info.get("name") or "")
                job.files_done += 1
                self._dl_job.pop(tid, None)
                self._dl_cancel.pop(tid, None)
                self._futures.pop(tid, None)
            self.bus.emit(DL_DONE, {"id": tid, "ok": False, "cancelled": True,
                                    "name": name, "jid": job.jid})
            self._job_emit(job, force=True)
        return bool(ev is not None or dropped)

    def stop_all(self) -> None:
        """全部停止：中断采集并取消所有下载（UI 直接调用，不走命令队列）。"""
        self._collect_cancel.set()
        self.pause_jobs("", False)
        n = self.cancel_job("")
        if n:
            self.log("已全部停止：采集中断，取消 %d 个下载任务" % n, "warn")

    def _cmd_pause_download(self, jid: str = "", pause: bool = True, **kw) -> None:
        n = self.pause_jobs(jid, pause)
        self.log(("已暂停 %d 个下载任务" % n) if pause else ("已继续 %d 个下载任务" % n),
                 "warn" if pause else "ok")

    def _cmd_cancel_download(self, jid: str = "", task_id: int = 0, **kw) -> None:
        if task_id:
            self.cancel_task(int(task_id))
        else:
            self.cancel_job(jid)

    def _cmd_stop_all(self, **kw) -> None:
        self.stop_all()

    # ------------------------------------------------------------------ 下载
    def _image_fmt(self) -> str:
        """当前图片保存格式：original / jpg / png / webp。"""
        v = str(self.cfg.get("image_format") or "original").strip().lower()
        if v in imagefmt.SUPPORTED or v in imagefmt.ORIGINAL:
            return v
        return "original"

    def _fav_storage(self, source: str) -> "tuple":
        """喜欢 / 收藏条目的下载根与模板：<存储根目录>\喜欢|收藏 + 分类层级。"""
        root = save_root_resolved()
        tpl = self.cfg.get("path_template") or paths.DEFAULT_TEMPLATE
        src = str(source or "").strip().lower()
        if src not in paths.FAV_DIRS:
            return root, tpl
        root = paths.fav_root(root, src, bool(self.cfg.get("fav_own_folder", True)))
        alt = paths.fav_template(str(self.cfg.get("fav_layout") or "author_time"))
        return root, (alt or tpl)

    def _enqueue_downloads(self, aw: Aweme, author: Author,
                           job: Optional[DlJob] = None,
                           root: Optional[Path] = None, tpl: str = "") -> int:
        if not aw.medias:
            db.set_aweme_status(aw.aweme_id, "no_media")
            return 0
        if job is not None and not self._wait_pause(job):
            return 0
        root = Path(root) if root else save_root_resolved()
        tpl = tpl or self.cfg.get("path_template") or paths.DEFAULT_TEMPLATE
        try:
            dest_dir = paths.build_dir(root, tpl, author, aw)
        except Exception:
            dest_dir = Path(root)
        self._aweme_dest[aw.aweme_id] = str(dest_dir)
        skip = bool(self.cfg.get("skip_existing", True))
        img_ext = imagefmt.ext_for(self._image_fmt())
        queued = 0
        for media in aw.medias:
            if media.kind == "image" and img_ext:
                media.save_ext = img_ext
            try:
                dest = paths.build_file_path(root, tpl, author, aw, media)
            except Exception:
                continue
            if skip and db.file_exists(aw.aweme_id, media.index, media.kind):
                continue
            if skip and dest.exists() and dest.stat().st_size > 0:
                db.record_file(aw.aweme_id, aw.sec_uid, media.kind, media.index,
                               str(dest), dest.stat().st_size, media.url)
                continue
            with self._dl_lock:
                self._dl_seq += 1
                task_id = self._dl_seq
                self._aweme_left[aw.aweme_id] = self._aweme_left.get(aw.aweme_id, 0) + 1
                if job is not None:
                    job.files_total += 1
                    job.files[task_id] = {"name": dest.name, "state": "queued",
                                          "done": 0, "total": 0, "err": ""}
                    self._dl_job[task_id] = job.jid
            fut = self._pool_get().submit(self._do_download, task_id, aw, author,
                                          media, dest, job)
            with self._dl_lock:
                self._futures[task_id] = fut
            queued += 1
        if queued == 0:
            # 全部文件已存在（或本就没有可下资源）→ 直接标记完成
            self._aweme_dest.pop(aw.aweme_id, None)
            db.set_aweme_status(aw.aweme_id, "done", str(dest_dir))
        return queued

    def _drop_partials(self, dest: Path, raw: Path) -> None:
        """取消 / 失败时清掉半截文件，避免留下 0 字节或 .src 残留。"""
        cands = [raw, dest]
        for p in (raw, dest):
            cands.append(p.with_name(p.name + ".part"))
        for p in cands:
            try:
                if p.exists():
                    p.unlink()
            except Exception:
                pass

    def _dl_tick(self, task_id: int, job: Optional[DlJob], done: int, total: int) -> None:
        with self._dl_lock:
            if job is not None:
                info = job.files.get(task_id)
                if info is not None:
                    info["done"] = int(done or 0)
                    info["total"] = int(total or 0)
                    if info.get("state") == "queued":
                        info["state"] = "running"
        self.bus.emit(DL_PROGRESS, {"id": task_id, "done": done, "total": total,
                                    "jid": job.jid if job is not None else ""})
        self._job_emit(job)

    def _finish_task(self, task_id: int, job: Optional[DlJob], aw: Aweme, author: Author,
                     ok: bool, cancelled: bool = False, name: str = "", jid: str = "",
                     path: str = "", size: int = 0, error: str = "") -> None:
        """收尾单个文件：注销注册表、累加任务进度、通知界面。"""
        with self._dl_lock:
            self._dl_cancel.pop(task_id, None)
            self._futures.pop(task_id, None)
            self._dl_job.pop(task_id, None)
            if job is not None:
                info = job.files.get(task_id)
                if info is not None:
                    info["state"] = "cancelled" if cancelled else ("done" if ok else "failed")
                    if error:
                        info["err"] = error
                if ok:
                    job.files_done += 1
                else:
                    job.files_failed += 1
        payload = {"id": task_id, "ok": bool(ok), "name": name, "jid": jid}
        if cancelled:
            payload["cancelled"] = True
            payload["error"] = "cancelled"
        elif ok:
            payload["path"] = path
            payload["size"] = size
        else:
            payload["error"] = error
        self.bus.emit(DL_DONE, payload)
        self._job_emit(job, force=True)
        self._after_download(aw, author)
        self._maybe_finish(job)

    def _do_download(self, task_id: int, aw: Aweme, author: Author,
                     media: Media, dest: Path, job: Optional[DlJob] = None) -> None:
        name = dest.name
        jid = job.jid if job is not None else ""
        ev = threading.Event()
        with self._dl_lock:
            self._dl_cancel[task_id] = ev
            if job is not None:
                info = job.files.get(task_id)
                if info is not None:
                    info["state"] = "running"
                # 采集阶段已结束（不再提交新作品）时，任务状态从「采集中」转为「下载中」
                if job.state == "collect" and not job.submitting:
                    job.state = "running"
        self.bus.emit(DL_START, {"id": task_id, "aweme_id": aw.aweme_id, "name": name,
                                 "kind": media.kind, "dest": str(dest), "jid": jid})
        sess = self._http()
        # 图片选了保存格式时先下到 .src 原始文件，再本地转码
        convert_to = media.save_ext if (media.kind == "image" and media.save_ext) else ""
        raw = dest.with_name(dest.name + ".src") if convert_to else dest
        if not self._wait_pause(job):
            self._drop_partials(dest, raw)
            self._finish_task(task_id, job, aw, author, ok=False, cancelled=True,
                              name=name, jid=jid)
            return
        try:
            result: DownloadResult = download_file(
                sess, media.urls, raw,
                timeout=int(self.cfg.get("request_timeout") or 40),
                retry=int(self.cfg.get("retry") or 3),
                cancel=ev,
                pause=(job.pause if job is not None else None),
                on_progress=lambda d, t: self._dl_tick(task_id, job, d, t),
            )
        except Exception as exc:  # noqa: BLE001
            self.log("下载异常 %s：%s: %s" % (name, type(exc).__name__, exc), "error")
            self._drop_partials(dest, raw)
            self._finish_task(task_id, job, aw, author, ok=False, name=name, jid=jid,
                              error="%s: %s" % (type(exc).__name__, exc))
            return
        if (not result.ok) and (ev.is_set() or result.error == "cancelled"):
            self._drop_partials(dest, raw)
            self._finish_task(task_id, job, aw, author, ok=False, cancelled=True,
                              name=name, jid=jid)
            self.log("已取消下载 %s" % name, "dim")
            return
        final_path = dest
        final_size = result.size
        final_name = name
        if result.ok and convert_to:
            ok, err = imagefmt.convert(raw, convert_to, dest)
            if ok:
                try:
                    final_size = dest.stat().st_size
                except Exception:
                    final_size = result.size
            else:
                real = (imagefmt.sniff(raw) or "webp").lower()
                fallback = dest.with_suffix("." + real)
                try:
                    os.replace(str(raw), str(fallback))
                except Exception:
                    fallback = raw
                final_path = fallback
                final_name = fallback.name
                try:
                    final_size = fallback.stat().st_size
                except Exception:
                    final_size = result.size
                self.log("图片转码失败（%s），已保留原格式：%s" % (err, final_name), "warn")
        if result.ok:
            if raw != final_path and raw.exists():
                try:
                    raw.unlink()
                except Exception:
                    pass
            db.record_file(aw.aweme_id, aw.sec_uid, media.kind, media.index,
                           str(final_path), final_size, media.url)
            self._finish_task(task_id, job, aw, author, ok=True, name=final_name, jid=jid,
                              path=str(final_path), size=final_size)
        else:
            if raw != dest and raw.exists():
                try:
                    raw.unlink()
                except Exception:
                    pass
            db.record_file(aw.aweme_id, aw.sec_uid, media.kind, media.index,
                           str(dest), 0, media.url, status="failed")
            self._finish_task(task_id, job, aw, author, ok=False, name=name, jid=jid,
                              error=result.error or "下载失败")
            self.log(f"下载失败 {name}：{result.error}", "error")

    def _after_download(self, aw: Aweme, author: Author) -> None:
        with self._dl_lock:
            left = self._aweme_left.get(aw.aweme_id, 1) - 1
            self._aweme_left[aw.aweme_id] = left
        if left > 0:
            return
        with self._dl_lock:
            self._aweme_left.pop(aw.aweme_id, None)
        directory = self._aweme_dest.pop(aw.aweme_id, "")
        if not directory:
            root = save_root_resolved()
            tpl = self.cfg.get("path_template") or ""
            directory = str(paths.build_dir(root, tpl, author, aw))
        try:
            db.set_aweme_status(aw.aweme_id, "done", directory)
        except Exception:
            pass
        self._write_meta(aw, author, Path(directory))
        try:
            for src in db.fav_of(aw.aweme_id):
                db.set_fav_status(src, [aw.aweme_id], "done")
                self.bus.emit("fav_status", {"source": src, "ids": [aw.aweme_id],
                                             "status": "done"})
        except Exception:
            pass
        self.bus.emit("aweme_done", {"aweme_id": aw.aweme_id})

    def _write_meta(self, aw: Aweme, author: Author, directory: Path) -> None:
        if not self.cfg.get("save_meta", True):
            return
        try:
            directory.mkdir(parents=True, exist_ok=True)
            info = {
                "aweme_id": aw.aweme_id,
                "desc": aw.desc,
                "create_time": aw.create_time,
                "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(aw.create_time or time.time())),
                "author": {"sec_uid": author.sec_uid, "nickname": author.nickname,
                           "unique_id": author.unique_id},
                "kind": aw.kind,
                "statistics": aw.statistics,
                "files": [{"index": m.index, "kind": m.kind, "url": m.url,
                           "width": m.width, "height": m.height,
                           "size": m.size, "bitrate": m.bitrate, "codec": m.codec}
                          for m in aw.medias],
            }
            (directory / f"{aw.aweme_id}.json").write_text(
                json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
            if aw.desc:
                (directory / f"{aw.aweme_id}.txt").write_text(
                    f"{aw.desc}\n\n作者：{author.nickname}\n链接：https://www.douyin.com/video/{aw.aweme_id}\n",
                    encoding="utf-8")
            if self.cfg.get("save_cover") and aw.cover:
                cover = directory / f"{aw.aweme_id}_cover.jpg"
                if not cover.exists():
                    from .net import fetch_bytes
                    data = fetch_bytes(self._http(), aw.cover)
                    if data:
                        cover.write_bytes(data)
        except Exception:
            pass

    def download_pending(self) -> int:
        """把库里状态为 pending 的作品重新排进下载队列。"""
        rows = db.pending_awemes()
        if not rows:
            self.log("没有待下载的作品")
            return 0
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            groups.setdefault(str(row.get("sec_uid") or ""), []).append(row)
        n = 0
        for sec_uid, items in groups.items():
            if not sec_uid:
                continue
            arow = db.get_author(sec_uid) or {}
            job = self._job_begin(sec_uid, arow.get("nickname") or sec_uid[:10], "续传")
            with self._dl_lock:
                job.awemes_total = max(job.awemes_total, len(items))
            author = Author(sec_uid=sec_uid, nickname=arow.get("nickname") or "",
                            unique_id=arow.get("unique_id") or "")
            for row in items:
                if job.cancel.is_set():
                    break
                if not self._wait_pause(job):
                    break
                aw = db.rebuild_aweme(row)
                if not aw:
                    continue
                n += self._enqueue_downloads(aw, author, job)
                with self._dl_lock:
                    job.awemes_done += 1
                self._job_emit(job)
            job.submitting = False
            if job.cancel.is_set():
                self._job_finish(job, "cancelled")
            else:
                self._maybe_finish(job)
        self.log(f"重新排队 {n} 个下载任务")
        return n

    # -------------------------------------------------------------- 图片格式转换
    def _cmd_convert_images(self, limit: int = 0, **kw) -> None:
        """把已下载的图片就地转成当前设置的格式（数据库路径同步更新）。"""
        fmt = self._image_fmt()
        if fmt in imagefmt.ORIGINAL:
            self.log("当前图片格式是「原样」，请先在设置里改成 JPG / PNG / WebP", "warn")
            self.bus.emit("convert_done", {"ok": 0, "skip": 0, "failed": 0,
                                           "total": 0, "fmt": fmt, "empty": True})
            return
        if self._conv_thread is not None and self._conv_thread.is_alive():
            self.log("图片格式转换正在进行中，请等它结束", "warn")
            return
        self._conv_thread = threading.Thread(
            target=self._convert_worker, args=(fmt, max(0, int(limit or 0))),
            name="imgconv", daemon=True)
        self._conv_thread.start()

    def _convert_worker(self, fmt: str, limit: int) -> None:
        t0 = time.time()
        try:
            rows = [r for r in db.iter_files_for_repair()
                    if (r.get("kind") or "") == "image" and (r.get("path") or "")]
        except Exception as exc:  # noqa: BLE001
            self.log("读取文件清单失败：%s" % exc, "error")
            return
        if limit > 0:
            rows = rows[:limit]
        total = len(rows)
        if total == 0:
            self.log("库里没有已下载的图片", "warn")
            self.bus.emit("convert_done", {"ok": 0, "skip": 0, "failed": 0,
                                           "total": 0, "fmt": fmt, "empty": True})
            return
        self.log("开始转换已下载图片：%d 张 → %s（原文件会被替换）" % (total, fmt.upper()))
        ok = skip = failed = 0
        updates: List[tuple] = []
        for i, row in enumerate(rows, 1):
            if self._stop.is_set():
                break
            p = Path(str(row.get("path")))
            try:
                if not p.exists():
                    skip += 1
                elif not imagefmt.needs_convert(p, fmt):
                    skip += 1
                else:
                    good, err = imagefmt.convert(p, fmt)
                    if good:
                        updates.append((str(p.with_suffix("." + fmt)), row.get("fid")))
                        ok += 1
                        if len(updates) >= 100:
                            db.update_file_paths(updates)
                            updates = []
                    else:
                        failed += 1
                        if failed <= 5:
                            self.log("转换失败 %s：%s" % (p.name, err), "warn")
            except Exception:  # noqa: BLE001
                failed += 1
            if i % 50 == 0 or i == total:
                self.bus.emit("convert_progress", {"done": i, "total": total,
                                                   "ok": ok, "skip": skip, "failed": failed})
        if updates:
            try:
                db.update_file_paths(updates)
            except Exception as exc:  # noqa: BLE001
                self.log("写回图片路径失败：%s" % exc, "error")
        spend = time.time() - t0
        self.bus.emit("convert_done", {"ok": ok, "skip": skip, "failed": failed,
                                       "total": total, "fmt": fmt, "sec": round(spend, 1)})
        self.log("图片转换完成：成功 %d，跳过 %d，失败 %d，用时 %.1fs" % (ok, skip, failed, spend),
                 "ok" if failed == 0 else "warn")

    # ------------------------------------------------------------------ 监控
    def set_monitor(self, on: bool) -> None:
        if on:
            if self._monitor_thread and self._monitor_thread.is_alive():
                return
            self._monitor_stop.clear()
            self._monitor_thread = threading.Thread(target=self._monitor_loop,
                                                    name="monitor", daemon=True)
            self._monitor_thread.start()
            self.log(f"监控已开启（每 {self.cfg.get('monitor_interval_min')} 分钟检查一次）", "ok")
        else:
            self._monitor_stop.set()
            self._monitor_thread = None
            self.log("监控已停止", "warn")

    def _monitor_loop(self) -> None:
        # 启动后先等 20 秒，避免和手动操作抢浏览器
        self._monitor_stop.wait(20)
        while not self._monitor_stop.is_set():
            try:
                rows = [r for r in db.list_authors() if r.get("monitor")]
                if rows and self._q.qsize() < 2:
                    uids = [r["sec_uid"] for r in rows]
                    self.log(f"监控轮询：检查 {len(uids)} 个博主")
                    self._q.put(("collect", {"uids": uids, "first_page_only": True,
                                             "download": True, "silent": True}))
            except Exception as exc:  # noqa: BLE001
                self.log(f"监控异常：{exc}", "error")
            interval = max(1, int(self.cfg.get("monitor_interval_min") or 15)) * 60
            jitter = random.randint(0, max(0, int(self.cfg.get("monitor_jitter_sec") or 0)))
            end = time.time() + interval + jitter
            while time.time() < end and not self._monitor_stop.is_set():
                if self._monitor_stop.wait(1.0):
                    break

    # ------------------------------------------------------------------ 关闭
    def shutdown(self) -> None:
        try:
            self.stop_all()
        except Exception:
            pass
        self._stop.set()
        self._monitor_stop.set()
        self._collect_cancel.set()
        self._q.put(None)
        try:
            if self.session:
                self.session.close()
        except Exception:
            pass
