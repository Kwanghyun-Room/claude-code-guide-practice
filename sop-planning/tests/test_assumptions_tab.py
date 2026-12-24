"""가정 관리 탭: 영향(민감도) 계산, assumptions.csv 저장, API."""

from __future__ import annotations

import json
import unittest

from sop_planning import assumptions as asm
from sop_planning import loader, sensitivity, store
from test_engine import SAMPLE, sample_copy
from test_web import LiveServer


class SensitivityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.data = loader.load(str(SAMPLE))

    def test_alternatives_skip_current_value_and_l2(self) -> None:
        by = {a.id: a for a in self.data.assumptions}
        opts = self.data.options
        self.assertEqual(sensitivity.alternatives(by["A07"], opts), ["1", "6"])
        self.assertEqual(sensitivity.alternatives(by["A09"], opts), ["B>A"])
        self.assertEqual(sensitivity.alternatives(by["A13"], opts), ["lost"])
        self.assertEqual(sensitivity.alternatives(by["A14"], opts), [])  # L2 허용 오차는 계산과 무관

    def test_with_values_rejects_record_and_bad_values(self) -> None:
        with self.assertRaisesRegex(ValueError, "기록용"):
            sensitivity.with_values(self.data, {"A01": "주"})
        with self.assertRaisesRegex(ValueError, "A07"):
            sensitivity.with_values(self.data, {"A07": "0"})
        with self.assertRaisesRegex(ValueError, "없습니다"):
            sensitivity.with_values(self.data, {"A99": "1"})
        new = sensitivity.with_values(self.data, {"A13": "lost"})
        self.assertEqual(new.options.unmet_policy, "lost")
        self.assertEqual(self.data.options.unmet_policy, "backlog")  # 원본은 그대로

    def test_summary_ranks_sample_assumptions(self) -> None:
        s = sensitivity.summary(self.data, str(SAMPLE))
        self.assertEqual(s["A13"]["level"], "큼")
        self.assertEqual(s["A09"]["level"], "큼")
        self.assertEqual(s["A16"]["level"], "없음")
        self.assertNotIn("A14", s)

    def test_compare_reports_l2_and_meaning_change(self) -> None:
        res = sensitivity.compare(self.data, sensitivity.with_values(self.data, {"A13": "lost"}), str(SAMPLE))
        self.assertEqual(res["l2"]["now"], 0)
        self.assertTrue(any("뜻" in n for n in res["notes"]))
        s2 = next(r for r in res["rows"] if r["id"] == "S2")
        fill = next(c for c in s2["cells"] if c["key"] == "fill_rate")
        self.assertTrue(fill["changed"] and fill["worse"])


class SaveAssumptionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = sample_copy(self)
        self.path = self.dir / "assumptions.csv"

    def items(self):
        return loader.load(str(self.dir)).assumptions

    def test_status_note_and_value_are_written_in_place(self) -> None:
        before = self.path.read_text(encoding="utf-8-sig").splitlines()
        saved = store.save_assumptions(self.dir, self.items(), [
            {"id": "A13", "status": "확정", "value": "lost", "note": "현업 회신 12/20"},
            {"id": "A01", "status": "현업 확인"},
        ])
        self.assertEqual(saved, ["A13", "A01"])
        after = self.path.read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(len(after), len(before))
        self.assertEqual(after[0], before[0])  # 열 순서 그대로
        data = loader.load(str(self.dir))
        by = {a.id: a for a in data.assumptions}
        self.assertEqual((by["A13"].status, by["A13"].value, by["A13"].note), ("확정", "lost", "현업 회신 12/20"))
        self.assertEqual(by["A01"].status, "현업 확인")
        self.assertEqual(data.options.unmet_policy, "lost")
        self.assertTrue((self.dir / "assumptions.csv.bak").exists())

    def test_bad_changes_leave_file_untouched(self) -> None:
        raw = self.path.read_bytes()
        for ch, word in [({"id": "A07", "value": "0"}, "A07"), ({"id": "A01", "value": "주"}, "기록용"),
                         ({"id": "A02", "status": "완료"}, "상태"), ({"id": "A99"}, "A99"),
                         ({"id": "A03", "note": "x" * 201}, "비고"), ({"id": "A03", "note": "a\nb"}, "비고"),
                         ({"id": "A13", "value": " "}, "비울")]:
            with self.assertRaisesRegex(ValueError, word):
                store.save_assumptions(self.dir, self.items(), [ch])
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertFalse((self.dir / "assumptions.csv.bak").exists())

    def test_no_change_writes_nothing(self) -> None:
        self.assertEqual(store.save_assumptions(self.dir, self.items(), [{"id": "A01", "status": "제안"}]), [])
        self.assertFalse((self.dir / "assumptions.csv.bak").exists())

    def test_missing_file_is_created_from_defaults(self) -> None:
        self.path.unlink()
        store.save_assumptions(self.dir, self.items(), [{"id": "A10", "status": "확정"}])
        raw = self.path.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))  # Excel용 BOM
        items = loader.load(str(self.dir)).assumptions
        self.assertEqual(len(items), len(asm.DEFAULTS))
        self.assertEqual(next(a for a in items if a.id == "A10").status, "확정")

    def test_default_missing_from_file_is_appended(self) -> None:
        lines = self.path.read_text(encoding="utf-8-sig").splitlines()
        self.path.write_text("\n".join(l for l in lines if not l.startswith("A16,")) + "\n", encoding="utf-8")
        store.save_assumptions(self.dir, self.items(), [{"id": "A16", "status": "확정"}])
        text = self.path.read_text(encoding="utf-8")
        self.assertFalse(text.startswith("\ufeff"))  # 원래 BOM 없던 파일은 그대로
        self.assertTrue(text.splitlines()[-1].startswith("A16,"))


class AssumptionApiTest(LiveServer):
    def test_view(self) -> None:
        code, _, raw = self.get("/api/assumptions")
        d = json.loads(raw)
        self.assertEqual(code, 200)
        self.assertEqual(len(d["rows"]), 16)
        self.assertEqual(d["counts"]["제안"], 16)
        self.assertEqual(d["ask_first"][0]["level"], "큼")
        a13 = next(r for r in d["rows"] if r["id"] == "A13")
        self.assertEqual(a13["input"]["type"], "select")
        self.assertIsNone(next(r for r in d["rows"] if r["id"] == "A01")["input"])

    def test_preview_does_not_change_state(self) -> None:
        code, _, raw = self.post("/api/assumptions/preview", {"values": {"A13": "lost"}})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["level"], "큼")
        self.assertEqual(self.app.state()[0].options.unmet_policy, "backlog")
        for body in ({"values": {}}, {"values": {"A01": "x"}}, {"values": {"A07": "abc"}}, {}):
            self.assertEqual(self.post("/api/assumptions/preview", body)[0], 400, body)

    def test_save_writes_and_reloads(self) -> None:
        self.app.folder = str(sample_copy(self))
        self.app.state(reload=True)
        code, _, raw = self.post("/api/assumptions/save", {"changes": [{"id": "A13", "status": "확정", "value": "lost"}]})
        d = json.loads(raw)
        self.assertEqual(code, 200, d)
        self.assertEqual(d["saved"], ["A13"])
        self.assertEqual(d["view"]["counts"]["확정"], 1)
        self.assertEqual(self.app.state()[0].options.unmet_policy, "lost")
        self.assertEqual(self.post("/api/assumptions/save", {"changes": "A13"})[0], 400)
        self.assertEqual(self.post("/api/assumptions/save", {"changes": [{"id": "A01", "value": "주"}]})[0], 400)

    def test_page_has_assumption_tab(self) -> None:
        html = self.get("/")[2].decode("utf-8")
        self.assertIn('data-tab="assumptions"', html)
        self.assertNotIn("다음 단계", html)

    def test_host_guard(self) -> None:
        self.assertEqual(self.get("/api/assumptions", {"Host": "evil.example"})[0], 403)
