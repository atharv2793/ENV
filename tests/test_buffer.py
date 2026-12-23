"""Disk buffer and the collector loop: nothing is lost while the database is down."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from gateway.buffer import ReadingBuffer, buffer_size
from gateway.collector import CollectorLoop
from gateway.contract import PERIOD_1MIN, PERIOD_15MIN, Reading, Snapshot

TZ = ZoneInfo("Asia/Kolkata")
# An hour ago, on a whole hour: the buffer keeps 7 days, so the tests must use recent times.
T0 = datetime.now(TZ).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)


def r(minute, value=10.0, flag="U", period=PERIOD_1MIN, parameter="PM"):
    return Reading(station_id="STACK_1", station_type="STACK", parameter=parameter, unit="mg/Nm3",
                   period=period, start=T0 + timedelta(minutes=minute), value=value, flag=flag)


class BufferTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "S1.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_value_read_on_every_poll_is_added_once(self):
        b = ReadingBuffer(self.path)
        self.assertEqual(b.add([r(0)]), 1)
        self.assertEqual(b.add([r(0)]), 0)          # same minute again
        self.assertEqual(b.add([r(1)]), 1)
        self.assertEqual(len(b), 2)
        self.assertEqual(buffer_size(self.tmp.name, "S1"), 2)

    def test_a_revised_block_is_added_again(self):
        b = ReadingBuffer(self.path)
        b.add([r(0, 20.0, period=PERIOD_15MIN)])
        self.assertEqual(b.add([r(0, 20.0, period=PERIOD_15MIN)]), 0)
        self.assertEqual(b.add([r(0, 21.0, period=PERIOD_15MIN)]), 1)

    def test_readings_survive_a_restart(self):
        b = ReadingBuffer(self.path)
        b.add([r(0, 1.5, "C"), r(1)])
        again = ReadingBuffer(self.path)                 # new process, same file
        self.assertEqual(len(again), 2)
        self.assertEqual([(x.start, x.value, x.flag) for x in again.pending()],
                         [(T0, 1.5, "C"), (T0 + timedelta(minutes=1), 10.0, "U")])
        self.assertEqual(again.add([r(1)]), 0)          # still remembers what it holds

    def test_clear_empties_the_file_but_remembers_the_last_values(self):
        b = ReadingBuffer(self.path)
        b.add([r(0)])
        b.clear()
        self.assertEqual((len(b), buffer_size(self.tmp.name, "S1")), (0, 0))
        self.assertEqual(b.add([r(0)]), 0)

    def test_pending_is_oldest_first(self):
        b = ReadingBuffer(self.path)
        b.add([r(2, parameter="PM"), r(1, parameter="SO2")])
        self.assertEqual([x.start.minute for x in b.pending()], [1, 2])

    def test_old_readings_are_dropped_after_the_limit(self):
        b = ReadingBuffer(self.path, max_days=1)
        b.add([r(0), r(1)])
        b.add([r(2)], now=T0 + timedelta(days=1, minutes=1, seconds=30))
        self.assertEqual([x.start.minute for x in b.pending()], [2])
        self.assertEqual(b.dropped, 2)

    def test_a_torn_last_line_is_skipped(self):
        b = ReadingBuffer(self.path)
        b.add([r(0)])
        with self.path.open("a", encoding="utf-8") as f:
            f.write('{"station_id": "STACK_1", "per')       # power cut mid-write
        self.assertEqual(len(ReadingBuffer(self.path).pending()), 1)

    def test_the_file_is_plain_json_lines(self):
        b = ReadingBuffer(self.path)
        b.add([r(0)])
        row = json.loads(self.path.read_text(encoding="utf-8").strip())
        self.assertEqual((row["parameter"], row["period"], row["value"], row["flag"]),
                         ("PM", "1m", 10.0, "U"))


# ---- collector loop with a database that goes down -----------------------------------------

class LoopCursor:
    def __init__(self, db):
        self.db = db
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.db.check()

    def executemany(self, sql, rows):
        self.db.check()
        if "INSERT INTO minute_values" in sql:
            self.db.minutes.extend(dict(x) for x in rows)
        elif "INSERT INTO das_block_values" in sql:
            self.db.blocks.extend(dict(x) for x in rows)

    def fetchall(self):
        return []


class FakeDb:
    def __init__(self):
        self.up = True
        self.minutes, self.blocks = [], []
        self.closed = False

    def check(self):
        if not self.up:
            raise ConnectionError("database is down")

    def cursor(self):
        self.check()
        return LoopCursor(self)

    def commit(self):
        self.check()

    def rollback(self):
        pass

    def close(self):
        self.closed = True


class ScriptedAdapter:
    kind = "test"

    def __init__(self, cycles):
        self.cycles = list(cycles)

    def read(self):
        return Snapshot(readings=self.cycles.pop(0), channels=1)

    def read_das_status(self):
        return {}

    def close(self):
        pass


class FakeSite:
    site_id = "S1"
    name = "Test"
    state = "UNIVERSAL"
    timezone = "Asia/Kolkata"
    device = "DAS"
    industries = ()
    industry_name = "Test industry"
    address = city = district = state_name = ""
    conditions = {}
    channels = ()
    das_type = "das_averages"


class FakeRules:
    block_minutes = 15
    block_grace_minutes = 2
    timezone = "Asia/Kolkata"
    valid_code = "U"
    fault_code = "F"
    block_min_valid_count = 12


class LoopTests(unittest.TestCase):
    def test_readings_taken_while_the_database_is_down_are_stored_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = FakeDb()
            connects = []

            def connect():
                db.check()
                connects.append(1)
                db.closed = False
                return db

            adapter = ScriptedAdapter([[r(0)], [r(1)], [r(2)], [r(3)]])
            buffer = ReadingBuffer(Path(tmp) / "S1.jsonl")
            loop = CollectorLoop(FakeSite(), FakeRules(), adapter, buffer, connect)

            self.assertIsNone(loop.cycle()["error"])                # minute 0 stored
            db.up = False
            down1, down2 = loop.cycle(), loop.cycle()               # minutes 1, 2 while down
            self.assertIsNotNone(down1["error"])
            self.assertEqual((down1["waiting"], down2["waiting"]), (1, 2))
            db.up = True
            back = loop.cycle()                                     # minute 3, database back
            self.assertIsNone(back["error"])
            self.assertEqual(back["waiting"], 0)
            self.assertEqual([m["minute_ts"].minute for m in db.minutes], [0, 1, 2, 3])
            self.assertTrue(all(m["status"] == "U" for m in db.minutes))   # no false gaps
            self.assertEqual(len(connects), 2)


if __name__ == "__main__":
    unittest.main()
