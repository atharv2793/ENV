"""Adapter for a DAS that only shows live (instant) values.

The collector polls the value register, keeps the polls of the current minute in memory
and, when the minute is over, makes the 1-minute average with the same rule the DAS uses
(common/averaging.py: valid when >= 75 % of the polls a minute should have are valid).
Only the 1-minute averages leave this adapter (source "collector"); the polls themselves
are not stored. The minute the collector starts in is incomplete and is skipped.

15-minute and 1-hour values are then made from the stored minutes (gateway/aggregator.py).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from common.averaging import minute_average
from common.device_profile import SiteProfile
from gateway.contract import PERIOD_1MIN, SOURCE_COLLECTOR, Reading, Snapshot
from gateway.modbus_source import ModbusSource


class InstantAdapter:
    kind = "instant"

    def __init__(self, profile: SiteProfile, minute_min_valid_fraction: float = 0.75,
                 source: Optional[ModbusSource] = None):
        self.profile = profile
        self.source = source or ModbusSource(profile)
        self.tz = ZoneInfo(profile.timezone)
        self.fraction = minute_min_valid_fraction
        self.expected = max(1, int(60 // max(profile.polling.interval_s, 1)))
        self.minute: Optional[datetime] = None     # minute the samples belong to
        self.complete = False                      # False for the minute we started in
        self.samples: dict = {}                    # (station, parameter) -> [(value, flag)]
        self.meta: dict = {}                       # (station, parameter) -> (type, unit)

    def _close(self, minute: datetime, received_at: datetime) -> list:
        out = []
        for key, samples in self.samples.items():
            value, flag = minute_average(samples, self.fraction, self.expected)
            station_type, unit = self.meta[key]
            out.append(Reading(station_id=key[0], station_type=station_type, parameter=key[1],
                               unit=unit, period=PERIOD_1MIN, start=minute, value=value,
                               flag=flag, source=SOURCE_COLLECTOR, received_at=received_at))
        return out

    def read(self, now: Optional[datetime] = None) -> Snapshot:
        now = now or datetime.now(self.tz)
        minute = now.astimezone(self.tz).replace(second=0, microsecond=0)
        readings = []
        if self.minute is not None and minute != self.minute:
            if self.complete:
                readings = self._close(self.minute, now.astimezone(timezone.utc))
            self.samples, self.complete = {}, True
        if self.minute is None or minute != self.minute:
            self.minute = minute

        channels = self.source.read_snapshot()
        snap = Snapshot(readings=readings, channels=len(channels))
        for r in channels:
            key = (r.station_id, r.parameter)
            self.meta[key] = (r.station_type, r.unit)
            flag = r.minute_status or "F"
            self.samples.setdefault(key, []).append((r.minute_value if flag == "U" else None, flag))
            if flag == "F":
                snap.faulty_channels += 1
            if r.error:
                snap.errors.append(f"{r.station_id} {r.parameter}: {r.error}")
        return snap

    def read_das_status(self) -> dict:
        return self.source.read_das_status()

    def close(self) -> None:
        self.source.close()
