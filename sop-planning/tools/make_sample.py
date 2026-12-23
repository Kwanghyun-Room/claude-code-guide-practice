"""가상 샘플 데이터 생성기.

현업 확정 계획이 없을 때 쓰는 연습용 Base 계획을 만든다. 실제 PoC에서는 이 파일
대신 현업이 준 planned_dp_batches.csv, planned_ds_batches.csv를 data/ 아래에 넣는다.

    python3 tools/make_sample.py data/sample
"""

from __future__ import annotations

import csv
import math
import sys
from pathlib import Path

START = (2027, 1)
H = 12

PRODUCTS = [
    # product_id, dp_batch_units, ds_kg_per_dp_batch, ds_batch_kg, ds_ss_months, dp_ss_months
    ("PA", 10000, 1.0, 12, 2, 0.5),
    ("PB", 5000, 2.0, 12, 2, 0.5),
]
SKUS = [
    # sku_id, product_id, region, grade, 월 판매계획
    ("PA-US", "PA", "US", "A", 20000),
    ("PA-EU", "PA", "EU", "A", 15000),
    ("PA-ROW", "PA", "ROW", "B", 5000),
    ("PB-US", "PB", "US", "A", 10000),
    ("PB-EU", "PB", "EU", "A", 5000),
]
SITES = [
    # site_id, type, slots, priority, dp_lt, ds_transfer_lt, lock_months
    ("CMO-A", "CMO", 4, 1, 2, 1, 3),
    ("CMO-B", "CMO", 3, 2, 2, 1, 3),
    ("INH", "INH", 3, 3, 1, 0, 1),
]
SKU_PRODUCT = {s[0]: s[1] for s in SKUS}
SKU_REGION = {s[0]: s[2] for s in SKUS}
LICENSES = [
    # site_id, product_id ('*' = 전체), region ('*' = 전체)
    ("CMO-A", "*", "US"),
    ("CMO-A", "*", "EU"),
    ("CMO-B", "*", "*"),
    ("INH", "PA", "*"),
    ("INH", "PB", "EU"),  # In-house는 PB의 US·ROW 허가 없음
]


def licensed(site_id: str, sku_id: str) -> bool:
    return any(
        s == site_id and p in ("*", SKU_PRODUCT[sku_id]) and r in ("*", SKU_REGION[sku_id])
        for s, p, r in LICENSES
    )
LINE = ("DS-L1", 1, 1, 2)  # line_id, slots, prod_lt, qa_lt
DS_INIT = {"PA": 6.0, "PB": 10.0}


def label(i: int) -> str:
    total = START[0] * 12 + START[1] - 1 + i - 1
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def write(folder: Path, name: str, header: list, rows: list) -> None:
    with (folder / name).open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


def main(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    P = {p[0]: p for p in PRODUCTS}
    demand = {s[0]: {m: s[4] for m in range(1, H + 1)} for s in SKUS}

    # ---- Base DP 계획: 안전재고(다음 달 판매계획 × dp_ss_months)를 지키도록 priority 순 배정
    stock = {s[0]: s[4] for s in SKUS}  # 기초재고 = 1개월분
    used: dict = {}
    dp_rows = []
    seq = 0
    sites = sorted(SITES, key=lambda s: s[3])
    for m in range(1, H + 1):
        for sku_id, pid, _, _, _ in sorted(SKUS, key=lambda s: (s[3], s[0])):
            units = P[pid][1]
            nxt = demand[sku_id][min(m + 1, H)]
            proj = stock[sku_id] - demand[sku_id][m]
            need = max(0, math.ceil((nxt * P[pid][5] - proj) / units))
            for _ in range(need):
                for sid, typ, slots, _, lt, _, _ in sites:
                    prod = m - lt
                    # 시작 시점에 이미 생산 중인 배치는 CMO에 있다고 가정
                    if prod < 1 and typ != "CMO":
                        continue
                    if not licensed(sid, sku_id):
                        continue
                    if used.get((sid, prod), 0) < slots:
                        used[(sid, prod)] = used.get((sid, prod), 0) + 1
                        seq += 1
                        dp_rows.append([f"DP-{seq:03d}", sku_id, sid, label(prod), label(m), units, ""])
                        proj += units
                        break
            stock[sku_id] = proj

    # ---- Base DS 계획: 승인 시점의 DS가 안전재고 아래로 내려가는 제품부터 착수
    site = {s[0]: s for s in SITES}
    cons = {p: {} for p in P}
    for r in dp_rows:
        pid = SKU_PRODUCT[r[1]]
        ds_m = int(label_to_idx(r[3])) - site[r[2]][5]
        cons[pid][ds_m] = cons[pid].get(ds_m, 0) + P[pid][2]
    lt = LINE[2] + LINE[3]
    appr = {p: {} for p in P}
    ds_rows = []
    dseq = 0

    def stock_at(pid: str, m: int) -> float:
        st = DS_INIT[pid]
        for k in range(1, m + 1):
            st += appr[pid].get(k, 0) - cons[pid].get(k, 0)
        return st

    def avg(pid: str, m: int) -> float:
        v = [cons[pid].get(k, 0) for k in range(m, min(m + 3, H + 1))]
        return sum(v) / len(v) if v else 0

    for t in range(1 - lt, H - lt + 1):  # 승인월 1부터 → 착수는 계획 시작 전부터
        a = t + lt
        worst = []
        for pid in P:
            d = min(stock_at(pid, k) - P[pid][4] * avg(pid, k) for k in range(a, min(a + 2, H) + 1))
            worst.append((d, pid))
        worst.sort()
        if worst[0][0] < 0:
            pid = worst[0][1]
            dseq += 1
            ds_rows.append([f"DS-{dseq:03d}", pid, LINE[0], label(t), label(a), P[pid][3]])
            appr[pid][a] = appr[pid].get(a, 0) + P[pid][3]

    write(folder, "products.csv",
          ["product_id", "dp_batch_units", "ds_kg_per_dp_batch", "ds_batch_kg", "ds_ss_months", "dp_ss_months"],
          [list(p) for p in PRODUCTS])
    write(folder, "skus.csv", ["sku_id", "product_id", "region", "grade"], [list(s[:4]) for s in SKUS])
    write(folder, "dp_sites.csv",
          ["site_id", "type", "slots", "priority", "dp_lt", "ds_transfer_lt", "lock_months"],
          [list(s) for s in SITES])
    write(folder, "site_licenses.csv", ["site_id", "product_id", "region"], [list(x) for x in LICENSES])
    write(folder, "ds_lines.csv", ["line_id", "slots", "prod_lt", "qa_lt"], [list(LINE)])
    write(folder, "demand.csv", ["sku_id", "month", "qty"],
          [[k, label(m), q] for k, row in demand.items() for m, q in row.items()])
    write(folder, "initial_stock.csv", ["item_type", "item_id", "qty"],
          [["SKU", s[0], s[4]] for s in SKUS] + [["DS", p, q] for p, q in DS_INIT.items()])
    write(folder, "planned_dp_batches.csv",
          ["batch_id", "sku_id", "site_id", "prod_month", "supply_month", "units", "ds_kg"], dp_rows)
    write(folder, "planned_ds_batches.csv",
          ["batch_id", "product_id", "line_id", "start_month", "approve_month", "kg"], ds_rows)
    print(f"DP {len(dp_rows)}배치, DS {len(ds_rows)}배치 → {folder}")
    for r in ds_rows:
        print("  ", *r)


def label_to_idx(s: str) -> int:
    y, m = (int(x) for x in s.split("-"))
    return (y - START[0]) * 12 + (m - START[1]) + 1


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "data/sample"))
