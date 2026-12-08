"""下载引擎：frontier 领任务 → 中间件整形 → yt-dlp 下载 → 后处理管线 → 统计。

线程模型：
- N 个 worker 线程（N = 配置里的 concurrent），各自从 SQLite frontier 原子领取任务
- 1 个 flusher 线程，把内存里的实时进度批量刷进 SQLite（避免写放大）
- 1 个 watchdog，回收超时租约（进程崩溃/重启后的任务）
"""

from __future__ import annotations

import os
import re
import threading
import time
import traceback
from typing import Any

import core
from crawler.db import Store
from crawler.frontier import Frontier
from crawler.middlewares import (CircuitBreaker, MiddlewareChain, ProxyMiddleware,
                                 RefererMiddleware, RetryMiddleware, ThrottleMiddleware,
                                 UserAgentMiddleware, classify_site, normalize_url)
from crawler.pipeline import DownloadPipeline
from crawler.stats import StatsCollector


class Cancelled(Exception):
    pass


class Engine:
    def __init__(self):
        self.cfg = core.load_config()
        self.store = Store(str(core.DB_PATH))
        self.stats = StatsCollector()
        self.throttle = ThrottleMiddleware()
        self.retry = RetryMiddleware(max_attempts=int(self.cfg.get("max_retries") or 4))
        self.breaker = CircuitBreaker(self.store)
        self.frontier = Frontier(self.store, dict(self.cfg.get("domain_limits") or {}))
        self.pipeline = DownloadPipeline()
        self.mw = MiddlewareChain([
            UserAgentMiddleware(), RefererMiddleware(),
            ProxyMiddleware(self.cfg.get("proxy") or ""),
        ])
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._paused = False
        self._cancel: set[str] = set()
        self._live: dict[str, dict] = {}
        self._workers: list[threading.Thread] = []
        self._flusher: threading.Thread | None = None
        self._watchdog: threading.Thread | None = None
        self._seq = 0
        self._started_at = 0.0

    # ------------------------------------------------------------------ 启动
    def start(self) -> None:
        if self._workers:
            return
        self._started_at = time.time()
        stale = self.store.requeue_running()
        if stale:
            core.log(f"启动重置 {stale} 个中断任务")
        recovered = self.frontier.recover(lease=180.0)
        if recovered:
            core.log(f"回收 {recovered} 个超时任务")
        self._spawn_workers(int(self.cfg.get("concurrent") or 3))
        self._flusher = threading.Thread(target=self._flush_loop, name="vg-flush", daemon=True)
        self._flusher.start()
        self._watchdog = threading.Thread(target=self._watch_loop, name="vg-watch", daemon=True)
        self._watchdog.start()
        self._heartbeat = threading.Thread(target=self._heartbeat_loop, name="vg-beat", daemon=True)
        self._heartbeat.start()
        core.log(f"引擎启动：{len(self._workers)} 个 worker")

    def _spawn_workers(self, n: int) -> None:
        while len(self._workers) < n:
            self._seq += 1
            t = threading.Thread(target=self._worker_loop, name=f"vg-w{self._seq}", daemon=True)
            t.start()
            self._workers.append(t)

    def stop(self) -> None:
        self._stop.set()

    def reload(self) -> dict:
        """配置变更后热更新。"""
        self.cfg = core.load_config()
        self.retry = RetryMiddleware(max_attempts=int(self.cfg.get("max_retries") or 4))
        self.frontier.site_limits = dict(self.cfg.get("domain_limits") or {})
        self.mw = MiddlewareChain([
            UserAgentMiddleware(), RefererMiddleware(),
            ProxyMiddleware(self.cfg.get("proxy") or ""),
        ])
        want = int(self.cfg.get("concurrent") or 3)
        self._spawn_workers(want)
        return self.cfg

    # ------------------------------------------------------------------ 队列
    def add(self, url: str, quality: str = "best", *, quality_label: str = "",
            title: str = "", thumbnail: str = "", extractor: str = "",
            duration: float = 0, priority: int | None = None, expected: int = 0) -> dict:
        task, created = self.frontier.add(
            url, quality, quality_label=quality_label or None, title=title or None,
            thumbnail=thumbnail or None, extractor=extractor or None,
            duration=duration or 0, priority=int(priority or 100))
        if created:
            self.stats.inc("tasks_enqueued")
            site = classify_site(url)
            self.stats.event("enqueue", site, f"{quality} · {(title or url)[:80]}")
            if expected > 0 and task:
                # 预填大小：aria2 外部下载不会回传 total，用它算进度
                try:
                    self.store.update_task(task["id"], filesize=int(expected), total=int(expected))
                    task["filesize"] = int(expected)
                    task["total"] = int(expected)
                except Exception:
                    pass
        else:
            self.stats.record_dedup()
            self.stats.event("dedupe", classify_site(url), f"已在队列中：{(title or url)[:80]}")
        return task or {}

    def add_many(self, urls: list[str], quality: str = "best", priority: int | None = None) -> int:
        n = 0
        for u in urls:
            t, created = self.frontier.add(u, quality, priority=int(priority or 100))
            n += 1 if created else 0
        return n

    def cancel(self, task_id: str) -> bool:
        task = self.store.get_task(task_id)
        if not task:
            return False
        if task["status"] in ("downloading", "processing"):
            with self._lock:
                self._cancel.add(task_id)
            self.store.update_task(task_id, status="canceling")
            return True
        if task["status"] in ("queued",):
            self.store.update_task(task_id, status="canceled")
            return True
        return False

    def retry(self, task_id: str) -> bool:
        ok = self.store.requeue_task(task_id)
        if ok:
            self.stats.inc("tasks_retried")
        return ok

    def retry_all(self) -> int:
        n = self.store.retry_failed()
        if n:
            self.stats.inc("tasks_retried", n)
        return n

    def remove(self, task_id: str) -> bool:
        self.cancel(task_id)
        with self._lock:
            self._cancel.discard(task_id)
            self._live.pop(task_id, None)
        return self.store.delete_task(task_id)

    def clear_finished(self) -> int:
        return self.store.clear_finished()

    def set_priority(self, task_id: str, priority: int) -> bool:
        return self.store.set_priority(task_id, priority)

    def bump(self, task_id: str) -> bool:
        return self.store.bump_priority(task_id, int(self.cfg.get("priority_boost") or 50))

    def pause(self) -> None:
        self._paused = True
        self.store.kv_set("paused", "1")

    def resume(self) -> None:
        self._paused = False
        self.store.kv_set("paused", "0")

    @property
    def paused(self) -> bool:
        return self._paused

    # ------------------------------------------------------------------ 查询
    def tasks(self, limit: int = 200) -> list[dict]:
        rows = self.store.list_tasks(limit)
        with self._lock:
            live = {k: dict(v) for k, v in self._live.items()}
        for r in rows:
            lv = live.get(r["id"])
            if lv and r["status"] in ("downloading", "processing", "canceling"):
                for k, v in lv.items():
                    if v is not None and k != "t0":
                        r[k] = v
            if r["status"] == "downloading" and not r.get("progress") and not r.get("phase"):
                r["phase"] = "解析中"
        return rows

    def counts(self) -> dict[str, int]:
        return self.store.task_counts()

    def queue_stats(self) -> dict:
        c = self.counts()
        return {"paused": self._paused, "active": c.get("downloading", 0) + c.get("processing", 0),
                "completed": c.get("completed", 0), "queued": c.get("queued", 0),
                "error": c.get("error", 0), "canceled": c.get("canceled", 0),
                "counts": c, "busy": self.frontier.busy(),
                "throttle_active": self.throttle.active()}

    def history(self, limit: int = 300) -> list[dict]:
        return self.store.list_history(limit)

    def history_stats(self) -> dict:
        return self.store.history_stats()

    def overview(self) -> dict:
        """爬虫控制台数据。"""
        sites = {s["site"]: s for s in self.store.domain_stats()}
        for s in self.stats.site_summary():
            slot = sites.setdefault(s["site"], {"site": s["site"], "requests": 0, "ok": 0,
                                                "fail": 0, "bytes": 0, "avg_ms": 0,
                                                "cooldown_until": 0})
            slot.update({"avg_ms": s["avg_ms"], "success_rate": s["success_rate"],
                         "windows": s["samples"]})
        rows = sorted(sites.values(), key=lambda d: -(d.get("requests") or 0))
        now = time.time()
        for r in rows:
            r["cooldown_s"] = max(0, round((r.get("cooldown_until") or 0) - now, 1))
            r["limit"] = int((self.cfg.get("domain_limits") or {}).get(r["site"], 2))
            r["delay"] = float((self.cfg.get("domain_delay") or {}).get(r["site"], 0.2))
            r["busy"] = self.frontier.busy().get(r["site"], 0)
        snap = self.stats.snapshot()
        return {
            "version": core.VERSION,
            "uptime_s": snap["uptime_s"],
            "counters": snap["counters"],
            "rpm": snap["rpm"],
            "sites": rows,
            "events": snap["events"],
            "queue": self.queue_stats(),
            "middlewares": [m.__class__.__name__ for m in self.mw.middlewares],
            "pipeline": [getattr(s, "name", s.__class__.__name__) for s in self.pipeline.steps],
            "throttle": {"active": self.throttle.active(), "limits": self.throttle.limits()},
            "breaker": {"cooldowns": self.breaker.cooldowns()},
            "db": {"path": str(core.DB_PATH),
                   "tasks": self.store.task_counts(),
                   "history": len(self.store.list_history(1000))},
        }

    # ------------------------------------------------------------------ 循环
    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            if self._paused:
                time.sleep(0.4)
                continue
            task = self.frontier.claim(threading.current_thread().name, self.breaker.cooldowns())
            if not task:
                time.sleep(0.35)
                continue
            site = task.get("site") or "generic"
            try:
                self._run_task(task)
            except Exception:
                core.log("worker 异常：" + traceback.format_exc()[:2000])
            finally:
                self.frontier.release(site)

    def _flush_loop(self) -> None:
        while not self._stop.is_set():
            time.sleep(0.4)
            try:
                with self._lock:
                    rows = [dict(v, id=k) for k, v in self._live.items()]
                if rows:
                    self.store.bulk_progress(rows)
            except Exception:
                pass

    def _watch_loop(self) -> None:
        while not self._stop.is_set():
            time.sleep(20.0)
            try:
                n = self.frontier.recover(lease=180.0)
                if n:
                    core.log(f"watchdog 回收 {n} 个超时任务")
                self.breaker.refresh()
            except Exception:
                pass

    def _heartbeat_loop(self) -> None:
        """解析阶段拿不到进度回调，用「已用秒数」证明任务还活着，别像卡死。"""
        while not self._stop.is_set():
            time.sleep(1.5)
            now = time.time()
            try:
                with self._lock:
                    for lv in self._live.values():
                        base = (lv.get("phase") or "").split(" ")[0]
                        if not base or (lv.get("progress") or 0) > 0:
                            continue
                        el = int(now - (lv.get("t0") or now))
                        if el < 3:
                            continue
                        slow = el >= 20 and base in ("解析中", "抓取中")
                        lv["phase"] = f"{base} {el}s（较慢）" if slow else f"{base} {el}s"
            except Exception:
                pass

    # ------------------------------------------------------------------ 下载
    def _run_task(self, task: dict) -> None:
        tid = task["id"]
        site = task.get("site") or classify_site(task.get("url") or "")
        url = task["url"]
        quality = task.get("quality") or "best"
        self.store.update_task(tid, status="downloading", phase="解析中", error=None, speed=0, eta=0)
        with self._lock:
            self._live[tid] = {"progress": 0, "total": 0, "downloaded": 0, "speed": 0,
                               "eta": 0, "filesize": 0, "phase": "解析中",
                               "t0": time.time()}
        self.throttle.acquire(site)
        started = time.time()
        ok = False
        try:
            path, info = self._download(task, quality)
            ok = True
            self.store.update_task(tid, status="processing", phase="校验中", progress=100,
                                   speed=0, eta=0)
            with self._lock:
                self._live[tid] = {"progress": 100, "speed": 0, "eta": 0, "phase": "校验中"}
            merged = dict(task)
            merged.update({
                "id": tid, "url": url, "site": site, "status": "completed",
                "filepath": path, "filename": os.path.basename(path),
                "filesize": os.path.getsize(path) if os.path.exists(path) else int(info.get("filesize") or 0),
                "title": task.get("title") or info.get("title") or "",
                "extractor": task.get("extractor") or site,
                "quality": quality,
                "duration": info.get("duration") or task.get("duration") or 0,
                "started": task.get("started") or started,
            })
            ctx = {"store": self.store, "ffmpeg": core.ffmpeg_path()}
            merged = self.pipeline.run(merged, ctx)
            with self._lock:
                self._live.pop(tid, None)
            if merged.get("status") == "error":
                self.store.update_task(tid, status="error", error=merged.get("error") or "校验失败",
                                       phase=None, filepath=merged.get("filepath"),
                                       filename=merged.get("filename"))
                self.stats.inc("tasks_failed")
                self.stats.event("error", site, merged.get("error") or "")
                self.breaker.record(site, False, int((time.time() - started) * 1000))
            else:
                self.store.update_task(tid, status="completed", phase=None, progress=100,
                                       speed=0, eta=0, filepath=merged.get("filepath"),
                                       filename=merged.get("filename"),
                                       filesize=merged.get("filesize") or 0,
                                       title=merged.get("title") or None,
                                       duration=merged.get("duration") or 0,
                                       finished=time.time())
                self.stats.inc("tasks_completed")
                self.stats.event("completed", site, (merged.get("title") or url)[:90])
                self.breaker.record(site, True, int((time.time() - started) * 1000),
                                    merged.get("filesize") or 0)
                self.stats.record_request(site, True, int((time.time() - started) * 1000),
                                          merged.get("filesize") or 0)
                if self.cfg.get("auto_open"):
                    try:
                        core.open_path(merged.get("filepath") or "")
                    except Exception:
                        pass
        except Cancelled:
            with self._lock:
                self._live.pop(tid, None)
                self._cancel.discard(tid)
            self.store.update_task(tid, status="canceled", phase=None, speed=0, eta=0, progress=0,
                                   downloaded=0)
            self.stats.inc("tasks_canceled")
        except Exception as e:
            with self._lock:
                self._live.pop(tid, None)
            msg = _clean_error(e)
            attempt = int(task.get("attempts") or 1)
            core.log(f"任务失败 {tid}（第 {attempt} 次）：{msg[:300]}")
            self.breaker.record(site, False, int((time.time() - started) * 1000))
            self.stats.record_request(site, False, int((time.time() - started) * 1000))
            if self.retry.is_retryable(msg) and attempt < self.retry.max_attempts:
                delay = self.retry.backoff(attempt)
                self.store.defer_task(tid, time.time() + delay, error=msg[:500])
                self.store.update_task(tid, phase=f"重试 {attempt + 1}/{self.retry.max_attempts}")
                self.stats.record_retry(site, attempt, msg)
            else:
                self.store.update_task(tid, status="error", error=msg[:800], phase=None,
                                       speed=0, eta=0, finished=time.time())
                self.stats.inc("tasks_failed")
                self.stats.event("error", site, msg[:120])
        finally:
            self.throttle.release(site)
            try:
                self._cleanup_leftovers(quality)
            except Exception:
                pass

    # ------------------------------------------------------------------ 单任务
    def _download(self, task: dict, quality: str) -> tuple[str, dict]:
        import yt_dlp

        cfg = self.cfg
        url = task["url"]
        site = task.get("site") or classify_site(url)
        opts = dict(core.base_opts(cfg, task.get("url") or ""))
        opts = self.mw.process_request(opts, site)
        opts["format"] = core.format_selector(quality, bool(cfg.get("prefer_h264", True)))
        # 文件名带清晰度标记：同一条视频的不同档位不会互相覆盖
        qtag = str(quality or "best").replace("/", "_")
        opts["outtmpl"] = {
            "default": os.path.join(
                cfg["download_dir"], "%%(title).170B [%%(id)s][%s].%%(ext)s" % qtag
            )
        }
        opts["noplaylist"] = True
        opts["progress_hooks"] = [self._hook(task["id"], site)]
        opts["postprocessor_hooks"] = [self._pp_hook(task["id"])]
        music = str(quality or "").lower() in core.MUSIC_FORMATS
        if music:
            # 音频：只取音轨 → 转码 mp3/m4a（或原始）→ 写标签 + 嵌封面
            opts.update(core.music_opts(cfg, quality))
            # 音频体积小，交给 yt-dlp 自己报进度，不走 aria2（外部下载器没有进度回调）
            opts.pop("external_downloader", None)
            opts.pop("external_downloader_args", None)
            opts["progress_hooks"] = [self._hook(task["id"], site)]
            opts["postprocessor_hooks"] = [self._pp_hook(task["id"])]
            opts["noplaylist"] = True
        if site == "bilibili":
            core.ensure_bilibili_patch()


        # aria2 外部下载器不回传进度，自己盯着 .part 文件算
        stop_evt = None
        watcher = None
        if opts.get("external_downloader"):
            stop_evt = threading.Event()
            watcher = threading.Thread(
                target=self._watch_parts,
                args=(task["id"], cfg["download_dir"], qtag, stop_evt, int(task.get("filesize") or 0)),
                daemon=True)
            watcher.start()

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                if site == "douyin":
                    import douyin
                    self.store.update_task(task["id"], phase="抓取中")
                    with self._lock:
                        lv = self._live.get(task["id"])
                        if lv is not None:
                            lv["phase"] = "抓取中"
                    info = douyin.resolve(url, cfg)
                    self.store.update_task(task["id"], phase="抓取中",
                                           thumbnail=task.get("thumbnail") or info.get("thumbnail"),
                                           title=task.get("title") or info.get("title"))
                    result = ydl.process_ie_result(info, download=True)
                else:
                    result = ydl.extract_info(url, download=True)
                if not result:
                    raise ValueError("没有拿到视频信息")
                if result.get("_type") == "playlist":
                    entries = [e for e in (result.get("entries") or []) if e]
                    if not entries:
                        raise ValueError("合集里没有可下载的条目")
                    result = entries[0] if len(entries) == 1 else result
                path = _final_path(ydl, result, cfg["download_dir"])
        finally:
            if stop_evt is not None:
                stop_evt.set()
            if watcher is not None:
                watcher.join(timeout=1.5)
        if not path or not os.path.exists(path):
            raise FileNotFoundError("下载完成但未找到输出文件")
        if music:
            # 没有 ffprobe 时 yt-dlp 嵌不了封面，自己用 ffmpeg 补一张
            try:
                if not core.ffprobe_path():
                    thumb = task.get("thumbnail") or result.get("thumbnail") or ""
                    if thumb:
                        core.embed_cover(path, thumb)
            except Exception as e:
                core.log(f"封面嵌入失败（忽略）：{e}")
        return path, result

    def _watch_parts(self, task_id: str, download_dir: str, qtag: str,
                     stop: threading.Event, expected: int = 0) -> None:
        """aria2 不回传进度：盯着本任务的 .part 文件，自己算已下载/速度/剩余。"""
        tag = f"[{qtag}]"
        sizes: dict[str, int] = {}
        last_total = 0
        last_t = time.time()
        speed = 0.0
        idle = 0.0
        try:
            self.store.update_task(task_id, phase=None)   # 外部下载器阶段不报 yt-dlp 进度，清掉「准备中」
        except Exception:
            pass
        while not stop.wait(0.7):
            try:
                for name in os.listdir(download_dir):
                    if tag not in name or not name.endswith(".part"):
                        continue
                    p = os.path.join(download_dir, name)
                    try:
                        sz = os.path.getsize(p)
                    except OSError:
                        continue
                    if sz > sizes.get(name, 0):
                        sizes[name] = sz
                got = sum(sizes.values())
                if got < last_total:
                    # 分片下载完成会被改名为正式文件、合并时 .part 消失，进度不回退
                    got = last_total
                now = time.time()
                dt = max(0.2, now - last_t)
                if got > last_total:
                    inst = (got - last_total) / dt
                    speed = inst if speed <= 0 else speed * 0.6 + inst * 0.4
                    idle = 0.0
                else:
                    idle += dt
                    if idle > 4.0:
                        speed = 0.0        # 卡住时别继续显示旧速度
                last_total, last_t = got, now
                if not got:
                    continue
                total = max(int(expected or 0), got)
                with self._lock:
                    live = self._live.setdefault(task_id, {})
                    total = max(total, int(live.get("total") or 0))
                    live.update({
                        "downloaded": int(got),
                        "total": int(total),
                        "speed": round(speed, 1),
                        "progress": round(min(99.0, got * 100.0 / total), 1),
                        "eta": int(max(0, total - got) / speed) if speed > 65536 else 0,
                        "phase": None,
                    })
            except Exception:
                continue
    def _cleanup_leftovers(self, quality: str) -> None:
        """任务结束后清掉同档位的 .part / .aria2 残留。"""
        tag = f"[{str(quality or 'best')}]"
        d = self.cfg.get("download_dir") or ""
        try:
            for name in os.listdir(d):
                if tag in name and (name.endswith(".part") or name.endswith(".aria2")):
                    try:
                        os.remove(os.path.join(d, name))
                    except OSError:
                        pass
        except Exception:
            pass

    def _hook(self, task_id: str, site: str):
        def hook(d: dict) -> None:
            if task_id in self._cancel:
                raise Cancelled()
            st = d.get("status")
            with self._lock:
                live = self._live.setdefault(task_id, {})
                if st == "downloading":
                    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    done = d.get("downloaded_bytes") or 0
                    live.update({
                        "total": int(total or 0), "downloaded": int(done or 0),
                        "speed": float(d.get("speed") or 0) if not d.get("speed") is None else 0,
                        "eta": int(d.get("eta") or 0),
                        "filesize": int(total or 0),
                        "progress": round(done * 100.0 / total, 1) if total else live.get("progress", 0),
                        "phase": None,
                    })
                elif st == "finished":
                    live.update({"progress": 100, "speed": 0, "eta": 0,
                                 "total": int(d.get("total_bytes") or live.get("total") or 0)})
        return hook

    def _pp_hook(self, task_id: str):
        def hook(d: dict) -> None:
            if task_id in self._cancel:
                raise Cancelled()
            st = d.get("status")
            with self._lock:
                live = self._live.setdefault(task_id, {})
                if st == "started":
                    live["phase"] = "合并/转码中"
                elif st == "finished":
                    live["phase"] = None
        return hook


def _final_path(ydl, info: dict, download_dir: str) -> str:
    for req in info.get("requested_downloads") or []:
        p = req.get("filepath") or req.get("_filename")
        if p and os.path.exists(p):
            return p
    try:
        p = ydl.prepare_filename(info)
        if os.path.exists(p):
            return p
    except Exception:
        pass
    vid = str(info.get("id") or "")
    if vid:
        try:
            for name in os.listdir(download_dir):
                if vid in name and not name.endswith((".part", ".ytdl", ".temp")):
                    return os.path.join(download_dir, name)
        except Exception:
            pass
    return ""


def _clean_error(e: Exception) -> str:
    msg = str(e) or e.__class__.__name__
    msg = re.sub(r"^ERROR:\s*", "", msg)
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    msg = msg.replace("; please report this issue on", "。")
    low = msg.lower()
    if "10061" in msg or "refused" in low:
        return "连接被拒绝（平台该 CDN 节点不可用，通常是 B站 PCDN 节点）"
    if "timed out" in low or "timeout" in low:
        return "网络超时，已自动重试"
    if "403" in msg or "forbidden" in low:
        return "被平台拒绝（403）：可能需要 Cookie 或登录"
    if "404" in msg:
        return "视频不存在或已删除（404）"
    if "login" in low or "cookie" in low:
        return "需要登录：请在设置里点「登录抖音」或填写 cookies.txt"
    return msg[:600]
