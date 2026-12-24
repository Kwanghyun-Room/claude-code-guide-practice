"""로컬 웹 앱: 기준정보 화면 데이터와 서버."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request

from sop_planning import engine, loader, views, web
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


class LiveServer(unittest.TestCase):
    """샘플 데이터로 빈 포트에 서버를 띄운다 (테스트는 하위 클래스에)."""

    def setUp(self) -> None:
        self.server, self.app = web.make_server(str(SAMPLE), port=0)  # 빈 포트 자동 선택
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def get(self, path: str, headers: dict = None):
        return self.call(urllib.request.Request(self.url + path, headers=headers or {}))

    def post(self, path: str, body: object, ctype: str = "application/json"):
        raw = json.dumps(body).encode() if not isinstance(body, bytes) else body
        return self.call(urllib.request.Request(self.url + path, data=raw, headers={"Content-Type": ctype}, method="POST"))

    def call(self, req: urllib.request.Request):
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.headers.get("Content-Type", ""), r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers.get("Content-Type", ""), e.read()



class ServerTest(LiveServer):
    def test_other_hosts_are_refused(self) -> None:  # DNS 리바인딩 방지
        self.assertEqual(self.get("/api/master", {"Host": "evil.example"})[0], 403)
        self.assertEqual(self.get("/api/master", {"Host": "localhost:1234"})[0], 200)

    def test_scenario_options(self) -> None:
        code, _, body = self.get("/api/scenario/options")
        self.assertEqual(code, 200)
        d = json.loads(body)
        self.assertEqual([s["id"] for s in d["scenarios"]], ["S1", "S2", "S3", "S4"])
        self.assertIn("DS-004", [b["batch_id"] for b in d["ds_batches"]])
        self.assertEqual(next(s for s in d["sites"] if s["site_id"] == "INH")["first_open"], "2027-02")

    def test_scenario_run_matches_engine(self) -> None:
        levers = [{"type": "DEMAND", "target": "US", "from": "2027-04", "to": "2027-12", "value": 20},
                  {"type": "LICENSE", "target": "INH:PB-US", "from": "2027-04"}]
        code, _, body = self.post("/api/scenario/run", {"levers": levers, "ds_replan": True, "name": "웹"})
        self.assertEqual(code, 200)
        d = json.loads(body)
        kpi = {k["label"]: k for k in d["kpi"]}
        self.assertEqual(kpi["판매계획 충족률"]["scen"], "100.0%")  # = 샘플 S4
        self.assertTrue(any("신규 허가" in c["note"] for c in d["changes"]))
        self.assertIn("A12", [a["id"] for a in d["unconfirmed"]])
        self.assertIn("<svg", d["ds_charts_html"])

    def test_master_lever_without_demand_gets_a_note(self) -> None:
        code, _, body = self.post("/api/scenario/run", {"levers": [{"type": "CAPACITY", "target": "INH", "value": 1}]})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["notes"])

    def test_bad_scenario_requests(self) -> None:
        cases = [
            ({"levers": [{"type": "NOPE"}]}, 400),
            ({"levers": [{"type": "DEMAND", "target": "US"}]}, 400),  # 증감률 없음
            ({"levers": [{"type": "DEMAND", "target": "US", "value": 10, "from": "2027-13"}]}, 400),
            ({"levers": [{"type": "DS_REJECT", "target": "NOPE"}]}, 400),
            ({"levers": [{"type": "CAPACITY", "target": "INH", "value": 0}]}, 400),
            ({"levers": "x"}, 400),
            ([1, 2], 400),
        ]
        for body, want in cases:
            code, ctype, raw = self.post("/api/scenario/run", body)
            self.assertEqual(code, want, body)
            self.assertIn("error", json.loads(raw))
        self.assertEqual(self.post("/api/scenario/run", b"x=1", "application/x-www-form-urlencoded")[0], 415)
        self.assertEqual(self.post("/api/scenario/run", b"{bad", "application/json")[0], 400)
        self.assertEqual(self.post("/api/nope", {})[0], 404)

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


class CompareTest(LiveServer):
    def compare(self, body: object):
        code, _, raw = self.post("/api/scenario/compare", body)
        return code, json.loads(raw)

    def test_columns_follow_base_then_picked_order(self) -> None:
        code, d = self.compare({"ids": ["S1", "S4"]})
        self.assertEqual(code, 200)
        self.assertEqual([c["id"] for c in d["columns"]], ["BASE", "S1", "S4"])
        self.assertIn("US 판매계획 +20% (2027-04~12)", d["columns"][1]["conditions"])
        self.assertIn("INH PB-US 허가 취득 (2027-04 생산분부터)", d["columns"][2]["conditions"])

    def test_kpi_marks_match_engine(self) -> None:
        d = self.compare({"ids": ["S1", "S4"]})[1]
        base, s1, s4 = (engine.run_named(self.app.state()[0], sid, self.app.state()[1]) for sid in ("BASE", "S1", "S4"))
        fill = next(k for k in d["kpi"] if k["label"] == "판매계획 충족률")["cells"]
        self.assertEqual(fill[1]["cls"], "bad")            # S1은 Base보다 나쁘다
        self.assertTrue(fill[2].get("best"))                # S4가 둘 중 가장 좋다
        self.assertLess(s1.kpi["fill_rate"], base.kpi["fill_rate"])
        self.assertAlmostEqual(s4.kpi["fill_rate"], base.kpi["fill_rate"])
        first = next(k for k in d["kpi"] if k["label"] == "최초 미충족 월")["cells"]
        self.assertEqual([c["text"] for c in first], ["없음", "2027-06", "없음"])
        self.assertEqual(first[1]["cls"], "bad")            # Base에 없던 미충족이 생기면 나빠진 것
        self.assertTrue(first[2].get("best"))
        low = next(k for k in d["kpi"] if k["label"].startswith("DS 최저 재고"))["cells"]
        self.assertFalse(any(c.get("best") for c in low))  # 둘 다 Base보다 나쁘면 ★ 없음
        pb = next(r for r in d["skus"] if r["sku_id"] == "PB-US")["cells"]
        self.assertEqual([c["unmet"] for c in pb], [0, 13000, 0])

    def test_current_combo_and_sites(self) -> None:
        cur = {"levers": [{"type": "DS_REJECT", "target": "DS-004"}], "ds_replan": False}
        d = self.compare({"ids": ["S2"], "current": cur})[1]
        self.assertEqual([c["id"] for c in d["columns"]], ["BASE", "S2", "CURRENT"])
        self.assertIn("DS 회복 착수 안 함", d["columns"][2]["conditions"])
        cancelled = [sum(s["cells"][i]["cancelled"] for s in d["sites"]) for i in range(3)]
        self.assertEqual(cancelled, [0, 6, 6])  # S2와 같은 조건이면 같은 결과

    def test_bad_compare_requests(self) -> None:
        for body, word in [({"ids": []}, "하나 이상"), ({"ids": ["S9"]}, "S9"), ({"ids": "S1"}, "형식"),
                           ({"ids": ["S1"] * 3 + ["S2", "S3", "S4"], "current": {"levers": [{"type": "X"}]}}, ""),
                           ({"ids": [], "current": {"levers": [{"type": "DEMAND", "target": "US"}]}}, "")]:
            code, d = self.compare(body)
            self.assertEqual(code, 400, body)
            self.assertIn(word, d["error"])

    def test_more_than_eight_is_refused(self) -> None:
        app = self.app
        data, base, _ = app.state()
        items = [{"id": f"X{i}", "name": "x", "ds_replan": False, "levers": []} for i in range(9)]
        with self.assertRaisesRegex(ValueError, "8개"):
            views.compare_view(data, base, items)

    def test_report_download(self) -> None:
        code, ctype, body = self.get("/api/report?ids=S1,S4")
        self.assertEqual(code, 200)
        self.assertIn("text/html", ctype)
        html = body.decode("utf-8")
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("S4", html)
        code, ctype, body = self.get("/api/report?ids=")
        self.assertEqual((code, "application/json" in ctype), (400, True))
        self.assertEqual(self.get("/api/report?ids=S9")[0], 400)
        self.assertEqual(self.get("/api/report?ids=S1", {"Host": "evil.example"})[0], 403)

    def test_page_has_compare_tab(self) -> None:
        html = self.get("/")[2].decode("utf-8")
        self.assertIn('data-tab="compare"', html)
        self.assertIn("/api/scenario/compare", html)


if __name__ == "__main__":
    unittest.main()
