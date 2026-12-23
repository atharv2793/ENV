"""A DAS that publishes averages every N minutes (das_type period_n): Phase A.

Profile option, reading, adapter, ingester and schema level. Site files go to a temporary
folder, a fake register bank replaces the DAS and a fake connection replaces PostgreSQL.
"""
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from common.device_profile import das_period_minutes, load_site_profile
from common.periods import DAS_PERIOD_CHOICES, is_other_period, is_period, period_code, period_minutes
from core.profile_codec import profile_from_snapshot, profile_to_snapshot
from gateway import ingester
from gateway.adapters import make_adapter
from gateway.adapters.period import PeriodAdapter
from gateway.aggregator import block_keys, hour_keys
from gateway.contract import Reading
from gateway.ingester import (SCHEMA_ENV20, SCHEMA_ENV21, MigrationNeeded, SeenValues,
                              check_reading, schema_level, store_readings)
from tests.test_ingest_env20 import ALL_TABLES, Conn, Cursor
from tests.test_register_options import Bank, floats, u32

TZ = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=TZ)
NOW = T0 + timedelta(hours=3)
LAYOUT = {"stride": 6, "status_map": {0: "U", 3: "F"},
          "fields": {"block_value": 0, "block_status": 2, "block_ts": 3}}


def write_site(folder, das_type="period_n", period_minutes=10, layout=None):
    device = {"connection": {"type": "tcp", "host": "127.0.0.1", "port": 1502},
              "das_type": das_type, "layout": layout or LAYOUT}
    if period_minutes is not None:
        device["period_minutes"] = period_minutes
    Path(folder, "DEV.yaml").write_text(yaml.safe_dump({"device": device}), encoding="utf-8")
    site = {"site": {"site_id": "T1", "name": "Test", "device": "DEV"},
            "channels": [{"station": "STACK_1", "parameter": "PM", "type": "STACK",
                          "unit": "mg/Nm3", "index": 0}]}
    path = Path(folder, "site.yaml")
    path.write_text(yaml.safe_dump(site), encoding="utf-8")
    return load_site_profile(path)


class PeriodCodeTests(unittest.TestCase):
    def test_codes_round_trip(self):
        for n in DAS_PERIOD_CHOICES:
            self.assertEqual(period_minutes(period_code(n)), n)
        self.assertEqual((period_code(1), period_code(15), period_code(60)), ("1m", "15m", "1h"))

    def test_unsupported_lengths(self):
        for n in (7, 9, 45, 90, 0):
            with self.assertRaises(ValueError):
                period_code(n)
        for code in ("7m", "60m", "0m", "2h", "abc"):
            self.assertFalse(is_period(code), code)

    def test_other_periods_are_the_new_table_ones(self):
        self.assertEqual([c for c in ("1m", "5m", "10m", "15m", "30m", "1h") if is_other_period(c)],
                         ["5m", "10m", "30m"])


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_period_n_loads_with_its_minutes(self):
        p = write_site(self.tmp.name, period_minutes=10)
        self.assertEqual((p.das_type, p.period_minutes, das_period_minutes(p)), ("period_n", 10, 10))
        self.assertIsNotNone(p.channels[0].block)

    def test_period_minutes_required_and_checked(self):
        with self.assertRaisesRegex(ValueError, "needs period_minutes"):
            write_site(self.tmp.name, period_minutes=None)
        with self.assertRaisesRegex(ValueError, "divide one hour"):
            write_site(self.tmp.name, period_minutes=7)

    def test_period_n_needs_block_registers(self):
        with self.assertRaises(ValueError):
            write_site(self.tmp.name, layout={"stride": 4, "fields": {"minute_value": 0, "minute_ts": 2}})

    def test_other_types_unchanged(self):
        p = write_site(self.tmp.name, das_type="period_15m", period_minutes=None)
        self.assertEqual((p.period_minutes, das_period_minutes(p)), (0, 15))

    def test_codec_keeps_period_minutes(self):
        p = write_site(self.tmp.name, period_minutes=30)
        self.assertEqual(profile_from_snapshot(profile_to_snapshot(p)).period_minutes, 30)


class ReaderAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, n, start, now, status=0):
        p = write_site(self.tmp.name, period_minutes=n)
        bank = Bank(p, dict(enumerate(floats(42.0) + [status] + u32(int(start.timestamp())))))
        return p, bank

    def test_ten_minute_value_becomes_a_10m_reading(self):
        start = datetime(2026, 12, 23, 10, 10, tzinfo=TZ)
        p, bank = self.read(10, start, None)
        adapter = PeriodAdapter(p, bank)
        snap = adapter.read()
        self.assertEqual([(x.period, x.start, x.value, x.flag) for x in snap.readings],
                         [("10m", start, 42.0, "U")])
        self.assertIsInstance(make_adapter(p), PeriodAdapter)

    def test_sixty_and_fifteen_use_the_existing_codes(self):
        start = datetime(2026, 12, 23, 9, 0, tzinfo=TZ)
        for n, code in ((60, "1h"), (15, "15m")):
            p, bank = self.read(n, start, None)
            self.assertEqual([x.period for x in PeriodAdapter(p, bank).read().readings], [code])

    def test_health_uses_the_block_status(self):
        start = datetime(2026, 12, 23, 10, 0, tzinfo=TZ)
        p, bank = self.read(30, start, None, status=3)
        snap = PeriodAdapter(p, bank).read()
        self.assertEqual((snap.faulty_channels, snap.readings[0].flag), (1, "F"))

    def test_value_not_updating_is_reported(self):
        start = datetime(2026, 12, 23, 10, 0, tzinfo=TZ)
        p, bank = self.read(10, start, None)
        r = bank.read_channel(p.channels[0], start + timedelta(minutes=45))
        self.assertIn("not updating or DAS clock behind", r.error)
        r = bank.read_channel(p.channels[0], start + timedelta(minutes=15))
        self.assertIsNone(r.error)


def reading(minute, value=10.0, flag="U", period="10m"):
    return Reading(station_id="STACK_1", station_type="STACK", parameter="PM", unit="mg/Nm3",
                   period=period, start=T0 + timedelta(minutes=minute), value=value, flag=flag)


class PeriodConn(Conn):
    def cursor(self):
        return PeriodCursor(self)


class PeriodCursor(Cursor):
    def executemany(self, sql, rows):
        if "das_period_values" in sql:
            self.conn.batches.append(("das_period_values", sql, [dict(r) for r in rows]))
        else:
            super().executemany(sql, rows)


class IngestTests(unittest.TestCase):
    def store(self, readings, seen=None, schema=SCHEMA_ENV21):
        conn = PeriodConn()
        result = store_readings(conn, readings, 15, seen or SeenValues(), "S1", schema, now=NOW)
        return conn, result

    def test_ten_minute_values_go_to_das_period_values(self):
        conn, result = self.store([reading(0, 5.0), reading(10, 6.0, "M")])
        rows = conn.rows("das_period_values")
        self.assertEqual(result["periods"], 2)
        self.assertEqual([(x["period_minutes"], x["period_start"], x["period_end"], x["value"],
                           x["das_value"], x["status"]) for x in rows],
                         [(10, T0, T0 + timedelta(minutes=10), 5.0, 5.0, "U"),
                          (10, T0 + timedelta(minutes=10), T0 + timedelta(minutes=20), None, 6.0, "M")])

    def test_repeat_is_skipped_and_gap_is_recorded(self):
        seen = SeenValues()
        self.store([reading(0)], seen)
        conn, result = self.store([reading(0), reading(40)], seen)
        self.assertEqual(result["periods"], 1)
        gap = conn.rows("ingestion_gaps")[0]
        self.assertEqual((gap["period"], gap["gap_start"], gap["gap_end"], gap["missing"], gap["cause"]),
                         ("10m", T0 + timedelta(minutes=10), T0 + timedelta(minutes=30), 3, "not_read"))

    def test_off_slot_start_is_refused(self):
        conn, result = self.store([reading(5)])
        self.assertEqual((result["periods"], result["rejected"]), (0, 1))
        self.assertIn("10-minute boundary", conn.rows("rejected_readings")[0]["reason"])
        self.assertIsNone(check_reading(reading(30, period="30m"), 15, NOW))

    def test_without_migration_004_readings_wait(self):
        seen = SeenValues()
        with self.assertRaisesRegex(MigrationNeeded, "004_env21_any_period"):
            self.store([reading(0)], seen, schema=SCHEMA_ENV20)
        self.assertEqual(seen.period, {})

    def test_fifteen_and_hour_need_no_new_table(self):
        conn, result = self.store([reading(0, period="15m"), reading(0, period="1h")],
                                  schema=SCHEMA_ENV20)
        self.assertEqual((result["blocks"], result["hours"], result["periods"]), (1, 1, 0))


class SchemaAndAggregatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_schema_levels(self):
        new = [("das_period_values", "id"), ("period_values", "id")]
        self.assertEqual(schema_level(Conn(ALL_TABLES + new)), SCHEMA_ENV21)
        self.assertEqual(schema_level(Conn(ALL_TABLES + new[:1])), SCHEMA_ENV20)
        self.assertEqual(schema_level(Conn(ALL_TABLES)), SCHEMA_ENV20)
        self.assertIn("das_period_values", ingester.SCHEMA_SQL)

    def test_aggregator_leaves_n_minute_das_alone(self):
        for n, hours in ((10, False), (30, False), (60, False), (15, True)):
            p = write_site(self.tmp.name, period_minutes=n)
            self.assertEqual(block_keys(p), [], n)
            self.assertEqual(bool(hour_keys(p)), hours, n)


if __name__ == "__main__":
    unittest.main()


# ---- Phases B-D: building periods, reports, onboarding, simulator ----------------------

from common.periods import report_available, report_periods, unavailable_reason  # noqa: E402
from common.state_rules import load_data_rules  # noqa: E402
from gateway.aggregator import build_plan, build_sql  # noqa: E402
from onboarding.legacy_config import build_configs, das_options  # noqa: E402
from tests.test_sim_modes import Rig  # noqa: E402
from tools.validate_site import main_period, period_fit_warning  # noqa: E402


class ReportPeriodTests(unittest.TestCase):
    def test_owner_table(self):
        """Only whole multiples of what the DAS sends (decision 2026-12-23)."""
        cases = {1: "15m 30m 1h 8h 1d 1mo 1y", 10: "10m 30m 1h 8h 1d 1mo 1y",
                 15: "15m 30m 1h 8h 1d 1mo 1y", 30: "30m 1h 8h 1d 1mo 1y", 60: "1h 8h 1d 1mo 1y"}
        for das, expected in cases.items():
            got = [c for c in report_periods(das) if c != "1m" and report_available(c, das)]
            self.assertEqual(" ".join(got), expected, das)
        self.assertTrue(report_available("1m", 1))
        self.assertFalse(report_available("1m", 10))

    def test_reasons(self):
        self.assertIn("shorter period cannot be made", unavailable_reason("15m", 30))
        self.assertIn("do not fit evenly", unavailable_reason("15m", 10))
        self.assertIsNone(unavailable_reason("1d", 30))
        self.assertEqual(report_periods(10)[:2], ["1m", "10m"])


class BuildPlanTests(unittest.TestCase):
    def site(self, das_type, n=0):
        return SimpleNamespace(das_type=das_type, period_minutes=n)

    def plan(self, das_type, n=0):
        return [tuple(st[:4]) for st in build_plan(self.site(das_type, n), True)]

    def test_what_is_built(self):
        tail = [("period_values", "8h", "1h", 8), ("period_values", "1d", "1h", 24)]
        self.assertEqual(self.plan("das_averages"), [("period_values", "30m", "1m", 30)] + tail)
        self.assertEqual(self.plan("period_15m"), [("period_values", "30m", "15m", 2)] + tail)
        self.assertEqual(self.plan("period_n", 10), [("hourly_values", "1h", "N", 6),
                                                     ("period_values", "30m", "N", 3)] + tail)
        self.assertEqual(self.plan("period_n", 5), [("das_block_values", "15m", "N", 3),
                                                    ("hourly_values", "1h", "N", 12),
                                                    ("period_values", "30m", "N", 6)] + tail)
        self.assertEqual(self.plan("period_n", 30), [("hourly_values", "1h", "N", 2)] + tail)
        self.assertEqual(self.plan("period_n", 20), [("hourly_values", "1h", "N", 3)] + tail)
        self.assertEqual(self.plan("period_1h"), tail)
        self.assertEqual(build_plan(self.site("period_n", 10), False), [])

    def test_validity_counts(self):
        rules = load_data_rules("Asia/Kolkata")
        self.assertEqual([rules.period_min_valid(c, e) for c, e in
                          (("1h", 6), ("30m", 30), ("30m", 2), ("8h", 8), ("1d", 24), ("1mo", 31))],
                         [5, 23, 2, 6, 18, 24])

    def test_sql_never_overwrites_das_values(self):
        for target, code, source in (("period_values", "1d", "1h"), ("hourly_values", "1h", "N"),
                                     ("das_block_values", "15m", "N")):
            sql = build_sql(target, code, source)
            self.assertIn(f"WHERE {target}.source <> 'das'", sql)
        self.assertIn("period_minutes = %(n)s", build_sql("hourly_values", "1h", "N"))


class OnboardingTests(unittest.TestCase):
    ROW = {"station": "STACK_1", "type": "STACK", "parameter": "PM", "unit": "mg/Nm3",
           "datatype": "float32", "word_order": "ABCD", "status_map": "0:U,3:F",
           "block_addr": 100, "block_status_addr": 102, "block_ts_addr": 103}
    SITE = {"site_id": "n_site", "name": "N site", "timezone": "Asia/Kolkata"}
    CONN = {"type": "tcp", "host": "10.0.0.5", "port": 502}

    def test_every_n_minutes_exports_and_loads(self):
        device, site = build_configs([dict(self.ROW)], "DEV", self.SITE,
                                     {**self.CONN, "das_type": "period_n", "period_minutes": "10.0"})
        self.assertEqual((device["device"]["das_type"], device["device"]["period_minutes"]),
                         ("period_n", 10))
        tmp = tempfile.mkdtemp()
        Path(tmp, "DEV.yaml").write_text(yaml.safe_dump(device), encoding="utf-8")
        site["site"]["device"] = "DEV"
        Path(tmp, "site.yaml").write_text(yaml.safe_dump(site), encoding="utf-8")
        p = load_site_profile(Path(tmp, "site.yaml"))
        self.assertEqual((p.das_type, p.period_minutes, p.channels[0].block.address), ("period_n", 10, 100))
        self.assertEqual(main_period(p), ("10-minute value", "block"))

    def test_n_is_required_and_checked(self):
        with self.assertRaisesRegex(ValueError, "needs period_minutes"):
            das_options({"das_type": "period_n"})
        with self.assertRaisesRegex(ValueError, "divide one hour"):
            das_options({"das_type": "period_n", "period_minutes": "7"})
        self.assertEqual(das_options({"das_type": "period_15m", "period_minutes": "10"})["period_minutes"], 0)

    def test_wrong_n_is_spotted_in_the_live_test(self):
        p = SimpleNamespace(das_type="period_n", period_minutes=10)
        self.assertIn("does not fit 10-minute", period_fit_warning(p, datetime(2026, 12, 23, 10, 15, tzinfo=TZ)))
        self.assertIsNone(period_fit_warning(p, datetime(2026, 12, 23, 10, 20, tzinfo=TZ)))


class SimulatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def published(self, n, start, end, value=lambda t: 10.0):
        rig = Rig(self.tmp.name, "period_n", period_minutes=n, value=value)
        seen = {}
        for x in rig.run(start, end):
            seen[(x.period, x.start)] = (x.value, x.flag)
        return seen

    def test_ten_minute_das_end_to_end(self):
        t = datetime(2026, 12, 23, 10, 0, tzinfo=TZ)
        seen = self.published(10, t, t + timedelta(minutes=41))
        self.assertEqual(sorted(k[1].strftime("%H:%M") for k in seen if k[0] == "10m"),
                         ["10:00", "10:10", "10:20", "10:30"])
        self.assertTrue(all(v == (10.0, "U") for v in seen.values()))
        self.assertFalse(any(k[0] in ("1m", "15m") for k in seen))

    def test_thirty_and_sixty(self):
        t = datetime(2026, 12, 23, 10, 0, tzinfo=TZ)
        self.assertIn(("30m", t), self.published(30, t, t + timedelta(minutes=31)))
        self.assertIn(("1h", t), self.published(60, t, t + timedelta(minutes=61)))

    def test_mostly_missing_period_is_not_valid(self):
        t = datetime(2026, 12, 23, 10, 0, tzinfo=TZ)
        seen = self.published(10, t, t + timedelta(minutes=21),
                              value=lambda x: None if x.minute in (12, 13, 14, 15) else 10.0)
        self.assertEqual(seen[("10m", t)], (10.0, "U"))
        self.assertEqual(seen[("10m", t + timedelta(minutes=10))][1], "F")    # 6 of 10 < 8
