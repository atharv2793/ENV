"""Adapter for a DAS that publishes its own 1-minute (and 15-minute / 1-hour) values.

The register reading itself is unchanged (gateway.modbus_source.ModbusSource): this
adapter only turns each channel's reading into standard Readings. Values are taken as
the DAS sent them; nothing is recalculated.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from common.device_profile import SiteProfile
from gateway.contract import PERIOD_1HOUR, PERIOD_1MIN, PERIOD_15MIN, SOURCE_DAS, Reading, Snapshot
from gateway.modbus_source import ChannelReading, ModbusSource


def readings_from_channel(r: ChannelReading, received_at: Optional[datetime] = None,
                          block_period: str = PERIOD_15MIN) -> list:
    """The 1-minute, block and 1-hour Readings in one channel reading (none when not current).

    block_period is the code of what the block registers hold: "15m" normally; "<N>m" (or
    "1h") for a DAS that publishes averages every N minutes (das_type period_n).
    """
    out = []
    base = {"station_id": r.station_id, "station_type": r.station_type,
            "parameter": r.parameter, "unit": r.unit, "source": SOURCE_DAS, "error": r.error,
            "received_at": received_at}
    for period, start, value, flag, raw in (
            (PERIOD_1MIN, r.minute_start, r.minute_value, r.minute_status, r.minute_raw_status),
            (block_period, r.block_start, r.block_value, r.block_status, r.block_raw_status),
            (PERIOD_1HOUR, r.hour_start, r.hour_value, r.hour_status, r.hour_raw_status)):
        if start is not None:
            out.append(Reading(period=period, start=start, value=value, flag=flag or "F",
                               raw_status=raw, **base))
    return out


def channel_faulty(r: ChannelReading, main: str = PERIOD_1MIN, field: str = "") -> bool:
    """Faulty for health: the main period's status (what this DAS type publishes) is F.

    field names the registers that hold it (minute / block / hour); by default it follows
    main (1m -> minute, 1h -> hour, anything else -> block).
    """
    field = field or {PERIOD_1MIN: "minute", PERIOD_1HOUR: "hour"}.get(main, "block")
    status = {"minute": r.minute_status, "block": r.block_status, "hour": r.hour_status}[field]
    return status in ("F", "")


def snapshot_from_channels(channel_readings: list, received_at: Optional[datetime] = None,
                           main: str = PERIOD_1MIN, block_period: str = PERIOD_15MIN,
                           main_field: str = "") -> Snapshot:
    snap = Snapshot(channels=len(channel_readings))
    for r in channel_readings:
        snap.readings.extend(readings_from_channel(r, received_at, block_period))
        if channel_faulty(r, main, main_field):
            snap.faulty_channels += 1
        if r.error:
            snap.errors.append(f"{r.station_id} {r.parameter}: {r.error}")
    return snap


class DasAveragesAdapter:
    kind = "das_averages"

    def __init__(self, profile: SiteProfile, source: Optional[ModbusSource] = None):
        self.profile = profile
        self.source = source or ModbusSource(profile)

    def read(self) -> Snapshot:
        """Read every channel once. A failed channel counts as faulty; the others continue."""
        readings = self.source.read_snapshot()
        return snapshot_from_channels(readings, datetime.now(timezone.utc))

    def read_das_status(self) -> dict:
        return self.source.read_das_status()

    def close(self) -> None:
        self.source.close()
