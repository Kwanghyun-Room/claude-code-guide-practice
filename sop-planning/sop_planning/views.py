"""웹 화면에 보낼 데이터를 만든다. 계산은 엔진·검증 모듈을 그대로 쓰고, 여기서는 모아서 정리만 한다.

제약 현황 화면은 지금 기본정보(작업본이 있으면 작업본)로 계산한 결과를 보여 준다.
기본정보를 고치는 것은 기본정보 탭(workspace)이 맡고, 일시적으로 바꿔 보는 값은 시나리오로 다룬다.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Dict, List, Optional

from . import assumptions as asm
from . import checks, engine, report, sensitivity
from .model import Lever, PlanData


def master_view(data: PlanData, folder: str, base: Optional[engine.Result] = None) -> Dict[str, object]:
    cal = data.cal
    H = cal.months
    base = base or engine.run_base(data)
    months = [cal.label(m) for m in cal.range]

    used: Dict[tuple, int] = {}
    for b in data.dp_batches:
        if 1 <= b.prod_month <= H:
            used[(b.site_id, b.prod_month)] = used.get((b.site_id, b.prod_month), 0) + 1

    def cell_state(s, m: int) -> str:
        if m <= s.lock_months:
            return "locked"  # 바꿀 수 없는 구간
        if m + s.dp_lt > H:
            return "beyond"  # 생산해도 공급이 계획 기간 밖
        return "open"

    sites = []
    free_by_site: Dict[str, int] = {}
    for s in sorted(data.sites.values(), key=lambda x: (x.priority, x.site_id)):
        cells = []
        free = 0
        for m in cal.range:
            u = used.get((s.site_id, m), 0)
            st = cell_state(s, m)
            if st == "open":
                free += max(0, s.slots - u)
            cells.append({"used": u, "slots": s.slots, "state": st})
        free_by_site[s.site_id] = free
        sites.append(
            {
                "site_id": s.site_id,
                "type": s.type,
                "slots": s.slots,
                "priority": s.priority,
                "dp_lt": s.dp_lt,
                "ds_transfer_lt": s.ds_transfer_lt,
                "lock_months": s.lock_months,
                "cells": cells,
                "free_open": free,
            }
        )

    ds_used: Dict[tuple, int] = {}
    for d in data.ds_batches:
        if 1 <= d.start_month <= H:
            ds_used[(d.line_id, d.start_month)] = ds_used.get((d.line_id, d.start_month), 0) + 1
    lines = []
    for x in sorted(data.lines.values(), key=lambda y: y.line_id):
        cells = []
        free = 0
        for m in cal.range:
            u = ds_used.get((x.line_id, m), 0)
            st = "open" if m + x.lt <= H else "beyond"  # 승인이 기간 밖이면 이번 계획에 못 씀
            if st == "open":
                free += max(0, x.slots - u)
            cells.append({"used": u, "slots": x.slots, "state": st})
        lines.append(
            {
                "line_id": x.line_id,
                "slots": x.slots,
                "prod_lt": x.prod_lt,
                "qa_lt": x.qa_lt,
                "cells": cells,
                "free_open": free,
            }
        )

    batches_at: Dict[tuple, int] = {}
    for b in data.dp_batches:
        batches_at[(b.site_id, b.sku_id)] = batches_at.get((b.site_id, b.sku_id), 0) + 1
    site_ids = [s["site_id"] for s in sites]
    skus = []
    for k in sorted(data.skus.values(), key=lambda x: (x.product_id, x.region)):
        ok = [sid for sid in site_ids if data.licensed(sid, k.sku_id)]
        skus.append(
            {
                "sku_id": k.sku_id,
                "product_id": k.product_id,
                "region": k.region,
                "grade": k.grade,
                "licensed_sites": ok,
                "base_batches": {sid: batches_at.get((sid, k.sku_id), 0) for sid in site_ids},
                "addable_slots": sum(free_by_site[sid] for sid in ok),
            }
        )

    products = [
        {
            "product_id": p.product_id,
            "dp_batch_units": p.dp_batch_units,
            "ds_kg_per_dp_batch": p.ds_kg_per_dp_batch,
            "ds_batch_kg": p.ds_batch_kg,
            "ds_ss_months": p.ds_ss_months,
            "dp_ss_months": p.dp_ss_months,
            "ds_stock": data.ds_stock.get(p.product_id, 0.0),
        }
        for p in data.products.values()
    ]

    findings = checks.l1_check(data, base)
    unc = asm.unconfirmed(data.assumptions)
    return {
        "folder": folder,
        "months": months,
        "summary": {
            "period": f"{months[0]} ~ {months[-1]}",
            "skus": len(data.skus),
            "sites": len(data.sites),
            "lines": len(data.lines),
            "dp_batches": len(data.dp_batches),
            "ds_batches": len(data.ds_batches),
            "l1_errors": sum(1 for f in findings if f.level == "error"),
            "l1_warnings": sum(1 for f in findings if f.level == "warn"),
            "unconfirmed": len(unc),
        },
        "products": products,
        "skus": skus,
        "sites": sites,
        "lines": lines,
        "licenses_file": data.licenses is not None,
        "findings": [{"level": f.level, "code": f.code, "message": f.message} for f in findings],
        "assumptions": [
            {"id": a.id, "name": a.name, "value": a.value, "status": a.status, "key": a.key, "confirmed": a.confirmed}
            for a in data.assumptions
        ],
    }


# ---------------------------------------------------------------- 시나리오 화면

LEVER_TYPES = ("DEMAND", "DS_REJECT", "CAPACITY", "LICENSE")
MASTER_LEVERS = {"CAPACITY", "LICENSE"}  # 추가 배정에만 쓰인다 → 판매계획 증가와 함께 써야 효과


def scenario_options(data: PlanData) -> Dict[str, object]:
    cal = data.cal
    L = cal.label

    def lever_json(lv: Lever) -> Dict[str, object]:
        return {
            "type": lv.lever_type,
            "target": lv.target,
            "from": L(lv.from_month) if lv.from_month else "",
            "to": L(lv.to_month) if lv.to_month else "",
            "value": lv.value,
        }

    return {
        "months": [L(m) for m in cal.range],
        "regions": sorted({s.region for s in data.skus.values()}),
        "products": sorted(data.products),
        "skus": [{"sku_id": s.sku_id, "product_id": s.product_id, "region": s.region} for s in data.skus.values()],
        "sites": [
            {"site_id": s.site_id, "slots": s.slots, "lock_months": s.lock_months, "first_open": L(s.lock_months + 1)}
            for s in sorted(data.sites.values(), key=lambda x: (x.priority, x.site_id))
        ],
        "ds_batches": [
            {"batch_id": d.batch_id, "product_id": d.product_id, "kg": d.kg, "approve": L(d.approve_month)}
            for d in sorted(data.ds_batches, key=lambda x: x.approve_month)
            if 1 <= d.approve_month <= cal.months  # 기간 안에 승인될 배치만 미승인 대상이 된다
        ],
        "scenarios": [
            {
                "id": sc.scenario_id,
                "name": sc.name,
                "description": sc.description,
                "ds_replan": sc.ds_replan,
                "levers": [lever_json(lv) for lv in data.levers if lv.scenario_id == sc.scenario_id],
            }
            for sc in data.scenarios.values()
        ],
    }


def parse_levers(data: PlanData, items: object) -> List[Lever]:
    """화면에서 온 조건 목록 → Lever. 형식이 틀리면 ValueError (사용자에게 보여 줄 문장)."""
    if not isinstance(items, list) or len(items) > 50:
        raise ValueError("조건 목록 형식이 맞지 않습니다")
    out = []
    for i, it in enumerate(items, start=1):
        if not isinstance(it, dict):
            raise ValueError(f"{i}번째 조건 형식이 맞지 않습니다")
        t = str(it.get("type", "")).upper()
        if t not in LEVER_TYPES:
            raise ValueError(f"{i}번째 조건: 알 수 없는 종류 {t}")

        def month(key: str) -> Optional[int]:
            v = str(it.get(key) or "").strip()
            if not v:
                return None
            if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", v):
                raise ValueError(f"{i}번째 조건: 월은 YYYY-MM 형식이어야 합니다 ({v})")
            return data.cal.idx(v)

        raw = it.get("value")
        try:
            value = None if raw in (None, "") else float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{i}번째 조건: 숫자가 아닙니다 ({raw})") from None
        fm, tm = month("from"), month("to")
        if fm and tm and fm > tm:
            raise ValueError(f"{i}번째 조건: 시작월이 종료월보다 늦습니다")
        if t == "DEMAND" and value is None:
            raise ValueError(f"{i}번째 조건: 증감률(%)을 입력하세요")
        out.append(Lever("WEB", t, str(it.get("target", "")).strip(), fm, tm, value))
    return out


def scenario_view(data: PlanData, base: engine.Result, levers: List[Lever], ds_replan: bool, name: str) -> Dict[str, object]:
    cal = data.cal
    L = cal.label
    H = cal.months
    r = engine.run_scenario(data, levers, ds_replan=ds_replan, scenario_id="WEB", name=name, base=base)

    kpi = []
    for key, label, fmt, worse in report.KPIS:
        bv, sv = base.kpi[key], r.kpi[key]
        if key == "first_unmet_month":
            text = lambda v: L(int(v)) if v else "없음"  # noqa: E731
            bad = bool(sv and (not bv or sv < bv))
            good = bool(bv and (not sv or sv > bv))
        else:
            text = fmt
            bad = bool(worse) and not (math.isinf(sv) and math.isinf(bv)) and (sv - bv) * worse > 1e-9
            good = bool(worse) and not (math.isinf(sv) and math.isinf(bv)) and (bv - sv) * worse > 1e-9
        kpi.append({"label": label.strip(), "base": text(bv), "scen": text(sv), "bad": bad,
                    "good": good})

    unmet_rows = []
    for sku in data.skus.values():
        cells = []
        for m in cal.range:
            row, b_row = r.sku_row(sku.sku_id, m), base.sku_row(sku.sku_id, m)
            cells.append({"unmet": round(row.unmet), "base_unmet": round(b_row.unmet),
                          "low": row.unmet <= 1e-9 and row.end < row.ss_target - 1e-9 and m < H})
        unmet_rows.append({"sku_id": sku.sku_id, "grade": sku.grade, "cells": cells})

    changes = []
    for d in r.ds_batches:
        if d.status in ("added", "rejected"):
            changes.append({"batch_id": d.batch_id, "status": d.status, "item": f"DS {d.product_id} {d.kg:g}kg",
                            "where": d.line_id, "start": L(d.start_month), "end": L(d.approve_month), "ds": "", "note": ""})
    for b in sorted((b for b in r.dp_batches if b.status in ("added", "cancelled")), key=lambda x: (x.status, x.supply_month)):
        changes.append({"batch_id": b.batch_id, "status": b.status, "item": f"{b.sku_id} {b.units:,}",
                        "where": b.site_id, "start": L(b.prod_month), "end": L(b.supply_month), "ds": L(b.ds_month), "note": b.note})

    types = {lv.lever_type for lv in levers}
    if types & MASTER_LEVERS:
        types.add("DEMAND")  # 기준정보 변경은 추가 배정 가정(Lock·허가)을 따른다
    notes = []
    if types & MASTER_LEVERS and not any(lv.lever_type == "DEMAND" and (lv.value or 0) > 0 for lv in levers):
        notes.append("슬롯 증설·허가 취득은 판매계획이 늘어 DP를 추가할 때만 쓰입니다. 판매계획 증가 조건을 함께 넣으세요.")
    if not levers:
        notes.append("조건이 없어 Base와 같습니다.")
    return {
        "name": name,
        "kpi": kpi,
        "months": [L(m) for m in cal.range],
        "unmet": unmet_rows,
        "unmet_label": "이월 포함" if data.options.unmet_policy == "backlog" else "그 달 손실",
        "ds_charts_html": "".join(report.ds_chart(data, base, r, pid) for pid in data.products),
        "changes": changes,
        "events": [{"month": L(e.month), "kind": e.kind, "message": e.message,
                    "warn": e.kind in ("no_capacity", "ds_replan_fail", "ds_negative")} for e in r.events],
        "unconfirmed": [{"id": a.id, "name": a.name} for a in asm.unconfirmed(data.assumptions, types)],
        "notes": notes,
    }


# ---------------------------------------------------------------- 시나리오 비교


def lever_text(data: PlanData, lv: Lever) -> str:
    """조건을 사람이 읽는 한 줄로."""
    L = data.cal.label

    def span() -> str:
        a = L(lv.from_month) if lv.from_month else L(1)
        b = L(lv.to_month) if lv.to_month else L(data.cal.months)
        return a if a == b else f"{a}~{b[5:] if a[:4] == b[:4] else b}"

    if lv.lever_type == "DEMAND":
        target = "전체" if lv.target == "*" else lv.target
        return f"{target} 판매계획 {(lv.value or 0):+g}% ({span()})"
    if lv.lever_type == "DS_REJECT":
        d = next((x for x in data.ds_batches if x.batch_id == lv.target), None)
        return f"{lv.target} QA 미승인" + (f" ({d.product_id} {d.kg:g}kg, {L(d.approve_month)})" if d else "")
    if lv.lever_type == "CAPACITY":
        return f"{lv.target} 슬롯 +{_n(lv.value)}/월 ({span()})"
    if lv.lever_type == "LICENSE":
        site, _, sku = lv.target.partition(":")
        return f"{site} {sku} 허가 취득 ({L(lv.from_month or 1)} 생산분부터)"
    return f"{lv.lever_type} {lv.target}"


def _n(v: object) -> str:
    f = float(v or 0)  # type: ignore[arg-type]
    return str(int(f)) if f == int(f) else f"{f:g}"


def compare_view(
    data: PlanData,
    base: engine.Result,
    items: List[Dict[str, object]],
) -> Dict[str, object]:
    """items: {"id", "name", "description", "ds_replan", "levers": List[Lever]} 목록. Base는 자동으로 첫 열."""
    if not items:
        raise ValueError("비교할 시나리오를 하나 이상 고르세요")
    if len(items) > 8:
        raise ValueError("한 번에 8개까지 비교합니다")
    cal = data.cal
    L = cal.label
    H = cal.months
    results = [
        engine.run_scenario(data, it["levers"], ds_replan=bool(it["ds_replan"]),  # type: ignore[arg-type]
                            scenario_id=str(it["id"]), name=str(it["name"]), base=base)
        for it in items
    ]
    cols = [{"id": "BASE", "name": "Base", "description": "현업 확정 DP·DS 계획", "conditions": []}] + [
        {"id": it["id"], "name": it["name"], "description": it.get("description", ""),
         "conditions": [lever_text(data, lv) for lv in it["levers"]]  # type: ignore[union-attr]
         + ([] if it["ds_replan"] else ["DS 회복 착수 안 함"])}
        for it in items
    ]
    every = [base] + results

    kpi = []
    for key, label, fmt, worse in report.KPIS:
        vals = [r.kpi[key] for r in every]
        if key == "first_unmet_month":
            texts = [L(int(v)) if v else "없음" for v in vals]
            score = [v or 10**6 for v in vals]  # 미충족이 없거나 늦게 시작할수록 좋다
            direction = -1  # 값이 클수록 좋다
        else:
            texts = [fmt(v) for v in vals]
            score = vals
            direction = worse
        cells = []
        for i, v in enumerate(vals):
            cls = ""
            if i and direction:
                d = (score[i] - score[0]) * direction
                if not (isinstance(d, float) and math.isnan(d)):
                    cls = "bad" if d > 1e-9 else "good" if d < -1e-9 else ""
            cells.append({"text": texts[i], "cls": cls})
        if direction and len(results) > 1:  # 시나리오 중 가장 좋은 값 (모두 같거나 Base보다 나쁘면 표시 안 함)
            sc = [score[i] * direction for i in range(1, len(every))]
            if max(sc) - min(sc) > 1e-9:
                best = min(sc)
                for i in range(1, len(every)):
                    if abs(score[i] * direction - best) <= 1e-9 and cells[i]["cls"] != "bad":  # Base보다 나쁘면 ★ 없음
                        cells[i]["best"] = True
        kpi.append({"label": label.strip(), "cells": cells})

    backlog = data.options.unmet_policy == "backlog"
    skus = []
    for sku in data.skus.values():
        row = []
        for r in every:
            rows = [x for x in r.sku_rows if x.sku_id == sku.sku_id]
            total = rows[-1].unmet if backlog else sum(x.unmet for x in rows)
            first = next((x.month for x in rows if x.unmet > 1e-9), 0)
            row.append({"unmet": round(total), "first": L(first) if first else ""})
        if any(c["unmet"] or c["first"] for c in row):
            skus.append({"sku_id": sku.sku_id, "grade": sku.grade, "cells": row})

    sites = []
    for s in sorted(data.sites.values(), key=lambda x: (x.priority, x.site_id)):
        row = []
        for r in every:
            add = sum(1 for b in r.dp_batches if b.status == "added" and b.site_id == s.site_id)
            can = sum(1 for b in r.dp_batches if b.status == "cancelled" and b.site_id == s.site_id)
            lock = sum(1 for b in r.dp_batches if b.status == "cancelled" and b.site_id == s.site_id
                       and b.prod_month <= s.lock_months)
            row.append({"added": add, "cancelled": can, "locked": lock})
        sites.append({"site_id": s.site_id, "type": s.type, "cells": row})

    ds = []
    for pid in data.products:
        row = []
        for r in every:
            rr = [x for x in r.ds_rows if x.product_id == pid]
            low = min(rr, key=lambda x: x.end)
            row.append({"min_kg": round(low.end, 1), "month": L(low.month),
                        "negative": sum(1 for x in rr if x.end < -1e-9)})
        ds.append({"product_id": pid, "cells": row})

    types = {lv.lever_type for it in items for lv in it["levers"]}  # type: ignore[union-attr]
    if types & MASTER_LEVERS:
        types.add("DEMAND")
    return {
        "columns": cols,
        "kpi": kpi,
        "skus": skus,
        "sites": sites,
        "ds": ds,
        "unmet_label": "기말 이월" if backlog else "기간 손실 합계",
        "horizon_end": L(H),
        "unconfirmed": [{"id": a.id, "name": a.name} for a in asm.unconfirmed(data.assumptions, types)],
    }


# ---------------------------------------------------------------- 가정 관리

APPLIES_TEXT = {"ALL": "모든 계산", "DEMAND": "판매계획 증감 시나리오", "DS_REJECT": "DS 미승인 시나리오", "L2": "L2 검증만"}
VALUE_INPUT: Dict[str, Dict[str, object]] = {  # 옵션 가정의 입력 칸
    "ss_lookahead_months": {"type": "number", "min": 1, "step": 1, "unit": "개월"},
    "grade_order": {"type": "text", "placeholder": "A>B"},
    "unmet_policy": {"type": "select", "choices": [["backlog", "backlog (다음 달 이월)"], ["lost", "lost (판매 손실)"]]},
    "qa_known_months_before": {"type": "number", "min": 0, "step": 1, "unit": "개월 전"},
    "cancel_outside_lock_first": {"type": "select", "choices": [["Y", "Y (Lock 밖부터)"], ["N", "N (등급·시점 순)"]]},
    "l2_tol_end": {"type": "number", "min": 0, "step": "any"},
    "l2_tol_cover": {"type": "number", "min": 0, "step": "any"},
}


def assumption_view(data: PlanData, folder: str) -> Dict[str, object]:
    impact = sensitivity.summary(data, folder)
    rows = []
    for a in data.assumptions:
        rows.append({
            "id": a.id, "name": a.name, "value": a.value, "status": a.status, "key": a.key,
            "applies": a.applies, "applies_text": APPLIES_TEXT.get(a.applies, a.applies), "note": a.note,
            "kind": "옵션" if a.key else "기록",
            "input": VALUE_INPUT.get(a.key) if a.key else None,
            "impact": impact.get(a.id) or {"level": "검증" if a.applies == "L2" else "-",
                                           "text": "계산 결과에는 영향 없음 (L2 검증 판정만 바뀜)" if a.applies == "L2"
                                           else "" if not a.key else "비교할 다른 값이 없음"},
        })
    counts = {s: sum(1 for a in data.assumptions if a.status == s) for s in asm.STATUSES}
    rank = {"큼": 0, "있음": 1}
    ask_first = sorted((r for r in rows if r["status"] != asm.CONFIRMED and r["impact"]["level"] in rank),
                       key=lambda r: (rank[r["impact"]["level"]], -float(r["impact"].get("max_pp", 0))))
    return {
        "rows": rows,
        "statuses": list(asm.STATUSES),
        "counts": counts,
        "source": "assumptions.csv" if (Path(folder) / "assumptions.csv").exists() else "내부 기본값 (저장하면 assumptions.csv를 만듭니다)",
        "ask_first": [{"id": r["id"], "name": r["name"], "level": r["impact"]["level"], "text": r["impact"]["text"]} for r in ask_first],
        "scenarios": [{"id": sid, "name": sc.name} for sid, sc in data.scenarios.items()],
        "l2_file": (Path(folder) / "expected_base.csv").exists(),
    }
