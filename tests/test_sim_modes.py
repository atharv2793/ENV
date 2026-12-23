"""Every simulated DAS type end to end, without a network: the DAS engine writes registers
into memory, the device file build_site_sim makes for that type is loaded, and the real
reader + adapter read them back."""
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import yaml

from common import register_map as rm
from common.device_profile import load_site_profile
from common.state_rules import load_data_rules
from das_simulator.das_engine import DasEngine
from gateway.adapters import make_adapter
from gateway.modbus_source import ModbusSource
from tools.build_site_sim import build_device

TZ = ZoneInfo("Asia/Kolkata")
RULES = load_data_rules("Asia/Kolkata")


class MemorySource(ModbusSource):
    def __init__(self, profile, regs, clock):
        super().__init__(profile)
        self.regs, self.clock = regs, clock

    def _read_with_retry(self, address, count, register="holding"):
        return [self.regs.get(address + i, 0) for i in range(count)]

    def read_snapshot(self):
        return [self.read_channel(ch, self.clock[0]) for ch in self.profile.channels]


class Rig:
    """One simulated DAS of the given type, plus the collector's adapter for it."""

    def __init__(self, folder, mode, encoding="code", value=lambda t: 10.0, period_minutes=0):
        plant_channels = [{"index": 0, "station": "STACK_1", "type": "STACK", "name": "PM",
                           "pollutant": "PM", "unit": "mg/Nm3", "pub_min": 0, "pub_max": 500}]
        device, channels = build_device(plant_channels, 1502, das_type=mode, status_encoding=encoding,
                                        period_minutes=period_minutes)
        Path(folder, "SIM.yaml").write_text(yaml.safe_dump(device), encoding="utf-8")
        Path(folder, "site.yaml").write_text(yaml.safe_dump(
            {"site": {"site_id": "SIM1", "name": "Sim", "device": "SIM", "timezone": "Asia/Kolkata"},
             "channels": channels}), encoding="utf-8")
        self.profile = load_site_profile(Path(folder, "site.yaml"))
        self.regs, self.clock, self.value = {}, [None], value

        def write(addr, values):
            for i, v in enumerate(values):
                self.regs[addr + i] = v
        plant = SimpleNamespace(channels=[SimpleNamespace(index=0, param=SimpleNamespace(unit="mg"))])
        self.das = DasEngine(plant, RULES, write, mode=mode, status_encoding=encoding,
                             period_minutes=period_minutes)
        self.adapter = make_adapter(self.profile, RULES)
        self.adapter.source = MemorySource(self.profile, self.regs, self.clock)

    def run(self, start, end, read_every=10):
        """Poll the DAS every 10 s; the collector reads every `read_every` s. All readings."""
        out, t = [], start
        while t < end:
            self.das.process_poll({0: SimpleNamespace(value=self.value(t), hint="U")}, t)
            self.clock[0] = t + timedelta(seconds=1)
            if int((t - start).total_seconds()) % read_every == 0:
                snap = (self.adapter.read(self.clock[0]) if self.adapter.kind == "instant"
                        else self.adapter.read())
                out.extend(snap.readings)
            t += timedelta(seconds=10)
        return out


def unique(readings):
    seen, out = set(), []
    for r in readings:
        key = (r.period, r.start, r.value, r.flag)
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


T0 = datetime(2026, 12, 23, 10, 0, tzinfo=TZ)


class SimModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_mode_gives_das_minutes_and_blocks(self):
        rig = Rig(self.tmp.name, "das_averages")
        got = unique(rig.run(T0, T0 + timedelta(minutes=16)))
        self.assertIn(("1m", T0, 10.0, "U"), got)
        self.assertIn(("15m", T0, 10.0, "U"), got)
        self.assertEqual(rig.adapter.kind, "das_averages")

    def test_status_bits_mode_reads_the_same_flags(self):
        rig = Rig(self.tmp.name, "das_averages", "bits")
        got = unique(rig.run(T0, T0 + timedelta(minutes=2)))
        self.assertIn(("1m", T0, 10.0, "U"), got)
        self.assertEqual(rig.regs[rm.ch_base(0) + rm.MIN_STATUS], 1)     # bit 0 = valid

    def test_instant_mode_is_averaged_by_the_collector(self):
        rig = Rig(self.tmp.name, "instant", value=lambda t: 10.0 if t.second < 30 else 20.0)
        readings = rig.run(T0 + timedelta(seconds=30), T0 + timedelta(minutes=3, seconds=5))
        minutes = [x for x in unique(readings) if x[0] == "1m"]
        # 10:00 is the start minute (skipped); 10:01 and 10:02 are 3 x 10 + 3 x 20 -> 15
        self.assertEqual([(m[1].minute, m[2], m[3]) for m in minutes], [(1, 15.0, "U"), (2, 15.0, "U")])
        self.assertEqual({r.source for r in readings}, {"collector"})

    def test_15_minute_only_mode(self):
        rig = Rig(self.tmp.name, "period_15m")
        got = unique(rig.run(T0, T0 + timedelta(minutes=16)))
        self.assertEqual(got, [("15m", T0, 10.0, "U")])

    def test_1_hour_only_mode_three_of_four_blocks(self):
        # 10:00-10:59 with the 10:30 block bad (calibration): still 3 of 4 valid blocks
        rig = Rig(self.tmp.name, "period_1h")
        rig.das.process_poll = _with_hint(rig.das.process_poll,
                                          lambda t: "C" if 30 <= t.minute < 45 else "U")
        got = unique(rig.run(T0, T0 + timedelta(minutes=61), read_every=60))
        self.assertEqual(got, [("1h", T0, 10.0, "U")])


def _with_hint(process_poll, hint):
    def wrapped(raw, now):
        return process_poll({k: SimpleNamespace(value=v.value, hint=hint(now)) for k, v in raw.items()},
                            now)
    return wrapped


if __name__ == "__main__":
    unittest.main()
