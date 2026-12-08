<div align="center">

# 视频下载器 · Crawler Engine v5

**粘贴链接，一键保存视频 · 本地运行 · 不上传任何数据**

[![Release](https://img.shields.io/github/v/release/Anthony0815/video-grabber?color=6d5efc&label=release)](https://github.com/Anthony0815/video-grabber/releases/latest)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-3b82f6)](#-快速开始)
[![Python](https://img.shields.io/badge/python-3.10%2B-22c55e)](requirements.txt)
[![License](https://img.shields.io/badge/license-MIT-f59e0b)](LICENSE)

一个跑在本机的视频下载器：B站、抖音、YouTube、小红书、快手、微博、TikTok…… 1000+ 站点。
v5 把「一把梭直连下载」换成了正经的**爬虫内核**——任务前沿、中间件节流、下载后管线、统计控制台。

</div>

![主界面](docs/screen-v504.png)

---

## 目录

- [为什么是 v5](#为什么是-v5)
- [功能特性](#功能特性)
- [快速开始](#快速开始)
- [使用步骤](#使用步骤)
- [爬虫架构](#爬虫架构)
- [工程结构](#工程结构)
- [配置项](#配置项)
- [常见问题](#常见问题)
- [从源码构建](#从源码构建)
- [Roadmap](#roadmap)
- [免责声明](#免责声明)

---

## 为什么是 v5

之前几版的问题不是「下不动」，而是「一不小心就把目标站点当成 DDoS 在打」：并发无上限、失败无限重试、同一节点被墙了还在死磕、抖音的 `a_bogus` 签名永远签不对。

v5 参考了 Scrapy / Crawlee / Colly 的组织方式，把这些拆成可替换的层：

| 层 | 解决的问题 | 实现 |
|---|---|---|
| 任务前沿 Frontier | 重复入队、崩溃丢任务、没法插队 | SQLite 持久化 + URL 规范化去重 + 优先级 + 指数退避 + 租约回收 |
| 中间件 Middlewares | 被封 IP、被风控、把站点打挂 | UA 轮换 / Referer 补全 / 代理 / **域名令牌桶** / 自适应限速 / 熔断冷却 |
| 调度 Engine | 并发失控、进度丢失、暂停不了 | worker 池 + 实时进度落库 + 暂停/resume + 重试 |
| 管线 Pipeline | 下完是坏文件、重复入库 | ffmpeg 校验（时长/分辨率/编码/码率）+ 历史去重 + 站点统计 |
| 会话 Browser | 每次重启 Edge、登录态丢失 | CDP 复用已开浏览器调试端口，共享 profile |
| 统计 Stats | 出了问题只能猜 | rpm / 成功率 / P95 延迟 / 去重命中 / 事件流 |

---

## 功能特性

<table>
<tr><td width="50%" valign="top">

**下载**
- 1000+ 站点（yt-dlp 引擎），B站/抖音走专用解析
- **音乐下载**：网易云、QQ音乐、酷狗、酷我、咪咕（MP3 320 / M4A 256 / 原始音质，自动写标签 + 嵌封面）
- 清晰度按**码率**排序，而不是只看分辨率（1440P@1Mbps 未必强过 1080P@2Mbps）
- 优先 H.264（兼容剪辑软件/老播放器），可选 AV1/HEVC
- 合集/播放列表展开，最多 200 条
- 文件名带清晰度标记，不同档位不互相覆盖
- 字幕下载（中/英 → srt）
- aria2c 多线程加速（可选）
- 限速、分片并发、失败重试次数可调

</td><td width="50%" valign="top">

**体验**
- 单实例：重复双击不会起一堆进程抢浏览器
- 任务卡增量渲染，**不再每 0.9 秒闪一下**
- 三态主题（深/浅/跟随系统）
- 命令面板 `Ctrl + K`
- 剪贴板监听：复制链接自动识别
- 拖拽 txt 批量导入
- 历史搜索 / 站点筛选 / 导出 CSV
- 浏览器通知、完成后自动打开
- 手机浏览器同样可用（响应式）

</td></tr>
</table>

**爬虫控制台**：实时请求速率、成功率、平均延迟、去重拦截、站点表（并发/延迟/冷却）、事件流、中间件与管线链路。

![爬虫控制台](docs/screen-crawler.png)

---

## 检查更新 / 自动升级

程序是**直连本仓库**的 Releases 接口检查版本的，不需要账号。

- 点「工具箱 → 检查更新」：请求 `https://api.github.com/repos/Anthony0815/video-grabber/releases/latest`，与内置版本号比对。
- 有新版：弹出「发现新版本 vX.Y.Z（当前 vA.B.C）」→ 点「立即更新」→ 后台按**多源竞速**下载 `VideoGrabber.exe`：
  1. 先对每个源发 `Range: bytes=0-400000` 测速（直连 + 镜像并行）；
  2. 挑最快的源，**支持断点续传**（12 秒内低于 200 KB/s 自动换源，最多 900 秒）；
  3. 校验文件大小 ±4 KB、`MZ` 头、≥15 MB；
  4. 旧 exe 改名 `VideoGrabber.old.exe` 腾位 → 拷新 exe → 写批处理延迟 4 秒重启（给旧进程释放端口的时间）→ 本进程退出 → 新进程接管，下次启动自动删掉 `.old.exe`。
- **国内网络专用**：默认自带三个 GitHub 加速镜像（`gh-proxy.com`、`ghfast.top`、`ghproxy.net`），直连不动就自动落到最快的镜像；也可以在「下载设置 → 更新镜像」里填自己的反代（如 `https://gh-proxy.com/`）。
- 下载/替换全程可在界面上看到状态：`测速中 → 下载中 62%（来自 ghfast.top）→ 正在替换并重启…`，对应接口 `GET /api/update/app/status`。
- **只替换程序本体**：`config.json`、`cookies.txt`、`data.db`（任务/历史）、下载目录全部保留，不用重新登录。
- 源码运行（`python app.py`）时不会自更新，提示 `git pull` 即可。
- 网络不通 / 接口限流会给出人话提示（「连不上 GitHub」「接口限流了」），不会卡在那儿转圈。

> 自更新依赖 release 里挂一个名为 `VideoGrabber.exe` 的附件。发新版时记得 `build_exe.py` 后把它一起传上去，否则只会提示「请到发布页手动下载」。

---

## 快速开始

### 方式一：下载发布包（推荐，免安装）

1. 打开 [Releases](https://github.com/Anthony0815/video-grabber/releases/latest)
2. 下载 `VideoGrabber-v5.0-Windows.zip`（115 MB）
3. 解压到任意目录，双击：
   - `VideoGrabber-Portable.exe`（单文件，启动 3~8 秒）
   - 或 `VideoGrabber\VideoGrabber.exe`（目录版，启动更快）
4. 浏览器自动打开 <http://127.0.0.1:8765>

> 未签名的 exe 会被 SmartScreen 拦一次：**更多信息 → 仍要运行**，这是所有未买代码签名证书的小工具的通病。

### 方式二：源码运行

```powershell
git clone https://github.com/Anthony0815/video-grabber.git
cd video-grabber

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# ffmpeg（必须，用于合并音视频）
powershell -ExecutionPolicy Bypass -File scripts\get-ffmpeg.ps1

.\.venv\Scripts\python.exe app.py
```

访问 <http://127.0.0.1:8765> 即可。

---

## 使用步骤

| 步骤 | 操作 | 说明 |
|---|---|---|
| 1 | 粘贴链接 | 支持分享文案整段粘贴，自动提取里面的 URL；也可以一次粘多条 |
| 2 | 点「解析链接」 | B站/YouTube 一般 1~3 秒；抖音需要真实浏览器签名，3~8 秒 |
| 3 | 选清晰度 | 下拉里标了码率与体积，选完点「下载」 |
| 4 | 看队列 | 进度、速度曲线、ETA 实时刷新；可暂停/重试/插队/取消 |
| 5 | 文件去哪了 | 默认 `下载\VideoGrabber\`，点任务卡上的文件夹图标直达 |

**抖音必须先登录一次**：左侧「Cookie 设置 → 登录抖音」，弹出窗口扫码，登录态会写入 `cookies.txt` 并被复用。抖音网页接口需要 `a_bogus` 签名，靠 yt-dlp 直连必然 403，所以这里用 Edge 打开真实页面截获官方接口响应——这也是为什么它依赖本机 Edge/Chrome。

---

## 爬虫架构

```
                     ┌──────────────────────────────┐
   POST /api/download│        Frontier 前沿          │
   POST /api/parse   │  normalize → dedupe → queue   │
                     │  priority / backoff / lease   │
                     └──────────────┬───────────────┘
                                    │ claim(worker)
                     ┌──────────────▼───────────────┐
                     │        Engine 调度器          │
                     │  worker pool · pause · retry  │
                     └──────────────┬───────────────┘
                                    │
        ┌───────────────────────────▼───────────────────────────┐
        │              Middlewares 中间件链                      │
        │  UA → Referer → Proxy → Throttle(令牌桶) → 熔断         │
        └───────────────────────────┬───────────────────────────┘
                                    │ process_request
                     ┌──────────────▼───────────────┐
                     │   yt-dlp / douyin / bilibili │
                     │   CDP 会话复用 · PCDN 规避     │
                     └──────────────┬───────────────┘
                                    │ 文件落盘
        ┌───────────────────────────▼───────────────────────────┐
        │             Pipeline 管线                             │
        │   ffmpeg verify → history dedupe → site stats         │
        └───────────────────────────┬───────────────────────────┘
                                    │
                        ┌───────────▼──────────┐
                        │  Stats → /api/crawler │
                        │  rpm·成功率·事件流     │
                        └──────────────────────┘
```

### 关键设计

**URL 规范化去重**：`?spm_id_from=`、`vd_source=`、`share_*`、`utm_*` 这类跟踪参数全部剥离后再哈希，同一条视频的不同分享链接只入队一次。

**域名令牌桶节流**：每个站点独立限流（B站 3 并发 / 抖音 2 并发 / YouTube 4 并发），配合每站点基础延迟（抖音 0.6s、B站 0.15s），避免把站点当靶子打。

**指数退避 + 熔断**：可重试错误按 `1.5 × 2^(n-1)` 抖动退避，上限 30 秒；某站点连续 3 次失败进入冷却（30s 起，翻倍，上限 300s），期间任务自动延后。

**租约回收**：worker 领任务时写 `worker` + `heartbeat`，watchdog 每 20 秒扫描超过 180 秒没心跳的任务并放回队列——进程被 Kill 也不会留下僵尸任务。

**PCDN 规避**：B站会把部分 CDN 下发成 `xy***.mcdn.bilivideo.cn:8082` 这类 PCDN 边缘节点，某些网络下直接 `WinError 10061`。这里包装 `extract_formats`，把 dash 的 `baseUrl` 换成 `backup_url` 里的官方 CDN（`*.bilivideo.com` / `*.akamaized.net`），并对残留的 PCDN 格式降权兜底。

**抖音签名**：yt-dlp 直连抖音 `/aweme/v1/web/aweme/detail` 缺 `a_bogus` 签名 → 403。改为通过 CDP 打开真实视频页，监听该接口响应体（`Network.getResponseBody`，失败重试 8 次），拿到 `aweme_detail` 后按 `video.bit_rate[]` 全档位建 yt-dlp 格式表，最高码率档优先。

---

## 工程结构

```
video-grabber/
├─ app.py                 # Flask 路由（42 个接口）+ waitress 启动 + 单实例
├─ core.py                # 配置/路径/日志/格式选择/B站补丁/封面/自检
├─ engine.py              # 调度器：worker 池、下载、钩子、错误翻译
├─ browser.py             # CDP 封装：Edge/Chrome 启动、复用、抓包、登录
├─ douyin.py              # 抖音专用解析（bit_rate 全档位）
├─ crawler/
│  ├─ db.py               # SQLite：tasks / history / domain_stat / kv
│  ├─ frontier.py         # 前沿：入队、领取、释放、回收
│  ├─ middlewares.py      # UA / Referer / Proxy / Throttle / Retry / 熔断
│  ├─ pipeline.py         # ffmpeg 校验 → 历史 → 统计
│  └─ stats.py            # 计数器与事件流
├─ templates/index.html   # 单页 UI
├─ static/                # app.js / style.css / icons.js / icons/*.svg
├─ build_exe.py           # PyInstaller 打包（onefile / onedir）
├─ make_zip.py            # 生成发布 zip
├─ scripts/get-ffmpeg.ps1 # 拉取 ffmpeg（源码运行需要）
└─ requirements.txt
```

---

## 配置项

配置文件为程序目录下的 `config.json`（UI 里改也一样）：

| 键 | 默认 | 说明 |
|---|---|---|
| `download_dir` | `下载\VideoGrabber` | 保存目录 |
| `concurrent` | 3 | 同时下载任务数（1–8） |
| `fragments` | 4 | 分片并发（1–16） |
| `speed_limit` | 0 | 单任务限速 MB/s，0 不限 |
| `prefer_h264` | true | 优先 AVC1，关闭则可能拿到 AV1/HEVC |
| `subtitles` | false | 下载中英字幕 |
| `max_retries` | 4 | 失败重试次数（0–8） |
| `domain_limits` | bilibili 3 / douyin 2 / youtube 4 | 单站并发上限 |
| `domain_delay` | douyin 0.6 / bilibili 0.15 | 单站请求间隔 |
| `autothrottle` | true | 自适应限速（按失败率自动降速） |
| `priority_boost` | 50 | 「插队」时提升的优先级 |
| `turbo` | false | 旧版 aria2 总开关（等同 `aria2_enabled`） |
| `aria2_enabled` | false | 启用 aria2 多连接下载 |
| `aria2_conn` | 9 | 每服务器最多连接数（1–16，对应 `-x`） |
| `aria2_split` | 9 | 单文件分片数（1–16，对应 `-s`） |
| `aria2_min_split` | 1M | 最小分片 `1M/4M/8M/16M`（对应 `-k`） |
| `aria2_speed` | 0 | aria2 单文件限速 MB/s，0 不限 |
| `aria2_extra` | 空 | 追加 aria2 参数，空格分隔 |
| `proxy` | 空 | 形如 `http://127.0.0.1:7890` |
| `cookies_browser` | 空 | `edge` / `chrome` / `firefox` |
| `theme` | dark | dark / light / auto |

---

## 更新日志

## v5.2.1

- 修「扫码登录后一直卡在正在打开网页」：判断登录是否成功的回调把字符串和 Cookie 字典直接比较（`k in c`），结果永远是假，所以永远等不到成功状态。现在改成按 Cookie 名字匹配，扫码完成后 3 秒内自动收 Cookie 并提示「已保存 N 个 Cookie」。
- 登录等待期间状态文案改为「等待扫码…（已等待 N 秒）」，不再一直停在「正在打开」。
- 网易云登录后解析多出「无损 FLAC / 最高可用音质」档（实测 2878 kbps，101 MB 级别）。

## v5.2.0

- 修「网易云登录窗口弹不出来」：真正的坑是 music.163.com 被解析到一个连不通的 CDN 节点，Edge 打开后只剩 chrome-error 空白页。现在会先探测可用 IP，再用 --host-resolver-rules 把域名指到能连的节点，窗口直接显示网易云登录页。
- 登录窗口不再多余标签：启动时直接开在登录页，并关掉残留的 bout:blank 标签，窗口标题就是站点名。
- 抓包用的浏览器实例单独一份 profile（ot-profile），不再和登录窗口抢同一个 user-data-dir。
- 程序里拉不起 Edge 时，自动改用系统默认浏览器打开登录页，并提示回「从浏览器读取」。
- 新增「站点」面板：4 组 46 个常用视频/音乐/直播站点一览，可搜索；并显示底层 yt-dlp extractor 数量（当前 1754 个）。
- 网易云 / QQ 音乐登录后自动写入 cookies.txt，跑马灯音质档位随会员状态变化。

## v5.1.9

- 修「登录成功却提示没有抓到 Cookie」：登录回调返回结构变了但读取代码没跟着改，扫码成功也会报错；现在按新结构取 Cookie 列表
- 登录窗口被手动关掉时状态回到「已取消」，不再显示红色错误

## v5.1.8

- 修「取消登录」杀不掉窗口：登录窗改为按进程树强杀（含渲染/崩溃上报进程），取消后不再残留 msedge
- 取消登录兼容系统没有 powershell 在 PATH 的情况（改用绝对路径，pwsh 兜底）

## v5.1.7

- 登录入口上移：右侧面板最上方新增独立的「账号登录」卡片，抖音 / 网易云 / QQ 音乐 / B站 四个按钮一进页面就能看见
- 静态资源带版本号（?v=5.1.7），升级后浏览器不会再用旧的 app.js / style.css
- 窄窗口隐藏「Ctrl K」提示，给登录与工具箱按钮让位
## v5.1.6
- 顶栏新增「登录」按钮：一键跳到 Cookie 登录区并高亮，不用再翻设置面板找。
- 解析音乐时，提示旁边直接给「去登录网易云 / 去登录 QQ 音乐 / 去登录 B站」按钮，点一下就开登录窗口。
- 登录窗口可以取消：等待期间出现「取消登录」，取消会关掉这次打开的那个浏览器窗口（按 profile 精确匹配，不动你自己的 Edge）。
- 登录状态文案统一，不再出现「正在打开…」和页面提示打架的情况。

### v5.1.5
- 修复：网易云分享链接解析不了。现在自动把 App 复制出来的链接还原成可解析形式——`music.163.com/share/song?id=`、`/#/song?id=`、`y.music.163.com/m/song?id=` 一律归一化成 `music.163.com/song?id=`；`163cn.tv`、`c6.y.qq.com` 等短链先跟随重定向再归一化。
- 音乐链接解析失败时给出可操作提示：直接告诉你去网页版歌曲页复制 `https://music.163.com/song?id=数字` 这种标准链接。
- 「无损 FLAC」语义拆开：源本身是真无损（FLAC/ALAC/APE 或 ≥900 kbps）时置顶「无损 FLAC」；源是有损时改叫「FLAC（自转）」，并注明「只增体积、不减质」，不假装提了音质。

### v5.1.3
- 音乐新增「无损 FLAC」档：源本身是 FLAC/ALAC/APE（或码率 ≥900 kbps）时置顶，普通 128 kbps 音源追加在末尾并注明需要会员。
- 「原始音质」改名为「最高可用音质（不转码）」——平台按账号权益下发档位，这个名字才不会误导成「最高档」。
- 下载完成后自动用 ffmpeg 读时长，判断是否只拿到试听片段（短于歌曲时长 85%），任务卡标注「试听片段（登录后可下完整版）」。
- 实测：匿名请求网易云 VIP 曲目即使指定 FLAC，服务端也只回 128 kbps / 45 秒；换自己的账号 Cookie 后才是完整高音质。

### v5.1.2
- 任务卡不再「假死」：解析/抓取阶段显示已用秒数（`解析中 12s`），超过 20 秒标「（较慢）」，一眼能看出是在干活还是卡住。
- 自动重试也写明进度（`重试 2/4` 并附上次失败原因），不再出现「排队中 + 一串旧报错」的迷惑组合。
- 抖音解析阶段单独标 `抓取中`，方便区分是浏览器抓取慢还是网络慢。

### v5.1.1
- 修复：设了代理但代理软件没开时，B站/抖音/网易云/QQ音乐 这些国内站点改为**直连**，不再被代理拖死。
- 代理真的连不上时，解析结果直接提示「代理连不上：xxx 没在运行」。未登录网易云时，VIP 曲目卡上会标出「只会下到试听片段」。

### v5.1.0
- 新增「解析后自动选档」：默认最高画质，解析完直接替每张卡选好档位（卡片上标「自动」），仍可手动改。
- 设置里可固定 1080P / 720P / 480P / 360P，或选「不自动，手动选」；音乐固定选 MP3。
- 「下载所选 / 全部下载」按每张卡当前档位走，不再一律 best。

### v5.0.7
- **新增音乐下载**：网易云音乐、QQ音乐（含酷狗/酷我/咪咕走通用引擎）。解析出来是音频卡，质量选项变成「MP3 320k / M4A 256k / 原始音质」。
- 音频自动写 ID3（标题/歌手/专辑）并嵌入封面，mp3 与 m4a 都支持；没装 ffprobe 时用 ffmpeg 直接封装。
- 登录按钮扩展成 4 个：抖音、网易云、QQ音乐、B站；cookie **合并写入** `cookies.txt`，登录一个站点不会把另一个挤掉。
- 报错更直白：需要登录 / 地区限制 / 无音源会直接在解析结果里标注。

### v5.0.6
- aria2 外部下载也显示进度：按 `.part` 体积实时估算已下载 / 速度 / 剩余时间（之前要等到 100% 才跳）。
- 启动时自动回收上次崩溃残留的「下载中」任务并重新排队，队列不再卡死。
- 任务结束清理同档位 `.part` / `.aria2` 残留，下载目录保持干净。

## 音乐下载

| 站点 | 链接示例 | 匿名可用 | 说明 |
|---|---|---|---|
| 网易云音乐 | `https://music.163.com/song?id=186016`、`/playlist?id=…` | 多数可下 | 部分曲目有版权/地区限制，登录后更全 |
| QQ音乐 | `https://y.qq.com/n/ryqq/toplist/26`、`/n/ryqq/albumDetail/…` | 榜单/专辑可下 | **单曲页需要登录**（点「登录 QQ 音乐」扫码） |
| 酷狗/酷我/咪咕 | 对应歌曲页 | 视曲目 | 走 yt-dlp 通用解析 |

- 质量三档：`mp3`（转 MP3 320，最通用）、`m4a`（转 AAC 256，苹果设备友好）、`copy`（不转码，保留源音质）。
- 文件名规则：`歌手 - 歌名.mp3`，同目录不覆盖。
- 封面：yt-dlp 优先用 ffprobe+ffmpeg；检测不到 ffprobe 时程序自己用 ffmpeg 封装封面，不额外依赖。


## aria2 加速

右侧「下载设置 → aria2 加速」里配置，点「安装 / 更新 aria2」会自动把 `aria2c.exe` 下到数据目录（约 6 MB，不污染程序目录）：

| 控件 | config 键 | 对应参数 | 建议 |
|---|---|---|---|
| 启用 aria2 | `aria2_enabled` | `--conf-path` | B站/YouTube 这类大文件开启 |
| 每服务器连接 | `aria2_conn` | `-x` | 8–16；太高容易被断流 |
| 分片数 | `aria2_split` | `-s` | 与连接数一致即可 |
| 最小分片 | `aria2_min_split` | `-k` | 小文件用 1M，大文件 4M 起步 |
| 单文件限速 | `aria2_speed` | `max-overall-download-limit` | 0 不限；宿舍/校园网可设 5 |
| 追加参数 | `aria2_extra` | 直接拼到命令行 | 如 `--async-dns=false` |

生成的配置文件：`%LOCALAPPDATA%\VideoGrabber\aria2.conf`（点「配置文件」直达），改完保存，下次任务生效；界面里改连接数/分片会自动重写该文件。

两个容易踩的坑，程序里已经默认处理：

- **IPv6 不可达**：aria2 默认优先 AAAA，国内很多网络会直接 `ERR: unreachable network`，所以 conf 里固定 `disable-ipv6=true`，命令行也补了 `--disable-ipv6=true`。
- **GitHub API 限流**：安装时先查 releases/latest，403 就回退到固定地址 `aria2-1.37.0-win-64bit-build1.zip`，再走 `gh-proxy / ghfast / ghproxy` 镜像。

只想临时用一次：开启后把参数改成 `-x16 -s16 -k4M`；下载完在「工具箱 → 清理残留」把 `bin\aria2c.exe` 留着不影响。

---

## 常见问题

<details>
<summary><b>Windows 提示「已保护你的电脑」</b></summary>

未签名的 exe 都会这样。点「更多信息 → 仍要运行」。想彻底消失只能买代码签名证书（一年几千块），个人工具一般不值。
</details>

<details>
<summary><b>B站报「连接被拒绝 10061」/ 卡在 mcdn 域名</b></summary>

B站把 CDN 下发到 PCDN 边缘节点，你的网络到那个节点不通。v5 已经自动改用官方 CDN（`*.bilivideo.com`）；如果还偶发，把「单站并发」调到 2、失败重试调到 5 再试。
</details>

<details>
<summary><b>抖音解析失败 / 403</b></summary>

先点左侧「登录抖音」扫码登录一次；确认本机有 Edge 或 Chrome；如果开了代理，先关掉再试（抖音对代理 IP 很敏感）。
</details>

<details>
<summary><b>提示「ffmpeg 未安装」</b></summary>

源码运行时执行 `scripts\get-ffmpeg.ps1`；或者把 `ffmpeg.exe` 放到程序目录的 `bin\` 里。没有 ffmpeg 只能下到音视频分离的裸流，无法合并成一个 mp4。
</details>

<details>
<summary><b>想下 4K / 更高码率</b></summary>

能下到多高取决于**源站**给了什么。抖音大多上限 1080P；B站大会员才有 4K/杜比，需要登录 Cookie。列表里「最高画质」就是当前账号能拿到的最高档。
</details>

<details>
<summary><b>运行时会在桌面/程序目录留下文件吗？（v5.0.4 起不会）</b></summary>

不会。v5.0.4 把**所有用户数据**挪到了独立的数据目录，程序目录只留一个 exe：

| 位置 | 内容 |
|---|---|
| 程序目录（常在桌面） | 只有 `VideoGrabber.exe` |
| `%LOCALAPPDATA%\VideoGrabber` | `config.json`、`app.log`、`data.db`、`cookies.txt`、`login-profile\`、`cache\`、`runtime\` |

- 从老版本升级时，第一次启动会自动把桌面上的 `config.json`、`app.log`、`data.db*`、`cookies.txt`、`login-profile`、`cache`、`update`、`*.old.exe`、`_MEIxxxx` 搬走或删掉，日志里会打印「已清理 exe 目录残留：…」。
- 如果旧登录窗口还占用 profile，程序会先结束挂在该目录上的 Edge/Chrome 再删；删不掉会后台每 2 秒重试。
- 想手动再清一遍：工具箱 →「清理残留」；想看看数据在哪：工具箱 →「数据目录」。
- 便携用法：设环境变量 `VG_DATA_DIR=D:\某目录` 再启动，所有数据就跟着 U 盘走。
</details>

<details>
<summary><b>手机能用吗</b></summary>

可以。界面是响应式的，但服务跑在电脑上。手机连同一个 WiFi，访问 `http://电脑IP:8765`。默认只监听 127.0.0.1，需要局域网访问时用 `python app.py --host 0.0.0.0` 并放行防火墙。
</details>

---

## 从源码构建

```powershell
# 依赖
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 图标 + ffmpeg 就位后打包
.\.venv\Scripts\python.exe build_exe.py          # 单文件 -> dist\VideoGrabber.exe
.\.venv\Scripts\python.exe build_exe.py --onedir # 目录版 -> dist\VideoGrabber\
.\.venv\Scripts\python.exe build_exe.py --all    # 两个都做

# 生成发布 zip（目录版 + 便携版 + README）
.\.venv\Scripts\python.exe make_zip.py
```

> 打包后别把 exe 放在带中文/特殊字符的深层目录里跑太久——某些安全策略下会以低完整性级别启动，导致 Edge 渲染进程直接崩。放桌面或 `C:\Tools\` 之类短路径最稳。

---

## Roadmap

- [x] SQLite 任务前沿 + 去重 + 优先级 + 租约回收
- [x] 域名令牌桶 / 自适应限速 / 熔断
- [x] 下载后 ffmpeg 校验管线
- [x] 爬虫控制台（rpm / 成功率 / 事件流）
- [x] B站 PCDN 规避、抖音 bit_rate 全档位
- [x] 增量渲染修抖动、单实例
- [ ] 定时订阅（RSS / UP 主更新自动抓）
- [ ] 磁力 / BT 支持
- [ ] 多用户 + 局域网权限
- [ ] Docker 部署

---

## 免责声明

本项目仅用于**个人学习、离线观看与备份自己有权访问的内容**。

- 请遵守目标站点的服务条款与当地法律，不要用于批量抓取、二次分发或商业用途。
- 内置的节流、退避、熔断是为了**减少对站点的影响**，不是绕过风控的手段。
- 下载内容的版权归原作者所有；因使用本工具产生的任何纠纷由使用者自行承担。

---

<div align="center">

**English**

A local video downloader for Windows. Paste a link, pick a quality, save the file.
Supports 1000+ sites via yt-dlp, with dedicated resolvers for Bilibili and Douyin.
The v5 rewrite borrows the crawling architecture from Scrapy/Crawlee/Colly: persistent
frontier with URL dedup and lease recovery, domain-scoped token buckets, adaptive
throttling and circuit breakers, a post-download ffmpeg verification pipeline, and a
live crawler dashboard. Everything runs on `127.0.0.1` — no data leaves your machine.

[Download the latest release](https://github.com/Anthony0815/video-grabber/releases/latest) ·
[MIT License](LICENSE)

</div>
