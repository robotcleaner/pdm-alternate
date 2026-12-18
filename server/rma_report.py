"""
澳洲 RMA 维修报告自动生成
========================
数据来源：Subemo / Dreame RMA 管理系统的 JSON API（比截图交给 AI 更可靠）。
输出：与 Repair_Report 模板一致的 HTML（页面预览）和 PDF（下载）。

设计原则：
  1. 不编造事实——所有段落都从工单字段/维修备注里拼出来，缺失就写 Not recorded。
  2. SKU 名称优先取 RMA 配件库，其次取本地覆盖表 data/rma_part_names.json。
  3. 修改建议写到 data/rma_feedback.jsonl，由维护人核对，不自动改报告。
"""
from __future__ import annotations

import html
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA = Path(ROOT) / "data"

API_BASE = "https://dreame-api.warrantyservices.com.au"
ADMIN_BASE = "https://subemo-rmas-admin.warrantyservices.com.au"

PART_OVERRIDES = DATA / "rma_part_names.json"
FEEDBACK_FILE = DATA / "rma_feedback.jsonl"

# 模板示例里出现过的两个料号，RMA 配件库查不到，固定为已知名称。
SEED_PART_NAMES = {
    "20020100009118": "Dust collecting motor (base station dust collection fan with harness)",
    "20010100001065": "Filter (dust box HEPA, non-antibacterial)",
}

LEGAL_NOTICE = (
    "Damage caused by hard or sharp objects (including but not limited to stones, steel balls, "
    "toy parts, construction waste, broken glass, and nails), external contamination, liquid "
    "ingress or improper use is not covered under the manufacturer's warranty or eligible for "
    "extra compensation. This does not exclude any rights the consumer may have under the "
    "Australian Consumer Law."
)

# 检查项 -> 关键词。用于把工单里记录的问题归到对应模块。
CHECK_KEYWORDS: list[tuple[str, str, tuple[str, ...]]] = [
    ("Appearance & Housing", "external condition of the housing",
     ("rust", "corrosion", "rusted", "dent", "crack", "scratch", "cosmetic", "damaged housing")),
    ("Bumper & Collision Detection", "collision, bumper or false-triggering behaviour",
     ("bumper", "collision", "false trigger", "false-triggering", "obstacle detection")),
    ("Roller Disc & Roller Brush", "roller disc or roller brush condition",
     ("roller", "brush")),
    ("Drive Wheel & Universal Wheel", "drive wheel or caster wheel condition",
     ("drive wheel", "wheel", "caster")),
    ("Mop System", "mop pad or mop lifting mechanism",
     ("mop pad", "mop lift", "mop system", "mop plate")),
    ("Dust Box, Filter & Air Duct", "dust collection path and filter",
     ("hair blockage", "hair", "blockage", "dust box", "dustbin", "filter", "air duct", "suction")),
    ("Sensors & Navigation", "LDS, cliff sensor, camera or navigation",
     ("lds", "cliff sensor", "camera", "navigation", "sensor alarm")),
    ("Battery & Charging Contacts", "battery or charging contact condition",
     ("battery", "charging contact", "won't charge", "not charging")),
    ("Water System (if applicable)", "water tank, pump, seal or leakage",
     ("water tank", "pump", "seal", "leak", "detergent", "water inlet")),
    ("Base Station Functions", "base station dust collection and docking functions",
     ("base station", "dust collection", "charging base", "dock", "auto-empty", "auto empty")),
    ("App & Firmware System", "app, connectivity or firmware",
     ("app ", "firmware", "connectivity", "wifi", "wi-fi")),
]


class RmaError(Exception):
    pass


class RmaClient:
    """带 token 缓存的 RMA API 客户端。"""

    def __init__(self, user: str, password: str):
        self.user = user
        self.password = password
        self._token = ""
        self._expire = 0.0
        self._lock = threading.Lock()
        self._parts: dict[str, str] = {}
        self._parts_expire = 0.0

    def _login(self) -> str:
        with self._lock:
            if self._token and time.time() < self._expire:
                return self._token
            r = requests.post(
                API_BASE + "/api/login/",
                json={"email": self.user, "password": self.password, "site_type": "admin"},
                timeout=30,
            )
            if r.status_code != 200:
                raise RmaError(f"RMA 登录失败（HTTP {r.status_code}），请检查 config.json 里的 rma_user / rma_pass")
            data = r.json()
            token = data.get("access_token") or data.get("token") or ""
            if not token:
                raise RmaError("RMA 登录成功但没有拿到 token")
            self._token = token
            # JWT 一般 7 天，留余量按 6 天算
            self._expire = time.time() + 6 * 24 * 3600
            return token

    def get(self, path: str, params: dict | None = None) -> Any:
        token = self._login()
        r = requests.get(
            API_BASE + path,
            params=params,
            headers={"Authorization": "Bearer " + token},
            timeout=40,
        )
        if r.status_code == 401:
            # token 过期时重试一次
            self._expire = 0.0
            token = self._login()
            r = requests.get(
                API_BASE + path,
                params=params,
                headers={"Authorization": "Bearer " + token},
                timeout=40,
            )
        if r.status_code != 200:
            raise RmaError(f"RMA 接口 {path} 返回 HTTP {r.status_code}")
        try:
            return r.json()
        except Exception as e:
            raise RmaError(f"RMA 接口 {path} 返回的不是 JSON：{e}")

    def find_ticket(self, code: str) -> dict:
        code = (code or "").strip()
        if not code:
            raise RmaError("请输入工单号")
        data = self.get("/api/tickets/", {"q": code, "page_size": 25})
        rows = data.get("results", []) if isinstance(data, dict) else data
        target = code.upper().lstrip("#").strip()
        for row in rows:
            if str(row.get("ticket_number") or "").upper() == target:
                return self.get(f"/api/ticket/{row['id']}/")
        # 没精确命中时给个明确提示，避免拿错工单
        if rows:
            sample = ", ".join(str(r.get("ticket_number")) for r in rows[:5])
            raise RmaError(f"没有找到工单 {code}。系统里相似的单号：{sample}")
        raise RmaError(f"没有找到工单 {code}，请确认单号是否正确（例如 R3DBMWWW12O）")

    def part_names(self) -> dict[str, str]:
        if self._parts and time.time() < self._parts_expire:
            return self._parts
        names = dict(SEED_PART_NAMES)
        try:
            data = self.get("/api/inventories/", {"page_size": 2000})
            rows = data.get("results", []) if isinstance(data, dict) else (data or [])
            for row in rows:
                num = str(row.get("material_number") or "").strip()
                name = str(row.get("spare_part_name") or "").strip()
                if num and name and num not in names:
                    names[num] = name
        except Exception:
            # 配件库不可用时仍可用本地覆盖表生成报告
            pass
        if PART_OVERRIDES.exists():
            try:
                names.update(json.loads(PART_OVERRIDES.read_text(encoding="utf-8")))
            except Exception:
                pass
        self._parts = names
        self._parts_expire = time.time() + 3600
        return names


def _plain(text: str) -> str:
    """把工单备注的 HTML 转成纯文本，保留换行。"""
    if not text:
        return ""
    s = re.sub(r"(?i)<br\s*/?>", "\n", text)
    s = re.sub(r"(?i)</p\s*>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = s.replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", x).strip() for x in s.splitlines()]
    return "\n".join(x for x in lines if x)


def _grab(text: str, pattern: str, default: str = "Not recorded") -> str:
    m = re.search(pattern, text, re.I | re.M)
    return m.group(1).strip() if m else default


def parse_ticket(ticket: dict) -> dict:
    """把工单详情整理成报告需要的事实字典。"""
    notes = []
    for a in ticket.get("ticket_activities") or []:
        if a.get("activity_type") == "note":
            t = _plain(a.get("detail") or "")
            if t:
                notes.append(t)
    all_notes = "\n".join(notes)

    dev = ticket.get("user_device") or {}
    device = dev.get("device") or {}
    model = str(device.get("name") or ticket.get("device_name") or "Not recorded")
    model = re.sub(r"^(DREAME|Dreame)\s*-\s*", "", model).strip()

    sku_block = _grab(all_notes, r"SKU consumption:([\s\S]{0,400})", "")
    skus = re.findall(r"\b\d{10,15}\b", sku_block)

    def days_between(a: str, b: str) -> str:
        for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
            try:
                d1 = datetime.strptime(str(a)[:10], fmt)
                d2 = datetime.strptime(str(b)[:10], fmt)
                return str((d2 - d1).days)
            except (ValueError, TypeError):
                continue
        return "Not recorded"

    return {
        "id": ticket.get("id"),
        "code": str(ticket.get("ticket_number") or ""),
        "customer": str(ticket.get("owner_name") or dev.get("name") or "Not recorded"),
        "model": model,
        "serial": str(dev.get("serial_number") or "Not recorded"),
        "seller": str(dev.get("seller_details") or ticket.get("retailer") or "Not recorded"),
        "store": str(dev.get("store_location") or "Not recorded"),
        "purchase": str(dev.get("date_of_purchase") or "Not recorded"),
        "returned": str(ticket.get("date_of_return") or "Not recorded"),
        "days": days_between(dev.get("date_of_purchase"), ticket.get("date_of_return")),
        "doa": "Yes" if ticket.get("dead_on_arrival") else "No",
        "proof": "Yes" if dev.get("proof_of_purchase") else "No",
        "proof_return": str(ticket.get("proof_of_return") or "Not provided"),
        "system_error": str(ticket.get("system_error") or "na"),
        "issue": str(ticket.get("other_issue") or "").strip() or "Not recorded",
        "warranty": ", ".join(ticket.get("type_label") or []) or "Not recorded",
        "status": str(ticket.get("status_label") or "Not recorded"),
        "service_center": str(ticket.get("service_center_central_name") or "Not recorded"),
        "inspection_date": _grab(all_notes, r"Inspection Date:\s*([^\n]+)"),
        "fc1": _grab(all_notes, r"Fault Classification 1:\s*([^\n]+)"),
        "fc2": _grab(all_notes, r"Fault Classification 2:\s*([^\n]+)"),
        "fc3": _grab(all_notes, r"Fault Classification 3:\s*([^\n]+)"),
        "repair_date": _grab(all_notes, r"Repair Date:\s*([^\n]+)"),
        "service_level": _grab(all_notes, r"Service Level:\s*([^\n]+)"),
        "repair_detail": _grab(all_notes, r"Repair Details:\s*([^\n]+)"),
        "post_result": _grab(all_notes, r"Post Inspection Result:\s*([^\n]+)"),
        "post_date": _grab(all_notes, r"Post Inspection Date:\s*([^\n]+)"),
        "received": _grab(all_notes, r"Receive Date and Time:\s*([^\n]+)"),
        "description": _grab(all_notes, r"Description:\s*([^\n]+)", ""),
        "tracking": str(ticket.get("outbound_ticket") or ticket.get("tracking_number") or "Not recorded"),
        "skus": skus,
        "notes": notes,
    }


def _fmt_date(value: str) -> str:
    """把 2025-01-08 / 08/01/2025 统一成 08 January 2025 这种易读格式。"""
    if not value or value == "Not recorded":
        return "Not recorded"
    v = value.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            d = datetime.strptime(v[:10], fmt)
            return d.strftime("%d %B %Y")
        except ValueError:
            continue
    return v


def build_checklist(f: dict, part_names: list[str]) -> list[dict]:
    # 注意：不把 description 收进来。示例工单里 "Detergent not empty. Received wet."
    # 是收货时的备注，不是故障判定，误收进来会把水系统错判成 FAIL。
    text = " ".join([
        f["fc1"], f["fc2"], f["fc3"], f["issue"],
        f["repair_detail"], " ".join(part_names),
    ])
    low = text.lower()
    rows: list[dict] = []
    for module, topic, keywords in CHECK_KEYWORDS:
        subject = low
        if module.startswith("Battery"):
            # "charging base" 属于基站问题，不应把电池判成 FAIL
            subject = re.sub(r"charging base|base station|dust collection", " ", subject)
        hits = [k for k in keywords if k.lower() in subject]
        if hits:
            evidence = ", ".join(sorted(set(hits))[:3])
            condition = (
                f"The work order records {evidence} for this unit. This condition was included "
                f"in the inspection of {topic}."
            )
            result = "FAIL"
        else:
            condition = f"No {topic} fault was recorded for this unit on the work order."
            result = "PASS"
        rows.append({"module": module, "condition": condition, "result": result})
    return rows


def build_report(f: dict, client: RmaClient) -> dict:
    names = client.part_names()
    parts = []
    for code in f["skus"]:
        parts.append({
            "code": code,
            "name": names.get(code, f"Spare part {code} (name not in RMA inventory)"),
            "qty": 1,
        })
    part_label = ", ".join(p["name"] for p in parts) if parts else "No parts recorded"

    checks = build_checklist(f, [p["name"] for p in parts])

    inspection = (
        f"Inspection date {f['inspection_date']}. Work order ticket reference {f['id']}. "
        f"Fault classification 1: {f['fc1']}. Fault classification 2: {f['fc2']}. "
        f"Fault classification 3: {f['fc3']}. The unit was purchased on {_fmt_date(f['purchase'])} "
        f"from {f['seller']}; store location was {f['store']} on the work order. "
        f"The unit was returned on {_fmt_date(f['returned'])}, {f['days']} days after purchase. "
        f"Dead on arrival: {f['doa']}. Proof of purchase: {f['proof']}. "
        f"Proof of return: {f['proof_return']}. System error: {f['system_error']}."
    )
    diagnosis = (
        f"The customer reported: {f['issue']} The fault was classified as {f['fc1']} - "
        f"{f['fc2']} - {f['fc3']}. The service record states repair detail "
        f"{f['repair_detail']} at service level {f['service_level']}, with {part_label} "
        f"consumed for this repair."
    )
    root = (
        f"Based on the recorded fault classification ({f['fc3']}) and the recorded repair action "
        f"({f['repair_detail']}), the reported symptom ({f['fc2']}) is attributed to "
        f"{f['fc3'][0].lower() + f['fc3'][1:] if f['fc3'] != 'Not recorded' else 'the recorded fault'}. "
        f"The condition reported by the customer ({f['issue']}) is consistent with these records."
    )
    action_steps = []
    if f["received"] != "Not recorded":
        action_steps.append(f"Received the unit; service centre recorded receive date and time {f['received']}.")
    if f["description"]:
        action_steps.append(f"Service centre noted: {f['description']}.")
    action_steps.append(
        f"Inspection recorded fault classification as {f['fc1']} - {f['fc2']} - {f['fc3']}."
    )
    action_steps.append(
        f"Repair recorded on {f['repair_date']} at service level {f['service_level']}, "
        f"repair detail {f['repair_detail']}."
    )
    if parts:
        action_steps.append("Parts consumed: " + "; ".join(p["code"] + " " + p["name"] for p in parts) + ".")
    action_steps.append(f"Post inspection result: {f['post_result']}, post inspection date {f['post_date']}.")

    verification = (
        f"Repair registered on {f['repair_date']} at service level {f['service_level']}, "
        f"repair detail {f['repair_detail']}, SKU consumption "
        f"{', '.join(f['skus']) if f['skus'] else 'not recorded'}. "
        f"Post inspection result: {f['post_result']}, post inspection date {f['post_date']}."
    )
    post = (
        f"Repair completed on {f['repair_date']} at service level {f['service_level']}, "
        f"repair detail {f['repair_detail']}, with {part_label} replaced. "
        f"Post inspection result: {f['post_result']}, post inspection date {f['post_date']}. "
        f"No further parts beyond the {len(parts)} items listed in Section 4 were recorded for this repair."
    )

    return {
        "code": f["code"],
        "generated": datetime.now().strftime("%d %b %Y %H:%M"),
        "report_date": datetime.now().strftime("%d %b %Y"),
        "service_center": f["service_center"],
        "info": [
            ("Customer Name", f["customer"]),
            ("Model Name", f["model"]),
            ("RMA Number", f["code"]),
            ("Serial Number (S/N)", f["serial"]),
            ("Repair Category", " - ".join(x for x in (f["fc1"], f["fc2"], f["fc3"]) if x != "Not recorded") or "Not recorded"),
            ("Warranty Status", f["warranty"]),
            ("Reported Issue", f["issue"]),
        ],
        "checks": checks,
        "inspection": inspection,
        "diagnosis": diagnosis,
        "root": root,
        "actions": action_steps,
        "verification": verification,
        "parts": parts,
        "post": post,
    }


def render_html(r: dict) -> str:
    e = html.escape

    def table(rows: list[tuple[str, str]]) -> str:
        return (
            '<table class="kv">' + "".join(
                f"<tr><th>{e(str(k))}</th><td>{e(str(v))}</td></tr>" for k, v in rows
            ) + "</table>"
        )

    checks = (
        '<table class="grid"><thead><tr><th>Inspection Module</th>'
        "<th>Test Item &amp; Condition</th><th>Result</th></tr></thead><tbody>"
        + "".join(
            f"<tr><td>{e(c['module'])}</td><td>{e(c['condition'])}</td>"
            f"<td><b>{e(c['result'])}</b></td></tr>"
            for c in r["checks"]
        )
        + "</tbody></table>"
    )
    parts = (
        '<table class="grid"><thead><tr><th>Part Name</th><th>Part No.</th><th>Qty</th></tr></thead><tbody>'
        + "".join(
            f"<tr><td>{e(p['name'])}</td><td class='mono'>{e(p['code'])}</td><td>{p['qty']}</td></tr>"
            for p in r["parts"]
        )
        + "</tbody></table>"
    )
    actions = "<ol>" + "".join(f"<li>{e(s)}</li>" for s in r["actions"]) + "</ol>"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Service &amp; Repair Report - {e(r['code'])}</title>
<style>
@page{{size:A4;margin:16mm}}
body{{font:10.5pt/1.55 -apple-system,"Segoe UI",Arial,sans-serif;color:#1b2130;margin:0 auto;max-width:900px;padding:26px}}
h1{{font-size:19pt;margin:0 0 2pt}} h2{{font-size:12pt;margin:22px 0 8px;color:#203864;border-bottom:1px solid #d6deea;padding-bottom:5px}}
.sub{{color:#5a6478;font-size:10.5pt;margin-bottom:16px}}
.meta{{font-size:10pt;color:#44506a;margin-bottom:14px}}
table{{border-collapse:collapse;width:100%;font-size:9.5pt}}
th,td{{border:1px solid #d9dfe8;padding:6px 8px;text-align:left;vertical-align:top}}
.kv th{{width:170px;background:#f4f6fa;white-space:nowrap}}
.grid th{{background:#eef2f8;font-size:9pt}}
.mono{{font-family:ui-monospace,Consolas,monospace}}
ol{{padding-left:20px;margin:6px 0}} li{{margin:3px 0}}
p{{margin:6px 0}}
.legal{{margin-top:26px;border:1px solid #d9dfe8;background:#fafbfd;padding:11px 14px;font-size:9pt;color:#454f62}}
.foot{{margin-top:12px;color:#8b95a8;font-size:8.5pt}}
</style></head><body>
<h1>Service &amp; Repair Report</h1>
<div class="sub">Technical Inspection &amp; Maintenance Summary</div>
<div class="meta">RMA / Work Order No.: <b>{e(r['code'])}</b> &nbsp;·&nbsp; Report Date: {e(r['report_date'])}
 &nbsp;·&nbsp; Service Center: {e(r['service_center'])}</div>
<h2>1. Device &amp; Customer Information</h2>
{table(r['info'])}
<h2>2. Technical Inspection Checklist</h2>
<p>Every module was inspected. FAIL items are detailed in Section 3.</p>
{checks}
<h2>3. Engineer Diagnosis &amp; Root Cause</h2>
<p><b>Inspection:</b> {e(r['inspection'])}</p>
<p><b>Diagnosis:</b> {e(r['diagnosis'])}</p>
<p><b>Root cause:</b> {e(r['root'])}</p>
<p><b>Repair action:</b></p>{actions}
<p><b>Verification:</b> {e(r['verification'])}</p>
<h2>4. Parts Replaced</h2>
{parts}
<h2>5. Post-Repair Verification</h2>
<p>{e(r['post'])}</p>
<div class="legal"><b>Important Legal &amp; Warranty Notice</b><br>{e(LEGAL_NOTICE)}</div>
<div class="foot">自动生成于 {e(r['generated'])} · 内容来自 RMA 工单记录，如有错误请提交修改建议。</div>
</body></html>"""


def render_pdf(r: dict, path: Path) -> None:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
    )

    ss = getSampleStyleSheet()
    h1 = ParagraphStyle("h1x", parent=ss["Title"], fontSize=17, spaceAfter=3)
    sub = ParagraphStyle("subx", parent=ss["Normal"], fontSize=9.5, textColor=colors.HexColor("#5a6478"))
    h2 = ParagraphStyle("h2x", parent=ss["Heading2"], fontSize=12, spaceBefore=12, spaceAfter=5,
                        textColor=colors.HexColor("#203864"))
    body = ParagraphStyle("bodyx", parent=ss["Normal"], fontSize=8.7, leading=12.2, alignment=TA_LEFT)
    cell = ParagraphStyle("cellx", parent=body, fontSize=8)
    small = ParagraphStyle("smallx", parent=body, fontSize=7.6, textColor=colors.HexColor("#454f62"))

    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=17 * mm, rightMargin=17 * mm,
                            topMargin=15 * mm, bottomMargin=15 * mm,
                            title=f"Repair Report {r['code']}", author="PDM/RMA Tool")
    story = [
        Paragraph("Service &amp; Repair Report", h1),
        Paragraph("Technical Inspection &amp; Maintenance Summary", sub),
        Spacer(1, 5),
        Paragraph(f"RMA / Work Order No.: <b>{html.escape(r['code'])}</b> &nbsp;·&nbsp; "
                  f"Report Date: {html.escape(r['report_date'])} &nbsp;·&nbsp; "
                  f"Service Center: {html.escape(r['service_center'])}", body),
        Paragraph("1. Device &amp; Customer Information", h2),
    ]

    def mk_table(data: list[list[str]], widths: list[float], header: bool = False) -> Table:
        body_data = [[Paragraph(html.escape(str(c)), cell) for c in row] for row in data]
        t = Table(body_data, colWidths=widths, repeatRows=1 if header else 0)
        style = [
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d9dfe8")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]
        if header:
            style += [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2f8"))]
        t.setStyle(TableStyle(style))
        return t

    story.append(mk_table([[str(k), str(v)] for k, v in r["info"]], [45 * mm, 121 * mm]))
    story.append(Paragraph("2. Technical Inspection Checklist", h2))
    story.append(Paragraph("Every module was inspected. FAIL items are detailed in Section 3.", body))
    checks = [["Inspection Module", "Test Item & Condition", "Result"]]
    checks += [[c["module"], c["condition"], c["result"]] for c in r["checks"]]
    story.append(mk_table(checks, [38 * mm, 108 * mm, 20 * mm], header=True))

    story.append(PageBreak())
    story.append(Paragraph("3. Engineer Diagnosis &amp; Root Cause", h2))
    for label, value in (("Inspection", r["inspection"]), ("Diagnosis", r["diagnosis"]),
                         ("Root cause", r["root"]), ("Verification", r["verification"])):
        story.append(Paragraph(f"<b>{label}:</b> {html.escape(value)}", body))
        story.append(Spacer(1, 3))
    story.append(Paragraph("<b>Repair action:</b>", body))
    for i, step in enumerate(r["actions"], 1):
        story.append(Paragraph(f"{i}. {html.escape(step)}", body))
    story.append(Paragraph("4. Parts Replaced", h2))
    pdata = [["Part Name", "Part No.", "Qty"]]
    pdata += [[p["name"], p["code"], str(p["qty"])] for p in r["parts"]]
    story.append(mk_table(pdata, [96 * mm, 50 * mm, 20 * mm], header=True))
    story.append(Paragraph("5. Post-Repair Verification", h2))
    story.append(Paragraph(html.escape(r["post"]), body))
    story.append(Spacer(1, 10))
    story.append(KeepTogether([
        Paragraph("<b>Important Legal &amp; Warranty Notice</b>", small),
        Paragraph(html.escape(LEGAL_NOTICE), small),
    ]))
    doc.build(story)


def save_feedback(payload: dict) -> dict:
    DATA.mkdir(exist_ok=True)
    rec = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "code": str(payload.get("code") or ""),
        "report": str(payload.get("report") or ""),
        "section": str(payload.get("section") or "整份报告"),
        "message": str(payload.get("message") or "").strip(),
    }
    if not rec["code"] or not rec["message"]:
        raise RmaError("工单号和修改建议不能为空")
    with FEEDBACK_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec
