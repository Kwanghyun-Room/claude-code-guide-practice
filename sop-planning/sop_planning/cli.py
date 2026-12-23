"""명령줄 실행.

    python3 -m sop_planning check    --data data/sample
    python3 -m sop_planning run      --data data/sample --scenario S2 --out out/S2
    python3 -m sop_planning report   --data data/sample --out out/report.html
    python3 -m sop_planning validate --data data/sample --expected data/sample/expected_base.csv
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from . import checks, engine, loader, report


def _load(path: str):  # type: ignore[no-untyped-def]
    try:
        return loader.load(path)
    except loader.InputError as e:
        sys.exit(f"입력 오류: {e}")


def cmd_check(a: argparse.Namespace) -> int:
    data = _load(a.data)
    base = engine.run_base(data)
    found = checks.l1_check(data, base)
    print(f"기간 {data.cal.label(1)} ~ {data.cal.label(data.cal.months)}, SKU {len(data.skus)}, "
          f"DP 계획 {len(data.dp_batches)}배치, DS 계획 {len(data.ds_batches)}배치")
    for f in found:
        print(f"[{f.level}] {f.message}")
    errs = sum(1 for f in found if f.level == "error")
    print(f"L1 검증: 오류 {errs}, 경고 {len(found) - errs}" + (" — 통과" if not errs else ""))
    return 1 if errs else 0


def _scenario_ids(data, wanted: Optional[List[str]]) -> List[str]:  # type: ignore[no-untyped-def]
    ids = wanted or list(data.scenarios) or sorted({lv.scenario_id for lv in data.levers})
    return [i for i in ids if i.upper() not in ("BASE", "S0")]


def cmd_run(a: argparse.Namespace) -> int:
    data = _load(a.data)
    base = engine.run_base(data)
    results = []
    for sid in _scenario_ids(data, a.scenario):
        try:
            results.append(engine.run_named(data, sid, base))
        except ValueError as e:
            sys.exit(f"시나리오 오류: {e}")
    print(report.kpi_table(base, results, data.cal.label))
    for r in results:
        print(f"\n[{r.scenario_id} {r.name}]")
        for e in r.events:
            if e.kind != "no_capacity" or a.verbose:
                print("  " + e.message)
    if a.out:
        out = Path(a.out)
        report.write_csv(data, base, out / "BASE")
        for r in results:
            report.write_csv(data, r, out / r.scenario_id)
        print(f"\n결과 CSV → {out}/<시나리오>/")
    return 0


def cmd_report(a: argparse.Namespace) -> int:
    data = _load(a.data)
    base = engine.run_base(data)
    results = [engine.run_named(data, sid, base) for sid in _scenario_ids(data, a.scenario)]
    found = checks.l1_check(data, base)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report.build_html(data, base, results, found, a.data), encoding="utf-8")
    print(f"보고서 → {out}")
    return 0


def cmd_validate(a: argparse.Namespace) -> int:
    data = _load(a.data)
    base = engine.run_base(data)
    cells, diffs = checks.l2_validate(data, base, a.expected, a.tol)
    for d in diffs:
        act = "없음" if d.actual is None else f"{d.actual:,.2f}"
        print(f"{d.item_type} {d.item_id} {d.month} {d.field}: 현업 {d.expected:,.2f} / 엔진 {act}")
    print(f"L2 검증: {cells}셀 비교, 차이 {len(diffs)}건" + (" — 통과" if not diffs else ""))
    return 1 if diffs else 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="sop_planning", description="S&OP What-if Planner (계획 입력형)")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="L1 입력·수불 검증")
    c.add_argument("--data", required=True, help="입력 CSV 폴더")
    c.set_defaults(fn=cmd_check)

    r = sub.add_parser("run", help="시나리오 계산 (KPI 비교표, 이벤트, 결과 CSV)")
    r.add_argument("--data", required=True)
    r.add_argument("--scenario", nargs="*", help="시나리오 ID (생략하면 전부)")
    r.add_argument("--out", help="결과 CSV를 쓸 폴더")
    r.add_argument("-v", "--verbose", action="store_true", help="슬롯 부족 이벤트까지 출력")
    r.set_defaults(fn=cmd_run)

    h = sub.add_parser("report", help="시나리오 비교 HTML 보고서")
    h.add_argument("--data", required=True)
    h.add_argument("--scenario", nargs="*")
    h.add_argument("--out", default="out/report.html")
    h.set_defaults(fn=cmd_report)

    v = sub.add_parser("validate", help="L2 현업 계획 재현 검증")
    v.add_argument("--data", required=True)
    v.add_argument("--expected", required=True, help="현업 Excel 월말 재고 CSV")
    v.add_argument("--tol", type=float, default=0.5, help="기말 재고 허용 오차 (기본 0.5)")
    v.set_defaults(fn=cmd_validate)

    a = p.parse_args(argv)
    return int(a.fn(a))
