"""기본정보 작업본 (SQLite) — 역할별로 고치고, 모든 변경을 기록한다.

- 확정본: 입력 폴더의 CSV (현업 확정 기준정보). L2 검증과 CLI는 이것을 쓴다
- 작업본: 입력 폴더의 sop.db. 첫 변경 때 CSV에서 가져와 만든다. 그 전에는 작업본 = 확정본
- 항목(열)마다 주인 역할이 있다. 주인이 아니면 바꿀 수 없다 (예: 제품의 DP 배치 크기는 DP 담당)
- 저장 전에 check(rows)로 엔진을 돌려 보고, 새 오류가 생기면 저장하지 않는다
- 모든 변경은 change_log에 남는다 (누가·언제·무엇을·왜)
- S&OP 합의가 끝나면 공급기획이 작업본을 확정본(CSV)에 반영한다
"""

from __future__ import annotations

import csv
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .loader import FILES

DB = "sop.db"
ROLES = {"SUPPLY": "공급기획", "DP": "DP 담당", "DS": "DS 담당"}
ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,30}")
REASON_MAX = 200


class WorkspaceError(ValueError):
    pass


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    kind: str = "text"  # id / int / float / choice / ref / text
    owner: str = ""  # 이 열을 바꿀 수 있는 역할 (키 열은 비움)
    unit: str = ""
    min: Optional[float] = None
    above: bool = False  # True면 min 초과, False면 min 이상
    choices: Tuple[str, ...] = ()
    ref: str = ""  # kind=ref: 참조하는 엔티티
    wildcard: bool = False  # '*' (전체) 허용
    help: str = ""


@dataclass(frozen=True)
class Entity:
    name: str
    label: str
    owner: str  # 행 추가·삭제를 할 수 있는 역할
    key: Tuple[str, ...]
    fields: Tuple[Field, ...]
    help: str = ""

    @property
    def columns(self) -> List[str]:
        return [f.name for f in self.fields]

    def field(self, name: str) -> Field:
        return next(f for f in self.fields if f.name == name)

    def key_of(self, row: Dict[str, str]) -> str:
        return "|".join(row.get(k, "") for k in self.key)


ENTITIES: Dict[str, Entity] = {
    e.name: e
    for e in [
        Entity("products", "제품", "SUPPLY", ("product_id",), (
            Field("product_id", "제품", "id"),
            Field("dp_batch_units", "DP 배치 크기", "int", "DP", "unit", 1),
            Field("ds_kg_per_dp_batch", "DP 1배치당 DS 투입", "float", "DP", "kg", 0, True),
            Field("ds_batch_kg", "DS 배치 크기", "float", "DS", "kg", 0, True),
            Field("ds_ss_months", "DS 안전재고", "float", "DS", "개월", 0),
            Field("dp_ss_months", "SKU 안전재고", "float", "SUPPLY", "개월", 0),
        ), "제품 추가·삭제는 공급기획, 각 열은 주인 역할이 관리"),
        Entity("skus", "UDP SKU", "SUPPLY", ("sku_id",), (
            Field("sku_id", "SKU", "id"),
            Field("product_id", "제품", "ref", "SUPPLY", ref="products"),
            Field("region", "권역", "id", "SUPPLY"),
            Field("grade", "등급", "id", "SUPPLY", help="부족할 때 지키는 순서는 가정 A09"),
        )),
        Entity("site_licenses", "Site별 허가", "SUPPLY", ("site_id", "product_id", "region"), (
            Field("site_id", "Site", "ref", ref="dp_sites"),
            Field("product_id", "제품", "ref", ref="products", wildcard=True),
            Field("region", "권역", "id", wildcard=True),
        ), "Site가 생산 허가를 가진 제품 × 권역. '*'는 전체"),
        Entity("dp_sites", "DP Site", "DP", ("site_id",), (
            Field("site_id", "Site", "id"),
            Field("type", "구분", "choice", "DP", choices=("CMO", "INH")),
            Field("slots", "월 슬롯", "int", "DP", "배치", 0),
            Field("priority", "추가 배정 순서", "int", "DP", "", 1, help="작을수록 먼저"),
            Field("dp_lt", "DP 리드타임", "int", "DP", "개월", 0, help="생산월 → 공급월"),
            Field("ds_transfer_lt", "DS 이송 리드타임", "int", "DP", "개월", 0, help="DS 투입월 = 생산월 − 이 값"),
            Field("lock_months", "Lock", "int", "DP", "개월", 0, help="계획 시작부터 바꿀 수 없는 개월 수"),
        )),
        Entity("ds_lines", "DS 라인", "DS", ("line_id",), (
            Field("line_id", "라인", "id"),
            Field("slots", "월 착수 슬롯", "int", "DS", "배치", 0),
            Field("prod_lt", "생산 리드타임", "int", "DS", "개월", 0),
            Field("qa_lt", "QA 리드타임", "int", "DS", "개월", 0),
        )),
    ]
}
ORDER = ["products", "skus", "site_licenses", "dp_sites", "ds_lines"]


# ---------------------------------------------------------------- 값 다루기

def _canon(f: Field, raw: object) -> str:
    """입력값을 검사하고 저장할 문자열로 바꾼다."""
    v = str(raw if raw is not None else "").strip()
    if f.wildcard and v == "*":
        return v
    if f.kind in ("id", "ref"):
        if not ID_RE.fullmatch(v):
            raise WorkspaceError(f"{f.label}: 영문·숫자·_·-·. 1~30자로 쓰세요")
        return v
    if f.kind == "choice":
        if v not in f.choices:
            raise WorkspaceError(f"{f.label}: {'/'.join(f.choices)} 중 하나여야 합니다")
        return v
    if f.kind in ("int", "float"):
        try:
            x = float(v)
        except ValueError:
            raise WorkspaceError(f"{f.label}: 숫자를 넣으세요 ('{v}')") from None
        if f.kind == "int":
            if x != int(x):
                raise WorkspaceError(f"{f.label}: 정수여야 합니다")
            x = int(x)
        if f.min is not None and (x <= f.min if f.above else x < f.min):
            raise WorkspaceError(f"{f.label}: {f.min:g} {'초과' if f.above else '이상'}이어야 합니다")
        return str(x) if f.kind == "int" else f"{x:g}"
    if len(v) > 100:
        raise WorkspaceError(f"{f.label}: 100자 이내로 쓰세요")
    return v


def _same(f: Field, a: str, b: str) -> bool:
    if f.kind in ("int", "float"):
        try:
            return abs(float(a) - float(b)) < 1e-9
        except ValueError:
            return a == b
    return a == b


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- 확정본 (CSV)

def csv_rows(folder: Path, entity: str) -> Optional[List[Dict[str, str]]]:
    """CSV를 읽는다. 파일이 없으면 None."""
    path = Path(folder) / FILES[entity]
    if not path.exists():
        return None
    with path.open(encoding="utf-8-sig", newline="") as f:
        return [
            {k.strip(): (v or "").strip() for k, v in r.items() if k}
            for r in csv.DictReader(f)
            if any((v or "").strip() for v in r.values())
        ]


# ---------------------------------------------------------------- 작업본 (SQLite)

def db_path(folder: str | Path) -> Path:
    return Path(folder) / DB


def exists(folder: str | Path) -> bool:
    return db_path(folder).exists()


def _connect(folder: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path(folder)), timeout=10, isolation_level=None)  # BEGIN은 직접
    conn.row_factory = sqlite3.Row
    return conn


def _create(conn: sqlite3.Connection, folder: Path) -> None:
    conn.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute(
        "CREATE TABLE change_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, role TEXT, action TEXT,"
        " entity TEXT, item TEXT, field TEXT, old TEXT, new TEXT, reason TEXT)"
    )
    for e in ENTITIES.values():
        cols = ", ".join(f'"{c}" TEXT NOT NULL' for c in e.columns)
        conn.execute(f'CREATE TABLE "{e.name}" (k TEXT PRIMARY KEY, {cols})')
    _import(conn, folder)


def _import(conn: sqlite3.Connection, folder: Path) -> None:
    for e in ENTITIES.values():
        conn.execute(f'DELETE FROM "{e.name}"')
        rows = csv_rows(folder, e.name) or []
        for r in rows:
            vals = [r.get(c, "") for c in e.columns]
            conn.execute(f'INSERT OR REPLACE INTO "{e.name}" VALUES (?, {", ".join("?" * len(vals))})',
                         [e.key_of(r), *vals])
    licenses = csv_rows(folder, "site_licenses") is not None
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('licenses', ?)", ("1" if licenses else "0",))
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('imported_at', ?)", (_now(),))


def _ensure(folder: Path) -> sqlite3.Connection:
    new = not exists(folder)
    conn = _connect(folder)
    if new:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _create(conn, folder)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            conn.close()
            db_path(folder).unlink(missing_ok=True)
            raise
    return conn


def _table(conn: sqlite3.Connection, e: Entity) -> List[Dict[str, str]]:
    return [{c: r[c] for c in e.columns} for r in conn.execute(f'SELECT * FROM "{e.name}" ORDER BY rowid')]


def _all(conn: sqlite3.Connection) -> Dict[str, List[Dict[str, str]]]:
    out = {name: _table(conn, e) for name, e in ENTITIES.items()}
    if conn.execute("SELECT v FROM meta WHERE k='licenses'").fetchone()[0] != "1" and not out["site_licenses"]:
        del out["site_licenses"]  # 허가 목록이 처음부터 없으면 '모든 Site 허가'(A12)를 유지
    return out


def rows(folder: str | Path) -> Optional[Dict[str, List[Dict[str, str]]]]:
    """작업본의 기본정보 행 (loader.load의 master로 넘긴다). 작업본이 없으면 None = CSV 그대로."""
    if not exists(folder):
        return None
    with closing(_connect(folder)) as conn:
        return _all(conn)


def version(folder: str | Path) -> int:
    if not exists(folder):
        return 0
    with closing(_connect(folder)) as conn:
        r = conn.execute("SELECT MAX(id) FROM change_log").fetchone()
        return int(r[0] or 0)


def log(folder: str | Path, limit: int = 50, role: Optional[str] = None) -> List[Dict[str, str]]:
    if not exists(folder):
        return []
    with closing(_connect(folder)) as conn:
        q = "SELECT * FROM change_log" + (" WHERE role=?" if role else "") + " ORDER BY id DESC LIMIT ?"
        return [dict(r) for r in conn.execute(q, ([role] if role else []) + [limit])]


# ---------------------------------------------------------------- 변경

@dataclass
class Change:
    op: str  # set / add / delete
    entity: str
    item: str = ""  # 키 (licenses는 'site|product|region')
    field: str = ""
    value: str = ""
    row: Dict[str, str] = dc_field(default_factory=dict)


def parse_changes(items: object) -> List[Change]:
    if not isinstance(items, list) or not items:
        raise WorkspaceError("바꿀 내용이 없습니다")
    if len(items) > 200:
        raise WorkspaceError("한 번에 200건까지 바꿀 수 있습니다")
    out = []
    for x in items:
        if not isinstance(x, dict):
            raise WorkspaceError("변경 형식이 맞지 않습니다")
        op = str(x.get("op", ""))
        ent = str(x.get("entity", ""))
        if op not in ("set", "add", "delete"):
            raise WorkspaceError(f"알 수 없는 변경 '{op}'")
        if ent not in ENTITIES:
            raise WorkspaceError(f"알 수 없는 기본정보 '{ent}'")
        row = x.get("row") or {}
        if not isinstance(row, dict):
            raise WorkspaceError("추가할 행 형식이 맞지 않습니다")
        out.append(Change(op, ent, str(x.get("item", "")), str(x.get("field", "")), str(x.get("value", "")),
                          {str(k): str(v) for k, v in row.items()}))
    return out


def _apply_one(conn: sqlite3.Connection, role: str, ch: Change) -> List[Tuple[str, str, str, str, str]]:
    """변경 하나를 적용하고 기록할 (entity, item, field, old, new) 목록을 돌려준다."""
    e = ENTITIES[ch.entity]
    if ch.op == "set":
        if ch.field in e.key or ch.field not in e.columns:
            raise WorkspaceError(f"{e.label}의 '{ch.field}'는 바꿀 수 없는 항목입니다 (키는 삭제 후 다시 추가)")
        f = e.field(ch.field)
        if f.owner != role:
            raise WorkspaceError(f"'{e.label} · {f.label}'의 주인은 {ROLES.get(f.owner, f.owner)}입니다. 그 역할로 바꾸거나 그 담당에게 요청하세요")
        cur = conn.execute(f'SELECT "{f.name}" FROM "{e.name}" WHERE k=?', (ch.item,)).fetchone()
        if cur is None:
            raise WorkspaceError(f"{e.label} {ch.item}가 없습니다")
        new = _canon(f, ch.value)
        _check_ref(conn, f, new)
        if _same(f, cur[0], new):
            return []
        conn.execute(f'UPDATE "{e.name}" SET "{f.name}"=? WHERE k=?', (new, ch.item))
        return [(e.name, ch.item, f.name, cur[0], new)]
    if e.owner != role:
        raise WorkspaceError(f"'{e.label}' 추가·삭제의 주인은 {ROLES[e.owner]}입니다")
    if ch.op == "add":
        row = {f.name: _canon(f, ch.row.get(f.name, "")) for f in e.fields}
        for f in e.fields:
            _check_ref(conn, f, row[f.name])
        k = e.key_of(row)
        if conn.execute(f'SELECT 1 FROM "{e.name}" WHERE k=?', (k,)).fetchone():
            raise WorkspaceError(f"{e.label} {k.replace('|', ' · ')}가 이미 있습니다")
        conn.execute(f'INSERT INTO "{e.name}" VALUES (?, {", ".join("?" * len(row))})', [k, *row.values()])
        if e.name == "site_licenses":
            conn.execute("UPDATE meta SET v='1' WHERE k='licenses'")
        return [(e.name, k, "", "", ", ".join(f"{e.field(c).label} {v}" for c, v in row.items()))]
    cur = conn.execute(f'SELECT * FROM "{e.name}" WHERE k=?', (ch.item,)).fetchone()
    if cur is None:
        raise WorkspaceError(f"{e.label} {ch.item}가 없습니다")
    conn.execute(f'DELETE FROM "{e.name}" WHERE k=?', (ch.item,))
    if e.name == "site_licenses":
        conn.execute("UPDATE meta SET v='1' WHERE k='licenses'")
    return [(e.name, ch.item, "", ", ".join(f"{e.field(c).label} {cur[c]}" for c in e.columns), "")]


def _check_ref(conn: sqlite3.Connection, f: Field, value: str) -> None:
    """참조 항목(예: SKU의 제품)이 작업본에 있는지."""
    if f.kind != "ref" or (f.wildcard and value == "*"):
        return
    if not conn.execute(f'SELECT 1 FROM "{f.ref}" WHERE k=?', (value,)).fetchone():
        raise WorkspaceError(f"{f.label} {value}가 {ENTITIES[f.ref].label} 기본정보에 없습니다. 먼저 추가하세요")


Check = Callable[[Dict[str, List[Dict[str, str]]]], object]


def apply(
    folder: str | Path,
    role: str,
    changes: Sequence[Change],
    reason: str = "",
    check: Optional[Check] = None,
    dry_run: bool = False,
) -> Tuple[List[Dict[str, str]], object]:
    """변경을 한 트랜잭션으로 적용한다. check(rows)가 예외를 내면 아무것도 바뀌지 않는다.

    dry_run이면 check 결과만 보고 되돌린다 (작업본이 없으면 만들지도 않는다).
    반환: (기록된 변경 목록, check 결과)
    """
    if role not in ROLES:
        raise WorkspaceError("역할을 고르세요 (공급기획 / DP 담당 / DS 담당)")
    reason = reason.strip()
    if len(reason) > REASON_MAX or "\n" in reason:
        raise WorkspaceError(f"변경 사유는 한 줄, {REASON_MAX}자 이내로 쓰세요")
    folder = Path(folder)
    created = not exists(folder)
    conn = _ensure(folder)
    done: List[Tuple[str, str, str, str, str]] = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for ch in changes:
                done += _apply_one(conn, role, ch)
            result = check(_all(conn)) if check else None
            if dry_run or not done:
                conn.execute("ROLLBACK")
            else:
                ts = _now()
                for ent, item, fld, old, new in done:
                    conn.execute(
                        "INSERT INTO change_log (ts, role, action, entity, item, field, old, new, reason)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (ts, role, "set" if fld else ("add" if new else "delete"), ent, item, fld, old, new, reason))
                conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
        if created and (dry_run or not done):
            db_path(folder).unlink(missing_ok=True)  # 미리 보기만 했으면 작업본을 남기지 않는다
    return [{"entity": d[0], "item": d[1], "field": d[2], "old": d[3], "new": d[4]} for d in done], result


# ---------------------------------------------------------------- 확정본과 비교 · 반영 · 되돌리기

def diff(folder: str | Path) -> List[Dict[str, str]]:
    """작업본이 확정본(CSV)과 다른 칸. 작업본이 없으면 빈 목록."""
    work = rows(folder)
    if work is None:
        return []
    out = []
    for name in ORDER:
        e = ENTITIES[name]
        base = {e.key_of(r): r for r in (csv_rows(Path(folder), name) or [])}
        cur = {e.key_of(r): r for r in work.get(name, [])}
        for k, r in cur.items():
            if k not in base:
                out.append({"entity": name, "item": k, "field": "", "confirmed": "", "work": "추가됨"})
                continue
            for f in e.fields:
                if f.name not in e.key and not _same(f, base[k].get(f.name, ""), r[f.name]):
                    out.append({"entity": name, "item": k, "field": f.name, "confirmed": base[k].get(f.name, ""), "work": r[f.name]})
        for k in base:
            if k not in cur:
                out.append({"entity": name, "item": k, "field": "", "confirmed": "있음", "work": "삭제됨"})
    return out


def _log_action(conn: sqlite3.Connection, role: str, action: str, reason: str) -> None:
    conn.execute("INSERT INTO change_log (ts, role, action, entity, item, field, old, new, reason)"
                 " VALUES (?, ?, ?, '', '', '', '', '', ?)", (_now(), role, action, reason))


def confirm(folder: str | Path, role: str, reason: str = "") -> List[str]:
    """작업본을 확정본(CSV)에 쓴다. 공급기획만. 다른 열·행 순서·BOM은 store와 같은 방식으로 지킨다."""
    from . import store

    if role != "SUPPLY":
        raise WorkspaceError("확정본 반영은 공급기획이 S&OP 합의 후에 합니다")
    folder = Path(folder)
    work = rows(folder)
    if work is None or not diff(folder):
        raise WorkspaceError("확정본과 다른 작업본 변경이 없습니다")
    written = []
    for name in ORDER:
        if name not in work:
            continue
        e = ENTITIES[name]
        path = folder / FILES[name]
        header, old, enc = store._read(path, e.columns)
        by_key = {e.key_of(r): r for r in old}
        new_rows = []
        for r in work[name]:
            merged = dict(by_key.get(e.key_of(r), {}))  # CSV에만 있는 열은 그대로
            merged.update(r)
            new_rows.append(merged)
        if [{c: x.get(c, "") for c in header} for x in new_rows] != [{c: x.get(c, "") for c in header} for x in old]:
            store._write(path, header, new_rows, enc)
            written.append(path.name)
    with closing(_connect(folder)) as conn:
        _log_action(conn, role, "confirm", reason or f"확정본 반영: {', '.join(written)}")
    return written


def reset(folder: str | Path, role: str, reason: str = "") -> None:
    """작업본을 확정본(CSV) 값으로 되돌린다. 변경 이력은 남긴다. 공급기획만."""
    if role != "SUPPLY":
        raise WorkspaceError("작업본 초기화는 공급기획이 합니다")
    if not exists(folder):
        raise WorkspaceError("작업본이 아직 없습니다 (확정본과 같음)")
    with closing(_connect(folder)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _import(conn, Path(folder))
            _log_action(conn, role, "reset", reason or "작업본을 확정본으로 되돌림")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def spec() -> List[Dict[str, object]]:
    """화면이 표를 그리는 데 쓰는 정의."""
    return [
        {"name": e.name, "label": e.label, "owner": e.owner, "owner_label": ROLES[e.owner], "key": list(e.key),
         "help": e.help, "row_affects": affects(e.name)[0],
         "fields": [{"name": f.name, "label": f.label, "kind": f.kind, "owner": f.owner, "unit": f.unit,
                     "min": f.min, "choices": list(f.choices), "ref": f.ref, "wildcard": f.wildcard, "help": f.help,
                     "affects": affects(e.name, f.name)[0], "affects_roles": [ROLES[r] for r in affects(e.name, f.name)[1]]}
                    for f in e.fields]}
        for e in (ENTITIES[n] for n in ORDER)
    ]


# ---------------------------------------------------------------- 연동 맵: 이 값이 바뀌면 무엇이, 누구에게 영향을 주나

AFFECTS: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "products.*": ("제품 구성 → 판매·DP·DS 계획 전체", ("SUPPLY", "DP", "DS")),
    "products.dp_batch_units": ("DP 1배치 공급량 → SKU 재고, 추가 배치 수", ("SUPPLY", "DS")),
    "products.ds_kg_per_dp_batch": ("DP 1배치가 쓰는 DS → DS 소요·재고", ("DS",)),
    "products.ds_batch_kg": ("DS 1배치 승인량 → DS 재고, 회복 착수 크기", ("DP", "SUPPLY")),
    "products.ds_ss_months": ("DS 안전재고 목표 → DS 미달 판정", ("DP",)),
    "products.dp_ss_months": ("SKU 안전재고 목표 → 미달 판정, 판매 증가 시 추가 DP 수", ("DP",)),
    "skus.*": ("SKU 구성 → 판매계획·허가·DP 배정", ("DP", "DS")),
    "skus.product_id": ("SKU의 제품 → DP 배정·DS 소요", ("DP", "DS")),
    "skus.region": ("SKU의 권역 → 허가 Site", ("DP",)),
    "skus.grade": ("부족할 때 지키는 순서", ("DP",)),
    "site_licenses.*": ("추가 생산할 수 있는 Site", ("DP",)),
    "dp_sites.*": ("DP 생산 Site → 공급·DS 투입", ("SUPPLY", "DS")),
    "dp_sites.type": ("Site 구분 (CMO / In-house)", ("SUPPLY",)),
    "dp_sites.slots": ("추가 가능 슬롯 → 판매 증가 흡수량", ("SUPPLY",)),
    "dp_sites.priority": ("추가 배정 Site 순서", ("SUPPLY",)),
    "dp_sites.dp_lt": ("공급월 → SKU 재고 시점", ("SUPPLY",)),
    "dp_sites.ds_transfer_lt": ("DS 투입월 → DS 재고 시점", ("DS",)),
    "dp_sites.lock_months": ("바꿀 수 없는 구간 → 취소·추가 가능 범위", ("SUPPLY", "DS")),
    "ds_lines.*": ("DS 생산 라인 → DS 공급", ("DP", "SUPPLY")),
    "ds_lines.slots": ("회복 착수 가능 슬롯", ("DP", "SUPPLY")),
    "ds_lines.prod_lt": ("DS 승인월 → DS 재고 시점, 회복 리드타임", ("DP", "SUPPLY")),
    "ds_lines.qa_lt": ("DS 승인월 → DS 재고 시점, 회복 리드타임", ("DP", "SUPPLY")),
}


def affects(entity: str, field_name: str = "") -> Tuple[str, Tuple[str, ...]]:
    return AFFECTS.get(f"{entity}.{field_name}") or AFFECTS.get(f"{entity}.*", ("", ()))


def describe(entry: Dict[str, str]) -> str:
    """change_log 한 줄을 사람이 읽는 문장으로."""
    act = entry.get("action", "")
    if act == "confirm":
        return "작업본을 확정본(CSV)에 반영"
    if act == "reset":
        return "작업본을 확정본으로 되돌림"
    e = ENTITIES.get(entry.get("entity", ""))
    if e is None:
        return act
    item = entry.get("item", "").replace("|", " · ")
    if act == "set":
        f = e.field(entry["field"])
        unit = f" {f.unit}" if f.unit else ""
        return f"{e.label} {item} {f.label} {entry['old']} → {entry['new']}{unit}"
    if act == "add":
        return f"{e.label} {item} 추가"
    return f"{e.label} {item} 삭제"
