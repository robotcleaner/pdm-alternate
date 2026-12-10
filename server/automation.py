"""
PDM 售后替代料自动查找 —— 自动化主逻辑
=======================================
流程（对应实际业务规则）：
  1. 顶部搜索框搜 2002 售后料号 → 打开详情
  2. 读「结构」页签下阶：包材忽略，取硬件料号
  3. 搜硬件料号 → 打开详情 → 「使用情况」页签
  4. 表格里筛出 2002 / 2001 → 只要与硬件料号同属一个使用情况，均列为替代料；名称仅展示

定位方式：DOM 优先（ExtJS 网格按表头列定位），失败才回退截图 OCR + 坐标点击。
真实页面要点（已实测确认）：
  - 搜索框 name = gloabalSearchField（PDM 自身就这么拼）
  - 网格是 ExtJS 3：.x-grid3-row / .x-grid3-cell-inner，表头与单元格索引一一对齐
  - 列顺序：编号 | 版本 | 上下文 | 名称 | 位置 | 状态 | ...
  - 该页面会破坏 Playwright 的对象序列化，且覆盖了原生 Set，故 JS 侧统一 JSON.stringify
"""
from __future__ import annotations

import os
import re
import time
from typing import Callable, Optional

from dom import Dom
from vision import get_ocr

# 料号规则
RE_200X = re.compile(r"\b(200[12]\d{8,12})\b")
RE_CODE = re.compile(r"\b([A-Z]{0,4}\d{4,16})\b")

PACK_HINTS = ["包材", "外箱", "泡棉", "纸箱", "说明书", "彩盒", "包装", "标签", "胶袋", "珍珠棉"]
HW_HINTS = ["水泵", "电机", "马达", "风机", "发热", "加热", "硬件", "泵", "组件", "模组", "主板", "电源"]
# 生产辅料/耗材：跟着结构一起出现，但不是可替换的硬件件（润滑油、焊锡丝、密封胶…）
CONSUM_HINTS = ["生产辅料", "油脂", "润滑脂", "润滑油", "焊锡", "密封胶", "热缩管",
                "胶水", "胶带", "硅脂", "锡丝", "清洗剂", "酒精", "绝缘油"]

LOGIN_HINTS = ["登录", "用户名", "密码", "sign in", "login", "sso", "unauthorized"]
APP_HINTS = ["搜索(S)", "浏览(W)", "导航器", "欢迎", "搜索结果", "结构", "所有类型"]

DBG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "debug")

# 直接从 ExtJS store 读全量记录。
# Windchill 的网格是「缓冲渲染」：DOM 里只有视口附近几十行有文字，
# 千行大树靠滚动拼回来既慢又会漏行。而 ExtJS 的 store 里其实已经有
# 服务端返回的完整记录集，用 store 读可以一次拿全，且不受滚动影响。
# 注意：不能用 Set / Map / 给 evaluate 传参，页面覆盖了原生实现。
JS_USAGE_STORE = """
() => {
  const out = [];
  try {
    if (!window.Ext || !Ext.ComponentMgr || !Ext.ComponentMgr.all) {
      return JSON.stringify([]);
    }
    Ext.ComponentMgr.all.each(function (c) {
      try {
        if (!c.getStore) return;
        const st = c.getStore();
        if (!st || !st.getRange || !st.getCount) return;
        const n = st.getCount();
        if (!n || n < 1 || n > 50000) return;
        const recs = st.getRange(0, n - 1);
        if (!recs || !recs.length || !recs[0].data) return;
        const keys = Object.keys(recs[0].data);
        const pick = function (re) {
          for (const k of keys) if (re.test(k)) return k;
          return '';
        };
        const ck = pick(/(number|编号|partnumber|itemid|^id$)/i);
        const nk = pick(/(^name$|名称)/i);

        // Windchill 的 number 不是字符串，而是
        // {gui: {html: '<img .../> 200201000006', comparable: 'Z200201000006'}, renderer: fn}
        const codeOf = function (v) {
          if (v === null || v === undefined) return '';
          if (typeof v === 'string' || typeof v === 'number') return String(v).trim();
          if (typeof v === 'object') {
            const g = v.gui || v;
            if (typeof g === 'string') return g.trim();
            if (typeof g.comparable === 'string') {
              return g.comparable.replace(/^Z(?=\\d)/, '').trim();
            }
            if (typeof g.html === 'string') {
              const m = g.html.match(/[A-Z]{0,4}\\d{8,16}/);
              if (m) return m[0];
            }
          }
          return '';
        };

        const rows = [];
        for (const r of recs) {
          const d = r.data || {};
          const code = ck ? codeOf(d[ck]) : '';
          if (!code) continue;
          const name = nk ? String(d[nk] || '') : '';
          rows.push([code, name]);
        }
        if (rows.length) out.push({id: String(c.id || ''), n: rows.length, rows: rows});
      } catch (e) {}
    });
  } catch (e) {}
  // 优先使用情况树（whereUsed.view），其次按 2002/2001 命中数与行数打分
  let best = null, bestScore = -1;
  for (const g of out) {
    let hit = 0;
    for (const r of g.rows) if (/^200[12]/.test(r[0])) hit++;
    let s = hit * 1000 + g.n;
    if (/whereUsed/i.test(g.id)) s += 1000000;
    if (s > bestScore) { bestScore = s; best = g; }
  }
  const rows = best ? best.rows : [];
  return JSON.stringify(rows.map(function (r) {
    return {code: r[0], name: r[1], text: r[0] + ', ' + r[1]};
  }));
}
"""


class PdmError(Exception):
    pass


class NeedsLogin(PdmError):
    pass


def norm_name(s: str) -> str:
    """名称归一化：去空白/标点/版本号/(SKU)，用于比对"""
    s = (s or "").strip()
    s = re.sub(r"[（(]\s*(?:SKU|SKU\s*物料)\s*[)）]", "", s, flags=re.I)
    s = re.sub(r"\s+[A-Za-z]\.\d+(?:\.\d+)*\s*$", "", s)
    s = re.sub(r"[\s\u3000,，、|｜:：;；\-—_/\\]+", "", s)
    return s


def classify_parts(parts: list[dict], parent_code: str) -> tuple[list[dict], list[dict]]:
    """把结构下阶分成「硬件」和「包材」两类（包材要被忽略）"""
    hw, pack = [], []
    for p in parts:
        if not p["code"] or p["code"] == parent_code:
            continue
        txt = p["text"]
        name = p["name"]
        # 业务规则：只要出现「包材」类字样就归包材，哪怕名称里也带「水泵」
        #（视频里 P2106「售后水泵组件 包材组件」就是这种，必须忽略）
        if any(h in txt for h in PACK_HINTS):
            pack.append(p)
        # 生产辅料（润滑油/焊锡丝/密封胶/热缩管…）不是可替换的硬件件
        elif any(h in name for h in CONSUM_HINTS):
            continue
        elif any(h in txt for h in HW_HINTS) or p["code"].startswith(("04", "03")):
            hw.append(p)
    # 名称里带「组件/水泵/电机」的优先当硬件件，避免先命中一个 04 辅料
    hw.sort(key=lambda x: (0 if any(h in x["name"] for h in HW_HINTS) else 1, x["code"]))
    return hw, pack


class PdmBot:
    def __init__(self, page, on_stage: Optional[Callable[[str], None]] = None,
                 on_page: Optional[Callable[[object], None]] = None):
        self.page = page
        self.dom = Dom(page)
        self.ocr = get_ocr()
        self.on_stage = on_stage or (lambda s: None)
        self.on_page = on_page or (lambda p: None)

    # ------------------------------------------------------------ 基础
    def stage(self, msg: str):
        self.on_stage(msg)

    def wait(self, s: float):
        self.page.wait_for_timeout(int(s * 1000))

    def _adopt_new_page(self, before: list) -> bool:
        """PDM 可能在新标签页打开详情，这里接管新页面"""
        try:
            ctx = self.page.context
            new = [p for p in ctx.pages if p not in before]
        except Exception:
            return False
        if not new:
            return False
        self.page = new[-1]
        self.dom = Dom(self.page)
        self.on_page(self.page)
        try:
            self.page.bring_to_front()
        except Exception:
            pass
        self.wait(2.0)
        return True

    def save_debug(self, tag: str) -> str:
        try:
            os.makedirs(DBG, exist_ok=True)
            ts = time.strftime("%H%M%S")
            png = os.path.join(DBG, f"{tag}_{ts}.png")
            self.page.screenshot(path=png, full_page=False)
            txt = os.path.join(DBG, f"{tag}_{ts}.txt")
            with open(txt, "w", encoding="utf-8") as f:
                f.write("URL: " + (self.page.url or "") + "\n\n")
                f.write(self.dom.text())
                f.write("\n\n===== GRIDS =====\n")
                for g in self.dom.grids():
                    f.write("headers: " + str(g.get("headers")) + "\n")
                    for r in g.get("rows", [])[:40]:
                        f.write("  " + " | ".join(r) + "\n")
            return png
        except Exception:
            return ""

    def ocr_shot(self):
        try:
            return self.ocr.read_page(self.page)
        except Exception:
            return None

    # ------------------------------------------------------------ 登录
    def ensure_login(self):
        url = (self.page.url or "").lower()
        txt = self.dom.text()
        if url.startswith("chrome-error://") or "ERR_CONNECTION" in txt \
                or "ERR_BLOCKED_BY_CLIENT" in txt or "拒绝连接" in txt:
            raise PdmError("PDM 打不开（连接被拒绝）。请确认在自动化 Edge 窗口里能打开 PDM，"
                           "并注意当前服务器只开放 http://，不要用 https://")
        low = txt.lower()
        if any(h in low for h in LOGIN_HINTS) and not any(k in txt for k in APP_HINTS):
            raise NeedsLogin("PDM 未登录或账号密码不对，请检查 config.json 里的账号")
        if not txt.strip():
            self.wait(3)
            txt = self.dom.text()
            if not txt.strip():
                raise PdmError("页面空白，可能网络不通或 PDM 未响应")

    # ------------------------------------------------------------ 网格
    def _grids(self) -> list[dict]:
        return [g for g in self.dom.grids() if g.get("rows")]

    def _best_grid(self, *required_cols, min_rows: int = 1) -> Optional[dict]:
        """挑出含指定列的网格（列名用精确优先匹配）"""
        cands = []
        for g in self._grids():
            if len(g.get("rows") or []) < min_rows:
                continue
            h = g.get("headers") or []
            if required_cols and any(Dom.col(h, c) is None for c in required_cols):
                continue
            cands.append(g)
        if not cands:
            return None
        return max(cands, key=lambda g: len(g["rows"]))

    def _col(self, g: dict, *names, default=None):
        return Dom.col(g.get("headers") or [], *names, default=default)

    # ------------------------------------------------- 表格解析（含兜底）
    @staticmethod
    def _looks_like_code(s: str) -> bool:
        """料号可能是纯数字（20020100005421）也可能是字母+数字（030300AA016566）"""
        s = (s or "").strip()
        if not re.fullmatch(r"[0-9A-Za-z]{8,24}", s):
            return False
        return len(re.sub(r"\D", "", s)) >= 6

    @staticmethod
    def _part_of(row: list, ci, ni) -> dict:
        code = Dom.cell(row, ci) if ci is not None else ""
        if not code and ci is None:
            # 只有拿不到「编号」列时，才从整行里猜（否则会把「030300 组件」
            # 这种分类码当成料号）
            m = RE_CODE.search(" | ".join(x for x in row if x))
            code = m.group(1) if m else ""
        name = Dom.cell(row, ni) if ni is not None else ""
        return {"code": code, "name": name,
                "text": " | ".join(x for x in row if x)}

    def _rows_table(self) -> tuple[Optional[int], Optional[int], list[list]]:
        """兜底：网格表头读不到时，从 dom.rows() 里自己找表头行。

        要点：真实页面里 dom.rows() 的顺序是「网格数据行在前、表头行在后」
        （ExtJS 行先入、表头 <thead> 行后入），所以不能只取表头之后的行，
        而是按「列数等于表头列数」把同表格的行全部捞出来。
        """
        cells_list = [r.get("cells") or [] for r in self.dom.rows()]
        for i, cells in enumerate(cells_list):
            hs = [re.sub(r"[:：\s]+$", "", (c or "").strip()) for c in cells]
            if "编号" in hs and "名称" in hs:
                ci, ni, width = hs.index("编号"), hs.index("名称"), len(cells)
                rows = [c for j, c in enumerate(cells_list)
                        if j != i and len(c) == width]
                return ci, ni, rows
        return None, None, []

    def _read_parts(self, min_rows: int = 1, rounds: int = 10) -> list[dict]:
        """读当前页签的表格 → [{code,name,text}]；优先网格表头，失败退回行内表头"""
        g = None
        for _ in range(rounds):
            g = self._best_grid("编号", "名称", min_rows=min_rows)
            if g and len(g["rows"]) >= min_rows:
                break
            self.wait(1.2)

        if g:
            ci = self._col(g, "编号", "Number")
            ni = self._col(g, "名称", "Name")
            return [self._part_of(row, ci, ni) for row in g["rows"]]

        ci, ni, rows = self._rows_table()
        if ci is not None:
            parts = [self._part_of(row, ci, ni) for row in rows]
            parts = [p for p in parts if self._looks_like_code(p["code"])]
            if parts:
                return parts

        return []

    def _has_table(self) -> bool:
        """当前页签是否已经有数据表格（表头读不到时也能判断）"""
        if self._best_grid("编号", min_rows=1):
            return True
        ci, _ni, rows = self._rows_table()
        return ci is not None and bool(rows)

    # ------------------------------------------------------------ 搜索
    def _grid_has_code(self, code: str) -> bool:
        """结果网格里是否真的出现了该料号（不能用页面文本判断：搜索框里就有这个料号）"""
        for g in self._grids():
            ci = Dom.col(g.get("headers") or [], "编号", "Number")
            for row in g.get("rows", []):
                hit = (Dom.cell(row, ci) == code) if ci is not None \
                    else (code in " | ".join(x for x in row if x))
                if hit:
                    return True
        return False

    def search(self, keyword: str) -> bool:
        self.stage(f"搜索 {keyword}")
        box = Dom.pick_search_input(self.dom.inputs())
        if not box:
            raise PdmError("找不到 PDM 顶部搜索框")
        self.dom.type_into(box["x"], box["y"], keyword)
        self.page.keyboard.press("Enter")

        # 关键：必须等结果网格里真的出现该料号。
        # 之前用「页面文本含 keyword」判断会立刻成立（搜索框里就有它），
        # 结果在「共 0 个对象」时就返回 True，导致 open_result 点不开。
        for _ in range(30):
            self.wait(1.0)
            if self._grid_has_code(keyword):
                self.wait(1.5)   # 给 ExtJS 绑定点击事件留时间
                return True
        return False

    def open_result(self, code: str) -> bool:
        """在搜索结果里点开该料号（ExtJS 网格只认真实鼠标事件）"""
        self.stage(f"打开 {code}")
        try:
            pages_before = list(self.page.context.pages)
        except Exception:
            pages_before = []

        def opened() -> bool:
            if self._adopt_new_page(pages_before):
                return True
            if "infopage" in (self.page.url or "").lower():
                return True
            t = self.dom.text()
            return "使用情况" in t and "结构" in t

        def wait_open(seconds: int = 15) -> bool:
            for _ in range(seconds):
                if opened():
                    return True
                self.wait(1.0)
            return False

        # ① 真实鼠标点击链接坐标（最接近人工操作）
        for _ in range(2):
            info = self.dom.click_text(code, exact=True, mode=2) \
                or self.dom.click_text(code, exact=False, mode=2)
            if info:
                self.page.mouse.click(info["x"], info["y"])
                if wait_open(15):
                    return True
            self.wait(1.5)

        # ② Playwright locator 点击
        for sel in (f"a:has-text('{code}')", f"a[ext\\:qtip='{code}']"):
            try:
                el = self.page.locator(sel).first
                if el.count():
                    el.click(timeout=8000)
                    if wait_open(15):
                        return True
            except Exception:
                pass

        # ③ JS 原生点击 / 事件派发
        for mode in (0, 1):
            info = self.dom.click_text(code, exact=True, mode=mode)
            if info and wait_open(10):
                return True

        # ④ OCR 兜底
        s = self.ocr_shot()
        pos = s.find_in_row(code) if s else None
        if pos:
            p = s.css(pos)
            self.dom.click_xy(p[0], p[1])
            if wait_open(12):
                return True
        raise PdmError(f"搜索结果里点不开 {code}")

    # ------------------------------------------------------------ 页签
    def click_tab(self, name: str, timeout: float = 30.0) -> bool:
        """
        切换页签。真实页面要点：
          - 页签在详情页加载完成后才出现，必须等
          - 有「替代件使用情况」这种包含同名子串的页签，必须精确匹配
          - ExtJS 只认真实鼠标事件
        """
        self.stage(f"切换到「{name}」页签")
        target = name.replace(" ", "")
        deadline = time.time() + timeout

        while time.time() < deadline:
            # 已经是目标页签就不用点了
            if target in self.dom.active_tabs():
                return True
            info = self.dom.click_text(name, exact=True, mode=2)
            if info:
                self.page.mouse.click(info["x"], info["y"])
                self.wait(2.5)
                if target in self.dom.active_tabs():
                    return True
                # 有些页签点击后不更新 active 样式，靠内容判断
                if name in ("结构", "使用情况") and self._has_table():
                    return True
            self.wait(1.5)

        # 包含匹配兜底（仍优先短的、精确的）
        info = self.dom.click_text(name, exact=False, mode=2)
        if info:
            self.page.mouse.click(info["x"], info["y"])
            self.wait(3.0)
            return True
        raise PdmError(f"找不到「{name}」页签")

    # ------------------------------------------------------------ 名称
    def read_part_name(self, code: str) -> str:
        """按「编号」列匹配该料号，取「名称」列；读不到再看「中文名称:」标签"""
        for p in self._read_parts(min_rows=1, rounds=3):
            if p["code"] == code and p["name"]:
                return p["name"]

        # 详情页的属性表：中文名称: | 售后水泵
        txt = self.dom.text()
        for key in ("中文名称", "名称"):
            m = re.search(key + r"\s*[:：]\s*\|?\s*([^\n|]{1,60})", txt)
            if m:
                v = m.group(1).strip(" |,，")
                if v and re.search(r"[\u4e00-\u9fa5]", v):
                    return v
        for line in txt.splitlines():
            line = line.strip()
            if line.startswith(code):
                rest = line[len(code):].strip(" |,，:：")
                if rest and re.search(r"[\u4e00-\u9fa5]", rest):
                    return rest.split("|")[0].strip()[:80]
        return ""

    # ------------------------------------------------------------ 结构
    def read_bom(self, parent_code: str) -> tuple[list[dict], list[dict]]:
        self.stage("读取结构下阶")
        self.click_tab("结构")
        self.wait(2.0)

        parts = self._read_parts(min_rows=2, rounds=10)
        if not parts:
            png = self.save_debug("bom_empty")
            raise PdmError(f"读不到结构表格。调试文件：{png}")

        return classify_parts(parts, parent_code)

    # ------------------------------------------------- 展开 / 滚动读全量
    def _object_count(self) -> int:
        """工具栏上的「( 共 N 个对象 )」

        这个计数在网格所在 iframe 里，主框架文本读不到，必须逐 frame 抓。
        取所有 frame 里出现的最大值作为理论总数参考，但展开判定不要完全依赖它
        （因为树重建时可能读到旧 frame 的残留值）。
        """
        nums = []
        for s in self.dom.find_all(r"共\s*\d+\s*个对象"):
            m = re.search(r"(\d+)", s)
            if m:
                nums.append(int(m.group(1)))
        if nums:
            return max(nums)
        return 0

    def _usage_grid_rows(self) -> int:
        """当前使用情况网格里「编号列像料号」的有效数据行数"""
        n = 0
        for g in self._grids():
            ci = Dom.col(g.get("headers") or [], "编号")
            if ci is None:
                continue
            for row in g.get("rows", []):
                code = Dom.cell(row, ci)
                if self._looks_like_code(code):
                    n += 1
        return n

    def _wait_table_loaded(self, max_sec: int = 25) -> bool:
        """等使用情况表格真正加载完（页面显示「正在加载」时不要去点展开）

        实测：某些硬件料号的页签打开后要先向服务器取数几秒到十几秒，
        这期间表格是空的、按钮虽然已经渲染但点了没用。
        """
        for _ in range(max_sec):
            txt = self.dom.text()
            loading = ("正在加载" in txt or "Loading" in txt or "加载中" in txt)
            rows = self._usage_grid_rows()
            if not loading and rows > 0:
                return True
            self.wait(1.0)
        return self._usage_grid_rows() > 0

    def expand_all(self) -> bool:
        """点工具栏「展开」，把使用情况树全部展开

        重要：不能死等「对象数必须增长」。有些料号的树本来就只有一层
        （如「共 8 个对象」的风机进风密封圈），展开后对象数根本不会变；
        之前的实现会为此白等 85 秒，客服看到的就是「一直卡在展开中」。

        策略：
          1. 先等表格加载完（「正在加载」消失、有数据行）
          2. 树本来就很小（对象数 ≤ 30）→ 无需展开，直接返回
          3. 否则点「展开」，最多等 15 秒，对象数/行数稳定即可
        """
        if not self._wait_table_loaded():
            return False

        before = self._object_count()
        rows_before = self._usage_grid_rows()
        # 小树本来就是全的，不用展开
        if 0 < before <= 30:
            return True

        info = self.dom.click_text("展开", exact=True, mode=2)
        if not info:
            return True  # 没有展开按钮说明视图已展开
        self.stage("展开全部节点")
        self.page.mouse.click(info["x"], info["y"])

        # 有限等待：最多 15 秒，不追求对象数一定增长
        prev, stable = -1, 0
        for _ in range(15):
            self.wait(1.0)
            count = self._object_count()
            rows = self._usage_grid_rows()
            if count == prev and rows > 0:
                stable += 1
                if stable >= 2:
                    break
            else:
                stable = 0
            prev = count
        self.wait(0.5)
        return True

    def _grid_parts_once(self) -> list[dict]:
        g = self._best_grid("编号", "名称", min_rows=1)
        if not g:
            return []
        ci = self._col(g, "编号", "Number")
        ni = self._col(g, "名称", "Name")
        return [self._part_of(row, ci, ni) for row in g["rows"]]

    def scroll_all_rows(self) -> list[dict]:
        """滚动网格/树，把缓冲渲染的行全部读出来

        Windchill 的网格为每一行都留了 DOM 壳，但只有视口附近的行真正填了文本
        （实测：283 个节点只有 33 个有文本）。所以必须滚一遍，
        每滚一屏读一次，按料号去重累积。

        步子不能大：实测按视口 2.2 倍滚，ExtJS 来不及填那些被跳过的行，
        283 行只读到 257 行、漏掉一个真实候选（20020100015503）。
        所以固定按视口 0.6 倍滚，滚到底再校验行数，不足则从顶部用更小的步子补扫。
        283 行约 12 秒，这个成本换「不漏料」是值得的。
        """
        first = self._grid_parts_once()
        info = self.dom.scroller()
        if not info or info.get("sh", 0) <= info.get("ch", 0) + 20:
            return first

        self.stage("滚动读取全部行")
        got: dict[str, dict] = {}
        order: list[dict] = []

        def absorb() -> int:
            n = 0
            for p in self._grid_parts_once():
                c = p["code"]
                if c and c not in got:
                    got[c] = p
                    order.append(p)
                    n += 1
            return n

        expect = self._object_count()

        def sweep(ratio: float, max_loops: int) -> None:
            y, guard = 0, 0
            while guard < max_loops:
                guard += 1
                st = self.dom.scroll_to(y) or {}
                self.wait(0.45)
                absorb()
                top = int(st.get("top") or 0)
                sh = int(st.get("sh") or 0)
                ch = int(st.get("ch") or 0)
                if top >= sh - ch - 4:
                    break
                y = top + max(180, int(ch * ratio))

        sweep(0.6, 130)
        # 行数不足（有行被跳过）时，从顶部用更细的步子补一遍
        if expect > 0 and len(order) < expect:
            self.dom.scroll_to(0)
            self.wait(0.3)
            sweep(0.35, 220)
        self.dom.scroll_to(0)
        self.wait(0.25)
        return order or first

    # ------------------------------------------------------------ 使用情况
    def _read_store_parts(self) -> list[dict]:
        """从 ExtJS store 一次读出整张表的记录（不受缓冲渲染影响）"""
        out: dict[str, dict] = {}
        for _f, rows in self.dom._eval_all(JS_USAGE_STORE):
            for p in rows or []:
                code = str(p.get("code") or "").strip()
                if not code or code in out:
                    continue
                out[code] = {
                    "code": code,
                    "name": str(p.get("name") or "").strip(),
                    "text": str(p.get("text") or code),
                }
        return list(out.values())

    def read_usage(self) -> list[dict]:
        self.stage("打开使用情况页签")
        self.click_tab("使用情况")
        self.wait(3.0)
        self._wait_table_loaded()

        parts = self._read_parts(min_rows=1, rounds=12)
        if not parts:
            png = self.save_debug("usage_empty")
            raise PdmError(f"读不到使用情况表格。调试文件：{png}")

        merged: dict[str, dict] = {}

        def absorb(rows) -> None:
            # 先读到的 DOM 行名字更可靠，后面的 store 行只补空缺
            for p in rows or []:
                c = p.get("code")
                if c and c not in merged:
                    merged[c] = p

        absorb(parts)

        # ① 首选：直接读 ExtJS store。
        # 曾用「在树中查找」框输 2002/2001，探针显示行数完全不变（34→34），
        # 那个框对 where used 树并不起筛选作用，只会白等 5 秒，故不再使用。
        self.stage("读取使用情况表格数据")
        store_rows = self._read_store_parts()
        absorb(store_rows)

        expect = self._object_count()
        self.stage(f"已读 {len(merged)} 行 / 系统显示 {expect or '?'} 个对象")

        # ② 行数明显不足（树没展开、或 store 只装了当前层）→ 展开后再读，最后滚动补。
        # 容 2% 差：实测 1113 个对象时 store 只有 1112 条能解析出料号，
        # 差 1 条就触发千行滚动会白等几分钟，得不偿失。
        enough = bool(expect) and len(merged) >= expect * 0.98
        need_more = (not store_rows) or (not expect) or (not enough)
        if need_more:
            self.expand_all()
            absorb(self._read_store_parts())
            if len(merged) < (expect * 0.98 if expect else 10 ** 9):
                absorb(self.scroll_all_rows())

        self.stage(f"使用情况共读到 {len(merged)} 行")

        out, seen = [], {}
        for p in merged.values():
            code = p["code"]
            if not code.startswith(("2002", "2001")):
                continue
            if code in seen:
                continue
            seen[code] = 1
            out.append(p)
        return out

    # ------------------------------------------------------------ 主流程
    def prepare(self, code: str, name_hint: str = "", progress=None) -> dict:
        """第一阶段：搜售后料号 → 读名称 → 读结构，列出所有可选硬件料号。

        拆成两段是为了支持「多个下阶硬件时让查找人确认用哪个」：
        这一阶段结束后把硬件候选返回给前端，由人选定再调用 finish()。
        """
        p = progress or self.stage
        res = {"code": code, "ref_name": "", "pack": [],
               "hw_options": []}

        p("检查 PDM 登录状态")
        self.ensure_login()

        p(f"搜索售后料号 {code}")
        if not self.search(code):
            raise PdmError(f"搜索 {code} 没有结果，可能料号不存在或无权限")

        p("读取售后料号名称")
        ref_name = self.read_part_name(code) or (name_hint or "")
        res["ref_name"] = ref_name

        p(f"打开 {code} 详情")
        self.open_result(code)

        p("读取结构，识别硬件料号（跳过包材）")
        hw_rows, pack_rows = self.read_bom(code)
        res["pack"] = [r["code"] or r["name"] for r in pack_rows]
        if not hw_rows:
            png = self.save_debug("no_hardware")
            raise PdmError(f"结构里没找到硬件料号。调试文件：{png}")
        res["hw_options"] = [
            {"code": r["code"], "name": r["name"],
             "text": r.get("text", "")}
            for r in hw_rows if r["code"]
        ]
        p(f"结构里找到 {len(res['hw_options'])} 个硬件料号")
        return res

    def _query_one_hw(self, hw: dict, parent_code: str, progress=None) -> list[dict]:
        """查一个硬件料号的使用情况，返回其中 2002/2001 开头的候选"""
        pp = progress or self.stage
        pp(f"搜索硬件料号 {hw['code']}")
        if not self.search(hw["code"]):
            return []
        self.open_result(hw["code"])
        cands = self.read_usage()
        return [c for c in cands if c["code"] != parent_code]

    def finish(self, prep: dict, hw: dict, progress=None,
               also_try: Optional[list[dict]] = None) -> dict:
        """第二阶段：按选定的硬件料号查使用情况并汇总替代料。

        业务规则：只要 2002/2001 售后件引用了同一个硬件料号，就判定可替代；
        中文名称只作为展示信息，不参与筛选（命名版本差异不能作为排除依据）。

        prep 是 prepare() 的返回值，hw 是查找人选中的 {"code","name"}。
        also_try 是其他候选：当选中项查不到结果时自动逐个尝试，
        因为同一个售后件可能有多个下阶硬件（新旧版本料号相似），
        客服很难凭料号分辨，选错了不该直接报「没有替代料」。
        """
        p = progress or self.stage
        code = prep["code"]
        ref_name = prep.get("ref_name", "")
        res = {"code": code, "ref_name": ref_name,
               "hw": hw["code"], "hw_name": hw.get("name", ""),
               "pack": prep.get("pack", []),
               "candidates": [], "matches": [], "tried_hw": []}

        tried = []
        cands = self._query_one_hw(hw, code, p)
        tried.append({"code": hw["code"], "name": hw.get("name", ""),
                      "found": len(cands)})
        p(f"{hw['code']} 找到 {len(cands)} 个候选")

        # 选中项没有结果 → 自动尝试其他硬件候选
        if not cands and also_try:
            for other in also_try:
                if other.get("code") == hw.get("code"):
                    continue
                try:
                    more = self._query_one_hw(other, code, p)
                except Exception:
                    more = []
                tried.append({"code": other["code"],
                              "name": other.get("name", ""),
                              "found": len(more)})
                for c in more:
                    c["via_hw"] = other["code"]
                cands.extend(more)
                if cands:
                    p(f"换用 {other['code']} 找到 {len(more)} 个候选")
                    break
        res["tried_hw"] = tried

        # 按料号去重（优先保留先查到的）
        seen, uniq = set(), []
        for c in cands:
            if c["code"] in seen:
                continue
            seen.add(c["code"])
            uniq.append(c)
        res["candidates"] = uniq
        p(f"共筛出 {len(uniq)} 个 2002/2001 候选")

        p("汇总引用同一硬件料号的售后件")
        # 名称差异（「抹布盘」vs「抹布架」、「售后水泵」vs「售后水泵组件」）
        # 可能只是命名版本不同。按业务规则，硬件料号一致即可替代，
        # 因此这里不再按中文名称过滤，只保留名称供查找人参考。
        matches = []
        for c in uniq:
            c["match"] = True
            matches.append(c)
        res["matches"] = matches
        p(f"完成：{len(matches)} 个替代料（中文名称仅供参考）")
        return res

    def run(self, code: str, name_hint: str = "", progress=None) -> dict:
        """一次性跑完（自动选第一个硬件料号）；网页服务用 prepare/finish 两段式。"""
        prep = self.prepare(code, name_hint, progress)
        hw = prep["hw_options"][0]
        return self.finish(prep, hw, progress)
