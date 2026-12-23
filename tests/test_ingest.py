"""What the collector writes to the database for each kind of DAS reading.

These tests pin today's behaviour (written before the new reading path existed), so the
standard-reading path must produce exactly the same rows. A fake connection records the
SQL batches instead of touching a database.
"""
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from gateway import collector
from gateway.modbus_source import ChannelReading

TZ = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 23, 10, 0, tzinfo=TZ)


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def executemany(self, sql, rows):
        table = "minute" if "minute_values" in sql else "block" if "das_block_values" in sql else "other"
        self.conn.batches.append((table, [dict(r) for r in rows]))


class FakeConn:
    def __init__(self):
        self.batches = []
        self.commits = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rows(self, table):
        return [r for t, batch in self.batches if t == table for r in batch]


def reading(minute=None, value=10.0, status="U", block=None, block_value=20.0, block_status="U",
            station="STACK_1", parameter="PM"):
    return ChannelReading(
        station_id=station, station_type="STACK", parameter=parameter, unit="mg/Nm3",
        minute_start=minute, minute_value=value if minute else None,
        minute_status=status if minute else "F",
        block_start=block, block_value=block_value if block else None,
        block_status=block_status if block else "",
        error=None,
    )


def minute_rows(conn):
    return [(r["minute_ts"], r["value"], r["status"], r["valid"]) for r in conn.rows("minute")]


def block_rows(conn):
    return [(r["block_start"], r["block_end"], r["value"], r["status"]) for r in conn.rows("block")]


class StoreNewValuesTests(unittest.TestCase):
    def store(self, conn, readings, seen):
        return collector.store_new_values(conn, readings, 15, seen, "S1")

    def test_each_new_minute_is_stored_once(self):
        conn, seen = FakeConn(), collector.SeenValues()
        r1 = self.store(conn, [reading(T0, 10.0)], seen)
        r2 = self.store(conn, [reading(T0, 10.0)], seen)              # same minute read again
        r3 = self.store(conn, [reading(T0 + timedelta(minutes=1), 11.0)], seen)
        self.assertEqual(minute_rows(conn), [(T0, 10.0, "U", 1),
                                             (T0 + timedelta(minutes=1), 11.0, "U", 1)])
        self.assertEqual((r1["minutes"], r2["minutes"], r3["minutes"]), (1, 0, 1))
        row = conn.rows("minute")[0]
        self.assertEqual((row["site_id"], row["station_id"], row["station_type"], row["parameter"],
                          row["unit"]), ("S1", "STACK_1", "STACK", "PM", "mg/Nm3"))

    def test_missed_minutes_are_filled_as_faulty(self):
        conn, seen = FakeConn(), collector.SeenValues()
        self.store(conn, [reading(T0, 10.0)], seen)
        result = self.store(conn, [reading(T0 + timedelta(minutes=4), 12.0)], seen)
        self.assertEqual(minute_rows(conn), [
            (T0, 10.0, "U", 1),
            (T0 + timedelta(minutes=1), None, "F", 0),
            (T0 + timedelta(minutes=2), None, "F", 0),
            (T0 + timedelta(minutes=3), None, "F", 0),
            (T0 + timedelta(minutes=4), 12.0, "U", 1),
        ])
        self.assertEqual((result["minutes"], result["gaps"], result["gap_minutes"]), (4, 1, 3))

    def test_only_valid_minutes_keep_a_value(self):
        conn, seen = FakeConn(), collector.SeenValues()
        self.store(conn, [reading(T0, 10.0, "C")], seen)
        self.store(conn, [reading(T0 + timedelta(minutes=1), None, "U")], seen)   # U but no number
        self.store(conn, [reading(T0 + timedelta(minutes=2), 9.0, "M")], seen)
        self.assertEqual(minute_rows(conn), [
            (T0, None, "C", 0),
            (T0 + timedelta(minutes=1), None, "F", 0),
            (T0 + timedelta(minutes=2), None, "M", 0),
        ])

    def test_an_older_minute_is_ignored(self):
        conn, seen = FakeConn(), collector.SeenValues()
        self.store(conn, [reading(T0 + timedelta(minutes=5), 10.0)], seen)
        result = self.store(conn, [reading(T0 + timedelta(minutes=2), 11.0)], seen)
        self.assertEqual(result["minutes"], 0)
        self.assertEqual(len(conn.rows("minute")), 1)

    def test_a_channel_with_no_current_minute_writes_nothing(self):
        conn, seen = FakeConn(), collector.SeenValues()
        result = self.store(conn, [reading(None)], seen)
        self.assertEqual((result["minutes"], result["blocks"]), (0, 0))
        self.assertEqual(conn.batches, [])

    def test_blocks_are_stored_once_and_again_when_they_change(self):
        conn, seen = FakeConn(), collector.SeenValues()
        self.store(conn, [reading(T0, block=T0, block_value=20.0)], seen)
        self.store(conn, [reading(T0, block=T0, block_value=20.0)], seen)          # unchanged
        self.store(conn, [reading(T0, block=T0, block_value=None, block_status="U")], seen)  # changed
        self.store(conn, [reading(T0, block=T0 + timedelta(minutes=15), block_value=21.0,
                                  block_status="C")], seen)
        end = timedelta(minutes=15)
        self.assertEqual(block_rows(conn), [
            (T0, T0 + end, 20.0, "U"),
            (T0, T0 + end, None, "F"),
            (T0 + end, T0 + 2 * end, None, "C"),
        ])

    def test_channels_are_tracked_separately(self):
        conn, seen = FakeConn(), collector.SeenValues()
        self.store(conn, [reading(T0, 1.0, parameter="PM"), reading(T0, 2.0, parameter="SO2")], seen)
        result = self.store(conn, [reading(T0, 1.0, parameter="PM"),
                                   reading(T0 + timedelta(minutes=1), 3.0, parameter="SO2")], seen)
        self.assertEqual(result["minutes"], 1)
        self.assertEqual([(r["parameter"], r["value"]) for r in conn.rows("minute")],
                         [("PM", 1.0), ("SO2", 2.0), ("SO2", 3.0)])


if __name__ == "__main__":
    unittest.main()


# ---- the standard-reading path ------------------------------------------------------------

from gateway.adapters.das_averages import (DasAveragesAdapter, readings_from_channel,  # noqa: E402
                                           snapshot_from_channels)
from gateway.contract import PERIOD_1MIN, PERIOD_15MIN, SOURCE_DAS, Reading  # noqa: E402
from gateway.ingester import store_readings  # noqa: E402


class StandardReadingTests(unittest.TestCase):
    def test_a_das_channel_becomes_one_minute_and_one_block_reading(self):
        out = readings_from_channel(reading(T0, 10.0, "U", block=T0, block_value=20.0,
                                            block_status="C"))
        self.assertEqual([(r.period, r.start, r.value, r.flag, r.source) for r in out],
                         [(PERIOD_1MIN, T0, 10.0, "U", SOURCE_DAS),
                          (PERIOD_15MIN, T0, 20.0, "C", SOURCE_DAS)])

    def test_values_are_kept_as_the_das_sent_them(self):
        # The adapter does not drop non-U numbers; only the database step does (for now).
        out = readings_from_channel(reading(T0, 9.5, "C"))
        self.assertEqual((out[0].value, out[0].flag), (9.5, "C"))

    def test_a_channel_without_a_current_minute_gives_no_reading(self):
        self.assertEqual(readings_from_channel(reading(None)), [])

    def test_snapshot_counts_faulty_channels(self):
        snap = snapshot_from_channels([reading(T0, 1.0), reading(None), reading(T0, 2.0, "F")])
        self.assertEqual((snap.channels, snap.faulty_channels, len(snap.readings)), (3, 2, 2))

    def test_bad_readings_are_refused(self):
        for bad in ({"period": "7m"}, {"period": "60m"}, {"flag": "X"}, {"source": "cloud"},
                    {"start": datetime(2026, 12, 23, 10, 0)}):
            args = {"station_id": "S", "station_type": "STACK", "parameter": "PM", "unit": "mg/Nm3",
                    "period": PERIOD_1MIN, "start": T0, "value": 1.0, "flag": "U", **bad}
            with self.assertRaises(ValueError, msg=bad):
                Reading(**args)

    def test_ingester_accepts_only_standard_readings(self):
        with self.assertRaises(TypeError):
            store_readings(FakeConn(), [reading(T0)], 15, collector.SeenValues(), "S1")

    def test_new_path_writes_exactly_what_the_old_interface_writes(self):
        steps = [
            [reading(T0, 10.0, block=T0 - timedelta(minutes=15), block_value=5.0)],
            [reading(T0, 10.0)],
            [reading(T0 + timedelta(minutes=3), 11.0, "C", parameter="PM"),
             reading(T0 + timedelta(minutes=3), None, "U", parameter="SO2")],
            [reading(T0 + timedelta(minutes=1), 8.0)],
            [reading(None), reading(T0 + timedelta(minutes=4), 12.0, block=T0, block_value=None)],
        ]
        old_conn, old_seen = FakeConn(), collector.SeenValues()
        new_conn, new_seen = FakeConn(), collector.SeenValues()
        for step in steps:
            old = collector.store_new_values(old_conn, step, 15, old_seen, "S1")
            standard = snapshot_from_channels(step).readings
            new = store_readings(new_conn, standard, 15, new_seen, "S1")
            self.assertEqual(old, new)
        self.assertEqual(old_conn.batches, new_conn.batches)
        self.assertEqual((old_seen.minute, old_seen.block), (new_seen.minute, new_seen.block))


class FakeSource:
    def __init__(self, snapshots):
        self.snapshots = list(snapshots)
        self.closed = False

    def read_snapshot(self):
        return self.snapshots.pop(0)

    def read_das_status(self):
        return {"heartbeat": 7, "minute_seq": 3}

    def close(self):
        self.closed = True


class AdapterTests(unittest.TestCase):
    def test_das_averages_adapter_wraps_the_modbus_source(self):
        src = FakeSource([[reading(T0, 10.0, block=T0, block_value=20.0)]])
        adapter = DasAveragesAdapter(profile=None, source=src)
        snap = adapter.read()
        self.assertEqual([(r.period, r.value) for r in snap.readings],
                         [(PERIOD_1MIN, 10.0), (PERIOD_15MIN, 20.0)])
        self.assertEqual(adapter.read_das_status()["minute_seq"], 3)
        adapter.close()
        self.assertTrue(src.closed)
        self.assertEqual(adapter.kind, "das_averages")
