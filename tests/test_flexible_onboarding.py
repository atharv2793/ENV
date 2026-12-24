"""Flexible onboarding: the catalogue only suggests, it never blocks (PLAN_FLEXIBLE_ONBOARDING.md).

"Other" plant category and answers, missing catalogue knowledge never an error, the source of a
typed limit, and the cross-check of typed limits against library suggestions.
"""
import copy
import json
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from onboarding import site_limits as sl
from onboarding.models import OTHER_CHOICE, normalize_draft, other_key, plant_category_label
from onboarding.validation import validate_step2, validate_step5, validate_step6
from regulatory.catalogue import load_catalogue
from regulatory.rule_matcher import evaluate_applicability

ROOT = Path(__file__).resolve().parent.parent
CAT = load_catalogue()


def _food():
    return normalize_draft(json.loads((ROOT / "config" / "onboarding" / "Food.json").read_text(encoding="utf-8")))


def _errors(issues):
    return [i.message for i in issues if i.severity == "error"]


class PlantCategoryTest(unittest.TestCase):
    def test_listed_category_unchanged(self):
        d = _food()
        self.assertEqual(_errors(validate_step2(d, CAT)), [])
        rep = evaluate_applicability(CAT, d, date.today(), None)
        sug = sl.library_suggestions(d, rep)
        self.assertEqual(sorted(s["parameter"] for s in sug), ["BOD", "OIL_GREASE", "TSS", "pH"])
        self.assertTrue(all(s["state"] == "ok" for s in sug))

    def test_other_category_activates_without_suggestions(self):
        d = _food()
        d["industry"].update(plant_category=OTHER_CHOICE, plant_category_other="Dairy")
        issues = validate_step2(d, CAT)
        self.assertEqual(_errors(issues), [])
        self.assertTrue(any(i.severity == "info" and "Dairy" in i.message for i in issues))
        rep = evaluate_applicability(CAT, d, date.today(), None)
        # nothing suggested, and nothing left "unresolved" asking for a category
        self.assertEqual(sl.library_suggestions(d, rep), [])
        self.assertEqual(plant_category_label(d["industry"]), "Other: Dairy")

    def test_other_needs_a_name(self):
        d = _food()
        d["industry"].update(plant_category=OTHER_CHOICE, plant_category_other="")
        self.assertTrue(any("type its name" in e for e in _errors(validate_step2(d, CAT))))
        d["industry"]["plant_category_other"] = "x" * 51
        self.assertTrue(any("at most" in e for e in _errors(validate_step2(d, CAT))))

    def test_missing_or_removed_category_is_a_warning(self):
        d = _food()
        d["industry"]["plant_category"] = ""
        issues = validate_step2(d, CAT)
        self.assertEqual(_errors(issues), [])
        self.assertTrue(any(i.severity == "warning" for i in issues))
        d["industry"]["plant_category"] = "NO_LONGER_LISTED"
        issues = validate_step2(d, CAT)
        self.assertEqual(_errors(issues), [])
        self.assertTrue(any("no longer in the catalogue" in i.message for i in issues))

    def test_label(self):
        self.assertEqual(plant_category_label({"industry_code": "FOOD_FRUIT_PROCESSING",
                                               "plant_category": "FRUIT_VEGETABLES"}, CAT), "Fruit and vegetables")
        self.assertEqual(plant_category_label({"plant_category": "FRUIT_VEGETABLES"}), "FRUIT_VEGETABLES")
        self.assertEqual(plant_category_label({"plant_category": OTHER_CHOICE}), "Other")
        self.assertEqual(plant_category_label({}), "")

    def test_older_draft_gets_the_new_field(self):
        d = _food()
        d["industry"].pop("plant_category_other", None)
        self.assertEqual(normalize_draft(d)["industry"]["plant_category_other"], "")


class OtherAnswerTest(unittest.TestCase):
    def _request(self):
        return {"scope": "site", "entity_id": "", "entity_label": "Site", "attribute": "discharge_type",
                "rules": ["R1"], "definition": {"label": "Discharge type", "data_type": "category",
                                                 "options": ["A", "B"]}}

    def test_other_answer(self):
        d = _food()
        d["site_attributes"] = {"discharge_type": OTHER_CHOICE}
        issues = validate_step5([self._request()], d, [])
        self.assertEqual(_errors(issues), [])
        self.assertTrue(any("type what it is" in i.message for i in issues))
        d["site_attributes"][other_key("discharge_type")] = "Reuse for irrigation"
        issues = validate_step5([self._request()], d, [])
        self.assertEqual(_errors(issues), [])
        self.assertTrue(any(i.severity == "info" and "Reuse for irrigation" in i.message for i in issues))


def _row(mp="ETP", p="BOD", t="max", lo=None, hi=None, unit="mg/L", rule="", source=""):
    return {"monitored": True, "monitoring_point_id": mp, "parameter": p, "limit_type": t, "min": lo, "max": hi,
            "unit": unit, "averaging": "", "source": source, "rule_code": rule, "version_no": None}


class CrossCheckTest(unittest.TestCase):
    def test_compare(self):
        lib = _row(hi=30.0, rule="R")
        self.assertEqual(sl.compare_with_library(_row(hi=30.0), lib), "same")
        self.assertEqual(sl.compare_with_library(_row(hi=20.0), lib), "stricter")
        self.assertEqual(sl.compare_with_library(_row(hi=50.0), lib), "looser")
        self.assertEqual(sl.compare_with_library(_row(hi=30.0, unit="g/L"), lib), "not comparable")
        self.assertEqual(sl.compare_with_library(_row(t="min", lo=5.0), lib), "differs")
        ph = _row(p="pH", t="range", lo=5.5, hi=9.0, unit="pH", rule="R")
        self.assertEqual(sl.compare_with_library(_row(p="pH", t="range", lo=6.0, hi=8.5, unit="pH"), ph), "stricter")
        self.assertEqual(sl.compare_with_library(_row(p="pH", t="range", lo=5.0, hi=8.5, unit="pH"), ph), "looser")
        mn = _row(p="DO", t="min", lo=4.0, rule="R")
        self.assertEqual(sl.compare_with_library(_row(p="DO", t="min", lo=3.0), mn), "looser")
        self.assertEqual(sl.compare_with_library(_row(p="DO", t="min", lo=5.0), mn), "stricter")
        self.assertEqual(sl.compare_with_library(_row(t="range", lo=0.0, hi=30.0), lib), "stricter")

    def _check(self, rows):
        draft = {"site_limits": rows}
        sugg = [{"monitoring_point_id": "ETP", "parameter": "BOD", "state": "ok",
                 "options": [_row(hi=30.0, rule="R-BOD", source="Sch. I")]}]
        with mock.patch.object(sl, "library_suggestions", return_value=sugg):
            return sl.cross_check(draft, None)

    def test_cross_check_messages(self):
        self.assertEqual(self._check([_row(hi=30.0, rule="R-BOD")]), [])          # from the library
        self.assertEqual(self._check([_row(hi=30.0)]), [])                         # typed, same value
        out = self._check([_row(hi=100.0)])
        self.assertEqual(out[0][0], "warning")
        self.assertIn("looser", out[0][1])
        self.assertNotIn("source", out[0][1])                 # Step 6 does not show or ask for a source
        out = self._check([_row(hi=10.0)])
        self.assertEqual(out[0][0], "info")
        self.assertIn("stricter", out[0][1])
        self.assertEqual(self._check([{**_row(hi=100.0), "monitored": False}]), [])   # not monitored

    def test_step6_never_an_error_for_a_choice(self):
        draft = _food()
        draft["site_limits"] = [_row(mp=draft["monitoring_points"][0]["monitoring_point_id"], hi=500.0)]
        rep = evaluate_applicability(CAT, draft, date.today(), None)
        issues = validate_step6(draft, rep, CAT)
        self.assertEqual(_errors(issues), [])
        self.assertTrue(any("looser" in i.message for i in issues if i.severity == "warning"))
        self.assertFalse(any("source" in i.message for i in issues))

    def test_report_shows_the_source(self):
        from regulatory.limits import _site_limit
        self.assertEqual(_site_limit(_row(hi=50.0, source="CTO MPCB/123")).source_label,
                         "Site limit: CTO MPCB/123")
        self.assertEqual(_site_limit(_row(hi=50.0)).source_label, "Site limit (entered in onboarding)")


class ExistingDraftsTest(unittest.TestCase):
    def test_tracked_drafts_have_no_new_step2_errors(self):
        for path in sorted((ROOT / "config" / "onboarding").glob("*.json")):
            d = normalize_draft(json.loads(path.read_text(encoding="utf-8")))
            with self.subTest(path.name):
                self.assertEqual(_errors(validate_step2(copy.deepcopy(d), CAT)), [])


if __name__ == "__main__":
    unittest.main()
