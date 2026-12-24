"""웹 화면에 보낼 데이터를 만든다. 계산은 엔진·검증 모듈을 그대로 쓰고, 여기서는 모아서 정리만 한다.

기준정보 화면은 읽기 전용이다. 기준정보의 원본은 현업 파일이고, 바꿔 보고 싶은 값은
시나리오(슬롯·허가 변경)로 다룬다. 그래야 Base가 현업 계획과 같게 유지된다.
"""

from __future__ import annotations

import math
import re
from typing import Dict, List, Optional

from . import assumptions as asm
from . import checks, engine, report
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
