"""python3 -m unittest discover -s tests (sop-planning 폴더에서 실행)"""

from __future__ import annotations

import csv
import io
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from sop_planning import checks, cli, engine, loader, report
from sop_planning.model import Calendar, Lever

SAMPLE = Path(__file__).resolve().parent.parent / "data" / "sample"


def sample_copy(test: unittest.TestCase, drop: tuple = ()) -> Path:
    """샘플 CSV를 임시 폴더로 복사한다. drop에 적은 파일은 빼고."""
    tmp = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, tmp)
    for f in SAMPLE.glob("*.csv"):
        if f.name not in drop:
            shutil.copy(f, tmp / f.name)
    return tmp


class CalendarTest(unittest.TestCase):
    def test_round_trip_including_months_before_start(self) -> None:
        cal = Calendar("2027-01", 12)
        self.assertEqual(cal.idx("2027-01"), 1)
        self.assertEqual(cal.idx("2026-11"), -1)
        self.assertEqual(cal.idx("2028-01"), 13)
        for i in range(-5, 20):
            self.assertEqual(cal.idx(cal.label(i)), i)

    def test_invalid_month_is_rejected(self) -> None:
        cal = Calendar("2027-01", 12)
        for bad in ("2027-13", "2027-00"):
            with self.assertRaises(ValueError):
                cal.idx(bad)


class LoaderTest(unittest.TestCase):
    def test_blank_columns_are_derived_from_master(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        for f in SAMPLE.glob("*.csv"):
            shutil.copy(f, tmp / f.name)
        (tmp / "planned_dp_batches.csv").write_text(
            "batch_id,sku_id,site_id,prod_month,supply_month,units,ds_kg\n"
            "X1,PB-US,INH,2027-03,,,\n",
            encoding="utf-8",
        )
        (tmp / "planned_ds_batches.csv").write_text(
            "batch_id,product_id,line_id,start_month,approve_month,kg\n"
            "Y1,PA,DS-L1,2027-02,,\n",
            encoding="utf-8",
        )
        d = loader.load(tmp)
        b = d.dp_batches[0]
        self.assertEqual((b.prod_month, b.supply_month, b.ds_month), (3, 4, 3))
        self.assertEqual((b.units, b.ds_kg), (5000, 2.0))
        y = d.ds_batches[0]
        self.assertEqual((y.approve_month, y.kg), (5, 12.0))

    def test_missing_file_is_reported(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        shutil.copy(SAMPLE / "demand.csv", tmp / "demand.csv")
        with self.assertRaises(loader.InputError):
            loader.load(tmp)


class BaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.data = loader.load(SAMPLE)
        self.base = engine.run_base(self.data)

    def test_ledgers_balance(self) -> None:
        for r in self.base.sku_rows:
            self.assertAlmostEqual(r.begin + r.receipt - r.rtf, r.end)
            self.assertGreaterEqual(r.end, 0)
        for r in self.base.ds_rows:
            self.assertAlmostEqual(r.begin + r.approved - r.consumed, r.end)

    def test_l1_passes_on_sample(self) -> None:
        self.assertEqual(checks.l1_check(self.data, self.base), [])

    def test_l1_flags_negative_base_ds(self) -> None:
        self.data.ds_stock["PA"] = -20
        found = checks.l1_check(self.data, engine.run_base(self.data))
        self.assertIn("ds_negative", {f.code for f in found})

    def test_l2_passes_and_detects_difference(self) -> None:
        cells, diffs = checks.l2_validate(self.data, self.base, SAMPLE / "expected_base.csv")
        self.assertGreater(cells, 0)
        self.assertEqual(diffs, [])

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        with (SAMPLE / "expected_base.csv").open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        rows[0]["end"] = str(float(rows[0]["end"]) + 1000)
        with (tmp / "e.csv").open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        _, diffs = checks.l2_validate(self.data, self.base, tmp / "e.csv")
        self.assertEqual(len(diffs), 1)
        self.assertAlmostEqual(diffs[0].gap or 0, -1000)


class DSRejectTest(unittest.TestCase):
    def setUp(self) -> None:
        self.data = loader.load(SAMPLE)
        self.base = engine.run_base(self.data)

    def run_reject(self, batch: str, replan: bool) -> engine.Result:
        return engine.run_scenario(
            self.data, [Lever("T", "DS_REJECT", batch)], ds_replan=replan, base=self.base
        )

    def test_rejection_propagates_to_cancellations_and_unmet(self) -> None:
        r = self.run_reject("DS-004", replan=False)
        self.assertEqual([d.status for d in r.ds_batches if d.batch_id == "DS-004"], ["rejected"])
        self.assertGreater(r.kpi["dp_cancelled"], 0)
        self.assertLess(r.kpi["fill_rate"], 1.0)
        self.assertEqual(r.kpi["ds_negative_months"], 0)
        # 미승인을 아는 2027-04보다 먼저 투입한 배치는 취소하지 않는다
        known = self.data.cal.idx("2027-04")
        for b in r.dp_batches:
            if b.status == "cancelled":
                self.assertGreaterEqual(b.ds_month, known)
                self.assertEqual(self.data.skus[b.sku_id].product_id, "PA")

    def test_grade_b_is_cancelled_before_grade_a_in_the_same_month(self) -> None:
        r = self.run_reject("DS-004", replan=False)
        by_month: dict = {}
        for b in r.dp_batches:
            if b.status == "cancelled":
                by_month.setdefault(b.ds_month, []).append(self.data.skus[b.sku_id].grade)
        for m, grades in by_month.items():
            has_b_left = any(
                x.status != "cancelled" and x.ds_month == m and self.data.skus[x.sku_id].grade == "B"
                for x in r.dp_batches
                if self.data.skus[x.sku_id].product_id == "PA"
            )
            if "A" in grades:
                self.assertFalse(has_b_left, f"{m}월에 등급 B를 남기고 A를 취소함")

    def test_input_plan_is_not_mutated(self) -> None:
        self.run_reject("DS-004", replan=True)
        self.assertTrue(all(d.status == "planned" for d in self.data.ds_batches))
        self.assertTrue(all(b.status == "planned" for b in self.data.dp_batches))

    def test_replan_never_starts_before_rejection_is_known(self) -> None:
        r = engine.run_named(self.data, "S3", self.base)
        known = self.data.cal.idx("2027-04")
        pa_added = [d for d in r.ds_batches if d.status == "added" and d.product_id == "PA"]
        self.assertTrue(pa_added)
        for d in pa_added:
            self.assertGreaterEqual(d.start_month, known)

    def test_batches_dosed_before_rejection_is_known_are_never_cancelled(self) -> None:
        known = self.data.cal.idx("2027-04")  # DS-004 승인 예정월
        for folder in (SAMPLE, sample_copy(self, drop=("site_licenses.csv",))):
            data = loader.load(folder)
            r = engine.run_named(data, "S3")
            cancelled = [b for b in r.dp_batches if b.status == "cancelled"]
            self.assertTrue(cancelled)
            for b in cancelled:  # 시나리오 추가분도 예외 없음
                self.assertGreaterEqual(b.ds_month, known, b)

    def test_unknown_batch_is_an_error(self) -> None:
        with self.assertRaises(ValueError):
            self.run_reject("NOPE", replan=False)


class DemandTest(unittest.TestCase):
    def setUp(self) -> None:
        self.data = loader.load(SAMPLE)
        self.base = engine.run_base(self.data)
        self.r = engine.run_named(self.data, "S1", self.base)

    def test_only_targeted_skus_change(self) -> None:
        for sku_id, s in self.data.skus.items():
            changed = self.r.demand[sku_id] != self.data.demand[sku_id]
            self.assertEqual(changed, s.region == "US", sku_id)
        self.assertEqual(self.r.demand["PA-US"][self.data.cal.idx("2027-04")], 24000)
        self.assertEqual(self.r.demand["PA-US"][self.data.cal.idx("2027-03")], 20000)
        for b in self.r.dp_batches:
            if b.status == "added":
                self.assertEqual(self.data.skus[b.sku_id].region, "US")

    def test_added_batches_respect_lock_and_slots(self) -> None:
        used: dict = {}
        for b in self.r.dp_batches:
            if b.status != "cancelled":
                used[(b.site_id, b.prod_month)] = used.get((b.site_id, b.prod_month), 0) + 1
            if b.status == "added":
                self.assertGreater(b.prod_month, self.data.sites[b.site_id].lock_months)
        for (sid, m), n in used.items():
            if m >= 1:
                self.assertLessEqual(n, self.data.sites[sid].slots, (sid, m))

    def test_increase_is_absorbed_when_every_site_is_licensed(self) -> None:
        data = loader.load(sample_copy(self, drop=("site_licenses.csv",)))
        r = engine.run_named(data, "S1")
        self.assertGreater(r.kpi["dp_added"], 0)
        self.assertEqual(r.kpi["unmet_units"], 0)
        self.assertEqual(r.kpi["ds_negative_months"], 0)

    def test_without_ds_replan_some_added_batches_are_cancelled(self) -> None:
        data = loader.load(sample_copy(self, drop=("site_licenses.csv",)))
        lv = [x for x in data.levers if x.scenario_id == "S1"]
        r = engine.run_scenario(data, lv, ds_replan=False)
        cancelled = [b for b in r.dp_batches if b.status == "cancelled"]
        self.assertTrue(cancelled)
        self.assertTrue(all(b.batch_id.startswith("ADD-DP-") for b in cancelled))


class LicenseTest(unittest.TestCase):
    """A12: site_licenses.csv에 없는 Site × 제품 × 권역에는 추가 배정하지 않는다."""

    def write_licenses(self, folder: Path, body: str) -> None:
        (folder / "site_licenses.csv").write_text("site_id,product_id,region\n" + body, encoding="utf-8")

    def test_missing_file_means_every_site_is_licensed(self) -> None:
        data = loader.load(sample_copy(self, drop=("site_licenses.csv",)))
        self.assertIsNone(data.licenses)
        self.assertTrue(all(data.licensed(s, k) for s in data.sites for k in data.skus))

    def test_wildcards(self) -> None:
        data = loader.load(SAMPLE)
        self.assertTrue(data.licensed("CMO-B", "PB-US"))  # CMO-B,*,*
        self.assertTrue(data.licensed("INH", "PA-US"))  # INH,PA,*
        self.assertTrue(data.licensed("INH", "PB-EU"))
        self.assertFalse(data.licensed("INH", "PB-US"))
        self.assertFalse(data.licensed("CMO-A", "PA-ROW"))  # CMO-A는 US·EU만

    def test_added_batches_only_go_to_licensed_sites(self) -> None:
        data = loader.load(SAMPLE)
        r = engine.run_named(data, "S1")
        added = [b for b in r.dp_batches if b.status == "added"]
        self.assertTrue(added)
        for b in added:
            self.assertTrue(data.licensed(b.site_id, b.sku_id), b)
        self.assertFalse([b for b in added if b.sku_id == "PB-US"])
        msg = next(e.message for e in r.events if e.kind == "no_capacity" and "PB-US" in e.message)
        self.assertIn("허가 Site(CMO-A, CMO-B)", msg)
        self.assertGreater(r.kpi["unmet_units"], 0)

    def test_no_licensed_site_is_reported(self) -> None:
        tmp = sample_copy(self)
        self.write_licenses(tmp, "CMO-A,*,EU\nCMO-B,*,EU\nCMO-B,PA,ROW\nINH,PA,*\n")
        data = loader.load(tmp)
        r = engine.run_named(data, "S1")
        self.assertFalse([b for b in r.dp_batches if b.status == "added" and b.sku_id == "PB-US"])
        self.assertTrue(any("PB-US" in e.message and "허가된 DP Site 없음" in e.message for e in r.events))
        codes = [(f.code, f.message) for f in checks.l1_check(data, engine.run_base(data))]
        self.assertTrue(any(c == "license_none" and "PB-US" in m for c, m in codes))
        # Base 계획의 CMO-A·CMO-B PB-US 배치는 허가 없음으로 경고
        self.assertTrue(any(c == "license" and m.startswith("CMO-B에 PB-US") for c, m in codes))

    def test_bad_reference_is_an_input_error(self) -> None:
        tmp = sample_copy(self)
        self.write_licenses(tmp, "CMO-Z,*,US\n")
        with self.assertRaises(loader.InputError):
            loader.load(tmp)


class MasterLeverTest(unittest.TestCase):
    """기준정보 변경 조건: CAPACITY(슬롯 증설), LICENSE(허가 취득)."""

    def setUp(self) -> None:
        self.data = loader.load(SAMPLE)
        self.base = engine.run_base(self.data)
        self.s1 = [x for x in self.data.levers if x.scenario_id == "S1"]
        self.m = self.data.cal.idx

    def run_with(self, *extra: Lever) -> engine.Result:
        return engine.run_scenario(self.data, self.s1 + list(extra), ds_replan=True, base=self.base)

    def test_license_lets_pb_us_use_inh_from_its_month(self) -> None:
        r = self.run_with(Lever("X", "LICENSE", "INH:PB-US", self.m("2027-04")))
        pb = [b for b in r.dp_batches if b.status == "added" and b.sku_id == "PB-US"]
        self.assertTrue(pb)
        for b in pb:
            self.assertEqual(b.site_id, "INH")
            self.assertGreaterEqual(b.prod_month, self.m("2027-04"))
            self.assertIn("신규 허가", b.note)
        self.assertLess(r.kpi["unmet_units"], engine.run_named(self.data, "S1", self.base).kpi["unmet_units"])

    def test_capacity_adds_slots_only_inside_its_months(self) -> None:
        r = self.run_with(Lever("X", "CAPACITY", "CMO-B", self.m("2027-05"), self.m("2027-08"), 1))
        extra = [b for b in r.dp_batches if b.status == "added" and b.site_id == "CMO-B"]
        self.assertTrue(extra)
        for b in extra:
            self.assertTrue(self.m("2027-05") <= b.prod_month <= self.m("2027-08"), b)
            self.assertIn("증설 슬롯", b.note)
        used: dict = {}
        for b in r.dp_batches:
            if b.status != "cancelled" and b.site_id == "CMO-B":
                used[b.prod_month] = used.get(b.prod_month, 0) + 1
        for m, n in used.items():
            limit = 3 + (1 if self.m("2027-05") <= m <= self.m("2027-08") else 0)
            self.assertLessEqual(n, limit, m)

    def test_master_levers_alone_change_nothing(self) -> None:
        r = engine.run_scenario(self.data, [Lever("X", "CAPACITY", "INH", None, None, 2),
                                            Lever("X", "LICENSE", "INH:PB-US", None)], base=self.base)
        self.assertEqual(r.kpi, engine.run_scenario(self.data, [], base=self.base).kpi)

    def test_bad_master_levers_are_errors(self) -> None:
        for lv in (Lever("X", "CAPACITY", "NOPE", None, None, 1), Lever("X", "CAPACITY", "INH", None, None, 0),
                   Lever("X", "CAPACITY", "INH", None, None, 1.5), Lever("X", "LICENSE", "INH-PB-US", None),
                   Lever("X", "LICENSE", "INH:NOPE", None)):
            with self.assertRaises(ValueError, msg=str(lv)):
                engine.run_scenario(self.data, [lv], base=self.base)

    def test_sample_s4(self) -> None:
        r = engine.run_named(self.data, "S4", self.base)
        self.assertEqual(r.kpi["unmet_units"], 0)


class OutputTest(unittest.TestCase):
    def test_cli_and_report(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["check", "--data", str(SAMPLE)]), 0)
            self.assertEqual(cli.main(["run", "--data", str(SAMPLE), "--out", str(tmp / "out")]), 0)
            self.assertEqual(cli.main(["report", "--data", str(SAMPLE), "--out", str(tmp / "r.html")]), 0)
            self.assertEqual(
                cli.main(["validate", "--data", str(SAMPLE), "--expected", str(SAMPLE / "expected_base.csv")]), 0
            )
        page = (tmp / "r.html").read_text(encoding="utf-8")
        for sid in ("S1", "S2", "S3", "S4"):
            self.assertIn(f"id='{sid}'", page)
        self.assertTrue((tmp / "out" / "S2" / "dp_batches.csv").exists())

    def test_report_escapes_text(self) -> None:
        data = loader.load(SAMPLE)
        base = engine.run_base(data)
        r = engine.run_scenario(data, [], name="<b>x</b>", scenario_id="Z", base=base)
        page = report.build_html(data, base, [r], [], "<src>")
        self.assertNotIn("<b>x</b>", page)
        self.assertIn("&lt;src&gt;", page)


if __name__ == "__main__":
    unittest.main()
