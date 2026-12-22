import unittest
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd

from regulatory.limits import ChannelLimit
from tools.dashboard_data import (STATUS_EXCEEDANCE, STATUS_NO_DATA, STATUS_NO_LIMIT, STATUS_NORMAL,
                                  capture_pct, daily_table, dashboard_channels, expected_blocks, fy_bounds,
                                  fy_label, fy_start_year, low_days, mass_factor, media, month_bounds,
                                  monthly_table, most_polluted, of_medium, period_summary, plant_mass,
                                  plant_volume, top_days, value_status, yearly_table)

TZ = "Asia/Kolkata"


def ch(station, param, unit, stype="STACK"):
    return SimpleNamespace(station_id=station, station_type=stype, parameter=param, unit=unit, pollutant="")


def profile(*channels):
    return SimpleNamespace(channels=list(channels))


def raw_row(day, station, param, valid, value_sum, cal=0, maint=0, fault=0, cq_sum=None, paired=0,
            over=0, peak=None, peak_at=None, low=None, low_at=None):
    return {"over_blocks": over, "peak_value": peak, "peak_at": peak_at, "low_value": low, "low_at": low_at,
            "day": day, "station_id": station, "parameter_code": param, "blocks": valid + cal + maint + fault,
            "valid_blocks": valid, "calibration_blocks": cal, "maintenance_blocks": maint,
            "fault_blocks": fault, "value_sum": value_sum, "value_min": None, "value_max": None,
            "cq_sum": cq_sum, "paired_blocks": paired}


class CalendarTests(unittest.TestCase):
    def test_financial_year(self):
        self.assertEqual(fy_start_year(date(2026, 3, 31)), 2025)
        self.assertEqual(fy_start_year(date(2026, 4, 1)), 2026)
        self.assertEqual(fy_bounds(2025), (date(2025, 4, 1), date(2026, 3, 31)))
        self.assertEqual(fy_label(2025), "FY 2025-26")
        self.assertEqual(fy_label(2099), "FY 2099-00")

    def test_month_bounds(self):
        self.assertEqual(month_bounds(2026, 2), (date(2026, 2, 1), date(2026, 2, 28)))
        self.assertEqual(month_bounds(2026, 12), (date(2026, 12, 1), date(2026, 12, 31)))

    def test_expected_blocks_counts_only_finished_blocks(self):
        now = datetime(2026, 5, 10, 6, 7, tzinfo=ZoneInfo(TZ))
        self.assertEqual(expected_blocks(date(2026, 5, 9), TZ, now), 96)
        self.assertEqual(expected_blocks(date(2026, 5, 10), TZ, now), 24)
        self.assertEqual(expected_blocks(date(2026, 5, 11), TZ, now), 0)


class MassUnitTests(unittest.TestCase):
    def test_gas_mg_per_nm3_with_nm3_per_hour(self):
        factor, note = mass_factor("mg/Nm3", "Nm3/h")
        self.assertEqual(note, "")
        # 100 mg/Nm3 x 1,000,000 Nm3/h = 100 kg/h
        self.assertAlmostEqual(100 * 1_000_000 * factor, 100.0)

    def test_basis_mismatch_is_refused(self):
        factor, note = mass_factor("mg/Nm3", "m3/h")
        self.assertIsNone(factor)
        self.assertIn("volume bases", note)

    def test_effluent_mg_per_litre_with_m3_per_day(self):
        factor, _ = mass_factor("mg/L", "m3/d")
        # 30 mg/L x 2400 m3/d = 72 kg/d = 3 kg/h
        self.assertAlmostEqual(30 * 2400 * factor, 3.0)

    def test_unknown_units_are_refused(self):
        self.assertIsNone(mass_factor("ug/m3", "Nm3/h")[0])
        self.assertIsNone(mass_factor("mg/Nm3", "kg/h")[0])


class ChannelPairingTests(unittest.TestCase):
    def test_flow_pairing(self):
        p = profile(ch("K", "PM", "mg/Nm3"), ch("K", "FLOW", "Nm3/h"), ch("E", "BOD", "mg/L", "ETP"))
        chans = {c.parameter: c for c in dashboard_channels(p, {})}
        self.assertTrue(chans["FLOW"].is_flow)
        self.assertIsNotNone(chans["PM"].mass_factor)
        self.assertEqual(chans["PM"].flow_parameter, "FLOW")
        self.assertIsNone(chans["BOD"].mass_factor)
        self.assertEqual(chans["BOD"].mass_note, "no flow monitored at this station")

    def test_two_flow_channels_are_not_combined(self):
        p = profile(ch("K", "PM", "mg/Nm3"), ch("K", "FLOW", "Nm3/h"), ch("K", "flow", "Nm3/h"))
        pm = next(c for c in dashboard_channels(p, {}) if c.parameter == "PM")
        self.assertIsNone(pm.mass_factor)
        self.assertIn("several flow channels", pm.mass_note)


class DailyAndSummaryTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 5, 20, 12, 0, tzinfo=ZoneInfo(TZ))
        p = profile(ch("K", "PM", "mg/Nm3"), ch("K", "FLOW", "Nm3/h"), ch("K", "O2", "%"))
        limits = {("K", "PM"): ChannelLimit(max=30.0, limit_text="<= 30 mg/Nm3")}
        self.channels = dashboard_channels(p, limits)

    def table(self, rows, start=date(2026, 5, 1), end=date(2026, 5, 3)):
        return daily_table(pd.DataFrame(rows), self.channels, start, end, TZ, self.now)

    def test_daily_status(self):
        d = self.table([
            raw_row(date(2026, 5, 1), "K", "PM", 96, 96 * 20.0),        # avg 20 -> normal
            raw_row(date(2026, 5, 2), "K", "PM", 90, 90 * 45.0, cal=6),  # avg 45 -> exceedance
            raw_row(date(2026, 5, 1), "K", "O2", 96, 96 * 9.0),
        ])
        pm = d[d["parameter"] == "PM"].set_index("day")["status"]
        self.assertEqual(pm[date(2026, 5, 1)], STATUS_NORMAL)
        self.assertEqual(pm[date(2026, 5, 2)], STATUS_EXCEEDANCE)
        self.assertEqual(pm[date(2026, 5, 3)], STATUS_NO_DATA)
        o2 = d[(d["parameter"] == "O2") & (d["day"] == date(2026, 5, 1))]["status"].iloc[0]
        self.assertEqual(o2, STATUS_NO_LIMIT)

    def test_daily_table_skips_days_not_started(self):
        d = self.table([], start=date(2026, 5, 19), end=date(2026, 5, 22))
        self.assertEqual(sorted(set(d["day"])), [date(2026, 5, 19), date(2026, 5, 20)])

    def test_summary_and_tonnes(self):
        # 96 blocks of 20 mg/Nm3 x 500,000 Nm3/h -> 10 kg/h for 24 h = 0.24 t
        d = self.table([
            raw_row(date(2026, 5, 1), "K", "PM", 96, 96 * 20.0, cq_sum=96 * 20.0 * 500_000, paired=96),
            raw_row(date(2026, 5, 2), "K", "PM", 90, 90 * 45.0, cal=6),
        ])
        s = period_summary(d, self.channels).set_index("Parameter")
        self.assertEqual(s.loc["PM", "Days normal"], 1)
        self.assertEqual(s.loc["PM", "Days exceeded"], 1)
        self.assertEqual(s.loc["PM", "Days no valid data"], 1)
        self.assertAlmostEqual(s.loc["PM", "Period average"], (96 * 20 + 90 * 45) / 186, places=3)
        self.assertAlmostEqual(s.loc["PM", "Tonnes"], 0.24, places=6)
        # capture: 186 valid of (3 x 96 - 6 calibration)
        self.assertEqual(s.loc["PM", "Data capture %"], round(100 * 186 / 282, 1))
        self.assertTrue(pd.isna(s.loc["O2", "Tonnes"]))
        self.assertEqual(list(plant_mass(s.reset_index())["Parameter"]), ["PM"])
        self.assertEqual(s.loc["PM", "Mass unit"], "t")

    def test_capture_pct_without_denominator(self):
        self.assertIsNone(capture_pct(0, 96, 48, 48))


def at(day, hh, mm):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=ZoneInfo(TZ))


class PeriodReportTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 5, 20, 12, 0, tzinfo=ZoneInfo(TZ))
        p = profile(ch("K", "PM", "mg/Nm3"), ch("E", "pH", "pH", "ETP"))
        limits = {("K", "PM"): ChannelLimit(max=30.0, limit_text="<= 30 mg/Nm3"),
                  ("E", "pH"): ChannelLimit(min=6.0, max=9.0, limit_text="6 - 9")}
        self.channels = dashboard_channels(p, limits)
        self.pm, self.ph = self.channels

    def test_value_status_handles_ranges(self):
        self.assertEqual(value_status(20, self.pm), "Within limit")
        self.assertEqual(value_status(31, self.pm), "Above limit")
        self.assertEqual(value_status(5.5, self.ph), "Below limit")
        self.assertEqual(value_status(9.5, self.ph), "Above limit")
        self.assertEqual(value_status(7, self.ph), "Within limit")
        self.assertIsNone(value_status(None, self.pm))

    def test_peaks_counts_and_high_values(self):
        d1, d2, d3 = date(2025, 3, 30), date(2025, 4, 2), date(2026, 4, 5)
        rows = [
            raw_row(d1, "K", "PM", 96, 96 * 10.0, over=0, peak=20.0, peak_at=at(d1, 9, 0)),
            raw_row(d2, "K", "PM", 96, 96 * 40.0, over=60, peak=70.0, peak_at=at(d2, 14, 15)),
            raw_row(d3, "K", "PM", 96, 96 * 20.0, over=5, peak=45.0, peak_at=at(d3, 3, 30)),
        ]
        d = daily_table(pd.DataFrame(rows), self.channels, d1, d3, TZ, self.now)
        s = period_summary(d, self.channels).set_index("Parameter")
        self.assertEqual(s.loc["PM", "Peak"], 70.0)
        self.assertEqual(s.loc["PM", "Peak time"].strftime("%Y-%m-%d %H:%M"), "2025-04-02 14:15")
        self.assertEqual(s.loc["PM", "Peak status"], "Above limit")
        self.assertEqual(s.loc["PM", "15-min values above limit"], 65)
        self.assertEqual(s.loc["PM", "Share above limit %"], round(100 * 65 / 288, 1))
        self.assertTrue(pd.isna(s.loc["pH", "Peak"]))                 # no data at all

        top = top_days(d, self.pm, 2)
        self.assertEqual(list(top["Peak"]), [70.0, 45.0])
        self.assertEqual(list(top["Peak time"]), ["14:15", "03:30"])

        worst_day = most_polluted(d, self.pm, "day")
        self.assertEqual(worst_day["label"], "02 Apr 2025")
        self.assertEqual(most_polluted(d, self.pm, "month")["label"], "Apr 2025")
        self.assertIsNone(most_polluted(d, self.ph, "day"))

        m = monthly_table(d)
        apr25 = m[(m["parameter"] == "PM") & (m["month"] == pd.Timestamp("2025-04-01"))].iloc[0]
        self.assertEqual(apr25["over_blocks"], 60)
        self.assertEqual(apr25["peak"], 70.0)

        y = yearly_table(d)
        pm = y[y["parameter"] == "PM"].set_index("fy_label")
        self.assertAlmostEqual(pm.loc["FY 2024-25", "avg"], 10.0)    # 30 Mar 2025 is in FY 2024-25
        self.assertAlmostEqual(pm.loc["FY 2025-26", "avg"], 40.0)
        self.assertAlmostEqual(pm.loc["FY 2026-27", "avg"], 20.0)
        self.assertEqual(pm.loc["FY 2025-26", "change_pct"], 300.0)
        self.assertEqual(pm.loc["FY 2026-27", "change_pct"], -50.0)


class AirAndWaterTests(unittest.TestCase):
    """A sugar mill: stack PM (air) and ETP outlet pH / BOD / FLOW (water)."""

    def setUp(self):
        prof = profile(ch("S", "PM", "mg/Nm3"), ch("S", "FLOW", "Nm3/h"),
                       ch("E", "pH", "pH", "EFFLUENT"), ch("E", "BOD", "mg/L", "EFFLUENT"),
                       ch("E", "FLOW", "m3/h", "EFFLUENT"))
        limits = {("S", "PM"): ChannelLimit(max=150.0, limit_text="< 150"),
                  ("E", "pH"): ChannelLimit(min=5.5, max=8.5, limit_text="5.5 - 8.5"),
                  ("E", "BOD"): ChannelLimit(max=30.0, limit_text="<= 30")}
        self.channels = dashboard_channels(prof, limits)
        self.now = datetime(2026, 5, 20, 12, 0, tzinfo=ZoneInfo(TZ))

    def test_channels_split_by_medium(self):
        self.assertEqual(media(self.channels), ["Air", "Water"])
        self.assertEqual([c.parameter for c in of_medium(self.channels, "Water")], ["pH", "BOD", "FLOW"])
        self.assertEqual([c.parameter for c in of_medium(self.channels, "Air")], ["PM", "FLOW"])
        # each pollutant pairs with the flow meter of its own station
        bod = next(c for c in self.channels if c.parameter == "BOD")
        self.assertEqual((bod.flow_unit, bod.mass_note), ("m3/h", ""))
        ph = next(c for c in self.channels if c.parameter == "pH")
        self.assertIsNone(ph.mass_factor)          # pH has no load
        self.assertEqual(media(of_medium(self.channels, "Air")), ["Air"])

    def test_effluent_load_in_kg_and_volume(self):
        water = of_medium(self.channels, "Water")
        day = date(2026, 5, 1)
        # 96 blocks of BOD 20 mg/L x flow 40 m3/h: 40 m3/h x 24 h = 960 m3; 20 g/m3 x 960 m3 = 19.2 kg
        raw = pd.DataFrame([
            raw_row(day, "E", "BOD", 96, 96 * 20.0, cq_sum=96 * 20.0 * 40.0, paired=96),
            raw_row(day, "E", "FLOW", 96, 96 * 40.0),
            raw_row(day, "E", "pH", 96, 96 * 7.0, low=5.0, peak=7.5),
        ])
        d = daily_table(raw, water, day, day, TZ, self.now)
        s = period_summary(d, water).set_index("Parameter")
        self.assertAlmostEqual(s.loc["BOD", "Mass"], 19.2, places=6)
        self.assertEqual(s.loc["BOD", "Mass unit"], "kg")
        self.assertAlmostEqual(s.loc["BOD", "Tonnes"], 0.019, places=3)
        self.assertAlmostEqual(s.loc["FLOW", "Volume m3"], 960.0)
        self.assertAlmostEqual(plant_volume(s.reset_index()), 960.0)
        self.assertEqual(list(plant_mass(s.reset_index())["Mass unit"]), ["kg"])

    def test_no_effluent_flow_meter(self):
        prof = profile(ch("E", "BOD", "mg/L", "EFFLUENT"))
        chans = dashboard_channels(prof, {})
        self.assertEqual(chans[0].mass_note, "no flow monitored at this station")
        day = date(2026, 5, 1)
        d = daily_table(pd.DataFrame([raw_row(day, "E", "BOD", 96, 96 * 20.0)]), chans, day, day, TZ, self.now)
        s = period_summary(d, chans)
        self.assertIsNone(plant_volume(s))
        self.assertTrue(pd.isna(s.loc[0, "Mass"]))

    def test_ph_low_value_is_a_breach_with_its_time(self):
        water = of_medium(self.channels, "Water")
        ph = next(c for c in water if c.parameter == "pH")
        self.assertTrue(ph.is_range)
        d1, d2 = date(2026, 5, 1), date(2026, 5, 2)
        raw = pd.DataFrame([
            raw_row(d1, "E", "pH", 96, 96 * 7.0, low=6.8, low_at=at(d1, 3, 0), peak=7.2, peak_at=at(d1, 9, 0)),
            raw_row(d2, "E", "pH", 96, 96 * 6.9, over=4, low=4.9, low_at=at(d2, 14, 15), peak=7.4,
                    peak_at=at(d2, 10, 0)),
        ])
        d = daily_table(raw, [ph], d1, d2, TZ, self.now)
        s = period_summary(d, [ph]).iloc[0]
        self.assertEqual(s["Lowest status"], "Below limit")
        self.assertEqual(s["Lowest time"].strftime("%d %H:%M"), "02 14:15")
        self.assertEqual(s["Peak status"], "Within limit")
        self.assertEqual(s["Days exceeded"], 0)     # daily averages stay inside 5.5-8.5
        self.assertEqual(s["15-min values above limit"], 4)
        low = low_days(d, ph, 1)
        self.assertEqual(list(low["Lowest"]), [4.9])
        self.assertIn("15-min values outside limit", low.columns)


if __name__ == "__main__":
    unittest.main()


class SummaryLowestTests(unittest.TestCase):
    """'Summary by parameter': the lowest value only for parameters with a lower limit."""

    def summary(self, limits):
        chans = dashboard_channels(profile(*[ch("E", p, "mg/L", "EFFLUENT") for p in limits]),
                                   {("E", p): lim for p, lim in limits.items()})
        d1 = date(2026, 5, 1)
        now = datetime(2026, 5, 3, tzinfo=ZoneInfo(TZ))
        raw = pd.DataFrame([{**raw_row(d1, "E", p, 96, 96 * 7.0, low=4.9,
                                       low_at=datetime(2026, 5, 1, 3, tzinfo=ZoneInfo(TZ)), peak=9.0,
                                       peak_at=datetime(2026, 5, 1, 9, tzinfo=ZoneInfo(TZ))), "value_min": 4.9}
                            for p in limits])
        d = daily_table(raw, chans, d1, d1, TZ, now)
        from tools.dashboard import _styled_summary, _summary_view
        summary = period_summary(d, chans)
        shown = _styled_summary(summary).data
        self.assertFalse({"Average status", "Peak status", "Lowest status"} & set(shown.columns))
        view, statuses = _summary_view(summary)
        return pd.concat([view, statuses], axis=1).set_index("Parameter")

    def test_lowest_only_where_a_lower_limit_exists(self):
        v = self.summary({"pH": ChannelLimit(min=5.5, max=8.5), "BOD": ChannelLimit(max=30.0),
                          "DO": ChannelLimit(min=4.0)})
        self.assertEqual(v.loc["pH", "Lowest"], 4.9)
        self.assertEqual(v.loc["pH", "Lowest status"], "Below limit")
        self.assertTrue(pd.isna(v.loc["BOD", "Lowest"]))            # upper limit only: shown as "-"
        self.assertTrue(pd.isna(v.loc["BOD", "Lowest status"]))
        self.assertEqual(v.loc["BOD", "Peak"], 9.0)
        self.assertEqual(v.loc["DO", "Lowest"], 4.9)
        self.assertTrue(pd.isna(v.loc["DO", "Peak status"]))         # lower limit only: peak not coloured
        self.assertEqual(v.loc["DO", "Peak"], 9.0)

    def test_lowest_columns_hidden_without_any_lower_limit(self):
        v = self.summary({"BOD": ChannelLimit(max=30.0), "TSS": ChannelLimit(max=30.0)})
        self.assertNotIn("Lowest", v.columns.drop("Lowest status", errors="ignore"))
        self.assertNotIn("Lowest time", v.columns)
        self.assertIn("Peak", v.columns)
