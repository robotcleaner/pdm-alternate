"""
PDM 售后替代料自动查找 —— 本地自动化服务
==========================================
运行在「有 ODM 权限的那个人」的电脑上：
  1. 拉起专用 Edge 窗口（独立配置，不影响日常 Edge），登录一次 PDM 长期有效
  2. 起 HTTP 服务，客服在网页点「开始查找」→ 任务进队列 → 脚本在 Edge 里自动点
  3. 网页轮询任务状态，实时显示进度和替代料结果

注意：Playwright 同步 API 有线程亲和性，所有浏览器操作必须在这一个工作线程里执行，
      因此 API 层不直接碰 page，而是把命令投递进同一个队列。

启动：python server/pdm_bot.py   （或双击 启动.bat）
"""
from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


PORT = int(os.environ.get("PDM_BOT_PORT", "8848"))
HOST = os.environ.get("PDM_BOT_HOST", "0.0.0.0")   # 0.0.0.0 = 局域网同事也能访问
CDP_PORT = 9334
PROFILE_DIR = os.path.join(os.environ.get("LOCALAPPDATA", "."), "PdmBotEdgeProfile")
CFG_PATH = os.path.join(ROOT, "config.json")


def load_cfg() -> dict:
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


CFG = load_cfg()
PDM_HOST = os.environ.get("PDM_HOST") or CFG.get("pdm_host") or "pdm.dreame.tech"
PDM_USER = os.environ.get("PDM_USER") or CFG.get("pdm_user") or ""
PDM_PASS = os.environ.get("PDM_PASS") or CFG.get("pdm_pass") or ""
# 公网隧道访问口令：设置后，所有请求必须带 ?key=... 或已保存的 cookie。
# 本地/内网同事也用带 key 的链接即可；config.json 不会上传 GitHub。
ACCESS_KEY = os.environ.get("PDM_ACCESS_KEY") or CFG.get("access_key") or ""
# 澳洲 RMA 系统账号：只保存在维护人本地 config.json，不上传仓库、不返回给前端。
RMA_USER = os.environ.get("RMA_USER") or CFG.get("rma_user") or ""
RMA_PASS = os.environ.get("RMA_PASS") or CFG.get("rma_pass") or ""
# Edge 的「HTTPS 自动升级」会把 http 强制跳到 https，而 PDM 只开了 80，
# 结果就是 ERR_BLOCKED_BY_CLIENT，必须关掉这几个特性
EDGE_ARGS = ["--disable-features=HttpsUpgrades,HttpsFirstBalancedModeAutoEnable,HttpsFirstModeV2"]


def pick_pdm_base() -> str:
    """自动判断该走 http 还是 https（实测 PDM 只开了 80）

    只用纯 TCP 连接探测（不带认证），所以 401 不会影响判断。
    注意：刚开机/刚连内网时 DNS 或路由可能还没就绪，一次失败不代表真的不通，
    所以每个端口重试几轮再下结论，避免误报「连不上」吓到用户。
    """
    forced = os.environ.get("PDM_BASE") or CFG.get("pdm_base") or ""
    if forced:
        return forced.rstrip("/")
    for attempt in range(3):
        for scheme, port in (("http", 80), ("https", 443)):
            try:
                sk = socket.create_connection((PDM_HOST, port), timeout=3.0)
                sk.close()
                log(f"PDM 使用 {scheme}://{PDM_HOST}")
                return f"{scheme}://{PDM_HOST}"
            except Exception:
                continue
        if attempt < 2:
            time.sleep(1.5)
    log("· 端口探测未通（不影响启动；多为刚连内网/沙箱限制），"
        "先按 http:// 继续，登录检查会再确认")
    return f"http://{PDM_HOST}"


PDM_BASE = pick_pdm_base()
PDM_HOME = PDM_BASE + "/Windchill/app/"
EDGE_PATHS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
DBG = os.path.join(ROOT, "debug")


def lan_ips() -> list[str]:
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            ips.append(ip)
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass
    return ips


# ---------------------------------------------------------------- 端口
def port_in_use(p: int) -> bool:
    s = socket.socket()
    s.settimeout(0.4)
    try:
        return s.connect_ex(("127.0.0.1", p)) == 0
    except Exception:
        return False
    finally:
        s.close()


def is_our_instance(p: int) -> bool:
    """这个端口上跑的是不是本程序"""
    try:
        url = f"http://127.0.0.1:{p}/api/health"
        # 配置访问口令后，健康检查同样受保护；不带 key 会拿到 401，
        # 导致重复启动时误判成「端口被别的程序占用」。
        if ACCESS_KEY:
            url += "?key=" + urllib.parse.quote(ACCESS_KEY)
        with urllib.request.urlopen(url, timeout=1.5) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
        return d.get("ok") is True and "browser_ready" in d
    except Exception:
        return False


def pick_port(preferred: int) -> tuple[int, bool]:
    """
    返回 (可用端口, 是否已有本程序在跑)
    端口被别的程序占了就往后顺延，避免 WinError 10048 直接崩。
    """
    for p in range(preferred, preferred + 12):
        if not port_in_use(p):
            return p, False
        if is_our_instance(p):
            return p, True
    raise RuntimeError(f"端口 {preferred}~{preferred + 11} 都被占用了，请关掉占用程序后重试")



# ---------------------------------------------------------------- 任务
@dataclass
class Task:
    id: str
    code: str
    name_hint: str = ""
    status: str = "queued"     # queued|running|need_choice|done|error|need_login
    stage: str = ""
    ref_name: str = ""
    hw: str = ""
    hw_name: str = ""
    pack: list = field(default_factory=list)
    candidates: list = field(default_factory=list)
    matches: list = field(default_factory=list)
    # 多硬件料号人工确认
    hw_options: list = field(default_factory=list)   # prepare 阶段找到的候选 [{code,name,text}]
    chosen_hw: str = ""                               # 查找人选中的料号
    prep: dict = field(default_factory=dict)          # prepare 的中间结果，供 finish 用
    tried_hw: list = field(default_factory=list)      # 实际查过哪些硬件料号及各找到多少候选
    message: str = ""
    position: int = 0
    created: float = field(default_factory=time.time)
    finished: float = 0.0

    def view(self) -> dict:
        return {
            "id": self.id, "code": self.code, "status": self.status,
            "stage": self.stage, "ref_name": self.ref_name,
            "hw": self.hw, "hw_name": self.hw_name, "pack": self.pack,
            "candidates": self.candidates, "matches": self.matches,
            "hw_options": self.hw_options, "chosen_hw": self.chosen_hw,
            "tried_hw": self.tried_hw,
            "message": self.message, "position": self.position,
            "elapsed": round((self.finished or time.time()) - self.created, 1),
        }


TASKS: dict[str, Task] = {}
TASK_LOCK = threading.Lock()


def queue_position(tid: str) -> int:
    return sum(1 for t in TASKS.values() if t.status == "queued" and t.id != tid)


# ---------------------------------------------------------------- 浏览器
class Browser:
    def __init__(self):
        self.pw = None
        self.browser = None
        self.context = None
        self.page = None
        self.ready = False
        self.login_ok = False
        self.error = ""
        self.busy = False

    def _attach(self) -> bool:
        try:
            from playwright.sync_api import sync_playwright
            if self.pw is None:
                self.pw = sync_playwright().start()
            if self.browser is not None:
                try:
                    if not self.browser.is_connected():
                        self.browser = None
                    else:
                        _ = self.browser.contexts
                except Exception:
                    self.browser = None
            if self.browser is None:
                self.browser = self.pw.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{CDP_PORT}", timeout=8000)
                self.context = None

            # 自己开一个上下文，把 Basic 认证带上。
            # 注意：Playwright 1.6x 只有 new_context(http_credentials=...) 这个入口，
            # BrowserContext 上没有 set_http_credentials，附加到已有上下文是设不了凭据的。
            # Edge 窗口/上下文被外部关闭后，self.context 会变成已失效对象。
            # 必须在这里重建，否则后续任务一直报「自动化 Edge 已断开」。
            if self.context is not None:
                try:
                    _ = self.context.pages
                except Exception:
                    self.context = None
                    self.page = None
            if self.context is None:
                kw = dict(ignore_https_errors=True,
                          viewport={"width": 1680, "height": 950})
                if PDM_USER:
                    kw["http_credentials"] = {"username": PDM_USER, "password": PDM_PASS}
                try:
                    self.context = self.browser.new_context(**kw)
                except Exception as e:
                    log("新建上下文失败，改用已有上下文:", str(e)[:120])
                    self.context = self.browser.contexts[0] if self.browser.contexts \
                        else self.browser.new_context()

            pages = [p for p in self.context.pages if "pdm.dreame.tech" in (p.url or "")]
            self.page = pages[0] if pages else (
                self.context.pages[0] if self.context.pages else self.context.new_page())
            self.ready = True
            self.error = ""
            return True
        except Exception as e:
            self.error = str(e)[:200]
            return False

    @staticmethod
    def _kill_profile_edge():
        """只杀掉用本程序专用配置目录起的 Edge，不动用户自己的浏览器"""
        ps = (
            "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
            "Where-Object { $_.CommandLine -like '*PdmBotEdgeProfile*' } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        try:
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, timeout=25)
            time.sleep(2)
        except Exception as e:
            log("结束旧 Edge 失败:", str(e)[:120])

    def restart_edge(self):
        """重启自动化 Edge：附加到的旧实例可能没带禁用 HTTPS 升级的参数"""
        log("重启自动化 Edge（带上禁用 HTTPS 自动升级的参数）")
        try:
            if self.browser is not None:
                self.browser.close()
        except Exception:
            pass
        self.browser = self.context = self.page = None
        self.ready = False
        self._kill_profile_edge()
        self.launch()

    def launch(self):
        exe = next((p for p in EDGE_PATHS if os.path.exists(p)), None)
        if not exe:
            raise RuntimeError("找不到 msedge.exe，请确认已安装 Edge")
        if self._attach():
            log("已附加到现有自动化 Edge")
            return
        log("启动 Edge 自动化窗口 …")
        subprocess.Popen(
            [exe, f"--user-data-dir={PROFILE_DIR}",
             f"--remote-debugging-port={CDP_PORT}",
             "--no-first-run", "--no-default-browser-check",
             "--start-maximized"] + EDGE_ARGS + [PDM_HOME],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            time.sleep(1)
            if self._attach():
                log("Edge 就绪")
                return
        raise RuntimeError("Edge 启动超时")

    def page_or_fail(self):
        if not self.ready or self.page is None or self.page.is_closed():
            if not self._attach():
                raise RuntimeError("自动化 Edge 已断开，请重启服务")
        return self.page

    def check_login(self) -> bool:
        page = self.page_or_fail()
        for attempt in (1, 2):
            try:
                page.bring_to_front()
                page.goto(PDM_HOME, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(3500)
                url = (page.url or "").lower()
                if "login" in url or "sso" in url or "/auth" in url:
                    self.login_ok = False
                    return False
                txt = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
                if "ERR_BLOCKED_BY_CLIENT" in txt or "ERR_CONNECTION" in txt:
                    if attempt == 1:
                        # 老实例没带禁用 HTTPS 升级的参数，重启一次
                        self.restart_edge()
                        page = self.page_or_fail()
                        continue
                    self.login_ok = False
                    return False

                # PDM 首页渲染慢（尤其冷启动），轮询等「所有类型/搜索」这类标志出现
                ok_kw = ["所有类型", "搜索", "产品", "文件夹", "结构", "使用情况"]
                bad_kw = ["密码", "用户名", "sign in", "Sign In"]
                for _ in range(12):
                    if any(k in txt for k in ok_kw):
                        self.login_ok = True
                        return True
                    if any(k in txt for k in bad_kw):
                        break
                    page.wait_for_timeout(1500)
                    txt = page.evaluate(
                        "() => document.body ? document.body.innerText : ''") or ""

                self.login_ok = ("/windchill/app" in (page.url or "").lower()
                                 and not any(k in txt for k in bad_kw))
                return self.login_ok
            except Exception as e:
                msg = str(e)
                log("check_login:", msg[:160])
                if "ERR_BLOCKED_BY_CLIENT" in msg and attempt == 1:
                    self.restart_edge()
                    page = self.page_or_fail()
                    continue
                self.login_ok = False
                return False
        self.login_ok = False
        return False


BROWSER = Browser()


# ---------------------------------------------------------------- 单线程命令总线
class Cmd:
    """投递给工作线程执行的同步命令"""

    def __init__(self, fn, *a, **kw):
        self.fn, self.a, self.kw = fn, a, kw
        self.done = threading.Event()
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = self.fn(*self.a, **self.kw)
        except Exception as e:
            self.error = e
        finally:
            self.done.set()


CMD: queue.Queue = queue.Queue()


def call_in_worker(fn, *a, timeout: float = 60.0):
    """从 API 线程调用工作线程里的浏览器操作"""
    c = Cmd(fn, *a)
    CMD.put(c)
    if not c.done.wait(timeout):
        raise RuntimeError("自动化脚本忙（可能正在处理别人的料号），请稍后再试")
    if c.error:
        raise c.error
    return c.result


# ---------------------------------------------------------------- 工作线程
def run_task(tid: str):
    from automation import PdmBot, NeedsLogin, PdmError
    t = TASKS.get(tid)
    if not t:
        return
    BROWSER.busy = True
    t.status = "running"
    t.position = 0
    try:
        page = BROWSER.page_or_fail()
        # 每次任务都开一个新标签页跑，避免上一任务的详情页/展开状态污染当前任务
        try:
            ctx = page.context
            # 先新建一个干净的 PDM 首页标签页
            new_page = ctx.new_page()
            new_page.goto(PDM_HOME, wait_until="domcontentloaded", timeout=45000)
            new_page.wait_for_timeout(2500)
            # 再把旧的 PDM 标签页关掉（除了刚建的这个）
            for p in ctx.pages:
                if p == new_page:
                    continue
                try:
                    p.close()
                except Exception:
                    pass
            new_page.bring_to_front()
            BROWSER.page = new_page
            page = new_page
        except Exception as e:
            log("任务前置开新页失败:", str(e)[:120])
            # 降级：尽量回到首页
            try:
                page.goto(PDM_HOME, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(2500)
            except Exception:
                pass

        def progress(msg: str):
            t.stage = msg

        bot = PdmBot(page, on_stage=progress,
                     on_page=lambda p: setattr(BROWSER, "page", p))

        # 第一段：搜售后料号 + 读结构（如果是从「选择硬件」恢复，跳过）
        if t.status != "continuing":
            prep = bot.prepare(t.code, t.name_hint, progress=progress)
            t.ref_name = prep.get("ref_name", "")
            t.pack = prep.get("pack", [])
            t.hw_options = prep.get("hw_options", [])
            t.prep = prep

            # 多个硬件料号 → 暂停，等人确认（不占浏览器，别的任务照样能跑）
            if len(t.hw_options) > 1 and not t.chosen_hw:
                t.status = "need_choice"
                t.stage = "请选择下阶硬件料号"
                t.message = f"结构里有 {len(t.hw_options)} 个硬件料号，请确认用哪个继续查找"
                with TASK_LOCK:
                    t.finished = time.time()
                log(f"任务 {t.code} -> need_choice（{len(t.hw_options)} 个硬件料号）")
                return

            hw = next((o for o in t.hw_options if o["code"] == t.chosen_hw), None) \
                if t.chosen_hw else None
            hw = hw or (t.hw_options[0] if t.hw_options else None)
        else:
            # 从人工选择恢复：复用 prepare 的中间结果
            prep = t.prep
            hw = next((o for o in t.hw_options if o["code"] == t.chosen_hw), None)
            if not hw:
                raise PdmError("所选硬件料号已失效，请重新搜索")

        if not hw:
            raise PdmError("结构里没有可用的硬件料号")

        # 第二段：查使用情况 + 比对
        # 把其他硬件候选也传进去：选中的那个查不到结果时会自动尝试，
        # 避免客服在几个料号相似的下阶件里选错后得到「没有替代料」的误报
        others = [o for o in t.hw_options if o.get("code") != hw.get("code")]
        res = bot.finish(prep, hw, progress=progress, also_try=others)
        t.hw = res["hw"]
        t.hw_name = res.get("hw_name", "")
        t.candidates = res["candidates"]
        t.matches = res["matches"]
        t.tried_hw = res.get("tried_hw", [])
        t.status = "done"
        t.stage = "完成"
        n = len(t.matches)
        t.message = f"找到 {n} 个引用同一硬件料号的替代料"
        BROWSER.login_ok = True
    except NeedsLogin as e:
        t.status = "need_login"
        t.message = str(e)
        BROWSER.login_ok = False
    except PdmError as e:
        t.status = "error"
        t.message = str(e)
    except Exception as e:
        t.status = "error"
        t.message = str(e)[:300]
        log("任务异常:", traceback.format_exc()[:800])
    finally:
        t.finished = time.time()
        BROWSER.busy = False
        log(f"任务 {t.code} -> {t.status} {t.message}")


def worker():
    # ① 浏览器初始化必须在本线程
    try:
        BROWSER.launch()
        ok = BROWSER.check_login()
        log("✓ PDM 已登录" if ok else "⚠ 需要登录 PDM —— 请在 Edge 窗口里登录")
    except Exception as e:
        log("浏览器初始化失败:", str(e)[:200])

    # ② 循环处理：命令 或 任务
    while True:
        item = CMD.get()
        if isinstance(item, Cmd):
            item.run()
        else:
            try:
                run_task(item)
            except Exception:
                log("worker:", traceback.format_exc()[:400])


# ---------------------------------------------------------------- RMA 维修报告
from rma_report import (  # noqa: E402
    RmaClient, RmaError, build_report, parse_ticket,
    render_html, render_pdf, save_feedback,
)

RMA_CLIENT = RmaClient(RMA_USER, RMA_PASS)
RMA_DIR = os.path.join(ROOT, "data", "rma_reports")
RMA_INDEX: dict[str, dict] = {}   # report_id -> {code, html, pdf, time}
RMA_LOCK = threading.Lock()


def rma_generate(code: str) -> dict:
    """同步生成报告（RMA 是纯 API，不走 Playwright 浏览器队列）。"""
    ticket = RMA_CLIENT.find_ticket(code)
    facts = parse_ticket(ticket)
    report = build_report(facts, RMA_CLIENT)
    rid = f"{int(time.time() * 1000)}-{re.sub(r'[^0-9A-Za-z]', '', facts['code'])}"
    os.makedirs(RMA_DIR, exist_ok=True)
    html_path = os.path.join(RMA_DIR, rid + ".html")
    pdf_path = os.path.join(RMA_DIR, rid + ".pdf")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(render_html(report))
    render_pdf(report, Path(pdf_path))
    with RMA_LOCK:
        # 只保留最近 100 份，避免长期占用磁盘
        if len(RMA_INDEX) > 100:
            for old in sorted(RMA_INDEX, key=lambda k: RMA_INDEX[k]["time"])[:20]:
                for p in (RMA_INDEX[old]["html"], RMA_INDEX[old]["pdf"]):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
                RMA_INDEX.pop(old, None)
        RMA_INDEX[rid] = {
            "code": facts["code"], "html": html_path, "pdf": pdf_path,
            "time": time.time(), "service_center": facts["service_center"],
            "model": facts["model"], "status": facts["status"],
        }
    return {"id": rid, "code": facts["code"], "model": facts["model"],
            "status": facts["status"], "service_center": facts["service_center"],
            "report_date": report["report_date"],
            "fail_items": [c["module"] for c in report["checks"] if c["result"] == "FAIL"],
            "parts": report["parts"]}


# ---------------------------------------------------------------- API
app = FastAPI(title="PDM 替代料自动化")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def access_guard(request, call_next):
    """公网访问口令：?key= / cookie / MCP 自定义 Header 均可。"""
    if not ACCESS_KEY:
        return await call_next(request)
    key = (request.query_params.get("key")
           or request.cookies.get("pdm_key")
           or request.headers.get("x-pdm-token")
           or request.headers.get("x-pdm-key")
           or "")
    if key != ACCESS_KEY:
        return JSONResponse(
            {"error": "需要访问口令，请在链接后加 ?key=你的口令"}, status_code=401)
    resp = await call_next(request)
    # 只在第一次带 key 访问首页时写入 cookie；HTTPS 隧道下加 Secure。
    if request.url.path == "/" and request.query_params.get("key"):
        resp.set_cookie("pdm_key", ACCESS_KEY, max_age=60 * 60 * 24 * 30,
                        httponly=True, samesite="lax",
                        secure=(request.url.scheme == "https"))
    return resp


@app.get("/api/health")
def health():
    # ui_ver = 前端文件修改时间，前端据此发现「自己是缓存的旧版」并提示刷新
    ui_ver = ""
    try:
        ui_ver = str(int(os.path.getmtime(os.path.join(ROOT, "index.html"))))
    except Exception:
        pass
    ui_tag = ""
    try:
        m = re.search(r'<meta\s+name=["\']ui-ver["\']\s+content=["\']([^"\']+)["\']',
                      open(os.path.join(ROOT, "index.html"), encoding="utf-8").read())
        ui_tag = m.group(1) if m else ""
    except Exception:
        pass
    return {
        "ok": True,
        "ui_ver": ui_ver,
        "ui_tag": ui_tag,
        "browser_ready": BROWSER.ready,
        "login_ok": BROWSER.login_ok,
        "busy": BROWSER.busy,
        "error": BROWSER.error,
        "queued": sum(1 for x in TASKS.values() if x.status == "queued"),
        "urls": [f"http://{ip}:{PORT}/" for ip in lan_ips()],
        "pdm": PDM_HOME,
        "pdm_user": PDM_USER,
        "rma_ready": bool(RMA_USER and RMA_PASS),
    }


@app.get("/api/rma/health")
def api_rma_health():
    return {"ok": True, "configured": bool(RMA_USER and RMA_PASS)}


@app.post("/api/rma/generate")
def api_rma_generate(payload: dict):
    code = re.sub(r"[^0-9A-Za-z]", "", str(payload.get("code", ""))).upper()
    if not 6 <= len(code) <= 20:
        raise HTTPException(400, "工单号不合法")
    if not (RMA_USER and RMA_PASS):
        raise HTTPException(400, "RMA 账号未配置，请在维护人电脑的 config.json 里填写 rma_user / rma_pass")
    try:
        return rma_generate(code)
    except RmaError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log("RMA 生成失败:", traceback.format_exc()[:500])
        raise HTTPException(500, f"生成报告失败：{str(e)[:200]}")


@app.get("/api/rma/report/{rid}")
def api_rma_report(rid: str, download: int = 0):
    """HTML 预览（默认）/ PDF 下载（?download=1）。rid 只能来自本服务生成的白名单。"""
    with RMA_LOCK:
        item = RMA_INDEX.get(rid)
    if not item:
        raise HTTPException(404, "报告不存在或服务重启后已清除")
    path = item["pdf"] if download else item["html"]
    if not os.path.exists(path):
        raise HTTPException(404, "报告文件已不存在")
    media = "application/pdf" if download else "text/html; charset=utf-8"
    headers = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}
    if download:
        name = f"Repair_Report_{item['code']}.pdf"
        headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return FileResponse(path, media_type=media, headers=headers, filename=None)


@app.post("/api/rma/feedback")
def api_rma_feedback(payload: dict):
    try:
        return {"ok": True, "feedback": save_feedback(payload)}
    except RmaError as e:
        raise HTTPException(400, str(e))


@app.post("/api/check_login")
def api_check_login():
    if BROWSER.busy:
        return {"login_ok": BROWSER.login_ok, "busy": True, "error": "正在处理任务"}
    try:
        ok = call_in_worker(BROWSER.check_login, timeout=70)
        return {"login_ok": bool(ok), "busy": False}
    except Exception as e:
        return {"login_ok": False, "busy": False, "error": str(e)[:200]}


@app.post("/api/start")
def api_start(payload: dict):
    raw = str(payload.get("code", ""))
    code = re.sub(r"[^0-9A-Za-z]", "", raw)
    if len(code) < 8:
        raise HTTPException(400, "料号不合法")
    with TASK_LOCK:
        for t in TASKS.values():
            if t.code == code and t.status in ("queued", "running"):
                return {"id": t.id, "reused": True}
        tid = str(int(time.time() * 1000))
        t = Task(id=tid, code=code, name_hint=(payload.get("name") or "").strip())
        TASKS[tid] = t
        CMD.put(tid)
    log("收到任务:", code)
    return {"id": tid}


@app.post("/api/choose")
def api_choose(payload: dict):
    """查找人确认用哪个下阶硬件料号后，继续跑第二阶段"""
    tid = str(payload.get("id", ""))
    hw = str(payload.get("hw", ""))
    with TASK_LOCK:
        t = TASKS.get(tid)
        if not t or t.status != "need_choice":
            raise HTTPException(400, "任务不存在或不需要选择")
        if not any(o.get("code") == hw for o in t.hw_options):
            raise HTTPException(400, "所选料号不在候选项中")
        t.chosen_hw = hw
        t.status = "continuing"
        t.stage = "按选定料号继续查找"
        t.finished = 0.0
        CMD.put(tid)
    log("用户选择硬件料号:", hw)
    return {"id": tid, "hw": hw}


@app.get("/api/task/{tid}")
def api_task(tid: str):
    t = TASKS.get(tid)
    if not t:
        raise HTTPException(404, "无此任务")
    if t.status == "queued":
        t.position = queue_position(tid)
    return t.view()


# ---------------------------------------------------------------- 自检（排错用）
@app.get("/api/selftest")
def api_selftest():
    """把当前 PDM 页面能读到的东西吐出来，用于校准识别规则"""
    def _run():
        page = BROWSER.page_or_fail()
        from dom import Dom
        d = Dom(page)
        txt = d.text()
        rows = d.rows()
        return {
            "url": page.url,
            "text_len": len(txt),
            "text_head": txt[:1500],
            "inputs": d.inputs()[:12],
            "tabs": d.tabs()[:12],
            "rows_count": len(rows),
            "rows_sample": [r["text"] for r in rows[:25]],
            "frames": len(page.frames),
        }
    try:
        return call_in_worker(_run, timeout=45)
    except Exception as e:
        return JSONResponse({"error": str(e)[:300]}, status_code=500)


@app.get("/api/shot")
def api_shot():
    """截当前 PDM 页面存到 debug/，返回路径"""
    def _run():
        page = BROWSER.page_or_fail()
        os.makedirs(DBG, exist_ok=True)
        p = os.path.join(DBG, f"manual_{time.strftime('%H%M%S')}.png")
        page.screenshot(path=p)
        return {"path": p, "url": page.url}
    try:
        return call_in_worker(_run, timeout=45)
    except Exception as e:
        return JSONResponse({"error": str(e)[:300]}, status_code=500)


# ---------------------------------------------------------------- MCP（飞书助手等 AI 客户端）
MCP_TOOLS = [{
    "name": "find_pdm_alternates",
    "title": "PDM 售后替代料查询",
    "description": (
        "输入一个 2002/2001 售后料号，自动查 PDM 结构和使用情况，返回引用同一硬件料号的替代料。"
        "如果查到多个硬件料号，工具会列出候选，请让用户确认后把 hw 参数设为其中一个料号重试。"
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "2002/2001 售后料号"},
            "hw": {"type": "string", "description": "可选：多硬件料号时，用户确认要使用的硬件料号"},
        },
        "required": ["code"],
    },
}]


def _mcp_text(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def mcp_lookup(code: str, hw: str = "") -> dict:
    """同步执行一次查料，供 MCP tools/call 在后台线程里调用。"""
    code = re.sub(r"[^0-9A-Za-z]", "", str(code or ""))
    if len(code) < 8:
        return _mcp_text("料号不合法，请输入 8 位以上的 2002/2001 售后料号。", True)

    started = api_start({"code": code})
    tid = str(started.get("id") or "")
    chosen = False
    deadline = time.time() + 300

    while time.time() < deadline:
        t = TASKS.get(tid)
        if not t:
            return _mcp_text("任务丢失，请重试。", True)

        if t.status == "need_choice" and not chosen:
            if hw:
                try:
                    api_choose({"id": tid, "hw": str(hw)})
                except HTTPException as e:
                    return _mcp_text(f"选择硬件料号失败：{e.detail}", True)
                chosen = True
                continue
            opts = "；".join(
                f"{o.get('code')}（{o.get('name') or '未命名'}）" for o in t.hw_options
            ) or "（无候选）"
            return _mcp_text(
                f"料号 {code} 查到多个硬件料号，请让用户确认使用哪一个，然后把 hw 参数设为该料号重试。候选：{opts}"
            )

        if t.status == "done":
            view = t.view()
            rows = view.get("matches") or view.get("candidates") or []
            lines = [
                f"售后料号：{view.get('code') or code}",
                f"名称：{view.get('ref_name') or '（未读到）'}",
                f"实际检查的硬件料号：{view.get('hw') or '（未读到）'}",
                f"替代料数量：{len(rows)}",
            ]
            if rows:
                lines.append("替代料（均引用同一硬件料号，中文名称仅供参考）：")
                for c in rows:
                    lines.append(f"- {c.get('code')}  {c.get('name') or ''}".rstrip())
            else:
                lines.append("未找到引用同一硬件料号的替代料。")
            return _mcp_text("\n".join(lines))

        if t.status in ("error", "need_login"):
            return _mcp_text(f"查找失败：{t.message or t.error or t.status}", True)

        time.sleep(0.5)

    return _mcp_text("查找超时，请稍后重试或让维护人检查 PDM 页面。", True)


@app.api_route("/mcp", methods=["GET", "POST"])
async def mcp_endpoint(request: Request):
    """MCP Streamable HTTP 单端点：支持 initialize / tools/list / tools/call。"""
    if request.method == "GET":
        # 本服务不主动推 SSE 消息，按规范返回 405 即可。
        return Response(status_code=405)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "Parse error"}})

    rid = body.get("id")
    method = body.get("method")
    params = body.get("params") or {}

    def ok(result):
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result})

    def err(code, message):
        return JSONResponse({"jsonrpc": "2.0", "id": rid,
                             "error": {"code": code, "message": message}})

    if method and method.startswith("notifications/"):
        return Response(status_code=202)

    if method == "initialize":
        return ok({
            "protocolVersion": params.get("protocolVersion") or "2025-06-18",
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "PDM 售后替代料查询", "version": "1.0.0"},
        })

    if method == "ping":
        return ok({})

    if method in ("resources/list", "prompts/list"):
        return ok({"resources" if method.startswith("resources") else "prompts": []})

    if method == "tools/list":
        return ok({"tools": MCP_TOOLS})

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name != "find_pdm_alternates":
            return err(-32602, f"Unknown tool: {name}")
        code = args.get("code") or args.get("料号") or args.get("sku") or ""
        hw = args.get("hw") or args.get("硬件料号") or ""
        try:
            result = await asyncio.to_thread(mcp_lookup, str(code), str(hw))
            return ok(result)
        except Exception as e:
            return ok(_mcp_text(f"查找失败：{str(e)[:300]}", True))

    return err(-32601, f"Method not found: {method}")


if os.path.exists(os.path.join(ROOT, "index.html")):
    # 自己托管静态文件，强制 no-cache：
    # 曾出现「服务已是新版、同事浏览器却还缓存着旧 index.html」，
    # 导致 need_choice 等新功能不生效、页面一直转圈。
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles as _StaticFiles

    NO_CACHE = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache", "Expires": "0"}

    class NoCacheStaticFiles(_StaticFiles):
        # 静态挂载点在根目录，默认会把 config.json / debug 截图 / 测试记录也暴露出去。
        # 这里只放行客服页面本身，其余源码和本地数据一律 404。
        BLOCKED = ("config.json", "config.", "server/", "test/", "debug/",
                   "logs/", "data/", ".git/", "__pycache__/", ".pyc", "tunnel_key")

        async def get_response(self, path, scope):
            low = (path or "").replace("\\", "/").lower()
            if low.startswith(self.BLOCKED) or low.endswith((".pyc", ".log")):
                raise HTTPException(status_code=404, detail="Not Found")
            resp = await super().get_response(path, scope)
            resp.headers.update(NO_CACHE)
            return resp

    @app.get("/")
    def serve_index():
        return FileResponse(os.path.join(ROOT, "index.html"), headers=NO_CACHE)

    app.mount("/", NoCacheStaticFiles(directory=ROOT, html=True), name="site")


def main():
    global PORT

    try:
        port, dup = pick_port(PORT)
    except Exception as e:
        print(f"[错误] {e}", flush=True)
        return

    suffix = "?key=" + urllib.parse.quote(ACCESS_KEY) if ACCESS_KEY else ""

    if dup:
        url = f"http://127.0.0.1:{port}/{suffix}"
        print("=" * 62, flush=True)
        print("  服务已经在运行 —— 这是正常的，不是故障。", flush=True)
        print("  本窗口不会提供服务，即将关闭；请让原来那个黑色窗口继续开着。", flush=True)
        print(f"  直接打开：  {url}", flush=True)
        for ip in lan_ips():
            print(f"  同事访问：  http://{ip}:{port}/{suffix}", flush=True)
        print("  只有需要重启时，才关掉原来那个黑色窗口再重新双击 启动.bat。", flush=True)
        print("=" * 62, flush=True)
        try:
            webbrowser.open(url)
        except Exception:
            pass
        time.sleep(4)
        return

    if port != PORT:
        print(f"[提示] 端口 {PORT} 被其它程序占用，改用 {port}", flush=True)
        PORT = port

    threading.Thread(target=worker, daemon=True).start()

    print("=" * 62, flush=True)
    print("  PDM 售后替代料自动查找 已启动", flush=True)
    print(f"  本机打开：  http://127.0.0.1:{PORT}/{suffix.lstrip('/')}", flush=True)
    for ip in lan_ips():
        print(f"  同事访问：  http://{ip}:{PORT}/{suffix.lstrip('/')}", flush=True)
    print("  关闭本窗口即停止服务", flush=True)
    print("=" * 62, flush=True)

    try:
        uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
    except OSError as e:
        print(f"\n[错误] 服务启动失败：{e}", flush=True)
        print("       端口可能刚被别的程序抢占，关掉重开一次即可。", flush=True)


if __name__ == "__main__":
    main()
