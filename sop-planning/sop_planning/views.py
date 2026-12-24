"""웹 화면에 보낼 데이터를 만든다. 계산은 엔진·검증 모듈을 그대로 쓰고, 여기서는 모아서 정리만 한다.

기준정보 화면은 읽기 전용이다. 기준정보의 원본은 현업 파일이고, 바꿔 보고 싶은 값은
시나리오(슬롯·허가 변경)로 다룬다. 그래야 Base가 현업 계획과 같게 유지된다.
"""

from __future__ import annotations

from typing import Dict, List

from . import assumptions as asm
from . import checks, engine
from .model import PlanData


def master_view(data: PlanData, folder: str) -> Dict[str, object]:
    cal = data.cal
    H = cal.months
    base = engine.run_base(data)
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
