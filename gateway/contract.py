"""The standard reading: one format for every DAS, whatever it sends over Modbus.

Adapters (gateway/adapters) turn a device's registers into Readings; everything after
them (ingester, storage, reports) only handles Readings, so a new kind of DAS never
changes the rest of the system.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from common.periods import (PERIOD_1HOUR, PERIOD_1MIN, PERIOD_15MIN, is_period,  # noqa: F401
                            period_code, period_minutes)

PERIODS = (PERIOD_1MIN, PERIOD_15MIN, PERIOD_1HOUR)   # the fixed ones; any "<N>m" is also valid

SOURCE_DAS = "das"              # the DAS computed this value; it is stored as sent
SOURCE_COLLECTOR = "collector"  # the collector computed it (DAS gives no value for this period)
SOURCES = (SOURCE_DAS, SOURCE_COLLECTOR)

FLAGS = ("U", "C", "Z", "M", "D", "F")


@dataclass(frozen=True)
class Reading:
    """One value for one channel and one period, with its flag."""
    station_id: str
    station_type: str
    parameter: str
    unit: str
    period: str                      # "1m", "15m", "1h" or "<N>m" (common.periods)
    start: datetime                  # start of the period, timezone-aware
    value: Optional[float]           # what the device reported (None = no number)
    flag: str                        # U C Z M D F
    source: str = SOURCE_DAS
    sequence: Optional[int] = None   # device sequence counter, when the device has one
    raw_status: Optional[int] = None # the device's own status code or bits, as read
    error: Optional[str] = None
    received_at: Optional[datetime] = None   # when the collector read (or computed) it

    def __post_init__(self):
        if not is_period(self.period):
            raise ValueError(f"unknown period {self.period!r}")
        if self.flag not in FLAGS:
            raise ValueError(f"unknown flag {self.flag!r}")
        if self.source not in SOURCES:
            raise ValueError(f"unknown source {self.source!r}")
        if self.start.tzinfo is None:
            raise ValueError("reading start time must be timezone-aware")

    def key(self) -> tuple:
        return (self.station_id, self.parameter, self.period)

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in self.__dataclass_fields__}
        d["start"] = self.start.isoformat()
        d["received_at"] = self.received_at.isoformat() if self.received_at else None
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Reading":
        d = dict(d)
        d["start"] = datetime.fromisoformat(d["start"])
        if d.get("received_at"):
            d["received_at"] = datetime.fromisoformat(d["received_at"])
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class Snapshot:
    """Everything one read cycle of an adapter produced."""
    readings: list = field(default_factory=list)   # list[Reading]
    channels: int = 0                               # channels the device profile has
    faulty_channels: int = 0                        # channels with no usable current 1-min value
    errors: list = field(default_factory=list)      # "station parameter: message"
