"""연동: 작업본 계획을 확정본과 비교해 역할별 할 일(제안)을 만든다.

흐름 (제안 후 승인):
  판매계획 ↑ → SKU 소요 → [DP] 추가 생산 제안 (허가 Site · Lock 밖 · 빈 슬롯)
  DP 계획 ↑ → DS 소요(kg) → DS 부족 → [DS] 회복 착수 제안 (라인 빈 슬롯)
  회복으로 못 막음 → [DP] 취소 제안 · [공급기획] 미충족 조정
  추가 생산 불가 → [공급기획] 판매계획 조정 검토

엔진의 균형 로직(_add_dp_for_demand, _resolve_ds_shortage)을 그대로 쓴다. 기준은 확정본:
확정본에서 이미 안전재고 아래였던 달은 확정본 수준까지만 메운다 → 현업이 받아들인 문제를 다시 할 일로 올리지 않는다.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from typing import Dict, List, Optional

from . import engine
from .model import PlanData

EPS = 1e-6


@dataclass
class _Row:
    net: float
    ss_target: float
    end: float


class _Reference:
    """확정본 결과를 월 이름으로 찾는다. 작업본에만 있는 SKU·월은 '문제 없음'으로 본다."""

    def __init__(self, work: PlanData, confirmed: PlanData, res: engine.Result) -> None:
        self.work = work
        lab = confirmed.cal.label
        self.sku = {(r.sku_id, lab(r.month)): r for r in res.sku_rows}
        self.ds = {(r.product_id, lab(r.month)): r for r in res.ds_rows}

    def sku_row(self, sku_id: str, m: int):
        return self.sku.get((sku_id, self.work.cal.label(m))) or _Row(math.inf, 0.0, math.inf)

    def ds_row(self, pid: str, m: int):
        return self.ds.get((pid, self.work.cal.label(m))) or _Row(0.0, 0.0, 0.0)


def propose(work: PlanData, confirmed: PlanData) -> List[Dict[str, object]]:
    """할 일 제안 목록. 각 항목: sig(같은 제안 식별), role, kind, title, detail, proposal(승인 시 적용할 변경 또는 None)."""
    cal = work.cal
    L = cal.label
    ref = _Reference(work, confirmed, engine.run_base(confirmed))
    ref_unmet = _unmet_by_sku(confirmed, engine.run_base(confirmed))

    dp = copy.deepcopy(work.dp_batches)
    ds = copy.deepcopy(work.ds_batches)
    events: List[engine.Event] = []
    engine._add_dp_for_demand(work, work.demand, dp, ref, list(work.skus), events)  # type: ignore[arg-type]
    engine._resolve_ds_shortage(work, dp, ds, ref, True, events, {})  # type: ignore[arg-type]

    out: List[Dict[str, object]] = []
    seen: Dict[str, int] = {}

    def sig(base: str) -> str:
        seen[base] = seen.get(base, 0) + 1
        return f"{base}|{seen[base]}"

    for b in dp:
        if b.status == "added":
            out.append({
                "sig": sig(f"dp_add|{b.sku_id}|{b.site_id}|{L(b.prod_month)}"),
                "role": "DP", "kind": "dp_add",
                "title": f"{b.sku_id} DP 1배치 추가 — {b.site_id} {L(b.prod_month)} 생산 ({L(b.supply_month)} 공급)",
                "detail": f"작업본 판매계획·DP 계획으로 계산하면 {b.sku_id}의 {L(b.supply_month)} 재고가 안전재고 목표보다 모자랍니다. "
                          f"허가·Lock·빈 슬롯을 따져 {b.site_id}에 배정을 제안합니다."
                          + (" (증설 슬롯 필요)" if "증설" in b.note else ""),
                "proposal": {"op": "add", "entity": "planned_dp",
                             "row": {"sku_id": b.sku_id, "site_id": b.site_id, "prod_month": L(b.prod_month),
                                     "supply_month": "", "units": "", "ds_kg": ""}},
            })
        elif b.status == "cancelled" and not b.batch_id.startswith("ADD-"):
            locked = b.prod_month <= work.sites[b.site_id].lock_months
            out.append({
                "sig": sig(f"dp_cancel|{b.batch_id}"),
                "role": "DP", "kind": "dp_cancel",
                "title": f"{b.batch_id} 취소 검토 — {b.sku_id} {b.site_id} {L(b.prod_month)} 생산"
                         + (" · Lock 구간" if locked else ""),
                "detail": f"{b.note}. DS 회복 착수로도 모자라 이 배치에 들어갈 DS가 없습니다."
                          + (" Lock 구간이라 CMO와 용역비를 먼저 확인해야 합니다." if locked else ""),
                "proposal": {"op": "delete", "entity": "planned_dp", "item": b.batch_id},
            })
    for d in ds:
        if d.status == "added":
            out.append({
                "sig": sig(f"ds_add|{d.product_id}|{d.line_id}|{L(d.start_month)}"),
                "role": "DS", "kind": "ds_add",
                "title": f"{d.product_id} DS {d.kg:g}kg 착수 — {d.line_id} {L(d.start_month)} ({L(d.approve_month)} 승인)",
                "detail": f"작업본 DP 계획의 DS 투입을 맞추려면 {d.product_id} DS가 {L(d.approve_month)}까지 더 필요합니다. "
                          f"라인 빈 슬롯 중 가장 늦게 착수할 수 있는 달을 제안합니다.",
                "proposal": {"op": "add", "entity": "planned_ds",
                             "row": {"product_id": d.product_id, "line_id": d.line_id, "start_month": L(d.start_month),
                                     "approve_month": "", "kg": ""}},
            })

    # 공급기획: 확정본보다 미충족이 늘어난 SKU (원인 이벤트를 붙인다)
    gap_skus = set()
    final = engine.Result("X", "제안 반영", work.demand, dp, ds, engine.sku_ledger(work, work.demand, dp), [])
    unmet = _unmet_by_sku(work, final)
    for sku_id, (qty, first) in unmet.items():
        before = ref_unmet.get(sku_id, (0.0, 0))[0]
        if qty <= before + EPS:
            continue
        causes = [e.message for e in events if e.kind in ("no_capacity", "ds_replan_fail", "ds_negative", "dp_cancel")
                  and (sku_id in e.message or work.skus[sku_id].product_id in e.message)]
        out.append({
            "sig": sig(f"unmet|{sku_id}|{L(first)}"),
            "role": "SUPPLY", "kind": "supply_gap",
            "title": f"{sku_id} 판매계획 미충족 {qty - before:,.0f} unit — {L(first)}부터",
            "detail": "제안을 모두 승인해도 남는 부족입니다. 판매 이연·권역 조정 또는 슬롯·허가 확보를 검토하세요. "
                      + (" / ".join(causes[:3]) if causes else ""),
            "proposal": None,
        })
        gap_skus.add(sku_id)

    # 공급기획: 미충족까지는 아니지만 안전재고 아래로 내려가는데 막을 방법이 없는 SKU (말없이 사라지면 안 된다)
    for b in dp:
        if b.status == "cancelled" and b.batch_id.startswith("ADD-") and b.sku_id not in gap_skus:
            out.append({
                "sig": sig(f"risk|ds|{b.sku_id}|{L(b.supply_month)}"),
                "role": "SUPPLY", "kind": "supply_risk",
                "title": f"{b.sku_id} {L(b.supply_month)} 안전재고 미달 — DS 부족으로 추가 생산 불가",
                "detail": f"판매계획을 맞추려면 {b.site_id} {L(b.prod_month)}에 DP 1배치를 더 만들어야 하지만 "
                          f"{work.skus[b.sku_id].product_id} DS가 모자라 넣을 수 없습니다. 판매는 지키지만 안전재고 아래로 내려갑니다. "
                          "DS 회복 일정·안전재고 예외 승인을 검토하세요.",
                "proposal": None,
            })
    for e in events:
        sku_id = e.message.split(" ", 1)[0]
        if e.kind == "no_capacity" and sku_id in work.skus and sku_id not in gap_skus:
            out.append({
                "sig": sig(f"risk|cap|{sku_id}|{L(e.month)}"),
                "role": "SUPPLY", "kind": "supply_risk",
                "title": f"{sku_id} 안전재고 미달 위험 — " + e.message.split(" — ", 1)[-1],
                "detail": f"{e.message}. 판매는 지키지만 안전재고 아래로 내려갑니다. 슬롯 증설·허가 확보·판매 조정을 검토하세요.",
                "proposal": None,
            })
    return out


def _unmet_by_sku(data: PlanData, res: engine.Result) -> Dict[str, tuple]:
    backlog = data.options.unmet_policy == "backlog"
    out = {}
    for sku_id in data.skus:
        rows = [r for r in res.sku_rows if r.sku_id == sku_id]
        if not rows:
            continue
        qty = rows[-1].unmet if backlog else sum(r.unmet for r in rows)
        first = next((r.month for r in rows if r.unmet > EPS), 0)
        out[sku_id] = (qty, first)
    return out


def apply_row(proposal: Dict[str, object], override: Optional[Dict[str, str]] = None) -> Dict[str, object]:
    """'수정 후 승인': 제안 행의 일부 값을 담당자가 바꾼다 (키·제품은 그대로)."""
    out = copy.deepcopy(proposal)
    if override and out.get("op") == "add":
        row = out["row"]  # type: ignore[index]
        for k, v in override.items():
            if k in row and k not in ("sku_id", "product_id"):  # 무엇을 만들지는 바꾸지 않는다
                row[k] = str(v)
    return out
