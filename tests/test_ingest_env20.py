"""Ingester with migration 003 applied (and without it): what is written, row by row.

A fake connection records the SQL batches; no database is touched.
"""
import json
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from gateway import ingester
from gateway.contract import PERIOD_1HOUR, PERIOD_1MIN, PERIOD_15MIN, SOURCE_COLLECTOR, Reading
from gateway.ingester import SCHEMA_ENV20, SCHEMA_LEGACY, SeenValues, schema_level, store_readings

TZ = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=TZ)
NOW = T0 + timedelta(hours=3)
ALL_TABLES = [("minute_values", "das_value"), ("das_block_values", "das_value"),
              ("hourly_values", "id"), ("ingestion_gaps", "id"), ("rejected_readings", "id")]


class Cursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append(sql)

    def fetchall(self):
        return self.conn.columns if self.conn.executed[-1] == ingester.SCHEMA_SQL else self.conn.last_rows

    def executemany(self, sql, rows):
        table = next(t for t in ("minute_values", "das_block_values", "hourly_values",
                                 "ingestion_gaps", "rejected_readings") if t in sql)
        self.conn.batches.append((table, sql, [dict(r) for r in rows]))


class Conn:
    def __init__(self, columns=()):
        self.columns = list(columns)
        self.last_rows = []
        self.executed, self.batches = [], []

    def cursor(self):
        return Cursor(self)

    def commit(self):
        pass

    def rows(self, table):
        return [r for t, _, batch in self.batches if t == table for r in batch]

    def sql(self, table):
        return [s for t, s, _ in self.batches if t == table]


def r(minute=0, value=10.0, flag="U", period=PERIOD_1MIN, **kw):
    return Reading(station_id="STACK_1", station_type="STACK", parameter="PM", unit="mg/Nm3",
                   period=period, start=T0 + timedelta(minutes=minute), value=value, flag=flag, **kw)


def store(conn, readings, seen=None, schema=SCHEMA_ENV20):
    return store_readings(conn, readings, 15, seen or SeenValues(), "S1", schema, now=NOW)


class SchemaLevelTests(unittest.TestCase):
    def test_all_additions_present_means_env20(self):
        self.assertEqual(schema_level(Conn(ALL_TABLES)), SCHEMA_ENV20)

    def test_anything_missing_means_legacy(self):
        self.assertEqual(schema_level(Conn(ALL_TABLES[:-1])), SCHEMA_LEGACY)
        self.assertEqual(schema_level(Conn()), SCHEMA_LEGACY)


class Env20Tests(unittest.TestCase):
    def test_the_das_number_is_kept_for_every_flag(self):
        conn = Conn()
        store(conn, [r(0, 9.5, "C", raw_status=1, sequence=42)])
        row = conn.rows("minute_values")[0]
        self.assertEqual((row["value"], row["status"], row["das_value"]), (None, "C", 9.5))
        self.assertEqual((row["raw_status"], row["sequence"], row["source"]), (1, 42, "das"))
        self.assertEqual(row["received_at"], NOW)

    def test_read_time_from_the_buffer_is_kept(self):
        conn = Conn()
        read_at = T0 + timedelta(seconds=70)
        store(conn, [r(0, received_at=read_at)])
        self.assertEqual(conn.rows("minute_values")[0]["received_at"], read_at)

    def test_not_a_number_is_stored_as_faulty(self):
        conn = Conn()
        store(conn, [r(0, float("nan"))])
        row = conn.rows("minute_values")[0]
        self.assertEqual((row["value"], row["status"], row["das_value"]), (None, "F", None))

    def test_hourly_values_are_stored_once(self):
        conn, seen = Conn(), SeenValues()
        store(conn, [r(0, 30.0, period=PERIOD_1HOUR)], seen)
        store(conn, [r(0, 30.0, period=PERIOD_1HOUR)], seen)
        rows = conn.rows("hourly_values")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["hour_start"], rows[0]["hour_end"], rows[0]["value"]),
                         (T0, T0 + timedelta(hours=1), 30.0))

    def test_gap_while_running_is_not_read(self):
        conn, seen = Conn(), SeenValues()
        store(conn, [r(0)], seen)
        store(conn, [r(4)], seen)
        gap = conn.rows("ingestion_gaps")[0]
        self.assertEqual((gap["period"], gap["gap_start"], gap["gap_end"], gap["missing"], gap["cause"]),
                         ("1m", T0 + timedelta(minutes=1), T0 + timedelta(minutes=3), 3, "not_read"))
        self.assertEqual(len(conn.rows("minute_values")), 5)       # F rows as before

    def test_gap_across_a_restart_is_collector_down(self):
        conn = Conn()
        conn.last_rows = []
        seen = SeenValues()
        seen.minute[("STACK_1", "PM")] = T0
        seen.from_db.add(("STACK_1", "PM", PERIOD_1MIN))            # as load_seen leaves it
        store(conn, [r(10)], seen)
        store(conn, [r(13)], seen)
        causes = [g["cause"] for g in conn.rows("ingestion_gaps")]
        self.assertEqual(causes, ["collector_down", "not_read"])

    def test_missing_blocks_are_recorded_as_a_gap(self):
        conn, seen = Conn(), SeenValues()
        store(conn, [r(0, 20.0, period=PERIOD_15MIN)], seen)
        store(conn, [r(45, 21.0, period=PERIOD_15MIN)], seen)
        gap = conn.rows("ingestion_gaps")[0]
        self.assertEqual((gap["period"], gap["missing"], gap["gap_start"]),
                         ("15m", 2, T0 + timedelta(minutes=15)))

    def test_future_and_misaligned_readings_are_refused_with_the_reason(self):
        conn = Conn()
        result = store(conn, [r(60 * 4), r(7, period=PERIOD_15MIN), r(0)])
        self.assertEqual((result["rejected"], result["minutes"]), (2, 1))
        reasons = [x["reason"] for x in conn.rows("rejected_readings")]
        self.assertIn("in the future", reasons[0])
        self.assertIn("not on a 15-minute boundary", reasons[1])
        self.assertEqual(json.loads(conn.rows("rejected_readings")[1]["payload"])["period"], "15m")

    def test_a_collector_value_never_replaces_a_das_value(self):
        conn = Conn()
        store(conn, [r(0, period=PERIOD_15MIN, source=SOURCE_COLLECTOR)])
        for sql in conn.sql("das_block_values"):
            self.assertIn("WHERE das_block_values.source <> 'das' OR EXCLUDED.source = 'das'", sql)


class LegacyTests(unittest.TestCase):
    def test_legacy_writes_the_old_columns_only(self):
        conn = Conn()
        store(conn, [r(0, 9.5, "C"), r(0, 20.0, period=PERIOD_15MIN)], schema=SCHEMA_LEGACY)
        self.assertEqual(conn.sql("minute_values"), [ingester.MINUTE_SQL])
        self.assertEqual(conn.sql("das_block_values"), [ingester.BLOCK_SQL])
        self.assertNotIn("das_value", conn.rows("minute_values")[0])

    def test_legacy_skips_hourly_values_and_writes_no_new_tables(self):
        conn, seen = Conn(), SeenValues()
        with self.assertLogs("ingester", "WARNING"):
            result = store(conn, [r(0, period=PERIOD_1HOUR), r(0), r(5)], seen, SCHEMA_LEGACY)
        self.assertEqual((result["hours"], result["minutes"]), (0, 6))
        self.assertEqual({t for t, _, _ in conn.batches}, {"minute_values"})


if __name__ == "__main__":
    unittest.main()
