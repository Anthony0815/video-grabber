"""抖音解析：用 Edge 打开视频页，抓页面自身发出的 /aweme/v1/web/aweme/detail/ 响应。

为什么不用 yt-dlp 直接解析：抖音 web 接口要求 a_bogus / X-Bogus 签名，缺签名必然 403。
页面自己发的请求带签名，抓包拿到 JSON 最稳。

抓到的 video.bit_rate[] 是全部清晰度档位（1080p/720p/540p，h264 与 hevc 各几档），
play_addr 只是默认档；必须按码率挑，否则会出现“选了最高画质反而更糊”。
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request

import browser
import core

DETAIL_PATTERNS = ("/aweme/v1/web/aweme/detail/", "/aweme/v1/web/aweme/post/",
                   "/aweme/v1/web/aweme/detail", "aweme/detail")

_CACHE: dict[str, tuple[float, dict]] = {}
_TTL = 600


def _cache_get(key: str) -> dict | None:
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < _TTL:
        return hit[1]
    return None


def _cache_put(key: str, info: dict) -> None:
    _CACHE[key] = (time.time(), info)
    if len(_CACHE) > 200:
        for k in list(_CACHE)[:50]:
            _CACHE.pop(k, None)


def _expand_short_url(url: str) -> str:
    if "v.douyin.com" not in url and "iesdouyin.com/share" not in url:
        return url
    try:
        req = urllib.request.Request(url, headers={"User-Agent": core.UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            final = r.geturl()
        m = re.search(r"/video/(\d{8,})", final)
        if m:
            return f"https://www.douyin.com/video/{m.group(1)}"
        return final
    except Exception:
        return url


def _aweme_id(url: str) -> str:
    m = re.search(r"/video/(\d{8,})", url or "")
    if m:
        return m.group(1)
    m = re.search(r"(\d{15,})", url or "")
    return m.group(1) if m else ""


def _pick_detail(bodies: list[dict], aweme_id: str) -> dict | None:
    for body in bodies:
        if not isinstance(body, dict):
            continue
        detail = body.get("aweme_detail")
        if isinstance(detail, dict):
            if not aweme_id or str(detail.get("aweme_id") or "") == aweme_id or True:
                return detail
        items = body.get("aweme_list")
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict) and str(it.get("aweme_id") or "") == aweme_id:
                    return it
    return None


def _is_h264(*flags) -> bool:
    codec = ""
    for f in flags:
        if isinstance(f, str):
            codec = f.lower()
    if codec:
        if "h265" in codec or "hevc" in codec or "bytevc1" in codec or "265" in codec:
            return False
        if "h264" in codec or "avc" in codec or "264" in codec:
            return True
    return True


def _build_formats(detail: dict) -> list[dict]:
    video = detail.get("video") or {}
    duration_ms = (video.get("duration") or detail.get("duration") or 0)
    duration = float(duration_ms) / 1000.0 if duration_ms and duration_ms > 1000 else float(duration_ms or 0)
    items: list[dict] = []

    def add(pa: dict, bit_rate_kbps: float, is_h264: bool, gear: str = "") -> None:
        if not isinstance(pa, dict):
            return
        urls = [u for u in (pa.get("url_list") or []) if isinstance(u, str) and u.startswith("http")]
        if not urls:
            return
        items.append({
            "format_id": "",
            "url": urls[0],
            "ext": "mp4",
            "vcodec": "h264" if is_h264 else "hevc",
            "acodec": "aac",
            "width": int(pa.get("width") or 0),
            "height": int(pa.get("height") or 0),
            "tbr": round(float(bit_rate_kbps or 0), 3),
            "filesize": int(pa.get("data_size") or 0),
            "gear": gear,
        })

    for br in video.get("bit_rate") or []:
        if not isinstance(br, dict):
            continue
        pa = br.get("play_addr") or {}
        kbps = float(br.get("bit_rate") or 0) / 1000.0
        h264 = _is_h264(br.get("is_h265"), br.get("is_bytevc1"), br.get("format"), br.get("codec_type"))
        add(pa, kbps, h264, str(br.get("gear_name") or ""))

    play = video.get("play_addr") or {}
    if play:
        urls = [u for u in (play.get("url_list") or []) if isinstance(u, str) and u.startswith("http")]
        if urls:
            kbps = float(play.get("bit_rate") or 0) / 1000.0
            if not any(i["url"] == urls[0] for i in items) and not items:
                add(play, kbps, True, "default")

    if not items:
        dl = video.get("download_addr") or {}
        add(dl, 0, True, "download")

    # 去重（同 url 保留一条）
    seen = set()
    uniq = []
    for f in items:
        if f["url"] in seen:
            continue
        seen.add(f["url"])
        uniq.append(f)
    # 同高度优先 h264 + 码率高者
    best_by_height: dict[int, dict] = {}
    for f in uniq:
        h = f["height"]
        cur = best_by_height.get(h)
        if cur is None:
            best_by_height[h] = f
            continue
        if f["vcodec"].startswith("h264") and not cur["vcodec"].startswith("h264"):
            best_by_height[h] = f
        elif (f["vcodec"].startswith("h264") == cur["vcodec"].startswith("h264")) and f["tbr"] > cur["tbr"]:
            best_by_height[h] = f
    formats = sorted(best_by_height.values(), key=lambda f: (f["height"], f["tbr"]), reverse=True)
    for i, f in enumerate(formats):
        f["format_id"] = f"douyin-{i}"
    return formats


def _info_from_detail(detail: dict, url: str) -> dict:
    video = detail.get("video") or {}
    formats = _build_formats(detail)
    if not formats:
        raise ValueError("抖音没有返回可下载的视频地址（可能被风控或视频已删除）")
    best = max(formats, key=lambda f: f["tbr"])
    duration_ms = video.get("duration") or detail.get("duration") or 0
    duration = float(duration_ms) / 1000.0 if duration_ms and duration_ms > 1000 else float(duration_ms or 0)
    cover = (video.get("cover") or video.get("origin_cover") or {})
    thumbs = cover.get("url_list") or []
    author = (detail.get("author") or {})
    return {
        "id": str(detail.get("aweme_id") or _aweme_id(url)),
        "title": (detail.get("desc") or "").strip() or f"抖音视频 {detail.get('aweme_id','')}",
        "description": (detail.get("desc") or ""),
        "thumbnail": thumbs[0] if thumbs else "",
        "duration": duration,
        "uploader": author.get("nickname") or "",
        "webpage_url": f"https://www.douyin.com/video/{detail.get('aweme_id')}" if detail.get("aweme_id") else url,
        "extractor": "douyin",
        "extractor_key": "Douyin",
        "formats": formats,
        "url": best["url"],
        "ext": "mp4",
        "vcodec": best["vcodec"],
        "height": best["height"],
        "width": best["width"],
        "tbr": best["tbr"],
        "http_headers": {
            "User-Agent": core.UA,
            "Referer": "https://www.douyin.com/",
        },
    }


def _capture_bodies(url: str, timeout: float, headless: bool) -> list[dict]:
    b = browser.Browser(str(core.BOT_PROFILE_DIR), str(core.BOT_PORT_FILE), headless=headless, log=core.log)
    try:
        return b.open_with_capture(url, "/aweme/v1/web/aweme/detail", timeout=timeout,
                                   warmup_wait=1.2)
    finally:
        if headless:
            b.stop()


def resolve(url: str, cfg: dict | None = None) -> dict:
    """解析抖音视频，返回 yt-dlp 兼容的 info dict（含 formats）。"""
    cfg = cfg or core.load_config()
    url = (url or "").strip()
    if not url:
        raise ValueError("链接为空")
    url = _expand_short_url(url)
    aweme = _aweme_id(url)
    cache_key = aweme or url
    cached = _cache_get(cache_key)
    if cached:
        return cached

    page_url = f"https://www.douyin.com/video/{aweme}" if aweme else url
    errors: list[str] = []
    detail = None
    for headless, timeout in ((True, 30.0), (True, 25.0), (False, 35.0)):
        try:
            bodies = _capture_bodies(page_url, timeout, headless)
            detail = _pick_detail(bodies, aweme)
            if detail:
                break
            errors.append("页面没有发出视频详情请求")
        except Exception as e:
            errors.append(str(e))
            core.log(f"抖音抓包失败（headless={headless}）：{e}")
        time.sleep(0.6)

    if not detail:
        msg = errors[-1] if errors else "未知错误"
        raise ValueError(f"抖音解析失败：{msg}。可在设置里点「登录抖音」后再试")

    info = _info_from_detail(detail, page_url)
    _cache_put(cache_key, info)
    return info
