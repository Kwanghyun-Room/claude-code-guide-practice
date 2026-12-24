"""기본정보 작업본(SQLite), 역할별 권한, 확정본 반영, 대시보드, 실시간 알림."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.request

from sop_planning import dashboard, loader, web, workspace
from sop_planning.workspace import Change, WorkspaceError
from test_engine import sample_copy
from test_web import LiveServer


def set_(entity, item, field, value):
    return Change("set", entity, item, field, str(value))


class WorkspaceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = sample_copy(self)

    def test_no_db_until_first_change(self) -> None:
        self.assertIsNone(workspace.rows(self.dir))
        workspace.apply(self.dir, "DP", [set_("dp_sites", "CMO-B", "slots", 4)], dry_run=True)
        self.assertFalse(workspace.exists(self.dir))  # 미리 보기는 작업본을 만들지 않는다
        done, _ = workspace.apply(self.dir, "DP", [set_("dp_sites", "CMO-B", "slots", 4)], "증설")
        self.assertEqual(done, [{"entity": "dp_sites", "item": "CMO-B", "field": "slots", "old": "3", "new": "4"}])
        self.assertTrue(workspace.exists(self.dir))
        self.assertEqual(loader.load(self.dir, workspace.rows(self.dir)).sites["CMO-B"].slots, 4)
        self.assertEqual(loader.load(self.dir).sites["CMO-B"].slots, 3)  # 확정본(CSV)은 그대로

    def test_field_ownership(self) -> None:
        with self.assertRaisesRegex(WorkspaceError, "DP 담당"):
            workspace.apply(self.dir, "DS", [set_("products", "PA", "ds_kg_per_dp_batch", 1.2)])
        with self.assertRaisesRegex(WorkspaceError, "DS 담당"):
            workspace.apply(self.dir, "DP", [set_("products", "PA", "ds_batch_kg", 10)])
        with self.assertRaisesRegex(WorkspaceError, "공급기획"):
            workspace.apply(self.dir, "DP", [Change("delete", "skus", "PA-ROW")])
        with self.assertRaisesRegex(WorkspaceError, "역할"):
            workspace.apply(self.dir, "", [set_("dp_sites", "CMO-B", "slots", 4)])
        with self.assertRaisesRegex(WorkspaceError, "키"):
            workspace.apply(self.dir, "DP", [set_("dp_sites", "CMO-B", "site_id", "X")])
        workspace.apply(self.dir, "DS", [set_("products", "PA", "ds_batch_kg", 10)])
        workspace.apply(self.dir, "SUPPLY", [set_("products", "PA", "dp_ss_months", 1)])

    def test_values_are_checked_and_normalised(self) -> None:
        for ch, word in [(set_("dp_sites", "CMO-B", "slots", -1), "0 이상"), (set_("dp_sites", "CMO-B", "slots", 1.5), "정수"),
                         (set_("products", "PA", "ds_kg_per_dp_batch", 0), "초과"), (set_("dp_sites", "CMO-B", "type", "X"), "CMO/INH"),
                         (set_("dp_sites", "CMO-B", "slots", "abc"), "숫자"), (set_("dp_sites", "ZZ", "slots", 1), "없습니다")]:
            with self.assertRaisesRegex(WorkspaceError, word):
                workspace.apply(self.dir, "DP", [ch])
        self.assertFalse(workspace.exists(self.dir))  # 실패하면 작업본도 안 남는다
        done, _ = workspace.apply(self.dir, "DP", [set_("dp_sites", "CMO-B", "slots", "4.0"), set_("dp_sites", "CMO-A", "slots", "4")])
        self.assertEqual([d["new"] for d in done], ["4"])  # 같은 값은 기록하지 않는다

    def test_check_failure_rolls_back(self) -> None:
        def boom(rows):
            raise WorkspaceError("막힘")
        workspace.apply(self.dir, "DP", [set_("dp_sites", "CMO-B", "slots", 4)])
        with self.assertRaisesRegex(WorkspaceError, "막힘"):
            workspace.apply(self.dir, "DP", [set_("dp_sites", "CMO-B", "slots", 5)], check=boom)
        self.assertEqual(loader.load(self.dir, workspace.rows(self.dir)).sites["CMO-B"].slots, 4)
        self.assertEqual(len(workspace.log(self.dir)), 1)

    def test_licenses_add_delete_and_missing_file(self) -> None:
        workspace.apply(self.dir, "SUPPLY", [Change("add", "site_licenses", row={"site_id": "INH", "product_id": "PB", "region": "US"})])
        data = loader.load(self.dir, workspace.rows(self.dir))
        self.assertTrue(data.licensed("INH", "PB-US"))
        with self.assertRaisesRegex(WorkspaceError, "이미"):
            workspace.apply(self.dir, "SUPPLY", [Change("add", "site_licenses", row={"site_id": "INH", "product_id": "PB", "region": "US"})])
        workspace.apply(self.dir, "SUPPLY", [Change("delete", "site_licenses", "INH|PB|US")])
        self.assertFalse(loader.load(self.dir, workspace.rows(self.dir)).licensed("INH", "PB-US"))

        other = sample_copy(self, drop=("site_licenses.csv",))
        workspace.apply(other, "DP", [set_("dp_sites", "CMO-B", "slots", 4)])
        self.assertIsNone(loader.load(other, workspace.rows(other)).licenses)  # 허가 파일이 없으면 계속 '모두 허가'

    def test_diff_confirm_and_reset(self) -> None:
        workspace.apply(self.dir, "DP", [set_("dp_sites", "CMO-B", "slots", 4)])
        workspace.apply(self.dir, "SUPPLY", [Change("add", "skus", row={"sku_id": "PB-ROW", "product_id": "PB", "region": "ROW", "grade": "B"})])
        d = workspace.diff(self.dir)
        self.assertEqual({(x["entity"], x["item"], x["field"]) for x in d},
                         {("dp_sites", "CMO-B", "slots"), ("skus", "PB-ROW", "")})
        with self.assertRaisesRegex(WorkspaceError, "공급기획"):
            workspace.confirm(self.dir, "DP")
        header = (self.dir / "dp_sites.csv").read_text(encoding="utf-8-sig").splitlines()[0]
        written = workspace.confirm(self.dir, "SUPPLY", "12월 S&OP 합의")
        self.assertEqual(set(written), {"dp_sites.csv", "skus.csv"})
        self.assertEqual(workspace.diff(self.dir), [])
        self.assertEqual((self.dir / "dp_sites.csv").read_text(encoding="utf-8-sig").splitlines()[0], header)
        self.assertTrue((self.dir / "dp_sites.csv.bak").exists())
        self.assertEqual(loader.load(self.dir).sites["CMO-B"].slots, 4)
        self.assertIn("PB-ROW", loader.load(self.dir).skus)

        workspace.apply(self.dir, "DP", [set_("dp_sites", "CMO-A", "slots", 2)])
        workspace.reset(self.dir, "SUPPLY")
        self.assertEqual(workspace.diff(self.dir), [])
        self.assertEqual([x["action"] for x in workspace.log(self.dir)], ["reset", "set", "confirm", "add", "set"])
        self.assertEqual(workspace.describe(workspace.log(self.dir)[1]), "DP Site CMO-A 월 슬롯 4 → 2 배치")

    def test_reason_and_change_limits(self) -> None:
        with self.assertRaisesRegex(WorkspaceError, "사유"):
            workspace.apply(self.dir, "DP", [set_("dp_sites", "CMO-B", "slots", 4)], "x" * 201)
        for bad in ([], "x", [{"op": "move", "entity": "skus"}], [{"op": "set", "entity": "nope"}], [1]):
            with self.assertRaises(WorkspaceError):
                workspace.parse_changes(bad)


class AppMasterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = sample_copy(self)
        self.app = web.App(str(self.dir))

    def save(self, role, changes, reason=""):
        return self.app.master_save({"role": role, "changes": changes, "reason": reason})

    def test_shortage_is_saved_and_routed_to_ds(self) -> None:
        r = self.save("DP", [{"op": "set", "entity": "products", "item": "PA", "field": "ds_kg_per_dp_batch", "value": "1.3"}], "공정 변경")
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["affects"][0]["roles"], ["DS 담당"])
        neg = next(k for k in r["impact"]["kpi"] if k["label"].startswith("DS 음수"))
        self.assertTrue(neg["worse"])
        d = self.app.dashboard()
        ds = next(x for x in d["roles"] if x["role"] == "DS")
        self.assertGreater(len(ds["findings"]), 0)
        self.assertEqual(ds["inbound_count"], 1)
        self.assertEqual(self.app._events[-1][1]["affects"], ["DS 담당"])
        self.assertEqual(d["log"][0]["reason"], "공정 변경")

    def test_plan_references_block_delete(self) -> None:
        for role, ch, word in [("DP", {"op": "delete", "entity": "dp_sites", "item": "CMO-A"}, "DP 계획"),
                               ("SUPPLY", {"op": "delete", "entity": "products", "item": "PA"}, "SKU"),
                               ("SUPPLY", {"op": "delete", "entity": "skus", "item": "PA-US"}, "판매계획"),
                               ("DS", {"op": "delete", "entity": "ds_lines", "item": "DS-L1"}, "DS 계획")]:
            with self.assertRaisesRegex(WorkspaceError, word):
                self.save(role, [ch])

    def test_missing_reference_blocks_save(self) -> None:
        with self.assertRaisesRegex(WorkspaceError, "제품 PZ가 제품 기본정보에 없습니다"):
            self.save("SUPPLY", [{"op": "add", "entity": "skus", "row": {"sku_id": "PZ-US", "product_id": "PZ", "region": "US", "grade": "A"}}])
        with self.assertRaisesRegex(WorkspaceError, "Site ZZ"):
            self.save("SUPPLY", [{"op": "add", "entity": "site_licenses", "row": {"site_id": "ZZ", "product_id": "*", "region": "US"}}])
        self.assertFalse(workspace.exists(self.dir))

    def test_preview_does_not_write(self) -> None:
        r = self.app.master_preview({"role": "DP", "changes": [{"op": "set", "entity": "dp_sites", "item": "CMO-B", "field": "slots", "value": "2"}]})
        self.assertTrue(any("슬롯 2" in f["message"] for f in r["impact"]["added"]))
        self.assertFalse(workspace.exists(self.dir))
        self.assertEqual(self.app._seq, 0)

    def test_dashboard_is_json_safe(self) -> None:
        json.dumps(self.app.dashboard(), allow_nan=False)
        json.dumps(self.app.master_data(), allow_nan=False)


class MasterApiTest(LiveServer):
    def setUp(self) -> None:
        super().setUp()
        self.app.folder = str(sample_copy(self))
        self.app.state(reload=True)

    def test_dashboard_and_masterdata(self) -> None:
        code, _, raw = self.get("/api/dashboard")
        d = json.loads(raw)
        self.assertEqual(code, 200)
        self.assertEqual([r["role"] for r in d["roles"]], ["SUPPLY", "DP", "DS"])
        self.assertEqual(len(d["balance"]), 5)
        code, _, raw = self.get("/api/masterdata")
        m = json.loads(raw)
        self.assertEqual([e["name"] for e in m["spec"]], workspace.ORDER)
        self.assertFalse(m["workspace"]["exists"])

    def test_save_confirm_reset_over_http(self) -> None:
        body = {"role": "DP", "changes": [{"op": "set", "entity": "dp_sites", "item": "CMO-B", "field": "slots", "value": "4"}]}
        self.assertEqual(self.post("/api/masterdata/save", {**body, "role": "DS"})[0], 400)
        code, _, raw = self.post("/api/masterdata/save", body)
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)["view"]["diff"][0]["work"], "4")
        self.assertEqual(self.post("/api/masterdata/confirm", {"role": "DP"})[0], 400)
        self.assertEqual(self.post("/api/masterdata/confirm", {"role": "SUPPLY"})[0], 200)
        self.assertEqual(self.post("/api/masterdata/reset", {"role": "SUPPLY"})[0], 200)
        self.assertEqual(json.loads(self.get("/api/dashboard")[2])["workspace"]["diff"], 0)

    def test_events_stream_delivers_changes(self) -> None:
        got = []
        ready = threading.Event()

        def listen():
            with urllib.request.urlopen(self.url + "/api/events", timeout=10) as r:
                for line in r:
                    ready.set()
                    if line.startswith(b"data: "):
                        got.append(json.loads(line[6:]))
                        return

        t = threading.Thread(target=listen, daemon=True)
        t.start()
        self.assertTrue(ready.wait(5))
        self.post("/api/masterdata/save", {"role": "DP", "reason": "증설", "changes": [
            {"op": "set", "entity": "dp_sites", "item": "CMO-B", "field": "slots", "value": "4"}]})
        t.join(10)
        self.assertEqual(got[0]["role"], "DP")
        self.assertIn("CMO-B", got[0]["text"])
        self.assertEqual(got[0]["affects"], ["공급기획"])

    def test_page_has_new_tabs(self) -> None:
        html = self.get("/")[2].decode("utf-8")
        for tab in ("dashboard", "masterdata", "master"):
            self.assertIn(f'data-tab="{tab}"', html)
        self.assertIn("EventSource", html)


class FindingRoleTest(unittest.TestCase):
    def test_every_l1_code_has_a_role(self) -> None:
        import re
        from pathlib import Path
        src = (Path(__file__).resolve().parent.parent / "sop_planning" / "checks.py").read_text(encoding="utf-8")
        codes = set(re.findall(r'Finding\("(?:error|warn)", "(\w+)"', src))
        self.assertTrue(codes)
        self.assertEqual(codes - set(dashboard.FINDING_ROLE), set())


if __name__ == "__main__":
    unittest.main()
