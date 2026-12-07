"""SQLite 持久化层。

表结构：
    tasks       下载/解析任务（队列 + 运行态 + 优先级 + 租约）
    history     已完成下载的历史（去重键 = 规范化 URL）
    domain_stat 站点维度的统计（请求数 / 成功 / 失败 / 字节数 / 平均耗时 / 熔断冷却）
    kv          杂项键值（schema 版本、暂停标记等）

所有写入都走单连接 + 写锁，读取走线程局部连接；WAL 模式下读写互不阻塞。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from typing import Any, Iterable

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id          TEXT PRIMARY KEY,
    url         TEXT NOT NULL,
    norm_url    TEXT NOT NULL,
    site        TEXT NOT NULL DEFAULT 'generic',
    quality     TEXT NOT NULL DEFAULT 'best',
    quality_label TEXT,
    title       TEXT,
    uploader    TEXT,
    thumbnail   TEXT,
    extractor   TEXT,
    duration    REAL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'queued',
    progress    REAL DEFAULT 0,
    total       INTEGER DEFAULT 0,
    downloaded  INTEGER DEFAULT 0,
    speed       REAL DEFAULT 0,
    eta         INTEGER DEFAULT 0,
    filesize    INTEGER DEFAULT 0,
    filename    TEXT,
    filepath    TEXT,
    error       TEXT,
    phase       TEXT,
    priority    INTEGER DEFAULT 100,
    attempts    INTEGER DEFAULT 0,
    not_before  REAL DEFAULT 0,
    worker      TEXT,
    created     REAL NOT NULL,
    started     REAL,
    finished    REAL,
    heartbeat   REAL
);
CREATE INDEX IF NOT EXISTS idx_tasks_queue ON tasks(status, priority DESC, created ASC);
CREATE INDEX IF NOT EXISTS idx_tasks_site ON tasks(site, status);
CREATE INDEX IF NOT EXISTS idx_tasks_finished ON tasks(finished DESC);

CREATE TABLE IF NOT EXISTS history (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    url       TEXT NOT NULL,
    norm_url  TEXT NOT NULL,
    site      TEXT,
    title     TEXT,
    filename  TEXT,
    filepath  TEXT,
    filesize  INTEGER DEFAULT 0,
    extractor TEXT,
    quality   TEXT,
    duration  REAL DEFAULT 0,
    finished  REAL NOT NULL,
    task_id   TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_history_norm ON history(norm_url);
CREATE INDEX IF NOT EXISTS idx_history_finished ON history(finished DESC);

CREATE TABLE IF NOT EXISTS domain_stat (
    site           TEXT PRIMARY KEY,
    requests       INTEGER DEFAULT 0,
    ok             INTEGER DEFAULT 0,
    fail           INTEGER DEFAULT 0,
    bytes          INTEGER DEFAULT 0,
    total_ms       INTEGER DEFAULT 0,
    avg_ms         INTEGER DEFAULT 0,
    consecutive_errors INTEGER DEFAULT 0,
    cooldown_until REAL DEFAULT 0,
    meta           TEXT
);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""

TASK_JSON_FIELDS = {
    "id", "url", "norm_url", "site", "quality", "quality_label", "title", "uploader",
    "thumbnail", "extractor", "duration", "status", "progress", "total", "downloaded",
    "speed", "eta", "filesize", "filename", "filepath", "error", "phase", "priority",
    "attempts", "not_before", "worker", "created", "started", "finished", "heartbeat",
}


def new_task_id() -> str:
    return uuid.uuid4().hex[:12]


def now() -> float:
    return time.time()


class Store:
    """线程安全的 SQLite 封装。"""

    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.RLock()
        self._init()

    # ------------------------------------------------------------------ 连接
    @property
    def conn(self) -> sqlite3.Connection:
        c: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA busy_timeout=15000")
            c.execute("PRAGMA foreign_keys=ON")
            self._local.conn = c
        return c

    def close(self) -> None:
        c = getattr(self._local, "conn", None)
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
            self._local.conn = None

    def _init(self) -> None:
        with self._write_lock:
            self.conn.executescript(SCHEMA)
            self.conn.execute(
                "INSERT INTO kv(k, v) VALUES('schema_version', ?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (str(SCHEMA_VERSION),),
            )

    # ------------------------------------------------------------------ 任务
    def enqueue_task(self, *, url: str, norm_url: str, site: str, quality: str,
                     quality_label: str | None = None, title: str | None = None,
                     uploader: str | None = None, thumbnail: str | None = None,
                     extractor: str | None = None, duration: float = 0,
                     priority: int = 100) -> tuple[dict | None, bool]:
        """入队并去重。返回 (任务, 是否新建)；同一 norm_url+quality 仍在排队/运行中则返回已有任务。"""
        ts = now()
        tid = new_task_id()
        with self._write_lock:
            row = self.conn.execute(
                "SELECT * FROM tasks WHERE norm_url=? AND quality=? AND status IN "
                "('queued','downloading','processing','canceling') ORDER BY created DESC LIMIT 1",
                (norm_url, quality),
            ).fetchone()
            if row:
                return dict(row), False
            self.conn.execute(
                "INSERT INTO tasks(id, url, norm_url, site, quality, quality_label, title, uploader,"
                " thumbnail, extractor, duration, status, priority, created) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,'queued',?,?)",
                (tid, url, norm_url, site, quality, quality_label, title, uploader,
                 thumbnail, extractor, duration, priority, ts),
            )
            row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        return (dict(row) if row else None), True

    def get_task(self, task_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return dict(row) if row else None

    def claim_task(self, site_busy: dict[str, int], site_limits: dict[str, int],
                   cooldowns: dict[str, float], worker: str) -> dict | None:
        """原子领取一个可运行任务（按优先级倒序、创建时间正序）。"""
        ts = now()
        with self._write_lock:
            conn = self.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    "SELECT id, site FROM tasks WHERE status='queued' AND (not_before IS NULL OR not_before<=?) "
                    "ORDER BY priority DESC, created ASC LIMIT 80", (ts,)
                ).fetchall()
                for row in rows:
                    site = row["site"] or "generic"
                    limit = int(site_limits.get(site, 2) or 2)
                    if site_busy.get(site, 0) >= max(1, limit):
                        continue
                    if cooldowns.get(site, 0) > ts:
                        continue
                    cur = conn.execute(
                        "UPDATE tasks SET status='downloading', started=?, heartbeat=?, worker=?,"
                        " attempts=attempts+1 WHERE id=? AND status='queued'",
                        (ts, ts, worker, row["id"]),
                    )
                    if cur.rowcount == 1:
                        task = conn.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
                        conn.execute("COMMIT")
                        return dict(task) if task else None
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return None

    def update_task(self, task_id: str, **fields: Any) -> None:
        cols = [k for k in fields if k in TASK_JSON_FIELDS]
        if not cols:
            return
        sets = ", ".join(f"{k}=?" for k in cols)
        vals = [fields[k] for k in cols]
        vals.append(task_id)
        with self._write_lock:
            self.conn.execute(f"UPDATE tasks SET {sets} WHERE id=?", vals)

    def touch_heartbeat(self, task_id: str) -> None:
        with self._write_lock:
            self.conn.execute("UPDATE tasks SET heartbeat=? WHERE id=?", (now(), task_id))

    def bulk_progress(self, rows: Iterable[dict]) -> None:
        """批量写进度，减少 SQLite 写放大。"""
        payload = []
        ts = now()
        for r in rows:
            payload.append((r.get("progress", 0), r.get("total", 0), r.get("downloaded", 0),
                            r.get("speed", 0), r.get("eta", 0), r.get("filesize", 0), ts,
                            r.get("id")))
        if not payload:
            return
        with self._write_lock:
            self.conn.executemany(
                "UPDATE tasks SET progress=?, total=?, downloaded=?, speed=?, eta=?, filesize=?,"
                " heartbeat=? WHERE id=? AND status IN ('downloading','processing')",
                payload,
            )

    def list_tasks(self, limit: int = 200) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM tasks ORDER BY CASE status WHEN 'downloading' THEN 0 WHEN 'processing' THEN 1"
            " WHEN 'canceling' THEN 2 WHEN 'queued' THEN 3 ELSE 4 END,"
            " CASE WHEN status IN ('downloading','processing','canceling','queued') THEN created ELSE -finished END DESC"
            " LIMIT ?", (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_task(self, task_id: str) -> bool:
        with self._write_lock:
            cur = self.conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        return cur.rowcount > 0

    def clear_finished(self) -> int:
        with self._write_lock:
            cur = self.conn.execute(
                "DELETE FROM tasks WHERE status IN ('completed','error','canceled')")
        return cur.rowcount or 0

    def retry_failed(self) -> int:
        with self._write_lock:
            cur = self.conn.execute(
                "UPDATE tasks SET status='queued', error=NULL, phase=NULL, progress=0,"
                " downloaded=0, speed=0, eta=0, worker=NULL, heartbeat=NULL, not_before=0"
                " WHERE status IN ('error','canceled')")
        return cur.rowcount or 0

    def defer_task(self, task_id: str, not_before: float, error: str | None = None) -> None:
        """退避重试：放回队列并设置最早可领取时间。"""
        with self._write_lock:
            self.conn.execute(
                "UPDATE tasks SET status='queued', not_before=?, error=?, phase=NULL, speed=0, eta=0,"
                " worker=NULL, heartbeat=NULL WHERE id=?", (not_before, error, task_id))

    def set_priority(self, task_id: str, priority: int) -> bool:
        with self._write_lock:
            cur = self.conn.execute("UPDATE tasks SET priority=? WHERE id=?", (int(priority), task_id))
        return cur.rowcount > 0

    def bump_priority(self, task_id: str, delta: int = 50) -> bool:
        with self._write_lock:
            cur = self.conn.execute("UPDATE tasks SET priority=priority+? WHERE id=?", (int(delta), task_id))
        return cur.rowcount > 0

    def requeue_task(self, task_id: str) -> bool:
        with self._write_lock:
            cur = self.conn.execute(
                "UPDATE tasks SET status='queued', error=NULL, phase=NULL, progress=0, downloaded=0,"
                " speed=0, eta=0, worker=NULL, heartbeat=NULL, not_before=0 WHERE id=? AND status IN"
                " ('error','canceled','completed')", (task_id,))
        return cur.rowcount > 0

    def recover_stale(self, lease: float = 180.0) -> int:
        """启动时回收崩溃遗留的租约。"""
        cutoff = now() - lease
        with self._write_lock:
            cur = self.conn.execute(
                "UPDATE tasks SET status='queued', worker=NULL, heartbeat=NULL, speed=0, eta=0,"
                " progress=0, downloaded=0 WHERE status IN ('downloading','processing','canceling')"
                " AND (heartbeat IS NULL OR heartbeat < ?)", (cutoff,))
        return cur.rowcount or 0

    def requeue_running(self) -> int:
        """启动时把所有「下载中/处理中」的行重置为排队（单实例场景下必为残留）。"""
        with self._write_lock:
            cur = self.conn.execute(
                "UPDATE tasks SET status='queued', worker=NULL, heartbeat=NULL, speed=0, eta=0,"
                " progress=0, downloaded=0, phase=NULL WHERE status IN"
                " ('downloading','processing','canceling')")
        return cur.rowcount or 0
    def task_counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for row in self.conn.execute("SELECT status, COUNT(*) n FROM tasks GROUP BY status"):
            out[row["status"]] = row["n"]
        return out

    # ------------------------------------------------------------------ 历史
    def add_history(self, *, url: str, norm_url: str, site: str, title: str, filename: str,
                    filepath: str, filesize: int, extractor: str, quality: str,
                    duration: float, task_id: str) -> None:
        with self._write_lock:
            self.conn.execute(
                "INSERT INTO history(url, norm_url, site, title, filename, filepath, filesize,"
                " extractor, quality, duration, finished, task_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(norm_url) DO UPDATE SET title=excluded.title, filename=excluded.filename,"
                " filepath=excluded.filepath, filesize=excluded.filesize, quality=excluded.quality,"
                " finished=excluded.finished, task_id=excluded.task_id, extractor=excluded.extractor",
                (url, norm_url, site, title, filename, filepath, filesize, extractor,
                 quality, duration, now(), task_id),
            )

    def list_history(self, limit: int = 300) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM history ORDER BY finished DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def clear_history(self) -> int:
        with self._write_lock:
            cur = self.conn.execute("DELETE FROM history")
        return cur.rowcount or 0

    def history_stats(self) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT COUNT(*) total, COALESCE(SUM(filesize),0) total_bytes,"
            " COALESCE(SUM(CASE WHEN finished>=? THEN 1 ELSE 0 END),0) today,"
            " COALESCE(SUM(CASE WHEN finished>=? THEN filesize ELSE 0 END),0) today_bytes"
            " FROM history", (time.time() - 86400, time.time() - 86400)).fetchone()
        sites = [dict(r) for r in self.conn.execute(
            "SELECT site, COUNT(*) n, SUM(filesize) bytes FROM history GROUP BY site"
            " ORDER BY n DESC LIMIT 12")]
        return {"total": row["total"], "total_bytes": row["total_bytes"],
                "today": row["today"], "today_bytes": row["today_bytes"], "sites": sites}

    def downloaded_norms(self) -> set[str]:
        return {r["norm_url"] for r in self.conn.execute("SELECT norm_url FROM history")}

    # ------------------------------------------------------------------ 站点统计
    def domain_touch(self, site: str, ok: bool, nbytes: int = 0, elapsed_ms: int = 0) -> None:
        ts = now()
        with self._write_lock:
            row = self.conn.execute("SELECT * FROM domain_stat WHERE site=?", (site,)).fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO domain_stat(site, requests, ok, fail, bytes, total_ms, avg_ms,"
                    " consecutive_errors, cooldown_until) VALUES(?,?,?,?,?,?,?,?,?)",
                    (site, 1, 1 if ok else 0, 0 if ok else 1, nbytes, elapsed_ms,
                     elapsed_ms if ok else 0, 0 if ok else 1, 0))
                return
            req = row["requests"] + 1
            oks = row["ok"] + (1 if ok else 0)
            fails = row["fail"] + (0 if ok else 1)
            total_ms = row["total_ms"] + elapsed_ms
            consec = 0 if ok else row["consecutive_errors"] + 1
            cooldown = 0.0
            if consec >= 3:
                cooldown = ts + min(300.0, 30.0 * (2 ** (consec - 3)))
            self.conn.execute(
                "UPDATE domain_stat SET requests=?, ok=?, fail=?, bytes=bytes+?, total_ms=?,"
                " avg_ms=?, consecutive_errors=?, cooldown_until=? WHERE site=?",
                (req, oks, fails, nbytes, total_ms, int(total_ms / max(1, oks)),
                 consec, cooldown, site))

    def domain_stats(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM domain_stat ORDER BY requests DESC").fetchall()
        return [dict(r) for r in rows]

    def domain_cooldowns(self) -> dict[str, float]:
        ts = now()
        return {r["site"]: r["cooldown_until"] for r in self.conn.execute(
            "SELECT site, cooldown_until FROM domain_stat WHERE cooldown_until > ?", (ts,))}

    # ------------------------------------------------------------------ KV
    def kv_get(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row["v"] if row else default

    def kv_set(self, key: str, value: str) -> None:
        with self._write_lock:
            self.conn.execute(
                "INSERT INTO kv(k, v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, value))

    def kv_json(self, key: str, default: Any = None) -> Any:
        raw = self.kv_get(key)
        if not raw:
            return default
        try:
            return json.loads(raw)
        except Exception:
            return default

    def vacuum(self) -> None:
        with self._write_lock:
            self.conn.execute("VACUUM")
