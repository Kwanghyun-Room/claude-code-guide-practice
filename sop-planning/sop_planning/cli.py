"""명령줄 실행.

    python3 -m sop_planning check    --data data/sample
    python3 -m sop_planning run      --data data/sample --scenario S2 --out out/S2
    python3 -m sop_planning report   --data data/sample --out out/report.html
    python3 -m sop_planning validate --data data/sample --expected data/sample/expected_base.csv
    python3 -m sop_planning assumptions --data data/sample [--init]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from . import assumptions as asm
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
    _print_unconfirmed(data)
    for r in results:
        print(f"\n[{r.scenario_id} {r.name}]")
        for e in r.events:
            print("  " + e.message)
    if a.out:
        out = Path(a.out)
        report.write_csv(data, base, out / "BASE")
        for r in results:
            report.write_csv(data, r, out / r.scenario_id)
        print(f"\n결과 CSV → {out}/<시나리오>/")
    return 0


def _print_unconfirmed(data) -> None:  # type: ignore[no-untyped-def]
    unc = asm.unconfirmed(data.assumptions)
    if unc:
        print(f"\n※ 현업 미확인 가정 {len(unc)}건: {', '.join(x.id for x in unc)} "
              "(내용은 assumptions 명령, 값은 assumptions.csv)")


def cmd_assumptions(a: argparse.Namespace) -> int:
    folder = Path(a.data)
    path = folder / "assumptions.csv"
    if a.init:
        if path.exists():
            sys.exit(f"{path}가 이미 있습니다. 덮어쓰지 않습니다.")
        asm.write_defaults(path)
        print(f"기본 가정 {len(asm.DEFAULTS)}개 → {path}")
        return 0
    data = _load(a.data)
    src = "assumptions.csv" if path.exists() else "내부 기본값 (assumptions.csv 없음)"
    print(f"가정 {len(data.assumptions)}개 · 출처 {src}")
    for x in data.assumptions:
        mark = "  " if x.confirmed else "! "
        opt = " [옵션]" if x.key else ""
        print(f"{mark}{x.id} [{x.status}] {x.name}{opt}: {x.value}")
    n = len(asm.unconfirmed(data.assumptions))
    print(f"현업 미확인 {n}건 (! 표시)")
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


def cmd_serve(a: argparse.Namespace) -> int:
    from . import web

    try:
        server, _ = web.make_server(a.data, a.port)
    except loader.InputError as e:
        sys.exit(f"입력 오류: {e}")
    except OSError as e:
        sys.exit(f"포트 {a.port}를 열 수 없습니다 ({e}). --port로 다른 번호를 주세요.")
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"웹 화면 → {url}  (이 PC에서만 열림, 끄려면 Ctrl+C)")
    if not a.no_browser:
        import webbrowser

        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n종료")
    finally:
        server.server_close()
    return 0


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
    r.set_defaults(fn=cmd_run)

    h = sub.add_parser("report", help="시나리오 비교 HTML 보고서")
    h.add_argument("--data", required=True)
    h.add_argument("--scenario", nargs="*")
    h.add_argument("--out", default="out/report.html")
    h.set_defaults(fn=cmd_report)

    s = sub.add_parser("assumptions", help="가정 목록과 현업 확인 상태 (--init: 기본 assumptions.csv 만들기)")
    s.add_argument("--data", required=True)
    s.add_argument("--init", action="store_true", help="입력 폴더에 기본 assumptions.csv를 만든다")
    s.set_defaults(fn=cmd_assumptions)

    v = sub.add_parser("validate", help="L2 현업 계획 재현 검증")
    v.add_argument("--data", required=True)
    v.add_argument("--expected", required=True, help="현업 Excel 월말 재고 CSV")
    v.add_argument("--tol", type=float, help="기말 재고 허용 오차 (생략하면 assumptions.csv의 A14)")
    v.set_defaults(fn=cmd_validate)

    w = sub.add_parser("serve", help="로컬 웹 화면 (기준정보·제약)")
    w.add_argument("--data", required=True)
    w.add_argument("--port", type=int, default=8765)
    w.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않는다")
    w.set_defaults(fn=cmd_serve)

    a = p.parse_args(argv)
    return int(a.fn(a))
