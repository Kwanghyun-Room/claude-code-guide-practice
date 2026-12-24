"""계산 엔진 (계획 입력형).

Base = 현업이 확정한 DP·DS 계획을 그대로 수불만 계산한다.
시나리오 = Base 계획을 고정한 채, 이벤트가 영향을 주는 부분만 바꾼다.

  1. 판매계획 조정(DEMAND)과 DS QA 미승인(DS_REJECT) 반영. 기준정보 변경(CAPACITY 슬롯 증설,
     LICENSE 허가 취득)은 2의 추가 배정에만 쓰인다 → 판매계획 증가와 함께 써야 효과가 있다
  2. 판매계획이 늘어난 SKU만 DP 배치를 추가 배정 (허가 Site, Lock 구간 밖, 빈 슬롯, priority 순)
  3. DS가 Base보다 더 모자라면
       - ds_replan이면 DS 라인 빈 슬롯에 DS 배치를 추가 착수
       - 그래도 모자라면 그 DS를 쓰는 DP 배치를 취소 (추가분 → 등급 B → 늦은 배치 순)
  4. SKU·DS 수불 재계산 → Base 대비 차이 = 시나리오 효과
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .model import DPBatch, DSBatch, Lever, PlanData, Scenario

EPS = 1e-9


@dataclass
class SkuRow:
    sku_id: str
    month: int
    demand: int
    backlog_in: int
    begin: float
    receipt: float
    rtf: float
    end: float
    unmet: float
    cover_months: float
    ss_target: float

    @property
    def net(self) -> float:
        return self.end - self.unmet


@dataclass
class DSRow:
    product_id: str
    month: int
    begin: float
    approved: float
    consumed: float
    end: float
    cover_months: float
    ss_target: float


@dataclass
class Event:
    month: int
    kind: str  # reject / dp_add / dp_cancel / ds_add / ds_replan_fail / ds_negative / no_capacity
    message: str


@dataclass
class Result:
    scenario_id: str
    name: str
    demand: Dict[str, Dict[int, int]]
    dp_batches: List[DPBatch]
    ds_batches: List[DSBatch]
    sku_rows: List[SkuRow]
    ds_rows: List[DSRow]
    events: List[Event] = field(default_factory=list)
    kpi: Dict[str, float] = field(default_factory=dict)

    def sku_row(self, sku_id: str, m: int) -> SkuRow:
        return next(r for r in self.sku_rows if r.sku_id == sku_id and r.month == m)

    def ds_row(self, product_id: str, m: int) -> DSRow:
        return next(
            r for r in self.ds_rows if r.product_id == product_id and r.month == m
        )


# ---------------------------------------------------------------- 수불


def _avg_ahead(values: Dict[int, float], m: int, last: int, n: int) -> float:
    ahead = [values.get(k, 0.0) for k in range(m + 1, min(m + n, last) + 1)]
    if not ahead:
        ahead = [values.get(m, 0.0)]
    return sum(ahead) / len(ahead)


def _cover(end: float, avg: float) -> float:
    if avg <= EPS:
        return math.inf if end > EPS else 0.0
    return end / avg


def sku_ledger(
    data: PlanData,
    demand: Dict[str, Dict[int, int]],
    dp_batches: Iterable[DPBatch],
    only: Optional[Sequence[str]] = None,
) -> List[SkuRow]:
    """SKU 수불: 기초 + 입고 − RTF = 기말. 못 맞춘 판매계획은 다음 달로 이월."""
    H = data.cal.months
    receipt: Dict[str, Dict[int, float]] = {}
    for b in dp_batches:
        if b.status != "cancelled" and 1 <= b.supply_month <= H:
            r = receipt.setdefault(b.sku_id, {})
            r[b.supply_month] = r.get(b.supply_month, 0) + b.units
    rows = []
    for sku_id in only or list(data.skus):
        p = data.products[data.skus[sku_id].product_id]
        dem = {m: float(demand.get(sku_id, {}).get(m, 0)) for m in data.cal.range}
        stock = data.sku_stock.get(sku_id, 0.0)
        backlog = 0.0
        carry = data.options.unmet_policy == "backlog"
        for m in data.cal.range:
            rec = receipt.get(sku_id, {}).get(m, 0.0)
            avail = stock + rec
            req = dem[m] + (backlog if carry else 0.0)
            rtf = min(req, avail)
            end = avail - rtf
            unmet = req - rtf
            avg = _avg_ahead(dem, m, H, data.options.ss_lookahead_months)
            rows.append(
                SkuRow(
                    sku_id,
                    m,
                    int(dem[m]),
                    int(backlog if carry else 0),
                    stock,
                    rec,
                    rtf,
                    end,
                    unmet,
                    _cover(end, avg),
                    p.dp_ss_months * avg,
                )
            )
            stock, backlog = end, unmet
    return rows


def ds_ledger(
    data: PlanData, dp_batches: Iterable[DPBatch], ds_batches: Iterable[DSBatch]
) -> List[DSRow]:
    """DS 수불 (kg): 기초 + QA 승인 − DP 투입 = 기말. 음수면 DS 부족."""
    H = data.cal.months
    cons: Dict[str, Dict[int, float]] = {p: {} for p in data.products}
    appr: Dict[str, Dict[int, float]] = {p: {} for p in data.products}
    for b in dp_batches:
        if b.status != "cancelled" and 1 <= b.ds_month <= H:
            pid = data.skus[b.sku_id].product_id
            cons[pid][b.ds_month] = cons[pid].get(b.ds_month, 0) + b.ds_kg
    for d in ds_batches:
        if d.status != "rejected" and 1 <= d.approve_month <= H:
            appr[d.product_id][d.approve_month] = (
                appr[d.product_id].get(d.approve_month, 0) + d.kg
            )
    rows = []
    for pid, p in data.products.items():
        stock = data.ds_stock.get(pid, 0.0)
        for m in data.cal.range:
            a, c = appr[pid].get(m, 0.0), cons[pid].get(m, 0.0)
            end = stock + a - c
            avg = _avg_ahead(cons[pid], m, H, data.options.ss_lookahead_months)
            rows.append(
                DSRow(pid, m, stock, a, c, end, _cover(end, avg), p.ds_ss_months * avg)
            )
            stock = end
    return rows


# ---------------------------------------------------------------- 시나리오


def apply_demand(
    data: PlanData, levers: Iterable[Lever]
) -> Dict[str, Dict[int, int]]:
    demand = {k: dict(v) for k, v in data.demand.items()}
    for lv in levers:
        if lv.lever_type != "DEMAND":
            continue
        fm = lv.from_month or 1
        tm = lv.to_month or data.cal.months
        for s in data.skus.values():
            if lv.target in ("*", s.region, s.sku_id, s.product_id):
                row = demand.setdefault(s.sku_id, {})
                for m in range(max(fm, 1), min(tm, data.cal.months) + 1):
                    row[m] = round(row.get(m, 0) * (1 + (lv.value or 0) / 100))
    return demand


def _site_used(dp: Iterable[DPBatch]) -> Dict[tuple, int]:
    used: Dict[tuple, int] = {}
    for b in dp:
        if b.status != "cancelled":
            used[(b.site_id, b.prod_month)] = used.get((b.site_id, b.prod_month), 0) + 1
    return used


def _add_dp_for_demand(
    data: PlanData,
    demand: Dict[str, Dict[int, int]],
    dp: List[DPBatch],
    base: Result,
    changed: List[str],
    events: List[Event],
    extra_slots: Optional[Dict[Tuple[str, int], int]] = None,
    extra_lic: Optional[Dict[Tuple[str, str], int]] = None,
) -> None:
    """판매계획이 바뀐 SKU만, Base보다 나빠진 만큼 DP 배치를 추가한다.

    목표 순재고(기말 − 미충족) = 늘어난 판매계획 기준 안전재고. 다만 Base가 그 달에
    이미 안전재고 아래였다면 Base 수준까지만 메운다 → 차이에 Base의 문제가 섞이지 않는다.
    """
    cal = data.cal
    extra_slots = extra_slots or {}
    extra_lic = extra_lic or {}  # (site, sku) → 이 생산월부터 허가

    def lic_from(site_id: str, sku_id: str) -> Optional[int]:
        """이 Site에서 이 SKU를 생산할 수 있는 첫 생산월. 없으면 None."""
        if data.licensed(site_id, sku_id):
            return 1
        return extra_lic.get((site_id, sku_id))

    used = _site_used(dp)
    sites = sorted(data.sites.values(), key=lambda s: (s.priority, s.site_id))
    seq = 0
    order = sorted(changed, key=lambda k: (data.options.grade_rank(data.skus[k].grade), k))
    blocked: Dict[str, List[int]] = {}  # SKU → 추가 생산을 못 한 달
    for m in cal.range:
        for sku_id in order:
            sku = data.skus[sku_id]
            p = data.products[sku.product_id]
            ok_sites = [s for s in sites if lic_from(s.site_id, sku_id) is not None]  # A12
            while True:
                row = sku_ledger(data, demand, dp, only=[sku_id])[m - 1]
                b_row = base.sku_row(sku_id, m)
                target = (
                    row.ss_target
                    if b_row.net >= b_row.ss_target - EPS
                    else min(row.ss_target, b_row.net)
                )
                if row.net >= target - EPS:
                    break
                placed = None
                for supply in range(m, 0, -1):  # 늦을수록 재고 부담이 적다
                    for s in ok_sites:
                        prod = supply - s.dp_lt
                        if prod < 1 or prod <= s.lock_months:
                            continue
                        if prod < (lic_from(s.site_id, sku_id) or 1):  # 허가 취득 전
                            continue
                        if used.get((s.site_id, prod), 0) >= s.slots + extra_slots.get((s.site_id, prod), 0):
                            continue
                        placed = (s, prod, supply)
                        break
                    if placed:
                        break
                if not placed:
                    blocked.setdefault(sku_id, []).append(m)
                    break
                s, prod, supply = placed
                tags = []
                if used.get((s.site_id, prod), 0) >= s.slots:
                    tags.append("증설 슬롯")
                if not data.licensed(s.site_id, sku_id):
                    tags.append("신규 허가")
                seq += 1
                used[(s.site_id, prod)] = used.get((s.site_id, prod), 0) + 1
                b = DPBatch(
                    batch_id=f"ADD-DP-{seq:03d}",
                    sku_id=sku_id,
                    site_id=s.site_id,
                    prod_month=prod,
                    supply_month=supply,
                    units=p.dp_batch_units,
                    ds_month=prod - s.ds_transfer_lt,
                    ds_kg=p.ds_kg_per_dp_batch,
                    status="added",
                    note="판매계획 증가분" + "".join(f" · {t}" for t in tags),
                )
                dp.append(b)
                events.append(
                    Event(
                        prod,
                        "dp_add",
                        f"{cal.label(prod)} {s.site_id} {sku_id} DP 추가 생산 "
                        f"({cal.label(supply)} 공급)" + "".join(f" · {t}" for t in tags),
                    )
                )
    for sku_id, months in blocked.items():  # SKU마다 한 줄
        ok = [x.site_id for x in sites if lic_from(x.site_id, sku_id) is not None]
        names = [
            sid if (lic_from(sid, sku_id) or 1) <= 1 else f"{sid}({cal.label(lic_from(sid, sku_id) or 1)} 생산분부터)"
            for sid in ok
        ]
        if not ok:
            why = "허가된 DP Site 없음"
        elif data.licenses is not None or extra_lic:
            why = f"허가 Site({', '.join(names)})에 Lock 밖 빈 슬롯 없음"
        else:
            why = "Lock 밖 빈 슬롯 없음"
        span = cal.label(months[0]) + (f"~{cal.label(months[-1])}" if len(months) > 1 else "")
        events.append(
            Event(
                months[0],
                "no_capacity",
                f"{sku_id} 추가 생산 불가 {len(months)}개월 ({span}) — {why}",
            )
        )


def _resolve_ds_shortage(
    data: PlanData,
    dp: List[DPBatch],
    ds: List[DSBatch],
    base: Result,
    replan: bool,
    events: List[Event],
    known: Dict[str, int],
) -> None:
    """known[pid] = 이 제품의 문제를 알게 되는 달. 그 전의 착수·투입은 되돌릴 수 없다."""
    cal = data.cal
    seq = 0
    replan_failed: set = set()
    for pid in data.products:
        k = max(1, known.get(pid, 1))
        while True:
            rows = [r for r in ds_ledger(data, dp, ds) if r.product_id == pid]
            short = next(
                (
                    r
                    for r in rows
                    if r.end < min(0.0, base.ds_row(pid, r.month).end) - EPS
                ),
                None,
            )
            if short is None:
                break
            m = short.month
            if replan:
                added = _try_add_ds(data, ds, pid, m, earliest=k)
                if added:
                    seq += 1
                    added.batch_id = f"ADD-DS-{seq:03d}"
                    events.append(
                        Event(
                            added.start_month,
                            "ds_add",
                            f"{cal.label(added.start_month)} {added.line_id} {pid} "
                            f"DS {added.kg:g}kg 추가 착수 "
                            f"({cal.label(added.approve_month)} 승인)",
                        )
                    )
                    continue
                if pid not in replan_failed:
                    replan_failed.add(pid)
                    lt = min(x.lt for x in data.lines.values())
                    events.append(
                        Event(
                            m,
                            "ds_replan_fail",
                            f"{cal.label(m)} {pid} DS 추가 착수로 못 막음 — "
                            + (
                                f"{cal.label(m)} 승인에는 {cal.label(m - lt)}까지 "
                                f"착수해야 하나 문제를 아는 시점이 {cal.label(k)}"
                                if m - lt < k
                                else f"{cal.label(k)}~{cal.label(m - lt)} 라인 빈 슬롯 없음"
                            ),
                        )
                    )
            cands = [
                b
                for b in dp
                if b.status != "cancelled"
                and data.skus[b.sku_id].product_id == pid
                and k <= b.ds_month <= m  # 알기 전에 투입한 DS는 이미 쓰였다 (추가분도 같음)
            ]
            if not cands:
                events.append(
                    Event(
                        m,
                        "ds_negative",
                        f"{cal.label(m)} {pid} DS {short.end:.1f}kg — 취소할 수 있는 "
                        f"DP 배치가 없음 ({cal.label(k)} 이전 투입분은 이미 사용됨)",
                    )
                )
                break
            cands.sort(
                key=lambda b: (
                    b.status != "added",  # 추가분부터
                    data.options.cancel_outside_lock_first
                    and b.prod_month <= data.sites[b.site_id].lock_months,  # Lock 밖부터
                    -data.options.grade_rank(data.skus[b.sku_id].grade),  # 뒤 등급부터
                    -b.ds_month,  # 부족한 달에 가까운 배치부터
                    -b.supply_month,
                )
            )
            b = cands[0]
            b.status = "cancelled"
            locked = b.prod_month <= data.sites[b.site_id].lock_months
            b.note = f"{pid} DS 부족" + (" · Lock 구간 (용역비 확인)" if locked else "")
            events.append(
                Event(
                    m,
                    "dp_cancel",
                    f"{cal.label(m)} {pid} DS 부족 → {b.site_id} {b.sku_id} "
                    f"{b.batch_id} 취소 ({cal.label(b.supply_month)} 공급분)"
                    + (" · Lock 구간" if locked else ""),
                )
            )


def _try_add_ds(
    data: PlanData, ds: List[DSBatch], pid: str, need_month: int, earliest: int = 1
) -> Optional[DSBatch]:
    p = data.products[pid]
    for line in sorted(data.lines.values(), key=lambda x: x.line_id):
        used: Dict[int, int] = {}
        for d in ds:
            if d.line_id == line.line_id:
                used[d.start_month] = used.get(d.start_month, 0) + 1
        for start in range(need_month - line.lt, max(earliest, 1) - 1, -1):
            if used.get(start, 0) < line.slots:
                d = DSBatch(
                    "ADD-DS",
                    pid,
                    line.line_id,
                    start,
                    start + line.lt,
                    p.ds_batch_kg,
                    status="added",
                )
                ds.append(d)
                return d
    return None


def run_base(data: PlanData) -> Result:
    dp = copy.deepcopy(data.dp_batches)
    ds = copy.deepcopy(data.ds_batches)
    res = Result(
        "BASE",
        "Base",
        data.demand,
        dp,
        ds,
        sku_ledger(data, data.demand, dp),
        ds_ledger(data, dp, ds),
    )
    res.kpi = kpi(data, res)
    return res


def run_scenario(
    data: PlanData,
    levers: Sequence[Lever],
    *,
    ds_replan: bool = False,
    scenario_id: str = "X",
    name: str = "사용자 조합",
    base: Optional[Result] = None,
) -> Result:
    base = base or run_base(data)
    events: List[Event] = []
    demand = apply_demand(data, levers)
    dp = copy.deepcopy(data.dp_batches)
    ds = copy.deepcopy(data.ds_batches)

    extra_slots: Dict[Tuple[str, int], int] = {}
    extra_lic: Dict[Tuple[str, str], int] = {}
    for lv in levers:
        if lv.lever_type == "DS_REJECT":
            hit = [d for d in ds if d.batch_id == lv.target]
            if not hit:
                raise ValueError(f"DS_REJECT 대상 배치 {lv.target}가 DS 계획에 없습니다")
            for d in hit:
                d.status = "rejected"
                events.append(
                    Event(
                        d.approve_month,
                        "reject",
                        f"{data.cal.label(d.approve_month)} {d.batch_id} "
                        f"({d.product_id} {d.kg:g}kg) QA 미승인 → DS 재고 제외",
                    )
                )
        elif lv.lever_type == "CAPACITY":
            site = data.sites.get(lv.target)
            if site is None:
                raise ValueError(f"CAPACITY 대상 Site {lv.target}가 dp_sites.csv에 없습니다")
            n = lv.value or 0
            if n < 1 or n != int(n):
                raise ValueError(f"CAPACITY 증설 슬롯은 1 이상의 정수여야 합니다 ({lv.value})")
            for m in range(max(lv.from_month or 1, 1), min(lv.to_month or data.cal.months, data.cal.months) + 1):
                extra_slots[(site.site_id, m)] = extra_slots.get((site.site_id, m), 0) + int(n)
        elif lv.lever_type == "LICENSE":
            sid, _, sku_id = lv.target.partition(":")
            if sid not in data.sites or sku_id not in data.skus:
                raise ValueError(f"LICENSE 대상은 'Site:SKU' 형식이어야 합니다 ({lv.target})")
            m = max(lv.from_month or 1, 1)
            extra_lic[(sid, sku_id)] = min(m, extra_lic.get((sid, sku_id), m))
        elif lv.lever_type != "DEMAND":
            raise ValueError(f"알 수 없는 lever_type: {lv.lever_type}")

    changed = [
        k
        for k in data.skus
        if any(
            demand.get(k, {}).get(m, 0) != data.demand.get(k, {}).get(m, 0)
            for m in data.cal.range
        )
    ]
    if changed:
        _add_dp_for_demand(data, demand, dp, base, changed, events, extra_slots, extra_lic)
    known: Dict[str, int] = {}
    for d in ds:
        if d.status == "rejected":  # 승인 예정월 − qa_known_months_before에 알게 된다
            m = d.approve_month - data.options.qa_known_months_before
            known[d.product_id] = max(known.get(d.product_id, 1), m)
    _resolve_ds_shortage(data, dp, ds, base, ds_replan, events, known)

    res = Result(
        scenario_id,
        name,
        demand,
        dp,
        ds,
        sku_ledger(data, demand, dp),
        ds_ledger(data, dp, ds),
        sorted(events, key=lambda e: e.month),
    )
    res.kpi = kpi(data, res)
    return res


def run_named(data: PlanData, scenario_id: str, base: Optional[Result] = None) -> Result:
    if scenario_id.upper() in ("BASE", "S0"):
        return base or run_base(data)
    sc: Optional[Scenario] = data.scenarios.get(scenario_id)
    levers = [lv for lv in data.levers if lv.scenario_id == scenario_id]
    if sc is None and not levers:
        raise ValueError(f"시나리오 {scenario_id}가 scenarios.csv/levers.csv에 없습니다")
    return run_scenario(
        data,
        levers,
        ds_replan=sc.ds_replan if sc else False,
        scenario_id=scenario_id,
        name=sc.name if sc else scenario_id,
        base=base,
    )


# ---------------------------------------------------------------- KPI


def kpi(data: PlanData, res: Result) -> Dict[str, float]:
    H = data.cal.months
    dem = sum(r.demand for r in res.sku_rows)
    rtf = sum(r.rtf for r in res.sku_rows)
    if data.options.unmet_policy == "backlog":  # 마지막 달에 남은 이월
        unmet_end = sum(r.unmet for r in res.sku_rows if r.month == H)
    else:  # 판매 손실 합계
        unmet_end = sum(r.unmet for r in res.sku_rows)
    first = min((r.month for r in res.sku_rows if r.unmet > EPS), default=0)
    ds_min = min((r.cover_months for r in res.ds_rows), default=0.0)
    return {
        "fill_rate": rtf / dem if dem else 1.0,
        "unmet_units": unmet_end,
        "first_unmet_month": first,
        "sku_below_ss": sum(
            1 for r in res.sku_rows if r.end < r.ss_target - EPS and r.month < H
        ),
        "ds_min_cover": ds_min,
        "ds_negative_months": sum(1 for r in res.ds_rows if r.end < -EPS),
        "dp_added": sum(1 for b in res.dp_batches if b.status == "added"),
        "dp_cancelled": sum(1 for b in res.dp_batches if b.status == "cancelled"),
        "dp_cancelled_locked": sum(
            1
            for b in res.dp_batches
            if b.status == "cancelled"
            and b.prod_month <= data.sites[b.site_id].lock_months
        ),
        "ds_added": sum(1 for d in res.ds_batches if d.status == "added"),
        "ds_rejected": sum(1 for d in res.ds_batches if d.status == "rejected"),
    }
