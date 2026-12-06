"""持久化任务前沿（frontier / scheduler）。

Crawlee RequestQueue 的思想落到 SQLite：
- 去重：同 norm_url + quality 在排队/运行中只保留一份
- 优先级：priority 倒序、created 正序
- 租约：worker 领取任务后写 heartbeat，崩溃/重启时回收超时租约
- 站点约束：每域名并发上限 + 熔断冷却
"""

from __future__ import annotations

import threading
import time

from .db import Store
from .middlewares import classify_site, normalize_url


class Frontier:
    def __init__(self, store: Store, site_limits: dict[str, int] | None = None):
        self.store = store
        self.site_limits = site_limits or {}
        self._lock = threading.Lock()
        self._busy: dict[str, int] = {}

    # ---------------------------------------------------------------- 入队
    def add(self, url: str, quality: str = "best", *, quality_label: str | None = None,
            title: str | None = None, uploader: str | None = None,
            thumbnail: str | None = None, extractor: str | None = None,
            duration: float = 0, priority: int = 100) -> tuple[dict | None, bool]:
        norm = normalize_url(url)
        site = classify_site(url)
        return self.store.enqueue_task(
            url=url, norm_url=norm, site=site, quality=quality,
            quality_label=quality_label, title=title, uploader=uploader,
            thumbnail=thumbnail, extractor=extractor, duration=duration,
            priority=priority)

    # ---------------------------------------------------------------- 领取
    def claim(self, worker: str, cooldowns: dict[str, float]) -> dict | None:
        with self._lock:
            limits = dict(self.site_limits)
            task = self.store.claim_task(self._busy, limits, cooldowns, worker)
            if task:
                site = task.get("site") or "generic"
                self._busy[site] = self._busy.get(site, 0) + 1
            return task

    def release(self, site: str) -> None:
        with self._lock:
            self._busy[site] = max(0, self._busy.get(site, 0) - 1)

    def busy(self) -> dict[str, int]:
        with self._lock:
            return dict(self._busy)

    # ---------------------------------------------------------------- 状态
    def recover(self, lease: float = 180.0) -> int:
        return self.store.recover_stale(lease)

    def requeue(self, task_id: str) -> bool:
        return self.store.requeue_task(task_id)

    def update(self, task_id: str, **fields) -> None:
        self.store.update_task(task_id, **fields)

    def heartbeat(self, task_id: str) -> None:
        self.store.touch_heartbeat(task_id)

    def flush_progress(self, rows: list[dict]) -> None:
        self.store.bulk_progress(rows)
