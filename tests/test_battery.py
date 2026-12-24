"""Battery manufacturing (E(P) Rules Sch. I S.No. 81): lead acid, dry cell, secondary lead smelter."""
from __future__ import annotations

import unittest
from datetime import date

from onboarding import site_limits as sl
from onboarding.models import new_draft, normalize_draft
from onboarding.validation import validate_step2
from regulatory.catalogue import load_catalogue
from regulatory.rule_matcher import evaluate_applicability
from regulatory.rule_validator import validate_catalogue

CAT = load_catalogue()


def _battery(category: str, units: list[tuple[str, str, str]]) -> dict:
    """units: (process_category, medium, point_type) -> one process unit + one point each."""
    d = normalize_draft(new_draft())
    d["industry"].update(industry_code="BATTERY", plant_category=category)
    d["process_units"], d["monitoring_points"] = [], []
    for i, (pc, medium, ptype) in enumerate(units):
        d["process_units"].append({"process_unit_id": f"PU{i}", "process_category": pc, "name": pc,
                                   "capacity": None, "capacity_unit": "", "attributes": {}})
        d["monitoring_points"].append({"monitoring_point_id": f"MP{i}", "name": pc, "medium": medium,
                                       "point_type": ptype, "process_unit_id": f"PU{i}", "location": "",
                                       "discharge_destination": "", "monitoring_method": "CEMS",
                                       "attributes": {}})
    return d


def _limits(d) -> dict:
    rep = evaluate_applicability(CAT, d, date.today(), None)
    out = {}
    for s in sl.library_suggestions(d, rep):
        assert s["state"] == "ok", s
        o = s["options"][0]
        out[(s["monitoring_point_id"], s["parameter"])] = (o["min"], o["max"], o["unit"], o["rule_code"])
    return out


class BatteryTest(unittest.TestCase):
    def test_catalogue_is_valid(self):
        self.assertEqual([i for i in validate_catalogue(CAT) if i.severity == "error"], [])

    def test_lead_acid(self):
        d = _battery("LEAD_ACID", [("BATTERY_GRID_CASTING", "AIR", "stack"),
                                   ("BATTERY_PVC_SECTION", "AIR", "stack"),
                                   ("ETP", "EFFLUENT", "outlet")])
        self.assertEqual([i for i in validate_step2(d, CAT) if i.severity == "error"], [])
        self.assertEqual(_limits(d), {
            ("MP0", "PM"): (None, 25, "mg/Nm3", "BATT-LA-PM"),
            ("MP1", "PM"): (None, 150, "mg/Nm3", "BATT-LA-PVC-PM"),
            ("MP2", "pH"): (6.5, 8.5, "pH", "BATT-LA-PH"),
            ("MP2", "TSS"): (None, 50, "mg/L", "BATT-LA-TSS"),
        })

    def test_dry_cell(self):
        d = _battery("DRY_CELL", [("DRY_CELL_PROCESS", "AIR", "stack"), ("ETP", "EFFLUENT", "outlet")])
        self.assertEqual(_limits(d), {
            ("MP0", "PM"): (None, 50, "mg/Nm3", "BATT-DC-PM"),
            ("MP1", "pH"): (6.5, 8.5, "pH", "BATT-DC-PH"),
            ("MP1", "TSS"): (None, 100, "mg/L", "BATT-DC-TSS"),
        })

    def test_secondary_lead_smelter(self):
        d = _battery("SECONDARY_LEAD_SMELTER", [("LEAD_SMELTING", "AIR", "stack"), ("ETP", "EFFLUENT", "outlet")])
        # the notification sets no effluent standard for smelters
        self.assertEqual(_limits(d), {("MP0", "PM"): (None, 50, "mg/Nm3", "BATT-SLS-PM")})

    def test_other_processes_get_nothing(self):
        d = _battery("LEAD_ACID", [("DG_SET", "AIR", "stack"), ("BOILER", "AIR", "stack")])
        self.assertEqual(_limits(d), {})


if __name__ == "__main__":
    unittest.main()
