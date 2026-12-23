"""Reads a DAS over Modbus: completed 1-minute / 15-minute / 1-hour values, or a live value.

Read-only. Every channel is fetched with ONE request: the registers a channel
needs are contiguous, so the value, its status and its timestamp always come
from the same response. That removes the torn-read window at the minute
boundary, where a value written just before the rollover could otherwise be
paired with the new minute's timestamp.

Status registers are read as a code (status_map) or as bits (status_bits); the
register as read is returned too (raw status). Time registers are Unix seconds, Unix
milliseconds or six registers Y M D h m s; with no time register (clock "collector")
the value is dated to the last completed period by our clock.

Never writes to the DAS.
"""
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

from common.device_profile import DAS_PERIOD_N, Channel, DeviceTag, SiteProfile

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
    # Added for other DAS types; old callers leave them out.
    hour_start: Optional[datetime] = None
    hour_value: Optional[float] = None
    hour_status: str = ""
    minute_raw_status: Optional[int] = None
    block_raw_status: Optional[int] = None
    hour_raw_status: Optional[int] = None


# ---- decoding --------------------------------------------------------------

def _swap_bytes(register: int) -> int:
    return ((register & 0xFF) << 8) | ((register >> 8) & 0xFF)


def _apply_order(regs: list, order: str) -> list:
    """Reorder registers to ABCD (big-endian words, big-endian bytes)."""
    regs = list(regs)
    if order == "ABCD":
        return regs
    if order == "BADC":
        return [_swap_bytes(r) for r in regs]
    if order == "CDAB":
        return [r for i in range(0, len(regs) - 1, 2) for r in (regs[i + 1], regs[i])]
    if order == "DCBA":
        return [_swap_bytes(r) for r in reversed(regs)]
    raise ValueError(f"unsupported word_order {order!r}")


def decode_number(regs: list, tag: DeviceTag) -> Optional[float]:
    """Decode one field to a number, applying word order, null value, scale and offset."""
    raw = _apply_order(regs, tag.word_order)
    datatype = tag.datatype

    if datatype == "float32":
        value = struct.unpack(">f", struct.pack(">HH", raw[0], raw[1]))[0]
        if math.isnan(value) or math.isinf(value):
            return None
        if tag.null_value is not None and value == float(tag.null_value):
            return None
        return value * tag.scale + tag.offset

    if datatype == "float64":
        value = struct.unpack(">d", struct.pack(">HHHH", *raw[:4]))[0]
        if math.isnan(value) or math.isinf(value):
            return None
        if tag.null_value is not None and value == float(tag.null_value):
            return None
        return value * tag.scale + tag.offset

    if datatype in ("uint16", "int16"):
        number = raw[0]
        if datatype == "int16" and number >= 0x8000:
            number -= 0x10000
    elif datatype in ("uint32", "int32"):
        number = (raw[0] << 16) | raw[1]
        if datatype == "int32" and number >= 0x80000000:
            number -= 0x100000000
    elif datatype == "int64":
        number = (raw[0] << 48) | (raw[1] << 32) | (raw[2] << 16) | raw[3]
        if number >= 0x8000000000000000:
            number -= 0x10000000000000000
    else:
        raise ValueError(f"unsupported datatype {datatype!r}")

    if tag.null_value is not None and number == int(tag.null_value):
        return None
    return number * tag.scale + tag.offset


def decode_integer(regs: list, tag: DeviceTag) -> Optional[int]:
    """Decode a field as a plain integer (timestamps, status codes). No scaling."""
    value = decode_number(regs, tag)
    return None if value is None else int(round(value))


def flag_from_bits(word: int, bits: tuple) -> tuple:
    """(flag, error) for a status word. First set bit in priority order wins; a listed
    U (valid) bit that is not set means F."""
    valid_bit = None
    for bit, flag in bits:
        if flag == "U":
            valid_bit = bit
            continue
        if word >> bit & 1:
            return flag, None
    if valid_bit is not None and not word >> valid_bit & 1:
        return "F", f"valid bit {valid_bit} not set (status {word:#06x})"
    return "U", None


def decode_time(regs: list, tag: DeviceTag, tz) -> Optional[datetime]:
    """A time register as a datetime in tz, or None when it holds 0 / no time."""
    if tag.ts_format == "datetime6":
        year, month, day, hour, minute, second = (int(x) for x in regs[:6])
        if not year:
            return None
        return datetime(year, month, day, hour, minute, second, tzinfo=tz)
    stamp = decode_number(regs, tag)
    if not stamp:
        return None
    if tag.ts_format == "unix_ms":
        stamp = stamp / 1000.0
    return datetime.fromtimestamp(int(round(stamp)), tz)


def last_completed(now: datetime, minutes: int) -> datetime:
    """Start of the last completed period of `minutes` (clock-aligned) before `now`."""
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = int((now - day).total_seconds() // 60)
    return day + timedelta(minutes=(elapsed // minutes) * minutes - minutes)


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

    def _read_registers(self, address: int, count: int, register: str = "holding") -> list:
        self._ensure_connected()
        if register == "input":
            rr = self.client.read_input_registers(address, count=count, slave=self.conn.unit_id)
        else:
            rr = self.client.read_holding_registers(address, count=count, slave=self.conn.unit_id)
        if rr.isError():
            raise IOError(f"Modbus error at register {address}: {rr}")
        return list(rr.registers)

    def _read_with_retry(self, address: int, count: int, register: str = "holding") -> list:
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.polling.retries + 1):
            try:
                return self._read_registers(address, count, register)
            except Exception as exc:
                last_exc = exc
                self.client.close()
                time.sleep(self.polling.backoff_s * attempt)
        raise last_exc

    # ---- one channel = one request ----------------------------------------

    def _field(self, ch: Channel, tag: DeviceTag, regs: list) -> list:
        offset = tag.address - ch.span_start
        return regs[offset:offset + tag.count]

    def _value(self, ch: Channel, tag: Optional[DeviceTag], regs: list,
               errors: list, label: str) -> Optional[float]:
        if tag is None:
            return None
        try:
            value = decode_number(self._field(ch, tag, regs), tag)
        except Exception as exc:
            errors.append(f"{label}: {exc}")
            return None
        if value is None:
            errors.append(f"{label}: no value (NaN or null)")
        return value

    def _status(self, ch: Channel, tag: Optional[DeviceTag], regs: list,
                errors: list, label: str) -> str:
        return self._status_raw(ch, tag, regs, errors, label)[0]

    def _status_raw(self, ch: Channel, tag: Optional[DeviceTag], regs: list,
                    errors: list, label: str) -> tuple:
        """(flag, register as read)."""
        if tag is None or tag.status_address is None or tag.status_type == "none":
            return "U", None
        offset = tag.status_address - ch.span_start
        if offset < 0 or offset >= len(regs):
            errors.append(f"{label}: status register outside the read span")
            return "F", None
        code = regs[offset]
        if tag.status_type == "bits":
            status, error = flag_from_bits(code, tag.status_bits)
            if error:
                errors.append(f"{label}: {error}")
            return status, code
        status = tag.status_map.get(code)
        if status is None:
            errors.append(f"{label}: unknown status code {code}")
            return "F", code
        return status, code

    def _start(self, ch: Channel, tag: Optional[DeviceTag], regs: list,
               errors: list, label: str) -> Optional[datetime]:
        if tag is None:
            return None
        try:
            return decode_time(self._field(ch, tag, regs), tag, self.tz)
        except Exception as exc:
            errors.append(f"{label}: {exc}")
            return None

    def _read_span(self, ch: Channel) -> list:
        """The channel's registers from span_start, in one read (or several when split)."""
        if not ch.spans:
            return self._read_with_retry(ch.span_start, ch.span_count, ch.register)
        regs = [0] * ch.span_count
        for start, count in ch.spans:
            part = self._read_with_retry(start, count, ch.register)
            regs[start - ch.span_start:start - ch.span_start + count] = part
        return regs

    def _period(self, ch: Channel, value_tag, ts_tag, regs, errors, label, minutes, now):
        """(start, value, flag, raw status) for one period's fields, or Nones."""
        if value_tag is None:
            return None, None, "", None
        value = self._value(ch, value_tag, regs, errors, label)
        flag, raw = self._status_raw(ch, value_tag, regs, errors, label)
        if ch.clock == "collector":
            start = last_completed(now, minutes)
        else:
            start = self._start(ch, ts_tag, regs, errors, f"{label}_ts")
        return start, value, flag, raw

    def read_channel(self, ch: Channel, now: datetime) -> ChannelReading:
        errors: list = []
        try:
            regs = self._read_span(ch)
        except Exception as exc:
            errors.append(f"channel read failed: {exc}")
            return ChannelReading(
                station_id=ch.station_id, station_type=ch.station_type,
                parameter=ch.parameter, unit=ch.unit,
                minute_start=None, minute_value=None, minute_status="F",
                block_start=None, block_value=None, block_status="F",
                error="; ".join(errors),
            )

        # period_n: the block registers hold the DAS's N-minute average
        n_minutes = (self.profile.period_minutes
                     if getattr(self.profile, "das_type", "") == DAS_PERIOD_N else 0)
        block_minutes = n_minutes or 15
        m_start, m_val, m_status, m_raw = self._period(ch, ch.minute, ch.minute_ts, regs,
                                                       errors, "minute", 1, now)
        if ch.minute is None:
            m_status = "F"
        b_start, b_val, b_status, b_raw = self._period(ch, ch.block, ch.block_ts, regs,
                                                       errors, "block", block_minutes, now)
        h_start, h_val, h_status, h_raw = self._period(ch, ch.hour, ch.hour_ts, regs,
                                                       errors, "hour", 60, now)

        if m_status == "U" and m_val is not None and not _in_range(ch.minute, m_val):
            errors.append(f"minute value {m_val:.2f} outside plausible range")
            m_status = "F"

        # period_n: a value older than two periods means the DAS stopped publishing or its
        # clock is wrong. Kept (the ingester stores each period once), but reported.
        if n_minutes and b_start is not None and ch.clock == "das":
            behind = now - b_start
            if behind > timedelta(minutes=2 * n_minutes + 2):
                errors.append(f"{n_minutes}-minute value not updating or DAS clock behind "
                              f"(last start {b_start:%H:%M}, {int(behind.total_seconds() // 60)} min ago)")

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
            hour_start=h_start, hour_value=h_val, hour_status=h_status,
            minute_raw_status=m_raw, block_raw_status=b_raw, hour_raw_status=h_raw,
        )

    def read_snapshot(self) -> list:
        """Read every channel once. A failed read becomes an F reading; other channels continue."""
        now = datetime.now(self.tz)
        return [self.read_channel(ch, now) for ch in self.profile.channels]

    # ---- DAS health registers ---------------------------------------------

    def read_das_status(self) -> dict:
        """Heartbeat and minute sequence, when the profile declares them.

        The minute sequence increments once per completed minute, so a jump of
        more than one proves exactly how many minutes the gateway missed.
        """
        out: dict = {}
        registers = self.profile.registers or {}
        for key in ("heartbeat", "minute_seq", "channel_count"):
            address = registers.get(key)
            if address is None:
                continue
            try:
                out[key] = self._read_with_retry(address, 1)[0]
            except Exception as exc:
                out.setdefault("errors", []).append(f"{key}: {exc}")
        return out

    def close(self) -> None:
        self.client.close()
