"""로컬 웹 앱: 기준정보 화면 데이터와 서버."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request

from sop_planning import loader, views, web
from test_engine import SAMPLE, sample_copy


class MasterViewTest(unittest.TestCase):
    def setUp(self) -> None:
        self.v = views.master_view(loader.load(SAMPLE), "data/sample")

    def site(self, sid: str) -> dict:
        return next(s for s in self.v["sites"] if s["site_id"] == sid)

    def test_capacity_states_follow_lock_and_horizon(self) -> None:
        cmo = self.site("CMO-A")  # Lock 3개월, LT 2개월, 12개월 계획
        states = [c["state"] for c in cmo["cells"]]
        self.assertEqual(states[:3], ["locked"] * 3)
        self.assertEqual(states[3:10], ["open"] * 7)
        self.assertEqual(states[10:], ["beyond"] * 2)  # 11·12월 생산은 공급이 기간 밖

    def test_free_slots_explain_s1(self) -> None:
        self.assertEqual(self.site("CMO-A")["free_open"], 0)
        self.assertEqual(self.site("CMO-B")["free_open"], 0)
        self.assertEqual(self.site("INH")["free_open"], 30)
        sku = {k["sku_id"]: k for k in self.v["skus"]}
        self.assertEqual(sku["PB-US"]["licensed_sites"], ["CMO-A", "CMO-B"])
        self.assertEqual(sku["PB-US"]["addable_slots"], 0)  # S1에서 PB-US가 미충족인 이유
        self.assertEqual(sku["PA-US"]["addable_slots"], 30)

    def test_used_slots_match_base_plan(self) -> None:
        data = loader.load(SAMPLE)
        total = sum(c["used"] for s in self.v["sites"] for c in s["cells"])
        self.assertEqual(total, sum(1 for b in data.dp_batches if 1 <= b.prod_month <= data.cal.months))

    def test_summary_and_json_safe(self) -> None:
        s = self.v["summary"]
        self.assertEqual((s["skus"], s["sites"], s["l1_errors"]), (5, 3, 0))
        self.assertTrue(self.v["licenses_file"])
        json.dumps(self.v, allow_nan=False)  # 브라우저가 읽을 수 있는 JSON

    def test_without_license_file_every_site_is_listed(self) -> None:
        v = views.master_view(loader.load(sample_copy(self, drop=("site_licenses.csv",))), "x")
        self.assertFalse(v["licenses_file"])
        for k in v["skus"]:
            self.assertEqual(len(k["licensed_sites"]), 3)


class ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server, self.app = web.make_server(str(SAMPLE), port=0)  # 빈 포트 자동 선택
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def get(self, path: str):
        try:
            with urllib.request.urlopen(self.url + path, timeout=5) as r:
                return r.status, r.headers.get("Content-Type", ""), r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers.get("Content-Type", ""), e.read()

    def test_binds_to_localhost_only(self) -> None:
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_page_and_api(self) -> None:
        code, ctype, body = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", ctype)
        self.assertIn("/api/master", body.decode("utf-8"))
        code, ctype, body = self.get("/api/master?reload=1")
        self.assertEqual(code, 200)
        self.assertIn("application/json", ctype)
        self.assertEqual(json.loads(body)["summary"]["skus"], 5)

    def test_unknown_and_traversal_paths_are_404(self) -> None:
        for path in ("/nope", "/../README.md", "/web/index.html", "/%2e%2e/assumptions.csv"):
            self.assertEqual(self.get(path)[0], 404, path)

    def test_input_error_on_reload_is_reported_as_json(self) -> None:
        tmp = sample_copy(self)
        self.app.folder = str(tmp)  # 실행 중에 CSV가 깨진 경우
        (tmp / "products.csv").unlink()
        code, ctype, body = self.get("/api/master?reload=1")
        self.assertEqual(code, 422)
        self.assertIn("application/json", ctype)
        self.assertIn("products.csv", json.loads(body)["error"])

if __name__ == "__main__":
    unittest.main()
