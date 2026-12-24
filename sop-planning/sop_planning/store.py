"""시나리오(scenarios.csv, levers.csv)와 가정 상태(assumptions.csv)를 입력 폴더에 저장한다.

원본은 파일이라는 원칙을 지킨다: 화면에서 저장한 시나리오는 CLI run·report도 그대로 쓴다.
- 다른 시나리오의 행, 열 순서, 인코딩(Excel용 BOM)은 그대로 둔다
- 쓰기 직전 원래 파일을 .bak으로 복사하고, 임시 파일에 다 쓴 뒤 바꿔치기한다
"""

from __future__ import annotations

import csv
import os
import re
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

from . import assumptions as asm
from .loader import FILES
from .model import Calendar, Lever

SC_FIELDS = ["scenario_id", "name", "description", "ds_replan"]
LV_FIELDS = ["scenario_id", "lever_type", "target", "from_month", "to_month", "value"]
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,20}")


class StoreError(ValueError):
    pass


class Exists(StoreError):
    """같은 ID가 이미 있다 (덮어쓰기 확인 필요)."""


def _read(path: Path, fields: Sequence[str]) -> Tuple[List[str], List[Dict[str, str]], str]:
    if not path.exists():
        return list(fields), [], "utf-8-sig"  # 새 파일은 Excel에서 한글이 깨지지 않게 BOM
    raw = path.read_bytes()
    enc = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
    rows = list(csv.DictReader(raw.decode(enc).splitlines()))
    header = [h.strip() for h in (rows[0].keys() if rows else next(csv.reader(raw.decode(enc).splitlines()), []))]
    rows = [{(k or "").strip(): (v or "") for k, v in r.items()} for r in rows]
    for f in fields:  # 필요한 열이 없으면 끝에 붙인다
        if f not in header:
            header.append(f)
    return header, rows, enc


def _write(path: Path, header: List[str], rows: List[Dict[str, str]], enc: str) -> None:
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=enc, newline="") as f:
            w = csv.DictWriter(f, fieldnames=header, lineterminator="\n", extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _num(v: object) -> str:
    if v is None:
        return ""
    f = float(v)  # type: ignore[arg-type]
    return str(int(f)) if f == int(f) else f"{f:g}"


def scenario_ids(folder: str | Path) -> List[str]:
    _, rows, _ = _read(Path(folder) / FILES["scenarios"], SC_FIELDS)
    return [r.get("scenario_id", "").strip() for r in rows]


def next_id(folder: str | Path) -> str:
    """S1, S2… 다음 번호."""
    used = set(scenario_ids(folder))
    nums = [int(m.group(1)) for s in used for m in [re.fullmatch(r"S(\d+)", s)] if m]
    n = max(nums, default=0) + 1
    while f"S{n}" in used:
        n += 1
    return f"S{n}"


def save(
    folder: str | Path,
    cal: Calendar,
    scenario_id: str,
    name: str,
    description: str,
    ds_replan: bool,
    levers: Sequence[Lever],
    overwrite: bool = False,
) -> None:
    sid = scenario_id.strip()
    if not ID_RE.fullmatch(sid):
        raise StoreError("시나리오 ID는 영문·숫자·_·- 1~20자로 쓰세요 (예: S5)")
    if sid.upper() in ("BASE", "S0"):
        raise StoreError(f"{sid}는 Base를 가리키는 예약어라 쓸 수 없습니다")
    name = name.strip()
    if not name or len(name) > 60:
        raise StoreError("시나리오 이름을 1~60자로 쓰세요")
    if not levers:
        raise StoreError("조건이 없는 시나리오는 저장하지 않습니다")
    folder = Path(folder)
    sc_path, lv_path = folder / FILES["scenarios"], folder / FILES["levers"]
    sc_head, sc_rows, sc_enc = _read(sc_path, SC_FIELDS)
    lv_head, lv_rows, lv_enc = _read(lv_path, LV_FIELDS)
    exists = any(r.get("scenario_id", "").strip() == sid for r in sc_rows)
    if exists and not overwrite:
        raise Exists(f"{sid}가 이미 있습니다")

    new_sc = {"scenario_id": sid, "name": name, "description": description.strip()[:200], "ds_replan": "Y" if ds_replan else "N"}
    if exists:  # 같은 자리에서 바꾼다
        sc_rows = [new_sc if r.get("scenario_id", "").strip() == sid else r for r in sc_rows]
    else:
        sc_rows.append(new_sc)
    new_lv = [
        {
            "scenario_id": sid,
            "lever_type": lv.lever_type,
            "target": lv.target,
            "from_month": cal.label(lv.from_month) if lv.from_month else "",
            "to_month": cal.label(lv.to_month) if lv.to_month else "",
            "value": _num(lv.value),
        }
        for lv in levers
    ]
    # 이 시나리오의 기존 조건은 빼고, 처음 나오던 자리(없으면 끝)에 새 조건을 넣는다
    at = next((i for i, r in enumerate(lv_rows) if r.get("scenario_id", "").strip() == sid), len(lv_rows))
    rest = [r for r in lv_rows if r.get("scenario_id", "").strip() != sid]
    at = min(at, len(rest))
    lv_rows = rest[:at] + new_lv + rest[at:]
    _write(lv_path, lv_head, lv_rows, lv_enc)
    _write(sc_path, sc_head, sc_rows, sc_enc)


def delete(folder: str | Path, scenario_id: str) -> None:
    folder = Path(folder)
    sid = scenario_id.strip()
    sc_path, lv_path = folder / FILES["scenarios"], folder / FILES["levers"]
    sc_head, sc_rows, sc_enc = _read(sc_path, SC_FIELDS)
    if not any(r.get("scenario_id", "").strip() == sid for r in sc_rows):
        raise StoreError(f"{sid} 시나리오가 없습니다")
    lv_head, lv_rows, lv_enc = _read(lv_path, LV_FIELDS)
    _write(lv_path, lv_head, [r for r in lv_rows if r.get("scenario_id", "").strip() != sid], lv_enc)
    _write(sc_path, sc_head, [r for r in sc_rows if r.get("scenario_id", "").strip() != sid], sc_enc)


# ---------------------------------------------------------------- 가정 (assumptions.csv)

NOTE_MAX = 200


def save_assumptions(folder: str | Path, current: Sequence[asm.Assumption], changes: Sequence[Dict[str, str]]) -> List[str]:
    """가정의 상태·비고·값(옵션 가정만)을 바꿔 assumptions.csv에 쓴다. 바뀐 id 목록을 돌려준다.

    current: 지금 읽힌 가정 목록 (파일에 없는 기본 가정도 포함). 파일이 없으면 이 목록으로 새로 만든다.
    값이 계산 옵션으로 읽히지 않으면 쓰기 전에 AssumptionError를 낸다.
    """
    items = {a.id: a for a in current}
    updated = dict(items)
    touched: List[str] = []
    for ch in changes:
        aid = str(ch.get("id", "")).strip()
        a = items.get(aid)
        if a is None:
            raise StoreError(f"가정 {aid or '(빈 ID)'}가 없습니다")
        status = str(ch.get("status", a.status)).strip()
        if status not in asm.STATUSES:
            raise StoreError(f"{aid}: 상태는 {'/'.join(asm.STATUSES)} 중 하나여야 합니다")
        note = str(ch.get("note", a.note)).strip()
        if len(note) > NOTE_MAX or "\n" in note:
            raise StoreError(f"{aid}: 비고는 한 줄, {NOTE_MAX}자 이내로 쓰세요")
        value = str(ch.get("value", a.value)).strip()
        if value != a.value and not a.key:
            raise StoreError(f"{aid} {a.name}은 기록용 가정이라 값은 입력 파일에서 정해집니다. 상태와 비고만 바꿀 수 있습니다")
        if not value:
            raise StoreError(f"{aid}: 값을 비울 수 없습니다")
        new = replace(a, status=status, note=note, value=value)
        if new != a:
            updated[aid] = new
            touched.append(aid)
    if not touched:
        return []
    asm.build_options(list(updated.values()))  # 잘못된 값이면 여기서 멈춘다 (파일은 그대로)

    path = Path(folder) / "assumptions.csv"
    existed = path.exists()
    header, rows, enc = _read(path, asm.FIELDS)
    if not existed:  # 지금 쓰는 기본값 전체로 새 파일을 만든다
        rows = [_asm_row(a) for a in current]
    at = {r.get("id", "").strip(): i for i, r in enumerate(rows)}
    for aid in touched:
        a = updated[aid]
        if aid in at:
            rows[at[aid]].update({"value": a.value, "status": a.status, "note": a.note})
        else:  # 파일에 없던 기본 가정은 끝에 붙인다
            rows.append(_asm_row(a))
    _write(path, header, rows, enc)
    return touched


def _asm_row(a: asm.Assumption) -> Dict[str, str]:
    return {f: str(getattr(a, f)) for f in asm.FIELDS}
