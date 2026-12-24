"""대시보드: 작업본 기준정보로 계산한 Base의 수급·재고·능력 현황과 역할별 확인 사항.

기준정보가 바뀌면 웹 서버가 다시 계산하고, 열려 있는 모든 화면에 알린다(SSE).
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence

from . import checks, engine, workspace
from .model import PlanData

# L1 경고 → 먼저 볼 역할
FINDING_ROLE = {
    "dp_slots": "DP", "dp_lt": "DP", "license": "DP",
    "ds_slots": "DS", "ds_negative": "DS",
    "license_none": "SUPPLY", "base_unmet": "SUPPLY", "demand_gap": "SUPPLY", "init_stock": "SUPPLY",
    "sku_product": "SUPPLY", "dup_batch": "SUPPLY", "ledger": "SUPPLY",
}


def _num(x: float, digits: int = 1) -> Optional[float]:
    """JSON에 못 넣는 무한대·NaN은 None (재고 개월: 앞으로 수요가 없으면 무한대)."""
    return round(x, digits) if math.isfinite(x) else None


def _status_sku(r: engine.SkuRow) -> str:
    if r.unmet > 1e-9:
        return "short"
    if r.end < r.ss_target - 1e-9:
        return "low"
    return "ok"


def _status_ds(r: engine.DSRow) -> str:
    if r.end < -1e-9:
        return "short"
    if r.end < r.ss_target - 1e-9:
        return "low"
    return "ok"


def view(
    data: PlanData,
    base: engine.Result,
    findings: Sequence[checks.Finding],
    folder: str,
    version: int,
) -> Dict[str, object]:
    cal = data.cal
    months = [cal.label(m) for m in cal.range]

    balance = []
    for sku in data.skus.values():
        rows = [r for r in base.sku_rows if r.sku_id == sku.sku_id]
        balance.append({
            "sku_id": sku.sku_id, "grade": sku.grade,
            "demand": sum(r.demand for r in rows), "supply": round(sum(r.receipt for r in rows)),
            "unmet": round(rows[-1].unmet if data.options.unmet_policy == "backlog" else sum(r.unmet for r in rows)),
            "cells": [{"cover": _num(r.cover_months), "end": round(r.end), "ss": round(r.ss_target),
                       "status": _status_sku(r)} for r in rows],
        })

    ds = []
    for pid in data.products:
        rows = [r for r in base.ds_rows if r.product_id == pid]
        ds.append({"product_id": pid,
                   "cells": [{"end": round(r.end, 1), "cover": _num(r.cover_months), "ss": round(r.ss_target, 1),
                              "status": _status_ds(r)} for r in rows]})

    def util(used: Dict[tuple, int], key: str, slots: int) -> List[Dict[str, object]]:
        return [{"used": used.get((key, m), 0), "slots": slots,
                 "pct": round(100 * used.get((key, m), 0) / slots) if slots else (100 if used.get((key, m)) else 0)}
                for m in cal.range]

    dp_used: Dict[tuple, int] = {}
    for b in base.dp_batches:
        if b.status != "cancelled" and 1 <= b.prod_month <= cal.months:
            dp_used[(b.site_id, b.prod_month)] = dp_used.get((b.site_id, b.prod_month), 0) + 1
    ds_used: Dict[tuple, int] = {}
    for b in base.ds_batches:
        if b.status != "rejected" and 1 <= b.start_month <= cal.months:
            ds_used[(b.line_id, b.start_month)] = ds_used.get((b.line_id, b.start_month), 0) + 1
    capacity = (
        [{"kind": "DP", "id": s.site_id, "sub": s.type, "cells": util(dp_used, s.site_id, s.slots)}
         for s in sorted(data.sites.values(), key=lambda x: (x.priority, x.site_id))]
        + [{"kind": "DS", "id": x.line_id, "sub": "DS 라인", "cells": util(ds_used, x.line_id, x.slots)}
           for x in data.lines.values()]
    )

    log = workspace.log(folder, 200)
    diff = workspace.diff(folder)
    open_tasks = workspace.tasks(folder, open_only=True)
    roles = []
    for role, label in workspace.ROLES.items():
        owned = sum(1 for e in workspace.ENTITIES.values() for f in e.fields if f.owner == role) \
            + sum(1 for e in workspace.ENTITIES.values() if e.owner == role)
        mine_diff = [d for d in diff if _owner_of(d) == role]
        seen = workspace.acked(folder, role)
        inbound = [x for x in log if x["role"] != role and x["action"] in ("set", "add", "delete")
                   and role in workspace.affects(x["entity"], x["field"])[1] and int(x["id"]) not in seen]
        mine = [t for t in open_tasks if t["role"] == role]
        roles.append({
            "role": role, "label": label, "owned": owned, "diff": len(mine_diff),
            "findings": [{"level": f.level, "message": f.message} for f in findings if FINDING_ROLE.get(f.code, "SUPPLY") == role],
            "inbound": [entry(x) for x in inbound[:5]],
            "inbound_count": len(inbound),
            "inbound_ids": [int(x["id"]) for x in inbound],
            "tasks": [{"id": t["id"], "title": t["title"], "kind": t["kind"]} for t in mine[:4]],
            "task_count": len(mine),
        })

    k = base.kpi
    return {
        "version": version,
        "months": months,
        "kpi": {
            "fill_rate": k["fill_rate"], "unmet_units": k["unmet_units"], "sku_below_ss": k["sku_below_ss"],
            "ds_min_cover": _num(k["ds_min_cover"], 2), "ds_negative_months": k["ds_negative_months"],
            "errors": sum(1 for f in findings if f.level == "error"),
            "warnings": sum(1 for f in findings if f.level == "warn"),
        },
        "balance": balance,
        "ds": ds,
        "capacity": capacity,
        "roles": roles,
        "log": [entry(x) for x in log[:15]],
        "workspace": {"exists": workspace.exists(folder), "diff": len(diff)},
        "tasks": {"open": len(open_tasks)},
    }


def _owner_of(d: Dict[str, str]) -> str:
    e = workspace.ENTITIES[d["entity"]]
    return e.field(d["field"]).owner if d["field"] else e.owner


def entry(x: Dict[str, str]) -> Dict[str, object]:
    text, roles = workspace.affects(x.get("entity", ""), x.get("field", "")) if x.get("entity") else ("", ())
    return {"id": x["id"], "ts": x["ts"], "role": x["role"], "role_label": workspace.ROLES.get(x["role"], x["role"]),
            "text": workspace.describe(x), "reason": x.get("reason", ""), "affects": text,
            "affects_roles": [workspace.ROLES[r] for r in roles]}
