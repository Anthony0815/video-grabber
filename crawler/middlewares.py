"""中间件管线 + 域名节流 + 退避重试 + 站点熔断。

参考 Scrapy 的 DownloaderMiddleware 链：每个中间件实现 process_request(opts, site)
和 process_response(site, ok, elapsed_ms, nbytes)，按顺序执行。
Colly 的 domain limiter 思想用 ThrottleMiddleware 实现（按域名并发上限 + 请求间隔）。
"""

from __future__ import annotations

import random
import re
import threading
import time
from urllib.parse import urlparse

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0")


def classify_site(url: str) -> str:
    """把 URL 归到一个站点桶，用于节流 / 统计 / 熔断。"""
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return "generic"
    if not host:
        return "generic"
    if "bilibili.com" in host or "b23.tv" in host or "bilivideo" in host or "hdslb.com" in host:
        return "bilibili"
    if "douyin.com" in host or "iesdouyin.com" in host or "douyinvod" in host or "douyinpic" in host:
        return "douyin"
    if "youtube.com" in host or "youtu.be" in host or "googlevideo" in host:
        return "youtube"
    if "weibo.com" in host or "weibo.cn" in host:
        return "weibo"
    if "xiaohongshu.com" in host or "xhslink" in host:
        return "xiaohongshu"
    if "kuaishou.com" in host or "gifshow" in host:
        return "kuaishou"
    if "twitter.com" in host or "x.com" in host:
        return "twitter"
    if "tiktok.com" in host:
        return "tiktok"
    return host or "generic"


def normalize_url(url: str) -> str:
    """规范化 URL 作为去重键：去掉跟踪参数、统一 scheme/host 大小写。"""
    url = (url or "").strip()
    if not url:
        return ""
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        scheme = p.scheme.lower() or "https"
        path = p.path or "/"
        # 丢弃常见跟踪参数
        drop = {"spm_id_from", "vd_source", "from_spmid", "share_source", "share_medium",
                "share_plat", "share_session_id", "share_tag", "timestamp", "unique_k",
                "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
                "is_story_h5", "plat_id", "up_id", "mid", "p", "t"}
        keep = []
        if p.query:
            for kv in p.query.split("&"):
                if not kv:
                    continue
                k = kv.split("=", 1)[0]
                if k in drop:
                    continue
                keep.append(kv)
        q = "&".join(sorted(keep))
        out = f"{scheme}://{host}{path}"
        if q:
            out += "?" + q
        return out
    except Exception:
        return url


class MiddlewareChain:
    def __init__(self, middlewares: list):
        self.middlewares = middlewares

    def process_request(self, opts: dict, site: str) -> dict:
        for m in self.middlewares:
            fn = getattr(m, "process_request", None)
            if fn:
                opts = fn(opts, site) or opts
        return opts

    def process_response(self, site: str, ok: bool, elapsed_ms: int, nbytes: int = 0) -> None:
        for m in self.middlewares:
            fn = getattr(m, "process_response", None)
            if fn:
                try:
                    fn(site, ok, elapsed_ms, nbytes)
                except Exception:
                    pass


class UserAgentMiddleware:
    def process_request(self, opts: dict, site: str) -> dict:
        hh = dict(opts.get("http_headers") or {})
        hh.setdefault("User-Agent", UA)
        hh.setdefault("Accept-Language", "zh-CN,zh;q=0.9,en;q=0.8")
        opts["http_headers"] = hh
        return opts


class RefererMiddleware:
    """按站点补 Referer / Origin，绕过部分防盗链。"""
    REF = {
        "bilibili": "https://www.bilibili.com/",
        "douyin": "https://www.douyin.com/",
        "youtube": "https://www.youtube.com/",
        "weibo": "https://weibo.com/",
        "xiaohongshu": "https://www.xiaohongshu.com/",
        "kuaishou": "https://www.kuaishou.com/",
    }

    def process_request(self, opts: dict, site: str) -> dict:
        ref = self.REF.get(site)
        if ref:
            hh = dict(opts.get("http_headers") or {})
            hh.setdefault("Referer", ref)
            hh.setdefault("Origin", ref.rstrip("/"))
            opts["http_headers"] = hh
        return opts


class ProxyMiddleware:
    def __init__(self, proxy: str = ""):
        self.proxy = proxy or ""

    def process_request(self, opts: dict, site: str) -> dict:
        if self.proxy:
            opts["proxy"] = self.proxy
        return opts


class ThrottleMiddleware:
    """Colly 式域名节流：每域名并发上限 + 最小请求间隔（带抖动）。"""

    LIMITS = {"bilibili": 3, "douyin": 2, "youtube": 4, "weibo": 2,
              "xiaohongshu": 2, "kuaishou": 2, "twitter": 2, "tiktok": 2}
    DELAY = {"bilibili": 0.15, "douyin": 0.6, "youtube": 0.1, "weibo": 0.4,
             "xiaohongshu": 0.5, "kuaishou": 0.4, "twitter": 0.4, "tiktok": 0.4}

    def __init__(self):
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._active: dict[str, int] = {}

    def limits(self) -> dict[str, int]:
        return dict(self.LIMITS)

    def acquire(self, site: str, timeout: float = 30.0) -> bool:
        delay = self.DELAY.get(site, 0.2)
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                last = self._last.get(site, 0.0)
                wait = (last + delay) - time.time()
                if wait <= 0:
                    self._last[site] = time.time() + random.uniform(0, delay * 0.4)
                    self._active[site] = self._active.get(site, 0) + 1
                    return True
            time.sleep(min(0.05, max(0.01, wait)))
        return False

    def release(self, site: str) -> None:
        with self._lock:
            self._active[site] = max(0, self._active.get(site, 0) - 1)

    def active(self) -> dict[str, int]:
        with self._lock:
            return dict(self._active)


class RetryMiddleware:
    """指数退避 + 抖动的重试策略。"""

    RETRYABLE = ("timeout", "timed out", "connection", "reset", "temporarily",
                 "502", "503", "504", "429", "eof", "incomplete", "ssl",
                 "network", "unreachable", "refused", "10061", "10060", "10054")
    FATAL = ("404", "403", "401", "private", "deleted", "removed", "login required",
             "members only", "copyright", "geo", "not available", "unsupported url")

    def __init__(self, max_attempts: int = 4, base: float = 1.5):
        self.max_attempts = max_attempts
        self.base = base

    def is_retryable(self, error: str) -> bool:
        e = (error or "").lower()
        if any(k in e for k in self.FATAL):
            return False
        return any(k in e for k in self.RETRYABLE)

    def backoff(self, attempt: int) -> float:
        return min(30.0, self.base * (2 ** max(0, attempt - 1))) * random.uniform(0.8, 1.2)


class CircuitBreaker:
    """站点熔断：连续失败 >=3 次进入冷却，冷却指数增长，成功后复位。"""

    def __init__(self, store):
        self.store = store
        self._lock = threading.Lock()
        self._cool: dict[str, float] = {}

    def refresh(self) -> None:
        with self._lock:
            self._cool = self.store.domain_cooldowns()

    def cooldowns(self) -> dict[str, float]:
        with self._lock:
            return dict(self._cool)

    def record(self, site: str, ok: bool, elapsed_ms: int, nbytes: int = 0) -> None:
        self.store.domain_touch(site, ok, nbytes, elapsed_ms)
        self.refresh()

    def is_open(self, site: str) -> bool:
        with self._lock:
            return self._cool.get(site, 0) > time.time()
