"""Adapter for a DAS that publishes only 15-minute values or only 1-hour values.

Registers are read as for any DAS (gateway.modbus_source); only the published period
becomes a Reading. Health counts a channel as faulty by that period's status, since such a
DAS has no 1-minute register. 1-hour values from a 15-minute DAS are then made by the
collector (gateway/aggregator.py); finer views than the DAS sends are "not available".
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from common.device_profile import DAS_PERIOD_1H, SiteProfile
from gateway.adapters.das_averages import snapshot_from_channels
from gateway.contract import PERIOD_1HOUR, PERIOD_15MIN, Snapshot
from gateway.modbus_source import ModbusSource


class PeriodAdapter:
    def __init__(self, profile: SiteProfile, source: Optional[ModbusSource] = None):
        self.profile = profile
        self.source = source or ModbusSource(profile)
        self.main = PERIOD_1HOUR if profile.das_type == DAS_PERIOD_1H else PERIOD_15MIN
        self.kind = profile.das_type

    def read(self) -> Snapshot:
        return snapshot_from_channels(self.source.read_snapshot(), datetime.now(timezone.utc),
                                      main=self.main)

    def read_das_status(self) -> dict:
        return self.source.read_das_status()

    def close(self) -> None:
        self.source.close()
