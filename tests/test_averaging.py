"""Collector-made averages: shared rules, DAS engine block reset, instant and period DAS,
and the aggregator (fake connection)."""
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from common import register_map as rm
from common.averaging import block_average, hour_average, minute_average
from common.state_rules import load_data_rules, rules_from_dict
from das_simulator.das_engine import DasEngine
from gateway import aggregator
from gateway.adapters.instant import InstantAdapter
from gateway.adapters.period import PeriodAdapter
from gateway.modbus_source import ChannelReading

TZ = ZoneInfo("Asia/Kolkata")
U = "U"


class RuleTests(unittest.TestCase):
    def test_minute_needs_three_quarters_of_the_samples(self):
        self.assertEqual(minute_average([(10, U)] * 5 + [(None, "F")], 0.75), (10, U))
        self.assertEqual(minute_average([(10, U)] * 4 + [(None, "C")] * 2, 0.75), (None, "C"))

    def test_minute_counts_missing_polls(self):
        # 4 valid polls received, but a minute should have 6: 4/6 < 0.75
        self.assertEqual(minute_average([(10, U)] * 4, 0.75, expected=6)[1], "F")
        self.assertEqual(minute_average([(10, U)] * 5, 0.75, expected=6), (10, U))

    def test_block_needs_twelve_valid_minutes(self):
        self.assertEqual(block_average([(1, U)] * 12 + [(None, "M")] * 3, 12), (1, U))
        self.assertEqual(block_average([(1, U)] * 11 + [(None, "M")] * 4, 12), (None, "M"))

    def test_hour_needs_three_of_four_blocks(self):
        self.assertEqual(hour_average([(10, U), (20, U), (30, U), (None, "F")], 3), (20, U, 3))
        self.assertEqual(hour_average([(10, U), (20, U), (None, "C"), (None, "F")], 3)[:2],
                         (None, "C"))

    def test_hour_rule_comes_from_data_rules(self):
        rules = load_data_rules("Asia/Kolkata")
        self.assertEqual((rules.hour_min_valid_blocks, rules.blocks_per_hour), (3, 4))
        raw = {"flags": {"valid": "U", "calibration_span": "C", "calibration_zero": "Z",
                         "maintenance": "M", "drift": "D", "fault": "F"},
               "hour": {"min_valid_blocks": 5}}
        with self.assertRaisesRegex(ValueError, "hour.min_valid_blocks"):
            rules_from_dict(raw)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.regs = {}
        plant = SimpleNamespace(channels=[SimpleNamespace(index=0, param=SimpleNamespace(unit="mg"))])

        def write(addr, values):
            for i, v in enumerate(values):
                self.regs[addr + i] = v
        self.das = DasEngine(plant, load_data_rules("Asia/Kolkata"), write)

    def run_polls(self, start, end, value):
        t = start
        while t < end:
            self.das.process_poll({0: SimpleNamespace(value=value, hint=U)}, t)
            t += timedelta(seconds=10)

    def block(self):
        b = rm.ch_base(0)
        start = (self.regs[b + rm.BLK_TS] << 16) | self.regs[b + rm.BLK_TS + 1]
        return (datetime.fromtimestamp(start), self.regs[b + rm.BLK_STATUS],
                rm.regs_to_float(self.regs[b + rm.BLK_VAL], self.regs[b + rm.BLK_VAL + 1]))

    def test_a_full_block_is_unchanged(self):
        self.run_polls(datetime(2026, 12, 23, 8, 15), datetime(2026, 12, 23, 8, 30, 5), 10.0)
        start, code, value = self.block()
        self.assertEqual((start, code, round(value, 3)), (datetime(2026, 12, 23, 8, 15), 0, 10.0))

    def test_minutes_from_before_a_sleep_stay_in_their_own_block(self):
        self.run_polls(datetime(2026, 12, 23, 8, 15), datetime(2026, 12, 23, 8, 24), 10.0)
        self.run_polls(datetime(2026, 12, 23, 9, 39, 45), datetime(2026, 12, 23, 9, 45, 10), 50.0)
        start, code, _ = self.block()
        # 09:30 block has only its own 5 minutes: faulty, not a mix of 10 and 50
        self.assertEqual((start, code), (datetime(2026, 12, 23, 9, 30), rm.STATUS_TO_CODE["F"]))


def channel(value, status=U, **kw):
    base = dict(station_id="STACK_1", station_type="STACK", parameter="PM", unit="mg/Nm3",
                minute_start=None, minute_value=value, minute_status=status,
                block_start=None, block_value=None, block_status="", error=None)
    return ChannelReading(**{**base, **kw})


class FakeSource:
    def __init__(self, values):
        self.values = list(values)

    def read_snapshot(self):
        return [self.values.pop(0)]

    def read_das_status(self):
        return {}

    def close(self):
        pass


def instant_profile(interval=10):
    return SimpleNamespace(timezone="Asia/Kolkata", polling=SimpleNamespace(interval_s=interval))


class InstantTests(unittest.TestCase):
    def test_polls_become_one_minute_average_and_the_start_minute_is_skipped(self):
        polls = [channel(1.0)] * 3 + [channel(10.0)] * 5 + [channel(None, "F")] + [channel(20.0)] * 2
        adapter = InstantAdapter(instant_profile(), 0.75, FakeSource(polls))
        t0 = datetime(2026, 12, 23, 10, 0, 30, tzinfo=TZ)              # started mid-minute
        times = [t0 + timedelta(seconds=10 * i) for i in range(3)]      # 10:00:30-10:00:50
        times += [datetime(2026, 12, 23, 10, 1, 0, tzinfo=TZ) + timedelta(seconds=10 * i)
                  for i in range(6)]                                    # 10:01, 5 good + 1 F
        times += [datetime(2026, 12, 23, 10, 2, 5, tzinfo=TZ), datetime(2026, 12, 23, 10, 3, 5, tzinfo=TZ)]
        out = [adapter.read(t).readings for t in times]
        self.assertEqual([len(x) for x in out[:9]], [0] * 9)            # 10:00 skipped
        minute = out[9]
        self.assertEqual([(r.start.minute, r.value, r.flag, r.source, r.period) for r in minute],
                         [(1, 10.0, U, "collector", "1m")])
        # 10:02 had one poll of the 6 a minute should have: not valid
        self.assertEqual([(r.start.minute, r.flag) for r in out[10]], [(2, "F")])


class PeriodTests(unittest.TestCase):
    def test_hour_only_das_gives_hour_readings_and_judges_health_by_them(self):
        hour = datetime(2026, 12, 23, 9, 0, tzinfo=TZ)
        reading = channel(None, "F", hour_start=hour, hour_value=40.0, hour_status=U)
        adapter = PeriodAdapter(SimpleNamespace(das_type="period_1h"), FakeSource([reading]))
        snap = adapter.read()
        self.assertEqual([(r.period, r.start, r.value) for r in snap.readings], [("1h", hour, 40.0)])
        self.assertEqual((snap.faulty_channels, adapter.kind), (0, "period_1h"))


class Cursor:
    def __init__(self, log):
        self.log, self.rowcount = log, 2

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params):
        self.log.append((sql, params))


class Conn:
    def __init__(self):
        self.log = []

    def cursor(self):
        return Cursor(self.log)

    def commit(self):
        pass


def ch(name, block=None, hour=None):
    return SimpleNamespace(station_id="S", parameter=name, block=block, hour=hour)


class AggregatorTests(unittest.TestCase):
    def test_only_missing_periods_are_made(self):
        site = SimpleNamespace(das_type="das_averages", channels=[ch("PM", block=1), ch("SO2")])
        self.assertEqual(aggregator.block_keys(site), ["S|SO2"])
        self.assertEqual(aggregator.hour_keys(site), ["S|PM", "S|SO2"])
        self.assertEqual(aggregator.block_keys(SimpleNamespace(das_type="period_15m",
                                                               channels=[ch("PM")])), [])
        self.assertEqual(aggregator.hour_keys(SimpleNamespace(das_type="period_1h",
                                                              channels=[ch("PM")])), [])

    def test_windows_end_at_the_last_completed_period(self):
        site = SimpleNamespace(site_id="T1", das_type="instant", channels=[ch("PM")])
        conn = Conn()
        made = aggregator.aggregate(conn, site, load_data_rules("Asia/Kolkata"),
                                    datetime(2026, 12, 23, 11, 1, tzinfo=TZ), 2)
        (bsql, bp), (hsql, hp) = conn.log
        self.assertIn("INSERT INTO das_block_values", bsql)
        self.assertIn("WHERE das_block_values.source <> 'das'", bsql)
        self.assertEqual((bp["end"], bp["min_valid"], bp["keys"]),
                         (datetime(2026, 12, 23, 10, 45, tzinfo=TZ), 12, ["S|PM"]))
        self.assertEqual((hp["end"], hp["min_valid"], hp["per_hour"]),
                         (datetime(2026, 12, 23, 10, 0, tzinfo=TZ), 3, 4))
        self.assertEqual(made, {"blocks": 2, "hours": 2, "periods": 0})


if __name__ == "__main__":
    unittest.main()
