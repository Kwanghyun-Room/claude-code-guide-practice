"""편한가계부 내보내기와 은행 거래(normalize.py 출력)를 대조해 변경목록 CSV를 만든다.

사용: python3 reconcile.py <가계부.xlsx> <출력_변경목록.csv> <주간_01.csv> [<주간_02.csv> ...]
     잔액 연속성 검사만: python3 reconcile.py --balance <누적.csv> [...]

자산 이름 대응(은행 자산 -> 가계부 자산명)은 ../assets.md 표에서 읽는다.
"""
import csv
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
WINDOW = timedelta(days=2)
SWING_KINDS = {"SWING", "B-SWING", "AUTOSWNG", "BACKSWNG"}


def asset_table():
    """assets.md 표의 행들: [번호, 자산, 가계부 자산명, 발신자, 제목, 첨부 형식, ...]."""
    rows = []
    for line in open(os.path.join(HERE, "..", "assets.md"), encoding="utf-8"):
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 6 and re.fullmatch(r"\d{2}", cells[0]):
            rows.append(cells)
    return rows


def asset_map():
    """{자산: 가계부 자산명}."""
    return {r[1]: r[2] for r in asset_table()}


def card_assets():
    """첨부 형식에 '카드'가 들어간 자산의 가계부 자산명."""
    return {r[2] for r in asset_table() if "카드" in r[5]}


def load_bank(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            r["dt"] = datetime.strptime(r["날짜시각"], "%Y-%m-%d %H:%M:%S")
            r["출금"], r["입금"] = int(r["출금"]), int(r["입금"])
            r["잔액"] = int(r["잔액"]) if r["잔액"] not in ("", None) else None
            rows.append(r)
    return rows


def load_ledger(path):
    import openpyxl
    ws = openpyxl.load_workbook(path, data_only=True).active
    it = ws.iter_rows(values_only=True)
    head = [str(h).strip() if h else "" for h in next(it)]
    ix = {h: i for i, h in enumerate(head)}
    # 앱 내보내기는 `금액(원)`·`이체지출`, 웹 엑셀(`편한가계부 - Excel`)은 `KRW`·`이체출금`
    amt_col = "금액(원)" if "금액(원)" in ix else "KRW"
    out = []
    for n, r in enumerate(it, start=2):
        if not r or not isinstance(r[ix["날짜"]], datetime):
            continue
        out.append({
            "행": n, "dt": r[ix["날짜"]], "자산": r[ix["자산"]] or "", "분류": r[ix["분류"]] or "",
            "소분류": r[ix["소분류"]] or "", "내용": r[ix["내용"]] or "",
            "금액": float(r[ix[amt_col]] or 0), "유형": r[ix["수입/지출"]] or "",
        })
    return out


def ledger_flows(led, name, is_card=False):
    """가계부 행을 자산 name 기준 (방향, 금액) 흐름으로 바꾼다. 이체는 받는 쪽(분류=name)도 포함.
    카드는 결제대금 이체(은행 -> 카드)가 이용내역에 없으므로 뺀다(월간 명세서에서 확인)."""
    flows = []
    for r in led:
        amt = r["금액"]
        if r["자산"] == name:
            if r["유형"] == "수입":
                d = "in" if amt >= 0 else "out"
            else:  # 지출, 이체지출
                d = "out" if amt >= 0 else "in"
            flows.append((d, abs(round(amt)), r))
        elif r["유형"].startswith("이체") and r["분류"] == name and not is_card:
            flows.append(("in", abs(round(amt)), r))
    return flows


def norm_text(s):
    return re.sub(r"[\s()（）\[\]*㈜주식회사]", "", str(s))


def similar(a, b):
    a, b = norm_text(a), norm_text(b)
    if not a or not b:
        return False
    return a in b or b in a or len(set(a) & set(b)) >= max(3, min(len(a), len(b)) // 2)


def reconcile(ledger_path, out_path, bank_paths):
    amap = asset_map()
    cards = card_assets()
    led = load_ledger(ledger_path)
    led_start, led_end = min(r["dt"] for r in led), max(r["dt"] for r in led)
    result, summary = [], []
    covered = set()
    win_lo, win_hi = None, None
    for p in bank_paths:
        bank = load_bank(p)
        if not bank:
            continue
        asset = bank[0]["자산"]
        name = amap.get(asset)
        covered.add(name)
        lo = max(bank[0]["dt"].replace(hour=0, minute=0, second=0), led_start.replace(hour=0, minute=0, second=0))
        hi = min(bank[-1]["dt"].replace(hour=23, minute=59, second=59), led_end.replace(hour=23, minute=59, second=59))
        bank = [b for b in bank if lo <= b["dt"] <= hi]
        win_lo = lo if win_lo is None else min(win_lo, lo)
        win_hi = hi if win_hi is None else max(win_hi, hi)
        flows = [f for f in ledger_flows(led, name, name in cards) if lo <= f[2]["dt"] <= hi]
        used, matched = set(), 0
        miss = []
        zero = 0
        for b in bank:
            # 금액 0원 줄(0원 이자·결산 표시)은 가계부 대상이 아니다
            if not b["출금"] and not b["입금"]:
                zero += 1
                continue
            d, amt = ("out", b["출금"]) if b["출금"] else ("in", b["입금"])
            # 카드 이용내역의 부분취소는 취소일 없이 이용일에 놓인다. 가계부에는 실제 취소일에 적으므로 이용일 뒤 90일까지 찾는다
            late = timedelta(days=90) if b["구분"].startswith("부분취소") else WINDOW
            cands = [(abs((f[2]["dt"] - b["dt"]).total_seconds()), i) for i, f in enumerate(flows)
                     if i not in used and f[0] == d and f[1] == amt
                     and -WINDOW <= f[2]["dt"] - b["dt"] <= late]
            if cands:
                used.add(min(cands)[1])
                matched += 1
            else:
                miss.append((d, amt, b))
        # 은행 내부 자동이체(스윙)는 가계부 대상이 아니다
        swing = [m for m in miss if m[2]["구분"].replace(" ", "").upper() in SWING_KINDS]
        miss = [m for m in miss if m not in swing]
        # 같은 금액이 1일 안에 나갔다 들어온 쌍(가승인·취소)은 상쇄
        cancel = 0
        for m in list(miss):
            if m not in miss:
                continue
            opp = next((x for x in miss if x is not m and x[0] != m[0] and x[1] == m[1]
                        and abs(x[2]["dt"] - m[2]["dt"]) <= timedelta(days=1) and similar(x[2]["내용"], m[2]["내용"])), None)
            if opp:
                miss.remove(m)
                miss.remove(opp)
                cancel += 1
        extra = [f for i, f in enumerate(flows) if i not in used]
        # 카드 할인(명세서 결제일에 '…할인' 음수 지출로 적은 것)은 이용내역에 없다. 월간 명세서에서 확인한다
        disc = [f for f in extra if name in cards and "할인" in str(f[2]["내용"]) and f[2]["금액"] < 0]
        extra = [f for f in extra if f not in disc]
        # 금액 불일치: 남은 은행 거래와 남은 가계부 거래가 같은 방향, 1일 이내, 내용 비슷
        pairs = []
        for m in list(miss):
            for f in list(extra):
                if f[0] == m[0] and abs(f[2]["dt"] - m[2]["dt"]) <= timedelta(days=1) and similar(f[2]["내용"], m[2]["내용"]):
                    pairs.append((m, f))
                    miss.remove(m)
                    extra.remove(f)
                    break
        for d, amt, b in miss:
            result.append(["가계부 누락", asset, b["날짜시각"], b["내용"], "", ("-" if d == "out" else "+") + f"{amt:,}",
                           f"가계부 {name}에 {'지출' if d == 'out' else '수입'} {amt:,}원 추가 ({b['구분']})"])
        for m, f in pairs:
            b, r = m[2], f[2]
            result.append(["금액 불일치", asset, b["날짜시각"], b["내용"], f"{r['내용']} (가계부 {r['행']}행)",
                           f"은행 {m[1]:,} / 가계부 {f[1]:,}", f"가계부 금액을 {m[1]:,}원으로 수정"])
        for d, amt, r in extra:
            twin = [g for g in flows if g[2] is not r and g[0] == d and g[1] == amt and g[2]["내용"] == r["내용"]
                    and abs(g[2]["dt"] - r["dt"]) <= timedelta(days=1)]
            kind = "가계부 중복 의심" if twin else "가계부에만 있음"
            if twin:
                act = "중복이면 한 건 삭제"
            elif r["유형"].startswith("이체") and r["분류"] == r["자산"]:
                act = f"보내는 자산과 받는 자산이 모두 {r['자산']}인 이체: 자산 지정 오류 또는 다른 이체와 중복 의심"
            else:
                act = "은행 내역에 없음: 날짜·자산·금액 확인"
            result.append([kind, asset, r["dt"].strftime("%Y-%m-%d %H:%M:%S"), "", f"{r['내용']} (가계부 {r['행']}행, {r['유형']})",
                           ("-" if d == "out" else "+") + f"{amt:,}", act])
        summary.append(f"{asset}: 기간 {lo:%m-%d}~{hi:%m-%d}, 은행 {len(bank)}건 / 가계부 {len(flows)}건, 일치 {matched}건, "
                       f"누락 {len(miss)}, 불일치 {len(pairs)}, 가계부에만 {len(extra)}"
                       + (f", 스윙 제외 {len(swing)}" if swing else "") + (f", 0원 줄 제외 {zero}" if zero else "") + (f", 승인취소 상쇄 {cancel}쌍" if cancel else "")
                       + (f", 카드할인 {len(disc)}건 {sum(f[1] for f in disc):,}원(명세서에서 확인)" if disc else ""))
    # 대조 범위 밖 자산
    other = defaultdict(lambda: [0, 0])
    win_lo, win_hi = win_lo or led_start, win_hi or led_end
    for r in led:
        if r["자산"] not in covered and win_lo <= r["dt"] <= win_hi:
            other[r["자산"]][0] += 1
            other[r["자산"]][1] += round(r["금액"]) if r["유형"] != "수입" else 0
    registered = set(amap.values())
    for a, (n, s) in sorted(other.items()):
        if a in registered:
            result.append(["이번 주 자료 없음", a, f"{win_lo:%Y-%m-%d}~{win_hi:%Y-%m-%d}", "", f"{n}건", f"지출 합계 {s:,}",
                           "assets.md에 있는 자산인데 이번 주 은행·카드 파일이 없음: 메일·업로드 확인"])
            continue
        result.append(["대조 불가 자산", a, f"{win_lo:%Y-%m-%d}~{win_hi:%Y-%m-%d}", "", f"{n}건", f"지출 합계 {s:,}",
                       "은행 자료 없음(assets.md에 추가하면 대조 가능)"])
    order = {"가계부 누락": 0, "금액 불일치": 1, "가계부 중복 의심": 2, "가계부에만 있음": 3, "이번 주 자료 없음": 4, "대조 불가 자산": 5}
    result.sort(key=lambda x: (order[x[0]], x[1], x[2]))
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["구분", "자산", "날짜", "내용(은행)", "내용(가계부)", "금액", "권장 조치"])
        w.writerows(result)
    print("\n".join(summary))
    cnt = defaultdict(int)
    for x in result:
        cnt[x[0]] += 1
    print("항목별: " + ", ".join(f"{k} {v}" for k, v in sorted(cnt.items(), key=lambda kv: order[kv[0]])))
    print(f"-> {out_path}")


def balance_check(paths):
    """잔액 연속성: 이전 잔액 - 출금 + 입금 = 잔액. 같은 시각 거래는 잔액이 이어지도록 순서를 맞춘다."""
    for p in paths:
        rows = [r for r in load_bank(p) if r["잔액"] is not None]
        groups = defaultdict(list)
        for r in rows:
            groups[r["dt"]].append(r)
        seq, prev = [], None
        for t in sorted(groups):
            g = groups[t][:]
            while g:
                nxt = next((r for r in g if prev is None or prev - r["출금"] + r["입금"] == r["잔액"]), g[0])
                g.remove(nxt)
                seq.append((prev, nxt))
                prev = nxt["잔액"]
        breaks = [(a, r) for a, r in seq if a is not None and a - r["출금"] + r["입금"] != r["잔액"]]
        name = rows[0]["자산"] if rows else p
        print(f"{name}: {len(rows)}건 중 잔액 불연속 {len(breaks)}곳")
        for a, r in breaks[-5:]:
            print(f"   {r['날짜시각']} 직전잔액 {a:,} → 기대 {a - r['출금'] + r['입금']:,}, 실제 {r['잔액']:,} (차이 {r['잔액'] - (a - r['출금'] + r['입금']):,})")


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--balance":
        balance_check(sys.argv[2:])
    elif len(sys.argv) >= 4:
        reconcile(sys.argv[1], sys.argv[2], sys.argv[3:])
    else:
        print(__doc__)
        sys.exit(2)
