"""
用模拟 PDM 页面验证自动化逻辑
==============================
不需要真实 PDM / 内网，直接在本地起一个结构相同的页面，跑完整流程，
检查：搜索框定位、结果点开、结构解析（跳过包材）、使用情况筛选、名称比对。

运行：python test/run_mock_test.py
"""
import os
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "server"))

from playwright.sync_api import sync_playwright  # noqa: E402

from automation import PdmBot  # noqa: E402

MOCK = (HERE / "mock_pdm.html").as_uri()


def main():
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1440, "height": 900})
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(MOCK)

        stages = []
        bot = PdmBot(pg, on_stage=lambda m: (stages.append(m), print("  ·", m)))
        res = bot.run("20020100005421", "")

        print("\n===== 结果 =====")
        print("售后料号 :", res["code"])
        print("基准名称 :", res.get("ref_name"))
        print("硬件料号 :", res["hw"], res.get("hw_name"))
        print("包材(忽略):", res["pack"])
        print("候选数量 :", len(res["candidates"]))
        for c in res["candidates"]:
            print("   -", c["code"], "|", c["name"], "| match=", c.get("match"))
        print("匹配结果 :", [(m["code"], m["name"]) for m in res["matches"]])

        ok = True

        def check(cond, msg):
            nonlocal ok
            print(("  PASS  " if cond else "  FAIL  ") + msg)
            if not cond:
                ok = False

        print("\n===== 断言 =====")
        check(res["ref_name"] == "售后水泵", f"基准名称应为「售后水泵」，实际「{res.get('ref_name')}」")
        check(res["hw"] == "04070300000044", f"硬件料号应为 04070300000044，实际 {res['hw']}")
        check(any("包材" in str(x) for x in res["pack"]) or res["pack"] == ["P2106"],
              f"包材行应被识别并忽略，实际 {res['pack']}")
        codes = [m["code"] for m in res["matches"]]
        check("20020100007812" in codes, "20020100007812 应列为替代料")
        check("20020100009033" in codes, "20020100009033 应列为替代料")
        check("20010100002255" in codes, "20010100002255 应列为替代料")
        check("20020100001177" in codes, "20020100001177（名称不同）也应列为替代料")
        check(all(m.get("match") is True for m in res["matches"]),
              "同硬件料号的候选应全部标记为可替代")
        check("20020100005421" not in codes, "不应把售后料号本身列为替代料")
        check("04070300000044" not in codes, "不应包含硬件料号本身")
        check(not errs, f"页面无脚本错误 {errs}")

        pg.screenshot(path=str(HERE / "mock_result.png"), full_page=True)
        b.close()

        print("\n" + ("全部通过 ✓" if ok else "存在失败项 ✗"))
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
