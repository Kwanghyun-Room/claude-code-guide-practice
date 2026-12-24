"""연동 2단계: 계획 작업본 → 할 일 제안 → 승인 / 수정 후 승인 / 반려 / 자동 해소, 알림 확인."""

from __future__ import annotations

import json
import sqlite3
import unittest

from sop_planning import dashboard, linking, loader, web, workspace
from sop_planning.workspace import WorkspaceError
from test_engine import sample_copy
from test_web import LiveServer

KG = {"op": "set", "entity": "products", "item": "PA", "field": "ds_kg_per_dp_batch", "value": "1.3"}


def demand_up(qty: int = 26000):
    return [{"op": "set", "entity": "demand", "item": f"PA-US|2027-{m:02d}", "field": "qty", "value": str(qty)}
            for m in range(5, 13)]


class ProposeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = sample_copy(self)
        self.conf = loader.load(self.dir)

    def test_no_change_no_tasks(self) -> None:
        self.assertEqual(linking.propose(self.conf, self.conf), [])

    def test_demand_up_proposes_dp_adds(self) -> None:
        workspace.apply(self.dir, "SUPPLY", workspace.parse_changes(demand_up()))
        props = linking.propose(loader.load(self.dir, workspace.rows(self.dir)), self.conf)
        adds = [p for p in props if p["kind"] == "dp_add"]
        self.assertTrue(adds)
        self.assertTrue(all(p["role"] == "DP" and p["proposal"]["row"]["sku_id"] == "PA-US" for p in adds))
        self.assertEqual(len({p["sig"] for p in props}), len(props))  # 같은 제안 식별자가 겹치지 않는다

    def test_more_ds_per_batch_chains_to_ds_dp_supply(self) -> None:
        workspace.apply(self.dir, "DP", workspace.parse_changes([KG]))
        props = linking.propose(loader.load(self.dir, workspace.rows(self.dir)), self.conf)
        kinds = {(p["role"], p["kind"]) for p in props}
        self.assertIn(("DS", "ds_add"), kinds)
        self.assertIn(("DP", "dp_cancel"), kinds)
        self.assertIn(("SUPPLY", "supply_gap"), kinds)

    def test_add_blocked_by_ds_becomes_supply_risk(self) -> None:
        ch = [{"op": "set", "entity": "demand", "item": f"PA-US|2027-{m:02d}", "field": "qty", "value": "24000"}
              for m in range(7, 13)] + [dict(KG, value="1.25")]
        workspace.apply(self.dir, "SUPPLY", workspace.parse_changes(ch[:-1]))
        workspace.apply(self.dir, "DP", workspace.parse_changes(ch[-1:]))
        props = linking.propose(loader.load(self.dir, workspace.rows(self.dir)), self.conf)
        risk = [p for p in props if p["kind"] == "supply_risk"]
        self.assertEqual([p["role"] for p in risk], ["SUPPLY"])
        self.assertIn("DS 부족", risk[0]["title"])
        self.assertIsNone(risk[0]["proposal"])

    def test_modify_keeps_what_is_made(self) -> None:
        pr = {"op": "add", "entity": "planned_dp", "row": {"sku_id": "PA-US", "site_id": "INH", "prod_month": "2027-05"}}
        out = linking.apply_row(pr, {"sku_id": "PB-US", "prod_month": "2027-04"})
        self.assertEqual(out["row"], {"sku_id": "PA-US", "site_id": "INH", "prod_month": "2027-04"})
        self.assertEqual(pr["row"]["prod_month"], "2027-05")  # 원본은 그대로


class TaskFlowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = str(sample_copy(self))
        self.app = web.App(self.dir)
        self.app.master()

    def open_tasks(self, role=None):
        return workspace.tasks(self.dir, role, open_only=True)

    def test_save_opens_tasks_for_other_roles(self) -> None:
        out = self.app.master_save({"role": "SUPPLY", "changes": demand_up(), "reason": "미국 상향"})
        self.assertGreater(out["new_tasks"].get("DP", 0), 0)
        self.assertTrue(self.open_tasks("DP"))

    def test_approve_adds_plan_row_and_resyncs(self) -> None:
        self.app.master_save({"role": "SUPPLY", "changes": demand_up()})
        before = len(self.open_tasks("DP"))
        t = self.open_tasks("DP")[-1]
        with self.assertRaisesRegex(WorkspaceError, "DP 담당의 일"):
            self.app.task_approve({"role": "DS", "id": t["id"]})
        out = self.app.task_approve({"role": "DP", "id": t["id"]})
        self.assertEqual(out["status"], "approved")
        rows = workspace.rows(self.dir)["planned_dp"]
        added = [r for r in rows if r["batch_id"].startswith("DP-W")]
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["prod_month"], t["proposal"]["row"]["prod_month"])
        self.assertEqual(workspace.task(self.dir, t["id"])["status"], "approved")
        self.assertEqual(len(self.open_tasks("DP")), before - 1)  # 반영된 제안은 다시 열리지 않는다
        with self.assertRaisesRegex(WorkspaceError, "이미 처리"):
            self.app.task_approve({"role": "DP", "id": t["id"]})
        self.assertIn("DP-W001", self.app.dashboard()["log"][0]["text"])

    def test_modify_then_approve(self) -> None:
        self.app.master_save({"role": "SUPPLY", "changes": demand_up()})
        t = self.open_tasks("DP")[-1]
        out = self.app.task_approve({"role": "DP", "id": t["id"], "row": {"units": "9000"}, "reason": "소량 배치"})
        self.assertEqual(out["status"], "modified")
        row = next(r for r in workspace.rows(self.dir)["planned_dp"] if r["batch_id"] == "DP-W001")
        self.assertEqual(row["units"], "9000")
        self.assertEqual(workspace.task(self.dir, t["id"])["note"], "소량 배치")

    def test_bad_modify_is_refused_and_task_stays_open(self) -> None:
        self.app.master_save({"role": "SUPPLY", "changes": demand_up()})
        t = self.open_tasks("DP")[-1]
        with self.assertRaises(WorkspaceError):
            self.app.task_approve({"role": "DP", "id": t["id"], "row": {"site_id": "NOPE"}})
        self.assertEqual(workspace.task(self.dir, t["id"])["status"], "open")

    def test_ds_approve_and_dp_reject_escalates(self) -> None:
        self.app.master_save({"role": "DP", "changes": [KG]})
        ds = self.open_tasks("DS")[0]
        self.app.task_approve({"role": "DS", "id": ds["id"]})
        self.assertTrue(any(r["batch_id"] == "DS-W001" for r in workspace.rows(self.dir)["planned_ds"]))
        dp = self.open_tasks("DP")[0]
        with self.assertRaisesRegex(WorkspaceError, "사유"):
            self.app.task_reject({"role": "DP", "id": dp["id"], "reason": "  "})
        out = self.app.task_reject({"role": "DP", "id": dp["id"], "reason": "CMO 계약상 취소 불가"})
        self.assertEqual(out["new_tasks"]["SUPPLY"], 1)
        esc = [t for t in self.open_tasks("SUPPLY") if t["kind"] == "escalation"]
        self.assertEqual(len(esc), 1)
        self.assertIn("CMO 계약상 취소 불가", esc[0]["detail"])
        self.app.sync_tasks()  # 반려한 제안은 다시 올라오지 않고, 조정 요청은 자동 해소되지 않는다
        self.assertFalse(self.open_tasks("DP"))
        self.assertEqual(len([t for t in self.open_tasks("SUPPLY") if t["kind"] == "escalation"]), 1)
        out = self.app.task_approve({"role": "SUPPLY", "id": esc[0]["id"]})
        self.assertEqual(out["status"], "noted")

    def test_supply_gap_noted_does_not_reopen(self) -> None:
        self.app.master_save({"role": "DP", "changes": [KG]})
        gap = next(t for t in self.open_tasks("SUPPLY") if t["kind"] == "supply_gap")
        self.assertEqual(self.app.task_approve({"role": "SUPPLY", "id": gap["id"]})["status"], "noted")
        self.app.sync_tasks()
        self.assertFalse([t for t in self.open_tasks("SUPPLY") if t["kind"] == "supply_gap"])

    def test_reset_and_confirm_resolve_open_tasks(self) -> None:
        self.app.master_save({"role": "DP", "changes": [KG]})
        self.assertTrue(self.open_tasks())
        self.app.master_reset({"role": "SUPPLY"})
        self.assertFalse(self.open_tasks())
        self.assertTrue(all(t["status"] == "resolved" for t in workspace.tasks(self.dir)))
        self.app.master_save({"role": "DP", "changes": [KG]})
        self.assertTrue(self.open_tasks())
        written = self.app.master_confirm({"role": "SUPPLY"})["written"]
        self.assertIn("products.csv", written)
        self.assertFalse(self.open_tasks())  # 새 확정본이 기준 → 남은 제안 없음

    def test_plan_edit_writes_plan_csv_on_confirm(self) -> None:
        self.app.master_save({"role": "SUPPLY", "changes": demand_up(21000)})
        t = self.open_tasks("DP")[-1]
        self.app.task_approve({"role": "DP", "id": t["id"]})
        written = self.app.master_confirm({"role": "SUPPLY"})["written"]
        self.assertEqual(set(written), {"demand.csv", "planned_dp_batches.csv"})
        conf = loader.load(self.dir)
        self.assertTrue(any(b.batch_id == "DP-W001" for b in conf.dp_batches))
        self.assertEqual(conf.demand["PA-US"][conf.cal.idx("2027-08")], 21000)

    def test_acks_hide_inbound(self) -> None:
        self.app.master_save({"role": "DP", "changes": [KG]})
        ds = next(r for r in self.app.dashboard()["roles"] if r["role"] == "DS")
        self.assertEqual(ds["inbound_count"], 1)
        self.assertEqual(ds["task_count"], 1)
        d = self.app.acknowledge({"role": "DS", "ids": ds["inbound_ids"]})
        ds = next(r for r in d["roles"] if r["role"] == "DS")
        self.assertEqual(ds["inbound_count"], 0)
        dp_view = next(r for r in d["roles"] if r["role"] == "SUPPLY")
        self.assertEqual(dp_view["inbound_count"], 0)  # 단위 기준값은 공급기획 영향 없음 (확인은 역할별)
        with self.assertRaises(WorkspaceError):
            self.app.acknowledge({"role": "DS", "ids": []})

    def test_old_workspace_without_plan_tables_is_migrated(self) -> None:
        self.app.master_save({"role": "DP", "changes": [KG]})
        with sqlite3.connect(workspace.db_path(self.dir)) as conn:
            for t in ("demand", "planned_dp", "planned_ds", "tasks", "acks"):
                conn.execute(f'DROP TABLE "{t}"')
        conn.close()
        rows = workspace.rows(self.dir)
        self.assertEqual(len(rows["planned_dp"]), 82)
        self.assertEqual(len(rows["demand"]), 60)
        self.assertEqual(workspace.tasks(self.dir), [])
        self.assertEqual(loader.load(self.dir, rows).products["PA"].ds_kg_per_dp_batch, 1.3)


class TaskApiTest(LiveServer):
    def setUp(self) -> None:
        super().setUp()
        self.app.folder = str(sample_copy(self))
        self.app.state(reload=True)

    def test_task_endpoints(self) -> None:
        self.assertEqual(json.loads(self.get("/api/tasks?role=DP")[2])["tasks"], [])
        self.post("/api/masterdata/save", {"role": "DP", "changes": [KG]})
        d = json.loads(self.get("/api/tasks?role=DS")[2])
        self.assertEqual(d["counts"], {"SUPPLY": 1, "DP": 1, "DS": 1})
        self.assertIn("planned_ds", d["spec"])
        tid = d["tasks"][0]["id"]
        self.assertEqual(self.post("/api/tasks/reject", {"role": "DS", "id": tid})[0], 400)
        code, _, raw = self.post("/api/tasks/approve", {"role": "DS", "id": tid, "row": {"kg": "14"}})
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)["status"], "modified")
        all_ = json.loads(self.get("/api/tasks?all=1")[2])["tasks"]
        self.assertEqual({t["status"] for t in all_} >= {"open", "modified"}, True)
        code, _, raw = self.post("/api/acks", {"role": "DS", "ids": [1]})
        self.assertEqual(code, 200, raw)
        self.assertIn("roles", json.loads(raw))

    def test_page_has_task_and_plan_tabs(self) -> None:
        html = self.get("/")[2].decode("utf-8")
        for tab in ("tasks", "plan"):
            self.assertIn(f'data-tab="{tab}"', html)


if __name__ == "__main__":
    unittest.main()
