"""로컬 웹 앱 서버 (표준 라이브러리만 사용).

127.0.0.1에만 열어서 같은 PC에서만 접속된다. 실데이터가 PC 밖으로 나가지 않는다.
화면은 sop_planning/web/ 의 정적 파일이고, 데이터는 /api/* 가 JSON으로 준다.
"""

from __future__ import annotations

import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse

from . import loader, views

STATIC = Path(__file__).resolve().parent / "web"
PAGES = {"/": ("index.html", "text/html; charset=utf-8")}


class App:
    """입력 폴더 하나를 읽어 두고, '다시 읽기' 요청이 오면 디스크에서 새로 읽는다."""

    def __init__(self, folder: str) -> None:
        self.folder = folder
        self._lock = threading.Lock()
        self._master: Optional[Dict[str, object]] = None

    def master(self, reload: bool = False) -> Dict[str, object]:
        with self._lock:
            if reload or self._master is None:
                self._master = views.master_view(loader.load(self.folder), self.folder)
            return self._master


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
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj: object) -> None:
            self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self) -> None:  # noqa: N802 (http.server 규약)
            url = urlparse(self.path)
            if url.path in PAGES:
                name, ctype = PAGES[url.path]
                self._send(HTTPStatus.OK, (STATIC / name).read_bytes(), ctype)
            elif url.path == "/api/master":
                try:
                    self._json(HTTPStatus.OK, app.master(reload="reload=1" in url.query))
                except loader.InputError as e:
                    self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(e)})
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "없는 주소입니다"})

    return Handler


def make_server(folder: str, port: int = 8765) -> Tuple[ThreadingHTTPServer, App]:
    app = App(folder)
    app.master()  # 시작할 때 한 번 읽어서 입력 오류를 바로 알린다
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(app)), app
