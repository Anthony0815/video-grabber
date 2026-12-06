"""把 dist 打成发布 zip：目录版 + 便携 exe + README。"""
from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

import core

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
VERSION = core.VERSION
PKG_NAME = f"视频下载器-v{VERSION.split('.')[0]}.{VERSION.split('.')[1]}-Windows"
RELEASE = ROOT / "release"
ZIP_OUT = ROOT / f"{PKG_NAME}.zip"

README = f"""视频下载器 v{VERSION}  (Crawler Engine)
=====================================

一、怎么用
1. 解压本压缩包到任意目录（路径别带乱码字符更稳）。
2. 双击 VideoGrabber-Portable.exe（单文件，启动慢 3~8 秒）
   或进入 VideoGrabber\\ 目录双击 VideoGrabber.exe（启动快）。
3. 浏览器自动打开 http://127.0.0.1:8765 —— 整个界面就是这个网页。
4. 粘贴视频链接（B站 / 抖音 / YouTube / 小红书 / 快手 / 微博 …），点「解析」。
5. 选清晰度，点「下载」。文件默认存到 下载\\VideoGrabber\\。

二、v5 新增（爬虫内核）
- 任务前沿（Frontier）：SQLite 持久化、URL 规范化去重、优先级插队、指数退避、租约回收。
- 中间件管线：UA 轮换 / Referer 补全 / 代理 / 域名令牌桶节流 / 自适应限速 / 熔断冷却。
- 会话池：复用已开的 Edge/Chrome 调试端口，不再每次重启浏览器。
- 下载后管线：ffmpeg 校验（时长/分辨率/编码）、历史去重、站点统计。
- 爬虫控制台：rpm、请求/成功率、平均延迟、去重命中、站点表（限速/并发/冷却）、事件流。
- 抖动修复：任务卡改为增量渲染，不再整表重建。

三、抖音说明
抖音网页需要签名（a_bogus），本程序用 Edge 打开真实页面截获官方接口数据，
首次请点左侧「抖音登录」扫码登录一次，成功率更高。需要本机有 Edge 或 Chrome。

四、常见问题
- Windows 提示「已保护你的电脑」→ 更多信息 → 仍要运行（未签名程序的正常提示）。
- 解析失败：先点「环境自检」看 yt-dlp / ffmpeg / 浏览器是否就绪。
- 想换下载目录 / 并发 / 限速：右侧「下载设置」，改完点「保存配置」。
- B站某些清晰度需要登录：在「Cookie」里选 Edge/Chrome，或导出 cookies.txt 填路径。

五、目录说明（按需保留）
config.json      配置文件
data.db          任务前沿 + 历史（SQLite）
app.log          运行日志
downloads/       默认下载目录（可改）
cache/thumbs/    封面缓存

版本 {VERSION} · yt-dlp {{ytdlp}}
"""


def main() -> None:
    if not DIST.exists():
        raise SystemExit("先运行 build_exe.py 生成 dist/")
    portable = DIST / "VideoGrabber.exe"
    onedir = DIST / "VideoGrabber"
    if not portable.exists() and not onedir.exists():
        raise SystemExit("dist/ 里没有可发布的产物")

    if RELEASE.exists():
        shutil.rmtree(RELEASE, ignore_errors=True)
    pkg = RELEASE / PKG_NAME
    pkg.mkdir(parents=True)

    if onedir.exists():
        shutil.copytree(onedir, pkg / "VideoGrabber")
    if portable.exists():
        shutil.copy2(portable, pkg / "VideoGrabber-Portable.exe")

    readme = README.replace("{ytdlp}", core.ytdlp_version())
    (pkg / "README.txt").write_text(readme, encoding="utf-8-sig")

    total = sum(f.stat().st_size for f in pkg.rglob("*") if f.is_file())
    if ZIP_OUT.exists():
        ZIP_OUT.unlink()
    with zipfile.ZipFile(ZIP_OUT, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in sorted(pkg.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(RELEASE).as_posix())
    with zipfile.ZipFile(ZIP_OUT) as z:
        bad = z.testzip()
    size = ZIP_OUT.stat().st_size
    print(f"[zip] {ZIP_OUT}")
    print(f"      {size / 1048576:.1f} MB · 原始 {total / 1048576:.1f} MB · testzip={bad}")


if __name__ == "__main__":
    main()
