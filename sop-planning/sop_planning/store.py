"""시나리오를 입력 폴더의 scenarios.csv, levers.csv에 저장·삭제한다.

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
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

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
