"""Monitoring standards (country rules): rule math, build plans, dashboard basis, wording.

India (the default) must give exactly what it gave before standards existed.
"""
from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import yaml

from common.device_profile import load_site_profile
from common.standards import DEFAULT_STANDARD, Rule, list_standards, load_standard
from gateway.aggregator import _QUARTER_COND, build_plan, build_sql
from onboarding.legacy_config import build_configs
from tools import dashboard
from tools.dashboard_data import (DAILY_SQL, INDIA_BASIS, LOW_SQL, MASS_SQL, PEAK_SQL, STATUS_DAY_NOT_VALID,
                                  STATUS_NORMAL, DashChannel, _day_row, basis_sql, dashboard_basis)
from tools.reports import choice_label, default_report_period


def site(standard="india_cpcb", das_type="das_averages", n=0):
    return SimpleNamespace(standard=standard, das_type=das_type, period_minutes=n)


DAS = {1: ("das_averages", 0), 15: ("period_15m", 0), 60: ("period_1h", 0), 10: ("period_n", 10),
       30: ("period_n", 30), 5: ("period_n", 5)}


def plan(standard, das):
    t, n = DAS[das]
    return [tuple(s) for s in build_plan(site(standard, t, n), with_periods=True)]


class RuleTests(unittest.TestCase):
    def test_rule_math(self):
        self.assertEqual(Rule("max_missing", 5).min_valid(48), 43)          # EU day
        self.assertEqual(Rule("min_fraction", 0.75).min_valid(60), 45)      # China hour
        self.assertEqual(Rule("min_fraction", 0.75).min_valid(4), 3)
        self.assertEqual(Rule("min_fraction", 0.75).min_valid(24), 18)
        self.assertEqual(Rule("min_count", 3).min_valid(4), 3)              # India hour
        self.assertEqual(Rule("any").min_valid(96), 1)
        self.assertFalse(Rule("any").is_valid(0, 96))
        self.assertTrue(Rule("max_missing", 5).is_valid(43, 48))
        self.assertFalse(Rule("max_missing", 5).is_valid(42, 48))

    def test_four_standards_load_india_first(self):
        codes = list(list_standards())
        self.assertEqual(codes[0], DEFAULT_STANDARD)
        self.assertEqual(set(codes), {"india_cpcb", "eu_ied", "us_part60", "china_hj75"})
        period = {c: load_standard(c).compliance_period for c in codes}
        self.assertEqual(period, {"india_cpcb": "15m", "eu_ied": "30m", "us_part60": "1h", "china_hj75": "1h"})
        india = load_standard()
        self.assertEqual((india.hour.kind, india.hour.value, india.hour.source), ("min_count", 3, "15m"))
        self.assertEqual(india.day.kind, "any")                             # India day stays as today

    def test_unknown_standard_is_a_clear_error(self):
        with self.assertRaises(ValueError) as e:
            load_standard("mars")
        self.assertIn("india_cpcb", str(e.exception))

    def test_our_settings_are_marked(self):
        for code in ("eu_ied", "us_part60", "china_hj75"):
            self.assertTrue(load_standard(code).our_settings, code)


class PlanTests(unittest.TestCase):
    def test_india_builds_what_it_built_before(self):
        for das in DAS:
            self.assertTrue(all(step[4] is None for step in build_plan(
                site("india_cpcb", *DAS[das]), with_periods=True)), das)
        self.assertNotIn("1h", [s[1] for s in plan("india_cpcb", 15)])     # hours: 3 of 4 blocks, as before
        self.assertNotIn("1h", [s[1] for s in plan("india_cpcb", 1)])
        self.assertEqual(build_plan(site(), with_periods=False), [])

    def test_eu_day_from_half_hours(self):
        day = [s for s in build_plan(site("eu_ied", "period_15m"), True) if s.code == "1d"][0]
        self.assertEqual((day.source, day.expected, day.rule.kind, day.rule.value), ("P30", 48, "max_missing", 5))
        day = [s for s in build_plan(site("eu_ied", "period_n", 30), True) if s.code == "1d"][0]
        self.assertEqual(day.source, "N")                                  # the DAS's own 30-minute values
        day = [s for s in build_plan(site("eu_ied", "period_1h"), True) if s.code == "1d"][0]
        self.assertEqual(day.source, "1h")                                 # no half hours from a 1-hour DAS

    def test_us_hour_needs_each_quarter(self):
        hour = [s for s in build_plan(site("us_part60"), True) if s.code == "1h"][0]
        self.assertEqual((hour.source, hour.expected, hour.rule.kind), ("1m", 60, "each_quarter"))
        self.assertIn(_QUARTER_COND, build_sql("hourly_values", "1h", "1m", quarters=True))
        self.assertNotIn(_QUARTER_COND, build_sql("hourly_values", "1h", "1m"))
        hour = [s for s in build_plan(site("us_part60", "period_n", 30), True) if s.code == "1h"][0]
        self.assertEqual(hour.rule.kind, "min_fraction")                   # 30-min pieces have no quarters

    def test_china_hour_from_minutes(self):
        hour = [s for s in build_plan(site("china_hj75"), True) if s.code == "1h"][0]
        self.assertEqual((hour.source, hour.expected, hour.rule.min_valid(hour.expected)), ("1m", 60, 45))


class BasisTests(unittest.TestCase):
    def test_basis_per_standard(self):
        b, _ = dashboard_basis(site())
        self.assertEqual((b.code, b.table, b.extra, b.day_rule), ("15m", "das_block_values", "", None))
        b, _ = dashboard_basis(site("eu_ied", "period_15m"))
        self.assertEqual((b.code, b.table), ("30m", "period_values"))
        self.assertIn("period_code = '30m'", b.extra)
        b, _ = dashboard_basis(site("eu_ied", "period_n", 30))
        self.assertEqual(b.table, "das_period_values")
        b, _ = dashboard_basis(site("us_part60", "period_15m"))
        self.assertEqual((b.code, b.table), ("1h", "hourly_values"))

    def test_not_available_says_why(self):
        b, reason = dashboard_basis(site("eu_ied", "period_1h"))
        self.assertIsNone(b)
        self.assertIn("30-minute", reason)
        b, reason = dashboard_basis(site("india_cpcb", "period_n", 30))
        self.assertIsNone(b)

    def test_india_sql_is_unchanged(self):
        for tpl in (DAILY_SQL, PEAK_SQL, LOW_SQL, MASS_SQL):
            sql = basis_sql(tpl)
            self.assertEqual(sql, basis_sql(tpl, INDIA_BASIS))
            self.assertIn("das_block_values", sql)
            self.assertNotIn("period_code", sql)
            self.assertNotIn("{", sql.replace("%(", "").replace("{:", ""))   # every placeholder filled
        eu, _ = dashboard_basis(site("eu_ied", "period_15m"))
        self.assertIn("period_code = '30m'", basis_sql(DAILY_SQL, eu))

    def test_eu_day_with_too_many_missing_is_not_valid(self):
        eu, _ = dashboard_basis(site("eu_ied", "period_15m"))
        c = DashChannel("S1", "STACK", "PM", "mg/Nm3")
        row = {"blocks": 48, "value_sum": 420.0}
        bad = _day_row(date(2026, 1, 1), 48, c, {**row, "valid_blocks": 42}, basis=eu)
        self.assertEqual((bad["status"], bad["daily_avg"]), (STATUS_DAY_NOT_VALID, None))
        good = _day_row(date(2026, 1, 1), 48, c, {**row, "valid_blocks": 43}, basis=eu)
        self.assertNotEqual(good["status"], STATUS_DAY_NOT_VALID)
        self.assertAlmostEqual(good["daily_avg"], 420.0 / 43)
        india = _day_row(date(2026, 1, 1), 96, c, {**row, "valid_blocks": 1})   # India: any valid value
        self.assertNotEqual(india["status"], STATUS_DAY_NOT_VALID)
        self.assertNotEqual(STATUS_NORMAL, STATUS_DAY_NOT_VALID)


class WordingTests(unittest.TestCase):
    def tearDown(self):
        dashboard._BASIS.set(INDIA_BASIS)

    def test_india_text_unchanged_eu_says_30_min(self):
        text = "15-min values above limit"
        self.assertEqual(dashboard._t(text), text)
        self.assertEqual(dashboard._standard_note(), "")
        eu, _ = dashboard_basis(site("eu_ied", "period_15m"))
        dashboard._BASIS.set(eu)
        self.assertEqual(dashboard._t(text), "30-min values above limit")
        self.assertEqual(dashboard._t("each 15-minute block"), "each 30-minute value")
        self.assertIn("EU", dashboard._standard_note())
        self.assertIn("at most 5 values missing", dashboard._standard_note())


class ReportsDefaultTests(unittest.TestCase):
    def test_default_is_the_compliance_period(self):
        self.assertEqual(default_report_period(site("india_cpcb", "period_15m")), "15m")
        self.assertEqual(default_report_period(site("eu_ied", "period_15m")), "30m")
        self.assertEqual(default_report_period(site("us_part60", "period_15m")), "1h")
        self.assertEqual(default_report_period(site("eu_ied", "period_1h")), "1h")        # DAS cannot do 30m
        self.assertEqual(default_report_period(site("india_cpcb", "period_n", 10)), "10m")
        self.assertIn("(compliance period)", choice_label(site("eu_ied", "period_15m"), "30m"))


class OnboardingStandardTests(unittest.TestCase):
    ROW = {"station": "STACK_1", "type": "STACK", "parameter": "PM", "unit": "mg/Nm3",
           "datatype": "float32", "word_order": "ABCD", "status_map": "0:U,3:F", "minute_addr": 100,
           "minute_status_addr": 102, "minute_ts_addr": 103}
    SITE = {"site_id": "s_site", "name": "S site", "timezone": "Europe/Berlin"}
    CONN = {"type": "tcp", "host": "10.0.0.5", "port": 502}

    def test_standard_saved_and_loaded(self):
        device, s = build_configs([dict(self.ROW)], "DEV", {**self.SITE, "standard": "eu_ied"}, self.CONN)
        self.assertEqual(s["site"]["standard"], "eu_ied")
        tmp = tempfile.mkdtemp()
        Path(tmp, "DEV.yaml").write_text(yaml.safe_dump(device), encoding="utf-8")
        s["site"]["device"] = "DEV"
        Path(tmp, "site.yaml").write_text(yaml.safe_dump(s), encoding="utf-8")
        self.assertEqual(load_site_profile(Path(tmp, "site.yaml")).standard, "eu_ied")

    def test_india_file_unchanged_and_unknown_refused(self):
        _, s = build_configs([dict(self.ROW)], "DEV", {**self.SITE, "standard": "india_cpcb"}, self.CONN)
        self.assertNotIn("standard", s["site"])
        with self.assertRaises(ValueError) as e:
            build_configs([dict(self.ROW)], "DEV", {**self.SITE, "standard": "mars"}, self.CONN)
        self.assertIn("monitoring standard", str(e.exception))


if __name__ == "__main__":
    unittest.main()
