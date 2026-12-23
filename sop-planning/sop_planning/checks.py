"""Base 검증.

L1 입력·수불 무결성: 입력끼리 맞는지, 수불 공식이 맞는지, Base DS가 음수가 아닌지.
L2 현업 계획 재현: 현업 Excel의 월말 재고와 엔진 Base 결과를 셀 단위로 대조.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .engine import EPS, Result
from .model import PlanData


@dataclass
class Finding:
    level: str  # error / warn
    code: str
    message: str


def l1_check(data: PlanData, base: Result) -> List[Finding]:
    out: List[Finding] = []
    cal = data.cal

    for s in data.skus.values():
        if s.product_id not in data.products:
            out.append(Finding("error", "sku_product", f"SKU {s.sku_id}의 제품 {s.product_id}가 없습니다"))
        missing = [cal.label(m) for m in cal.range if m not in data.demand.get(s.sku_id, {})]
        if missing:
            out.append(Finding("warn", "demand_gap", f"{s.sku_id} 판매계획 없는 달: {', '.join(missing)} (0으로 계산)"))
        if s.sku_id not in data.sku_stock:
            out.append(Finding("warn", "init_stock", f"{s.sku_id} 기초재고 없음 (0으로 계산)"))
    for pid in data.products:
        if pid not in data.ds_stock:
            out.append(Finding("warn", "init_stock", f"DS {pid} 기초재고 없음 (0으로 계산)"))

    ids = [b.batch_id for b in data.dp_batches] + [d.batch_id for d in data.ds_batches]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        out.append(Finding("error", "dup_batch", f"배치 ID 중복: {', '.join(dup)}"))

    for b in data.dp_batches:
        site = data.sites[b.site_id]
        if b.supply_month - b.prod_month != site.dp_lt:
            out.append(Finding("warn", "dp_lt", f"{b.batch_id}: 생산 {cal.label(b.prod_month)} → 공급 {cal.label(b.supply_month)}, {site.site_id} LT {site.dp_lt}개월과 다름"))
    unlicensed: Dict[Tuple[str, str], List[str]] = {}
    for b in data.dp_batches:
        if not data.licensed(b.site_id, b.sku_id):
            unlicensed.setdefault((b.site_id, b.sku_id), []).append(b.batch_id)
    for (sid, sku_id), ids in sorted(unlicensed.items()):
        out.append(Finding("warn", "license", f"{sid}에 {sku_id} 허가가 없는데 Base 계획에 {len(ids)}배치 있음 ({', '.join(ids[:3])}{' …' if len(ids) > 3 else ''}). site_licenses.csv 확인"))
    for sku_id in data.skus:
        if not any(data.licensed(sid, sku_id) for sid in data.sites):
            out.append(Finding("warn", "license_none", f"{sku_id}를 생산할 허가 Site가 없음 → 판매계획이 늘어도 추가 배정 불가"))
    used: Dict[Tuple[str, int], int] = {}
    for b in data.dp_batches:
        used[(b.site_id, b.prod_month)] = used.get((b.site_id, b.prod_month), 0) + 1
    for (sid, m), n in sorted(used.items()):
        if m >= 1 and n > data.sites[sid].slots:
            out.append(Finding("warn", "dp_slots", f"{sid} {cal.label(m)} 생산 {n}배치 > 슬롯 {data.sites[sid].slots}"))
    ds_used: Dict[Tuple[str, int], int] = {}
    for d in data.ds_batches:
        ds_used[(d.line_id, d.start_month)] = ds_used.get((d.line_id, d.start_month), 0) + 1
    for (lid, m), n in sorted(ds_used.items()):
        if m >= 1 and n > data.lines[lid].slots:
            out.append(Finding("warn", "ds_slots", f"{lid} {cal.label(m)} 착수 {n}배치 > 슬롯 {data.lines[lid].slots}"))

    bad = [r for r in base.sku_rows if abs(r.begin + r.receipt - r.rtf - r.end) > 1e-6 or r.end < -EPS]
    bad_ds = [r for r in base.ds_rows if abs(r.begin + r.approved - r.consumed - r.end) > 1e-6]
    if bad or bad_ds:
        out.append(Finding("error", "ledger", f"수불 공식 불일치 {len(bad) + len(bad_ds)}건"))
    for r in base.ds_rows:
        if r.end < -EPS:
            out.append(Finding("error", "ds_negative", f"Base DS {r.product_id} {cal.label(r.month)} 기말 {r.end:.2f}kg (음수). 현업 계획 또는 기초재고 확인 필요"))
    unmet = [r for r in base.sku_rows if r.unmet > EPS]
    if unmet:
        first = min(unmet, key=lambda r: r.month)
        out.append(Finding("warn", "base_unmet", f"Base에서 판매계획 미충족 {len(unmet)}건 (최초 {first.sku_id} {cal.label(first.month)})"))
    return out


@dataclass
class Diff:
    item_type: str
    item_id: str
    month: str
    field: str
    expected: float
    actual: Optional[float]

    @property
    def gap(self) -> Optional[float]:
        return None if self.actual is None else self.actual - self.expected


def l2_validate(
    data: PlanData, base: Result, expected_csv: str | Path, tol: Optional[float] = None
) -> Tuple[int, List[Diff]]:
    """expected_csv 열: item_type(SKU|DS), item_id, month(YYYY-MM), end[, cover_months]

    반환: (비교한 셀 수, 허용오차를 넘은 차이 목록)
    """
    tol_end = data.options.l2_tol_end if tol is None else tol
    cells = 0
    diffs: List[Diff] = []
    with Path(expected_csv).open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            t = row["item_type"].strip().upper()
            iid = row["item_id"].strip()
            mlab = row["month"].strip()
            m = data.cal.idx(mlab)
            if t == "SKU":
                hit = next((r for r in base.sku_rows if r.sku_id == iid and r.month == m), None)
            else:
                hit = next((r for r in base.ds_rows if r.product_id == iid and r.month == m), None)
            for fld in ("end", "cover_months"):
                raw = (row.get(fld) or "").strip()
                if not raw:
                    continue
                cells += 1
                exp = float(raw)
                act = None if hit is None else float(getattr(hit, fld))
                limit = tol_end if fld == "end" else data.options.l2_tol_cover
                if act is None or abs(act - exp) > limit:
                    diffs.append(Diff(t, iid, mlab, fld, exp, act))
    return cells, diffs
