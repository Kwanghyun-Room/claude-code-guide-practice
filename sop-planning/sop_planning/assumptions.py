"""가정 목록과 계산 옵션.

PoC팀이 기본값을 정해 계산하고, 현업 확인 상태를 함께 관리한다.
- `key`가 있는 가정은 엔진 옵션이다. assumptions.csv의 value를 바꾸면 계산이 바뀐다.
- `key`가 없는 가정은 입력 데이터(products.csv 등)에서 오거나 모델 구조라서 기록만 한다.
- status가 '확정'이 아닌 가정은 보고서에 "현업 미확인"으로 표시한다.

assumptions.csv가 없으면 DEFAULTS를 쓰고, 상태는 모두 '제안'이다.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

STATUSES = ("제안", "현업 확인", "확정")
CONFIRMED = "확정"
APPLIES = ("ALL", "DEMAND", "DS_REJECT", "L2")


@dataclass(frozen=True)
class Options:
    ss_lookahead_months: int = 3  # 안전재고 = 다음 N개월 평균 × 안전재고 개월
    grade_order: Tuple[str, ...] = ("A", "B")  # 앞일수록 끝까지 지킴
    unmet_policy: str = "backlog"  # backlog: 다음 달 이월 / lost: 그 달 판매 손실
    qa_known_months_before: int = 0  # QA 미승인을 승인 예정월보다 몇 개월 먼저 아는가
    cancel_outside_lock_first: bool = True  # DP 취소 시 Lock 밖 배치부터
    l2_tol_end: float = 0.5
    l2_tol_cover: float = 0.05

    def grade_rank(self, grade: str) -> int:
        """작을수록 우선. 목록에 없는 등급은 가장 뒤."""
        return self.grade_order.index(grade) if grade in self.grade_order else len(self.grade_order)


@dataclass(frozen=True)
class Assumption:
    id: str
    name: str
    value: str
    status: str = "제안"
    key: str = ""
    applies: str = "ALL"
    note: str = ""

    @property
    def confirmed(self) -> bool:
        return self.status == CONFIRMED


# key → (Options 필드, 문자열 → 값)
_PARSERS: Dict[str, Callable[[str], object]] = {
    "ss_lookahead_months": lambda v: _pos_int(v),
    "grade_order": lambda v: tuple(x.strip() for x in v.replace(">", ",").split(",") if x.strip()),
    "unmet_policy": lambda v: _choice(v, ("backlog", "lost")),
    "qa_known_months_before": lambda v: _nonneg_int(v),
    "cancel_outside_lock_first": lambda v: _bool(v),
    "l2_tol_end": lambda v: _nonneg_float(v),
    "l2_tol_cover": lambda v: _nonneg_float(v),
}


def _pos_int(v: str) -> int:
    n = int(v)
    if n < 1:
        raise ValueError("1 이상이어야 합니다")
    return n


def _nonneg_int(v: str) -> int:
    n = int(v)
    if n < 0:
        raise ValueError("0 이상이어야 합니다")
    return n


def _nonneg_float(v: str) -> float:
    x = float(v)
    if x < 0:
        raise ValueError("0 이상이어야 합니다")
    return x


def _choice(v: str, allowed: Tuple[str, ...]) -> str:
    v = v.strip().lower()
    if v not in allowed:
        raise ValueError(f"{'/'.join(allowed)} 중 하나여야 합니다")
    return v


def _bool(v: str) -> bool:
    t = v.strip().upper()
    if t in ("Y", "YES", "TRUE", "1"):
        return True
    if t in ("N", "NO", "FALSE", "0"):
        return False
    raise ValueError("Y 또는 N이어야 합니다")


DEFAULTS: List[Assumption] = [
    Assumption("A01", "계산 단위", "월", note="월 안의 투입 순서로 생기는 부족은 못 잡음"),
    Assumption("A02", "계획 기간", "demand.csv의 첫 달~마지막 달", note="입력 데이터에서 읽음"),
    Assumption("A03", "SKU 단위", "제품 × 허가 권역 (UDP SKU)"),
    Assumption("A04", "DP 리드타임", "dp_sites.csv dp_lt (계획 파일의 생산월→공급월 우선)", note="입력 데이터에서 읽음"),
    Assumption("A05", "DS 투입 시점", "dp_sites.csv ds_transfer_lt", note="입력 데이터에서 읽음"),
    Assumption("A06", "DS 착수→승인", "ds_lines.csv prod_lt + qa_lt (DS 계획의 승인월 우선)", applies="DS_REJECT", note="입력 데이터에서 읽음"),
    Assumption("A07", "안전재고 계산 기간", "3", key="ss_lookahead_months", note="안전재고 개월 수는 products.csv"),
    Assumption("A08", "Lock 구간", "dp_sites.csv lock_months, Binding 구분 없음", applies="DEMAND", note="입력 데이터에서 읽음"),
    Assumption("A09", "부족 시 지키는 등급 순서", "A>B", key="grade_order", note="뒤 등급부터 줄임"),
    Assumption("A10", "QA 미승인을 미리 아는 개월 수", "0", key="qa_known_months_before", applies="DS_REJECT", note="0 = 승인 예정월에 앎"),
    Assumption("A11", "DS 회복 착수", "라인 빈 슬롯에만, 다른 제품 일정은 밀지 않음", applies="DS_REJECT"),
    Assumption("A12", "허가", "site_licenses.csv (없으면 모든 Site가 모든 권역 허가)", applies="DEMAND"),
    Assumption("A13", "못 맞춘 판매계획", "backlog", key="unmet_policy", note="backlog = 다음 달 이월, lost = 판매 손실"),
    Assumption("A14", "L2 기말 재고 허용 오차", "0.5", key="l2_tol_end", applies="L2"),
    Assumption("A15", "L2 재고 개월 허용 오차", "0.05", key="l2_tol_cover", applies="L2"),
    Assumption("A16", "DP 취소 시 Lock 밖부터", "Y", key="cancel_outside_lock_first", note="N이면 Lock 여부와 관계없이 등급·시점 순"),
]

FIELDS = ["id", "name", "value", "status", "key", "applies", "note"]


class AssumptionError(ValueError):
    pass


def build_options(items: List[Assumption]) -> Options:
    opts = Options()
    for a in items:
        if not a.key:
            continue
        if a.key not in _PARSERS:
            raise AssumptionError(f"{a.id}: 알 수 없는 key '{a.key}' (가능: {', '.join(_PARSERS)})")
        try:
            opts = replace(opts, **{a.key: _PARSERS[a.key](a.value)})
        except ValueError as e:
            raise AssumptionError(f"{a.id} {a.name}: 값 '{a.value}' — {e}") from e
    return opts


def load(folder: Path) -> Tuple[List[Assumption], Options]:
    """assumptions.csv를 읽는다. 없으면 DEFAULTS. 파일에 없는 기본 가정은 '제안'으로 채운다."""
    path = folder / "assumptions.csv"
    if not path.exists():
        return list(DEFAULTS), build_options(DEFAULTS)
    items: List[Assumption] = []
    with path.open(encoding="utf-8-sig", newline="") as f:
        for i, row in enumerate(csv.DictReader(f), start=2):
            row = {k.strip(): (v or "").strip() for k, v in row.items() if k}
            if not any(row.values()):
                continue
            status = row.get("status") or "제안"
            if status not in STATUSES:
                raise AssumptionError(f"assumptions.csv {i}행: status '{status}'는 {'/'.join(STATUSES)} 중 하나여야 합니다")
            applies = (row.get("applies") or "ALL").upper()
            if applies not in APPLIES:
                raise AssumptionError(f"assumptions.csv {i}행: applies '{applies}'는 {'/'.join(APPLIES)} 중 하나여야 합니다")
            try:
                items.append(Assumption(row["id"], row["name"], row.get("value", ""), status, row.get("key", ""), applies, row.get("note", "")))
            except KeyError as e:
                raise AssumptionError(f"assumptions.csv {i}행: {e!r} 열이 없습니다") from e
    seen = {a.id for a in items}
    items += [a for a in DEFAULTS if a.id not in seen]
    return items, build_options(items)


def write_defaults(path: Path) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(FIELDS)
        for a in DEFAULTS:
            w.writerow([a.id, a.name, a.value, a.status, a.key, a.applies, a.note])


def unconfirmed(items: List[Assumption], lever_types: Optional[set] = None) -> List[Assumption]:
    """확정되지 않은 가정. lever_types를 주면 그 시나리오에 걸리는 것만 (ALL 포함, L2 제외)."""
    return [
        a
        for a in items
        if not a.confirmed and (lever_types is None or a.applies == "ALL" or a.applies in lever_types)
    ]

