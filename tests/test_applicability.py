import tempfile
import unittest
from datetime import date
from pathlib import Path

import yaml

from common.device_profile import load_site_profile
from onboarding.compliance import (build_assignments, decision_state, review_summary, selection_issues,
                                   set_decision, set_monitored, sync_selection)
from gateway.modbus_source import _in_range
from onboarding.device_mapping import (add_channels_for_targets, export_legacy_files, measured_targets,
                                      onboarding_section)
from onboarding.legacy_config import _blank_row, build_configs
from onboarding.models import blank_device, new_draft, normalize_draft, suggest_from_industry
from onboarding.validation import validate_all, validate_step6, validate_step7
from regulatory.catalogue import load_catalogue
from regulatory.limits import SOURCE_CANDIDATE, SOURCE_CONFIRMED, ChannelLimit, is_exceedance, site_channel_limits
from regulatory.evaluation import COMPLIANT, EXCEEDED, INSUFFICIENT_DATA, evaluate_requirement
from regulatory.rule_matcher import (APPLICABLE, NOT_APPLICABLE, UNRESOLVED, evaluate_applicability,
                                     missing_builtin_attributes, required_attributes)
from regulatory.rule_validator import validate_catalogue

CAT = load_catalogue()
AS_OF = date(2026, 1, 1)


def cement_draft(commissioned="2016-05-01", location=None, pys=None, category="WITHOUT_CO_PROCESSING"):
    d = new_draft()
    d["company"].update(company_id="acme", name="Acme Cement Ltd")
    d["site"].update(site_id="acme_kiln", name="Acme Cement Works", state_rules="CPCB_MPCB",
                     geographic_state="Maharashtra", timezone="Asia/Kolkata", address="x", city="y",
                     district="z", authority="MPCB")
    d["industry"].update(industry_code="CEMENT", plant_category=category,
                         commissioning_date=commissioned)
    pus, mps = suggest_from_industry(d, CAT)
    d["process_units"], d["monitoring_points"] = pus, mps
    if location:
        d["site_attributes"]["location_category"] = location
    if pys is not None:
        d["site_attributes"]["limestone_pyritic_sulphur_pct"] = pys
    kiln = next(m for m in mps if m["process_unit_id"] == "ROTARY_KILN")
    return d, kiln["monitoring_point_id"]


def by_rule(report, mp, code):
    return next(c for c in report.candidates if c.monitoring_point_id == mp and c.rule_code == code)


class CatalogueTests(unittest.TestCase):
    def test_catalogue_has_no_errors(self):
        errors = [i.text() for i in validate_catalogue(CAT) if i.level == "error"]
        self.assertEqual(errors, [])

    def test_no_rule_is_marked_verified(self):
        statuses = {v["status"] for r in CAT.rules.values() for v in r["versions"]}
        self.assertNotIn("verified", statuses)

    def test_legacy_sugar_keyed_limits_become_separate_rules(self):
        land = CAT.rules["LEGACY-SUGAR-FINAL_TREATED_EFFLUENT_OUTLET-TSS-DISPOSAL_ON_LAND"]
        water = CAT.rules["LEGACY-SUGAR-FINAL_TREATED_EFFLUENT_OUTLET-TSS-DISPOSAL_IN_SURFACE_WATER"]
        self.assertEqual(land["versions"][0]["requirements"][0]["value"], 100)
        self.assertEqual(water["versions"][0]["requirements"][0]["value"], 30)
        self.assertEqual(land["versions"][0]["status"], "legacy_unverified")

    def test_no_status_warnings(self):
        self.assertEqual([i.text() for i in validate_catalogue(CAT)], [])   # no verification nagging


class CementExampleTests(unittest.TestCase):
    def test_example_a_pm_new_plant(self):
        d, kiln = cement_draft(commissioned="2016-05-01")
        r = evaluate_applicability(CAT, d, AS_OF)
        self.assertEqual(by_rule(r, kiln, "CEM-KILN-PM-NEW").applicability, APPLICABLE)
        self.assertEqual(by_rule(r, kiln, "CEM-KILN-PM-OLD-LISTED").applicability, NOT_APPLICABLE)
        req = by_rule(r, kiln, "CEM-KILN-PM-NEW").requirements[0]
        self.assertEqual((req["parameter"], req["value"], req["unit"]), ("PM", 30, "mg/Nm3"))

    def test_example_a_old_plant_needs_location(self):
        d, kiln = cement_draft(commissioned="2010-01-01")
        r = evaluate_applicability(CAT, d, AS_OF)
        old = by_rule(r, kiln, "CEM-KILN-PM-OLD-LISTED")
        self.assertEqual(old.applicability, UNRESOLVED)
        self.assertIn("location_category", old.missing_attributes)
        asked = {q["attribute"] for q in required_attributes(CAT, d, AS_OF)}
        self.assertIn("location_category", asked)

    def test_example_a_old_plant_other_location(self):
        d, kiln = cement_draft(commissioned="2010-01-01", location="other_area")
        r = evaluate_applicability(CAT, d, AS_OF)
        self.assertEqual(by_rule(r, kiln, "CEM-KILN-PM-OLD-LISTED").applicability, NOT_APPLICABLE)
        other = by_rule(r, kiln, "CEM-KILN-PM-OLD-OTHER")
        self.assertEqual((other.applicability, other.requirements[0]["value"]), (APPLICABLE, 30))
        self.assertFalse(any(g["parameter"] == "PM" and g["monitoring_point_id"] == kiln for g in r.gaps))

    def _nox(self, commissioned, technology=None):
        d, kiln = cement_draft(commissioned=commissioned)
        if technology:
            unit = next(u for u in d["process_units"] if u["process_category"] == "ROTARY_KILN")
            unit.setdefault("attributes", {})["kiln_technology"] = technology
        r = evaluate_applicability(CAT, d, AS_OF)
        nox = [c for c in r.by_point(kiln) if "NOx" in c.parameters]
        return d, {c.rule_code: c for c in nox}

    def test_nox_by_date_and_kiln_technology(self):
        _, nox = self._nox("2016-05-01")
        applicable = {k: c.requirements[0]["value"] for k, c in nox.items() if c.applicability == APPLICABLE}
        self.assertEqual(applicable, {"CEM-KILN-NOX-NEW": 600})
        for tech, code, value in [("ilc", "CEM-KILN-NOX-OLD-ILC", 800),
                                  ("mixed_ilc_slc_sph", "CEM-KILN-NOX-OLD-OTHER", 1000),
                                  ("slc", "CEM-KILN-NOX-OLD-OTHER", 1000),
                                  ("without_calciner", "CEM-KILN-NOX-OLD-OTHER", 1000)]:
            _, nox = self._nox("2010-01-01", tech)
            applicable = {k: c.requirements[0]["value"] for k, c in nox.items() if c.applicability == APPLICABLE}
            self.assertEqual(applicable, {code: value}, tech)

    def test_nox_commissioned_on_the_notification_date_counts_as_new(self):
        # Platform decision: 25.08.2014 itself is a new plant (600), like the PM row's "on or after".
        _, nox = self._nox("2014-08-25", "ilc")
        applicable = {k: c.requirements[0]["value"] for k, c in nox.items() if c.applicability == APPLICABLE}
        self.assertEqual(applicable, {"CEM-KILN-NOX-NEW": 600})
        _, nox = self._nox("2014-08-24", "ilc")
        applicable = {k: c.requirements[0]["value"] for k, c in nox.items() if c.applicability == APPLICABLE}
        self.assertEqual(applicable, {"CEM-KILN-NOX-OLD-ILC": 800})

    def test_nox_old_plant_asks_kiln_technology(self):
        d, nox = self._nox("2010-01-01")
        self.assertEqual(nox["CEM-KILN-NOX-OLD-ILC"].applicability, UNRESOLVED)
        asked = {q["attribute"] for q in required_attributes(CAT, d, AS_OF)}
        self.assertIn("kiln_technology", asked)
        q = next(q for q in required_attributes(CAT, d, AS_OF) if q["attribute"] == "kiln_technology")
        self.assertEqual(q["scope"], "process_unit")

    def test_example_b_so2_boundaries(self):
        expected = {0.1: "LOW", 0.25: "MID", 0.5: "MID", 0.51: "HIGH"}
        for pys, band in expected.items():
            d, kiln = cement_draft(pys=pys)
            r = evaluate_applicability(CAT, d, AS_OF)
            applicable = [c.rule_code for c in r.by_point(kiln)
                          if c.applicability == APPLICABLE and "SO2" in c.parameters]
            self.assertEqual(applicable, [f"CEM-KILN-SO2-PYS-{band}"], pys)

    def test_example_b_missing_value_is_unresolved(self):
        d, kiln = cement_draft()
        r = evaluate_applicability(CAT, d, AS_OF)
        so2 = [c for c in r.by_point(kiln) if "SO2" in c.parameters]
        self.assertTrue(all(c.applicability == UNRESOLVED for c in so2))

    def test_stack_height_is_not_part_of_the_platform(self):
        # Only measured emission values are checked; the chimney's height is never asked or assessed.
        self.assertNotIn("STACK_HEIGHT", CAT.parameters)
        self.assertNotIn("stack_height_m", CAT.attributes)
        params = {r["parameter"] for rule in CAT.rules.values() for v in rule["versions"]
                  for r in v["requirements"]}
        self.assertNotIn("STACK_HEIGHT", params)
        d, kiln = cement_draft()
        asked = {q["attribute"] for q in required_attributes(CAT, d, AS_OF)}
        self.assertNotIn("so2_emission_rate_kg_hr", asked)

    def test_irrelevant_questions_are_not_asked(self):
        d, _ = cement_draft()
        asked = {q["attribute"] for q in required_attributes(CAT, d, AS_OF)}
        self.assertNotIn("discharge_type", asked)          # sugar-only legacy attribute
        sugar = new_draft()
        sugar["industry"]["industry_code"] = "SUGAR"
        sugar["process_units"], sugar["monitoring_points"] = suggest_from_industry(sugar, CAT)
        asked_sugar = {q["attribute"] for q in required_attributes(CAT, sugar, AS_OF)}
        self.assertEqual(asked_sugar, {"discharge_type"})

    def test_missing_plant_category_is_unresolved_not_dropped(self):
        d, kiln = cement_draft()
        d["industry"]["plant_category"] = ""
        r = evaluate_applicability(CAT, d, AS_OF)
        self.assertEqual(by_rule(r, kiln, "CEM-KILN-PM-NEW").applicability, UNRESOLVED)
        self.assertTrue(missing_builtin_attributes(CAT, d, AS_OF))

    def test_effective_dates(self):
        d, kiln = cement_draft()
        r = evaluate_applicability(CAT, d, date(2010, 1, 1))
        self.assertFalse(any(c.rule_code.startswith("CEM-") for c in r.candidates))

    def test_conflict_is_reported_not_resolved(self):
        cat = load_catalogue()
        dup = dict(cat.rules["CEM-KILN-PM-NEW"])
        dup = {**dup, "rule_code": "STATE-KILN-PM", "authority_level": "state_specific"}
        cat.rules["STATE-KILN-PM"] = dup
        d, kiln = cement_draft()
        r = evaluate_applicability(cat, d, AS_OF)
        conflict = [c for c in r.conflicts if c["parameter"] == "PM" and c["monitoring_point_id"] == kiln]
        self.assertEqual(len(conflict), 1)
        self.assertIsNone(conflict[0]["policy"])


class CementCoProcessingTests(unittest.TestCase):
    """CPCB CEMS Guidelines S.No. 2, with co-processing of wastes (pp. 63-66)."""

    @staticmethod
    def applicable(d, kiln):
        r = evaluate_applicability(CAT, d, AS_OF)
        return {c.rule_code: c.requirements[0]["value"] for c in r.by_point(kiln) if c.applicability == APPLICABLE}

    def test_new_plant_gets_only_the_co_processing_rows(self):
        d, kiln = cement_draft(pys=0.3, category="WITH_CO_PROCESSING")
        self.assertEqual(self.applicable(d, kiln), {"CEM-COP-KILN-PM-NEW": 30, "CEM-COP-KILN-SO2-PYS-MID": 700,
                                                     "CEM-COP-KILN-NOX-NEW": 600})

    def test_without_co_processing_plant_never_gets_co_processing_rows(self):
        d, kiln = cement_draft(pys=0.3)
        self.assertFalse([k for k in self.applicable(d, kiln) if k.startswith("CEM-COP-")])
        self.assertEqual(set(self.applicable(d, kiln)), {"CEM-KILN-PM-NEW", "CEM-KILN-SO2-PYS-MID", "CEM-KILN-NOX-NEW"})

    def test_commissioned_on_the_notification_date_counts_as_new(self):
        d, kiln = cement_draft(commissioned="2014-08-25", pys=0.3, category="WITH_CO_PROCESSING")
        self.assertEqual(self.applicable(d, kiln), {"CEM-COP-KILN-PM-NEW": 30, "CEM-COP-KILN-SO2-PYS-MID": 700,
                                                     "CEM-COP-KILN-NOX-NEW": 600})

    def test_old_plant_rows(self):
        cases = [("other_area", "ilc", 0.1, {"CEM-COP-KILN-PM-OLD-OTHER": 30, "CEM-COP-KILN-NOX-OLD-ILC": 800,
                                              "CEM-COP-KILN-SO2-PYS-LOW": 100}),
                 ("critically_polluted_area", "slc", 0.6, {"CEM-COP-KILN-PM-OLD-LISTED": 30,
                                                           "CEM-COP-KILN-NOX-OLD-OTHER": 1000,
                                                           "CEM-COP-KILN-SO2-PYS-HIGH": 1000})]
        for location, tech, pys, expected in cases:
            d, kiln = cement_draft(commissioned="2010-01-01", location=location, pys=pys,
                                   category="WITH_CO_PROCESSING")
            unit = next(u for u in d["process_units"] if u["process_category"] == "ROTARY_KILN")
            unit.setdefault("attributes", {})["kiln_technology"] = tech
            self.assertEqual(self.applicable(d, kiln), expected, location)


def food_draft(category, capacity):
    d = new_draft()
    d["company"].update(company_id="foodco", name="Food Co")
    d["site"].update(site_id="food_01", name="Food plant", state_rules="CPCB_MPCB",
                     geographic_state="Maharashtra", timezone="Asia/Kolkata")
    d["industry"].update(industry_code="FOOD_FRUIT_PROCESSING", plant_category=category,
                         production_capacity=capacity)
    d["process_units"], d["monitoring_points"] = suggest_from_industry(d, CAT)
    etp = d["monitoring_points"][0]   # the ETP outlet from the template
    return d, etp["monitoring_point_id"]


class FoodProcessingTests(unittest.TestCase):
    """E(P) Rules 1986, Sch. I, S.No. 51: only rows with numeric standards are encoded."""

    @staticmethod
    def limits(category, capacity):
        d, etp = food_draft(category, capacity)
        r = evaluate_applicability(CAT, d, AS_OF)
        out = {}
        for c in r.by_point(etp):
            if c.applicability == APPLICABLE:
                req = c.requirements[0]
                out[req["parameter"]] = (req["min"], req["max"]) if req["kind"] == "range" else req["value"]
        return out

    def test_each_category_above_its_threshold(self):
        ph = (6.5, 8.5)
        expected = {
            ("SOFT_DRINKS", 0.5): {"pH": ph, "TSS": 100, "OIL_GREASE": 10, "BOD": 30},
            ("FRUIT_VEGETABLES", 0.5): {"pH": ph, "TSS": 50, "OIL_GREASE": 10, "BOD": 30},
            ("BAKERY_BREAD_BISCUIT", 25): {"pH": ph, "BOD": 200},
            ("BAKERY_BISCUIT", 10): {"pH": ph, "BOD": 300},
            ("CONFECTIONERIES", 4): {"pH": ph, "TSS": 50, "OIL_GREASE": 10, "BOD": 30},
        }
        for (category, capacity), limits in expected.items():
            self.assertEqual(self.limits(category, capacity), limits, category)

    def test_septic_tank_bands_get_no_rule(self):
        for category, capacity in [("SOFT_DRINKS", 0.4), ("FRUIT_VEGETABLES", 0.3), ("BAKERY_BREAD_BISCUIT", 19),
                                   ("BAKERY_BISCUIT", 9.9), ("CONFECTIONERIES", 3.9)]:
            self.assertEqual(self.limits(category, capacity), {}, category)

    def test_missing_capacity_is_asked_in_step_2(self):
        d, _ = food_draft("CONFECTIONERIES", None)
        self.assertIn("production_capacity", {m["attribute"] for m in missing_builtin_attributes(CAT, d, AS_OF)})


class ReviewAndExportTests(unittest.TestCase):
    def setUp(self):
        self.d, self.kiln = cement_draft(pys=0.3)
        self.report = evaluate_applicability(CAT, self.d, AS_OF)

    def test_confirm_without_ack_and_unresolved_cannot_be_confirmed(self):
        c = by_rule(self.report, self.kiln, "CEM-KILN-PM-NEW")
        self.assertEqual(set_decision(self.d, c, "confirmed", "Reviewer"), [])    # no acknowledgement needed
        self.assertEqual(c.warnings, [])
        d2, kiln2 = cement_draft()
        r2 = evaluate_applicability(CAT, d2, AS_OF)
        unresolved = next(c for c in r2.by_point(kiln2) if c.applicability == UNRESOLVED)
        self.assertTrue(set_decision(d2, unresolved, "confirmed", "R", acknowledged_unverified=True))
        self.assertTrue(set_decision(d2, unresolved, "deferred", "R"))            # note required
        self.assertEqual(set_decision(d2, unresolved, "deferred", "R", note="lab result pending"), [])

    def test_decision_goes_stale_when_inputs_change(self):
        c = by_rule(self.report, self.kiln, "CEM-KILN-SO2-PYS-MID")
        set_decision(self.d, c, "confirmed", "R", acknowledged_unverified=True)
        self.assertEqual(decision_state(self.d, c), "confirmed")
        self.d["site_attributes"]["limestone_pyritic_sulphur_pct"] = 0.6
        r2 = evaluate_applicability(CAT, self.d, AS_OF)
        self.assertEqual(r2.get(c.key).applicability, NOT_APPLICABLE)
        high = by_rule(r2, self.kiln, "CEM-KILN-SO2-PYS-HIGH")
        self.assertEqual(decision_state(self.d, high), "pending")

    def _confirm_all(self):
        for c in self.report.needing_decision():
            if c.applicability == APPLICABLE:
                set_decision(self.d, c, "confirmed", "R", acknowledged_unverified=True)
            else:
                set_decision(self.d, c, "deferred", "R", note="n/a")
        self.assertEqual(review_summary(self.d, self.report)["blocking"], [])
        return build_assignments(self.d, self.report)

    def test_real_device_rejects_synthetic_layout(self):
        assignments = self._confirm_all()
        self.d["devices"] = [blank_device()]
        with self.assertRaises(ValueError):
            add_channels_for_targets(self.d, self.d["devices"][0]["device_id"],
                                     measured_targets(self.d, assignments, CAT), synthetic=True)
        add_channels_for_targets(self.d, self.d["devices"][0]["device_id"],
                                 measured_targets(self.d, assignments, CAT))
        msgs = [i.message for i in validate_step7(self.d, CAT, assignments) if i.severity == "error"]
        self.assertTrue(any("minute_addr is required" in m for m in msgs))   # never inferred

    def test_export_round_trip_through_collector_loader(self):
        assignments = self._confirm_all()
        targets = measured_targets(self.d, assignments, CAT)
        self.assertNotIn("STACK_HEIGHT", {t["parameter"] for t in targets})
        dev = blank_device()
        dev["simulated"] = True
        self.d["devices"] = [dev]
        add_channels_for_targets(self.d, dev["device_id"], targets, synthetic=True)
        self.d["review"].update(reviewer="R", approved=True)
        issues = validate_all(self.d, CAT, self.report, required_attributes(CAT, self.d, AS_OF),
                              missing_builtin_attributes(CAT, self.d, AS_OF), assignments, ["CPCB_MPCB"])
        self.assertEqual([i.message for i in issues if i.severity == "error"], [])
        name, device_dict, site_dict, _ = export_legacy_files(self.d, CAT, assignments)
        device_text = yaml.safe_dump(device_dict)
        self.assertNotIn("max", device_text.replace("max_", ""))      # no limits in device config
        for ch in site_dict["channels"]:                                # ...nor in site channels
            self.assertFalse({"min", "max"} & set(ch), ch)
            self.assertTrue(ch.get("limit_ref"))
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, f"{name}.yaml").write_text(device_text, encoding="utf-8")
            Path(tmp, "site.yaml").write_text(yaml.safe_dump(site_dict, sort_keys=False), encoding="utf-8")
            profile = load_site_profile(Path(tmp, "site.yaml"))
            limits = site_channel_limits(Path(tmp, "site.yaml"), profile=profile, catalogue=CAT)
        pm = next(ch for ch in profile.channels if ch.parameter == "PM")
        so2 = next(ch for ch in profile.channels if ch.parameter == "SO2")
        self.assertEqual((pm.station_id, pm.station_type, pm.max_val), (self.kiln, "STACK", None))
        pm_lim, so2_lim = limits[(self.kiln, "PM")], limits[(self.kiln, "SO2")]
        self.assertEqual((pm_lim.max, pm_lim.source, pm_lim.rule_code), (30.0, SOURCE_CONFIRMED, "CEM-KILN-PM-NEW"))
        self.assertEqual((so2_lim.max, so2_lim.rule_code), (700.0, "CEM-KILN-SO2-PYS-MID"))
        self.assertEqual(profile.profile_version, 2)
        self.assertEqual(len(site_dict["onboarding"]["compliance_assignments"]), len(assignments))


class ParameterTickTests(unittest.TestCase):
    """Step 6: ticked = monitored at this factory (rule confirmed); unticked = factory setting."""

    def sync(self, d):
        r = evaluate_applicability(CAT, d, AS_OF)
        rows = sync_selection(d, r)
        return r, rows, build_assignments(d, r)

    @staticmethod
    def params(assignments):
        return {a["parameter"]: a["requirement"]["value"] for a in assignments}

    def test_all_parameters_start_ticked_and_confirmed(self):
        d, kiln = cement_draft(pys=0.3)
        _, rows, asg = self.sync(d)
        self.assertEqual({r["parameter"] for r in rows if r["monitored"]}, {"PM", "SO2", "NOx"})
        self.assertEqual(self.params(asg), {"PM": 30, "SO2": 700, "NOx": 600})
        self.assertEqual(validate_step6(d, evaluate_applicability(CAT, d, AS_OF), CAT), [])

    def test_unticked_parameter_gets_no_limit_and_no_channel(self):
        d, kiln = cement_draft(pys=0.3)
        self.sync(d)
        set_monitored(d, kiln, "NOx", False)
        _, rows, asg = self.sync(d)
        self.assertEqual(self.params(asg), {"PM": 30, "SO2": 700})
        self.assertEqual(d["not_monitored"], {kiln: ["NOx"]})
        dev = blank_device()
        dev["simulated"] = True
        d["devices"] = [dev]
        add_channels_for_targets(d, dev["device_id"], measured_targets(d, asg, CAT), synthetic=True)
        self.assertEqual(sorted(m["parameter"] for m in d["mappings"]), ["PM", "SO2"])
        nox = next(r for r in rows if r["parameter"] == "NOx")
        self.assertFalse(nox["monitored"])
        # unticked is a factory setting, not a decision on the rule
        self.assertNotIn("rejected", {v["decision"] for v in d["decisions"].values()})

    def test_untick_survives_a_change_in_the_answers(self):
        d, kiln = cement_draft(pys=0.3)
        set_monitored(d, kiln, "SO2", False)
        self.sync(d)
        d["site_attributes"]["limestone_pyritic_sulphur_pct"] = 0.6
        _, rows, asg = self.sync(d)
        self.assertFalse(next(r for r in rows if r["parameter"] == "SO2")["monitored"])
        self.assertNotIn("SO2", self.params(asg))

    def test_changed_limit_stays_ticked_and_is_shown(self):
        d, kiln = cement_draft(pys=0.3)
        self.sync(d)
        d["site_attributes"]["limestone_pyritic_sulphur_pct"] = 0.6
        _, rows, asg = self.sync(d)
        so2 = next(r for r in rows if r["parameter"] == "SO2")
        self.assertEqual((so2["monitored"], so2["limit_text"], so2["changed_from"]),
                         (True, "≤ 1000 mg/Nm3", "≤ 700 mg/Nm3"))
        self.assertEqual(self.params(asg)["SO2"], 1000)          # only the new limit is assigned

    def test_missing_answer_blocks_only_while_ticked(self):
        d, kiln = cement_draft(pys=None)
        r, rows, _ = self.sync(d)
        msgs = [i.message for i in validate_step6(d, r, CAT) if i.severity == "error"]
        self.assertEqual(len(msgs), 1)
        self.assertIn("Pyritic sulphur in limestone", msgs[0])
        set_monitored(d, kiln, "SO2", False)
        r, _, _ = self.sync(d)
        self.assertEqual([i for i in validate_step6(d, r, CAT) if i.severity == "error"], [])

    def test_several_limits_need_a_choice(self):
        cat = load_catalogue()
        cat.rules["STATE-KILN-PM"] = {**cat.rules["CEM-KILN-PM-NEW"], "rule_code": "STATE-KILN-PM",
                                      "authority_level": "state_specific"}
        d, kiln = cement_draft(pys=0.3)
        r = evaluate_applicability(cat, d, AS_OF)
        rows = sync_selection(d, r)
        pm = next(x for x in rows if x["parameter"] == "PM")
        self.assertEqual(pm["state"], "choose")
        self.assertNotIn("PM", self.params(build_assignments(d, r)))
        self.assertTrue(any("Choose which limit" in m for _, m in selection_issues(d, rows)))
        d["limit_choice"] = {f"{kiln}|PM": "STATE-KILN-PM"}
        sync_selection(d, r)
        pm_asg = [a for a in build_assignments(d, r) if a["parameter"] == "PM"]
        self.assertEqual([a["rule_code"] for a in pm_asg], ["STATE-KILN-PM"])

    def test_nothing_ticked_is_an_error(self):
        d, kiln = cement_draft(pys=0.3)
        for p in ("PM", "SO2", "NOx"):
            set_monitored(d, kiln, p, False)
        _, rows, asg = self.sync(d)
        self.assertEqual(asg, [])
        self.assertIn(("error", "Tick at least one parameter."), selection_issues(d, rows))

    def test_older_draft_ticks_follow_existing_channels(self):
        d, kiln = cement_draft(pys=0.3)
        d["mappings"] = [{"device_id": "D", "channel_id": "C1", "monitoring_point_id": kiln,
                          "parameter": "PM", "unit": ""}]
        d.pop("not_monitored")
        d = normalize_draft(d)
        self.assertIsNone(d["not_monitored"])
        _, rows, asg = self.sync(d)
        self.assertEqual({r["parameter"] for r in rows if r["monitored"]}, {"PM"})
        self.assertEqual(set(self.params(asg)), {"PM"})

    def test_unticked_list_is_saved_in_the_site_file(self):
        d, kiln = cement_draft(pys=0.3)
        set_monitored(d, kiln, "NOx", False)
        _, _, asg = self.sync(d)
        self.assertEqual(onboarding_section(d, asg)["not_monitored"], {kiln: ["NOx"]})


def legacy_sugar_site(tmp: Path, discharge: str = "Disposal in Surface Water") -> Path:
    """A site written by the old one-page wizard: compliance limits copied into channel
    min/max and the deciding condition in site.conditions."""
    rows = []
    for i, (station, stype, param, unit) in enumerate([
            ("SUGAR_STACK", "STACK", "PM", "mg/Nm3"), ("SUGAR_ETP", "EFFLUENT", "TSS", "mg/L"),
            ("SUGAR_ETP", "EFFLUENT", "pH", "pH")]):
        r = _blank_row()
        base = i * 10
        r.update(station=station, type=stype, process="Boiler" if stype == "STACK" else "ETP",
                 parameter=param, pollutant=param, unit=unit, minute_addr=base, minute_status_addr=base + 2,
                 minute_ts_addr=base + 3, block_addr=base + 5, block_status_addr=base + 7, block_ts_addr=base + 8)
        rows.append(r)
    dev, site = build_configs(rows, "sugar_das", {"site_id": "sugar_old", "name": "Old Sugar", "state": "CPCB_MPCB",
                                                  "timezone": "Asia/Kolkata", "industries": "SUGAR",
                                                  "conditions": {"EFFLUENT": {"discharge_type": discharge}}},
                              {"type": "tcp", "host": "127.0.0.1", "port": 502})
    old_limits = {"PM": (None, 150.0), "TSS": (None, 30.0), "pH": (5.5, 8.5)}
    for ch in site["channels"]:
        lo, hi = old_limits[ch["parameter"]]
        if lo is not None:
            ch["min"] = lo
        ch["max"] = hi
    (tmp / "sugar_das.yaml").write_text(yaml.safe_dump(dev), encoding="utf-8")
    (tmp / "site.yaml").write_text(yaml.safe_dump(site, sort_keys=False), encoding="utf-8")
    return tmp / "site.yaml"


class SingleLimitSourceTests(unittest.TestCase):
    """Limits come only from the regulatory catalogue, never from site/device channels."""

    def test_old_channel_limits_are_not_a_fault_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = load_site_profile(legacy_sugar_site(Path(tmp)))
        tss = next(c for c in profile.channels if c.parameter == "TSS")
        self.assertEqual((tss.min_val, tss.max_val, tss.minute.max_val), (None, None, None))
        self.assertTrue(_in_range(tss.minute, 45.0))      # an exceedance is recorded, not dropped

    def test_instrument_range_is_still_honoured(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = legacy_sugar_site(Path(tmp))
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            raw["channels"][1].update(range_min=0, range_max=500)
            path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
            tss = next(c for c in load_site_profile(path).channels if c.parameter == "TSS")
        self.assertFalse(_in_range(tss.minute, 900.0))
        self.assertTrue(_in_range(tss.minute, 45.0))

    def test_unconfirmed_site_reads_catalogue_and_ignores_channel_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = legacy_sugar_site(Path(tmp), discharge="Disposal on Land")
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            raw["channels"][1]["max"] = 9999.0                  # a hand-typed value is ignored
            path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
            limits = site_channel_limits(path, catalogue=CAT)
        tss, pm, ph = limits[("SUGAR_ETP", "TSS")], limits[("SUGAR_STACK", "PM")], limits[("SUGAR_ETP", "pH")]
        self.assertEqual((tss.max, tss.source), (100.0, SOURCE_CANDIDATE))   # land disposal row
        self.assertIn("not yet confirmed", tss.source_label)
        self.assertEqual((pm.max, pm.max_inclusive), (150.0, False))         # "< 150"
        self.assertEqual((ph.min, ph.max), (5.5, 8.5))

    def test_import_export_keeps_addresses(self):
        from onboarding.drafts import draft_from_site
        with tempfile.TemporaryDirectory() as tmp:
            original = load_site_profile(legacy_sugar_site(Path(tmp)))
            d = draft_from_site(Path(tmp, "site.yaml"), CAT)
        name, dev, site, _ = export_legacy_files(d, CAT, [])
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, f"{name}.yaml").write_text(yaml.safe_dump(dev), encoding="utf-8")
            Path(tmp, "site.yaml").write_text(yaml.safe_dump(site), encoding="utf-8")
            rt = load_site_profile(Path(tmp, "site.yaml"))

        def key(c):
            return (c.station_id, c.parameter, c.minute.address, c.minute_ts.address,
                    c.block.address if c.block else None, c.minute.datatype, c.minute.word_order)
        self.assertEqual([key(c) for c in rt.channels], [key(c) for c in original.channels])
        r = evaluate_applicability(CAT, d)
        tss = [c for c in r.candidates if c.applicability == APPLICABLE and "TSS" in c.parameters]
        self.assertEqual(len(tss), 1)

    def test_exceedance_respects_strict_operator(self):
        lt150 = ChannelLimit(max=150.0, max_inclusive=False)
        self.assertEqual(is_exceedance(150.0, lt150), "above")
        self.assertIsNone(is_exceedance(150.0, ChannelLimit(max=150.0)))
        self.assertEqual(is_exceedance(5.0, ChannelLimit(min=5.5, max=8.5)), "below")

    def test_no_limit_file_outside_the_catalogue(self):
        root = Path(__file__).resolve().parent.parent
        self.assertFalse((root / "config" / "compliance" / "industries.yaml").exists())


class IndustryFieldsTests(unittest.TestCase):
    """Onboarding asks only the optional fields an industry's rules use."""

    def test_fields_follow_the_rules(self):
        from regulatory.fields import industry_fields
        self.assertEqual(industry_fields(CAT, "CEMENT"),
                         {"plant_category", "plant_commissioning_date"})
        self.assertEqual(industry_fields(CAT, "SUGAR"), set())
        self.assertEqual(industry_fields(CAT, None), set())

    def test_override_show_and_hide(self):
        import copy
        from regulatory.fields import industry_fields
        cat = copy.deepcopy(CAT)
        cat.industries["SUGAR"]["onboarding_fields"] = {"show": ["production_capacity"], "hide": []}
        cat.industries["CEMENT"]["onboarding_fields"] = {"show": [], "hide": ["plant_commissioning_date"]}
        self.assertEqual(industry_fields(cat, "SUGAR"), {"production_capacity"})
        self.assertNotIn("plant_commissioning_date", industry_fields(cat, "CEMENT"))

    def test_hidden_fields_are_not_validated(self):
        from onboarding.validation import validate_step2, validate_step4
        d = new_draft()
        d["industry"].update(industry_code="SUGAR", production_capacity=-5, commissioning_date="not a date")
        d["process_units"], d["monitoring_points"] = suggest_from_industry(d, CAT)
        self.assertEqual([i.message for i in validate_step2(d, CAT) if i.severity == "error"], [])
        self.assertEqual([i.message for i in validate_step4(d, CAT)], [])
        d["industry"]["industry_code"] = "CEMENT"
        self.assertTrue(any("Commissioning date" in i.message for i in validate_step2(d, CAT)))


class EvaluationTests(unittest.TestCase):
    REQ = {"kind": "limit", "operator": "LTE", "value": 30, "unit": "mg/Nm3", "limit_text": "≤ 30 mg/Nm3"}

    def test_results(self):
        ok = evaluate_requirement(self.REQ, 29.9, valid_samples=12, total_samples=15, min_valid_fraction=0.75)
        bad = evaluate_requirement(self.REQ, 30.1, valid_samples=12, total_samples=15, min_valid_fraction=0.75)
        low = evaluate_requirement(self.REQ, 10, valid_samples=5, total_samples=15, min_valid_fraction=0.75)
        none = evaluate_requirement(self.REQ, None, valid_samples=0, total_samples=15, min_valid_fraction=0.75)
        self.assertEqual([ok.result, bad.result, low.result, none.result],
                         [COMPLIANT, EXCEEDED, INSUFFICIENT_DATA, INSUFFICIENT_DATA])


if __name__ == "__main__":
    unittest.main()
