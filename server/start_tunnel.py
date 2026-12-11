"""启动公网 SSH 隧道，并把带访问口令的完整分享链接写入 tools/share_link.txt。

前端实测可用的链路：
  本机 127.0.0.1:8848  ->  SSH 反向转发  ->  47.77.229.61:8848

用法：
  python server/start_tunnel.py          启动隧道并写分享链接
  python server/start_tunnel.py --link   只重写分享链接，不启动隧道
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
KEY_FILE = ROOT / "tunnel_key"
LINK = TOOLS / "share_link.txt"

TUNNEL_HOST = "47.77.229.61"
TUNNEL_PORT = 8848
TUNNEL_USER = "root"
# 公网入口走服务器上的 Caddy 反向代理，自动 HTTPS；后端仍是 8848 SSH 隧道。
PUBLIC_BASE = f"https://{TUNNEL_HOST}.nip.io/"
# HTTP 直连 8848 作为备用（部分外地网络会拦截非 80/443 端口）。
PUBLIC_HTTP_FALLBACK = f"http://{TUNNEL_HOST}:{TUNNEL_PORT}/"


def access_key() -> str:
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        return str(cfg.get("access_key") or "")
    except Exception:
        return ""


def share_url() -> str:
    key = access_key()
    return PUBLIC_BASE + ("?key=" + urllib.parse.quote(key) if key else "")


def write_link() -> str:
    TOOLS.mkdir(exist_ok=True)
    url = share_url()
    LINK.write_text(url + "\n", encoding="utf-8")
    return url


def quote_cmd(arg: str) -> str:
    """给 cmd.exe 的参数加引号；不用 list2cmdline，避免把 ^ 弄乱。"""
    if not arg:
        return '""'
    if " " in arg or '"' in arg:
        return '"' + arg.replace('"', '\\"') + '"'
    return arg


def main() -> int:
    if "--link" in sys.argv:
        url = write_link()
        print(url)
        return 0

    key = access_key()
    if not key:
        print("[错误] config.json 里没有 access_key，请先运行一次本地服务生成。")
        return 1
    if not KEY_FILE.exists():
        print(f"[错误] 找不到私钥：{KEY_FILE}")
        return 1

    TOOLS.mkdir(exist_ok=True)
    url = write_link()

    # 与可正常使用的「启动_隧道.bat」保持一致：修正私钥权限
    username = os.environ.get("USERNAME") or "Users"
    try:
        subprocess.run(
            ["icacls", str(KEY_FILE), "/inheritance:r", "/grant:r", f"{username}:R"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except Exception:
        pass

    ssh_args = [
        "ssh", "-N",
        "-R", f"0.0.0.0:{TUNNEL_PORT}:127.0.0.1:8848",
        "-i", str(KEY_FILE),
        "-o", "StrictHostKeyChecking=no",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-o", "ExitOnForwardFailure=yes",
        f"{TUNNEL_USER}@{TUNNEL_HOST}",
    ]
    ssh_line = " ".join(quote_cmd(a) for a in ssh_args)
    cmdline = (
        "title PDM Tunnel Client - keep this window OPEN & "
        "echo ============================================================ & "
        "echo   PDM Tunnel Client - keep this window OPEN & "
        "echo   外地同事访问链接见 tools\\share_link.txt & "
        "echo ============================================================ & "
        f"{ssh_line} & "
        "echo. & "
        "echo [Tunnel stopped] ssh exit code = %ERRORLEVEL% & "
        "echo 隧道断开时，请把上面的退出码告诉维护人。 & "
        "pause"
    )

    try:
        subprocess.Popen(
            ["cmd.exe", "/k", cmdline],
            cwd=str(ROOT),
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
    except Exception as e:
        print("[错误] 启动隧道窗口失败：", e)
        return 1

    print("隧道窗口已启动，请不要关闭那个窗口。")
    print("完整分享链接（含访问口令）：")
    print(url)
    print(f"也已写入：{LINK}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
