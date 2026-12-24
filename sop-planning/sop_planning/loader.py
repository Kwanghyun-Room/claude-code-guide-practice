"""CSV 폴더를 읽어 PlanData를 만든다. 기본정보는 작업본(workspace)을 대신 넣을 수 있다.

현업 Excel을 CSV로 저장해 그대로 넣을 수 있도록, 값이 비어 있으면 기준정보로 채운다.
- planned_dp_batches.supply_month 비어 있음 → prod_month + Site dp_lt
- planned_dp_batches.units 비어 있음 → 제품의 dp_batch_units
- planned_dp_batches.ds_kg 비어 있음 → 제품의 ds_kg_per_dp_batch × units / dp_batch_units
- planned_ds_batches.approve_month 비어 있음 → start_month + 라인 LT
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Callable, Dict, List, Optional, TypeVar

from . import assumptions as asm
from .model import (
    Calendar,
    DPBatch,
    DPSite,
    DSBatch,
    DSLine,
    Lever,
    License,
    PlanData,
    Product,
    Scenario,
    Sku,
)

T = TypeVar("T")

FILES = {
    "products": "products.csv",
    "skus": "skus.csv",
    "dp_sites": "dp_sites.csv",
    "ds_lines": "ds_lines.csv",
    "demand": "demand.csv",
    "initial_stock": "initial_stock.csv",
    "planned_dp": "planned_dp_batches.csv",
    "planned_ds": "planned_ds_batches.csv",
    "scenarios": "scenarios.csv",
    "levers": "levers.csv",
    "site_licenses": "site_licenses.csv",
}
OPTIONAL = {"scenarios", "levers", "site_licenses"}


class InputError(ValueError):
    pass


def _file_rows(folder: Path, key: str) -> List[Dict[str, str]]:
    path = folder / FILES[key]
    if not path.exists():
        if key in OPTIONAL:
            return []
        raise InputError(f"{path.name} 파일이 없습니다 ({folder})")
    with path.open(encoding="utf-8-sig", newline="") as f:
        return [
            {k.strip(): (v or "").strip() for k, v in row.items() if k}
            for row in csv.DictReader(f)
            if any((v or "").strip() for v in row.values())
        ]


def _parse(
    rows: List[Dict[str, str]], name: str, fn: Callable[[Dict[str, str]], T]
) -> List[T]:
    out = []
    for i, row in enumerate(rows, start=2):  # 1행은 머리글
        try:
            out.append(fn(row))
        except (KeyError, ValueError) as e:
            raise InputError(f"{name} {i}행: {e!r}") from e
    return out


def _opt(row: Dict[str, str], key: str) -> Optional[str]:
    v = row.get(key, "")
    return v if v else None


MasterRows = Dict[str, List[Dict[str, str]]]


def load(folder: str | Path, master: Optional[MasterRows] = None) -> PlanData:
    """master: 기본정보 작업본 행 (workspace.rows). 주면 그 항목은 CSV 대신 이것을 쓴다."""
    folder = Path(folder)

    def _rows(folder: Path, key: str) -> List[Dict[str, str]]:  # 작업본에 있는 항목은 작업본 우선
        if master is not None and key in master:
            return master[key]
        return _file_rows(folder, key)
    demand_rows = _rows(folder, "demand")
    if not demand_rows:
        raise InputError("demand.csv에 판매계획이 없습니다")
    months = sorted({r["month"] for r in demand_rows})
    first = Calendar(months[0], 1)
    cal = Calendar(months[0], first.idx(months[-1]))

    products = {
        p.product_id: p
        for p in _parse(
            _rows(folder, "products"),
            FILES["products"],
            lambda r: Product(
                r["product_id"],
                int(r["dp_batch_units"]),
                float(r["ds_kg_per_dp_batch"]),
                float(r["ds_batch_kg"]),
                float(r["ds_ss_months"]),
                float(r["dp_ss_months"]),
            ),
        )
    }
    skus = {
        s.sku_id: s
        for s in _parse(
            _rows(folder, "skus"),
            FILES["skus"],
            lambda r: Sku(r["sku_id"], r["product_id"], r["region"], r["grade"]),
        )
    }
    sites = {
        s.site_id: s
        for s in _parse(
            _rows(folder, "dp_sites"),
            FILES["dp_sites"],
            lambda r: DPSite(
                r["site_id"],
                r["type"],
                int(r["slots"]),
                int(r["priority"]),
                int(r["dp_lt"]),
                int(r["ds_transfer_lt"]),
                int(r["lock_months"]),
            ),
        )
    }
    lines = {
        x.line_id: x
        for x in _parse(
            _rows(folder, "ds_lines"),
            FILES["ds_lines"],
            lambda r: DSLine(
                r["line_id"], int(r["slots"]), int(r["prod_lt"]), int(r["qa_lt"])
            ),
        )
    }

    demand: Dict[str, Dict[int, int]] = {}
    for i, r in enumerate(demand_rows, start=2):
        try:
            demand.setdefault(r["sku_id"], {})[cal.idx(r["month"])] = int(
                float(r["qty"])
            )
        except (KeyError, ValueError) as e:
            raise InputError(f"{FILES['demand']} {i}행: {e!r}") from e

    sku_stock: Dict[str, float] = {}
    ds_stock: Dict[str, float] = {}
    for r in _rows(folder, "initial_stock"):
        target = sku_stock if r["item_type"].upper() == "SKU" else ds_stock
        target[r["item_id"]] = float(r["qty"])

    def dp(r: Dict[str, str]) -> DPBatch:
        sku = skus[r["sku_id"]]
        site = sites[r["site_id"]]
        p = products[sku.product_id]
        prod = cal.idx(r["prod_month"])
        sup = _opt(r, "supply_month")
        units = int(float(_opt(r, "units") or p.dp_batch_units))
        kg = _opt(r, "ds_kg")
        return DPBatch(
            batch_id=r["batch_id"],
            sku_id=sku.sku_id,
            site_id=site.site_id,
            prod_month=prod,
            supply_month=cal.idx(sup) if sup else prod + site.dp_lt,
            units=units,
            ds_month=prod - site.ds_transfer_lt,
            ds_kg=float(kg)
            if kg
            else p.ds_kg_per_dp_batch * units / p.dp_batch_units,
        )

    def ds(r: Dict[str, str]) -> DSBatch:
        line = lines[r["line_id"]]
        start = cal.idx(r["start_month"])
        ap = _opt(r, "approve_month")
        p = products[r["product_id"]]
        return DSBatch(
            batch_id=r["batch_id"],
            product_id=p.product_id,
            line_id=line.line_id,
            start_month=start,
            approve_month=cal.idx(ap) if ap else start + line.lt,
            kg=float(_opt(r, "kg") or p.ds_batch_kg),
        )

    dp_batches = _parse(_rows(folder, "planned_dp"), FILES["planned_dp"], dp)
    ds_batches = _parse(_rows(folder, "planned_ds"), FILES["planned_ds"], ds)

    scenarios = {
        s.scenario_id: s
        for s in _parse(
            _rows(folder, "scenarios"),
            FILES["scenarios"],
            lambda r: Scenario(
                r["scenario_id"],
                r["name"],
                r.get("description", ""),
                r.get("ds_replan", "N").upper() in ("Y", "YES", "TRUE", "1"),
            ),
        )
    }

    def lever(r: Dict[str, str]) -> Lever:
        fm, tm, v = _opt(r, "from_month"), _opt(r, "to_month"), _opt(r, "value")
        return Lever(
            r["scenario_id"],
            r["lever_type"].upper(),
            r["target"],
            cal.idx(fm) if fm else None,
            cal.idx(tm) if tm else None,
            float(v) if v else None,
        )

    levers = _parse(_rows(folder, "levers"), FILES["levers"], lever)

    licenses = None
    if (master is not None and "site_licenses" in master) or (folder / FILES["site_licenses"]).exists():
        regions = {s.region for s in skus.values()}

        def lic(r: Dict[str, str]) -> License:
            x = License(r["site_id"], r.get("product_id") or "*", r.get("region") or "*")
            if x.site_id not in sites:
                raise ValueError(f"dp_sites.csv에 없는 site_id {x.site_id}")
            if x.product_id != "*" and x.product_id not in products:
                raise ValueError(f"products.csv에 없는 product_id {x.product_id}")
            if x.region != "*" and x.region not in regions:
                raise ValueError(f"skus.csv에 없는 region {x.region}")
            return x

        licenses = _parse(_rows(folder, "site_licenses"), FILES["site_licenses"], lic)
    try:
        assumption_list, options = asm.load(folder)
    except asm.AssumptionError as e:
        raise InputError(str(e)) from e

    return PlanData(
        cal=cal,
        products=products,
        skus=skus,
        sites=sites,
        lines=lines,
        demand=demand,
        sku_stock=sku_stock,
        ds_stock=ds_stock,
        dp_batches=dp_batches,
        ds_batches=ds_batches,
        scenarios=scenarios,
        levers=levers,
        options=options,
        assumptions=assumption_list,
        licenses=licenses,
    )
