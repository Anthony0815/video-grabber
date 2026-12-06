"""打包脚本：生成单文件 exe 与 onedir 目录。

用法：
    python build_exe.py            # 只做单文件 VideoGrabber.exe
    python build_exe.py --onedir   # 只做目录版 dist/VideoGrabber/
    python build_exe.py --all      # 两个都做
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NAME = "VideoGrabber"
DIST = ROOT / "dist"
BUILD = ROOT / "build"


def _pyinstaller_args(onedir: bool) -> list[str]:
    args = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--name",
        NAME,
        "--add-data",
        f"{ROOT / 'templates'};templates",
        "--add-data",
        f"{ROOT / 'static'};static",
        "--collect-all",
        "yt_dlp",
        "--hidden-import",
        "waitress",
        "--hidden-import",
        "flask",
        "--hidden-import",
        "jinja2",
        "--hidden-import",
        "werkzeug",
        "--hidden-import",
        "websocket",
        "--hidden-import",
        "crawler.db",
        "--hidden-import",
        "crawler.frontier",
        "--hidden-import",
        "crawler.middlewares",
        "--hidden-import",
        "crawler.pipeline",
        "--hidden-import",
        "crawler.stats",
        "--hidden-import",
        "engine",
        "--hidden-import",
        "browser",
        "--hidden-import",
        "douyin",
        "--exclude-module",
        "imageio_ffmpeg",
        "--exclude-module",
        "PIL",
        "--noupx",
    ]
    icon = ROOT / "icon.ico"
    if icon.exists():
        args += ["--icon", str(icon)]
    ff = ROOT / "bin" / "ffmpeg.exe"
    if ff.exists():
        args += ["--add-binary", f"{ff};bin"]
    if onedir:
        args += ["--onedir"]
    else:
        # 不用 --runtime-tmpdir .：那会把 _MEIxxxx 解包目录丢到 exe 旁边（桌面），
        # 改用系统临时目录，程序退出自动删除，异常退出由启动时的 clean_stale_runtime() 兜底。
        args += ["--onefile"]
    args.append(str(ROOT / "app.py"))
    return args


def clean() -> None:
    for p in (BUILD, DIST):
        shutil.rmtree(p, ignore_errors=True)
    for p in ROOT.glob("*.spec"):
        p.unlink(missing_ok=True)
    for name in ("cache", "downloads", "login-profile", "app.log", "data.db",
                 "history.json", "tasks.json", "cookies.txt"):
        target = ROOT / name
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        else:
            target.unlink(missing_ok=True)
    for p in ROOT.glob("_MEI*"):
        shutil.rmtree(p, ignore_errors=True)


def build(onedir: bool) -> None:
    t0 = time.time()
    args = _pyinstaller_args(onedir)
    print("[build]", " ".join(args))
    rc = subprocess.call(args, cwd=str(ROOT))
    if rc != 0:
        raise SystemExit(f"PyInstaller 失败，退出码 {rc}")
    target = DIST / (NAME if onedir else f"{NAME}.exe")
    if not target.exists():
        raise SystemExit(f"没有生成 {target}")
    if onedir:
        total = sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
        print(f"[done] {target}\n       目录 {total / 1048576:.1f} MB  ({time.time() - t0:.0f}s)")
    else:
        print(f"[done] {target}\n       {target.stat().st_size / 1048576:.1f} MB  ({time.time() - t0:.0f}s)")


def main() -> None:
    modes = sys.argv[1:]
    if not modes:
        modes = ["onefile"]
    clean()
    if "onefile" in modes or "--all" in modes:
        build(onedir=False)
    if "--onedir" in modes or "--all" in modes:
        build(onedir=True)


if __name__ == "__main__":
    main()
