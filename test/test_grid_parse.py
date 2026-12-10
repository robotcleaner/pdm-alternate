"""
结构网格解析测试（不依赖内网 PDM）
====================================
用 test/mock_wc_grid.html 复刻真实 Windchill 结构网格的三个坑：
  1. 列名藏在 <span class="hiddenHeader"> 里（display:none，innerText 读不到）
  2. 数据行有大量空单元格，必须占位，否则「编号/名称」列索引整体错位
  3. 详情页里还有别的表格，且「快速链接」面板在 iframe 里（曾导致 grids() 选错 frame）

运行：python test/test_grid_parse.py
"""
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "server"))

from playwright.sync_api import sync_playwright  # noqa: E402

from automation import PdmBot, classify_parts  # noqa: E402
from dom import Dom  # noqa: E402

MOCK = (HERE / "mock_wc_grid.html").as_uri()

ok = True


def check(cond, msg):
    global ok
    print(("  PASS  " if cond else "  FAIL  ") + msg)
    if not cond:
        ok = False


def main():
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1400, "height": 900})
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(MOCK)
        pg.wait_for_timeout(600)

        d = Dom(pg)
        grids = d.grids()
        print(f"\n共解析到 {len(grids)} 个网格：")
        for g in grids:
            print("  headers=", g["headers"])
            print("  rows   =", len(g["rows"]))

        # ① 表头必须能从 hiddenHeader 里读出来
        bom = next((g for g in grids
                    if Dom.col(g["headers"], "编号") is not None
                    and Dom.col(g["headers"], "名称") is not None), None)
        check(bom is not None, "应能找到含「编号」「名称」列的网格")
        if not bom:
            b.close()
            return 1

        h = bom["headers"]
        ci, ni = Dom.col(h, "编号"), Dom.col(h, "名称")
        print(f"\n编号列={ci} 名称列={ni}")
        check(len(h) == 16, f"表头应为 16 列（含勾选框），实际 {len(h)}")
        check(ci == 6, f"「编号」应在第 6 列，实际 {ci}")
        check(ni == 9, f"「名称」应在第 9 列，实际 {ni}")

        # ② 空单元格占位后，列索引与表头对齐
        check(len(bom["rows"]) == 3, f"应有 3 行数据，实际 {len(bom['rows'])}")
        r1 = bom["rows"][1]
        check(Dom.cell(r1, ci) == "03040000000978",
              f"第 2 行编号应为 03040000000978，实际 {Dom.cell(r1, ci)!r}")
        check(Dom.cell(r1, ni) == "P2106 售后水泵组件 包材组件",
              f"第 2 行名称读错：{Dom.cell(r1, ni)!r}")
        r2 = bom["rows"][2]
        check(Dom.cell(r2, ci) == "04070300000044",
              f"第 3 行编号应为 04070300000044，实际 {Dom.cell(r2, ci)!r}")
        check(Dom.cell(r2, ni) == "水泵M4-DC22V-155-175-3830",
              f"第 3 行名称读错：{Dom.cell(r2, ni)!r}")

        # ③ 跨 frame 合并：iframe 里的网格也要能看到
        panel = [g for g in grids if "标题" in (g["headers"] or [])]
        check(len(panel) == 1, "iframe 里的网格应被合并进来（跨 frame 合并）")

        # ④ Dom.col 必须精确优先，不能被「首次使用项目编号」「标准名称」带偏
        tricky = ["标识", "首次使用项目编号", "编号", "位号", "历史物料编码",
                  "状态", "业务状态", "采购属性", "名称", "中文描述", "行号",
                  "版本", "数量", "单位", "分类", "上下文", "优选等级", "标准名称"]
        check(Dom.col(tricky, "编号") == 2, "「编号」不能被「首次使用项目编号」抢走")
        check(Dom.col(tricky, "名称") == 8, "「名称」不能被「标准名称」抢走")

        # ⑤ 无表头兜底：_rows_table 从行里自己找表头，并按列数配对数据行
        bot = PdmBot(pg)
        ci2, ni2, rows = bot._rows_table()
        print(f"\n兜底表头定位：编号={ci2} 名称={ni2} 配对行数={len(rows)}")
        check((ci2, ni2) == (6, 9),
              f"兜底应定位到网格表头（编号=6 名称=9），实际 编号={ci2} 名称={ni2}")
        check(len(rows) == 3, f"兜底应配对到 3 行网格数据，实际 {len(rows)}")

        # ⑥ 强制走兜底（把 _best_grid 打瞎），解析结果必须和正常路径一致
        bot2 = PdmBot(pg)
        bot2._best_grid = lambda *a, **k: None
        parts = bot2._read_parts(min_rows=2, rounds=1)
        print("兜底解析：", [(x["code"], x["name"]) for x in parts])
        check([x["code"] for x in parts] ==
              ["20020100005421", "03040000000978", "04070300000044"],
              f"兜底应解析出 3 个料号，实际 {[x['code'] for x in parts]}")

        # ⑦ 完整业务规则：包材忽略、取 04 硬件料号
        hw, pack = classify_parts(bot._read_parts(min_rows=2), "20020100005421")
        print("\n硬件料号：", [(x["code"], x["name"]) for x in hw])
        print("包材(忽略)：", [(x["code"], x["name"]) for x in pack])
        check([x["code"] for x in hw] == ["04070300000044"],
              f"应只取到硬件料号 04070300000044，实际 {[x['code'] for x in hw]}")
        check([x["code"] for x in pack] == ["03040000000978"],
              f"包材应被识别并忽略，实际 {[x['code'] for x in pack]}")

        check(not errs, f"页面无脚本错误 {errs}")
        b.close()

    print("\n" + ("全部通过 ✓" if ok else "存在失败项 ✗"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
