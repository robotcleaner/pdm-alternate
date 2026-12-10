"""
PDM 界面识别层：截图 → Windows OCR → 找到目标文字坐标 → 点击定位
不依赖 CSS 选择器，PDM 改版也能用。
"""
from __future__ import annotations

import json
import os
import subprocess
from typing import Optional

HERE = os.path.dirname(os.path.abspath(__file__))
PS1 = os.path.join(HERE, "ocr.ps1")


class Item:
    __slots__ = ("text", "x", "y", "w", "h")

    def __init__(self, text, x, y, w, h):
        self.text, self.x, self.y, self.w, self.h = text, x, y, w, h

    @property
    def cx(self):
        return int(self.x + self.w / 2)

    @property
    def cy(self):
        return int(self.y + self.h / 2)

    def __repr__(self):
        return f"<{self.text!r} {self.cx},{self.cy}>"


class Shot:
    """一次页面识别结果的封装"""

    def __init__(self, items: list[Item], width: int, height: int):
        self.items = items
        self.width = width
        self.height = height
        self.scale = 1.0          # 截图像素 / CSS 像素（高分屏 > 1）
        self.rows = self._build_rows()

    def css(self, pos):
        """把截图坐标换算成页面 CSS 坐标（鼠标点击用）"""
        if not pos:
            return None
        s = self.scale or 1.0
        return (int(pos[0] / s), int(pos[1] / s))

    def _build_rows(self):
        """把词块按 y 聚类成行，行内按 x 排序"""
        rows: list[list[Item]] = []
        for it in sorted(self.items, key=lambda i: (i.cy, i.x)):
            placed = False
            for r in rows:
                mid = sum(t.cy for t in r) / len(r)
                if abs(it.cy - mid) <= max(6, it.h * 0.6):
                    r.append(it)
                    placed = True
                    break
            if not placed:
                rows.append([it])
        for r in rows:
            r.sort(key=lambda i: i.x)
        return rows

    # ---- 文本操作 ----
    @staticmethod
    def _norm(s: str) -> str:
        return "".join(s.split()).lower()

    def row_text(self, row: list[Item]) -> str:
        return "".join(t.text for t in row)

    def find_text(self, needle: str, exact: bool = False) -> Optional[Item]:
        """在词块级别找（适合长串料号）"""
        n = self._norm(needle)
        for it in self.items:
            t = self._norm(it.text)
            if (t == n) if exact else (n in t):
                return it
        return None

    def find_in_row(self, needle: str) -> Optional[tuple[int, int]]:
        """
        行级查找：OCR 常把中文拆成单字、料号拆成几段，
        这里把整行拼起来再匹配，返回命中位置的中心坐标。
        """
        n = self._norm(needle)
        if not n:
            return None
        # 先试词块级
        it = self.find_text(needle)
        if it:
            return it.cx, it.cy
        # 再试行级
        for row in self.rows:
            joined = self._norm(self.row_text(row))
            if n in joined:
                # 命中位置按字符数比例估算 x
                idx = joined.index(n)
                ratio = (idx + len(n) / 2) / max(1, len(joined))
                x0 = row[0].x
                x1 = row[-1].x + row[-1].w
                x = int(x0 + (x1 - x0) * ratio)
                y = int(sum(t.cy for t in row) / len(row))
                return x, y
        return None

    def rows_with(self, needle: str) -> list[list[Item]]:
        n = self._norm(needle)
        return [r for r in self.rows if n in self._norm(self.row_text(r))]

    def rows_matching(self, pattern) -> list[list[Item]]:
        """用正则匹配整行"""
        out = []
        for r in self.rows:
            if pattern.search(self.row_text(r)):
                out.append(r)
        return out

    def dump(self, limit=120) -> str:
        lines = []
        for r in self.rows[:limit]:
            lines.append(f"  y={r[0].cy:4d} | {self.row_text(r)}")
        return "\n".join(lines)


class Ocr:
    def __init__(self, workdir: Optional[str] = None):
        self.workdir = workdir or os.path.join(os.environ.get("TEMP", "."), "pdm_ocr")
        os.makedirs(self.workdir, exist_ok=True)
        self._n = 0

    def read_page(self, page) -> Shot:
        self._n += 1
        p = os.path.join(self.workdir, f"s{self._n % 6}.png")
        page.screenshot(path=p)
        vp = page.viewport_size or {"width": 1920, "height": 1080}
        s = Shot(self._read_file(p), vp["width"], vp["height"])
        try:
            from PIL import Image
            with Image.open(p) as im:
                iw = im.size[0]
            if iw and vp.get("width"):
                s.scale = iw / float(vp["width"])
        except Exception:
            pass
        return s

    def _read_file(self, path: str) -> list[Item]:
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-Command",
                 "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
                 f"& '{PS1}' -img '{path}'"],
                capture_output=True, timeout=45,
            )
            raw = (r.stdout or b"").decode("utf-8-sig", errors="replace").strip()
            if not raw or raw == "[]":
                return []
            data = json.loads(raw)
            if isinstance(data, dict):
                data = [data]
            return [Item(d["text"], d["x"], d["y"], d["w"], d["h"]) for d in data]
        except Exception:
            return []


_OCR: Optional[Ocr] = None


def get_ocr() -> Ocr:
    global _OCR
    if _OCR is None:
        _OCR = Ocr()
    return _OCR
