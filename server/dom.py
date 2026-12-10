"""
PDM 页面 DOM 读写层
====================
比截图 OCR 稳得多：直接读表格行文本、按文字找元素点击。
Windchill 是 SPA，class 名不可靠，所以这里全部按「文字内容 + 可见性」定位，
不写死任何 class / id。同时兼容 iframe 嵌套（Windchill 部分页面在 iframe 里）。
"""
from __future__ import annotations

import json
import re
from typing import Optional

# ------------------------------------------------------------------ JS 片段

JS_TEXT = """
() => {
  const t = document.body ? document.body.innerText : '';
  return t || '';
}
"""

# 表格行：同时兼容 <table> 和 role=row 的 div 网格；只取可见行
# 关键：空单元格必须占位（cells 里存空串），否则列索引会整体错位，
# 表头算出来的「编号/名称」列就会指到隔壁列上。
JS_ROWS = """
() => {
  const out = [];
  const seen = Object.create(null);   // 不能用 Set：该页面覆盖了原生 Set

  const vis = el => {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    return true;
  };
  const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
  // innerText 对隐藏元素返回空串，退到 textContent（Windchill 常用隐藏 span 存列名）
  const cellText = el => clean(el.innerText) || clean(el.textContent);
  const push = (vals) => {
    const kept = vals.filter(v => v);
    const txt = kept.join(' | ');
    if (!txt || txt.length < 2) return;
    if (seen[txt]) return;
    seen[txt] = 1;
    out.push({ text: txt, cells: vals });
  };

  // ① ExtJS 3 网格（Windchill 主流结构）
  document.querySelectorAll('.x-grid3-row').forEach(row => {
    if (!vis(row)) return;
    const vals = [];
    row.querySelectorAll('.x-grid3-cell-inner').forEach(c => vals.push(cellText(c)));
    if (vals.length) push(vals);
  });

  // ② 现代 ARIA 网格
  document.querySelectorAll('[role="row"]').forEach(row => {
    if (!vis(row)) return;
    const vals = [];
    row.querySelectorAll('[role="gridcell"], [role="cell"], [role="columnheader"]')
       .forEach(c => vals.push(cellText(c)));
    if (vals.length) push(vals);
  });

  // ③ 普通表格（跳过已由 ① 处理的行）
  document.querySelectorAll('table tr').forEach(tr => {
    if (tr.closest('.x-grid3-row')) return;
    if (!vis(tr)) return;
    const cells = tr.querySelectorAll('td, th');
    const vals = [];
    if (cells.length) {
      cells.forEach(c => vals.push(cellText(c)));
    } else {
      const v = cellText(tr);
      if (v) vals.push(v);
    }
    if (vals.length) push(vals);
  });

  return JSON.stringify(out);
}
"""

# 注意：绝不能给 page.evaluate 传参数——该页面覆盖了原生 Map.prototype.set，
# Playwright 的参数句柄序列化会直接抛 "refs.set is not a function"。
# 因此这里把参数以 JSON 字面量拼进脚本源码。
JS_CLICK = """
() => {
  const needle = __NEEDLE__, exact = __EXACT__, mode = __MODE__;
  const norm = s => (s || '').replace(/\\s+/g, '').toLowerCase();
  const target = norm(needle);
  if (!target) return null;

  const vis = el => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return null;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') return null;
    if (r.bottom < 0 || r.top > innerHeight + 400) return null;
    return r;
  };

  let best = null, bestScore = -1;
  const all = document.querySelectorAll('a, button, span, div, td, li, label, [role="link"], [role="button"]');
  for (const el of all) {
    let s = norm(el.innerText || el.getAttribute('title') || el.getAttribute('alt') || '');
    if (!s) continue;
    let hit = exact ? (s === target) : s.includes(target);
    if (!hit) continue;
    const r = vis(el);
    if (!r) continue;
    // 打分：文字越接近目标越好；子节点越少越好（更精确）；靠上优先
    let score = 0;
    if (s === target) score += 100;
    score -= Math.min(60, (s.length - target.length));
    score -= el.children.length * 6;
    if (r.top < 200) score += 8;
    if (el.tagName === 'A' || el.tagName === 'BUTTON') score += 10;
    if (el.tagName === 'DIV' && el.children.length > 0) score -= 8;
    if (score > bestScore) { bestScore = score; best = el; }
  }
  if (!best) return null;

  best.scrollIntoView({ block: 'center', inline: 'center' });
  const r = best.getBoundingClientRect();
  const info = {
    x: Math.round(r.left + r.width / 2),
    y: Math.round(r.top + r.height / 2),
    tag: best.tagName,
    text: (best.innerText || '').slice(0, 80).replace(/\\s+/g, ' '),
  };
  if (mode === 0) {
    try { best.click(); } catch (e) {}
  } else if (mode === 1) {
    try {
      const opt = { bubbles: true, cancelable: true, view: window,
                    clientX: info.x, clientY: info.y };
      ['pointerdown','mousedown','pointerup','mouseup','click'].forEach(t => {
        const E = (t.indexOf('pointer') === 0 && window.PointerEvent) ? PointerEvent : MouseEvent;
        best.dispatchEvent(new E(t, opt));
      });
    } catch (e) {}
  }
  // mode === 2：只返回坐标，由调用方用真实鼠标点击（ExtJS 只认真实事件）
  return JSON.stringify(info);
}
"""

JS_GRIDS = """
() => {
  const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
  const cellText = el => clean(el.innerText) || clean(el.textContent);
  const out = [];
  const seen = Object.create(null);

  // Windchill 把列名放在 <span class="hiddenHeader"> 里（innerText 取不到），
  // 其次才是可见文本，最后退到 ext:qtip="按 编号 排序"。
  const hdText = hd => {
    const hh = hd.querySelector('.hiddenHeader');
    let t = hh ? clean(hh.textContent) : '';
    if (!t) t = cellText(hd);
    if (!t) {
      const q = hd.getAttribute('ext:qtip') || '';
      t = clean(q.replace(/^按\\s*/, '').replace(/\\s*排序$/, ''));
    }
    return t;
  };

  const push = (headers, rows) => {
    if (!headers.length && !rows.length) return;
    const key = headers.join('~') + '#' + rows.length + '#' +
                (rows[0] ? rows[0].join('~') : '');
    if (seen[key]) return;
    seen[key] = 1;
    out.push({ headers: headers, rows: rows });
  };

  // ① ExtJS 3 网格：表头 td 与单元格索引一一对齐（空单元格也占位）
  document.querySelectorAll('.x-grid3').forEach(view => {
    const r = view.getBoundingClientRect();
    if (r.width < 50 || r.height < 20) return;
    const headers = [];
    view.querySelectorAll('.x-grid3-header .x-grid3-hd').forEach(hd => headers.push(hdText(hd)));
    const rows = [];
    view.querySelectorAll('.x-grid3-row').forEach(row => {
      const vals = [];
      row.querySelectorAll('.x-grid3-cell-inner').forEach(c => vals.push(cellText(c)));
      if (vals.length) rows.push(vals);
    });
    push(headers, rows);
  });

  // ② 普通表格兜底
  document.querySelectorAll('table').forEach(tb => {
    if (tb.closest('.x-grid3')) return;
    const r = tb.getBoundingClientRect();
    if (r.width < 50 || r.height < 20) return;
    const headers = [];
    tb.querySelectorAll('thead tr:first-child th, thead tr:first-child td')
      .forEach(h => headers.push(cellText(h)));
    const rows = [];
    tb.querySelectorAll('tbody tr').forEach(tr => {
      const vals = [];
      tr.querySelectorAll('td').forEach(td => vals.push(cellText(td)));
      if (vals.length) rows.push(vals);
    });
    push(headers, rows);
  });

  return JSON.stringify(out);
}
"""

JS_ACTIVE = """
() => {
  const out = [];
  document.querySelectorAll('.x-tab-strip-active .x-tab-strip-text').forEach(e => {
    const t = (e.innerText || e.textContent || '').replace(/\\s+/g, '').trim();
    if (t) out.push(t);
  });
  return JSON.stringify(out);
}
"""

JS_INPUTS = """
() => {
  const out = [];
  const ins = document.querySelectorAll('input, textarea');
  for (const i of ins) {
    const r = i.getBoundingClientRect();
    const st = getComputedStyle(i);
    if (st.display === 'none' || st.visibility === 'hidden') continue;
    if (r.width < 30 || r.height < 8) continue;
    out.push({
      x: Math.round(r.left + r.width / 2),
      y: Math.round(r.top + r.height / 2),
      w: Math.round(r.width), h: Math.round(r.height),
      type: i.type || '', ph: i.placeholder || '',
      name: i.name || '', id: i.id || '',
      cls: (i.className || '').toString().slice(0, 90),
      val: i.value || ''
    });
  }
  out.sort((a, b) => (a.y - b.y) || (a.x - b.x));
  return JSON.stringify(out);
}
"""

# 滚动容器定位 / 滚动。
# Windchill 的网格是「缓冲渲染」：DOM 里为每一行都留了壳（.x-grid3-row），
# 但只有视口附近的行才真正填了文本。想读全量就必须滚动，让 ExtJS 把行填出来。
JS_SCROLLER = """
() => {
  let best = null, bestDh = 0;
  document.querySelectorAll('.x-grid3-scroller, .x-grid3-body').forEach(e => {
    const dh = e.scrollHeight - e.clientHeight;
    if (dh > bestDh) { bestDh = dh; best = e; }
  });
  if (!best) return 'null';
  const r = best.getBoundingClientRect();
  return JSON.stringify({
    cx: Math.round(r.left + r.width / 2),
    cy: Math.round(r.top + r.height / 2),
    sh: best.scrollHeight, ch: best.clientHeight, top: best.scrollTop
  });
}
"""

JS_SCROLL_TO = """
() => {
  let best = null, bestDh = 0;
  document.querySelectorAll('.x-grid3-scroller, .x-grid3-body').forEach(e => {
    const dh = e.scrollHeight - e.clientHeight;
    if (dh > bestDh) { bestDh = dh; best = e; }
  });
  if (!best) return 'null';
  best.scrollTop = __Y__;
  return JSON.stringify({top: best.scrollTop, sh: best.scrollHeight, ch: best.clientHeight});
}
"""

# 跨 frame 正则抓取：Windchill 的工具栏计数（「共 N 个对象」）在网格所在的
# iframe 里，主框架文本里没有，必须逐 frame 抓。
JS_FIND_RE = """
() => {
  const t = document.body ? (document.body.innerText || '') : '';
  const re = new RegExp(__PAT__, 'g');
  const out = [];
  let m;
  while ((m = re.exec(t)) !== null) {
    out.push(m[0]);
    if (out.length > 20) break;
  }
  return JSON.stringify(out);
}
"""

JS_TABS = """() => {
  const out = [];
  const sel = 'a, [role="tab"], .tab, .x-tab, li, span, div';
  const nodes = document.querySelectorAll(sel);
  const seen = Object.create(null);
  for (const n of nodes) {
    if (n.children.length > 1) continue;
    const t = (n.innerText || '').replace(/\\s+/g, '').trim();
    if (!t || t.length > 8) continue;
    if (!/(结构|使用情况|使用|详情|属性|相关对象|变更|文档|BOM)/.test(t)) continue;
    const r = n.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) continue;
    if (r.top > 420) continue;
    if (seen[t]) continue;
    seen[t] = 1;
    out.push({ text: t, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) });
  }
  return JSON.stringify(out);
}
"""


class Dom:
    """在 page 的所有 frame 上执行 DOM 查询"""

    def __init__(self, page):
        self.page = page

    # ---- frame 遍历 ----
    def frames(self):
        try:
            fr = [self.page.main_frame] + [f for f in self.page.frames if f != self.page.main_frame]
        except Exception:
            fr = [self.page.main_frame]
        return fr

    @staticmethod
    def _loads(raw):
        """
        该页面（ExtJS/旧版 JS）会破坏 Playwright 的对象序列化，
        直接返回数组会变成 None，所以 JS 侧统一 JSON.stringify，这里解析。
        """
        if raw is None:
            return None
        if isinstance(raw, str):
            raw = raw.strip()
            if not raw or raw == "null":
                return None
            try:
                return json.loads(raw)
            except Exception:
                return None
        return raw

    def _eval_all(self, js: str):
        """在所有 frame 上执行，返回 (frame, result) 列表。
        注意：不传参数给 evaluate（见 JS_CLICK 上方说明）。"""
        out = []
        for f in self.frames():
            try:
                r = f.evaluate(js)
            except Exception:
                continue
            r = self._loads(r)
            if r:
                out.append((f, r))
        return out

    # ---- 读 ----
    def text(self) -> str:
        """页面可见文本。

        注意不能按「取最长」：Windchill 详情页里某些 iframe 的 innerText 会是
        几 MB 的脚本转储（既慢又没意义），而最长的未必是主界面。
        也不能硬性要求长度 > 200：列表页/登录页本身就很短。
        策略：主框架优先（只要非空），否则取「合理长度内」最长的那个。
        """
        main_t = ""
        best = ""
        for f in self.frames():
            try:
                t = f.evaluate(JS_TEXT) or ""
            except Exception:
                continue
            if not isinstance(t, str) or not t.strip():
                continue
            if f == self.page.main_frame:
                main_t = t
                continue
            if len(t) < 400_000 and len(t) > len(best):
                best = t
        return main_t or best

    def rows(self) -> list[dict]:
        """所有 frame 的表格行合并去重（DOM 顺序即视觉顺序）"""
        merged: list[dict] = []
        seen = set()
        for f in self.frames():
            try:
                rs = self._loads(f.evaluate(JS_ROWS)) or []
            except Exception:
                continue
            for r in rs:
                key = r.get("text", "")
                if not key or key in seen:
                    continue
                seen.add(key)
                merged.append(r)
        return merged

    def inputs(self) -> list[dict]:
        best: list[dict] = []
        for f in self.frames():
            try:
                ins = self._loads(f.evaluate(JS_INPUTS)) or []
            except Exception:
                continue
            if len(ins) > len(best):
                best = ins
        return best

    def active_tabs(self) -> list[str]:
        """当前处于激活状态的页签文字"""
        best: list[str] = []
        for f in self.frames():
            try:
                ts = self._loads(f.evaluate(JS_ACTIVE)) or []
            except Exception:
                continue
            if len(ts) > len(best):
                best = ts
        return best

    def grids(self) -> list[dict]:
        """所有可见网格：[{headers:[...], rows:[[cell,...]]}]

        注意：必须跨 frame 合并。之前这里是「取网格数量最多的那个 frame」，
        而 Windchill 详情页里「快速链接」等面板所在的 frame 往往有更多小网格，
        结果把真正含数据的结构/使用情况网格整段丢掉（表头读成空）。
        """
        merged: list[dict] = []
        seen = set()
        for f in self.frames():
            try:
                gs = self._loads(f.evaluate(JS_GRIDS)) or []
            except Exception:
                continue
            for g in gs:
                key = (tuple(g.get("headers") or []),
                       len(g.get("rows") or []),
                       tuple((g.get("rows") or [[""]])[0][:3]))
                if key in seen:
                    continue
                seen.add(key)
                merged.append(g)
        return merged

    # ---- 滚动 ----
    def scroller(self) -> Optional[dict]:
        """当前页面内容最多的滚动容器 {cx,cy,sh,ch,top}"""
        best = None
        for f in self.frames():
            try:
                r = self._loads(f.evaluate(JS_SCROLLER))
            except Exception:
                continue
            if isinstance(r, dict) and (best is None or r.get("sh", 0) > best.get("sh", 0)):
                best = r
        return best

    def scroll_to(self, y: int) -> Optional[dict]:
        """把滚动容器滚到指定位置，返回 {top,sh,ch}"""
        js = JS_SCROLL_TO.replace("__Y__", str(int(y)))
        for f in self.frames():
            try:
                r = self._loads(f.evaluate(js))
            except Exception:
                continue
            if isinstance(r, dict):
                return r
        return None

    @staticmethod
    def col(headers: list, *cands, default=None):
        """按表头名找列索引

        先精确匹配，再退到包含匹配：结构表的表头里有「首次使用项目编号」
        「标准名称」，直接按包含找会把「编号」「名称」指到隔壁列上。
        """
        hs = [re.sub(r"[:：\s]+$", "", (h or "").strip()) for h in (headers or [])]
        for c in cands:
            for i, h in enumerate(hs):
                if h == c:
                    return i
        for c in cands:
            for i, h in enumerate(hs):
                if c in h:
                    return i
        return default

    @staticmethod
    def cell(row: list, idx, default="") -> str:
        if idx is None or idx < 0 or idx >= len(row):
            return default
        return (row[idx] or "").strip()

    def find_all(self, pattern: str) -> list[str]:
        """在所有 frame 里用正则抓匹配文本，合并去重"""
        js = JS_FIND_RE.replace("__PAT__", json.dumps(pattern, ensure_ascii=False))
        out: list[str] = []
        seen = set()
        for _f, hits in self._eval_all(js):
            for h in hits or []:
                if h and h not in seen:
                    seen.add(h)
                    out.append(h)
        return out

    def tabs(self) -> list[dict]:
        best: list[dict] = []
        for f in self.frames():
            try:
                ts = self._loads(f.evaluate(JS_TABS)) or []
            except Exception:
                continue
            if len(ts) > len(best):
                best = ts
        return best

    # ---- 写 ----
    def click_text(self, needle: str, exact: bool = False, mode: int = 0) -> Optional[dict]:
        """
        按文字点击，返回 {x,y,tag,text}；点不到返回 None
        mode=0 原生 click；mode=1 派发完整鼠标事件序列（原生点击无效时用）
        """
        js = (JS_CLICK
              .replace("__NEEDLE__", json.dumps(needle, ensure_ascii=False))
              .replace("__EXACT__", "true" if exact else "false")
              .replace("__MODE__", str(int(mode))))
        hits = self._eval_all(js)
        if not hits:
            return None
        # 优先主 frame
        hits.sort(key=lambda h: 0 if h[0] == self.page.main_frame else 1)
        return hits[0][1]

    def click_xy(self, x: int, y: int):
        self.page.mouse.click(x, y)

    def type_into(self, x: int, y: int, text: str):
        self.page.mouse.click(x, y)
        self.page.wait_for_timeout(220)
        self.page.keyboard.press("Control+A")
        self.page.keyboard.press("Delete")
        self.page.wait_for_timeout(100)
        self.page.keyboard.type(text, delay=35)
        self.page.wait_for_timeout(250)

    # ---- 工具 ----
    @staticmethod
    def pick_search_input(inputs: list[dict]) -> Optional[dict]:
        """挑出顶部全局搜索框：优先 placeholder 含搜索/Search 且位置靠上的"""
        cands = [i for i in inputs if i["y"] < 260 and i["w"] > 90]
        if not cands:
            cands = [i for i in inputs if i["w"] > 90]
        if not cands:
            return None

        def score(i):
            s = 0
            if re.search(r"搜索|search|查找|关键字", (i["ph"] or "") + (i["name"] or "") + (i["id"] or ""), re.I):
                s += 100
            if i["type"] in ("search", "text", ""):
                s += 5
            if i["y"] < 120:
                s += 20
            s += min(30, i["w"] // 20)
            return s

        return max(cands, key=score)

    @staticmethod
    def pick_table_filter_input(inputs: list[dict]) -> Optional[dict]:
        """挑出使用情况表格自带的「在树中查找」筛选框。

        不能只按「最靠右下」选：Windchill 页面右下角还有别的输入框
        （注释、批注等），选错后输入完全无效。 Windchill 的筛选框
        id/name 固定为 whereUsed.view.fitTextField，优先精确匹配。
        """
        for i in inputs:
            key = (i.get("id") or "") + " " + (i.get("name") or "")
            if "whereUsed.view.fitTextField" in key:
                return i
        cands = [i for i in inputs if i["y"] > 150 and i["w"] >= 80]
        if not cands:
            cands = [i for i in inputs if i["w"] >= 80]
        if not cands:
            return None
        # 退而求其次：文字提示是「在树中查找」的
        for i in cands:
            if "在树中查找" in (i.get("val") or ""):
                return i
        return max(cands, key=lambda i: i["y"] * 2 + i["x"])
