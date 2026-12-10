"""启动 localhost.run 隧道，并把带访问口令的完整分享链接写入 tools/share_link.txt。

用法：双击上层目录的「启动外地访问.bat」，或运行 python server/start_tunnel.py
前置条件：本地查料服务 8848 已启动；config.json 里已有 access_key。
"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
LOG = TOOLS / "localhost-run.log"
LINK = TOOLS / "share_link.txt"


def access_key() -> str:
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        return str(cfg.get("access_key") or "")
    except Exception:
        return ""


def main() -> int:
    TOOLS.mkdir(exist_ok=True)
    key = access_key()
    if not key:
        print("[错误] config.json 里没有 access_key，请先运行一次本地服务生成。")
        return 1

    log = LOG.open("w", encoding="utf-8")
    cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=NUL",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=10",
        "-o", "TCPKeepAlive=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-R", "80:127.0.0.1:8848",
        "nokey@localhost.run",
    ]
    try:
        subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                         creationflags=subprocess.CREATE_NEW_CONSOLE)
    except Exception as e:
        print("[错误] 启动隧道失败:", e)
        return 1
    log.close()

    for _ in range(40):
        time.sleep(1)
        try:
            text = LOG.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        m = re.search(r"https://[A-Za-z0-9._-]+\.app\.lhr\.life", text)
        if m:
            url = m.group(0) + "/?key=" + key
            LINK.write_text(url + "\n", encoding="utf-8")
            print("=" * 62)
            print("  外地同事访问链接：")
            print("  " + url)
            print("  已写入：" + str(LINK))
            print("  请保持隧道窗口和本地查料服务运行。")
            print("=" * 62)
            return 0
    print("[错误] 隧道启动超时，请查看：" + str(LOG))
    return 1


if __name__ == "__main__":
    sys.exit(main())
