"""가계부 규칙 점검: 은행 자료 없이 가계부 내보내기만으로 자산 구조 규칙을 확인한다.

사용: python3 rules_check.py <가계부.xlsx> <출력.csv> [--since YYYY-MM-DD] [--today YYYY-MM-DD]

규칙은 ../assets.md의 두 표에서 읽는다.
- "가계부 자산 그룹" 표(머리행 `| 가계부 자산명 | 그룹 | 잔액 규칙 | ...`)
- "정기 납입" 표(머리행 `| 정기 납입 | 보내는 자산 | 받는 자산 | 금액 | 날짜 | 끝 |`)

점검 항목
1. 이체여야 할 지출: 저축·투자 납입, 할부 상환이 지출로 들어온 줄
2. 정기 납입 누락: --since 이후 지난달까지 매달 한 번씩 있는지(금액 칸이 `-`면 금액은 보지 않는다)
3. 잔액 규칙: 0 이상이어야 할 자산이 음수, 부채가 양수, 0이어야 할(숨긴) 자산이 0이 아님
4. 숨긴 자산에 새 거래(--since 이후)
5. 투자 계좌로 들어간 돈(--since 이후): 받는 계좌가 맞는지 사용자 확인용
"""
import csv
import os
import re
import sys
from datetime import date, datetime

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
TO_TRANSFER_SUB = {"아파트 청약", "개인연금", "자동차 구매/할부"}
TO_TRANSFER_TEXT = re.compile(r"청약|연금저축|퇴직연금|(?<![A-Za-z])(?:IRP|ISA)(?![A-Za-z])")


def md_table(header_start):
    """assets.md에서 머리행이 header_start로 시작하는 표의 데이터 행."""
    rows, on = [], False
    for line in open(os.path.join(HERE, "..", "assets.md"), encoding="utf-8"):
        s = line.strip()
        if s.startswith(header_start):
            on = True
            continue
        if on:
            if not s.startswith("|"):
                break
            cells = [c.strip().strip("`") for c in s.strip("|").split("|")]
            if set(cells[0]) <= set("-: "):
                continue
            rows.append(cells)
    return rows


def load(path):
    df = pd.read_excel(path)
    amt = "금액(원)" if "금액(원)" in df.columns else "KRW"
    df["날짜"] = pd.to_datetime(df["날짜"].astype(str).str.replace(r"\.\s*", "-", regex=True).str.strip("-"), errors="coerce") \
        if df["날짜"].dtype == object else pd.to_datetime(df["날짜"])
    df["amt"] = pd.to_numeric(df[amt], errors="coerce").fillna(0)
    df["typ"] = df["수입/지출"].fillna("").astype(str).str.replace("이체출금", "이체지출")
    for c in ("자산", "분류", "소분류", "내용"):
        df[c] = df[c].fillna("").astype(str)
    return df


def balances(df, until=None):
    d = df if until is None else df[df["날짜"] <= until]
    bal = {}
    for _, r in d.iterrows():
        v = r["amt"]
        if r["typ"] == "수입":
            bal[r["자산"]] = bal.get(r["자산"], 0) + v
        elif r["typ"] == "지출":
            bal[r["자산"]] = bal.get(r["자산"], 0) - v
        elif r["typ"].startswith("이체"):
            bal[r["자산"]] = bal.get(r["자산"], 0) - v
            bal[r["분류"]] = bal.get(r["분류"], 0) + v
    return bal


def months(start, end):
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def main(argv):
    led, out = argv[0], argv[1]
    opt = dict(zip(argv[2::2], argv[3::2]))
    today = datetime.strptime(opt.get("--today", date.today().isoformat()), "%Y-%m-%d")
    since = datetime.strptime(opt["--since"], "%Y-%m-%d") if "--since" in opt else today.replace(day=1)
    df = load(led)
    groups = {r[0]: r for r in md_table("| 가계부 자산명 | 그룹 |")}
    sched = md_table("| 정기 납입 | 보내는 자산 |")
    res = []
    fmt = lambda t: t.strftime("%Y-%m-%d %H:%M")

    # 1. 이체여야 할 지출
    e = df[(df["typ"] == "지출") & (df["날짜"] >= since)]
    bad = e[e["소분류"].isin(TO_TRANSFER_SUB) | e["내용"].str.contains(TO_TRANSFER_TEXT)]
    for _, r in bad.iterrows():
        res.append(["이체로 고치기", r["자산"], fmt(r["날짜"]), r["내용"], int(r["amt"]),
                    f"지출 → 이체({r['자산']} → 납입·상환 받는 자산). 저축·투자 납입과 할부 상환은 지출이 아니다"])

    # 2. 정기 납입 누락
    last_month_end = today.replace(day=1) - pd.Timedelta(days=1)
    for name, frm, to, amount, day, end in (s[:6] for s in sched):
        amount = None if amount in ("-", "") else int(amount.replace(",", ""))
        stop = datetime.strptime(end + "-28", "%Y-%m-%d") if re.fullmatch(r"\d{4}-\d{2}", end) else None
        hit = df[(df["typ"].str.startswith("이체")) & (df["자산"] == frm) & (df["분류"] == to)]
        if amount is not None:
            hit = hit[hit["amt"] == amount]
        for y, m in months(since, last_month_end):
            if stop and datetime(y, m, 1) > stop:
                break
            if hit[(hit["날짜"].dt.year == y) & (hit["날짜"].dt.month == m)].empty:
                res.append(["정기 납입 없음", to, f"{y}-{m:02d}", name, amount or "",
                            f"{frm} → {to} 이체({day})가 이 달에 없다. 지출로 들어갔거나 빠졌는지 확인"])

    # 3. 잔액 규칙, 4. 숨긴 자산 새 거래
    bal = balances(df)
    for asset, row in groups.items():
        rule = row[2]
        b = round(bal.get(asset, 0))
        if rule == "0 이상" and b < 0:
            res.append(["잔액 음수", asset, fmt(today), row[1], b, "기록이 빠졌거나 잘못된 자산에 적힌 줄이 있다. 실제 잔액을 확인한다"])
        if rule == "0 이하" and b > 0:
            res.append(["부채 잔액 양수", asset, fmt(today), row[1], b, "부채 자산은 남은 빚만큼 음수여야 한다. 대출·할부 총액 줄이 빠졌는지 확인"])
        if rule.startswith("0(숨김)"):
            if b != 0:
                res.append(["숨긴 자산 잔액", asset, fmt(today), row[1], b, "숨긴 자산은 0원이어야 한다"])
            new = df[((df["자산"] == asset) | (df["분류"] == asset)) & (df["날짜"] >= since)]
            for _, r in new.iterrows():
                res.append(["숨긴 자산 거래", asset, fmt(r["날짜"]), r["내용"], int(r["amt"]), "숨긴 자산에 새 거래. 자산을 잘못 고른 것인지 확인"])

    # 5. 투자 계좌 입금 확인
    inv = {a for a, r in groups.items() if r[1] == "투자"}
    t = df[df["typ"].str.startswith("이체") & df["분류"].isin(inv) & (df["날짜"] >= since)]
    known = {(s[1], s[2]) for s in sched}
    for _, r in t.iterrows():
        if (r["자산"], r["분류"]) in known:
            continue
        res.append(["투자 입금 확인", r["분류"], fmt(r["날짜"]), r["내용"], int(r["amt"]),
                    f"{r['자산']} → {r['분류']}. 일반·ISA·연금 중 받는 계좌가 맞는지 사용자에게 확인"])

    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["구분", "자산", "날짜", "내용", "금액", "권장 조치"])
        w.writerows(res)
    summary = {}
    for r in res:
        summary[r[0]] = summary.get(r[0], 0) + 1
    print("규칙 점검:", summary or "문제 없음")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    main(sys.argv[1:])
