"""Textile industry (G.S.R. 978(E), 10.10.2016): rules, the TDS calculation and Step 6 suggestions."""
from __future__ import annotations

import copy
import json
import unittest
from datetime import date
from pathlib import Path

from onboarding import site_limits as sl
from onboarding.models import normalize_draft
from regulatory.calculations import run_calculation
from regulatory.catalogue import load_catalogue
from regulatory.rule_matcher import evaluate_applicability
from regulatory.rule_validator import validate_catalogue

ROOT = Path(__file__).resolve().parent.parent
CAT = load_catalogue()
TDS_CALC = CAT.rules["TEXTILE-TDS"]["versions"][0]["requirements"][0]["calculation"]


def _textile(intake=None, receiving="River"):
    d = normalize_draft(json.loads((ROOT / "config" / "onboarding" / "Food.json").read_text(encoding="utf-8")))
    d = copy.deepcopy(d)
    d["industry"].update(industry_code="TEXTILE", plant_category="", plant_category_other="")
    d["site_attributes"] = {} if intake is None else {"intake_water_tds": intake}
    for mp in d["monitoring_points"]:
        mp.setdefault("attributes", {})["receiving_environment"] = receiving
    return d


def _suggestions(d):
    rep = evaluate_applicability(CAT, d, date.today(), None)
    return {s["parameter"]: s for s in sl.library_suggestions(d, rep)}


class TextileTest(unittest.TestCase):
    def test_catalogue_is_valid(self):
        self.assertEqual([i for i in validate_catalogue(CAT) if i.severity == "error"], [])

    def test_calculation(self):
        for intake, limit in ((900, 2100), (1100, 2100), (1500, 2500), (2100, 3100), (2500, 3100)):
            res = run_calculation(TDS_CALC, {"intake_water_tds": intake})
            self.assertTrue(res.ok, res.errors)
            self.assertEqual(res.value, limit, intake)
        self.assertEqual(run_calculation(TDS_CALC, {}).missing_inputs, ["intake_water_tds"])

    def test_all_six_parameters_suggested(self):
        sug = _suggestions(_textile(intake=1500))
        self.assertEqual(sorted(sug), ["BOD", "COD", "OIL_GREASE", "TDS", "TSS", "pH"])
        self.assertTrue(all(s["state"] == "ok" for s in sug.values()), sug)
        tds = sug["TDS"]["options"][0]
        self.assertEqual((tds["limit_type"], tds["max"], tds["rule_code"]), ("max", 2500, "TEXTILE-TDS"))
        self.assertEqual(sug["COD"]["options"][0]["max"], 250)

    def test_sea_discharge_has_no_tds(self):
        self.assertNotIn("TDS", _suggestions(_textile(intake=900, receiving="Sea")))

    def test_tds_waits_for_the_intake(self):
        sug = _suggestions(_textile(intake=None))
        self.assertEqual(sug["TDS"]["state"], "missing")
        self.assertEqual(sug["TDS"]["options"], [])
        self.assertEqual(sug["BOD"]["state"], "ok")


if __name__ == "__main__":
    unittest.main()
