"""Flask 应用：Web UI + REST API + 后台引擎。

路由分组：
  /                 页面
  /api/status|config|parse|download|tasks|queue|history|stats|clipboard|logs|selfcheck
  /api/crawler/*    爬虫控制台（站点、中间件、事件流、队列）
  /api/tools/*      自检工具（aria2 / yt-dlp 更新 / 环境）
  /api/login/douyin 登录
"""

from __future__ import annotations

import io
import json
import os
import shutil
import threading
import time
import traceback
import uuid
from functools import lru_cache

from flask import (Flask, Response, jsonify, render_template, request, send_file,
                   send_from_directory)

import core
import engine as engine_mod

_RES = core.resource_dir()
app = Flask(__name__, static_folder=str(_RES / "static"), template_folder=str(_RES / "templates"))
APP_STARTED_AT = int(time.time())
app.config["JSON_AS_ASCII"] = False
app.json.ensure_ascii = False

ENGINE: engine_mod.Engine | None = None


def get_engine() -> engine_mod.Engine | None:
    global ENGINE
    if ENGINE is None:
        try:
            ENGINE = engine_mod.Engine()
            ENGINE.start()
        except Exception:
            core.log("引擎初始化失败：" + traceback.format_exc()[:2000])
            return None
    return ENGINE


@app.after_request
def _no_cache(resp):
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.errorhandler(Exception)
def _err(e):
    core.log("未捕获异常：" + traceback.format_exc()[:2000])
    return jsonify({"ok": False, "error": str(e)}), 500


# --------------------------------------------------------------------- 页面
@app.get("/")
def index():
    return render_template("index.html", version=core.VERSION)


@app.get("/favicon.ico")
def favicon():
    p = os.path.join(core.BASE_DIR, "static", "favicon.ico")
    if os.path.exists(p):
        return send_from_directory(os.path.dirname(p), os.path.basename(p))
    return ("", 204)


@app.get("/thumb")
@app.get("/api/thumb")
def thumb():
    u = (request.args.get("u") or "").strip()
    if not u:
        return ("", 404)
    data, ctype = core.fetch_thumb(u)
    if not data:
        return ("", 404)
    return Response(data, mimetype=ctype, headers={"Cache-Control": "max-age=86400"})


# --------------------------------------------------------------------- 状态/配置
@app.get("/api/sites")
def api_sites():
    return jsonify(core.sites_payload())


@app.get("/api/status")
def api_status():
    cfg = core.load_config()
    eng = get_engine()
    return jsonify({
        "ok": True, "name": core.APP_NAME, "version": core.VERSION,
        "pid": os.getpid(), "started": APP_STARTED_AT,
        "yt_dlp": core.ytdlp_version(), "ffmpeg": bool(core.ffmpeg_path()),
        "download_dir": cfg["download_dir"], "config": core.public_config(cfg),
        "stats": (eng.queue_stats() if eng else {"active": 0, "queued": 0, "completed": 0, "paused": False}),
        "data_dir": str(core.DATA_DIR),
    })


@app.get("/api/config")
def api_config_get():
    return jsonify({"ok": True, "config": core.public_config(core.load_config())})


@app.post("/api/config")
def api_config_post():
    data = request.get_json(silent=True) or {}
    cfg = core.load_config()
    for k in ("download_dir", "proxy", "cookies_browser", "cookies_file", "theme",
              "aria2_path", "max_retries", "request_timeout", "priority_boost",
              "parse_cache_ttl", "aria2_min_split", "aria2_extra"):
        if k in data and isinstance(data[k], str):
            cfg[k] = data[k].strip()
    for k in ("concurrent", "fragments", "speed_limit", "aria2_conn", "aria2_split",
              "aria2_speed"):
        if k in data:
            try:
                cfg[k] = int(data[k])
            except (TypeError, ValueError):
                pass
    for k in ("prefer_h264", "subtitles", "auto_open", "notify", "turbo", "aria2_enabled",
              "auto_parse", "clipboard_watch", "autothrottle"):
        if k in data:
            cfg[k] = bool(data[k])
    if "auto_quality" in data:
        v = str(data["auto_quality"] or "best")
        cfg["auto_quality"] = v if v in core.AUTO_QUALITY_MODES else "best"
    for k, v in (data.get("domain_limits") or {}).items():
        try:
            cfg["domain_limits"][str(k)] = int(v)
        except (TypeError, ValueError):
            pass
    for k, v in (data.get("domain_delay") or {}).items():
        try:
            cfg["domain_delay"][str(k)] = float(v)
        except (TypeError, ValueError):
            pass
    core.save_config(cfg)
    eng = get_engine()
    if eng:
        eng.reload()
    return jsonify({"ok": True, "config": core.public_config(core.load_config())})


# --------------------------------------------------------------------- 解析/下载
@app.post("/api/parse")
def api_parse():
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"items": [], "errors": [{"url": "", "message": "请输入链接"}]})
    cfg = core.load_config()
    res = core.parse_text(text, cfg)
    items = res.get("items") or []
    errors = res.get("errors") or []
    return jsonify({"items": items, "errors": errors})


@app.post("/api/download")
def api_download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "缺少链接"}), 400
    eng = get_engine()
    if not eng:
        return jsonify({"ok": False, "error": "下载引擎未就绪"}), 503
    task = eng.add(
        url, str(data.get("quality") or "best"),
        quality_label=str(data.get("quality_label") or ""),
        title=str(data.get("title") or ""), thumbnail=str(data.get("thumbnail") or ""),
        extractor=str(data.get("extractor") or ""),
        duration=float(data.get("duration") or 0),
        priority=int(data.get("priority") or 100),
        expected=int(data.get("filesize") or 0))
    return jsonify({"ok": True, "task": task})


@app.post("/api/download/batch")
def api_download_batch():
    data = request.get_json(silent=True) or {}
    urls = [u for u in (data.get("urls") or []) if isinstance(u, str) and u.strip()]
    eng = get_engine()
    if not eng:
        return jsonify({"ok": False, "error": "下载引擎未就绪"}), 503
    n = eng.add_many(urls, str(data.get("quality") or "best"),
                     priority=int(data.get("priority") or 100))
    return jsonify({"ok": True, "added": n, "total": len(urls)})



# --------------------------------------------------------------------- 任务
@app.get("/api/tasks")
def api_tasks():
    eng = get_engine()
    if not eng:
        return jsonify({"tasks": [], "stats": {"paused": False, "active": 0, "completed": 0, "queued": 0}})
    limit = int(request.args.get("limit") or 200)
    return jsonify({"tasks": eng.tasks(limit), "stats": eng.queue_stats()})


@app.get("/api/tasks/<task_id>")
def api_task(task_id):
    eng = get_engine()
    if not eng:
        return ("", 404)
    for t in eng.tasks(500):
        if t.get("id") == task_id:
            return jsonify({"task": t})
    return jsonify({"error": "任务不存在"}), 404


@app.post("/api/tasks/<task_id>/cancel")
def api_task_cancel(task_id):
    eng = get_engine()
    return jsonify({"ok": bool(eng and eng.cancel(task_id))})


@app.post("/api/tasks/<task_id>/retry")
def api_task_retry(task_id):
    eng = get_engine()
    return jsonify({"ok": bool(eng and eng.retry(task_id))})


@app.post("/api/tasks/<task_id>/priority")
def api_task_priority(task_id):
    data = request.get_json(silent=True) or {}
    eng = get_engine()
    return jsonify({"ok": bool(eng and eng.set_priority(task_id, int(data.get("priority") or 100)))})


@app.post("/api/tasks/<task_id>/bump")
def api_task_bump(task_id):
    eng = get_engine()
    return jsonify({"ok": bool(eng and eng.bump(task_id))})


@app.post("/api/tasks/<task_id>/open")
def api_task_open(task_id):
    eng = get_engine()
    if not eng:
        return jsonify({"ok": False, "error": "引擎未就绪"})
    for t in eng.tasks(500):
        if t.get("id") == task_id:
            p = t.get("filepath") or t.get("filename") or ""
            if p and os.path.exists(p):
                core.open_path(p)
                return jsonify({"ok": True})
            return jsonify({"ok": False, "error": "文件不存在"})
    return jsonify({"ok": False, "error": "任务不存在"})


@app.delete("/api/tasks/<task_id>")
def api_task_delete(task_id):
    eng = get_engine()
    return jsonify({"ok": bool(eng and eng.remove(task_id))})


@app.post("/api/tasks/retry-all")
def api_tasks_retry_all():
    eng = get_engine()
    return jsonify({"count": int(eng.retry_all() if eng else 0)})


@app.post("/api/tasks/clear-finished")
def api_tasks_clear():
    eng = get_engine()
    return jsonify({"count": int(eng.clear_finished() if eng else 0)})


@app.post("/api/queue/pause")
def api_queue_pause():
    eng = get_engine()
    if eng:
        eng.pause()
    return jsonify({"ok": True, "paused": True})


@app.post("/api/queue/resume")
def api_queue_resume():
    eng = get_engine()
    if eng:
        eng.resume()
    return jsonify({"ok": True, "paused": False})


# --------------------------------------------------------------------- 历史/统计
@app.get("/api/history")
def api_history():
    eng = get_engine()
    return jsonify({"history": eng.history(400) if eng else []})


@app.delete("/api/history")
def api_history_clear():
    eng = get_engine()
    if eng:
        eng.store.clear_history()
    return jsonify({"ok": True})


@app.get("/api/history/export")
def api_history_export():
    eng = get_engine()
    rows = eng.history(5000) if eng else []
    fmt = (request.args.get("format") or "csv").lower()
    if fmt == "json":
        buf = io.BytesIO(json.dumps(rows, ensure_ascii=False, indent=2).encode("utf-8"))
        name = f"history-{time.strftime('%Y%m%d-%H%M')}.json"
        return send_file(buf, mimetype="application/json", as_attachment=True, download_name=name)
    cols = ["title", "url", "site", "quality", "filesize", "filename", "finished"]
    lines = [",".join(cols)]
    for r in rows:
        vals = []
        for c in cols:
            v = str(r.get(c) if r.get(c) is not None else "")
            vals.append('"' + v.replace('"', '""') + '"')
        lines.append(",".join(vals))
    buf = io.BytesIO(("\ufeff" + "\n".join(lines)).encode("utf-8"))
    return send_file(buf, mimetype="text/csv", as_attachment=True,
                     download_name=f"history-{time.strftime('%Y%m%d-%H%M')}.csv")


@app.get("/api/stats")
def api_stats():
    eng = get_engine()
    if not eng:
        return jsonify({"today": 0, "total": 0, "total_bytes": 0, "queue": {}})
    hs = eng.history_stats()
    return jsonify({
        "today": hs.get("today", 0), "total": hs.get("total", 0),
        "total_bytes": hs.get("total_bytes", 0), "today_bytes": hs.get("today_bytes", 0),
        "queue": eng.queue_stats(),
    })


# --------------------------------------------------------------------- 爬虫控制台
@app.get("/api/crawler/overview")
def api_crawler_overview():
    eng = get_engine()
    if not eng:
        return jsonify({"ok": False, "error": "引擎未就绪"}), 503
    data = eng.overview()
    data["ok"] = True
    return jsonify(data)


@app.get("/api/crawler/events")
def api_crawler_events():
    eng = get_engine()
    if not eng:
        return jsonify({"events": []})
    limit = int(request.args.get("limit") or 60)
    return jsonify({"events": eng.stats.events(limit), "rpm": eng.stats.rpm()})


@app.get("/api/crawler/sites")
def api_crawler_sites():
    eng = get_engine()
    if not eng:
        return jsonify({"sites": []})
    return jsonify({"sites": eng.overview()["sites"]})


@app.post("/api/crawler/probe")
def api_crawler_probe():
    """对单个站点做一次连通性探测（记录到统计里）。"""
    data = request.get_json(silent=True) or {}
    site = (data.get("site") or "").strip()
    g = get_engine()
    if not g or not site:
        return jsonify({"ok": False, "error": "参数不足"}), 400
    url = {"bilibili": "https://www.bilibili.com", "douyin": "https://www.douyin.com",
           "youtube": "https://www.youtube.com"}.get(site)
    if not url:
        return jsonify({"ok": False, "error": "未知站点"})
    t0 = time.time()
    try:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": core.UA_STRING})
        with urllib.request.urlopen(req, timeout=12) as r:
            ms = int((time.time() - t0) * 1000)
            g.stats.record_request(site, r.status < 400, ms)
            g.store.domain_touch(site, r.status < 400)
            return jsonify({"ok": True, "ms": ms, "status": r.status})
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        g.stats.record_request(site, False, ms)
        g.store.domain_touch(site, False)
        return jsonify({"ok": False, "ms": ms, "error": str(e)[:200]})


# --------------------------------------------------------------------- 工具
@app.get("/api/clipboard")
def api_clipboard():
    text = core.clipboard_text()
    urls = core.extract_urls(text) if text else []
    return jsonify({"text": text[:4000], "urls": urls[:30]})


@app.get("/api/logs")
def api_logs():
    n = int(request.args.get("lines") or 300)
    return jsonify({"lines": core.log_lines(n), "path": str(core.LOG_PATH)})


@app.get("/api/selfcheck")
def api_selfcheck():
    return jsonify(core.self_check())


@app.get("/api/update/ytdlp")
def api_update_check():
    return jsonify(core.check_ytdlp_update())


@app.get("/api/update/app")
def api_app_update_check():
    force = request.args.get("force") in ("1", "true", "yes")
    return jsonify(core.check_app_update(force=force))


@app.get("/api/update/app/status")
def api_app_update_status():
    return jsonify(core.update_state())


@app.post("/api/update/app")
def api_app_update_install():
    data = request.get_json(silent=True) or {}
    try:
        res = core.install_app_update(
            asset_url=str(data.get("url") or ""),
            expect_size=int(data.get("size") or 0),
            force=bool(data.get("force")),
        )
    except Exception as e:
        res = {"ok": False, "error": str(e)}
    return jsonify(res)



@app.post("/api/tools/ytdlp-update")
def api_update_install():
    try:
        return jsonify(core.install_ytdlp_update())
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.get("/api/tools/aria2")
def api_aria2_status():
    try:
        return jsonify({"ok": True, **core.aria2_status()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.post("/api/tools/aria2")
def api_aria2():
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "install").lower()
    try:
        if action == "detect":
            cfg = core.load_config()
            core.write_aria2_conf(cfg)
            return jsonify({"ok": True, **core.aria2_status()})
        if action == "conf":
            p = core.write_aria2_conf(core.load_config())
            core.open_path(str(p.parent))
            return jsonify({"ok": True, "path": str(p)})
        res = core.install_aria2(str(data.get("mirror") or ""))
        if res.get("ok"):
            core.write_aria2_conf(core.load_config())
        return jsonify(res)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.post("/api/open-folder")
def api_open_folder():
    data = request.get_json(silent=True) or {}
    tid = (data.get("task_id") or "").strip()
    eng = get_engine()
    target = ""
    if tid and eng:
        for t in eng.tasks(500):
            if t.get("id") == tid:
                target = t.get("filepath") or t.get("filename") or ""
    if not target:
        target = core.load_config()["download_dir"]
    os.makedirs(target if os.path.isdir(target) else os.path.dirname(target) or ".", exist_ok=True)
    core.open_path(target)
    return jsonify({"ok": True, "path": target})


@app.post("/api/reveal")
def api_reveal():
    data = request.get_json(silent=True) or {}
    p = data.get("path") or ""
    ok = core.reveal_path(p) if p else False
    return jsonify({"ok": ok})


@app.post("/api/open-data-dir")
def api_open_data_dir():
    path = str(core.DATA_DIR)
    os.makedirs(path, exist_ok=True)
    core.open_path(path)
    return jsonify({"ok": True, "path": path, "app_dir": str(core.APP_DIR)})


@app.post("/api/cleanup")
def api_cleanup():
    """清掉 exe 目录（桌面）里历史版本留下的垃圾，并把还能用的数据迁移到数据目录。"""
    result = {"ok": True, "data_dir": str(core.DATA_DIR), "app_dir": str(core.APP_DIR),
              "moved": [], "stale_runtime": 0, "size_freed": 0}
    try:
        app_dir = core.APP_DIR
        before = 0
        for name in list(core._LEGACY_FILES) + [n for n in core._LEGACY_DIRS if (app_dir / n).exists()]:
            p = app_dir / name
            if p.exists():
                try:
                    before += p.stat().st_size if p.is_file() else sum(
                        f.stat().st_size for f in p.rglob("*") if f.is_file())
                except Exception:
                    pass
        result["moved"] = core.migrate_legacy_data()
        result["stale_runtime"] = core.clean_stale_runtime(0)
        result["size_freed"] = before
        core.log("手动清理残留：" + ("、".join(result["moved"]) or "无遗留文件"))
    except Exception as e:
        result.update(ok=False, error=str(e))
    return jsonify(result)


# --------------------------------------------------------------------- 登录
_LOGIN = {"state": "idle", "message": "未登录", "thread": None, "site": ""}

# 站点 → (登录页, cookie 判定, 展示名)
LOGIN_SITES = {
    "douyin": ("https://www.douyin.com/", ("sessionid", "ttwid", "passport_csrf_token"), "抖音"),
    "netease": ("https://music.163.com/", ("MUSIC_U", "MUSIC_A", "__csrf"), "网易云音乐"),
    "qqmusic": ("https://y.qq.com/", ("qm_keyst", "qqmusic_key", "uin", "wxuin"), "QQ音乐"),
    "bilibili": ("https://www.bilibili.com/", ("SESSDATA", "bili_jct"), "B站"),
}


@app.post("/api/login/douyin")
def api_login_douyin():
    return _start_login("douyin")


@app.post("/api/login/<site>")
def api_login_site(site):
    return _start_login(str(site).lower())


def _start_login(site: str):
    import browser

    if site not in LOGIN_SITES:
        return jsonify({"ok": False, "error": "不支持该站点"}), 400
    if _LOGIN.get("state") == "running":
        return jsonify({"ok": True, "state": "running", "message": "登录窗口已打开"})
    url, needles, label = LOGIN_SITES[site]

    def worker():
        _LOGIN.update(state="running", message=f"正在打开{label}登录窗口…", site=site)
        try:
            b = browser.Browser(str(core.PROFILE_DIR), str(core.PORT_FILE), headless=False)
            _LOGIN["browser"] = b
            def _has_login(cookies):
                for c in cookies or []:
                    try:
                        if c.get("name") in needles and (c.get("value") or ""):
                            return True
                    except Exception:
                        continue
                return False

            res = b.login(url, _has_login, timeout=180,
                          progress=lambda m: _LOGIN.update(state="running", message=m, site=site))
            try:
                b.stop()
            except Exception:
                pass
            res = res if isinstance(res, dict) else {}
            ck = res.get("cookies") or []
            if not res.get("ok") or not ck:
                msg = str(res.get("error") or "没有抓到登录 Cookie，请重试")
                state = "idle" if "关闭" in msg else "error"
                _LOGIN.update(state=state, message=msg)
                _LOGIN.pop("browser", None)
                return
            core.save_cookies(ck)          # 合并写入，不覆盖其它站点
            _LOGIN.update(state="ok", message=f"{label}：已保存 {len(ck)} 个 Cookie")
            _LOGIN.pop("browser", None)
            core.log(f"{label}登录成功：{len(ck)} 个 Cookie → {core.COOKIE_PATH}")
        except Exception as e:
            msg = str(e)[:200]
            opened = False
            try:
                import webbrowser
                opened = bool(webbrowser.open(url))
            except Exception:
                opened = False
            if opened:
                msg = ("程序里没能拉起 Edge 登录窗口，已用系统默认浏览器打开登录页；"
                       "扫码登录后回到「下载设置 → 从浏览器读取」选默认浏览器即可。")
            _LOGIN.update(state="error", message=msg)
            core.log(f"{label}登录失败：" + str(e))

    t = threading.Thread(target=worker, daemon=True)
    _LOGIN["thread"] = t
    t.start()
    return jsonify({"ok": True, "state": "running", "message": f"已启动{label}登录窗口，请扫码/登录"})



@app.post("/api/login/cancel")
def api_login_cancel():
    killed = 0
    b = _LOGIN.pop("browser", None)
    if b is not None:
        try:
            killed += b.kill_tree()
        except Exception:
            pass
    try:
        killed += browser.cancel_login(str(core.PROFILE_DIR))
    except Exception:
        pass
    _LOGIN.update(state="idle", message="已取消登录", site="")
    return jsonify({"ok": True, "killed": killed, "state": "idle"})


@app.get("/api/login/douyin/status")
def api_login_status():
    return jsonify({"state": _LOGIN["state"], "message": _LOGIN["message"], "site": _LOGIN.get("site", "")})


@app.get("/api/login/status")
def api_login_status_all():
    return jsonify({"state": _LOGIN["state"], "message": _LOGIN["message"], "site": _LOGIN.get("site", "")})


@app.post("/api/login/logout")
def api_logout():
    try:
        if os.path.exists(core.COOKIE_PATH):
            os.remove(core.COOKIE_PATH)
        cfg = core.load_config()
        cfg["cookies_file"] = ""
        core.save_config(cfg)
        _LOGIN.update(state="idle", message="已退出登录")
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


# --------------------------------------------------------------------- 启动
def _existing_instance_alive(port=8765) -> bool:
    if port <= 0:
        return False
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1.5) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
            return bool(d.get("ok")) and d.get("name") == core.APP_NAME
    except Exception:
        return False


def main(argv=None) -> int:
    import argparse
    import webbrowser

    ap = argparse.ArgumentParser(description=f"{core.APP_NAME} {core.VERSION}")
    ap.add_argument("--port", type=int, default=0, help="监听端口，默认 8765")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args(argv)
    port = args.port or 8765

    if port == 8765 and not args.no_browser and _existing_instance_alive(8765):
        webbrowser.open("http://127.0.0.1:8765")
        return 0

    core.activate_runtime_site()
    core.rotate_log()
    try:
        cleaned = core.migrate_legacy_data()
        if cleaned:
            core.log("已清理 exe 目录残留：" + "、".join(cleaned[:12]) + ("…" if len(cleaned) > 12 else ""))
    except Exception as e:
        core.log(f"迁移旧数据失败：{e}")
    try:
        n = core.clean_stale_runtime()
        if n:
            core.log(f"已清理 {n} 个解包残留目录")
    except Exception:
        pass
    try:
        n2 = core.clean_data_junk()
        if n2:
            core.log(f"已清理 {n2} 项数据目录垃圾")
    except Exception:
        pass
    core.cleanup_update_leftovers()
    get_engine()
    url = f"http://{args.host}:{port}"
    core.log(f"{core.APP_NAME} {core.VERSION} 启动于 {url}（数据目录 {core.DATA_DIR}）")
    if not args.no_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    if args.debug or os.environ.get("VG_DEV"):
        app.run(host=args.host, port=port, debug=False, threaded=True)
    else:
        from waitress import serve
        serve(app, host=args.host, port=port, threads=16)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
