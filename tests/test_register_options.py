"""Register options for other DAS types: status bits, time formats, split reads, 1-hour fields.

Site files are written to a temporary folder; a fake register bank replaces the DAS.
"""
import struct
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from common.device_profile import load_site_profile
from gateway.adapters.das_averages import readings_from_channel
from gateway.modbus_source import (ModbusSource, decode_time, flag_from_bits, last_completed)

TZ = ZoneInfo("Asia/Kolkata")
FUJI_BITS = [{"bit": 3, "flag": "F"}, {"bit": 4, "flag": "F"}, {"bit": 1, "flag": "F"},
             {"bit": 5, "flag": "C"}, {"bit": 6, "flag": "M"}, {"bit": 0, "flag": "U"}]


def floats(x):
    return list(struct.unpack(">HH", struct.pack(">f", x)))


def u32(x):
    return [x >> 16 & 0xFFFF, x & 0xFFFF]


def write_site(folder, layout, das_type=None, channels=None):
    device = {"connection": {"type": "tcp", "host": "127.0.0.1", "port": 1502}, "layout": layout}
    if das_type:
        device["das_type"] = das_type
    Path(folder, "DEV.yaml").write_text(yaml.safe_dump({"device": device}), encoding="utf-8")
    site = {"site": {"site_id": "T1", "name": "Test", "device": "DEV"},
            "channels": channels or [{"station": "STACK_1", "parameter": "PM", "type": "STACK",
                                      "unit": "mg/Nm3", "index": 0}]}
    path = Path(folder, "site.yaml")
    path.write_text(yaml.safe_dump(site), encoding="utf-8")
    return load_site_profile(path)


class Bank(ModbusSource):
    """ModbusSource reading from a dict instead of a DAS; records each read."""

    def __init__(self, profile, regs):
        super().__init__(profile)
        self.regs, self.reads = regs, []

    def _read_with_retry(self, address, count, register="holding"):
        self.reads.append((address, count))
        return [self.regs.get(address + i, 0) for i in range(count)]


class StatusBitTests(unittest.TestCase):
    def test_valid_bit_set_is_u(self):
        self.assertEqual(flag_from_bits(0b1, tuple((x["bit"], x["flag"]) for x in FUJI_BITS)),
                         ("U", None))

    def test_first_problem_bit_in_priority_order_wins(self):
        bits = tuple((x["bit"], x["flag"]) for x in FUJI_BITS)
        self.assertEqual(flag_from_bits(0b1101001, bits)[0], "F")     # bit 3 before 5 and 6
        self.assertEqual(flag_from_bits(0b1100001, bits)[0], "C")     # bit 5 before 6
        self.assertEqual(flag_from_bits(0b1000001, bits)[0], "M")

    def test_valid_bit_not_set_is_f_with_reason(self):
        flag, error = flag_from_bits(0, ((0, "U"),))
        self.assertEqual(flag, "F")
        self.assertIn("valid bit 0 not set", error)


class TimeFormatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_unix_ms_and_datetime6(self):
        p = write_site(self.tmp.name, {"stride": 10, "ts_format": "datetime6",
                                       "fields": {"minute_value": 0, "minute_ts": 2}})
        tag = p.channels[0].minute_ts
        self.assertEqual(tag.count, 6)
        self.assertEqual(decode_time([2026, 12, 23, 10, 15, 0], tag, TZ),
                         datetime(2026, 12, 23, 10, 15, tzinfo=TZ))
        p = write_site(self.tmp.name, {"stride": 10, "ts_format": "unix_ms",
                                       "fields": {"minute_value": 0, "minute_ts": 2}})
        tag = p.channels[0].minute_ts
        self.assertEqual((tag.datatype, tag.count), ("int64", 4))
        ms = int(datetime(2026, 12, 23, 10, 15, tzinfo=TZ).timestamp() * 1000)
        regs = [ms >> 48 & 0xFFFF, ms >> 32 & 0xFFFF, ms >> 16 & 0xFFFF, ms & 0xFFFF]
        self.assertEqual(decode_time(regs, tag, TZ), datetime(2026, 12, 23, 10, 15, tzinfo=TZ))

    def test_last_completed_period_by_our_clock(self):
        now = datetime(2026, 12, 23, 10, 31, 20, tzinfo=TZ)
        self.assertEqual(last_completed(now, 1), datetime(2026, 12, 23, 10, 30, tzinfo=TZ))
        self.assertEqual(last_completed(now, 15), datetime(2026, 12, 23, 10, 15, tzinfo=TZ))
        self.assertEqual(last_completed(now, 60), datetime(2026, 12, 23, 9, 0, tzinfo=TZ))


class ProfileOptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_existing_layout_is_unchanged(self):
        p = write_site(self.tmp.name, {"stride": 10, "status_map": {0: "U", 1: "C"},
                                       "fields": {"minute_value": 0, "minute_status": 2, "minute_ts": 3,
                                                  "block_value": 5, "block_status": 7, "block_ts": 8}})
        ch = p.channels[0]
        self.assertEqual((p.das_type, ch.clock, ch.spans, ch.span_start, ch.span_count),
                         ("das_averages", "das", (), 0, 10))
        self.assertEqual((ch.minute.status_type, ch.minute.ts_format), ("code", "unix"))

    def test_hour_only_das(self):
        p = write_site(self.tmp.name, {"stride": 6, "fields": {"hour_value": 0, "hour_status": 2,
                                                               "hour_ts": 3}}, das_type="period_1h")
        ch = p.channels[0]
        self.assertEqual((ch.minute, ch.block, ch.hour.address, ch.hour_ts.address),
                         (None, None, 0, 3))

    def test_a_das_type_without_its_value_register_is_refused(self):
        with self.assertRaisesRegex(ValueError, "block_value"):
            write_site(self.tmp.name, {"stride": 6, "fields": {"minute_value": 0, "minute_ts": 2}},
                       das_type="period_15m")
        with self.assertRaisesRegex(ValueError, "hour_ts"):
            write_site(self.tmp.name, {"stride": 6, "fields": {"hour_value": 0}}, das_type="period_1h")

    def test_ts_format_none_needs_no_time_register(self):
        p = write_site(self.tmp.name, {"stride": 4, "ts_format": "none",
                                       "fields": {"block_value": 0, "block_status": 2}},
                       das_type="period_15m")
        self.assertEqual((p.channels[0].clock, p.channels[0].block_ts), ("collector", None))

    def test_bits_need_a_bit_list_and_valid_flags(self):
        with self.assertRaisesRegex(ValueError, "needs status_bits"):
            write_site(self.tmp.name, {"stride": 6, "status_type": "bits",
                                       "fields": {"minute_value": 0, "minute_ts": 2}})
        with self.assertRaisesRegex(ValueError, "unknown flag"):
            write_site(self.tmp.name, {"stride": 6, "status_bits": [{"bit": 1, "flag": "X"}],
                                       "fields": {"minute_value": 0, "minute_ts": 2}})

    def test_fields_far_apart_are_read_in_several_requests(self):
        p = write_site(self.tmp.name, {"stride": 400, "fields": {"minute_value": 0, "minute_ts": 2,
                                                                 "block_value": 300, "block_ts": 302}})
        ch = p.channels[0]
        self.assertEqual(ch.spans, ((0, 4), (300, 4)))
        self.assertEqual((ch.span_start, ch.span_count), (0, 304))


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_bits_and_raw_status_reach_the_reading(self):
        p = write_site(self.tmp.name, {"stride": 10, "status_bits": FUJI_BITS,
                                       "fields": {"minute_value": 0, "minute_status": 2, "minute_ts": 3}})
        start = datetime.now(TZ).replace(second=0, microsecond=0)
        regs = dict(enumerate(floats(12.5) + [0b100001] + u32(int(start.timestamp()))))
        r = Bank(p, regs).read_channel(p.channels[0], datetime.now(TZ))
        self.assertEqual((r.minute_value, r.minute_status, r.minute_raw_status, r.minute_start),
                         (12.5, "C", 0b100001, start))
        reading = readings_from_channel(r)[0]
        self.assertEqual((reading.flag, reading.raw_status, reading.value), ("C", 0b100001, 12.5))

    def test_hourly_value_with_collector_clock(self):
        p = write_site(self.tmp.name, {"stride": 4, "ts_format": "none", "status_map": {0: "U"},
                                       "fields": {"hour_value": 0, "hour_status": 2}},
                       das_type="period_1h")
        now = datetime(2026, 12, 23, 10, 5, tzinfo=TZ)
        r = Bank(p, dict(enumerate(floats(40.0) + [0]))).read_channel(p.channels[0], now)
        self.assertEqual((r.hour_start, r.hour_value, r.hour_status, r.minute_status),
                         (datetime(2026, 12, 23, 9, 0, tzinfo=TZ), 40.0, "U", "F"))
        self.assertEqual([x.period for x in readings_from_channel(r)], ["1h"])

    def test_split_reads_put_registers_in_place(self):
        p = write_site(self.tmp.name, {"stride": 400, "fields": {"minute_value": 0, "minute_ts": 2,
                                                                 "block_value": 300, "block_ts": 302}})
        start = datetime.now(TZ).replace(second=0, microsecond=0)
        block = datetime(2026, 12, 23, 10, 0, tzinfo=TZ)
        regs = {**dict(enumerate(floats(1.0) + u32(int(start.timestamp())))),
                **{300 + i: v for i, v in enumerate(floats(2.0) + u32(int(block.timestamp())))}}
        bank = Bank(p, regs)
        r = bank.read_channel(p.channels[0], datetime.now(TZ))
        self.assertEqual(bank.reads, [(0, 4), (300, 4)])
        self.assertEqual((r.minute_value, r.block_value, r.block_start), (1.0, 2.0, block))


if __name__ == "__main__":
    unittest.main()
