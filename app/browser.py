# -*- coding: utf-8 -*-
"""基于真实浏览器的抖音采集器（导航 + 网络嗅探，不需要自己算 a_bogus）。"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.request
from urllib.parse import quote
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import COOKIE_FILE, STATE_FILE, ensure_dirs
from .models import Author, Aweme, parse_author, parse_aweme

try:
    from playwright.sync_api import sync_playwright, Browser, BrowserContext, Page
except Exception:  # pragma: no cover
    sync_playwright = None
    Browser = BrowserContext = Page = Any  # type: ignore

UA_TPL = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/{ver} Safari/537.36")
UA_DEFAULT = UA_TPL.format(ver="131.0.0.0")

HOME = "https://www.douyin.com/"
LOGIN_KEYS = ("sessionid", "sessionid_ss", "sid_tt", "sid_guard")
POST_PATHS = ("/aweme/v1/web/aweme/post/", "/aweme/v1/web/user/post/")
# 注意：不能把 /user/profile/self/ 放进来 —— 页面会先请求「自己」，会把作者信息污染成当前登录账号
PROFILE_PATHS = ("/aweme/v1/web/user/profile/other/",)
DETAIL_PATHS = ("/aweme/v1/web/aweme/detail/",)
# 从分享文案 / 链接里抠出作品 id
_URL_RE = __import__("re").compile(r"https?://[\w.\-]+/[^\s\u4e00-\u9fff]+")
_AWEME_ID_RE = __import__("re").compile(r"(?:/video/|/note/|modal_id=|/share/video/)(\d{6,})")
FOLLOW_PATHS = ("/aweme/v1/web/user/following/list/", "/aweme/v1/web/user/following/")
# 关注列表页（新版是 /follow；?showTab=following 已失效，会停在「作品」tab）
FOLLOW_URLS = ("https://www.douyin.com/follow", "https://www.douyin.com/follow?from_nav=1")
# 我喜欢 / 我的收藏（都挂在 user/self 页的 tab 上）
FAV_PATHS = ("/aweme/v1/web/aweme/favorite/",)
COLLECT_PATHS = ("/aweme/v1/web/aweme/listcollection/",)
FAV_URL = "https://www.douyin.com/user/self?showTab=like"
COLLECT_URL = "https://www.douyin.com/user/self?showTab=collect"
# 博主标识：主页链接里的 sec_uid 段 / 直接粘贴的 sec_uid
_USER_RE = re.compile(r"/user/([A-Za-z0-9_\-]{7,})")
_SEC_UID_RE = re.compile(r"^MS4wLjAB[A-Za-z0-9_\-]{6,}$")
SEC_UID_QUERY_RE = re.compile(r"[?&]sec_uid=([A-Za-z0-9_\-]{7,})")
SEARCH_API = "/aweme/v1/web/discover/search/"
SEARCH_URL = "https://www.douyin.com/search/%s?type=user"
# 抖音号 -> 用户信息的免签名老接口（毫秒级，比搜索页可靠）
IES_USER_API = "https://www.iesdouyin.com/web/api/v2/user/info/?unique_id=%s"
# 搜索页里用户卡片的链接（接口没数据时用来兜底）
_DOM_USERS_JS = """() => [...document.querySelectorAll('a[href*="/user/"]')]
  .map(a => a.getAttribute('href') || '')
  .filter(h => h.indexOf('/user/self') < 0)
  .map(h => { const m = h.match(/\\/user\\/([A-Za-z0-9_\\-]{7,})/); return m ? m[1] : ''; })
  .filter((v, i, arr) => v && arr.indexOf(v) === i)
  .slice(0, 10)"""
# 页面内同源取博主资料（不用打开主页，也就不会触发作品列表加载）
_PROFILE_JS = """async (sec) => {
  try {
    const u = '/aweme/v1/web/user/profile/other/?device_platform=webapp&aid=6383'
      + '&channel=channel_pc_web&publish_video_strategy_type=2'
      + '&version_code=170400&version_name=17.4.0&cookie_enabled=true'
      + '&platform=PC&downlink=10&sec_user_id=' + encodeURIComponent(sec);
    const r = await fetch(u, {credentials: 'include',
                             headers: {'referer': 'https://www.douyin.com/'}});
    if (!r.ok) return null;
    return await r.json();
  } catch (e) { return null; }
}"""

# 把所有可滚动容器（含 window）一起推到底：关注页的滚动容器不是 body
_SCROLL_ALL = ("""() => {
  const els = [...document.querySelectorAll("*")].filter(el => {
    const cs = getComputedStyle(el);
    return (cs.overflowY === "auto" || cs.overflowY === "scroll")
           && el.scrollHeight > el.clientHeight + 100;
  });
  els.forEach(el => { el.scrollTop = el.scrollHeight; });
  window.scrollTo(0, document.body.scrollHeight);
  return els.length;
}""")


class BrowserError(RuntimeError):
    pass


def _json_of(resp) -> Optional[dict]:
    try:
        body = resp.body()
    except Exception:
        return None
    if not body:
        return None
    try:
        data = json.loads(body.decode("utf-8", "ignore"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _extract_users(data: Any, depth: int = 0) -> List[dict]:
    """从任意响应里挖出用户对象列表。"""
    out: List[dict] = []
    if depth > 4:
        return out
    if isinstance(data, dict):
        for key in ("user_list", "followings", "users", "data"):
            val = data.get(key)
            if isinstance(val, list):
                for it in val:
                    if isinstance(it, dict):
                        obj = it.get("user") if isinstance(it.get("user"), dict) else it
                        if obj.get("sec_uid") and ("nickname" in obj or "unique_id" in obj):
                            out.append(obj)
        if out:
            return out
        for val in data.values():
            out.extend(_extract_users(val, depth + 1))
    elif isinstance(data, list):
        for it in data:
            out.extend(_extract_users(it, depth + 1))
    return out


class BrowserSession:
    def __init__(self, cfg: Dict[str, Any], log: Callable[..., None] = None):
        self.cfg = dict(cfg or {})
        self._log = log or (lambda *a, **k: None)
        self._pw = None
        self._browser = None
        self._context = None
        self._ua = UA_DEFAULT
        self._channel = ""
        self._lock = threading.RLock()
        # 无头模式临时覆盖：None = 按配置；True/False = 本次会话强制无头/有头
        # 扫码登录需要看到浏览器窗口，登录完成后恢复配置值
        self._headless_override: Optional[bool] = None
        self._headless_now = bool(self.cfg.get("headless"))
        # 上一次 fetch_following 是否走到了列表底部（用于判断能否清理已取关的博主）
        self.following_complete = False
        ensure_dirs()

    # ------------------------------------------------------------------ 生命周期
    def alive(self) -> bool:
        try:
            return self._browser is not None and self._browser.is_connected() and self._context is not None
        except Exception:
            return False

    def ensure(self) -> None:
        if self.alive():
            return
        self.close()
        if sync_playwright is None:
            raise BrowserError("未安装 playwright，请先执行: pip install playwright")
        self._pw = sync_playwright().start()
        headless = self.headless_now()
        args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-infobars",
            "--no-default-browser-check",
            "--no-first-run",
            "--mute-audio",
            "--lang=zh-CN",
        ]
        prefer = self.cfg.get("browser_channel") or "chrome"
        channels = [prefer] if prefer == "chromium" else [prefer, "msedge", "chrome", None]
        last_err = None
        browser = None
        for ch in channels:
            try:
                kwargs = {"headless": headless, "args": args}
                if ch:
                    kwargs["channel"] = ch
                browser = self._pw.chromium.launch(**kwargs)
                self._channel = ch or "bundled"
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                continue
        if browser is None:
            raise BrowserError(f"浏览器启动失败: {last_err}")
        self._browser = browser
        self._headless_now = headless
        try:
            ver = (browser.version or "131.0.0.0").split(".")[0]
            self._ua = UA_TPL.format(ver=f"{ver}.0.0.0")
        except Exception:
            self._ua = UA_DEFAULT

        ctx_kwargs: Dict[str, Any] = {
            "user_agent": self._ua,
            "locale": "zh-CN",
            "timezone_id": "Asia/Shanghai",
            "viewport": {"width": 1440, "height": 900},
            "extra_http_headers": {"Accept-Language": "zh-CN,zh;q=0.9"},
        }
        if STATE_FILE.exists():
            try:
                ctx_kwargs["storage_state"] = str(STATE_FILE)
            except Exception:
                pass
        self._context = browser.new_context(**ctx_kwargs)
        self._context.set_default_timeout(30000)
        self._context.set_default_navigation_timeout(60000)
        self._context.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "window.chrome=window.chrome||{runtime:{}};"
        )
        self._log(f"浏览器已启动（{self._channel}，headless={headless}）")

    def headless_now(self) -> bool:
        """当前生效的无头设置（含临时覆盖）。"""
        if self._headless_override is not None:
            return bool(self._headless_override)
        return bool(self.cfg.get("headless"))

    def set_headless(self, value: Optional[bool]) -> bool:
        """临时覆盖无头开关；value=None 表示恢复按配置。

        返回 True 表示浏览器需要重启（已关闭旧实例，下次 ensure() 按新值启动）。
        """
        new = None if value is None else bool(value)
        if new == self._headless_override:
            return False
        self._headless_override = new
        want = self.headless_now()
        if self.alive():
            self.close()
            self._log(f"浏览器已重启为{'无头' if want else '可见'}模式")
            return True
        return False

    def close(self) -> None:
        for obj in ("_context", "_browser"):
            try:
                o = getattr(self, obj)
                if o is not None:
                    o.close()
            except Exception:
                pass
            setattr(self, obj, None)
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._pw = None

    # ------------------------------------------------------------------ Cookie / 登录
    def _save_state(self) -> None:
        if not self._context:
            return
        ensure_dirs()
        try:
            self._context.storage_state(path=str(STATE_FILE))
        except Exception:
            pass
        try:
            COOKIE_FILE.write_text(self.cookie_header(), encoding="utf-8")
        except Exception:
            pass

    def cookies(self) -> Dict[str, str]:
        if not self._context:
            return {}
        try:
            items = self._context.cookies("https://www.douyin.com")
        except Exception:
            return {}
        return {c["name"]: c["value"] for c in items if c.get("name")}

    def cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.cookies().items() if k)

    def is_logged_in(self) -> bool:
        ck = self.cookies()
        return any(ck.get(k) for k in LOGIN_KEYS)

    def import_cookie_string(self, text: str) -> int:
        """从浏览器复制的一整串 cookie 导入，返回导入条数。"""
        self.ensure()
        raw = (text or "").strip()
        if not raw:
            return 0
        for prefix in ("Cookie:", "cookie:"):
            if raw.startswith(prefix):
                raw = raw[len(prefix):].strip()
        pairs = []
        for part in raw.replace("\n", ";").split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k and v:
                pairs.append((k, v))
        if not pairs:
            return 0
        cookies = []
        for k, v in pairs:
            cookies.append({
                "name": k, "value": v, "domain": ".douyin.com", "path": "/",
                "expires": -1, "httpOnly": False, "secure": True, "sameSite": "Lax",
            })
        try:
            self._context.clear_cookies()
        except Exception:
            pass
        self._context.add_cookies(cookies)
        self._save_state()
        self._log(f"已导入 {len(cookies)} 个 cookie")
        return len(cookies)

    def open_login(self) -> None:
        """打开抖音首页，交给用户扫码/短信登录（在浏览器窗口中操作）。

        已有抖音页面时复用并把窗口提到最前，避免重复登录时开出一堆标签页。
        """
        self.ensure()
        page = None
        for p in list(self._context.pages):
            try:
                if "douyin.com" in (p.url or ""):
                    page = p
                    break
            except Exception:
                continue
        if page is None:
            page = self._context.new_page()
        try:
            page.goto(HOME, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        try:
            page.bring_to_front()
        except Exception:
            pass

    def wait_login(self, timeout: int = 300,
                   tick: Callable[[int, int], None] = None) -> bool:
        self.ensure()
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.is_logged_in():
                self._save_state()
                return True
            if tick:
                try:
                    tick(int(time.time() - t0), timeout)
                except Exception:
                    pass
            time.sleep(1.5)
        return self.is_logged_in()

    def self_sec_uid(self) -> str:
        """当前登录账号的 sec_uid（通过 /user/self 重定向获取）。"""
        self.ensure()
        page = self._context.new_page()
        try:
            page.goto("https://www.douyin.com/user/self", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)
            url = page.url or ""
            if "/user/" in url:
                seg = url.split("/user/")[1].split("?")[0].split("/")[0]
                if seg and seg != "self":
                    return seg
            for _ in range(10):
                page.wait_for_timeout(700)
                url = page.url or ""
                if "/user/" in url:
                    seg = url.split("/user/")[1].split("?")[0].split("/")[0]
                    if seg and seg != "self":
                        return seg
            return ""
        except Exception:
            return ""
        finally:
            try:
                page.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ 采集
    def fetch_user(self, sec_uid: str, limit: int = 0, first_page_only: bool = False,
                   cancel=None, on_item: Callable[[Aweme], None] = None,
                   on_log: Callable[[str], None] = None) -> Tuple[Optional[Author], List[Aweme], Dict[str, Any]]:
        """打开博主主页，滚动加载，返回 (作者, 作品列表, 元信息)。"""
        self.ensure()
        log = on_log or self._log
        prefer = self.cfg.get("video_quality") or "auto"
        pause = int(self.cfg.get("scroll_pause_ms") or 1600)
        idle_rounds = max(2, int(self.cfg.get("page_idle_rounds") or 4))

        found: Dict[str, Aweme] = {}
        prof: Dict[str, Any] = {}
        state = {"pages": 0, "has_more": 0, "cursor": 0, "abort": False}
        page = self._context.new_page()

        def on_resp(resp):
            url = resp.url
            if "/aweme/" not in url:
                return
            try:
                if resp.status != 200:
                    return
            except Exception:
                return
            for p in PROFILE_PATHS:
                if p in url:
                    data = _json_of(resp)
                    if data:
                        u = data.get("user") if isinstance(data.get("user"), dict) else data
                        # 只认目标博主：别的请求（自己 / 推荐位）一律丢弃
                        if isinstance(u, dict) and str(u.get("sec_uid") or "") == sec_uid:
                            prof.update(u)
                        else:
                            # 接口没带 sec_uid 时，用 uid/sec_uid 字段的任何形态再比一次
                            inner = u.get("user") if isinstance(u.get("user"), dict) else u
                            if isinstance(inner, dict) and str(inner.get("sec_uid") or "") == sec_uid:
                                prof.update(inner)
                    return
            for p in POST_PATHS:
                if p in url:
                    data = _json_of(resp)
                    if not data:
                        return
                    lst = data.get("aweme_list")
                    if lst is None:
                        return
                    # 作品接口里的 author 一定属于该博主，用它兜底 profile 接口失败的情况
                    if not prof:
                        for _raw in lst:
                            _au = (_raw or {}).get("author") or {}
                            if str(_au.get("sec_uid") or "") == sec_uid and _au.get("nickname"):
                                prof.update(_au)
                                break
                    state["pages"] += 1
                    state["has_more"] = int(data.get("has_more") or 0)
                    state["cursor"] = data.get("max_cursor") or 0
                    for raw in lst:
                        a = parse_aweme(raw, prefer)
                        if not a:
                            continue
                        if a.aweme_id in found:
                            continue
                        found[a.aweme_id] = a
                        if on_item:
                            try:
                                on_item(a)
                            except Exception:
                                pass
                    return

        page.on("response", on_resp)
        try:
            page.goto(f"https://www.douyin.com/user/{sec_uid}", wait_until="domcontentloaded", timeout=60000)
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            # 等首个响应
            t0 = time.time()
            while time.time() - t0 < 25 and state["pages"] == 0:
                if cancel is not None and cancel.is_set():
                    break
                page.wait_for_timeout(500)
                if time.time() - t0 > 4:
                    try:
                        page.keyboard.press("Escape")
                    except Exception:
                        pass

            if state["pages"] == 0:
                url = page.url or ""
                if "login" in url or "passport" in url:
                    raise BrowserError("当前未登录抖音，请先在「登录」里扫码或导入 Cookie")
                log("未收到作品接口响应，页面可能被验证码拦截")

            if not first_page_only and (limit <= 0 or len(found) < limit):
                idle = 0
                tries = 0
                while not state["abort"]:
                    if cancel is not None and cancel.is_set():
                        break
                    if limit and len(found) >= limit:
                        break
                    if state["pages"] > 0 and state["has_more"] == 0:
                        break
                    before_pages, before_n = state["pages"], len(found)
                    tries += 1
                    try:
                        page.mouse.move(720, 500)
                        page.mouse.wheel(0, 2600)
                        page.evaluate("window.scrollBy(0, Math.min(2600, document.body.scrollHeight))")
                    except Exception:
                        pass
                    page.wait_for_timeout(pause)
                    if state["pages"] == before_pages and len(found) == before_n:
                        idle += 1
                        if idle >= idle_rounds:
                            break
                        # 卡住时多滚两下
                        if idle % 2 == 0:
                            try:
                                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                                page.mouse.wheel(0, 4000)
                            except Exception:
                                pass
                    else:
                        idle = 0
                    if tries > 600:
                        break
        finally:
            try:
                page.close()
            except Exception:
                pass

        author = parse_author(prof) if prof else None
        if author is None:
            author = Author(sec_uid=sec_uid)
        else:
            author.sec_uid = author.sec_uid or sec_uid
        if not author.nickname:
            # 昵称拿不到时不能退化成 sec_uid 目录：先留空，交给 engine 用数据库里的昵称补
            log("没能取到该博主的昵称，将用数据库中已有昵称或抖音号命名目录")
        items = sorted(found.values(), key=lambda a: a.create_time, reverse=True)
        if limit and len(items) > limit:
            items = items[:limit]
        meta = {"pages": state["pages"], "has_more": state["has_more"],
                "cursor": state["cursor"], "count": len(items)}
        self._save_state()
        return author, items, meta

    def fetch_following(self, limit: int = 0, cancel=None,
                        on_item: Callable[[Author], None] = None,
                        on_log: Callable[[str], None] = None) -> List[Author]:
        """打开「关注」页，滚动加载并收集博主。"""
        self.ensure()
        log = on_log or self._log
        pause = int(self.cfg.get("scroll_pause_ms") or 1600)
        found: Dict[str, Author] = {}
        state = {"pages": 0, "has_more": 1, "bad": 0}
        page = self._context.new_page()

        def on_resp(resp):
            url = resp.url
            if "/aweme/" not in url:
                return
            if not any(p in url for p in FOLLOW_PATHS):
                return
            try:
                if resp.status != 200:
                    return
            except Exception:
                return
            data = _json_of(resp)
            if not data:
                return
            sc = data.get("status_code")
            if sc not in (0, None):
                state["bad"] += 1
                return
            users = _extract_users(data)
            if not users:
                return
            state["pages"] += 1
            hm = data.get("has_more")
            if hm is not None:
                state["has_more"] = int(hm)
            for u in users:
                a = parse_author(u, source="following")
                if not a:
                    continue
                if a.sec_uid in found:
                    continue
                # 接口返回顺序就是关注页顺序（最近关注在前），序号记录下来用于排序
                a.follow_rank = len(found) + 1
                found[a.sec_uid] = a
                if on_item:
                    try:
                        on_item(a)
                    except Exception:
                        pass

        page.on("response", on_resp)
        try:
            # 依次尝试关注列表页入口：/follow 是新版入口，带 from_nav 的写法做兜底
            booted = False
            for url in FOLLOW_URLS:
                if cancel is not None and cancel.is_set():
                    break
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    continue
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass
                # 首屏要等页面自己发出 following/list，这段时间先别滚（滚了会打断加载）
                page.wait_for_timeout(1200)
                t0 = time.time()
                while time.time() - t0 < 15 and state["pages"] == 0:
                    if cancel is not None and cancel.is_set():
                        break
                    page.wait_for_timeout(500)
                if state["pages"] > 0:
                    booted = True
                    break
            if booted:
                log("关注列表已加载，开始滚动抓取…")
            else:
                log("没能触发关注列表接口：确认已登录，且浏览器窗口里能看到「关注」列表")

            idle = 0
            cap = max(600, min(pause, 2600))
            while not (cancel is not None and cancel.is_set()):
                if limit and len(found) >= limit:
                    break
                if state["pages"] > 0 and state["has_more"] == 0:
                    break
                before_n, before_p = len(found), state["pages"]
                # 关注页的滚动容器是内层 div，滚 window 不生效，逐个容器推到底
                try:
                    page.evaluate(_SCROLL_ALL)
                except Exception:
                    pass
                waited = 0
                while waited < cap:
                    page.wait_for_timeout(150)
                    waited += 150
                    if len(found) > before_n or state["pages"] > before_p:
                        break
                if len(found) == before_n and state["pages"] == before_p:
                    idle += 1
                    if idle >= 8:
                        log("连续多轮没有新博主，停止滚动（已获取 %d 个）" % len(found))
                        break
                    # 往回带一点，避免虚拟列表把已渲染项回收后不再触发加载
                    try:
                        page.evaluate("window.scrollBy(0, -600)")
                    except Exception:
                        pass
                else:
                    idle = 0
            if not found:
                log("关注列表为空：请确认已登录，且账号有「关注」的博主")
            elif state["has_more"] != 0:
                log("注意：滚动没能走到列表底部，可能未取全，可再点一次「获取关注列表」")
        finally:
            try:
                page.close()
            except Exception:
                pass
        self._save_state()
        complete = bool(found) and state["has_more"] == 0
        if limit and len(found) >= limit:
            complete = False
        self.following_complete = complete
        if complete:
            log("关注列表已到底，共 %d 个博主" % len(found))
        items = list(found.values())
        if limit:
            items = items[:limit]
        return items

    # ------------------------------------------------------------------ 喜欢 / 收藏
    def _fetch_fav(self, source: str, limit: int = 0, cancel=None,
                   on_item: Callable[..., None] = None,
                   on_log: Callable[[str], None] = None) -> List[Aweme]:
        """抓「我喜欢」或「我的收藏」。

        喜欢列表打开 showTab=like 就会自己发请求；收藏列表必须再点一下「收藏」tab。
        滚动逻辑与关注列表一致（逐个滚动容器推到底 + 连续无新增即停）。
        """
        self.ensure()
        log = on_log or self._log
        label = "喜欢" if source == "liked" else "收藏"
        pause = int(self.cfg.get("scroll_pause_ms") or 1600)
        prefer = str(self.cfg.get("video_quality") or "auto")
        paths = FAV_PATHS if source == "liked" else COLLECT_PATHS
        found: Dict[str, Aweme] = {}
        state = {"pages": 0, "has_more": 1, "bad": 0}
        page = self._context.new_page()

        def on_resp(resp):
            try:
                url = resp.url
            except Exception:
                return
            if not any(p in url for p in paths):
                return
            try:
                if resp.status != 200:
                    return
            except Exception:
                return
            data = _json_of(resp)
            if not data:
                return
            if data.get("status_code") not in (0, None):
                state["bad"] += 1
                return
            lst = data.get("aweme_list") or []
            if not lst:
                return
            state["pages"] += 1
            hm = data.get("has_more")
            if hm is not None:
                try:
                    state["has_more"] = int(hm)
                except Exception:
                    pass
            for raw in lst:
                if not isinstance(raw, dict):
                    continue
                try:
                    aw = parse_aweme(raw, prefer_quality=prefer)
                except Exception:
                    continue
                if not aw or not aw.aweme_id or aw.aweme_id in found:
                    continue
                found[aw.aweme_id] = aw
                if on_item:
                    try:
                        au = parse_author(raw.get("author") or {}, source="fav")
                    except Exception:
                        au = None
                    try:
                        on_item(aw, au)
                    except TypeError:
                        try:
                            on_item(aw)
                        except Exception:
                            pass
                    except Exception:
                        pass

        page.on("response", on_resp)
        try:
            url = FAV_URL if source == "liked" else COLLECT_URL
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception:
                pass
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            t0 = time.time()
            while time.time() - t0 < 12 and state["pages"] == 0:
                if cancel is not None and cancel.is_set():
                    break
                page.wait_for_timeout(500)
            if source == "collected" and state["pages"] == 0:
                # 收藏列表要点「收藏」这个 tab 才会请求，选择器三层兜底
                for _round in range(2):
                    clicked = False
                    for sel in ('div[role="tab"]:has-text("收藏")', 'text=收藏'):
                        try:
                            page.locator(sel).first.click(timeout=3000)
                            clicked = True
                            break
                        except Exception:
                            continue
                    if not clicked:
                        try:
                            page.get_by_text("收藏", exact=True).first.click(timeout=3000)
                            clicked = True
                        except Exception:
                            pass
                    t1 = time.time()
                    while time.time() - t1 < 8 and state["pages"] == 0:
                        if cancel is not None and cancel.is_set():
                            break
                        page.wait_for_timeout(400)
                    if state["pages"] > 0:
                        break
            if state["pages"] == 0:
                log("%s列表没能加载：确认已登录，且浏览器窗口里能看到「%s」里的作品" % (label, label))
            else:
                log("%s列表已加载 %d 条，开始滚动…" % (label, len(found)))

            idle = 0
            cap = max(600, min(pause, 2600))
            while not (cancel is not None and cancel.is_set()):
                if limit and len(found) >= limit:
                    break
                if state["pages"] > 0 and state["has_more"] == 0:
                    break
                before_n, before_p = len(found), state["pages"]
                try:
                    page.evaluate(_SCROLL_ALL)
                except Exception:
                    pass
                waited = 0
                while waited < cap:
                    page.wait_for_timeout(150)
                    waited += 150
                    if len(found) > before_n or state["pages"] > before_p:
                        break
                if len(found) == before_n and state["pages"] == before_p:
                    idle += 1
                    if idle >= 10:
                        break
                    try:
                        page.evaluate("window.scrollBy(0, -500)")
                    except Exception:
                        pass
                else:
                    idle = 0
        finally:
            try:
                page.close()
            except Exception:
                pass
        self._save_state()
        items = list(found.values())
        if limit:
            items = items[:limit]
        log("%s列表共取到 %d 条" % (label, len(items)))
        return items

    def fetch_liked(self, limit: int = 0, cancel=None,
                    on_item: Callable[..., None] = None,
                    on_log: Callable[[str], None] = None) -> List[Aweme]:
        return self._fetch_fav("liked", limit=limit, cancel=cancel,
                               on_item=on_item, on_log=on_log)

    def fetch_collected(self, limit: int = 0, cancel=None,
                        on_item: Callable[..., None] = None,
                        on_log: Callable[[str], None] = None) -> List[Aweme]:
        return self._fetch_fav("collected", limit=limit, cancel=cancel,
                               on_item=on_item, on_log=on_log)

    # ------------------------------------------------------------------ 博主标识解析
    def resolve_sec_uid(self, ident: str, cancel=None,
                        on_log: Callable[..., None] = None) -> str:
        """把 主页链接 / 分享短链 / sec_uid / 抖音号 统一解析成 sec_uid。

        抖音号（如 12345678）没有官方接口可以直查，走搜索页被动监听接口里的 user_list；
        只有精确命中 unique_id / short_id 或仅一个候选时才采用，避免抓错人。
        """
        log = on_log or self._log
        t = str(ident or "").strip()
        if not t:
            return ""
        m = _USER_RE.search(t) or SEC_UID_QUERY_RE.search(t)
        if m:
            return m.group(1)
        if _SEC_UID_RE.match(t):
            return t
        is_url = t.lower().startswith("http") or "douyin.com" in t.lower()
        if not is_url:
            sec = self.lookup_unique_id(t)
            if sec:
                log("抖音号 %s -> %s" % (t, sec[:16] + "…"))
                return sec
        self.ensure()
        page = self._context.new_page()
        try:
            if is_url:
                log("解析链接：" + t)
                try:
                    page.goto(t, wait_until="domcontentloaded", timeout=45000)
                except Exception:
                    pass
                page.wait_for_timeout(2600)
                try:
                    cur = page.url or ""
                except Exception:
                    cur = ""
                m = _USER_RE.search(cur) or SEC_UID_QUERY_RE.search(cur)
                if m:
                    return m.group(1)
                log("链接里没有找到博主主页：" + (cur or t))
                return ""
            log("按抖音号搜索：" + t)
            box: Dict[str, Any] = {"users": []}

            def on_resp(resp):
                if SEARCH_API not in resp.url:
                    return
                data = _json_of(resp)
                if not isinstance(data, dict):
                    return
                for u in data.get("user_list") or []:
                    if isinstance(u, dict) and u.get("sec_uid"):
                        box["users"].append(u)

            page.on("response", on_resp)
            # 先过一次首页：没有 ttwid / verifyFp 这类风控 cookie 时搜索页不会发请求
            try:
                page.goto(HOME, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(3000)
            except Exception:
                pass
            try:
                page.goto(SEARCH_URL % quote(t, safe=""),
                          wait_until="domcontentloaded", timeout=45000)
            except Exception:
                pass
            t0 = time.time()
            while time.time() - t0 < 25:
                if cancel is not None and cancel.is_set():
                    break
                if box["users"]:
                    break
                # 页面卡片通常比接口先到，轮询到了就直接用，不必等满超时
                try:
                    cards = page.evaluate(_DOM_USERS_JS) or []
                except Exception:
                    cards = []
                if cards and time.time() - t0 > 2.0:
                    box["dom"] = cards
                    break
                page.wait_for_timeout(500)
                if time.time() - t0 > 4:
                    try:
                        page.evaluate("window.scrollBy(0, 800)")
                    except Exception:
                        pass
            users = box["users"]
            low = t.lower()
            for u in users:
                if str(u.get("unique_id") or "").lower() == low:
                    return str(u.get("sec_uid"))
            for u in users:
                if str(u.get("short_id") or "").lower() == low:
                    return str(u.get("sec_uid"))
            # 接口没数据或没有精确命中时，退回解析页面上的用户卡片
            dom = box.get("dom") or []
            if not dom:
                try:
                    dom = page.evaluate(_DOM_USERS_JS) or []
                except Exception:
                    dom = []
            if dom:
                if not users:
                    log("搜索接口没返回数据，按页面卡片取第一个结果")
                return str(dom[0])
            if users:
                return str(users[0].get("sec_uid"))
            log("搜索不到账号 %s：请改用主页链接或 sec_uid" % t)
            return ""
        finally:
            try:
                page.close()
            except Exception:
                pass

    def lookup_unique_id(self, ident: str) -> str:
        """抖音号 -> sec_uid；走 iesdouyin 老接口，免签名、不需要登录。"""
        kw = str(ident or "").strip().lstrip("@")
        if not kw:
            return ""
        url = IES_USER_API % quote(kw, safe="")
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": self._ua,
                "Referer": "https://www.douyin.com/",
            })
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
        except Exception:
            return ""
        if not isinstance(data, dict):
            return ""
        info = data.get("user_info")
        if isinstance(info, dict) and info.get("sec_uid"):
            return str(info["sec_uid"])
        return ""

    def fetch_profile_quick(self, sec_uid: str,
                            on_log: Callable[..., None] = None) -> Optional[Author]:
        """用页面内同源接口快速取博主资料（昵称/头像/粉丝数），失败再回退打开主页。"""
        log = on_log or self._log
        sec_uid = str(sec_uid or "").strip()
        if not sec_uid:
            return None
        self.ensure()
        page = self._context.new_page()
        try:
            try:
                page.goto(HOME, wait_until="domcontentloaded", timeout=45000)
            except Exception:
                pass
            try:
                page.wait_for_timeout(800)
                data = page.evaluate(_PROFILE_JS, sec_uid)
            except Exception:
                data = None
            user = None
            if isinstance(data, dict):
                user = data.get("user") if isinstance(data.get("user"), dict) else None
                if user is None and data.get("sec_uid"):
                    user = data
            if isinstance(user, dict) and user.get("sec_uid"):
                author = parse_author(user, source="manual")
                if author:
                    return author
        finally:
            try:
                page.close()
            except Exception:
                pass
        try:
            author, _items, _meta = self.fetch_user(sec_uid, first_page_only=True)
            return author
        except Exception as exc:  # noqa: BLE001
            log("读取博主资料失败：%s" % type(exc).__name__)
            return None

    # ------------------------------------------------------------------ 链接解析
    def _parse_link(self, raw: str) -> Tuple[str, str]:
        """从分享文案里抠出 (url, aweme_id)。"""
        txt = str(raw or "").strip()
        url = ""
        m = _URL_RE.search(txt)
        if m:
            url = m.group(0).rstrip("，。,.、;；)）]】>\"'`")
        mid = _AWEME_ID_RE.search(url or txt)
        aweme_id = mid.group(1) if mid else ""
        # 允许直接粘贴一串作品 id
        if not aweme_id and not url and txt.isdigit() and len(txt) >= 6:
            aweme_id = txt
        if not url and aweme_id:
            url = "https://www.douyin.com/video/" + aweme_id
        return url, aweme_id

    def _anon_page(self, with_login: bool = False):
        """新建上下文与页面。with_login=False 时用干净的匿名上下文（不读登录态）。"""
        self.ensure()
        if with_login and self._context is not None:
            return None, self._context.new_page()
        ctx = self._browser.new_context(
            user_agent=self._ua,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            viewport={"width": 1440, "height": 900},
            extra_http_headers={"Accept-Language": "zh-CN,zh;q=0.9"},
        )
        ctx.set_default_timeout(30000)
        ctx.set_default_navigation_timeout(60000)
        ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "window.chrome=window.chrome||{runtime:{}};"
        )
        return ctx, ctx.new_page()

    def fetch_aweme_by_url(self, raw: str, prefer: str = "", with_login: bool = False,
                           cancel=None, on_log: Callable[[str], None] = None
                           ) -> Tuple[Optional[Aweme], Optional[Author], str]:
        """解析一条分享链接/文案，返回 (作品, 作者, 错误说明)。默认不依赖登录态。"""
        log = on_log or self._log
        prefer = prefer or self.cfg.get("video_quality") or "auto"
        url, aweme_id = self._parse_link(raw)
        if not url:
            return None, None, "没有识别到抖音链接"
        box: Dict[str, Any] = {"detail": None}

        def on_resp(resp):
            if not any(p in resp.url for p in DETAIL_PATHS):
                return
            try:
                if resp.status != 200:
                    return
            except Exception:
                return
            data = _json_of(resp)
            if not isinstance(data, dict):
                return
            d = data.get("aweme_detail")
            if not isinstance(d, dict) and isinstance(data.get("data"), dict):
                d = data["data"].get("aweme_detail")
            if isinstance(d, dict) and d.get("aweme_id"):
                box["detail"] = d

        ctx = None
        page = None
        try:
            ctx, page = self._anon_page(with_login=with_login)
            page.on("response", on_resp)
            log("打开作品链接：" + url)
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:  # noqa: BLE001
                log("页面打开较慢，继续等待接口数据（%s）" % type(exc).__name__)
            final = ""
            try:
                final = page.url or ""
            except Exception:
                final = ""
            mid = _AWEME_ID_RE.search(final)
            if mid:
                aweme_id = mid.group(1)
            t0 = time.time()
            while time.time() - t0 < 18:
                if cancel is not None and cancel.is_set():
                    return None, None, "已取消"
                if box["detail"]:
                    break
                page.wait_for_timeout(300)
            if not box["detail"] and aweme_id and aweme_id not in (final or ""):
                # 短链跳到了首页之类：直接用作品 id 打开详情页再试一次
                try:
                    page.goto("https://www.douyin.com/video/" + aweme_id,
                              wait_until="domcontentloaded", timeout=45000)
                except Exception:
                    pass
                t1 = time.time()
                while time.time() - t1 < 15:
                    if box["detail"]:
                        break
                    page.wait_for_timeout(300)
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:
                    pass

        detail = box.get("detail")
        if not detail:
            return None, None, "没能解析到作品数据（链接失效、作品已删除，或需要登录才能查看）"
        aw = parse_aweme(detail, prefer)
        if not aw:
            return None, None, "作品数据解析失败"
        au = parse_author(detail.get("author") or {}, source="link")
        if au is None:
            au = Author(sec_uid=aw.sec_uid)
        elif not au.sec_uid:
            au.sec_uid = aw.sec_uid
        return aw, au, ""

