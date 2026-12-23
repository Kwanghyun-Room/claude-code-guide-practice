"""결과 내보내기: 결과 테이블 CSV와 시나리오 비교 HTML 보고서 (외부 라이브러리 없음)."""

from __future__ import annotations

import csv
import datetime as dt
import html
import math
from pathlib import Path
from typing import Callable, List, Sequence, Tuple

from . import assumptions as asm
from .checks import Finding
from .engine import Result
from .model import PlanData

# ---------------------------------------------------------------- CSV


def write_csv(data: PlanData, res: Result, folder: str | Path) -> List[Path]:
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    L = data.cal.label
    files: List[Tuple[str, List[str], List[list]]] = [
        (
            "sku_ledger.csv",
            ["sku_id", "month", "demand", "backlog_in", "begin", "receipt", "rtf", "end", "unmet", "cover_months", "ss_target"],
            [[r.sku_id, L(r.month), r.demand, r.backlog_in, _n(r.begin), _n(r.receipt), _n(r.rtf), _n(r.end), _n(r.unmet), _n(r.cover_months, 2), _n(r.ss_target)] for r in res.sku_rows],
        ),
        (
            "ds_ledger.csv",
            ["product_id", "month", "begin", "approved", "consumed", "end", "cover_months", "ss_target"],
            [[r.product_id, L(r.month), _n(r.begin, 2), _n(r.approved, 2), _n(r.consumed, 2), _n(r.end, 2), _n(r.cover_months, 2), _n(r.ss_target, 2)] for r in res.ds_rows],
        ),
        (
            "dp_batches.csv",
            ["batch_id", "sku_id", "site_id", "prod_month", "supply_month", "units", "ds_month", "ds_kg", "status", "note"],
            [[b.batch_id, b.sku_id, b.site_id, L(b.prod_month), L(b.supply_month), b.units, L(b.ds_month), _n(b.ds_kg, 3), b.status, b.note] for b in res.dp_batches],
        ),
        (
            "ds_batches.csv",
            ["batch_id", "product_id", "line_id", "start_month", "approve_month", "kg", "status"],
            [[d.batch_id, d.product_id, d.line_id, L(d.start_month), L(d.approve_month), _n(d.kg, 3), d.status] for d in res.ds_batches],
        ),
        ("events.csv", ["month", "kind", "message"], [[L(e.month), e.kind, e.message] for e in res.events]),
        ("kpi.csv", ["kpi", "value"], [[k, v] for k, v in res.kpi.items()]),
    ]
    paths = []
    for name, header, rows in files:
        p = out / name
        with p.open("w", encoding="utf-8-sig", newline="") as f:  # Excel에서 한글이 깨지지 않게 BOM
            w = csv.writer(f, lineterminator="\n")
            w.writerow(header)
            w.writerows(rows)
        paths.append(p)
    return paths


def _n(v: float, digits: int = 0) -> object:
    if isinstance(v, float) and math.isinf(v):
        return "inf"
    return round(v, digits) if digits else int(round(v))


# ---------------------------------------------------------------- HTML

KPIS: List[Tuple[str, str, Callable[[float], str], int]] = [
    # key, 이름, 표시, 나빠지는 방향(+1: 커지면 나쁨, −1: 작아지면 나쁨)
    ("fill_rate", "판매계획 충족률", lambda v: f"{v * 100:.1f}%", -1),
    ("unmet_units", "기말 미충족 수량 (unit)", lambda v: f"{v:,.0f}", 1),
    ("first_unmet_month", "최초 미충족 월", lambda v: "", 0),
    ("sku_below_ss", "SKU 안전재고 미달 (SKU×월)", lambda v: f"{v:,.0f}", 1),
    ("ds_min_cover", "DS 최저 재고 (개월)", lambda v: "∞" if math.isinf(v) else f"{v:.2f}", -1),
    ("ds_negative_months", "DS 음수 재고 (제품×월)", lambda v: f"{v:,.0f}", 1),
    ("dp_added", "DP 추가 배치", lambda v: f"{v:,.0f}", 0),
    ("dp_cancelled", "DP 취소 배치", lambda v: f"{v:,.0f}", 1),
    ("dp_cancelled_locked", "  └ Lock 구간 취소", lambda v: f"{v:,.0f}", 1),
    ("ds_added", "DS 추가 착수", lambda v: f"{v:,.0f}", 0),
    ("ds_rejected", "DS QA 미승인", lambda v: f"{v:,.0f}", 1),
]

CSS = """
:root{--bg:#f5f7f7;--panel:#fff;--ink:#15201f;--sub:#5a6967;--line:#d9e0df;--acc:#0e6e6a;--accs:#dcefed;
--bad:#b83227;--bads:#fbe4e0;--warn:#9a6400;--warns:#fdf1d8;--good:#2e7d4f;--goods:#e0f2e7}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.55 -apple-system,"Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif;
padding:24px max(4vw,16px) 48px}
.wrap{max-width:1280px;margin:0 auto;display:grid;gap:16px}
h1{font-size:24px;margin:0}h2{font-size:17px;margin:0 0 10px}h3{font-size:14px;margin:16px 0 6px;color:var(--sub)}
.meta{color:var(--sub);margin:4px 0 0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:16px}
nav a{display:inline-block;margin:0 8px 6px 0;padding:4px 10px;border:1px solid var(--line);border-radius:999px;color:var(--ink);text-decoration:none;background:var(--panel)}
nav a:hover{border-color:var(--acc)}
.scroll{overflow-x:auto}
table{border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:13px}
th,td{padding:5px 9px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left;position:sticky;left:0;background:var(--panel)}
thead th{color:var(--sub);font-weight:500}
td.t,th.t{text-align:left;white-space:normal}
.bad{color:var(--bad);font-weight:600}.good{color:var(--good)}
td.hot{background:var(--bads);color:var(--bad);font-weight:600}
td.low{background:var(--warns);color:var(--warn)}
.d{display:block;font-size:11px;color:var(--sub)}
.d.bad{color:var(--bad)}
.find{margin:0;padding-left:18px}.find li{margin:2px 0}
.tag{display:inline-block;font-size:11px;padding:0 7px;border-radius:999px;margin-right:6px;background:var(--accs);color:var(--acc)}
.tag.error,.tag.cancelled,.tag.rejected{background:var(--bads);color:var(--bad)}
.tag.warn{background:var(--warns);color:var(--warn)}
.tag.added{background:var(--goods);color:var(--good)}
.log{margin:0;padding:0;list-style:none;font-size:13px}
.log li{padding:4px 0;border-bottom:1px dashed var(--line)}
.legend{font-size:12px;color:var(--sub);display:flex;gap:14px;flex-wrap:wrap;margin:2px 0 6px}
.legend i{display:inline-block;width:18px;height:0;border-top:2.5px solid;vertical-align:middle;margin-right:4px}
.charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px}
svg text{font-size:10px;fill:var(--sub)}
.note{font-size:12px;color:var(--sub);margin:6px 0 0}
.banner{background:var(--warns);border:1px solid #e9c46a;color:#5c3d00;border-radius:8px;padding:12px 16px}
.banner a{color:inherit;font-weight:600}
.banner.ok{background:var(--goods);border-color:#9fd3b2;color:#1d5234}
tr.unc td{background:#fffaf0}
.tag.제안,.tag.현업{background:var(--warns);color:var(--warn)}
.tag.확정{background:var(--goods);color:var(--good)}
.tag.opt{background:#eef0f3;color:var(--sub)}
.asm{font-size:13px;margin:6px 0 0}
"""


def _e(s: object) -> str:
    return html.escape(str(s))


def build_html(
    data: PlanData,
    base: Result,
    scenarios: Sequence[Result],
    findings: Sequence[Finding],
    source: str,
) -> str:
    L = data.cal.label
    H = data.cal.months
    months = list(data.cal.range)
    parts: List[str] = []
    a = parts.append
    a(f"<!DOCTYPE html><html lang='ko'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
      f"<title>S&amp;OP What-if 보고서</title><style>{CSS}</style></head><body><div class='wrap'>")
    a(f"<header><h1>S&amp;OP What-if 보고서</h1><p class='meta'>입력 {_e(source)} · 기간 {L(1)} ~ {L(H)} ({H}개월) · "
      f"생성 {dt.datetime.now():%Y-%m-%d %H:%M} · Base = 입력된 확정 DP·DS 계획</p></header>")
    a("<nav>" + "".join(f"<a href='#{_e(r.scenario_id)}'>{_e(r.scenario_id)} {_e(r.name)}</a>" for r in scenarios) + "<a href='#assumptions'>가정</a></nav>")
    unc = asm.unconfirmed(data.assumptions)
    if unc:
        a(f"<div class='banner'><b>현업 미확인 가정 {len(unc)}건</b> — 아래 결과는 PoC팀이 정한 기본값으로 계산했습니다. "
          f"현업이 확정하기 전까지 판단 근거로 쓸 때 주의하세요. <a href='#assumptions'>가정 목록 보기</a></div>")
    else:
        a("<div class='banner ok'>모든 가정을 현업이 확정했습니다.</div>")

    # L1
    errs = [f for f in findings if f.level == "error"]
    a("<section class='card'><h2>L1 Base 검증</h2>")
    if not findings:
        a("<p class='good'>입력·수불 검증 통과 (오류 0, 경고 0)</p>")
    else:
        a(f"<p>{'<b class=bad>오류 ' + str(len(errs)) + '건</b> · ' if errs else ''}경고 {len(findings) - len(errs)}건</p><ul class='find'>")
        a("".join(f"<li><span class='tag {f.level}'>{f.level}</span>{_e(f.message)}</li>" for f in findings) + "</ul>")
    a("</section>")

    # KPI 비교
    a("<section class='card'><h2>시나리오 비교</h2><div class='scroll'><table><thead><tr><th>KPI</th><th>Base</th>")
    a("".join(f"<th>{_e(r.scenario_id)}<span class='d'>{_e(r.name)}</span></th>" for r in scenarios) + "</tr></thead><tbody>")
    for key, label, fmt, worse in KPIS:
        a(f"<tr><td class='t'>{_e(label)}</td>")
        cells = [base] + list(scenarios)
        for i, r in enumerate(cells):
            v = r.kpi[key]
            text = (L(int(v)) if v else "없음") if key == "first_unmet_month" else fmt(v)
            cls = ""
            if i:
                bv = base.kpi[key]
                if key == "first_unmet_month":
                    cls = "bad" if v and (not bv or v < bv) else ""
                elif worse and not (math.isinf(v) and math.isinf(bv)):
                    cls = "bad" if (v - bv) * worse > 1e-9 else ""
            a(f"<td class='{cls}'>{_e(text)}</td>")
        a("</tr>")
    policy = ("미충족은 다음 달로 이월되며, 기말 미충족은 계획 마지막 달에 남은 이월 물량입니다."
              if data.options.unmet_policy == "backlog"
              else "미충족은 이월하지 않고 그 달 판매 손실로 보며, 기말 미충족은 기간 전체 손실 합계입니다.")
    a(f"</tbody></table></div><p class='note'>빨간 값은 Base보다 나빠진 항목입니다. {policy} (가정 A13)</p></section>")

    for r in scenarios:
        a(f"<section class='card' id='{_e(r.scenario_id)}'><h2>{_e(r.scenario_id)} · {_e(r.name)}</h2>")
        sc = data.scenarios.get(r.scenario_id)
        if sc:
            a(f"<p class='meta'>{_e(sc.description)} · DS 추가 착수 {'허용' if sc.ds_replan else '안 함'}</p>")
        types = {lv.lever_type for lv in data.levers if lv.scenario_id == r.scenario_id}
        su = asm.unconfirmed(data.assumptions, types)
        if su:
            a("<p class='asm'><span class='tag warn'>현업 미확인 가정 " + str(len(su)) + "건</span>"
              + ", ".join(f"<a href='#asm-{_e(x.id)}'>{_e(x.id)} {_e(x.name)}</a>" for x in su) + "</p>")

        # 미충족 히트맵
        carry = "이월 포함" if data.options.unmet_policy == "backlog" else "그 달 손실"
        a(f"<h3>판매계획 미충족 (SKU × 월, unit · {carry})</h3><div class='scroll'><table><thead><tr><th>SKU (등급)</th>")
        a("".join(f"<th>{L(m)[2:]}</th>" for m in months) + "</tr></thead><tbody>")
        for sku in data.skus.values():
            a(f"<tr><td>{_e(sku.sku_id)} <span class='d' style='display:inline'>({_e(sku.grade)})</span></td>")
            for m in months:
                row = r.sku_row(sku.sku_id, m)
                if row.unmet > 1e-9:
                    a(f"<td class='hot'>{row.unmet:,.0f}</td>")
                elif row.end < row.ss_target - 1e-9 and m < H:
                    a(f"<td class='low' title='안전재고 미달'>·</td>")
                else:
                    a("<td></td>")
            a("</tr>")
        a("</tbody></table></div><p class='note'>노란 칸은 미충족은 없지만 기말 재고가 안전재고보다 적은 달입니다.</p>")

        # DS 차트
        a("<h3>DS 승인재고 (kg, 월말)</h3><div class='legend'><span><i style='border-color:var(--acc)'></i>시나리오</span>"
          "<span><i style='border-color:var(--sub);border-top-style:dashed'></i>Base</span><span><i style='border-color:var(--warn);border-top-style:dotted'></i>안전재고</span></div><div class='charts'>")
        for pid in data.products:
            a(_ds_chart(data, base, r, pid))
        a("</div>")

        # 배치 변경
        changes = [b for b in r.dp_batches if b.status in ("added", "cancelled")]
        ds_changes = [d for d in r.ds_batches if d.status in ("added", "rejected")]
        a(f"<h3>바뀐 배치 (DP {len(changes)} · DS {len(ds_changes)})</h3>")
        if changes or ds_changes:
            a("<div class='scroll'><table><thead><tr><th>배치</th><th class='t'>상태</th><th class='t'>품목</th><th class='t'>Site/라인</th><th>생산·착수</th><th>공급·승인</th><th>DS 투입</th><th class='t'>비고</th></tr></thead><tbody>")
            for d in ds_changes:
                a(f"<tr><td>{_e(d.batch_id)}</td><td class='t'><span class='tag {d.status}'>{_ko(d.status)}</span></td><td class='t'>DS {_e(d.product_id)} {d.kg:g}kg</td>"
                  f"<td class='t'>{_e(d.line_id)}</td><td>{L(d.start_month)}</td><td>{L(d.approve_month)}</td><td></td><td class='t'></td></tr>")
            for b in sorted(changes, key=lambda x: (x.status, x.supply_month)):
                a(f"<tr><td>{_e(b.batch_id)}</td><td class='t'><span class='tag {b.status}'>{_ko(b.status)}</span></td><td class='t'>{_e(b.sku_id)} {b.units:,}</td>"
                  f"<td class='t'>{_e(b.site_id)}</td><td>{L(b.prod_month)}</td><td>{L(b.supply_month)}</td><td>{L(b.ds_month)}</td><td class='t'>{_e(b.note)}</td></tr>")
            a("</tbody></table></div>")
        else:
            a("<p class='note'>바뀐 배치 없음</p>")

        a("<h3>이벤트 로그</h3><ul class='log'>")
        a("".join(f"<li><span class='tag {'warn' if e.kind in ('no_capacity', 'ds_replan_fail', 'ds_negative') else ''}'>{_e(e.kind)}</span>{_e(e.message)}</li>" for e in r.events) or "<li>이벤트 없음</li>")
        a("</ul></section>")

    a(_assumption_section(data))
    a("</div></body></html>")
    return "".join(parts)


def _assumption_section(data: PlanData) -> str:
    items = data.assumptions
    n_unc = len(asm.unconfirmed(items))
    out = [f"<section class='card' id='assumptions'><h2>가정 ({len(items)}개 · 현업 미확인 {n_unc}건)</h2>",
           "<p class='meta'>값은 입력 폴더의 assumptions.csv에서 바꿉니다. '옵션' 표시가 있는 가정은 값을 바꾸면 계산이 바뀌고, "
           "나머지는 입력 데이터나 모델 구조를 기록한 것입니다. 상태가 '확정'이 아닌 가정은 현업 미확인입니다.</p>",
           "<div class='scroll'><table><thead><tr><th>ID</th><th class='t'>가정</th><th class='t'>적용 값</th><th class='t'>상태</th>"
           "<th class='t'>적용 범위</th><th class='t'>비고</th></tr></thead><tbody>"]
    scope = {"ALL": "전체", "DEMAND": "판매계획 증가", "DS_REJECT": "DS 품질 미승인", "L2": "L2 검증"}
    for x in items:
        opt = f" <span class='tag opt'>옵션</span>" if x.key else ""
        out.append(f"<tr id='asm-{_e(x.id)}' class='{'' if x.confirmed else 'unc'}'><td>{_e(x.id)}</td><td class='t'>{_e(x.name)}{opt}</td>"
                   f"<td class='t'>{_e(x.value)}</td><td class='t'><span class='tag {_e(x.status.split()[0])}'>{_e(x.status)}</span></td>"
                   f"<td class='t'>{scope.get(x.applies, _e(x.applies))}</td><td class='t'>{_e(x.note)}</td></tr>")
    out.append("</tbody></table></div></section>")
    return "".join(out)


def _ko(status: str) -> str:
    return {"added": "추가", "cancelled": "취소", "rejected": "QA 미승인", "planned": "계획"}.get(status, status)


def _ds_chart(data: PlanData, base: Result, scen: Result, pid: str) -> str:
    W, Hh, pl, pr, pt, pb = 420, 190, 36, 8, 10, 24
    months = list(data.cal.range)
    s = [scen.ds_row(pid, m).end for m in months]
    b = [base.ds_row(pid, m).end for m in months]
    ss = [scen.ds_row(pid, m).ss_target for m in months]
    lo = min(0.0, *s, *b)
    hi = max(1.0, *s, *b, *ss)
    iw, ih = W - pl - pr, Hh - pt - pb
    x = lambda i: pl + iw * (i + 0.5) / len(months)  # noqa: E731
    y = lambda v: pt + ih * (hi - v) / (hi - lo)  # noqa: E731
    out = [f"<div><b>{_e(pid)}</b><svg viewBox='0 0 {W} {Hh}' width='100%' role='img' aria-label='{_e(pid)} DS 재고'>"]
    for k in range(5):
        v = lo + (hi - lo) * k / 4
        out.append(f"<line x1='{pl}' x2='{W - pr}' y1='{y(v):.1f}' y2='{y(v):.1f}' stroke='#e3e8e7'/><text x='{pl - 4}' y='{y(v) + 3:.1f}' text-anchor='end'>{v:.0f}</text>")
    out.append(f"<line x1='{pl}' x2='{W - pr}' y1='{y(0):.1f}' y2='{y(0):.1f}' stroke='#9aa7a5'/>")
    for i, m in enumerate(months):
        if i % 2 == 0:
            out.append(f"<text x='{x(i):.1f}' y='{Hh - 8}' text-anchor='middle'>{data.cal.label(m)[2:]}</text>")

    def poly(vals: List[float], style: str) -> str:
        pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals))
        return f"<polyline points='{pts}' fill='none' {style}/>"

    out.append(poly(ss, "stroke='#9a6400' stroke-width='1.2' stroke-dasharray='2 3'"))
    out.append(poly(b, "stroke='#5a6967' stroke-width='1.5' stroke-dasharray='5 4'"))
    out.append(poly(s, "stroke='#0e6e6a' stroke-width='2.5'"))
    for i, v in enumerate(s):
        if v <= 1e-9:
            out.append(f"<circle cx='{x(i):.1f}' cy='{y(v):.1f}' r='3.5' fill='#b83227'><title>{data.cal.label(months[i])} {v:.1f}kg</title></circle>")
    out.append("</svg></div>")
    return "".join(out)


def kpi_table(base: Result, scenarios: Sequence[Result], label: Callable[[int], str]) -> str:
    """터미널 출력용 KPI 비교표."""
    cols = [base] + list(scenarios)
    head = ["KPI".ljust(26)] + [r.scenario_id.rjust(10) for r in cols]
    lines = [" ".join(head)]
    for key, name, fmt, _ in KPIS:
        vals = []
        for r in cols:
            v = r.kpi[key]
            vals.append(((label(int(v)) if v else "없음") if key == "first_unmet_month" else fmt(v)).rjust(10))
        lines.append(" ".join([_pad(name.strip(), 26)] + vals))
    return "\n".join(lines)


def _pad(s: str, width: int) -> str:
    # 한글은 터미널에서 두 칸을 차지한다
    w = sum(2 if ord(c) > 0x2E80 else 1 for c in s)
    return s + " " * max(0, width - w)
