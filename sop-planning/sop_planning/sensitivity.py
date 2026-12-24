"""가정 값을 바꾸면 결과가 얼마나 바뀌나.

옵션 가정(key가 있는 것)의 값을 바꿔 Base와 저장된 시나리오를 다시 계산하고, 지금 값과 비교한다.
현업에 무엇부터 물어볼지 정하는 근거가 된다: 영향이 큰 미확인 가정이 먼저다.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import assumptions as asm
from . import checks, engine
from .model import PlanData

EXPECTED = "expected_base.csv"
WATCH = [  # (KPI key, 이름, 표시)
    ("fill_rate", "충족률", lambda v: f"{v * 100:.1f}%"),
    ("unmet_units", "미충족", lambda v: f"{v:,.0f}"),
    ("sku_below_ss", "안전재고 미달", lambda v: f"{v:,.0f}"),
    ("dp_added", "DP 추가", lambda v: f"{v:,.0f}"),
    ("dp_cancelled", "DP 취소", lambda v: f"{v:,.0f}"),
    ("ds_added", "DS 추가", lambda v: f"{v:,.0f}"),
]
BIG_PP = 0.005  # 충족률이 0.5%p 이상 바뀌면 '큼'


def alternatives(a: asm.Assumption, opts: asm.Options) -> List[str]:
    """그 가정에 대해 현업이 고를 법한 다른 값. L2 허용 오차는 계산 결과와 무관해서 없다."""
    k = a.key
    if k == "ss_lookahead_months":
        return [str(v) for v in (1, 3, 6) if v != opts.ss_lookahead_months]
    if k == "grade_order":
        return [">".join(reversed(opts.grade_order))] if len(opts.grade_order) > 1 else []
    if k == "unmet_policy":
        return ["lost" if opts.unmet_policy == "backlog" else "backlog"]
    if k == "qa_known_months_before":
        return [str(v) for v in (0, 1, 2) if v != opts.qa_known_months_before]
    if k == "cancel_outside_lock_first":
        return ["N" if opts.cancel_outside_lock_first else "Y"]
    return []


def with_values(data: PlanData, values: Dict[str, str]) -> PlanData:
    """가정 값 몇 개를 바꾼 PlanData. 값이 잘못되면 AssumptionError(ValueError)."""
    known = {a.id: a for a in data.assumptions}
    for aid in values:
        if aid not in known:
            raise asm.AssumptionError(f"가정 {aid}가 없습니다")
        if not known[aid].key:
            raise asm.AssumptionError(f"{aid} {known[aid].name}은 기록용 가정이라 값을 바꿔도 계산이 바뀌지 않습니다")
    items = [replace(a, value=str(values[a.id]).strip()) if a.id in values else a for a in data.assumptions]
    return replace(data, assumptions=items, options=asm.build_options(items))


def run_all(data: PlanData) -> List[Tuple[str, str, engine.Result]]:
    """Base와 저장된 시나리오 전부: (id, 이름, 결과)."""
    base = engine.run_base(data)
    out = [("BASE", "Base", base)]
    for sid, sc in data.scenarios.items():
        out.append((sid, sc.name, engine.run_named(data, sid, base)))
    return out


def _l2(data: PlanData, base: engine.Result, folder: Optional[str]) -> Optional[Tuple[int, int]]:
    path = Path(folder) / EXPECTED if folder else None
    if not path or not path.exists():
        return None
    cells, diffs = checks.l2_validate(data, base, path)
    return cells, len(diffs)


def compare(
    data: PlanData,
    new: PlanData,
    folder: Optional[str] = None,
    before: Optional[List[Tuple[str, str, engine.Result]]] = None,
) -> Dict[str, object]:
    """지금 값(data)과 바꾼 값(new)으로 계산한 결과를 시나리오별로 나란히."""
    before = before or run_all(data)
    after = run_all(new)
    rows = []
    max_pp = 0.0
    for (sid, name, a), (_, _, b) in zip(before, after):
        cells = []
        for key, label, fmt in WATCH:
            va, vb = a.kpi[key], b.kpi[key]
            diff = abs(va - vb) > 1e-9
            worse = None
            if diff and key in ("fill_rate",):
                worse = vb < va
            elif diff and key in ("unmet_units", "sku_below_ss", "dp_cancelled"):
                worse = vb > va
            cells.append({"key": key, "label": label, "now": fmt(va), "new": fmt(vb), "changed": diff, "worse": worse})
            if key == "fill_rate":
                max_pp = max(max_pp, abs(va - vb))
        rows.append({"id": sid, "name": name, "cells": cells, "changed": any(c["changed"] for c in cells)})
    l2_now, l2_new = _l2(data, before[0][2], folder), _l2(new, after[0][2], folder)
    changed = any(r["changed"] for r in rows)
    notes = []
    if rows[0]["changed"]:
        notes.append("Base 결과도 바뀝니다. Base는 현업 확정 계획을 그대로 재현해야 하므로 L2 검증을 함께 보세요.")
    if data.options.unmet_policy != new.options.unmet_policy:
        notes.append("A13을 바꾸면 '미충족'의 뜻도 바뀝니다 (backlog = 기말 이월 수량, lost = 기간 손실 합계). 미충족 숫자보다 충족률로 비교하세요.")
    if l2_now and l2_new and l2_new[1] > l2_now[1]:
        notes.append(f"L2 검증 차이가 {l2_now[1]}건 → {l2_new[1]}건으로 늘어납니다. 현업 Excel과 계산 방식이 어긋난다는 뜻입니다.")
    return {
        "labels": [label for _, label, _ in WATCH],
        "rows": rows,
        "changed": changed,
        "max_pp": round(max_pp * 100, 2),
        "level": "큼" if max_pp >= BIG_PP else "있음" if changed else "없음",
        "l2": None if l2_now is None else {"cells": l2_now[0], "now": l2_now[1], "new": l2_new[1] if l2_new else None},
        "notes": notes,
    }


def summary(data: PlanData, folder: Optional[str] = None) -> Dict[str, Dict[str, object]]:
    """옵션 가정마다 다른 값을 넣어 본 결과 요약: {가정 id: {level, max_pp, text, tries}}."""
    before = run_all(data)
    out: Dict[str, Dict[str, object]] = {}
    rank = {"없음": 0, "있음": 1, "큼": 2}
    for a in data.assumptions:
        alts = alternatives(a, data.options) if a.key else []
        if not alts:
            continue
        tries = []
        for v in alts:
            res = compare(data, with_values(data, {a.id: v}), folder, before)
            tries.append({"value": v, "level": res["level"], "max_pp": res["max_pp"], "text": _headline(res)})
        top = max(tries, key=lambda t: (rank[t["level"]], t["max_pp"]))  # type: ignore[index]
        out[a.id] = {"level": top["level"], "max_pp": top["max_pp"],
                     "text": f"{top['value']}일 때 {top['text']}", "tries": tries}
    return out


def _headline(res: Dict[str, object]) -> str:
    """가장 눈에 띄는 변화 한 줄."""
    best = None
    for r in res["rows"]:  # type: ignore[union-attr]
        for c in r["cells"]:
            if not c["changed"]:
                continue
            score = 2 if c["key"] == "fill_rate" else 1
            if best is None or score > best[0]:
                best = (score, f"{r['name']} {c['label']} {c['now']} → {c['new']}")
    return best[1] if best else "결과 변화 없음"
