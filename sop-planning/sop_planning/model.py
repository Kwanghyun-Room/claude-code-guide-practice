"""입력 테이블 정의.

월은 CSV에서 'YYYY-MM' 문자열로 받고, 엔진 안에서는 계획 시작월을 1로 하는 정수
인덱스로 다룬다. 계획 시작 전에 착수한 배치(진행 중인 배치)는 0 이하가 된다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .assumptions import Assumption, Options


class Calendar:
    """'YYYY-MM' ↔ 정수 인덱스 변환. start 월이 1."""

    def __init__(self, start: str, months: int) -> None:
        y, m = (int(x) for x in start.split("-"))
        self.start_y, self.start_m = y, m
        self.months = months

    def idx(self, label: str) -> int:
        y, m = (int(x) for x in label.strip().split("-"))
        if not 1 <= m <= 12:
            raise ValueError(f"없는 월입니다: {label}")
        return (y - self.start_y) * 12 + (m - self.start_m) + 1

    def label(self, i: int) -> str:
        total = self.start_y * 12 + (self.start_m - 1) + (i - 1)
        return f"{total // 12:04d}-{total % 12 + 1:02d}"

    @property
    def range(self) -> range:
        return range(1, self.months + 1)


@dataclass(frozen=True)
class Product:
    product_id: str
    dp_batch_units: int  # DP 1배치 생산량 (unit)
    ds_kg_per_dp_batch: float  # DP 1배치에 들어가는 DS (kg)
    ds_batch_kg: float  # DS 1배치 생산량 (kg)
    ds_ss_months: float  # DS 안전재고 (개월)
    dp_ss_months: float  # UDP SKU 안전재고 (개월)


@dataclass(frozen=True)
class Sku:
    sku_id: str
    product_id: str
    region: str
    grade: str  # A가 B보다 우선


@dataclass(frozen=True)
class DPSite:
    site_id: str
    type: str  # CMO / INH
    slots: int  # 월 생산 가능 배치 수
    priority: int  # 추가 배정 순서 (작을수록 먼저)
    dp_lt: int  # 생산월 → 공급월
    ds_transfer_lt: int  # DS 투입월 = 생산월 − 이 값
    lock_months: int  # 계획 시작부터 이 개월 수만큼은 바꿀 수 없음


@dataclass(frozen=True)
class DSLine:
    line_id: str
    slots: int  # 월 착수 가능 배치 수
    prod_lt: int
    qa_lt: int

    @property
    def lt(self) -> int:
        return self.prod_lt + self.qa_lt


@dataclass(frozen=True)
class License:
    """이 Site가 이 제품을 이 권역용으로 생산할 수 있다. '*' = 전체."""

    site_id: str
    product_id: str
    region: str


@dataclass
class DPBatch:
    batch_id: str
    sku_id: str
    site_id: str
    prod_month: int
    supply_month: int
    units: int
    ds_month: int
    ds_kg: float
    status: str = "planned"  # planned / added / cancelled
    note: str = ""


@dataclass
class DSBatch:
    batch_id: str
    product_id: str
    line_id: str
    start_month: int
    approve_month: int
    kg: float
    status: str = "planned"  # planned / added / rejected


@dataclass(frozen=True)
class Lever:
    scenario_id: str
    lever_type: str  # DEMAND / DS_REJECT
    target: str
    from_month: Optional[int] = None
    to_month: Optional[int] = None
    value: Optional[float] = None


@dataclass(frozen=True)
class Scenario:
    scenario_id: str
    name: str
    description: str
    ds_replan: bool  # DS 부족 시 DS 추가 착수를 시도할지


@dataclass
class PlanData:
    """한 번의 계산에 필요한 모든 입력."""

    cal: Calendar
    products: Dict[str, Product]
    skus: Dict[str, Sku]
    sites: Dict[str, DPSite]
    lines: Dict[str, DSLine]
    demand: Dict[str, Dict[int, int]]  # sku_id → month → qty
    sku_stock: Dict[str, float]
    ds_stock: Dict[str, float]
    dp_batches: List[DPBatch]
    ds_batches: List[DSBatch]
    scenarios: Dict[str, Scenario] = field(default_factory=dict)
    levers: List[Lever] = field(default_factory=list)
    options: Options = field(default_factory=Options)
    assumptions: List[Assumption] = field(default_factory=list)
    licenses: Optional[List[License]] = None  # None = site_licenses.csv 없음 → 모두 허가

    def demand_at(self, sku_id: str, m: int) -> int:
        return self.demand.get(sku_id, {}).get(m, 0)

    def licensed(self, site_id: str, sku_id: str) -> bool:
        if self.licenses is None:
            return True
        s = self.skus[sku_id]
        return any(
            x.site_id == site_id
            and x.product_id in ("*", s.product_id)
            and x.region in ("*", s.region)
            for x in self.licenses
        )
