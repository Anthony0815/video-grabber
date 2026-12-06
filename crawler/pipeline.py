"""下载后处理管线（Scrapy item pipeline 思想）。

每个 step 实现 process(task: dict, ctx: dict) -> dict，按顺序执行；
ctx 携带 store / ffmpeg 路径 / 配置等共享资源。
步骤：校验文件 -> 探测媒体信息 -> 写历史(去重) -> 站点统计。
"""

from __future__ import annotations

import os
import subprocess
import time
from typing import Callable

from .db import Store
from .middlewares import classify_site, normalize_url


def probe_media(ffmpeg: str, path: str) -> dict:
    """用 ffmpeg -i 读取容器/编码/时长/码率（不依赖 ffprobe 二进制）。"""
    info = {"ok": False, "duration": 0.0, "vcodec": "", "acodec": "",
            "width": 0, "height": 0, "bitrate": 0, "size": 0}
    try:
        info["size"] = os.path.getsize(path)
    except OSError:
        return info
    if not ffmpeg or not os.path.exists(ffmpeg):
        info["ok"] = info["size"] > 0
        return info
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", path],
            capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        err = proc.stderr or ""
        info["ok"] = info["size"] > 0
        import re
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
        if m:
            info["duration"] = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
        m = re.search(r"Video:\s*([a-zA-Z0-9_]+)", err)
        if m:
            info["vcodec"] = m[1]
        m = re.search(r"Audio:\s*([a-zA-Z0-9_]+)", err)
        if m:
            info["acodec"] = m[1]
        m = re.search(r"(\d{2,5})x(\d{2,5})", err)
        if m:
            info["width"], info["height"] = int(m[1]), int(m[2])
        m = re.search(r"bitrate:\s*(\d+)\s*kb/s", err)
        if m:
            info["bitrate"] = int(m[1])
    except Exception:
        info["ok"] = info["size"] > 0
    return info


class VerifyStep:
    name = "verify"

    def process(self, task: dict, ctx: dict) -> dict:
        path = task.get("filepath") or ""
        if not path or not os.path.exists(path):
            task["error"] = "下载完成但找不到文件"
            task["status"] = "error"
            return task
        media = probe_media(ctx.get("ffmpeg", ""), path)
        task["media"] = media
        task["filesize"] = media["size"] or task.get("filesize", 0)
        if not media["ok"]:
            task["error"] = "文件校验失败（0 字节或损坏）"
            task["status"] = "error"
        return task


class HistoryStep:
    name = "history"

    def process(self, task: dict, ctx: dict) -> dict:
        if task.get("status") != "completed":
            return task
        store: Store = ctx["store"]
        url = task.get("url", "")
        store.add_history(
            url=url, norm_url=normalize_url(url), site=classify_site(url),
            title=task.get("title") or "", filename=task.get("filename") or "",
            filepath=task.get("filepath") or "", filesize=task.get("filesize", 0),
            extractor=task.get("extractor") or "", quality=task.get("quality") or "",
            duration=task.get("duration", 0), task_id=task.get("id", ""))
        return task


class StatsStep:
    name = "stats"

    def process(self, task: dict, ctx: dict) -> dict:
        store: Store = ctx["store"]
        site = task.get("site") or classify_site(task.get("url", ""))
        ok = task.get("status") == "completed"
        started = task.get("started") or time.time()
        elapsed_ms = int((time.time() - started) * 1000)
        store.domain_touch(site, ok, task.get("filesize", 0) if ok else 0, elapsed_ms)
        return task


class DownloadPipeline:
    def __init__(self, steps: list | None = None):
        self.steps = steps or [VerifyStep(), HistoryStep(), StatsStep()]

    def run(self, task: dict, ctx: dict) -> dict:
        for step in self.steps:
            try:
                task = step.process(task, ctx) or task
            except Exception as e:  # 管线单步失败不阻断整体
                task.setdefault("pipeline_errors", []).append(f"{step.name}: {e}")
        return task
