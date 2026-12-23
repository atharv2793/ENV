"""Adapter for a DAS that publishes only averages of one longer period.

- period_15m: only 15-minute values (block registers)
- period_1h:  only 1-hour values (hour registers)
- period_n:   only averages every N minutes (block registers; N from period_minutes)

Registers are read as for any DAS (gateway.modbus_source); only the published period
becomes a Reading ("15m", "1h" or "<N>m"). Health counts a channel as faulty by that
period's status, since such a DAS has no 1-minute register. Longer periods are then made
by the collector (gateway/aggregator.py); finer views than the DAS sends are "not available".
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from common.device_profile import DAS_PERIOD_1H, DAS_PERIOD_N, SiteProfile, das_period_minutes
from gateway.adapters.das_averages import snapshot_from_channels
from gateway.contract import PERIOD_15MIN, Snapshot, period_code
from gateway.modbus_source import ModbusSource


class PeriodAdapter:
    def __init__(self, profile: SiteProfile, source: Optional[ModbusSource] = None):
        self.profile = profile
        self.source = source or ModbusSource(profile)
        self.kind = profile.das_type
        self.main = period_code(das_period_minutes(profile))
        # Which registers hold the main period, and the code their values get
        self.main_field = "hour" if profile.das_type == DAS_PERIOD_1H else "block"
        self.block_period = self.main if profile.das_type == DAS_PERIOD_N else PERIOD_15MIN

    def read(self) -> Snapshot:
        return snapshot_from_channels(self.source.read_snapshot(), datetime.now(timezone.utc),
                                      main=self.main, block_period=self.block_period,
                                      main_field=self.main_field)

    def read_das_status(self) -> dict:
        return self.source.read_das_status()

    def close(self) -> None:
        self.source.close()
