"""统计收集器（Scrapy StatsCollector 思想）。

- 计数器：requests / responses / errors / retries / bytes / cache_hit
- 每站点滚动窗口：最近 N 次请求的耗时与成功率，用于自适应节流与 UI 展示
- 事件日志：保留最近 200 条爬虫事件，供控制台展示
"""

from __future__ import annotations

import collections
import threading
import time
from typing import Any


class StatsCollector:
    def __init__(self, window: int = 60, events: int = 200):
        self._lock = threading.RLock()
        self._counters: collections.Counter = collections.Counter()
        self._window = window
        self._site_latency: dict[str, collections.deque] = {}
        self._site_outcome: dict[str, collections.deque] = {}
        self._events: collections.deque = collections.deque(maxlen=events)
        self._started = time.time()

    # ------------------------------------------------------------------ 计数
    def inc(self, key: str, value: int = 1) -> None:
        with self._lock:
            self._counters[key] += value

    def get(self, key: str) -> int:
        with self._lock:
            return int(self._counters.get(key, 0))

    # ------------------------------------------------------------------ 请求
    def record_request(self, site: str, ok: bool, elapsed_ms: int, nbytes: int = 0) -> None:
        with self._lock:
            self._counters["requests"] += 1
            if ok:
                self._counters["responses_ok"] += 1
            else:
                self._counters["responses_error"] += 1
            self._counters["bytes"] += max(0, int(nbytes or 0))
            lat = self._site_latency.setdefault(site, collections.deque(maxlen=self._window))
            lat.append(max(0, int(elapsed_ms)))
            out = self._site_outcome.setdefault(site, collections.deque(maxlen=self._window))
            out.append(1 if ok else 0)

    def record_retry(self, site: str, attempt: int, reason: str) -> None:
        with self._lock:
            self._counters["retries"] += 1
        self.event("retry", site, f"第 {attempt} 次重试：{reason[:120]}")

    def record_cache_hit(self) -> None:
        with self._lock:
            self._counters["cache_hit"] += 1

    def record_dedup(self) -> None:
        with self._lock:
            self._counters["dedup"] += 1

    # ------------------------------------------------------------------ 事件
    def event(self, kind: str, site: str, message: str) -> None:
        with self._lock:
            self._events.append({"t": round(time.time(), 3), "kind": kind,
                                 "site": site, "message": message})

    def events(self, limit: int = 60) -> list[dict]:
        with self._lock:
            return list(self._events)[-limit:][::-1]

    # ------------------------------------------------------------------ 站点
    def site_summary(self) -> list[dict[str, Any]]:
        with self._lock:
            out = []
            for site, lat in self._site_latency.items():
                outc = self._site_outcome.get(site) or collections.deque()
                n = len(lat)
                avg = sum(lat) / n if n else 0
                p95 = sorted(lat)[int(n * 0.95)] if n else 0
                sr = (sum(outc) / len(outc)) if outc else 1.0
                out.append({"site": site, "samples": n, "avg_ms": round(avg),
                            "p95_ms": p95, "success_rate": round(sr, 3)})
            return sorted(out, key=lambda d: -d["samples"])

    def success_rate(self, site: str) -> float:
        with self._lock:
            outc = self._site_outcome.get(site)
            if not outc:
                return 1.0
            return sum(outc) / len(outc)

    def avg_latency(self, site: str) -> float:
        with self._lock:
            lat = self._site_latency.get(site)
            if not lat:
                return 0.0
            return sum(lat) / len(lat)

    # ------------------------------------------------------------------ 快照
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counters = dict(self._counters)
            uptime = time.time() - self._started
            req = counters.get("requests", 0)
            return {
                "uptime_s": round(uptime, 1),
                "counters": counters,
                "rpm": round(req / (uptime / 60.0), 2) if uptime > 1 else 0.0,
                "sites": self.site_summary(),
                "events": self.events(40),
            }
