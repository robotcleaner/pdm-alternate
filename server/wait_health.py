"""等待本地查料服务就绪。

用法：
  python server/wait_health.py           # 最多等 40 秒
  python server/wait_health.py --once    # 只检查一次，不等待

配置访问口令后，/api/health 也需要 ?key=，这里会自动从 config.json 读取。
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import time
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("PDM_BOT_PORT", "8848"))


def access_key() -> str:
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        return str(cfg.get("access_key") or "")
    except Exception:
        return ""


def main() -> int:
    once = "--once" in sys.argv
    url = f"http://127.0.0.1:{PORT}/api/health"
    key = access_key()
    if key:
        url += "?key=" + urllib.parse.quote(key)

    tries = 1 if once else 80
    for i in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=1) as r:
                if r.status == 200:
                    data = json.loads(r.read().decode("utf-8", "ignore"))
                    if data.get("ok") is True:
                        print("")
                        return 0
        except Exception:
            pass
        if not once and i % 10 == 0:
            print(".", end="", flush=True)
        time.sleep(0.5)

    print(f"[错误] 本地服务未就绪：{url.split('?')[0]}")
    if not once:
        print("       请查看另一个标题为 PDM Bot 的黑色窗口里的报错。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
