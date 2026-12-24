"""로컬 웹 앱 서버 (표준 라이브러리만 사용).

127.0.0.1에만 열어서 같은 PC에서만 접속된다. 실데이터가 PC 밖으로 나가지 않는다.
화면은 sop_planning/web/ 의 정적 파일이고, 데이터는 /api/* 가 JSON으로 준다.

다른 웹사이트가 사용자 브라우저를 통해 이 서버를 부르지 못하게:
- Host 헤더가 127.0.0.1 / localhost가 아니면 거절한다 (DNS 리바인딩 방지)
- POST는 Content-Type: application/json만 받는다 (다른 사이트의 폼 전송은 이 형식을 못 보낸다)
"""

from __future__ import annotations

import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse

from . import engine, loader, store, views
from .model import PlanData

STATIC = Path(__file__).resolve().parent / "web"
PAGES = {"/": ("index.html", "text/html; charset=utf-8")}
MAX_BODY = 64 * 1024
LOCAL_HOSTS = {"127.0.0.1", "localhost"}


class App:
    """입력 폴더 하나를 읽어 두고, '다시 읽기' 요청이 오면 디스크에서 새로 읽는다."""

    def __init__(self, folder: str) -> None:
        self.folder = folder
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()  # 저장·삭제가 겹치지 않게
        self._state: Optional[Tuple[PlanData, engine.Result, Dict[str, object]]] = None

    def state(self, reload: bool = False) -> Tuple[PlanData, engine.Result, Dict[str, object]]:
        with self._lock:
            if reload or self._state is None:
                data = loader.load(self.folder)
                base = engine.run_base(data)
                self._state = (data, base, views.master_view(data, self.folder, base))
            return self._state

    def master(self, reload: bool = False) -> Dict[str, object]:
        return self.state(reload)[2]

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
                else:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "없는 주소입니다"})
            except loader.InputError as e:
                self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(e)})

        def do_POST(self) -> None:  # noqa: N802
            if not self._local():
                return
            action = {"/api/scenario/run": app.run, "/api/scenario/save": app.save,
                      "/api/scenario/delete": app.delete}.get(urlparse(self.path).path)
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
            except OSError as e:
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR,
                           {"error": f"파일을 쓸 수 없습니다. Excel 등에서 열려 있으면 닫고 다시 시도하세요 ({e})"})
            except loader.InputError as e:
                self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(e)})
            except ValueError as e:  # json 오류 포함
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})

    return Handler


def make_server(folder: str, port: int = 8765) -> Tuple[ThreadingHTTPServer, App]:
    app = App(folder)
    app.master()  # 시작할 때 한 번 읽어서 입력 오류를 바로 알린다
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(app)), app
