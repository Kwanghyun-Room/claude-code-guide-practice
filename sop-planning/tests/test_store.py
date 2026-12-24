"""시나리오 저장·삭제 (scenarios.csv, levers.csv)."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request

from sop_planning import engine, loader, store, web
from sop_planning.model import Lever
from test_engine import sample_copy


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = sample_copy(self)
        self.data = loader.load(self.dir)
        m = self.data.cal.idx
        self.levers = [Lever("X", "DEMAND", "US", m("2027-04"), m("2027-12"), 20.0),
                       Lever("X", "CAPACITY", "CMO-B", m("2027-05"), m("2027-08"), 1.0)]

    def save(self, sid: str = "S5", overwrite: bool = False, levers=None) -> None:
        store.save(self.dir, self.data.cal, sid, "증가 + CMO-B 증설", "메모", True, levers or self.levers, overwrite)

    def test_saved_scenario_runs_like_the_levers(self) -> None:
        self.save()
        data = loader.load(self.dir)
        self.assertEqual(data.scenarios["S5"].name, "증가 + CMO-B 증설")
        self.assertTrue(data.scenarios["S5"].ds_replan)
        saved = engine.run_named(data, "S5")
        direct = engine.run_scenario(data, self.levers, ds_replan=True)
        self.assertEqual(saved.kpi, direct.kpi)

    def test_other_rows_order_and_encoding_are_kept(self) -> None:
        before = (self.dir / "levers.csv").read_text(encoding="utf-8")
        bom_before = (self.dir / "scenarios.csv").read_bytes()[:3] == b"\xef\xbb\xbf"
        self.save()
        after = (self.dir / "levers.csv").read_text(encoding="utf-8")
        self.assertTrue(after.startswith(before.rstrip("\n")))  # 기존 행은 그대로, 새 행은 뒤에
        self.assertIn("S5,CAPACITY,CMO-B,2027-05,2027-08,1", after)
        self.assertEqual((self.dir / "scenarios.csv").read_bytes()[:3] == b"\xef\xbb\xbf", bom_before)
        self.assertEqual((self.dir / "levers.csv.bak").read_text(encoding="utf-8"), before)

    def test_existing_id_needs_overwrite_and_keeps_position(self) -> None:
        with self.assertRaises(store.Exists):
            self.save("S2")
        self.save("S2", overwrite=True, levers=[Lever("X", "DS_REJECT", "DS-005")])
        data = loader.load(self.dir)
        self.assertEqual(list(data.scenarios), ["S1", "S2", "S3", "S4"])
        s2 = [lv for lv in data.levers if lv.scenario_id == "S2"]
        self.assertEqual([(lv.lever_type, lv.target) for lv in s2], [("DS_REJECT", "DS-005")])
        ids = [lv.scenario_id for lv in data.levers]
        self.assertEqual(ids.index("S2"), 1)  # S1 다음 자리 그대로

    def test_delete(self) -> None:
        store.delete(self.dir, "S3")
        data = loader.load(self.dir)
        self.assertNotIn("S3", data.scenarios)
        self.assertFalse([lv for lv in data.levers if lv.scenario_id == "S3"])
        with self.assertRaises(store.StoreError):
            store.delete(self.dir, "S3")

    def test_invalid_input(self) -> None:
        for sid, name, levers in (("S 5", "x", self.levers), ("", "x", self.levers), ("BASE", "x", self.levers),
                                  ("S5", "", self.levers), ("S5", "x", [])):
            with self.assertRaises(store.StoreError, msg=(sid, name)):
                store.save(self.dir, self.data.cal, sid, name, "", False, levers)

    def test_next_id_and_missing_files(self) -> None:
        self.assertEqual(store.next_id(self.dir), "S5")
        (self.dir / "scenarios.csv").unlink()
        (self.dir / "levers.csv").unlink()
        self.assertEqual(store.next_id(self.dir), "S1")
        self.save("S1")
        data = loader.load(self.dir)
        self.assertEqual(list(data.scenarios), ["S1"])
        self.assertEqual((self.dir / "levers.csv").read_bytes()[:3], b"\xef\xbb\xbf")  # 새 파일은 Excel용 BOM


class SaveApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = sample_copy(self)
        self.server, _ = web.make_server(str(self.dir), port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def post(self, path: str, body: object):
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_save_conflict_overwrite_delete(self) -> None:
        body = {"id": "S5", "name": "웹 저장", "ds_replan": True,
                "levers": [{"type": "DEMAND", "target": "EU", "from": "2027-06", "value": 10}]}
        code, d = self.post("/api/scenario/save", body)
        self.assertEqual(code, 200)
        self.assertEqual(d["saved"], "S5")
        self.assertIn("S5", [s["id"] for s in d["options"]["scenarios"]])
        self.assertEqual(d["options"]["next_id"], "S6")
        self.assertEqual(self.post("/api/scenario/save", body)[0], 409)
        self.assertEqual(self.post("/api/scenario/save", {**body, "overwrite": True})[0], 200)
        code, d = self.post("/api/scenario/delete", {"id": "S5"})
        self.assertEqual(code, 200)
        self.assertNotIn("S5", [s["id"] for s in d["options"]["scenarios"]])

    def test_invalid_levers_are_not_written(self) -> None:
        before = (self.dir / "levers.csv").read_bytes()
        code, d = self.post("/api/scenario/save", {"id": "S5", "name": "x", "levers": [{"type": "DS_REJECT", "target": "NOPE"}]})
        self.assertEqual(code, 400)
        self.assertEqual((self.dir / "levers.csv").read_bytes(), before)
        self.assertFalse((self.dir / "levers.csv.bak").exists())
        self.assertEqual(self.post("/api/scenario/delete", {"id": "NOPE"})[0], 400)


if __name__ == "__main__":
    unittest.main()
