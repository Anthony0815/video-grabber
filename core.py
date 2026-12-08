"""核心：路径 / 配置 / 日志 / yt-dlp 选项 / 解析 / 自检 / 平台补丁。

v5.0 起，任务队列与持久化交给 crawler 包（SQLite frontier），本模块只负责
“单条 URL 怎么解析、单个任务怎么下载”的知识层。
"""

from __future__ import annotations

import collections
import ctypes
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from urllib.parse import parse_qs, urlsplit
from pathlib import Path

APP_NAME = "VideoGrabber"
VERSION = "5.2.1"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0")


# --------------------------------------------------------------------------- 路径
def _app_dir() -> Path:
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable)
        if exe.name.lower().startswith("videograbber"):
            return exe.parent
    return Path(__file__).resolve().parent


APP_DIR = _app_dir()
BASE_DIR = APP_DIR
UA_STRING = UA


def resource_dir() -> Path:
    """只读资源目录：打包后是 PyInstaller 解包目录，源码运行时是项目根。"""
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", None)
        if base:
            return Path(base)
    return APP_DIR


def _writable(p: Path) -> bool:
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".write-test"
        probe.write_text("1", encoding="utf-8")
        probe.unlink()
        return True
    except Exception:
        return False


def _data_dir() -> Path:
    """用户数据目录：一律放 %LOCALAPPDATA%\\VideoGrabber，绝不往 exe 所在目录（常常是桌面）写。
    可用环境变量 VG_DATA_DIR 覆盖（便携模式/测试用）。"""
    env = (os.environ.get("VG_DATA_DIR") or "").strip()
    if env:
        p = Path(env)
        try:
            p.mkdir(parents=True, exist_ok=True)
            return p
        except Exception:
            pass
    for base in (os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA"), None):
        root = Path(base) if base else Path.home() / ".videograbber"
        p = root / APP_NAME
        try:
            p.mkdir(parents=True, exist_ok=True)
            return p
        except Exception:
            continue
    return APP_DIR


DATA_DIR = _data_dir()
CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "data.db"
LOG_PATH = DATA_DIR / "app.log"
CACHE_DIR = DATA_DIR / "cache"
THUMB_DIR = CACHE_DIR / "thumbs"
PROFILE_DIR = DATA_DIR / "login-profile"
RUNTIME_DIR = DATA_DIR / "runtime"
PORT_FILE = DATA_DIR / "devtools-port.txt"
BOT_PROFILE_DIR = DATA_DIR / "bot-profile"
BOT_PORT_FILE = DATA_DIR / "bot-port.txt"
COOKIE_PATH = DATA_DIR / "cookies.txt"

for _d in (CACHE_DIR, THUMB_DIR, PROFILE_DIR, BOT_PROFILE_DIR, RUNTIME_DIR):
    try:
        _d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


# --------------------------------------------------------------------------- 垃圾桶
_LEGACY_FILES = ("config.json", "app.log", "data.db", "data.db-wal", "data.db-shm",
                 "cookies.txt", "devtools-port.txt", "spawn.log", "apply_update.ps1",
                 "history.json", "tasks.json")
_LEGACY_DIRS = ("cache", "login-profile", "update", "runtime", "downloads")
# 这次启动没删掉、需要后台重试删除的路径（被 Edge / 杀软短暂占用）
_PENDING_RM: list = []


def _rm(path: Path) -> bool:
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink(missing_ok=True)
        return not path.exists()
    except Exception:
        return False


def _move_to_data(src: Path, dst_root: Path) -> None:
    """把旧版本留在 exe 旁边的数据搬到新数据目录；同名则保留新目录里的（更权威）。"""
    dst = dst_root / src.name
    try:
        if src.is_dir():
            if not dst.exists():
                shutil.move(str(src), str(dst))
            else:
                _rm(src)
        else:
            if not dst.exists():
                shutil.move(str(src), str(dst))
            else:
                src.unlink(missing_ok=True)
    except Exception:
        pass


def close_stale_browsers(paths) -> int:
    """关掉还挂在旧 profile 目录上的 Edge/Chrome（旧版本登录窗口），否则目录删不掉。"""
    killed = 0
    for p in paths:
        try:
            if not Path(p).exists():
                continue
        except Exception:
            continue
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe'\" | "
              "Where-Object { $_.CommandLine -and $_.CommandLine.Contains('%s') } | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
              % str(p).replace("'", "''"))
        try:
            subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                           capture_output=True, timeout=25,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            killed += 1
            time.sleep(0.5)
        except Exception:
            continue
    return killed


def migrate_legacy_data() -> list:
    """清理历史版本丢在 exe 目录（典型是桌面）的垃圾，并把有效数据搬到 DATA_DIR。
    返回处理过的路径名字列表（给日志用）。"""
    done = []
    if APP_DIR.resolve() == DATA_DIR.resolve():
        return done
    # 旧版登录窗口还开着时，profile 目录会被 Edge 锁住 → 先杀掉挂在旧目录上的浏览器
    close_stale_browsers([APP_DIR / n for n in _LEGACY_DIRS if (APP_DIR / n).exists()])
    for name in _LEGACY_FILES:
        p = APP_DIR / name
        if p.exists():
            _move_to_data(p, DATA_DIR)
            done.append(name)
    for name in _LEGACY_DIRS:
        p = APP_DIR / name
        if p.exists():
            _move_to_data(p, DATA_DIR)
            done.append(name + "/")
            if p.exists():  # 没删干净（被占用），登记后台重试
                _PENDING_RM.append(p)
    # 自更新留下的旧 exe / 脚本
    for p in list(APP_DIR.glob("*.old.exe")):
        if _rm(p):
            done.append(p.name)
    # 旧版 onefile 解包目录（--runtime-tmpdir . 时代留下的 _MEIxxxx）
    for p in list(APP_DIR.glob("_MEI*")):
        if p.is_dir():
            if _rm(p):
                done.append(p.name + "/")
            else:
                _PENDING_RM.append(p)
    return done


def clean_data_junk(thumb_days: int = 14) -> int:
    """清掉数据目录里的历史垃圾：旧 profile 备份、_MEI 残留、过期封面缓存。"""
    removed = 0
    for name in ("login-profile-old", "login-profile.old", "profile.old", "tmp", "tmp_q", "release", "build", "dist"):
        p = DATA_DIR / name
        if p.exists() and _rm(p):
            removed += 1
    for p in list(DATA_DIR.glob("*.old")) + list(DATA_DIR.glob("_MEI*")) + list(DATA_DIR.glob("*.old.exe")):
        if _rm(p):
            removed += 1
    cutoff = time.time() - thumb_days * 86400
    try:
        for p in THUMB_DIR.glob("*"):
            try:
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                continue
    except Exception:
        pass
    return removed


def _dir_in_use(path: Path) -> bool:
    """目录里的 DLL 正被进程映射时无法改名，用改名探测判断'是否还在用'。"""
    probe = path.with_name(path.name + ".probe")
    try:
        os.rename(str(path), str(probe))
    except OSError:
        return True
    try:
        os.rename(str(probe), str(path))
    except OSError:
        try:
            _rm(probe)
        except Exception:
            pass
        return False
    return False


def clean_stale_runtime(max_age: float = 3600.0) -> int:
    """清理 1 小时前的 PyInstaller 解包残留（进程被强杀时留下的 _MEIxxxx）。"""
    removed = 0
    now = time.time()
    roots = [RUNTIME_DIR, Path(tempfile.gettempdir()), APP_DIR]
    # 绝对不能删掉"自己正在用的"解包目录，否则静态资源当场 404
    meipass = getattr(sys, "_MEIPASS", None)
    mine = set()
    mine_name = ""
    if meipass:
        try:
            mine.add(Path(meipass).resolve())
            mine_name = Path(meipass).name.lower()
        except Exception:
            pass
    seen = set()
    for root in roots:
        try:
            if not root.exists():
                continue
        except Exception:
            continue
        for p in root.glob("_MEI*"):
            try:
                key = str(p).lower()
                if key in seen or not p.is_dir():
                    continue
                seen.add(key)
                if mine and p.resolve() in mine:
                    continue
                if mine_name and p.name.lower() == mine_name:
                    continue
                if now - p.stat().st_mtime > max(max_age, 600) and not _dir_in_use(p) and _rm(p):
                    removed += 1
            except Exception:
                continue
    return removed


def rotate_log(max_bytes: int = 4 * 1024 * 1024) -> None:
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > max_bytes:
            old = LOG_PATH.with_suffix(".log.1")
            old.unlink(missing_ok=True)
            LOG_PATH.rename(old)
    except Exception:
        pass

# --------------------------------------------------------------------------- 日志
_LOG_RING: collections.deque = collections.deque(maxlen=800)
_log_lock = None


def log(msg: str) -> None:
    line = f"[{time.strftime('%m-%d %H:%M:%S')}] {str(msg)[:4000]}"
    _LOG_RING.append(line)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def log_lines(n: int = 300) -> list[str]:
    return list(_LOG_RING)[-n:]


class YdlLogger:
    def debug(self, msg: str) -> None:
        if msg.startswith("[debug] "):
            return
        log(msg)

    def info(self, msg: str) -> None:
        log(msg)

    def warning(self, msg: str) -> None:
        log("WARN " + msg)

    def error(self, msg: str) -> None:
        log("ERROR " + msg)


# --------------------------------------------------------------------------- 配置
DEFAULT_CONFIG = {
    "download_dir": str(Path.home() / "Downloads" / "VideoGrabber"),
    "concurrent": 3,
    "fragments": 4,
    "speed_limit": 0,
    "prefer_h264": True,
    "subtitles": False,
    "auto_open": False,
    "notify": True,
    "turbo": False,
    "proxy": "",
    "cookies_browser": "",
    "cookies_file": "",
    "auto_parse": True,
    "clipboard_watch": False,
    "theme": "dark",
    "aria2_path": "",
    # ---- aria2 多连接下载 ----
    "aria2_enabled": False,
    "aria2_conn": 9,          # -x 每个服务器最多连接数
    "aria2_split": 9,         # -s 单文件分片数
    "aria2_min_split": "1M",  # -k 最小分片
    "aria2_speed": 0,         # MB/s，0 = 不限
    "aria2_extra": "",        # 追加参数，空格分隔
    # ---- v5.0 爬虫参数 ----
    "autothrottle": True,
    "max_retries": 4,
    "request_timeout": 30,
    "domain_limits": {"bilibili": 3, "douyin": 2, "youtube": 4, "weibo": 2,
                      "xiaohongshu": 2, "kuaishou": 2, "twitter": 2, "tiktok": 2, "generic": 2},
    "domain_delay": {"bilibili": 0.15, "douyin": 0.6, "youtube": 0.1, "weibo": 0.4,
                     "xiaohongshu": 0.5, "kuaishou": 0.4, "twitter": 0.4, "tiktok": 0.4, "generic": 0.2},
    "priority_boost": 50,
    "parse_cache_ttl": 600,
    # 自更新加速：留空则自动依次尝试公共镜像
    "update_mirror": "",
    # 解析后自动选档：best=最高画质 / 1080 / 720 / 480 / 360 / off=不自动（手动选）
    "auto_quality": "best",
}

AUTO_QUALITY_MODES = ("best", "1080", "720", "480", "360", "off")


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        if CONFIG_PATH.exists():
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8") or "{}")
            if isinstance(raw, dict):
                cfg.update({k: v for k, v in raw.items() if v is not None})
    except Exception as e:
        log(f"读取配置失败：{e}")
    # 类型与范围收敛
    for k in ("concurrent",):
        try:
            cfg[k] = max(1, min(8, int(cfg.get(k) or 3)))
        except Exception:
            cfg[k] = 3
    try:
        cfg["fragments"] = max(1, min(16, int(cfg.get("fragments") or 4)))
    except Exception:
        cfg["fragments"] = 4
    try:
        cfg["speed_limit"] = max(0, min(100, int(cfg.get("speed_limit") or 0)))
    except Exception:
        cfg["speed_limit"] = 0
    for k in ("prefer_h264", "subtitles", "auto_open", "notify", "turbo", "auto_parse",
              "clipboard_watch", "autothrottle", "aria2_enabled"):
        cfg[k] = bool(cfg.get(k))
    # aria2 参数收敛
    for k in ("aria2_conn", "aria2_split"):
        try:
            cfg[k] = max(1, min(16, int(cfg.get(k) or 9)))
        except Exception:
            cfg[k] = 9
    try:
        cfg["aria2_speed"] = max(0, min(200, int(cfg.get("aria2_speed") or 0)))
    except Exception:
        cfg["aria2_speed"] = 0
    if str(cfg.get("aria2_min_split") or "") not in ("1M", "4M", "8M", "16M"):
        cfg["aria2_min_split"] = "1M"
    cfg["aria2_extra"] = str(cfg.get("aria2_extra") or "")[:200]
    if str(cfg.get("auto_quality") or "best") not in AUTO_QUALITY_MODES:
        cfg["auto_quality"] = "best"
    if cfg.get("theme") not in ("dark", "light", "auto"):
        cfg["theme"] = "dark"
    for k, v in (("max_retries", 4), ("request_timeout", 30), ("priority_boost", 50),
                 ("parse_cache_ttl", 600)):
        try:
            cfg[k] = max(1, int(cfg.get(k) or v))
        except Exception:
            cfg[k] = v
    # 目录：空/含非法字符时回退
    d = str(cfg.get("download_dir") or "").strip()
    if not d:
        d = DEFAULT_CONFIG["download_dir"]
    try:
        os.makedirs(d, exist_ok=True)
        probe = Path(d) / ".vg-probe"
        probe.write_text("1", encoding="utf-8")
        probe.unlink()
    except Exception:
        d = DEFAULT_CONFIG["download_dir"]
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            d = str(DATA_DIR / "downloads")
    cfg["download_dir"] = d
    return cfg


def save_config(cfg: dict) -> dict:
    cur = load_config()
    cur.update({k: v for k, v in (cfg or {}).items() if v is not None})
    try:
        CONFIG_PATH.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        log(f"保存配置失败：{e}")
    try:
        cfg2 = load_config()
        if cfg2.get("aria2_enabled") and aria2_path(cfg2):
            write_aria2_conf(cfg2)
    except Exception:
        pass
    return load_config()


def public_config(cfg: dict | None = None) -> dict:
    """给前端的配置（隐藏敏感字段内容由前端自己填）。"""
    cfg = cfg or load_config()
    return {
        "download_dir": cfg["download_dir"], "concurrent": cfg["concurrent"],
        "fragments": cfg["fragments"], "speed_limit": cfg["speed_limit"],
        "prefer_h264": cfg["prefer_h264"], "subtitles": cfg["subtitles"],
        "auto_open": cfg["auto_open"], "notify": cfg["notify"], "turbo": cfg["turbo"],
        "proxy": cfg["proxy"], "cookies_browser": cfg["cookies_browser"],
        "cookies_file": cfg["cookies_file"], "auto_parse": cfg["auto_parse"],
        "clipboard_watch": cfg["clipboard_watch"], "theme": cfg["theme"],
        "aria2_path": cfg["aria2_path"],
        "aria2_enabled": cfg["aria2_enabled"], "aria2_conn": cfg["aria2_conn"],
        "aria2_split": cfg["aria2_split"], "aria2_min_split": cfg["aria2_min_split"],
        "aria2_speed": cfg["aria2_speed"], "aria2_extra": cfg["aria2_extra"],
        "autothrottle": cfg["autothrottle"], "max_retries": cfg["max_retries"],
        "request_timeout": cfg["request_timeout"],
        "auto_quality": cfg["auto_quality"],
        "update_mirror": cfg.get("update_mirror", ""),
        "domain_limits": dict(cfg["domain_limits"]),
        "domain_delay": dict(cfg["domain_delay"]),
        "priority_boost": cfg["priority_boost"],
    }


# --------------------------------------------------------------------------- 工具路径
def bin_dir() -> Path:
    res = resource_dir() / "bin"
    if (res / "ffmpeg.exe").exists():
        return res
    d = APP_DIR / "bin"
    d.mkdir(parents=True, exist_ok=True)
    return d


def ffmpeg_path() -> str:
    env = os.environ.get("VG_FFMPEG")
    if env and os.path.exists(env):
        return env
    for p in (resource_dir() / "bin" / "ffmpeg.exe", bin_dir() / "ffmpeg.exe",
              APP_DIR / "ffmpeg.exe", APP_DIR / "bin" / "ffmpeg"):
        if p.exists():
            return str(p)
    found = shutil.which("ffmpeg")
    return found or ""


def ffprobe_path() -> str:
    """ffprobe 与 ffmpeg 成对使用；缺 ffprobe 时封面嵌入会失败，需降级。"""
    env = os.environ.get("VG_FFPROBE")
    if env and os.path.exists(env):
        return env
    for p in (resource_dir() / "bin" / "ffprobe.exe", bin_dir() / "ffprobe.exe",
              APP_DIR / "ffprobe.exe", APP_DIR / "bin" / "ffprobe"):
        if p.exists():
            return str(p)
    found = shutil.which("ffprobe")
    return found or ""


def aria2_path(cfg: dict | None = None) -> str:
    cfg = cfg or load_config()
    p = cfg.get("aria2_path") or ""
    if p and os.path.exists(p):
        return p
    for c in (DATA_DIR / "bin" / "aria2c.exe", bin_dir() / "aria2c.exe",
              APP_DIR / "aria2c.exe"):
        if c.exists():
            return str(c)
    return shutil.which("aria2c") or ""


def aria2_version() -> str:
    exe = aria2_path()
    if not exe:
        return ""
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True,
                             timeout=15, creationflags=_NO_WINDOW)
        first = (out.stdout or out.stderr or "").splitlines()
        # 第一行形如：aria2 version 1.37.0
        return first[0].strip().replace("aria2 version ", "") if first else ""
    except Exception:
        return ""


def aria2_conf_path() -> Path:
    return DATA_DIR / "aria2.conf"


def write_aria2_conf(cfg: dict | None = None) -> Path:
    """生成 aria2.conf；改配置即重写，用户也可以直接编辑这个文件。"""
    cfg = cfg or load_config()
    conn = int(cfg.get("aria2_conn") or 9)
    split = int(cfg.get("aria2_split") or 9)
    min_split = str(cfg.get("aria2_min_split") or "1M")
    speed = int(cfg.get("aria2_speed") or 0)
    lines = [
        "# VideoGrabber 生成的 aria2 配置（改完保存，下次下载生效）",
        "continue=true",
        "always-resume=false",
        "auto-file-renaming=false",
        "allow-overwrite=true",
        "file-allocation=none",
        "disk-cache=32M",
        # 国内很多网络 IPv6 不通，aria2 默认会优先 AAAA 导致全线 ERR
        "disable-ipv6=true",
        "async-dns=true",
        "max-connection-per-server=%d" % conn,
        "split=%d" % split,
        "min-split-size=%s" % min_split,
        "max-tries=5",
        "retry-wait=2",
        "connect-timeout=15",
        "timeout=30",
        "lowest-speed-limit=10K",
        "summary-interval=0",
        "console-log-level=warn",
        "remote-time=true",
        "content-disposition-default-utf8=true",
        "check-certificate=false",
    ]
    if speed > 0:
        lines.append("max-overall-download-limit=%dM" % speed)
    if cfg.get("proxy"):
        lines.append("all-proxy=%s" % cfg["proxy"])
    cfg_path = aria2_conf_path()
    try:
        cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception as e:
        log(f"写 aria2.conf 失败：{e}")
    return cfg_path


def aria2_args(cfg: dict | None = None) -> list:
    """传给 yt-dlp external_downloader 的 aria2c 参数。"""
    cfg = cfg or load_config()
    # yt-dlp 给外部下载器加的参数里带 --no-conf，conf 里的项可能不生效，关键项在命令行再显式给一次。
    # 预分配会把 .part 一开始就撑到全尺寸，界面进度会直接跳到 90%+，所以关闭预分配。
    args = ["--conf-path", str(write_aria2_conf(cfg)), "--disable-ipv6=true",
            "--file-allocation=none"]
    args += ["-x", str(int(cfg.get("aria2_conn") or 9)),
             "-s", str(int(cfg.get("aria2_split") or 9)),
             "-k", str(cfg.get("aria2_min_split") or "1M")]
    extra = str(cfg.get("aria2_extra") or "").strip()
    if extra:
        args += shlex.split(extra, posix=False)
    return args


def ytdlp_version() -> str:
    try:
        from yt_dlp.version import __version__
        return str(__version__)
    except Exception:
        try:
            import yt_dlp
            return str(getattr(getattr(yt_dlp, "version"), "__version__", "?"))
        except Exception:
            return "未安装"


def edge_path() -> str:
    try:
        import browser
        return browser.find_browser()
    except Exception:
        return ""


# --------------------------------------------------------------------------- yt-dlp 选项
def format_selector(quality: str, prefer_h264: bool = True) -> str:
    """按清晰度构造 format 表达式；优先 avc1（H.264）避免播放器不兼容。"""
    q = str(quality or "best").strip().lower()
    if q in ("audio", "audioonly"):
        return "bestaudio/best"
    if q in ("best", "", "max"):
        return ("bv*[vcodec^=avc1]+ba/bv*+ba/b" if prefer_h264 else "bv*+ba/b")
    m = re.match(r"^(\d{3,4})p?$", q)
    if not m:
        return "bv*+ba/b"
    h = m.group(1)
    if prefer_h264:
        return (f"bv*[height={h}][vcodec^=avc1]+ba/"
                f"bv*[height<={h}][vcodec^=avc1]+ba/"
                f"bv*[height<={h}]+ba/b[height<={h}]")
    return f"bv*[height={h}]+ba/bv*[height<={h}]+ba/b[height<={h}]"


# --------------------------------------------------------------------------- 音乐
# 音乐站点：网易云 / QQ音乐 / 酷狗 / 酷我 / 咪咕，yt-dlp 原生支持前两个，其余走通用兜底
MUSIC_HOSTS = (
    "music.163.com", "y.qq.com", "i.y.qq.com", "music.qq.com",
    "kugou.com", "kuwo.cn", "music.migu.cn", "5sing.kugou.com",
)
# 音频任务的 quality 值（与视频的 best/720/480 区分开）
MUSIC_FORMATS = ("mp3", "m4a", "copy", "flac")
MUSIC_TMPL = "%(artist,creator,uploader,channel|未知艺术家)s - %(title).120B"


def is_music_url(url: str) -> bool:
    h = _url_host(url)
    return bool(h) and any(h == x or h.endswith("." + x) for x in MUSIC_HOSTS)


def music_qualities(info: dict) -> list[dict]:
    """音乐不做「清晰度」，做「格式 + 码率」，体积按码率 × 时长估。"""
    formats = [f for f in (info.get("formats") or []) if isinstance(f, dict)]
    audio = [f for f in formats if (f.get("acodec") or "none") != "none"]
    duration = float(info.get("duration") or 0)
    src = max(audio, key=lambda f: float(f.get("abr") or f.get("tbr") or 0)) if audio else {}
    src_abr = float(src.get("abr") or src.get("tbr") or 0)
    src_size = _fmt_size(src, duration) if src else 0

    def est(kbps: int) -> int:
        return int(kbps * 1000 / 8 * duration) if duration else 0

    lossless = bool(src) and (src_abr >= 900 or str(src.get("acodec") or "").lower() in ("flac", "alac", "ape"))
    out = []
    if lossless:
        out.append({
            "value": "flac", "label": "无损 FLAC", "desc": f"源 {int(src_abr or 0)} kbps 无损 · 体积最大",
            "size": src_size,
        })
    out += [{
        "value": "mp3", "label": "MP3 320k", "desc": "兼容性最好 · 车机/手机都能放",
        "size": est(320) or src_size,
    }, {
        "value": "m4a", "label": "M4A 256k", "desc": "AAC · 苹果设备友好",
        "size": est(256) or src_size,
    }, {
        "value": "copy", "label": "最高可用音质（不转码）", "desc": (f"源 {int(src_abr)} kbps 直接保存" if src_abr else "不转码"),
        "size": src_size,
    }]
    if not lossless:
        out.append({
            "value": "flac", "label": "FLAC（自转）",
            "desc": (f"源是有损 {int(src_abr)} kbps，转 FLAC 只增体积不减质" if src_abr
                     else "源非无损，转 FLAC 只增体积"),
            "size": est(900),
        })
    return out



def probe_duration(path: str) -> float:
    """用 ffmpeg -i 的输出读时长（秒），不依赖 ffprobe。"""
    ff = ffmpeg_path()
    if not ff or not path or not os.path.exists(path):
        return 0.0
    try:
        p = subprocess.run([ff, "-hide_banner", "-i", path], capture_output=True,
                           text=True, errors="ignore", timeout=20)
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr or "")
        if not m:
            return 0.0
        h, mi, s = m.groups()
        return int(h) * 3600 + int(mi) * 60 + float(s)
    except Exception:
        return 0.0


def audio_is_trial(path: str, expected: float) -> bool:
    """实际时长明显短于歌曲时长 → 平台只给了试听片段。"""
    if not expected or expected < 30:
        return False
    got = probe_duration(path)
    if not got:
        return False
    return got < expected * 0.85

def music_opts(cfg: dict | None = None, quality: str = "mp3") -> dict:
    """音频任务专用的 yt-dlp 参数：只取音轨，转码 + 写标签 + 嵌封面。"""
    cfg = cfg or load_config()
    q = str(quality or "mp3").lower()
    opts: dict = {
        "format": "bestaudio/best",
        "outtmpl": {"default": os.path.join(cfg["download_dir"], MUSIC_TMPL + ".%(ext)s")},
        "writethumbnail": True,
        "postprocessors": [],
    }
    if q == "copy":
        opts["postprocessors"] = [
            {"key": "FFmpegMetadata", "add_metadata": True},
        ]
        if ffprobe_path():
            opts["postprocessors"].append({"key": "EmbedThumbnail", "already_have_thumbnail": False})
    else:
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": q,
             "preferredquality": {"mp3": "320", "m4a": "256", "flac": "0"}.get(q, "256")},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ]
        if ffprobe_path():
            opts["postprocessors"].append({"key": "EmbedThumbnail", "already_have_thumbnail": False})
        else:
            opts["writethumbnail"] = False
    ff = ffmpeg_path()
    if ff:
        opts["ffmpeg_location"] = os.path.dirname(ff)
    if cfg.get("proxy"):
        opts["proxy"] = cfg["proxy"]
    cookie_file = _cookie_file(cfg)
    if cookie_file:
        opts["cookiefile"] = cookie_file
    elif cfg.get("cookies_browser"):
        opts["cookiesfrombrowser"] = (str(cfg["cookies_browser"]).lower(), None, None, None)
    return opts


def embed_cover(audio_path: str, thumb_url: str) -> bool:
    """用 ffmpeg 把封面写进 mp3/m4a（不依赖 ffprobe）。"""
    ff = ffmpeg_path()
    if not ff or not audio_path or not os.path.exists(audio_path):
        return False
    data, _ct = fetch_thumb(thumb_url)
    if not data:
        return False
    src = Path(audio_path)
    tmp_img = src.with_name(src.stem + ".cover.jpg")
    tmp_out = src.with_name(src.stem + ".cover_tmp" + src.suffix)
    tmp_img.write_bytes(data)
    args = [ff, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src), "-i", str(tmp_img),
            "-map", "0:a", "-map", "1:v", "-c:a", "copy", "-c:v", "mjpeg",
            "-disposition:v", "attached_pic"]
    if src.suffix.lower() == ".mp3":
        args += ["-id3v2_version", "3"]
    args.append(str(tmp_out))
    try:
        r = subprocess.run(args, capture_output=True, timeout=180,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0 or not tmp_out.exists():
            log(f"封面嵌入失败：{r.stderr[:200]!r}")
            return False
        os.replace(str(tmp_out), audio_path)
        return True
    finally:
        for p in (tmp_img, tmp_out):
            try:
                if p.exists():
                    p.unlink()
            except Exception:
                pass


DOMESTIC_HOSTS = (
    "music.163.com", "126.net", "163.com", "y.qq.com", "qq.com", "qqmusic.qq.com",
    "kugou.com", "kuwo.cn", "migu.cn", "5sing.kugou.com",
    "bilibili.com", "bilivideo.com", "hdslb.com", "biliapi.net",
    "douyin.com", "douyinpic.com", "douyinvod.com", "zjcdn.com", "ixigua.com",
    "kuaishou.com", "xiaohongshu.com", "weibo.com", "weibo.cn",
)


def is_domestic(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    return any(host == h or host.endswith("." + h) for h in DOMESTIC_HOSTS)


def proxy_for(cfg: dict, url: str = "") -> str:
    """国内站点直连，避免代理软件没开就把 B站/网易云一起拖死。"""
    p = str(cfg.get("proxy") or "").strip()
    if not p:
        return ""
    if url and is_domestic(url):
        return ""
    return p


def base_opts(cfg: dict | None = None, url: str = "") -> dict:
    cfg = cfg or load_config()
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "logger": YdlLogger(),
        "socket_timeout": int(cfg.get("request_timeout") or 30),
        "retries": 3,
        "fragment_retries": 5,
        "file_access_retries": 3,
        "ignoreerrors": False,
        "trim_file_name": 180,
        "progress_hooks": [],
        "postprocessor_hooks": [],
        "outtmpl": {"default": os.path.join(cfg["download_dir"], "%(title).180B [%(id)s].%(ext)s")},
    }
    proxy = proxy_for(cfg, url)
    if proxy:
        opts["proxy"] = proxy
    ff = ffmpeg_path()
    if ff:
        opts["ffmpeg_location"] = os.path.dirname(ff)
    if cfg.get("speed_limit"):
        opts["ratelimit"] = int(cfg["speed_limit"]) * 1024 * 1024
    if cfg.get("fragments"):
        opts["concurrent_fragment_downloads"] = int(cfg["fragments"])
    if cfg.get("subtitles"):
        opts.update({
            "writesubtitles": True, "writeautomaticsub": True,
            "subtitleslangs": ["zh-Hans", "zh-CN", "zh", "en"],
            "subtitlesformat": "srt/best",
        })
    exe = aria2_path(cfg)
    if (cfg.get("turbo") or cfg.get("aria2_enabled")) and exe:
        opts["external_downloader"] = exe
        opts["external_downloader_args"] = {"aria2c": aria2_args(cfg)}
        opts["http_chunk_size"] = 10485760
    cookie_file = _cookie_file(cfg)
    if cookie_file:
        opts["cookiefile"] = cookie_file
    elif cfg.get("cookies_browser"):
        opts["cookiesfrombrowser"] = (str(cfg["cookies_browser"]).lower(), None, None, None)
    return opts


def save_cookies(cookies: list[dict], merge: bool = True) -> str:
    """把 CDP 的 cookie 列表写成 Netscape cookies.txt，并写进配置。

    merge=True 时保留文件里其它站点的 cookie（B站登录不会被抖音/QQ音乐登录覆盖）。
    """
    old: list[str] = []
    if merge and COOKIE_PATH.exists():
        try:
            for line in COOKIE_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
                if not line.strip() or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) >= 7:
                    old.append(line)
        except Exception:
            old = []
    fresh: dict[tuple[str, str], str] = {}
    for line in old:
        parts = line.split("\t")
        fresh[(parts[0], parts[5])] = line
    lines = ["# Netscape HTTP Cookie File", "# generated by VideoGrabber", ""]
    n = 0
    for c in cookies or []:
        name = c.get("name") or ""
        val = c.get("value") or ""
        if not name:
            continue
        dom = c.get("domain") or ""
        if not dom:
            continue
        flag = "TRUE" if dom.startswith(".") else "FALSE"
        path = c.get("path") or "/"
        secure = "TRUE" if c.get("secure") else "FALSE"
        exp = int(c.get("expires") or 0)
        if exp <= 0:
            exp = int(time.time()) + 86400 * 365
        lines.append("\t".join([dom, flag, path, secure, str(exp), name, val]))
        n += 1
    COOKIE_PATH.parent.mkdir(parents=True, exist_ok=True)
    COOKIE_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cfg = load_config()
    cfg["cookies_file"] = str(COOKIE_PATH)
    save_config(cfg)
    log(f"写入 cookies.txt：{n} 条 → {COOKIE_PATH}")
    return str(COOKIE_PATH)


def _cookie_file(cfg: dict) -> str:
    p = str(cfg.get("cookies_file") or "").strip()
    if p and os.path.exists(p):
        return p
    if COOKIE_PATH.exists() and COOKIE_PATH.stat().st_size > 0:
        return str(COOKIE_PATH)
    return ""


# --------------------------------------------------------------------------- 编码/档位
def _codec_label(vcodec: str) -> str:
    v = (vcodec or "").lower()
    if v.startswith("avc") or "h264" in v or "264" in v:
        return "H.264"
    if v.startswith("hev") or "265" in v or "hevc" in v or "bytevc1" in v:
        return "HEVC"
    if v.startswith("av01") or "av1" in v:
        return "AV1"
    if "vp9" in v or v.startswith("vp09"):
        return "VP9"
    if "vp8" in v:
        return "VP8"
    return vcodec.upper() if vcodec else "未知"


def _mbps(tbr) -> str:
    try:
        t = float(tbr or 0)
    except Exception:
        t = 0.0
    if t <= 0:
        return "码率未知"
    if t >= 1000:
        return f"{t / 1000:.1f} Mbps"
    return f"{int(t)} kbps"


def _fmt_size(fmt: dict, duration: float) -> int:
    for k in ("filesize", "filesize_approx"):
        v = fmt.get(k)
        if v:
            try:
                return int(v)
            except Exception:
                pass
    tbr = fmt.get("tbr") or 0
    if tbr and duration:
        return int(float(tbr) * 1000 / 8 * float(duration))
    return 0


def _quality_options(info: dict, prefer_h264: bool = True, music: bool = False) -> list[dict]:
    if music:
        return music_qualities(info)
    formats = [f for f in (info.get("formats") or []) if isinstance(f, dict)]
    video = [f for f in formats if f.get("height") and (f.get("vcodec") or "none") != "none"]
    duration = float(info.get("duration") or 0)
    out: list[dict] = []
    if video:
        heights = sorted({int(f["height"]) for f in video}, reverse=True)
        for idx, h in enumerate(heights):
            pool = [f for f in video if int(f.get("height") or 0) == h]
            if prefer_h264:
                avc = [f for f in pool if str(f.get("vcodec") or "").startswith("avc")]
                if avc:
                    pool = avc
            best = max(pool, key=lambda f: float(f.get("tbr") or 0))
            label = "最高画质" if idx == 0 else f"{h}P"
            desc = f"{_mbps(best.get('tbr'))} · {_codec_label(best.get('vcodec'))}"
            out.append({"value": "best" if idx == 0 else str(h),
                        "label": label, "desc": desc,
                        "size": _fmt_size(best, duration)})
    has_audio_only = any((f.get("vcodec") == "none") and f.get("acodec") != "none" for f in formats)
    if has_audio_only:
        out.append({"value": "audio", "label": "仅音频", "desc": "m4a/mp3", "size": 0})
    if not out:
        out = [{"value": "best", "label": "最高画质", "desc": "自动选择", "size": 0}]
    return out


SITE_KEYS = {
    "bilibili": "bilibili", "douyin": "douyin", "youtube": "youtube", "twitter": "twitter",
    "tiktok": "tiktok", "weibo": "weibo", "xiaohongshu": "xiaohongshu", "kuaishou": "kuaishou",
}


def site_key(info: dict, url: str = "") -> str:
    key = str(info.get("extractor_key") or info.get("extractor") or "").lower()
    for k in SITE_KEYS:
        if k in key:
            return k
    if "bili" in key:
        return "bilibili"
    try:
        from crawler.middlewares import classify_site
        return classify_site(info.get("webpage_url") or url)
    except Exception:
        return "generic"


def _playlist_title(info: dict) -> str:
    for k in ("playlist_title", "playlist", "series", "collection_name"):
        v = info.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _item(info: dict, url: str, prefer_h264: bool = True, playlist: str = "", cfg: dict | None = None) -> dict:
    if not info:
        raise ValueError("没有解析到视频信息")
    title = (info.get("title") or info.get("id") or url or "").strip()
    ext_key = str(info.get("extractor_key") or info.get("extractor") or "").lower()
    music = is_music_url(info.get("webpage_url") or url) or ("netease" in ext_key) or ("qqmusic" in ext_key)
    return {
        "url": info.get("webpage_url") or info.get("url") or url,
        "data": {
            "title": title,
            "thumbnail": info.get("thumbnail") or "",
            "extractor": site_key(info, url),
            "duration": info.get("duration") or 0,
            "uploader": info.get("uploader") or info.get("channel") or info.get("creator") or "",
            "playlist": playlist or _playlist_title(info),
            "qualities": _quality_options(info, prefer_h264, music),
            "id": info.get("id") or "",
            "kind": "music" if music else "video",
            "artist": (info.get("artist") or info.get("creator") or info.get("uploader")
                       or info.get("uploader_id") or ""),
            "album": info.get("album") or "",
            "note": music_note(info.get("webpage_url") or url, cfg),
        },
    }


def music_note(url: str, cfg: dict | None = None) -> str:
    """音乐站没登录 cookie 时提示「只能下试听片段」。"""
    if not is_music_url(url):
        return ""
    cfg = cfg or {}
    if _cookie_file(cfg) or cfg.get("cookies_browser"):
        return ""
    low = (url or "").lower()
    if "163.com" in low or "126.net" in low:
        return "未登录网易云：VIP 曲目只能下到试听片段"
    if "qq.com" in low:
        return "QQ 音乐未登录：VIP 曲目可能只有片段"
    return ""


# --------------------------------------------------------------------------- 平台补丁
_BILI_PATCHED = False


def _url_host(u: str) -> str:
    try:
        return (urllib.parse.urlparse(u).hostname or "").lower()
    except Exception:
        return ""


def _is_pcdn(u: str) -> bool:
    """B站官方 CDN 判定；除此之外（mcdn/szbdyd/随机边缘域名:8082）视为 PCDN。"""
    h = _url_host(u)
    if not h:
        return False
    if h == "bilivideo.com" or h.endswith(".bilivideo.com"):
        return False
    if h.endswith(".akamaized.net"):
        return False
    return True


def _stream_urls(st: dict) -> list[str]:
    urls: list[str] = []
    for k in ("baseUrl", "base_url", "url"):
        v = st.get(k)
        if isinstance(v, str) and v.startswith("http"):
            urls.append(v)
    for k in ("backup_url", "backupUrl", "backup_urls"):
        v = st.get(k)
        if isinstance(v, list):
            urls.extend([x for x in v if isinstance(x, str) and x.startswith("http")])
        elif isinstance(v, str) and v.startswith("http"):
            urls.append(v)
    return urls


def _official_stream_url(st: dict) -> str:
    urls = _stream_urls(st)
    for u in urls:
        if not _is_pcdn(u):
            return u
    return urls[0] if urls else ""


def _rewrite_play_info(play_info) -> None:
    if not isinstance(play_info, dict):
        return
    dash = play_info.get("dash")
    if isinstance(dash, dict):
        for key in ("video", "audio"):
            for st in dash.get(key) or []:
                if isinstance(st, dict):
                    u = _official_stream_url(st)
                    if u:
                        st["baseUrl"] = u
                        st["base_url"] = u
        for key in ("dolby", "flac"):
            blk = dash.get(key)
            if isinstance(blk, dict):
                for st in blk.get("audio") or []:
                    if isinstance(st, dict):
                        u = _official_stream_url(st)
                        if u:
                            st["baseUrl"] = u
    durl = play_info.get("durl")
    if isinstance(durl, list):
        for seg in durl:
            if isinstance(seg, dict):
                u = _official_stream_url(seg)
                if u:
                    seg["url"] = u


def _demote_pcdn(info) -> None:
    if not isinstance(info, dict):
        return
    u = info.get("url") or ""
    if isinstance(u, str) and u and _is_pcdn(u):
        try:
            info["preference"] = float(info.get("preference") or 0) - 100.0
        except Exception:
            info["preference"] = -100.0
    entries = info.get("formats")
    if isinstance(entries, list):
        for f in entries:
            _demote_pcdn(f)


def _deprioritize_pcdn(info):
    if isinstance(info, dict):
        _demote_pcdn(info)
        entries = info.get("entries")
        if isinstance(entries, list):
            for e in entries:
                _deprioritize_pcdn(e)
    return info


def ensure_bilibili_patch() -> bool:
    """把 B站播放地址改写到官方 CDN，并把残余 PCDN 格式降权。"""
    global _BILI_PATCHED
    if _BILI_PATCHED:
        return True
    try:
        from yt_dlp.extractor import bilibili as bili
    except Exception as e:
        log(f"B站补丁跳过：{e}")
        return False

    base = getattr(bili, "BilibiliBaseIE", None)
    if base is not None:
        orig = base.__dict__.get("extract_formats")
        if callable(orig) and not getattr(orig, "_vg_wrapped", False):
            def extract_formats(self, play_info, *a, **kw):
                try:
                    _rewrite_play_info(play_info)
                except Exception:
                    pass
                return orig(self, play_info, *a, **kw)
            extract_formats._vg_wrapped = True
            base.extract_formats = extract_formats

    def make_wrapper(fn):
        def _real_extract(self, url, *a, **kw):
            info = fn(self, url, *a, **kw)
            return _deprioritize_pcdn(info)
        _real_extract._vg_wrapped = True
        return _real_extract

    for name in dir(bili):
        if not name.endswith("IE"):
            continue
        obj = getattr(bili, name, None)
        if not isinstance(obj, type):
            continue
        fn = obj.__dict__.get("_real_extract")
        if callable(fn) and not getattr(fn, "_vg_wrapped", False):
            obj._real_extract = make_wrapper(fn)
    _BILI_PATCHED = True
    log("B站 PCDN 补丁已启用")
    return True


# --------------------------------------------------------------------------- 解析
_PLAYLIST_HINTS = ("/list/", "list=", "favlist", "medialist", "playdetail", "collectiondetail",
                   "seriesdetail", "/lists", "sid=", "space.bilibili.com", "/channel/", "/@",
                   "/user/", "/playlist", "playlist?list=",
                   # 音乐站点的歌单/榜单/专辑
                   "/toplist/", "albumdetail", "/songlist", "djradio", "/singer/", "/album/")


def _is_playlist_url(u: str) -> bool:
    low = (u or "").lower()
    if "youtube.com/playlist" in low or "list=" in low and "youtube" in low:
        return True
    return any(h in low for h in _PLAYLIST_HINTS)


_PARSE_CACHE: dict[str, tuple[float, dict]] = {}


MUSIC_SHORT_HOSTS = ("163cn.tv", "163cn.cn", "c6.y.qq.com", "c.y.qq.com")


def normalize_url(url: str) -> str:
    """把音乐 App 的分享链接还原成可解析的页面链接。

    - 163cn.tv / 163cn.cn 短链：跟随一次重定向
    - music.163.com/share/{song,album,playlist}?id=  → /{kind}?id=
    - music.163.com/#/song?id=                      → /song?id=
    - y.music.163.com/m/song?id=                    → music.163.com/song?id=
    """
    u = (url or "").strip()
    if not u:
        return u
    try:
        parts = urlsplit(u)
    except Exception:
        return u
    host = (parts.netloc or "").lower()
    if host in MUSIC_SHORT_HOSTS or host.endswith(".163cn.tv"):
        try:
            req = urllib.request.Request(u, method="HEAD", headers={"User-Agent": UA_STRING})
            with urllib.request.urlopen(req, timeout=8) as r:
                u = r.geturl() or u
            parts = urlsplit(u)
            host = (parts.netloc or "").lower()
        except Exception:
            return u
    if not host.endswith("music.163.com"):
        return u

    path = parts.path or "/"
    frag = parts.fragment or ""
    sid = (parse_qs(parts.query or "").get("id") or [""])[0]
    kind = ""
    # 形如 #/song?id=123 的分享页：参数在 fragment 里
    if frag:
        m2 = re.match(r"^/?(song|album|playlist)\?id=(\d+)", frag)
        if m2:
            kind = m2.group(1)
            sid = sid or m2.group(2)
    if not kind:
        m = re.match(r"^/(?:share/|m/)?(song|album|playlist)/?$", path)
        if m:
            kind = m.group(1)
    if not kind and path in ("", "/") and sid:
        kind = "song"
    if kind and sid:
        return f"https://music.163.com/{kind}?id={sid}"
    return u

def parse_one(url: str, cfg: dict | None = None, *, allow_playlist: bool = True) -> dict:
    """解析单个 URL，返回前端需要的 item 结构。"""
    cfg = cfg or load_config()
    ensure_bilibili_patch()
    url = normalize_url(url)
    ttl = int(cfg.get("parse_cache_ttl") or 600)
    hit = _PARSE_CACHE.get(url)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]

    import yt_dlp

    from crawler.middlewares import classify_site
    site = classify_site(url)
    if site == "douyin":
        import douyin
        info = douyin.resolve(url, cfg)
        item = _item(info, url, cfg.get("prefer_h264", True), cfg=cfg)
        _PARSE_CACHE[url] = (time.time(), item)
        return item

    opts = dict(base_opts(cfg, url))
    opts.update({"skip_download": True, "extract_flat": False})
    if not allow_playlist:
        opts["noplaylist"] = True
    if _is_playlist_url(url):
        opts["extract_flat"] = "in_playlist"
        opts["playlistend"] = 200
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        if is_music_url(url):
            raise ValueError(
                f"这条音乐链接解析失败（{type(exc).__name__}）。"
                "分享短链/分享页可能已失效，请到网页版歌曲页复制形如 "
                f"https://music.163.com/song?id=数字 的链接后重试。原文：{str(exc)[:160]}"
            ) from exc
        raise
    if info is None:
        raise ValueError("解析失败：没有返回视频信息（可能需要登录或 Cookie）")
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        items: list[dict] = []
        for e in entries[:100]:
            try:
                if not e.get("url"):
                    continue
                items.append(_item(e, e.get("url") or url, cfg.get("prefer_h264", True), cfg=cfg,
                                   playlist=info.get("title") or ""))
            except Exception:
                continue
        if not items:
            raise ValueError("合集里没有可下载的条目")
        # 合集条目缺 formats 时，补一次真实解析（最多前 10 条）
        if items and not (items[0]["data"].get("qualities") or [{}])[0].get("size"):
            for i, it in enumerate(items[:10]):
                try:
                    full = parse_one(it["url"], cfg, allow_playlist=False)
                    full["data"]["playlist"] = info.get("title") or ""
                    items[i] = full
                except Exception:
                    pass
        item = {"url": info.get("webpage_url") or url,
                "data": {"title": info.get("title") or "合集",
                         "thumbnail": info.get("thumbnail") or items[0]["data"].get("thumbnail") or "",
                         "extractor": site_key(info, url),
                         "duration": 0, "uploader": info.get("uploader") or "",
                         "playlist": info.get("title") or "",
                         "qualities": [{"value": "best", "label": "最高画质", "desc": "按条目自动", "size": 0}],
                         "id": info.get("id") or ""},
                "entries": items}
        _PARSE_CACHE[url] = (time.time(), item)
        return item

    item = _item(info, url, cfg.get("prefer_h264", True), cfg=cfg)
    _PARSE_CACHE[url] = (time.time(), item)
    return item


URL_RE = re.compile(r"https?://[^\s<>\"'）)\]】，。、]+", re.I)


def extract_urls(text: str) -> list[str]:
    text = text or ""
    found = URL_RE.findall(text)
    # 结尾标点清理
    cleaned = []
    for u in found:
        u = u.rstrip(".,;:!?)]}\"'")
        if u and u not in cleaned:
            cleaned.append(u)
    return cleaned


def parse_text(text: str, cfg: dict | None = None) -> dict:
    """解析粘贴的文本（可含多条链接 / 分享文案），返回 items + errors。"""
    cfg = cfg or load_config()
    urls = extract_urls(text)[:20]
    items: list[dict] = []
    errors: list[dict] = []
    if not urls:
        return {"items": [], "errors": [{"url": "", "message": "没有识别到链接，请粘贴以 http 开头的视频地址"}]}
    for u in urls:
        try:
            item = parse_one(u, cfg)
            if item.get("entries"):
                items.extend([e for e in item["entries"] if e and e.get("url")])
            else:
                items.append(item)
        except Exception as e:
            msg = str(e)
            msg = re.sub(r"^ERROR:\s*", "", msg)
            low = msg.lower()
            hint = ""
            pxy = str(cfg.get("proxy") or "")
            if ("proxyerror" in low or "cannot connect to proxy" in low or "tunnel connection failed" in low
                    or (pxy and any(k in msg for k in ("10061", "拒绝", "refused", "TransportError",
                                                       "Unable to download API page", "代理")))):
                hint = (f"【代理连不上：{pxy or '设置的代理'} 没在运行。去「下载设置 → 代理」清空，"
                        f"或先启动代理软件再试】 ")
            elif "registered users" in low or ("login" in low and "cookie" in low):
                hint = "【需要登录：右侧 Cookie 设置 → 登录后重试】 "
            elif "geo restriction" in low or "available in china" in low:
                hint = "【该曲目有地区/版权限制，换曲目或配代理】 "
            elif "no media links" in low:
                hint = "【没有可用音源，可能是版权限制】 "
            elif "timed out" in low or "timeout" in low:
                hint = "【连接超时：网络或代理不稳定，重试或清空代理】 "
            msg = hint + msg
            errors.append({"url": u, "message": msg[:300]})
            log(f"解析失败 {u} → {msg[:200]}")
    # 去掉合集占位条目（entries 已展开）
    items = [i for i in items if not i.get("entries")]
    # 标记已下载
    try:
        from crawler.middlewares import normalize_url
        from crawler.db import Store
        store = Store(str(DB_PATH))
        done = store.downloaded_norms()
        for i in items:
            i["downloaded"] = normalize_url(i.get("url") or "") in done
        store.close()
    except Exception:
        pass
    return {"items": items, "errors": errors}


# --------------------------------------------------------------------------- 自检
def self_check() -> dict:
    ff = ffmpeg_path()
    edge = edge_path()
    cfg = load_config()
    cookie_file = _cookie_file(cfg)
    cookies_ok, cookies_count = False, 0
    if cookie_file:
        try:
            n = 0
            with open(cookie_file, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.strip() and not line.startswith("#"):
                        n += 1
            cookies_count = n
            cookies_ok = n > 0
        except Exception:
            pass
    free_gb = 0.0
    try:
        free_gb = round(shutil.disk_usage(cfg["download_dir"]).free / (1024 ** 3), 1)
    except Exception:
        pass
    return {
        "version": VERSION,
        "yt_dlp": ytdlp_version(),
        "ffmpeg_ok": bool(ff),
        "ffmpeg": ff or "未找到",
        "edge_ok": bool(edge),
        "edge": edge or "未找到（抖音需要）",
        "aria2": aria2_path() or "",
        "cookies_ok": cookies_ok,
        "cookies_count": cookies_count,
        "free_gb": free_gb,
        "data_dir": str(DATA_DIR),
    }


# --------------------------------------------------------------------------- 剪贴板
def clipboard_text() -> str:
    try:
        CF_UNICODETEXT = 13
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        if not user32.OpenClipboard(None):
            return ""
        try:
            h = user32.GetClipboardData(CF_UNICODETEXT)
            if not h:
                return ""
            ptr = kernel32.GlobalLock(h)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(h)
        finally:
            user32.CloseClipboard()
    except Exception:
        return ""


# --------------------------------------------------------------------------- 在线更新
def _runtime_site() -> Path:
    d = RUNTIME_DIR / "site"
    d.mkdir(parents=True, exist_ok=True)
    return d


def activate_runtime_site() -> None:
    """把运行时 site 目录放到 sys.path 前面，实现 yt-dlp 热更新。"""
    try:
        site = _runtime_site()
        if site.exists() and str(site) not in sys.path:
            sys.path.insert(0, str(site))
    except Exception:
        pass


activate_runtime_site()


def check_ytdlp_update() -> dict:
    cur = ytdlp_version()
    try:
        req = urllib.request.Request("https://pypi.org/pypi/yt-dlp/json",
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        latest = data["info"]["version"]
        return {"ok": True, "current": cur, "latest": latest,
                "update": _vtuple(latest) > _vtuple(cur)}
    except Exception as e:
        return {"ok": False, "error": f"检查失败：{e}", "current": cur, "latest": cur, "update": False}


def _vtuple(v: str) -> tuple:
    parts = re.findall(r"\d+", str(v) or "")
    return tuple(int(x) for x in parts[:4]) if parts else (0,)


def install_ytdlp_update() -> dict:
    """从 PyPI 下载 wheel 解压到 runtime/site。"""
    chk = check_ytdlp_update()
    if not chk.get("ok"):
        return chk
    latest = chk["latest"]
    try:
        import io
        import zipfile
        req = urllib.request.Request(f"https://pypi.org/pypi/yt-dlp/{latest}/json",
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            meta = json.loads(r.read().decode("utf-8", "replace"))
        url = ""
        for f in meta.get("urls") or []:
            if str(f.get("filename", "")).endswith(".whl"):
                url = f.get("url") or ""
                break
        if not url:
            return {"ok": False, "error": "PyPI 上没有找到 wheel 包"}
        buf = io.BytesIO()
        with urllib.request.urlopen(url, timeout=120) as r:
            buf.write(r.read())
        site = _runtime_site()
        n = 0
        with zipfile.ZipFile(buf) as z:
            for info in z.infolist():
                name = info.filename
                if not name.startswith("yt_dlp/"):
                    continue
                dst = site / name
                dst.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, open(dst, "wb") as out:
                    out.write(src.read())
                n += 1
        log(f"yt-dlp 已更新到 {latest}（{n} 个文件）")
        return {"ok": True, "version": latest, "files": n, "path": str(site)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def install_aria2(mirror: str = "") -> dict:
    """下载 aria2c.exe 到数据目录 bin\\（不落地到程序目录，桌面保持干净）。"""
    try:
        url = ""
        try:
            api = "https://api.github.com/repos/aria2/aria2/releases/latest"
            req = urllib.request.Request(api, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            for asset in data.get("assets") or []:
                name = str(asset.get("name") or "")
                if "win" in name.lower() and name.lower().endswith(".zip"):
                    url = asset.get("browser_download_url") or ""
                    break
        except Exception as e:
            log(f"查询 aria2 最新版失败（改用固定地址）：{e}")
        if not url:
            # API 限流 / 无网时的兜底：1.37.0 官方 Windows 64 位构建
            url = ("https://github.com/aria2/aria2/releases/download/"
                   "release-1.37.0/aria2-1.37.0-win-64bit-build1.zip")
        import io
        import zipfile
        buf = io.BytesIO()
        last_err = ""
        for u in update_candidates(url, mirror):
            try:
                with urllib.request.urlopen(u, timeout=180) as r:
                    buf = io.BytesIO(r.read())
                break
            except Exception as e:
                last_err = str(e)
                log(f"aria2 下载失败（{u[:48]}…）：{e}")
        if not buf.getbuffer().nbytes:
            return {"ok": False, "error": "下载失败：" + (last_err or "无可用镜像")}
        target = DATA_DIR / "bin" / "aria2c.exe"
        target.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(buf) as z:
            for info in z.infolist():
                if info.filename.endswith("aria2c.exe"):
                    with z.open(info) as src, open(target, "wb") as out:
                        out.write(src.read())
                    break
        if not target.exists():
            return {"ok": False, "error": "压缩包里没有 aria2c.exe"}
        save_config({"aria2_path": str(target), "aria2_enabled": True})
        return {"ok": True, "path": str(target), "version": aria2_version()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def aria2_status() -> dict:
    exe = aria2_path()
    conf = aria2_conf_path()
    return {
        "installed": bool(exe), "path": exe, "version": aria2_version() if exe else "",
        "conf": str(conf), "conf_exists": conf.exists(),
        "enabled": bool(load_config().get("aria2_enabled")),
    }


# ---------------------------------------------------------------- 应用自更新
GITHUB_REPO = "Anthony0815/video-grabber"
RELEASES_LATEST = "https://api.github.com/repos/%s/releases/latest" % GITHUB_REPO
UPDATE_ASSET = "VideoGrabber.exe"
UPDATE_PAGE = "https://github.com/%s/releases/latest" % GITHUB_REPO
_UPDATE_CACHE: dict = {"t": 0.0, "data": None}

UPDATE_PS1 = r"""$ErrorActionPreference = 'SilentlyContinue'
Start-Sleep -Seconds 2
$target = '@TARGET@'
$new = '@NEW@'
$log = Join-Path $PSScriptRoot 'update.log'
"[$(Get-Date -Format s)] waiting for old process" | Out-File -FilePath $log -Encoding utf8 -Append
for ($i = 0; $i -lt 120; $i++) {
    try {
        $fs = [System.IO.File]::Open($target, 'Open', 'ReadWrite', 'None')
        $fs.Close()
        break
    } catch { Start-Sleep -Milliseconds 500 }
}
try {
    Copy-Item -LiteralPath $new -Destination $target -Force -ErrorAction Stop
    "[$(Get-Date -Format s)] replaced, starting new build" | Out-File -FilePath $log -Encoding utf8 -Append
    Start-Process -FilePath $target
} catch {
    "[$(Get-Date -Format s)] replace failed: $($_.Exception.Message)" | Out-File -FilePath $log -Encoding utf8 -Append
}
Remove-Item -LiteralPath $new -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
"""


def _human_bytes(n: float) -> str:
    step = 1024.0
    v = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if v < step or unit == "GB":
            return ("%.1f %s" % (v, unit)) if unit != "B" else ("%d B" % int(v))
        v /= step
    return "%.1f GB" % v


UPDATE_MIRRORS = ("https://gh-proxy.com/", "https://ghfast.top/", "https://ghproxy.net/")
_UPDATE_LOCK = threading.Lock()
_UPDATE_STATE = {"state": "idle", "source": "", "progress": 0, "total": 0,
                 "message": "", "error": "", "version": ""}


def update_state() -> dict:
    with _UPDATE_LOCK:
        return dict(_UPDATE_STATE)


def _set_update_state(**kw) -> None:
    with _UPDATE_LOCK:
        _UPDATE_STATE.update(kw)


def _join_mirror(prefix: str, url: str) -> str:
    p = (prefix or "").strip()
    if not p:
        return url
    if url.lower().startswith(p.lower()):
        return url
    return p.rstrip("/") + "/" + url


def update_candidates(asset_url: str, cfg: dict | None = None) -> list[str]:
    """直连优先，其次用户自定义镜像，最后内置公共镜像。"""
    cfg = cfg or load_config()
    out: list[str] = []
    for cand in [asset_url, _join_mirror(cfg.get("update_mirror") or "", asset_url)] + \
                [_join_mirror(m, asset_url) for m in UPDATE_MIRRORS]:
        if cand and cand not in out:
            out.append(cand)
    return out


def _probe_source(url: str, want: int = 400000, timeout: int = 10) -> float:
    """取前 400KB 测速，返回字节/秒；不可用返回 0。"""
    t0 = time.time()
    got = 0
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Accept": "*/*", "Range": "bytes=0-%d" % (want - 1)})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            while got < want:
                chunk = r.read(64 * 1024)
                if not chunk:
                    break
                got += len(chunk)
                if time.time() - t0 > timeout:
                    break
    except Exception as e:
        log(f"更新源测速失败 {url[:60]} → {e}")
        return 0.0
    dt = max(time.time() - t0, 0.001)
    return (got / dt) if got > 65535 else 0.0


def _download_resumable(url: str, dest: Path, expected: int = 0,
                        tries: int = 3, min_speed: int = 200000) -> tuple:
    """断点续传下载；太慢会主动放弃换源。失败返回 (False, 已下载字节, 错误)。"""
    last_err = ""
    for attempt in range(1, tries + 1):
        have = dest.stat().st_size if dest.exists() else 0
        if expected and have >= expected - 4096:
            return True, have, ""
        headers = {"User-Agent": UA, "Accept": "*/*"}
        if have:
            headers["Range"] = "bytes=%d-" % have
        try:
            req = urllib.request.Request(url, headers=headers)
            started = time.time()
            win_t, win_b = started, have
            with urllib.request.urlopen(req, timeout=30) as r:
                length = int(r.headers.get("Content-Length") or 0)
                partial = (getattr(r, "status", 200) == 206)
                if not partial:
                    have = 0
                    length = length or expected
                total = length if length else expected
                mode = "ab" if have else "wb"
                last_log = 0.0
                with open(dest, mode) as f:
                    while True:
                        chunk = r.read(256 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        have += len(chunk)
                        _set_update_state(progress=have, total=total or have)
                        now = time.time()
                        if now - last_log > 3:
                            last_log = now
                            pct = ("%.0f%%" % (have * 100.0 / total)) if total else ""
                            log("更新下载中 %s / %s %s" % (_human_bytes(have), _human_bytes(total), pct))
                        if expected and have >= expected:
                            break
                        # 速度过低（被限速/黑洞）就放弃，交给下一个源续传
                        if now - win_t > 12:
                            speed = (have - win_b) / max(now - win_t, 0.001)
                            if speed < min_speed and now - started > 20:
                                raise IOError("下载过慢（%.0f KB/s），换源" % (speed / 1024.0))
                            win_t, win_b = now, have
                        if now - started > 900:
                            raise IOError("下载超时（15 分钟）")
            if expected and abs(have - expected) > 4096:
                raise IOError("中断于 %s/%s" % (_human_bytes(have), _human_bytes(expected)))
            if have < 1024:
                raise IOError("返回内容为空")
            return True, have, ""
        except Exception as e:
            last_err = str(e)
            log("更新下载失败（第 %d/%d 次，%s）：%s" % (attempt, tries, url[:60], last_err))
            time.sleep(min(2.0 * attempt, 6))
    return False, (dest.stat().st_size if dest.exists() else 0), last_err


def _ver_tuple(v: str) -> tuple:
    out = []
    for part in re.split(r"[.\-_+]", str(v or "0").lstrip("vV")):
        digits = re.sub(r"\D", "", part)
        out.append(int(digits) if digits else 0)
    while len(out) < 3:
        out.append(0)
    return tuple(out)


def _gh_json(url: str, timeout: float = 12) -> dict:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _update_error_text(e: Exception) -> str:
    s = str(e)
    low = s.lower()
    if "403" in s or "rate limit" in low:
        return "GitHub 接口限流了（每小时 60 次），等一会儿再试，或直接去发布页下载"
    if "404" in s:
        return "仓库还没有发布版本"
    if "timed out" in low or "timeout" in low:
        return "连接 GitHub 超时，检查网络或代理后再试"
    if "resolve" in low or "getaddrinfo" in low or "10054" in s or "10053" in s:
        return "连不上 GitHub（解析失败或连接被重置），开代理后再试"
    return "检查更新失败：%s" % s


def check_app_update(force: bool = False) -> dict:
    """查询 GitHub 最新 release，与本地 VERSION 对比。"""
    now = time.time()
    if not force and _UPDATE_CACHE["data"] and now - _UPDATE_CACHE["t"] < 120:
        return _UPDATE_CACHE["data"]
    res = {
        "ok": False, "current": VERSION, "latest": "", "has_update": False,
        "url": UPDATE_PAGE, "notes": "", "size": 0, "asset_url": "",
        "published": "", "error": "", "repo": GITHUB_REPO,
    }
    try:
        data = _gh_json(RELEASES_LATEST)
        latest = str(data.get("tag_name") or "").lstrip("vV")
        res["latest"] = latest
        res["notes"] = (data.get("body") or "").strip()
        res["published"] = data.get("published_at") or ""
        res["url"] = data.get("html_url") or UPDATE_PAGE
        for a in data.get("assets") or []:
            if str(a.get("name") or "").lower() == UPDATE_ASSET.lower():
                res["asset_url"] = a.get("browser_download_url") or ""
                res["size"] = int(a.get("size") or 0)
                break
        res["ok"] = bool(latest)
        res["has_update"] = res["ok"] and _ver_tuple(latest) > _ver_tuple(VERSION)
    except Exception as e:
        res["error"] = _update_error_text(e)
    if res["ok"]:
        _UPDATE_CACHE.update({"t": now, "data": res})
    return res


def install_app_update(asset_url: str = "", expect_size: int = 0, force: bool = False) -> dict:
    """后台线程下载新版 exe，完成后由 PowerShell 脚本覆盖并重启。"""
    if not getattr(sys, "frozen", False):
        return {"ok": False, "error": "源码运行模式不支持自更新，请 git pull 后重跑"}
    if update_state().get("state") in ("probing", "downloading", "installing"):
        return {"ok": False, "error": "更新已经在进行中，请稍等"}
    info = check_app_update(force=True)
    if not force and not info.get("has_update"):
        if not info.get("ok"):
            return {"ok": False, "error": info.get("error") or "检查更新失败"}
        return {"ok": False, "error": "已经是最新版本 v%s" % info.get("current")}
    url = asset_url or info.get("asset_url") or ""
    if not url:
        return {"ok": False, "error": "这个版本没有附带自更新文件，请到发布页手动下载", "url": info.get("url")}
    _set_update_state(state="probing", source="", progress=0, total=int(expect_size or info.get("size") or 0),
                      message="正在测速选择下载源…", error="", version=info.get("latest") or "")
    threading.Thread(target=_apply_update_job, args=(url, int(expect_size or info.get("size") or 0),
                                                     info.get("latest") or ""), daemon=True).start()
    return {"ok": True, "started": True, "version": info.get("latest") or "",
            "message": "正在更新到 v%s" % (info.get("latest") or "")}


def _wait_service(port: int, exclude_pid: int = 0, timeout: float = 25) -> bool:
    """等新进程把 HTTP 服务拉起来（必须是另一个 pid）。"""
    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/api/status"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if getattr(r, "status", 200) == 200:
                    data = json.loads(r.read().decode("utf-8", "replace") or "{}")
                    pid = int(data.get("pid") or 0)
                    if not exclude_pid or pid != exclude_pid:
                        return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def _self_replace(target: Path, new: Path) -> bool:
    """运行中替换自身 exe：旧文件改名腾位 → 拷新文件 → 拉起新进程。"""
    old = target.with_name(target.stem + ".old.exe")
    try:
        old.unlink(missing_ok=True)
    except Exception:
        pass
    try:
        os.replace(target, old)
    except Exception as e:
        log(f"改名旧程序失败：{e}")
        return False
    try:
        shutil.copy2(new, target)
    except Exception as e:
        log(f"写入新程序失败：{e}")
        try:
            os.replace(old, target)
        except Exception:
            pass
        return False
    args = [a for a in sys.argv[1:] if a]
    env = {k: v for k, v in os.environ.items()
           if k != "_MEIPASS2" and not k.startswith("_PYI") and k != "_MEIPASS"}
    # 用批处理做延迟重启：先等 4 秒（本进程在此期间退出并释放端口），再拉起新程序。
    # 批处理内容直接写文件，避免 cmd /c 命令行里引号嵌套导致 start 解析失败。
    bat = new.parent / "relaunch.cmd"
    lines = [
        "@echo off",
        "ping -n 5 127.0.0.1 >nul",
        'cd /d "%s"' % target.parent,
        'start "" "%s" %s' % (target, " ".join(args)),
        'del "%%~f0"',
    ]
    try:
        bat.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    except Exception as e:
        log(f"写重启脚本失败：{e}")
        return False
    try:
        subprocess.Popen(["cmd", "/c", str(bat)], cwd=str(bat.parent), env=env,
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) |
                         getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True)
    except Exception as e:
        log(f"拉起重启助手失败：{e}")
        return False
    log("已安排延迟重启（约 4 秒），本进程即将退出")
    return True


def cleanup_update_leftovers() -> None:
    """启动时清理上次自更新留下的旧 exe 与临时目录（旧 exe 可能仍被占用，后台重试）。"""
    def _clean():
        for _ in range(30):
            left = []
            try:
                left = list(APP_DIR.glob("*.old.exe"))
            except Exception:
                pass
            pending = [p for p in list(_PENDING_RM) if p.exists()]
            if not left and not pending:
                break
            for p in left:
                try:
                    p.unlink()
                    log(f"清理旧版本文件 {p.name}")
                except Exception:
                    pass
            for p in pending:
                if _rm(p):
                    log(f"清理遗留目录 {p.name}")
            time.sleep(2)
        _PENDING_RM.clear()

    try:
        upd = APP_DIR / "update"
        if upd.is_dir():
            for p in upd.iterdir():
                try:
                    p.unlink()
                except Exception:
                    pass
        if list(APP_DIR.glob("*.old.exe")) or [p for p in _PENDING_RM if p.exists()]:
            threading.Thread(target=_clean, daemon=True).start()
    except Exception:
        pass


def _apply_update_job(url: str, expect_size: int, version: str) -> None:
    """测速选源 → 续传下载 → 校验 → 启脚本替换。"""
    target = Path(sys.executable)
    upd = APP_DIR / "update"
    upd.mkdir(parents=True, exist_ok=True)
    new = upd / "VideoGrabber-new.exe"
    try:
        new.unlink(missing_ok=True)
    except Exception:
        pass
    try:
        cands = update_candidates(url)
        speeds = []
        for cand in cands:
            sp = _probe_source(cand)
            log(f"更新源测速 {cand.split('/')[2]} → {sp / 1024.0:.0f} KB/s")
            if sp > 0:
                speeds.append((sp, cand))
        if not speeds:
            _set_update_state(state="error", message="",
                              error="所有下载源都连不上（直连和镜像均失败），请开代理后重试")
            return
        speeds.sort(reverse=True)
        _set_update_state(state="downloading", source=speeds[0][1].split("/")[2], message="正在下载更新…")
        ok, size, err = False, 0, ""
        for sp, cand in speeds:
            host = cand.split("/")[2]
            started = new.stat().st_size if new.exists() else 0
            log(f"从 {host} 下载（{sp / 1024.0:.0f} KB/s，已有 {_human_bytes(started)}）")
            _set_update_state(state="downloading", source=host,
                              message="正在从 %s 下载…" % host)
            ok, size, err = _download_resumable(cand, new, expect_size, tries=2)
            if ok:
                break
        if not ok:
            _set_update_state(state="error", message="", error="下载更新失败：%s" % err)
            return
        if expect_size and abs(size - expect_size) > 4096:
            _set_update_state(state="error", message="",
                              error="更新文件大小不符（%s / %s 字节）" % (size, expect_size))
            return
        with open(new, "rb") as f:
            if f.read(2) != b"MZ":
                _set_update_state(state="error", message="", error="下载到的不是有效的 exe")
                return
        if size < 15 * 1024 * 1024:
            _set_update_state(state="error", message="", error="更新文件偏小，可能被截断")
            return
        _set_update_state(state="installing", message="正在替换文件并重启…", progress=size, total=size)
        if not _self_replace(target, new):
            _set_update_state(state="error", message="",
                              error="替换程序文件失败（可能被杀软拦截），请手动下载新版本覆盖")
            return
        log("更新完成（%s），正在重启" % _human_bytes(size))
        _set_update_state(state="done", version=version)
        threading.Timer(1.2, lambda: os._exit(0)).start()
    except Exception as e:
        log(f"更新任务异常：{e}")
        _set_update_state(state="error", message="", error="更新失败：%s" % e)


# --------------------------------------------------------------------------- 打开/定位
def open_path(path: str) -> None:
    if not path:
        raise ValueError("路径为空")
    if os.path.isdir(path):
        os.startfile(path)  # noqa: S606
        return
    if os.path.exists(path):
        os.startfile(path)  # noqa: S606
        return
    raise FileNotFoundError(f"文件不存在：{path}")


def reveal_path(path: str) -> None:
    p = path
    if p and not os.path.isabs(p):
        cfg = load_config()
        cand = Path(cfg["download_dir"]) / p
        if cand.exists():
            p = str(cand)
    if not p or not os.path.exists(p):
        raise FileNotFoundError(f"文件不存在：{path}")
    if os.path.isdir(p):
        os.startfile(p)  # noqa: S606
        return
    subprocess.Popen(["explorer", "/select,", os.path.normpath(p)], close_fds=True)


def thumb_cache_path(url: str) -> Path:
    import hashlib
    h = hashlib.sha1(url.encode("utf-8", "replace")).hexdigest()[:24]
    return THUMB_DIR / f"{h}.img"


def _thumb_referer(url: str) -> str:
    h = (url or "").lower()
    if "hdslb.com" in h or "bilibili" in h:
        return "https://www.bilibili.com/"
    if "douyinpic" in h or "douyinvod" in h or "douyin" in h:
        return "https://www.douyin.com/"
    if "xhscdn" in h:
        return "https://www.xiaohongshu.com/"
    if "kuaishou" in h:
        return "https://www.kuaishou.com/"
    if "ytimg" in h or "googlevideo" in h:
        return "https://www.youtube.com/"
    if "sinaimg" in h or "weibo" in h:
        return "https://weibo.com/"
    return ""


def fetch_thumb(url: str) -> tuple[bytes, str]:
    """带磁盘缓存的封面抓取，失败返回空，不抛异常。"""
    if not url:
        return b"", ""
    p = thumb_cache_path(url)
    meta = p.with_suffix(".meta")
    if p.exists() and p.stat().st_size > 0:
        ctype = "image/jpeg"
        try:
            ctype = meta.read_text(encoding="utf-8-sig") or ctype
        except Exception:
            pass
        return p.read_bytes(), ctype
    headers = {"User-Agent": UA, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
    ref = _thumb_referer(url)
    if ref:
        headers["Referer"] = ref
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=12) as r:
                data = r.read(4 * 1024 * 1024)
                ctype = r.headers.get("Content-Type") or "image/jpeg"
            if data:
                try:
                    p.write_bytes(data)
                    meta.write_text(ctype, encoding="utf-8-sig")
                except Exception:
                    pass
                return data, ctype
        except Exception as e:
            log(f"封面抓取失败（{attempt + 1}/2）{url[:80]} → {e}")
    return b"", ""




# ---------------------------------------------------------------- 支持站点目录
SITE_GROUPS: list[dict] = [
    {"group": "短视频 / 社交", "items": [
        ("哔哩哔哩", "bilibili.com", "已适配：登录 / 选集 / 高码率"),
        ("抖音", "douyin.com", "需 Cookie：解析走内部接口"),
        ("快手", "kuaishou.com", ""),
        ("小红书", "xiaohongshu.com", "需 Cookie"),
        ("微博", "weibo.com", ""),
        ("西瓜视频", "ixigua.com", ""),
        ("好看视频", "haokan.baidu.com", ""),
        ("AcFun", "acfun.cn", ""),
        ("知乎", "zhihu.com", ""),
        ("TikTok", "tiktok.com", "海外网络"),
        ("Instagram", "instagram.com", "海外网络"),
        ("X / Twitter", "x.com", "海外网络"),
        ("Facebook", "facebook.com", "海外网络"),
        ("Reddit", "reddit.com", "海外网络"),
        ("Snapchat", "snapchat.com", "海外网络"),
    ]},
    {"group": "长视频平台", "items": [
        ("腾讯视频", "v.qq.com", "会员片需登录"),
        ("爱奇艺", "iqiyi.com", "会员片需登录"),
        ("优酷", "youku.com", "会员片需登录"),
        ("芒果 TV", "mgtv.com", "会员片需登录"),
        ("搜狐视频", "tv.sohu.com", ""),
        ("咪咕视频", "miguvideo.com", ""),
        ("哔哩哔哩番剧", "bilibili.com/bangumi", "需大会员"),
        ("YouTube", "youtube.com", "海外网络"),
        ("Vimeo", "vimeo.com", "海外网络"),
        ("Dailymotion", "dailymotion.com", "海外网络"),
        ("Twitch", "twitch.tv", "海外网络"),
        ("Niconico", "nicovideo.jp", "海外网络"),
    ]},
    {"group": "音乐", "items": [
        ("网易云音乐", "music.163.com", "已适配：登录 / 无损 / 封面"),
        ("QQ 音乐", "y.qq.com", "已适配：登录 / 无损 / 封面"),
        ("酷狗音乐", "kugou.com", ""),
        ("酷我音乐", "kuwo.cn", ""),
        ("咪咕音乐", "music.migu.cn", ""),
        ("汽水音乐", "qishui.douyin.com", "需 Cookie"),
        ("Bilibili 音频", "bilibili.com/audio", ""),
        ("SoundCloud", "soundcloud.com", "海外网络"),
        ("Bandcamp", "bandcamp.com", "海外网络"),
        ("Mixcloud", "mixcloud.com", "海外网络"),
        ("Audius", "audius.co", "海外网络"),
        ("Jamendo", "jamendo.com", "海外网络"),
    ]},
    {"group": "直播 / 其它", "items": [
        ("斗鱼", "douyu.com", ""),
        ("虎牙", "huya.com", ""),
        ("网易 CC", "cc.163.com", ""),
        ("Bilibili 直播", "live.bilibili.com", ""),
        ("NGA / 论坛附件", "bbs.nga.cn", ""),
        ("播客 RSS", "任意 RSS", "直接粘贴 feed 地址"),
        ("直链 / m3u8", "任意 http(s)", "m3u8 / mp4 直链"),
    ]},
]


def sites_payload() -> dict:
    total = 0
    ext = 0
    try:
        import yt_dlp.extractor as _ex
        total = len(_ex.gen_extractors())
    except Exception:
        total = 0
    try:
        from yt_dlp.extractor import list_extractors
        ext = len(list(list_extractors()))
    except Exception:
        ext = 0
    key = "_SITES_CACHE"
    cache = globals().get(key)
    if not cache or cache.get("total") != total:
        cache = {
            "groups": SITE_GROUPS,
            "total": total,
            "count": sum(len(g["items"]) for g in SITE_GROUPS),
            "version": VERSION,
        }
        globals()[key] = cache
    out = dict(cache)
    out["extractors"] = ext or total
    return out
