"""Edge / Chromium 控制层（CDP）。

职责：
- 找到本机 Edge，按需拉起（headless 或带窗口），profile 复用（登录态持久化）
- 端口复用：同一 profile 已有带 --remote-debugging-port 的实例时直接接管，避免 profile 被占用导致
  “Edge 启动失败（退出码 0）”
- 页面级操作：导航、Network 域抓包（响应体）、读 Cookie、关闭标签
- 登录：打开抖音首页，轮询 Cookie，拿到 sessionid 后落盘 cookies.txt

只用 websocket-client + urllib，不引入 selenium。
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]


def find_browser() -> str:
    for p in EDGE_CANDIDATES:
        if os.path.exists(p):
            return p
    for name in ("msedge", "chrome"):
        p = shutil.which(name)
        if p:
            return p
    return ""


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def port_alive(port: int, timeout: float = 1.0) -> bool:
    if not port:
        return False
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _http_json(url: str, method: str = "GET", timeout: float = 10.0):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read() or b"{}"
    return json.loads(raw.decode("utf-8", "replace") or "{}")


def existing_debug_port(profile_dir: str) -> int:
    """用 CIM 查已存在的、指向同一 profile 的 msedge/chrome 进程的调试端口。"""
    try:
        ps = (
            "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' or Name='chrome.exe'\" | "
            "ForEach-Object { $_.CommandLine } | Out-String"
        )
        proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                              capture_output=True, text=True, timeout=25,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = proc.stdout or ""
    except Exception:
        return 0
    target = str(Path(profile_dir)).lower().replace("/", "\\")
    for line in out.splitlines():
        low = line.lower()
        if target and target not in low:
            continue
        m = re.search(r"--remote-debugging-port=(\d+)", line)
        if m:
            port = int(m.group(1))
            if port_alive(port):
                return port
    return 0



def cancel_login(profile_dir: str) -> int:
    """按 --user-data-dir 结束仍在跑登录窗口的浏览器进程，返回结束的进程数。"""
    target = str(Path(profile_dir)).lower().replace("/", "\\")
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe'\" | "
          "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
    killed = 0
    shells = [shutil.which(x) for x in ("powershell", "pwsh")]
    shells.append(os.path.join(os.environ.get("SystemRoot", r"C:\\Windows"),
                              r"System32\\WindowsPowerShell\\v1.0\\powershell.exe"))
    shells = [x for x in shells if x and os.path.exists(x)]
    try:
        out = ""
        for sh in shells:
            r = subprocess.run([sh, "-NoProfile", "-Command", ps],
                               capture_output=True, text=True, timeout=25)
            if (r.stdout or "").strip():
                out = r.stdout
                break
        out = out or "[]"
        rows = json.loads(out) if out.strip() else []
        if isinstance(rows, dict):
            rows = [rows]
        for row in rows:
            cmd = (row.get("CommandLine") or "").lower().replace("/", "\\")
            marked = "--remote-debugging-port" in cmd
            hit = (target and target in cmd) or (marked and "login-profile" in cmd)
            if hit:
                subprocess.run(["taskkill", "/F", "/PID", str(row.get("ProcessId"))],
                               capture_output=True)
                killed += 1
    except Exception:
        pass
    return killed


class Page:
    """单个标签页的 CDP 会话。"""

    def __init__(self, ws_url: str, timeout: float = 30.0):
        import websocket  # websocket-client

        self.ws = websocket.create_connection(ws_url, timeout=timeout, enable_multithread=True)
        self._lock = threading.Lock()
        self._id = 0
        self._replies: dict[int, queue.Queue] = {}
        self._events: queue.Queue = queue.Queue(maxsize=20000)
        self._closed = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    # -------------------------------------------------------------- 内部
    def _read_loop(self) -> None:
        while not self._closed:
            try:
                raw = self.ws.recv()
            except Exception:
                break
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except Exception:
                continue
            mid = data.get("id")
            if mid is not None:
                q = self._replies.get(mid)
                if q is not None:
                    q.put(data)
                continue
            try:
                self._events.put_nowait(data)
            except queue.Full:
                pass

    def call(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        with self._lock:
            self._id += 1
            mid = self._id
            q: queue.Queue = queue.Queue(maxsize=1)
            self._replies[mid] = q
            payload = json.dumps({"id": mid, "method": method, "params": params or {}})
            self.ws.send(payload)
        try:
            reply = q.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError(f"CDP 调用超时：{method}")
        finally:
            self._replies.pop(mid, None)
        if "error" in reply:
            raise RuntimeError(f"{method}: {reply['error'].get('message')}")
        return reply.get("result") or {}

    def next_event(self, timeout: float = 1.0) -> dict | None:
        try:
            return self._events.get(timeout=timeout)
        except queue.Empty:
            return None

    def drain(self) -> None:
        while True:
            try:
                self._events.get_nowait()
            except queue.Empty:
                return

    def close(self) -> None:
        self._closed = True
        try:
            self.ws.close()
        except Exception:
            pass


class Browser:
    """一个 Edge 实例（复用或新起）。"""

    def __init__(self, profile_dir: str, port_file: str, headless: bool = True,
                 port: int = 0, log=None):
        self.exe = find_browser()
        self.profile_dir = str(Path(profile_dir))
        self.port_file = port_file
        self.headless = headless
        self.port = int(port or 0)
        self.proc: subprocess.Popen | None = None
        self._log = log or (lambda *_a, **_k: None)

    def log(self, msg: str) -> None:
        self._log(msg)
        self._new_page_seq = 0

    # -------------------------------------------------------------- 生命周期
    def _spawn_args(self, port: int, start_url: str = "", rules: str = "") -> list[str]:
        args = [
            self.exe,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run", "--no-default-browser-check", "--disable-features=Translate",
            "--disable-background-networking", "--disable-sync", "--disable-extensions",
            "--metrics-recording-only", "--mute-audio", "--disable-dev-shm-usage",
            "--window-size=1280,900", "--new-window", start_url or "about:blank",
        ]
        if rules:
            args.insert(-2, f"--host-resolver-rules={rules}")
        if self.headless:
            args.insert(1, "--headless=new")
        return args

    def ensure(self, timeout: float = 25.0, start_url: str = "", rules: str = "") -> int:
        os.makedirs(self.profile_dir, exist_ok=True)
        # 1) 已记录的端口
        try:
            saved = int((Path(self.port_file).read_text(encoding="utf-8") or "0").strip() or 0)
        except Exception:
            saved = 0
        if saved and port_alive(saved):
            self.port = saved
            return saved
        # 2) 同 profile 的已有实例
        found = existing_debug_port(self.profile_dir)
        if found:
            self.port = found
            self._write_port(found)
            return found
        # 3) 新起一个
        if not self.exe:
            raise RuntimeError("没有找到 Edge 或 Chrome，请先安装 Microsoft Edge")
        port = self.port or free_port()
        self.port = port
        kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if self.headless else {}
        self.proc = subprocess.Popen(self._spawn_args(port, start_url, rules), stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, close_fds=True, **kwargs)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if port_alive(port, timeout=1.0):
                self._write_port(port)
                return port
            # 进程提前退出：可能是 profile 被别的实例占用，尝试接管
            if self.proc.poll() is not None and self.proc.returncode in (0, 21, 1):
                takeover = existing_debug_port(self.profile_dir)
                if takeover:
                    self.port = takeover
                    self._write_port(takeover)
                    return takeover
                time.sleep(0.5)
            time.sleep(0.35)
        raise RuntimeError("Edge 启动超时（可能是安全软件拦截或 profile 损坏）")

    def _write_port(self, port: int) -> None:
        try:
            Path(self.port_file).write_text(str(port), encoding="utf-8")
        except Exception:
            pass

    def new_page(self, url: str = "about:blank", timeout: float = 30.0) -> Page:
        port = self.ensure()
        # PUT /json/new 在部分版本可用；退化为 GET
        try:
            info = _http_json(f"http://127.0.0.1:{port}/json/new?{urllib.parse.quote(url, safe='')}",
                              method="PUT")
        except Exception:
            try:
                info = _http_json(f"http://127.0.0.1:{port}/json/new?{urllib.parse.quote(url, safe='')}")
            except Exception:
                # 最后兜底：用已存在的空标签页
                tabs = _http_json(f"http://127.0.0.1:{port}/json/list") or []
                pages = [t for t in tabs if t.get("type") == "page"]
                if not pages:
                    raise RuntimeError("无法创建浏览器标签页")
                info = pages[0]
        ws_url = info.get("webSocketDebuggerUrl")
        if not ws_url:
            raise RuntimeError("标签页没有调试地址")
        page = Page(ws_url, timeout=timeout)
        page.call("Page.enable", {})
        page.call("Runtime.enable", {})
        return page

    def first_page(self, prefer_url: str = "", timeout: float = 15.0) -> Page:
        """等登录窗口把页面加载出来，接管那个标签页（绝不关标签，避免把登录窗口关掉）。"""
        port = self.ensure()
        host = (prefer_url.split("//")[-1].split("/")[0] if prefer_url else "").lower()
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            tabs = []
            try:
                tabs = _http_json(f"http://127.0.0.1:{port}/json/list") or []
            except Exception:
                tabs = []
            pages = [t for t in tabs if t.get("type") == "page"]
            cand = [t for t in pages if host and host in (t.get("url") or "")]
            cand = cand or [t for t in pages if (t.get("url") or "").startswith("http")]
            if cand and cand[0].get("webSocketDebuggerUrl"):
                try:
                    page = Page(cand[0]["webSocketDebuggerUrl"], timeout=30)
                    page.call("Page.enable", {})
                    page.call("Runtime.enable", {})
                    return page
                except Exception as e:
                    last = e
            time.sleep(0.4)
        return self.new_page(prefer_url or "about:blank")

    def close_tab(self, page: Page, target_id: str = "") -> None:
        try:
            page.call("Page.close", {}, timeout=5)
        except Exception:
            pass
        page.close()

    def kill_tree(self) -> int:
        """按进程树强杀当前登录窗口（含渲染进程），返回 1 表示已执行。"""
        if not self.proc:
            return 0
        pid = self.proc.pid
        self.proc = None
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=20)
            return 1
        except Exception:
            return 0

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=8)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None

    def cookies(self, urls: list[str] | None = None) -> list[dict]:
        page = self.new_page("about:blank")
        try:
            params = {}
            if urls:
                params["urls"] = urls
            data = page.call("Network.getAllCookies" if not urls else "Network.getCookies",
                             params if urls else {})
            return data.get("cookies") or []
        finally:
            self.close_tab(page)

    # -------------------------------------------------------------- 抓包
    def open_with_capture(self, url: str, pattern: str, *, timeout: float = 30.0,
                          referer: str = "", warmup_wait: float = 1.0) -> list[dict]:
        """打开页面并抓取 URL 命中 pattern 的 JSON 响应体。"""
        page = self.new_page("about:blank")
        bodies: list[dict] = []
        try:
            page.call("Network.enable", {
                "maxTotalBufferSize": 100 * 1024 * 1024,
                "maxResourceBufferSize": 20 * 1024 * 1024,
                "maxPostDataSize": 65536,
            })
            page.call("Network.setCacheDisabled", {"cacheDisabled": True})
            page.call("Network.setExtraHTTPHeaders", {"headers": {
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}})
            page.call("Page.navigate", {"url": url})
            if warmup_wait:
                time.sleep(warmup_wait)
            pending: dict[str, str] = {}
            deadline = time.time() + timeout
            while time.time() < deadline:
                ev = page.next_event(timeout=1.0)
                if not ev:
                    continue
                method = ev.get("method")
                p = ev.get("params") or {}
                if method == "Network.responseReceived":
                    resp = p.get("response") or {}
                    u = resp.get("url") or ""
                    if pattern and pattern in u:
                        pending[p.get("requestId")] = u
                elif method == "Network.loadingFinished":
                    rid = p.get("requestId")
                    if rid in pending:
                        body = self._body_with_retry(page, rid)
                        pending.pop(rid, None)
                        if body:
                            try:
                                bodies.append(json.loads(body))
                            except Exception:
                                bodies.append({"__raw__": body[:2000], "__url__": pending.get("__")})
                        if bodies:
                            break
            return bodies
        finally:
            self.close_tab(page)

    @staticmethod
    def _body_with_retry(page: Page, request_id: str, attempts: int = 8) -> str:
        last = ""
        for i in range(attempts):
            try:
                data = page.call("Network.getResponseBody", {"requestId": request_id}, timeout=10)
                return data.get("body") or ""
            except Exception as e:
                last = str(e)
                if "No resource with given identifier" not in last:
                    break
                time.sleep(0.25)
        return ""

    # -------------------------------------------------------------- 登录
    @staticmethod
    def resolver_rules_for(url: str) -> str:
        """有些站点 DNS 解析到不通的 CDN 节点，这里挑一个能连的 IP 映射过去。"""
        import socket
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
        candidates = {
            "music.163.com": ["59.111.181.60", "59.111.19.33", "220.197.30.67", "59.111.181.38"],
            "y.music.163.com": ["59.111.181.60", "59.111.19.33"],
        }.get(host) or []
        for ip in candidates:
            s = socket.socket()
            s.settimeout(3)
            try:
                s.connect((ip, 443))
                return f"MAP {host} {ip}"
            except Exception:
                continue
            finally:
                s.close()
        return ""

    def login(self, url: str, cookie_test, *, timeout: float = 180.0,
              progress=None) -> dict:
        """打开登录页，轮询 Cookie 直到 cookie_test(cookies) 返回真值。"""
        rules = self.resolver_rules_for(url)
        if rules:
            self.log(f"登录页 DNS 兜底：{rules}")
        self.ensure(start_url=url, rules=rules)
        page = self.first_page(url)
        try:
            page.call("Page.bringToFront", {}, timeout=5)
        except Exception:
            pass
        try:
            page.call("Network.enable", {})
            try:
                cur = page.call("Runtime.evaluate", {"expression": "location.href", "returnByValue": True})
                href = ((cur.get("result") or {}).get("value") or "")
            except Exception:
                href = ""
            if not href.startswith("http"):
                page.call("Page.navigate", {"url": url})
            deadline = time.time() + timeout
            misses = 0
            while time.time() < deadline:
                time.sleep(2.0)
                try:
                    data = page.call("Network.getAllCookies", {}, timeout=10)
                except Exception:
                    misses += 1
                    if misses >= 3:
                        return {"ok": False, "error": "登录窗口被关闭了，请重新点击登录按钮。"}
                    continue
                misses = 0
                cookies = data.get("cookies") or []
                if cookie_test(cookies):
                    return {"ok": True, "cookies": cookies}
                if progress:
                    progress(f"等待扫码…（已等待 {int(time.time() - (deadline - timeout))} 秒）")
            return {"ok": False, "error": "登录超时，请重新点击登录按钮。"}
        finally:
            self.close_tab(page)

    def cookies_netscape(self, cookies: list[dict]) -> str:
        lines = ["# Netscape HTTP Cookie File", "# Generated by VideoGrabber", ""]
        for c in cookies:
            domain = c.get("domain") or ""
            if not domain:
                continue
            flag = "TRUE" if domain.startswith(".") else "FALSE"
            path = c.get("path") or "/"
            secure = "TRUE" if c.get("secure") else "FALSE"
            expiry = int(c.get("expires") or 0)
            if expiry <= 0:
                expiry = int(time.time()) + 86400 * 365
            name = c.get("name") or ""
            value = c.get("value") or ""
            lines.append("\t".join([domain, flag, path, secure, str(expiry), name, value]))
        return "\n".join(lines) + "\n"
