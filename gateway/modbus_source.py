"""Reads a DAS that publishes 1-minute and 15-minute values over Modbus (read-only).
Never writes to the DAS."""
from __future__ import annotations

import logging
import math
import struct
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from pymodbus.client import ModbusSerialClient, ModbusTcpClient

from common.device_profile import Channel, DeviceTag, SiteProfile

log = logging.getLogger("modbus_source")

MINUTE_STALE = timedelta(minutes=3)   # a 1-minute value older than this is treated as not current


@dataclass(frozen=True)
class ChannelReading:
    station_id: str
    station_type: str
    parameter: str
    unit: str
    minute_start: Optional[datetime]
    minute_value: Optional[float]
    minute_status: str
    block_start: Optional[datetime]
    block_value: Optional[float]
    block_status: str
    error: Optional[str]


def _words(regs: list, word_order: str):
    return (regs[0], regs[1]) if word_order == "big" else (regs[1], regs[0])


def _decode_float(regs: list, tag: DeviceTag) -> Optional[float]:
    hi, lo = _words(regs, tag.word_order)
    raw = struct.unpack(">f", struct.pack(">HH", hi, lo))[0]
    if math.isnan(raw) or math.isinf(raw):
        return None
    return raw * tag.scale + tag.offset


def _decode_uint32(regs: list, tag: DeviceTag) -> int:
    hi, lo = _words(regs, tag.word_order)
    return (hi << 16) | lo


def _in_range(tag: DeviceTag, value: float) -> bool:
    if tag.min_val is not None and value < tag.min_val:
        return False
    if tag.max_val is not None and value > tag.max_val:
        return False
    return True


class ModbusSource:
    def __init__(self, profile: SiteProfile):
        self.profile = profile
        self.conn = profile.connection
        self.polling = profile.polling
        self.tz = ZoneInfo(profile.timezone)
        self.client = self._new_client()

    def _new_client(self):
        c = self.conn
        if c.type == "tcp":
            return ModbusTcpClient(c.host, port=c.port, timeout=c.timeout_s)
        return ModbusSerialClient(
            port=c.serial_port, baudrate=c.baudrate, bytesize=8,
            parity=c.parity, stopbits=c.stopbits, timeout=c.timeout_s,
        )

    def _ensure_connected(self) -> None:
        if not self.client.connected and not self.client.connect():
            raise ConnectionError(f"cannot connect to DAS ({self.conn.type})")

    def _read_registers(self, address: int, count: int) -> list:
        self._ensure_connected()
        rr = self.client.read_holding_registers(address, count=count, slave=self.conn.unit_id)
        if rr.isError():
            raise IOError(f"Modbus error at register {address}: {rr}")
        return list(rr.registers)

    def _read_with_retry(self, address: int, count: int) -> list:
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.polling.retries + 1):
            try:
                return self._read_registers(address, count)
            except Exception as exc:
                last_exc = exc
                self.client.close()
                time.sleep(self.polling.backoff_s * attempt)
        raise last_exc

    def _read_value(self, tag: DeviceTag, errors: list):
        value = _decode_float(self._read_with_retry(tag.address, tag.count), tag)
        if value is None:
            errors.append(f"{tag.key}: no value (NaN)")
            return None, "F"
        status = "U"
        if tag.status_address is not None:
            code = self._read_with_retry(tag.status_address, 1)[0]
            status = tag.status_map.get(code)
            if status is None:
                errors.append(f"{tag.key}: unknown status code {code}")
                return value, "F"
        if status == "U" and not _in_range(tag, value):
            errors.append(f"{tag.key}: value {value:.2f} outside plausible range")
            return value, "F"
        return value, status

    def _value(self, tag: DeviceTag, errors: list):
        try:
            return self._read_value(tag, errors)
        except Exception as exc:
            errors.append(f"{tag.key}: {exc}")
            return None, "F"

    def _start(self, tag: DeviceTag, errors: list) -> Optional[datetime]:
        try:
            t = _decode_uint32(self._read_with_retry(tag.address, tag.count), tag)
            return datetime.fromtimestamp(t, self.tz) if t else None
        except Exception as exc:
            errors.append(f"{tag.key}: {exc}")
            return None

    def read_channel(self, ch: Channel, now: datetime) -> ChannelReading:
        errors: list = []
        m_val, m_status = self._value(ch.minute, errors)
        m_start = self._start(ch.minute_ts, errors)
        b_val, b_status = self._value(ch.block, errors)
        b_start = self._start(ch.block_ts, errors)

        # A minute value that has stopped updating is not current: do not store it
        if m_start is not None and now - m_start > MINUTE_STALE:
            errors.append(f"minute value stale (last {m_start:%H:%M})")
            m_start, m_val, m_status = None, None, "F"

        return ChannelReading(
            station_id=ch.station_id, station_type=ch.station_type,
            parameter=ch.parameter, unit=ch.unit,
            minute_start=m_start, minute_value=m_val, minute_status=m_status,
            block_start=b_start, block_value=b_val, block_status=b_status,
            error="; ".join(errors) or None,
        )

    def read_snapshot(self) -> list:
        """Read every channel once. A failed read becomes an F reading; other channels continue."""
        now = datetime.now(self.tz)
        return [self.read_channel(ch, now) for ch in self.profile.channels]

    def close(self) -> None:
        self.client.close()