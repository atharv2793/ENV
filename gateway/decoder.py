"""Parse raw DAS records and normalise them against the plant configuration."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from common.config import PlantConfig, STATUS_FAULT, STATUS_VALID, VALID_STATUS_CODES
from common.record_format import parse_record


@dataclass(frozen=True)
class MinuteReading:
    record_seq: int
    batch_seq: int
    station_id: str
    monitoring_type: str
    channel: str
    parameter_code: str
    parameter_id: str
    analyser_id: str
    minute_ts: datetime
    value: Optional[float]
    unit: str
    status_code: str
    out_of_range: bool
    raw_record: str


class RecordNormalizer:
    def __init__(self, plant: PlantConfig):
        self.tz = ZoneInfo(plant.timezone)
        self.lookup = {(ch.station.station_id, ch.param.name): ch for ch in plant.channels}

    def normalize(self, raw_line: str, batch_seq: int) -> MinuteReading:
        f = parse_record(raw_line)

        station_id = f["monitoring_id"].strip().upper()
        param_name = f["param_name"].strip()
        ch = self.lookup.get((station_id, param_name))
        if ch is None:
            raise ValueError(f"unknown station/parameter ({station_id}, {param_name})")

        text = f["reading"].strip()
        value = float(text) if text else None

        status = f["quality"].strip()
        if status not in VALID_STATUS_CODES:
            status = STATUS_FAULT
        if value is None and status == STATUS_VALID:
            status = STATUS_FAULT          # a valid flag with no value is a fault
        if status != STATUS_VALID:
            value = None                   # invalid minutes are never stored as numbers

        minute_ts = datetime.fromtimestamp(int(f["timestamp"].strip()), tz=timezone.utc).astimezone(self.tz)

        out_of_range = value is not None and not (ch.param.min_val <= value <= ch.param.max_val)

        return MinuteReading(
            record_seq=int(f["seq"]),
            batch_seq=batch_seq,
            station_id=station_id,
            monitoring_type=f["monitoring_type"].strip(),
            channel=f["channel"].strip(),
            parameter_code=param_name,
            parameter_id=f["parameter_id"].strip(),
            analyser_id=f["analyser_id"].strip(),
            minute_ts=minute_ts,
            value=value,
            unit=ch.param.unit,
            status_code=status,
            out_of_range=out_of_range,
            raw_record=raw_line,
        )