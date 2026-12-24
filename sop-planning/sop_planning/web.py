"""로컬 웹 앱 서버 (표준 라이브러리만 사용).

127.0.0.1에만 열어서 같은 PC에서만 접속된다. 실데이터가 PC 밖으로 나가지 않는다.
화면은 sop_planning/web/ 의 정적 파일이고, 데이터는 /api/* 가 JSON으로 준다.

다른 웹사이트가 사용자 브라우저를 통해 이 서버를 부르지 못하게:
- Host 헤더가 127.0.0.1 / localhost가 아니면 거절한다 (DNS 리바인딩 방지)
- POST는 Content-Type: application/json만 받는다 (다른 사이트의 폼 전송은 이 형식을 못 보낸다)
"""

from __future__ import annotations

import json
import sqlite3
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlparse

from . import checks, dashboard, engine, linking, loader, report, sensitivity, store, views, workspace
from .model import PlanData

STATIC = Path(__file__).resolve().parent / "web"
PAGES = {"/": ("index.html", "text/html; charset=utf-8")}
MAX_BODY = 64 * 1024
LOCAL_HOSTS = {"127.0.0.1", "localhost"}
BLOCKING = {"sku_product", "dup_batch", "ledger"}  # 기본정보 변경을 막는 L1 오류 (계산 자체가 틀어짐)


class App:
    """입력 폴더 하나를 읽어 두고, '다시 읽기' 요청이 오면 디스크에서 새로 읽는다."""

    def __init__(self, folder: str) -> None:
        self.folder = folder
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()  # 저장·삭제가 겹치지 않게
        self._state: Optional[Tuple[PlanData, engine.Result, Dict[str, object]]] = None
        self._confirmed: Optional[PlanData] = None  # 확정본(CSV) — 할 일 제안의 기준
        self._cond = threading.Condition()  # 실시간 알림 (SSE)
        self._events: List[Tuple[int, Dict[str, object]]] = []
        self._seq = 0
        self.stopping = False

    def state(self, reload: bool = False) -> Tuple[PlanData, engine.Result, Dict[str, object]]:
        with self._lock:
            if reload or self._state is None:
                if reload:
                    self._confirmed = None
                data = loader.load(self.folder, workspace.rows(self.folder))  # 기본정보는 작업본 우선
                base = engine.run_base(data)
                self._state = (data, base, views.master_view(data, self.folder, base))
            return self._state

    def confirmed(self) -> PlanData:
        with self._lock:
            if self._confirmed is None:
                self._confirmed = loader.load(self.folder)
            return self._confirmed

    def _changed(self) -> None:
        """작업본이 바뀌었다: 다음 요청에서 다시 계산한다 (확정본 캐시는 그대로)."""
        with self._lock:
            self._state = None

    def master(self, reload: bool = False) -> Dict[str, object]:
        out = self.state(reload)[2]
        if reload:  # CSV를 밖에서 고쳤을 수 있다 → 확정본 기준이 바뀌었으니 할 일도 다시 맞춘다
            with self._write_lock:
                self.sync_tasks()
        return out

    def options(self) -> Dict[str, object]:
        out = views.scenario_options(self.state()[0])
        out["next_id"] = store.next_id(self.folder)
        return out

    # ---- 화면의 POST 요청 (body = JSON dict)

    def run(self, body: Dict[str, object]) -> Dict[str, object]:
        data, base, _ = self.state()
        levers = views.parse_levers(data, body.get("levers", []))
        name = str(body.get("name") or "사용자 조합")[:60]
        return views.scenario_view(data, base, levers, bool(body.get("ds_replan")), name)

    def save(self, body: Dict[str, object]) -> Dict[str, object]:
        data, base, _ = self.state()
        levers = views.parse_levers(data, body.get("levers", []))
        engine.run_scenario(data, levers, base=base)  # 없는 배치·Site 같은 조건은 파일에 쓰기 전에 걸러낸다
        sid = str(body.get("id") or "")
        with self._write_lock:
            store.save(self.folder, data.cal, sid, str(body.get("name") or ""), str(body.get("description") or ""),
                       bool(body.get("ds_replan")), levers, overwrite=bool(body.get("overwrite")))
        self.state(reload=True)
        return {"saved": sid.strip(), "options": self.options()}

    def _saved_ids(self, data: PlanData, ids: object) -> List[str]:
        if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
            raise ValueError("시나리오 ID 목록 형식이 맞지 않습니다")
        known = set(data.scenarios) | {lv.scenario_id for lv in data.levers}
        out: List[str] = []
        for sid in ids:
            if sid not in known:
                raise ValueError(f"저장된 시나리오에 {sid}가 없습니다. 새로 읽기 후 다시 고르세요")
            if sid not in out:
                out.append(sid)
        return out

    def compare(self, body: Dict[str, object]) -> Dict[str, object]:
        """저장된 시나리오 여러 개 (+ 시나리오 탭의 현재 조합)를 Base와 나란히 계산한다."""
        data, base, _ = self.state()
        items: List[Dict[str, object]] = []
        for sid in self._saved_ids(data, body.get("ids", [])):
            sc = data.scenarios.get(sid)
            items.append({"id": sid, "name": sc.name if sc else sid, "description": sc.description if sc else "",
                          "ds_replan": sc.ds_replan if sc else False,
                          "levers": [lv for lv in data.levers if lv.scenario_id == sid]})
        cur = body.get("current")
        if cur:
            if not isinstance(cur, dict):
                raise ValueError("현재 조합 형식이 맞지 않습니다")
            items.append({"id": "CURRENT", "name": str(cur.get("name") or "현재 조합 (저장 안 됨)")[:60],
                          "description": "시나리오 탭에서 만든 조합", "ds_replan": bool(cur.get("ds_replan")),
                          "levers": views.parse_levers(data, cur.get("levers", []))})
        return views.compare_view(data, base, items)

    def report_html(self, ids: List[str]) -> str:
        """저장된 시나리오로 CLI report와 같은 HTML 보고서를 만든다."""
        data, base, _ = self.state()
        ids = self._saved_ids(data, ids)
        if not ids:
            raise ValueError("보고서에 넣을 시나리오를 하나 이상 고르세요")
        if len(ids) > 8:
            raise ValueError("한 번에 8개까지 넣을 수 있습니다")
        results = [engine.run_named(data, sid, base) for sid in ids]
        return report.build_html(data, base, results, checks.l1_check(data, base), self.folder)

    def assumptions(self) -> Dict[str, object]:
        return views.assumption_view(self.state()[0], self.folder)

    def preview_assumptions(self, body: Dict[str, object]) -> Dict[str, object]:
        """저장하지 않고, 가정 값을 바꾸면 Base·저장된 시나리오가 어떻게 바뀌는지 본다."""
        data = self.state()[0]
        values = body.get("values")
        if not isinstance(values, dict) or not values:
            raise ValueError("바꿔 볼 가정 값을 하나 이상 보내세요")
        new = sensitivity.with_values(data, {str(k): str(v) for k, v in values.items()})
        return sensitivity.compare(data, new, self.folder)

    def save_assumptions(self, body: Dict[str, object]) -> Dict[str, object]:
        data = self.state()[0]
        changes = body.get("changes")
        if not isinstance(changes, list) or not all(isinstance(c, dict) for c in changes):
            raise ValueError("바꾼 가정 목록 형식이 맞지 않습니다")
        with self._write_lock:
            saved = store.save_assumptions(self.folder, data.assumptions, changes)
        self.state(reload=True)
        return {"saved": saved, "view": self.assumptions()}

    # ---- 실시간 알림

    def publish(self, payload: Dict[str, object]) -> None:
        with self._cond:
            self._seq += 1
            self._events = (self._events + [(self._seq, payload)])[-50:]
            self._cond.notify_all()

    def wait_events(self, after: int, timeout: float) -> Optional[List[Tuple[int, Dict[str, object]]]]:
        """after 이후의 알림. timeout 동안 없으면 None."""
        with self._cond:
            self._cond.wait_for(lambda: self._seq > after or self.stopping, timeout)
            new = [e for e in self._events if e[0] > after]
            return new or None

    def stop(self) -> None:
        with self._cond:
            self.stopping = True
            self._cond.notify_all()

    # ---- 기본정보 관리 · 대시보드

    def dashboard(self) -> Dict[str, object]:
        data, base, _ = self.state()
        return dashboard.view(data, base, checks.l1_check(data, base), self.folder, workspace.version(self.folder))

    def master_data(self) -> Dict[str, object]:
        work = workspace.rows(self.folder)
        rows = {}
        for name in workspace.ORDER:
            if work is not None:
                rows[name] = work.get(name, [])
            else:
                rows[name] = workspace.csv_rows(Path(self.folder), name) or []
        licenses = (work is not None and "site_licenses" in work) or \
            (work is None and workspace.csv_rows(Path(self.folder), "site_licenses") is not None)
        return {
            "spec": workspace.spec(),
            "rows": rows,
            "licenses_present": licenses,
            "diff": workspace.diff(self.folder),
            "log": [dashboard.entry(x) for x in workspace.log(self.folder, 30)],
            "workspace": {"exists": work is not None, "version": workspace.version(self.folder)},
            "roles": workspace.ROLES,
        }

    def _plan_refs(self, data: PlanData, changes: Sequence[workspace.Change]) -> None:
        """계획(CSV)이 쓰고 있는 기본정보는 지우지 못하게 한다."""
        for ch in changes:
            if ch.op != "delete":
                continue
            k = ch.item
            uses = []
            if ch.entity == "products":
                uses += [f"SKU {s.sku_id}" for s in data.skus.values() if s.product_id == k][:3]
                n = sum(1 for b in data.ds_batches if b.product_id == k)
                uses += [f"DS 계획 {n}배치"] if n else []
            elif ch.entity == "skus":
                n = sum(1 for b in data.dp_batches if b.sku_id == k)
                uses += [f"DP 계획 {n}배치"] if n else []
                uses += ["판매계획"] if any(data.demand.get(k, {}).values()) else []
            elif ch.entity == "dp_sites":
                n = sum(1 for b in data.dp_batches if b.site_id == k)
                uses += [f"DP 계획 {n}배치"] if n else []
                uses += [f"허가 {n}건" for n in [sum(1 for x in (data.licenses or []) if x.site_id == k)] if n]
            elif ch.entity == "ds_lines":
                n = sum(1 for b in data.ds_batches if b.line_id == k)
                uses += [f"DS 계획 {n}배치"] if n else []
            if uses:
                label = workspace.ENTITIES[ch.entity].label
                raise workspace.WorkspaceError(f"{label} {k}는 {', '.join(uses)}에서 쓰고 있어 삭제할 수 없습니다")

    def _check(self):
        """작업본 후보로 엔진을 돌려 보고, 새 오류가 생기면 막는다. 반환: 영향 요약."""
        data0, base0, _ = self.state()
        found0 = checks.l1_check(data0, base0)

        def check(rows: Dict[str, List[Dict[str, str]]]) -> Dict[str, object]:
            try:
                data = loader.load(self.folder, rows)
                base = engine.run_base(data)
            except loader.InputError as e:
                raise workspace.WorkspaceError(f"이 변경으로는 계획을 읽을 수 없습니다: {e}") from e
            except (KeyError, ValueError) as e:
                raise workspace.WorkspaceError(f"이 변경으로는 계획을 계산할 수 없습니다: {e!r}") from e
            found = checks.l1_check(data, base)
            old = {(f.code, f.message) for f in found0}
            new = [f for f in found if (f.code, f.message) not in old]
            gone = [f for f in found0 if (f.code, f.message) not in {(x.code, x.message) for x in found}]
            # 구조 오류만 막는다. DS 음수 같은 부족은 다른 역할이 대응할 신호라서 저장하고 알린다
            errors = [f for f in new if f.level == "error" and f.code in BLOCKING]
            if errors:
                raise workspace.WorkspaceError("이 변경으로 새 오류가 생겨 저장하지 않았습니다: " + " / ".join(f.message for f in errors[:3]))
            kpi = []
            for key, label, fmt, worse in report.KPIS[:6]:
                a, b = base0.kpi[key], base.kpi[key]
                if key == "first_unmet_month":
                    continue
                changed = abs(a - b) > 1e-9
                kpi.append({"label": label.strip(), "now": fmt(a), "new": fmt(b), "changed": changed,
                            "worse": changed and worse != 0 and (b - a) * worse > 0})
            return {"kpi": kpi,
                    "added": [{"level": f.level, "message": f.message} for f in new],
                    "removed": [f.message for f in gone]}
        return check

    def master_change(self, body: Dict[str, object], dry_run: bool = False) -> Dict[str, object]:
        role = str(body.get("role") or "")
        changes = workspace.parse_changes(body.get("changes"))
        self._plan_refs(self.state()[0], changes)
        with self._write_lock:
            done, impact = workspace.apply(self.folder, role, changes, str(body.get("reason") or ""),
                                           check=self._check(), dry_run=dry_run)
        affected = []
        for ch in changes:
            text, roles = workspace.affects(ch.entity, ch.field if ch.op == "set" else "")
            if text and not any(a["text"] == text for a in affected):
                affected.append({"text": text, "roles": [workspace.ROLES[r] for r in roles if r != role]})
        out: Dict[str, object] = {"impact": impact, "affects": affected, "count": len(done)}
        if dry_run:
            return out
        new: Dict[str, int] = {}
        if done:
            self._changed()
            with self._write_lock:
                new = self.sync_tasks()
            label = workspace.ROLES[role]
            first = workspace.describe({**done[0], "action": "set" if done[0]["field"] else ("add" if done[0]["new"] else "delete")})
            self.publish({"kind": "master", "role": role, "role_label": label,
                          "text": first + (f" 외 {len(done) - 1}건" if len(done) > 1 else ""),
                          "affects": sorted({r for a in affected for r in a["roles"]}), "tasks": new})
        out["new_tasks"] = new
        out["view"] = self.master_data()
        return out

    def master_preview(self, body: Dict[str, object]) -> Dict[str, object]:
        return self.master_change(body, dry_run=True)

    def master_save(self, body: Dict[str, object]) -> Dict[str, object]:
        return self.master_change(body)

    def master_confirm(self, body: Dict[str, object]) -> Dict[str, object]:
        role = str(body.get("role") or "")
        with self._write_lock:
            written = workspace.confirm(self.folder, role, str(body.get("reason") or ""))
            self.state(reload=True)
            new = self.sync_tasks()  # 확정본이 기준이 되므로 남은 제안은 자동 해소된다
        self.publish({"kind": "confirm", "role": role, "role_label": workspace.ROLES[role],
                      "text": f"작업본을 확정본에 반영 ({', '.join(written)})", "affects": [], "tasks": new})
        return {"written": written, "view": self.master_data()}

    def master_reset(self, body: Dict[str, object]) -> Dict[str, object]:
        role = str(body.get("role") or "")
        with self._write_lock:
            workspace.reset(self.folder, role, str(body.get("reason") or ""))
            self.state(reload=True)
            new = self.sync_tasks()
        self.publish({"kind": "reset", "role": role, "role_label": workspace.ROLES[role],
                      "text": "작업본을 확정본 값으로 되돌림", "affects": [], "tasks": new})
        return {"view": self.master_data()}

    # ---- 연동: 할 일 (제안 후 승인)

    def sync_tasks(self) -> Dict[str, int]:
        """작업본이 바뀔 때마다 확정본과 비교해 역할별 할 일을 다시 맞춘다. 반환: 역할별 새 할 일 수."""
        if not workspace.exists(self.folder):
            return {}
        data = self.state()[0]
        return workspace.sync_tasks(self.folder, linking.propose(data, self.confirmed()))

    def task_list(self, body: Dict[str, object]) -> Dict[str, object]:
        role = str(body.get("role") or "")
        everything = bool(body.get("all"))
        items = workspace.tasks(self.folder, None if everything else (role or None), open_only=not everything)
        counts: Dict[str, int] = {}
        for t in workspace.tasks(self.folder, open_only=True):
            counts[str(t["role"])] = counts.get(str(t["role"]), 0) + 1
        spec = {e["name"]: e for e in workspace.spec() if e["name"] in ("planned_dp", "planned_ds")}
        return {"tasks": items, "counts": counts, "roles": workspace.ROLES, "spec": spec,
                "workspace": {"exists": workspace.exists(self.folder), "version": workspace.version(self.folder)}}

    def _own_task(self, body: Dict[str, object]) -> Tuple[str, Dict[str, object]]:
        role = str(body.get("role") or "")
        if role not in workspace.ROLES:
            raise workspace.WorkspaceError("역할을 고르세요")
        try:
            tid = int(body.get("id") or 0)
        except (TypeError, ValueError):
            raise workspace.WorkspaceError("할 일 번호가 맞지 않습니다") from None
        t = workspace.task(self.folder, tid)
        if t["role"] != role:
            raise workspace.WorkspaceError(f"이 할 일은 {t['role_label']}의 일입니다. 그 역할로 바꿔서 처리하세요")
        if t["status"] != "open":
            raise workspace.WorkspaceError(f"할 일 #{tid}는 이미 처리되었습니다 ({t['status_label']})")
        return role, t

    @staticmethod
    def _reason(text: object, fallback: str) -> str:
        r = " ".join(str(text or "").split()) or fallback
        return r[:workspace.REASON_MAX]

    def task_approve(self, body: Dict[str, object]) -> Dict[str, object]:
        """제안을 작업본 계획에 반영한다. 제안이 없는 할 일(공급기획 조정·반려 건)은 '확인함'으로 닫는다."""
        with self._write_lock:
            role, t = self._own_task(body)
            pr = t["proposal"]
            reason = self._reason(body.get("reason"), f"할 일 #{t['id']} 승인: {t['title']}")
            status, text = "noted", f"확인함 — {t['title']}"
            if pr:
                override = body.get("row")
                if override is not None and not isinstance(override, dict):
                    raise workspace.WorkspaceError("수정할 값 형식이 맞지 않습니다")
                final = linking.apply_row(pr, {str(k): str(v) for k, v in (override or {}).items()})
                status = "modified" if final != pr else "approved"
                ch = workspace.Change(str(final["op"]), str(final["entity"]), str(final.get("item", "")))
                if final["op"] == "add":
                    row = dict(final["row"])
                    key = workspace.ENTITIES[ch.entity].key[0]
                    row[key] = workspace.next_batch_id(self.folder, ch.entity, "DP-W" if ch.entity == "planned_dp" else "DS-W")
                    ch.row = row
                done, _ = workspace.apply(self.folder, role, [ch], reason, check=self._check())
                self._changed()
                verb = "수정 후 승인" if status == "modified" else "승인"
                text = f"{verb} — " + (workspace.describe({**done[0], "action": final["op"]}) if done else t["title"])
            workspace.close_task(self.folder, int(t["id"]), status, role, reason if body.get("reason") else "")
            new = self.sync_tasks()
        self.publish({"kind": "task", "role": role, "role_label": workspace.ROLES[role], "text": text,
                      "affects": [], "tasks": new})
        return {"status": status, "new_tasks": new, **self.task_list({"role": role})}

    def task_reject(self, body: Dict[str, object]) -> Dict[str, object]:
        """반려: 사유를 남기고 공급기획에 조정 요청을 올린다. 같은 제안은 다시 올라오지 않는다."""
        reason = " ".join(str(body.get("reason") or "").split())
        if not reason:
            raise workspace.WorkspaceError("반려 사유를 쓰세요 (공급기획이 조정할 때 봅니다)")
        with self._write_lock:
            role, t = self._own_task(body)
            reason = reason[:workspace.REASON_MAX]
            workspace.close_task(self.folder, int(t["id"]), "rejected", role, reason)
            new: Dict[str, int] = {}
            if role != "SUPPLY":
                workspace.open_task(self.folder, "SUPPLY", "escalation", f"esc|{t['sig']}|{t['id']}",
                                    f"[{t['role_label']} 반려] {t['title']}",
                                    f"반려 사유: {reason}. 판매계획 조정·다른 Site/라인 배정·우선순위를 정해 주세요.")
                new = {"SUPPLY": 1}
            new_sync = self.sync_tasks()
            for k, v in new_sync.items():
                new[k] = new.get(k, 0) + v
        self.publish({"kind": "task", "role": role, "role_label": workspace.ROLES[role],
                      "text": f"반려 — {t['title']} ({reason})", "affects": ["공급기획"] if role != "SUPPLY" else [],
                      "tasks": new})
        return {"status": "rejected", "new_tasks": new, **self.task_list({"role": role})}

    def acknowledge(self, body: Dict[str, object]) -> Dict[str, object]:
        role = str(body.get("role") or "")
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids or len(ids) > 500:
            raise workspace.WorkspaceError("확인할 알림이 없습니다")
        try:
            log_ids = [int(x) for x in ids]
        except (TypeError, ValueError):
            raise workspace.WorkspaceError("알림 번호가 맞지 않습니다") from None
        workspace.ack(self.folder, role, log_ids)
        return self.dashboard()

    def delete(self, body: Dict[str, object]) -> Dict[str, object]:
        sid = str(body.get("id") or "")
        with self._write_lock:
            store.delete(self.folder, sid)
        self.state(reload=True)
        return {"deleted": sid.strip(), "options": self.options()}


def make_handler(app: App) -> type:
    class Handler(BaseHTTPRequestHandler):
        server_version = "sop-planning"

        def log_message(self, fmt: str, *args: object) -> None:  # 요청마다 출력하지 않는다
            pass

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj: object) -> None:
            self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _local(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
            if host in LOCAL_HOSTS:
                return True
            self._json(HTTPStatus.FORBIDDEN, {"error": "이 PC(127.0.0.1)에서만 열 수 있습니다"})
            return False

        def do_GET(self) -> None:  # noqa: N802 (http.server 규약)
            if not self._local():
                return
            url = urlparse(self.path)
            try:
                if url.path in PAGES:
                    name, ctype = PAGES[url.path]
                    self._send(HTTPStatus.OK, (STATIC / name).read_bytes(), ctype)
                elif url.path == "/api/master":
                    self._json(HTTPStatus.OK, app.master(reload="reload=1" in url.query))
                elif url.path == "/api/scenario/options":
                    self._json(HTTPStatus.OK, app.options())
                elif url.path == "/api/dashboard":
                    self._json(HTTPStatus.OK, app.dashboard())
                elif url.path == "/api/masterdata":
                    self._json(HTTPStatus.OK, app.master_data())
                elif url.path == "/api/tasks":
                    q = parse_qs(url.query)
                    self._json(HTTPStatus.OK, app.task_list({"role": (q.get("role") or [""])[0],
                                                             "all": (q.get("all") or [""])[0] == "1"}))
                elif url.path == "/api/events":
                    self._events()
                elif url.path == "/api/assumptions":
                    self._json(HTTPStatus.OK, app.assumptions())
                elif url.path == "/api/report":
                    ids = [x for x in ",".join(parse_qs(url.query).get("ids", [])).split(",") if x]
                    body = app.report_html(ids).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Content-Disposition", 'attachment; filename="sop_report.html"')
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "없는 주소입니다"})
            except loader.InputError as e:
                self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(e)})
            except ValueError as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})

        def _events(self) -> None:
            """Server-Sent Events: 기본정보가 바뀌면 열린 화면에 알린다. 15초마다 연결 확인."""
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            seen = app._seq
            try:
                self.wfile.write(b"retry: 3000\n\n")
                self.wfile.flush()
                while not app.stopping:
                    evs = app.wait_events(seen, timeout=15)
                    if app.stopping:
                        break
                    if not evs:
                        self.wfile.write(b": ping\n\n")
                    for seq, payload in evs or []:
                        msg = json.dumps(payload, ensure_ascii=False)
                        self.wfile.write(f"id: {seq}\nevent: change\ndata: {msg}\n\n".encode("utf-8"))
                        seen = seq
                    self.wfile.flush()
            except OSError:  # 브라우저가 닫힘
                pass
            self.close_connection = True

        def do_POST(self) -> None:  # noqa: N802
            if not self._local():
                return
            action = {"/api/scenario/run": app.run, "/api/scenario/save": app.save,
                      "/api/scenario/delete": app.delete,
                      "/api/scenario/compare": app.compare,
                      "/api/assumptions/preview": app.preview_assumptions,
                      "/api/assumptions/save": app.save_assumptions,
                      "/api/masterdata/preview": app.master_preview,
                      "/api/masterdata/save": app.master_save,
                      "/api/masterdata/confirm": app.master_confirm,
                      "/api/masterdata/reset": app.master_reset,
                      "/api/tasks/approve": app.task_approve,
                      "/api/tasks/reject": app.task_reject,
                      "/api/acks": app.acknowledge}.get(urlparse(self.path).path)
            if action is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": "없는 주소입니다"})
                return
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "JSON으로 보내야 합니다"})
                return
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "요청 크기가 맞지 않습니다"})
                return
            try:
                body = json.loads(self.rfile.read(n))
                if not isinstance(body, dict):
                    raise ValueError("요청 형식이 맞지 않습니다")
                self._json(HTTPStatus.OK, action(body))
            except store.Exists as e:
                self._json(HTTPStatus.CONFLICT, {"error": str(e), "exists": True})
            except sqlite3.Error as e:
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"작업본(sop.db)을 쓰지 못했습니다: {e}"})
            except OSError as e:
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR,
                           {"error": f"파일을 쓸 수 없습니다. Excel 등에서 열려 있으면 닫고 다시 시도하세요 ({e})"})
            except loader.InputError as e:
                self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(e)})
            except ValueError as e:  # json 오류 포함
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})

    return Handler


class Server(ThreadingHTTPServer):
    block_on_close = False  # 실시간 알림 연결이 열려 있어도 바로 닫는다
    app: App

    def shutdown(self) -> None:
        self.app.stop()
        super().shutdown()


def make_server(folder: str, port: int = 8765) -> Tuple[Server, App]:
    app = App(folder)
    app.master()  # 시작할 때 한 번 읽어서 입력 오류를 바로 알린다
    app.sync_tasks()  # 꺼져 있는 동안 CSV가 바뀌었을 수 있다
    server = Server(("127.0.0.1", port), make_handler(app))
    server.app = app
    return server, app
