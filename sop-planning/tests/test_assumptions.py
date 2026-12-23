"""가정 목록·옵션과 보고서 표시"""

from __future__ import annotations

import csv
import io
import re
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Dict

from sop_planning import assumptions as asm
from sop_planning import cli, engine, loader, report
from sop_planning.model import Lever

SAMPLE = Path(__file__).resolve().parent.parent / "data" / "sample"


def copy_sample(test: unittest.TestCase, changes: Dict[str, Dict[str, str]]) -> Path:
    """샘플을 임시 폴더에 복사하고 assumptions.csv의 행(id 기준)을 바꾼다."""
    tmp = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, tmp)
    for f in SAMPLE.glob("*.csv"):
        shutil.copy(f, tmp / f.name)
    with (tmp / "assumptions.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r.update(changes.get(r["id"], {}))
    with (tmp / "assumptions.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=asm.FIELDS)
        w.writeheader()
        w.writerows(rows)
    return tmp


class DefaultsTest(unittest.TestCase):
    def test_missing_file_uses_internal_defaults_all_unconfirmed(self) -> None:
        tmp = copy_sample(self, {})
        (tmp / "assumptions.csv").unlink()
        d = loader.load(tmp)
        self.assertEqual(d.options, asm.Options())
        self.assertEqual(len(d.assumptions), len(asm.DEFAULTS))
        self.assertEqual(len(asm.unconfirmed(d.assumptions)), len(asm.DEFAULTS))

    def test_sample_file_matches_defaults(self) -> None:
        d = loader.load(SAMPLE)
        self.assertEqual(d.options, asm.Options())

    def test_rows_missing_from_file_are_filled_as_proposals(self) -> None:
        tmp = copy_sample(self, {})
        with (tmp / "assumptions.csv").open("w", encoding="utf-8") as f:
            f.write("id,name,value,status,key,applies,note\nA09,등급,B>A,확정,grade_order,ALL,\n")
        d = loader.load(tmp)
        self.assertEqual(d.options.grade_order, ("B", "A"))
        self.assertEqual(len(d.assumptions), len(asm.DEFAULTS))
        self.assertTrue(next(a for a in d.assumptions if a.id == "A09").confirmed)

    def test_invalid_values_are_reported(self) -> None:
        for change in ({"A13": {"value": "maybe"}}, {"A07": {"value": "0"}}, {"A09": {"status": "몰라"}},
                       {"A09": {"key": "nope"}}):
            tmp = copy_sample(self, change)
            with self.assertRaises(loader.InputError, msg=str(change)):
                loader.load(tmp)


class OptionEffectTest(unittest.TestCase):
    def reject(self, folder: Path, batch: str, replan: bool) -> engine.Result:
        d = loader.load(folder)
        return engine.run_scenario(d, [Lever("T", "DS_REJECT", batch)], ds_replan=replan)

    def test_grade_order_decides_who_is_cut_first(self) -> None:
        def first_cut_grade(folder: Path) -> str:
            d = loader.load(folder)
            r = engine.run_scenario(d, [Lever("T", "DS_REJECT", "DS-004")])
            first = next(e for e in r.events if e.kind == "dp_cancel")
            bid = re.search(r"\b(?:ADD-)?DP-\d+", first.message).group(0)  # type: ignore[union-attr]
            return d.skus[next(b.sku_id for b in r.dp_batches if b.batch_id == bid)].grade

        self.assertEqual(first_cut_grade(SAMPLE), "B")
        self.assertEqual(first_cut_grade(copy_sample(self, {"A09": {"value": "B>A"}})), "A")

    def test_knowing_rejection_earlier_allows_recovery(self) -> None:
        late = self.reject(SAMPLE, "DS-007", replan=True)
        early = self.reject(copy_sample(self, {"A10": {"value": "3"}}), "DS-007", replan=True)
        self.assertEqual(late.kpi["ds_added"], 0)
        self.assertGreater(early.kpi["ds_added"], 0)
        self.assertGreater(early.kpi["fill_rate"], late.kpi["fill_rate"])

    def test_lost_sales_policy_does_not_carry_backlog(self) -> None:
        r = self.reject(copy_sample(self, {"A13": {"value": "lost"}}), "DS-004", replan=False)
        self.assertTrue(all(x.backlog_in == 0 for x in r.sku_rows))
        self.assertEqual(r.kpi["unmet_units"], sum(x.unmet for x in r.sku_rows))
        self.assertGreater(r.kpi["unmet_units"], 0)

    def test_lookahead_changes_safety_stock_target(self) -> None:
        d1 = loader.load(copy_sample(self, {"A07": {"value": "1"}}))
        d3 = loader.load(SAMPLE)
        r1, r3 = engine.run_base(d1), engine.run_base(d3)
        self.assertNotEqual([x.ss_target for x in r1.ds_rows], [x.ss_target for x in r3.ds_rows])


class ReportFlagTest(unittest.TestCase):
    def build(self, folder: Path) -> str:
        d = loader.load(folder)
        base = engine.run_base(d)
        res = [engine.run_named(d, s, base) for s in d.scenarios]
        return report.build_html(d, base, res, [], "x")

    def test_banner_counts_and_scenario_lists(self) -> None:
        page = self.build(SAMPLE)
        self.assertIn(f"현업 미확인 가정 {len(asm.DEFAULTS)}건", page)
        self.assertIn("id='assumptions'", page)
        s2 = page[page.index("id='S2'"):page.index("id='S3'")]
        self.assertIn("A10 QA 미승인", s2)
        self.assertNotIn("A14", s2)  # L2 가정은 시나리오 목록에서 뺀다
        s1 = page[page.index("id='S1'"):page.index("id='S2'")]
        self.assertNotIn("A10", s1)  # DS 미승인 전용 가정은 판매계획 증가에 안 걸린다

    def test_all_confirmed_shows_ok_banner(self) -> None:
        tmp = copy_sample(self, {a.id: {"status": "확정"} for a in asm.DEFAULTS})
        page = self.build(tmp)
        self.assertIn("모든 가정을 현업이 확정했습니다", page)
        self.assertNotIn("현업 미확인 가정 ", page)

    def test_cli_init_refuses_to_overwrite(self) -> None:
        tmp = copy_sample(self, {})
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["assumptions", "--data", str(tmp), "--init"])
        (tmp / "assumptions.csv").unlink()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["assumptions", "--data", str(tmp), "--init"]), 0)
        self.assertTrue((tmp / "assumptions.csv").exists())


if __name__ == "__main__":
    unittest.main()
