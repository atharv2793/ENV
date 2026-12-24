"""Loads a site file and the device file it references.

Two device formats are accepted.

profile_version: 2 (preferred) - one repeating layout describes every channel:

    device:
      layout:
        base: 0
        stride: 10
        value_datatype: float32
        value_word_order: ABCD
        ts_datatype: uint32
        fields: {minute_value: 0, minute_status: 2, minute_ts: 3,
                 block_value: 5, block_status: 7, block_ts: 8}

    Each channel is addressed as base + index * stride + field offset, so the
    site file only lists channels (with an index), not four tags each.

legacy - device.tags lists every register explicitly and each channel names its
    tags (minute, minute_ts, block, block_ts).

Either way a channel is read with ONE Modbus request: the registers it needs are
contiguous, so the span is computed here and the reader never reads a value and
its timestamp in separate transactions. Only when a channel's fields are more than 125
registers apart is it read in several requests (Channel.spans).

Options for other DAS types (all optional; leaving them out means today's behaviour):

    device:
      das_type: das_averages | instant | period_15m | period_1h | period_n
          das_averages  1-min values (+ optional 15-min, 1-hour) published by the DAS
          instant       a live value; the collector makes the 1-min average
          period_15m    only 15-min values (block_* fields)
          period_1h     only 1-hour values (hour_* fields)
          period_n      only averages every N minutes (block_* fields hold them)
      period_minutes: N                        period_n only: 2 3 4 5 6 10 12 15 20 30 60
      layout:
        status_type: code | bits | none        code = status_map; bits = status_bits
        status_bits: [{bit: 3, flag: F}, {bit: 5, flag: C}, {bit: 0, flag: U}]
                                               first set bit in this order wins; when a
                                               U bit is listed and is not set: F
        ts_format: unix | unix_ms | datetime6 | none
                                               datetime6 = 6 registers Y M D h m s (local);
                                               none = no time register: the collector's
                                               clock dates the last completed period
        fields: {..., hour_value: .., hour_status: .., hour_ts: ..}

Legacy tags take status_type / status_bits / ts_format per tag and channels may name
`hour` and `hour_ts` tags.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEVICES_DIR = ROOT / "config" / "devices"
SITES_DIR = ROOT / "config" / "sites"
SITE_FILENAMES = ("site.yaml", "site.yml")
SITE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")

DATATYPE_REGS = {
    "uint16": 1, "int16": 1,
    "uint32": 2, "int32": 2, "float32": 2,
    "int64": 4, "float64": 4,
}
VALID_DATATYPES = set(DATATYPE_REGS)
VALID_WORD_ORDERS = {"ABCD", "CDAB", "BADC", "DCBA"}
WORD_ORDER_ALIASES = {
    "big": "ABCD", "big-endian": "ABCD", "abcd": "ABCD",
    "little": "CDAB", "little-endian": "CDAB", "cdab": "CDAB",
    "badc": "BADC", "dcba": "DCBA",
}
VALID_REGISTERS = {"holding", "input"}
VALID_CONNECTIONS = {"tcp", "rtu"}
VALID_STATION_TYPES = {"STACK", "EFFLUENT"}
VALID_FLAG_CODES = set("UCZMDF")
MAX_SPAN = 125          # Modbus limit for one read
CHANNEL_TAG_FIELDS = ("minute", "minute_ts", "block", "block_ts", "hour", "hour_ts")

DAS_AVERAGES, DAS_INSTANT, DAS_PERIOD_15M, DAS_PERIOD_1H, DAS_PERIOD_N = (
    "das_averages", "instant", "period_15m", "period_1h", "period_n")
VALID_DAS_TYPES = (DAS_AVERAGES, DAS_INSTANT, DAS_PERIOD_15M, DAS_PERIOD_1H, DAS_PERIOD_N)
VALID_STATUS_TYPES = ("code", "bits", "none")
VALID_TS_FORMATS = ("unix", "unix_ms", "datetime6", "none")
DATETIME6_REGS = 6
# The fields each DAS type must have: (value field, time field). The time field is not
# needed when ts_format is none (the collector's clock dates the value).
REQUIRED_FIELDS = {
    DAS_AVERAGES: ("minute", "minute_ts"),
    DAS_INSTANT: ("minute", None),
    DAS_PERIOD_15M: ("block", "block_ts"),
    DAS_PERIOD_1H: ("hour", "hour_ts"),
    DAS_PERIOD_N: ("block", "block_ts"),
}


@dataclass(frozen=True)
class Connection:
    type: str
    host: Optional[str]
    port: int
    serial_port: Optional[str]
    baudrate: int
    parity: str
    stopbits: int
    timeout_s: float
    unit_id: int
    address_base: int = 0
    register: str = "holding"


@dataclass(frozen=True)
class Polling:
    interval_s: float
    retries: int
    backoff_s: float


@dataclass(frozen=True)
class DeviceTag:
    key: str
    address: int
    count: int
    datatype: str
    word_order: str
    scale: float
    offset: float
    status_address: Optional[int]
    status_map: dict
    min_val: Optional[float]
    max_val: Optional[float]
    register: str = "holding"
    null_value: Optional[float] = None
    status_type: str = "code"       # code (status_map) | bits (status_bits) | none
    status_bits: tuple = ()         # ((bit, flag), ...) in priority order
    ts_format: str = "unix"         # for time tags: unix | unix_ms | datetime6


@dataclass(frozen=True)
class Channel:
    station_id: str
    station_type: str
    parameter: str
    unit: str
    index: int
    minute: Optional[DeviceTag]     # always set for das_averages and instant
    minute_ts: Optional[DeviceTag]  # always set for das_averages unless clock is collector
    block: Optional[DeviceTag]
    block_ts: Optional[DeviceTag]
    span_start: int
    span_count: int
    register: str = "holding"
    pollutant: str = ""
    process: str = ""
    min_val: Optional[float] = None
    max_val: Optional[float] = None
    hour: Optional[DeviceTag] = None
    hour_ts: Optional[DeviceTag] = None
    spans: tuple = ()               # ((start, count), ...) when one read cannot cover it
    clock: str = "das"              # das: time registers; collector: our clock (ts_format none)


@dataclass(frozen=True)
class SiteProfile:
    site_id: str
    name: str
    state: str
    timezone: str
    device: str
    connection: Connection
    polling: Polling
    channels: tuple
    industries: tuple = ()
    industry_name: str = ""
    attributes: dict = field(default_factory=dict)
    registers: dict = field(default_factory=dict)
    profile_version: int = 1
    # Additive factory / company metadata (older site files leave these empty).
    address: str = ""
    city: str = ""
    district: str = ""
    state_name: str = ""
    conditions: dict = field(default_factory=dict)
    das_type: str = DAS_AVERAGES
    period_minutes: int = 0         # period_n only: the DAS publishes averages every N minutes
    standard: str = "india_cpcb"    # monitoring standard (config/standards/<code>.yaml)


def das_period_minutes(profile) -> int:
    """Length in minutes of the main period the DAS publishes (1, 15, 60 or N)."""
    das_type = getattr(profile, "das_type", DAS_AVERAGES)
    if das_type == DAS_PERIOD_N:
        return int(profile.period_minutes)
    return {DAS_PERIOD_15M: 15, DAS_PERIOD_1H: 60}.get(das_type, 1)


def _period_minutes_option(das_type: str, raw) -> int:
    """device.period_minutes: required for period_n (2-60, divides 60); 0 otherwise."""
    from common.periods import DAS_PERIOD_CHOICES
    if das_type != DAS_PERIOD_N:
        return 0
    if raw in (None, ""):
        raise ValueError("das_type period_n needs period_minutes "
                         f"(one of {', '.join(map(str, DAS_PERIOD_CHOICES))})")
    try:
        minutes = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"period_minutes must be a whole number, got {raw!r}") from None
    if minutes not in DAS_PERIOD_CHOICES:
        raise ValueError(f"period_minutes {minutes} is not supported: it must divide one hour "
                         f"evenly ({', '.join(map(str, DAS_PERIOD_CHOICES))})")
    return minutes


# ---- small parsing helpers -------------------------------------------------

def _read_yaml(path) -> dict:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"file not found: {p}")
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


def _word_order(value, default: str = "ABCD") -> str:
    text = str(value if value is not None else default).strip()
    order = WORD_ORDER_ALIASES.get(text.lower(), text.upper())
    if order not in VALID_WORD_ORDERS:
        raise ValueError(f"word_order must be one of {sorted(VALID_WORD_ORDERS)}, got {text!r}")
    return order


def _register_type(value, default: str = "holding") -> str:
    text = str(value if value is not None else default).strip().lower()
    if text not in VALID_REGISTERS:
        raise ValueError(f"register must be one of {sorted(VALID_REGISTERS)}, got {text!r}")
    return text


def _datatype(value, default: str = "float32") -> str:
    text = str(value if value is not None else default).strip().lower()
    if text not in VALID_DATATYPES:
        raise ValueError(f"datatype must be one of {sorted(VALID_DATATYPES)}, got {text!r}")
    return text


def _protocol(address, address_base: int) -> int:
    """Convert a documented address to a protocol offset (40001 with base 40001 -> 0)."""
    addr = int(address) - int(address_base)
    if addr < 0:
        raise ValueError(f"address {address} is below address_base {address_base}")
    return addr


def _opt_float(value) -> Optional[float]:
    return None if value is None else float(value)


def _choice(value, valid: tuple, default: str, name: str) -> str:
    text = str(value if value not in (None, "") else default).strip().lower()
    if text not in valid:
        raise ValueError(f"{name} must be one of {list(valid)}, got {text!r}")
    return text


def _status_bits(raw) -> tuple:
    """[{bit: 3, flag: F}, ...] or {3: F, ...} -> ((3, 'F'), ...), order kept."""
    if not raw:
        return ()
    items = raw.items() if isinstance(raw, dict) else [(x["bit"], x["flag"]) for x in raw]
    out, seen = [], set()
    for bit, flag in items:
        bit, flag = int(bit), str(flag).strip().upper()
        if not 0 <= bit <= 31:
            raise ValueError(f"status_bits: bit {bit} must be 0-31")
        if flag not in VALID_FLAG_CODES:
            raise ValueError(f"status_bits: unknown flag {flag!r} for bit {bit}")
        if bit in seen:
            raise ValueError(f"status_bits: bit {bit} listed twice")
        seen.add(bit)
        out.append((bit, flag))
    return tuple(out)


def _status_options(raw: dict) -> dict:
    """status_type / status_bits from a layout or tag dict; checks they fit together."""
    bits = _status_bits(raw.get("status_bits"))
    status_type = _choice(raw.get("status_type"), VALID_STATUS_TYPES,
                          "bits" if bits else "code", "status_type")
    if status_type == "bits" and not bits:
        raise ValueError("status_type bits needs status_bits")
    return {"status_type": status_type, "status_bits": bits}


def _required(das_type: str, refs: dict, clock: str, label: str) -> None:
    value_field, ts_field = REQUIRED_FIELDS[das_type]
    if refs.get(value_field) is None:
        raise ValueError(f"{label}: das_type {das_type} needs a '{value_field}' value register")
    if ts_field and clock == "das" and refs.get(ts_field) is None:
        raise ValueError(f"{label}: das_type {das_type} needs a '{ts_field}' time register "
                         "(or ts_format: none to date values by the collector's clock)")


def _status_map(raw) -> dict:
    mapping = {int(k): str(v) for k, v in (raw or {}).items()}
    bad = [v for v in mapping.values() if v not in VALID_FLAG_CODES]
    if bad:
        raise ValueError(f"status_map uses unknown flags {bad}")
    return mapping


# ---- connection and polling ------------------------------------------------

def _connection(device_conn: dict, site_overrides: dict) -> Connection:
    c = {**(device_conn or {}), **(site_overrides or {})}
    if c.get("type") not in VALID_CONNECTIONS:
        raise ValueError(f"connection.type must be one of {sorted(VALID_CONNECTIONS)}")
    if c["type"] == "tcp" and not c.get("host"):
        raise ValueError("tcp connection needs a host")
    if c["type"] == "rtu" and not c.get("serial_port"):
        raise ValueError("rtu connection needs a serial_port")
    return Connection(
        type=c["type"],
        host=c.get("host"),
        port=int(c.get("port", 502)),
        serial_port=c.get("serial_port"),
        baudrate=int(c.get("baudrate", 9600)),
        parity=str(c.get("parity", "N")),
        stopbits=int(c.get("stopbits", 1)),
        timeout_s=float(c.get("timeout_s", 3)),
        unit_id=int(c.get("unit_id", 1)),
        address_base=int(c.get("address_base", 0)),
        register=_register_type(c.get("register"), "holding"),
    )


def _polling(p: dict) -> Polling:
    p = p or {}
    return Polling(
        interval_s=float(p.get("interval_s", 10)),
        retries=max(1, int(p.get("retries", 3))),
        backoff_s=float(p.get("backoff_s", 1)),
    )


# ---- channel span ----------------------------------------------------------

def _span(tags: list) -> tuple:
    """Smallest contiguous register range that covers every field of a channel.

    Returns (start, count, spans). spans is empty when one read covers it (the normal
    case); otherwise it lists the reads, each at most MAX_SPAN registers and each holding
    whole fields.
    """
    ranges = []
    for tag in tags:
        if tag is None:
            continue
        ranges.append((tag.address, tag.address + tag.count))
        if tag.status_address is not None:
            ranges.append((tag.status_address, tag.status_address + 1))
    if not ranges:
        raise ValueError("channel has no readable registers")
    start = min(a for a, _ in ranges)
    end = max(b for _, b in ranges)
    if end - start <= MAX_SPAN:
        return start, end - start, ()
    chunks = []
    for a, b in sorted(ranges):
        if chunks and b - chunks[-1][0] <= MAX_SPAN:
            chunks[-1][1] = max(chunks[-1][1], b)
        else:
            chunks.append([a, b])
    return start, end - start, tuple((a, b - a) for a, b in chunks)


def _channel_register(tags: list) -> str:
    used = {tag.register for tag in tags if tag is not None}
    if len(used) > 1:
        raise ValueError(f"all fields of a channel must use the same register type, got {sorted(used)}")
    return used.pop() if used else "holding"


# ---- legacy explicit tags --------------------------------------------------

def _device_tag(t: dict, default_register: str = "holding", address_base: int = 0) -> DeviceTag:
    key = str(t["key"])
    datatype = _datatype(t.get("datatype"), "float32")
    word_order = _word_order(t.get("word_order"), "ABCD")
    status_map = _status_map(t.get("status_map"))
    status = _status_options(t)
    ts_format = _choice(t.get("ts_format"), VALID_TS_FORMATS[:3], "unix", "ts_format")
    count = DATETIME6_REGS if ts_format == "datetime6" else DATATYPE_REGS[datatype]
    return DeviceTag(
        key=key,
        address=_protocol(t["address"], address_base),
        count=int(t.get("count", count)),
        datatype=datatype,
        word_order=word_order,
        scale=float(t.get("scale", 1.0)),
        offset=float(t.get("offset", 0.0)),
        status_address=(_protocol(t["status_address"], address_base)
                        if t.get("status_address") is not None else None),
        status_map=status_map,
        # Instrument plausibility range only. Legacy `min`/`max` keys held compliance
        # limits and are ignored: a reading above a legal limit is an exceedance to
        # record, not a fault to drop.
        min_val=_opt_float(t.get("range_min")),
        max_val=_opt_float(t.get("range_max")),
        register=_register_type(t.get("register"), default_register),
        null_value=_opt_float(t.get("null_value")),
        ts_format=ts_format,
        **status,
    )


def _channels_from_tags(site_raw: dict, device_raw: dict, device_name: str,
                        conn: Connection, das_type: str = DAS_AVERAGES) -> list:
    tags: dict = {}
    for t in device_raw.get("tags") or []:
        tag = _device_tag(t, conn.register, conn.address_base)
        if tag.key in tags:
            raise ValueError(f"device {device_name}: duplicate tag key {tag.key}")
        tags[tag.key] = tag

    channels, seen = [], set()
    for i, c in enumerate(site_raw.get("channels") or []):
        station = str(c["station"])
        parameter = str(c["parameter"])
        station_type = str(c["type"])
        if station_type not in VALID_STATION_TYPES:
            raise ValueError(f"{station} {parameter}: type must be one of {sorted(VALID_STATION_TYPES)}")
        if (station, parameter) in seen:
            raise ValueError(f"duplicate channel for {station} {parameter}")
        seen.add((station, parameter))

        clock = "collector" if str(c.get("ts_format", "")).lower() == "none" else "das"
        if das_type == DAS_AVERAGES and clock == "das" and ("minute" not in c or "minute_ts" not in c):
            raise ValueError(f"{station} {parameter}: missing 'minute' or 'minute_ts'")

        refs = {}
        for name in CHANNEL_TAG_FIELDS:
            key = c.get(name)
            if key is None:
                refs[name] = None
                continue
            if str(key) not in tags:
                raise ValueError(f"{station} {parameter}: '{key}' is not a tag in device '{device_name}'")
            refs[name] = tags[str(key)]

        if refs["block"] is None and refs["block_ts"] is not None:
            raise ValueError(f"{station} {parameter}: block_ts needs a block")
        if refs["hour"] is None and refs["hour_ts"] is not None:
            raise ValueError(f"{station} {parameter}: hour_ts needs an hour")
        _required(das_type, refs, clock, f"{station} {parameter}")

        fields = [refs[name] for name in CHANNEL_TAG_FIELDS]
        start, count, spans = _span(fields)
        ranged = next(t for t in (refs["minute"], refs["block"], refs["hour"]) if t is not None)
        lo, hi = ranged.min_val, ranged.max_val   # instrument range (range_min/max)
        channels.append(Channel(
            station_id=station,
            station_type=station_type,
            parameter=parameter,
            unit=str(c.get("unit", "")),
            index=i,
            minute=refs["minute"],
            minute_ts=refs["minute_ts"],
            block=refs["block"],
            block_ts=refs["block_ts"],
            span_start=start,
            span_count=count,
            register=_channel_register(fields),
            pollutant=str(c.get("pollutant", "")),
            process=str(c.get("process", "")),
            min_val=lo,
            max_val=hi,
            hour=refs["hour"],
            hour_ts=refs["hour_ts"],
            spans=spans,
            clock=clock,
        ))
    if not channels:
        raise ValueError("site file has no channels")
    return channels


# ---- layout (profile_version 2) -------------------------------------------

def _channels_from_layout(site_raw: dict, device_raw: dict, conn: Connection,
                          das_type: str = DAS_AVERAGES) -> list:
    d = device_raw.get("device") or {}
    layout = d.get("layout") or {}
    fields = {str(k): int(v) for k, v in (layout.get("fields") or {}).items()}
    status = _status_options(layout)
    ts_format = _choice(layout.get("ts_format"), VALID_TS_FORMATS, "unix", "ts_format")
    clock = "collector" if ts_format == "none" else "das"
    if status["status_type"] == "none":
        fields = {k: v for k, v in fields.items() if not k.endswith("_status")}
    if clock == "collector":
        fields = {k: v for k, v in fields.items() if not k.endswith("_ts")}
    value_field, ts_field = REQUIRED_FIELDS[das_type]
    if f"{value_field}_value" not in fields:
        raise ValueError(f"layout.fields must include '{value_field}_value' (das_type {das_type})")
    if ts_field and clock == "das" and ts_field not in fields:
        raise ValueError(f"layout.fields must include '{ts_field}' (das_type {das_type}), "
                         "or set ts_format: none")

    base = int(layout.get("base", 0))
    stride = int(layout["stride"])
    if stride <= 0:
        raise ValueError(f"layout.stride must be positive, got {stride}")
    value_dt = _datatype(layout.get("value_datatype"), "float32")
    value_wo = _word_order(layout.get("value_word_order"), "ABCD")
    ts_dt = _datatype(layout.get("ts_datatype"), "int64" if ts_format == "unix_ms" else "uint32")
    ts_wo = _word_order(layout.get("ts_word_order"), "ABCD")
    status_map = _status_map(layout.get("status_map"))
    register = _register_type(layout.get("register") or d.get("register"), conn.register)
    layout_scale = float(layout.get("scale", 1.0))
    layout_offset = float(layout.get("offset", 0.0))

    ts_regs = DATETIME6_REGS if ts_format == "datetime6" else DATATYPE_REGS[ts_dt]
    field_sizes = {}
    for period in ("minute", "block", "hour"):
        field_sizes.update({f"{period}_value": DATATYPE_REGS[value_dt],
                            f"{period}_status": 1, f"{period}_ts": ts_regs})
    for name, offset in fields.items():
        if name not in field_sizes:
            raise ValueError(f"layout.fields has unknown field '{name}'")
        if offset < 0 or offset + field_sizes[name] > stride:
            raise ValueError(
                f"layout field '{name}' at offset {offset} ({field_sizes[name]} registers) "
                f"does not fit inside stride {stride}")

    def tag(ch_base: int, field_name: str, datatype: str, word_order: str,
            scale: float, offset: float, index: int, suffix: str) -> DeviceTag:
        return DeviceTag(
            key=f"ch{index + 1:02d}_{suffix}",
            address=_protocol(ch_base + fields[field_name], conn.address_base),
            count=field_sizes[field_name],
            datatype=datatype,
            word_order=word_order,
            scale=scale,
            offset=offset,
            status_address=None,
            status_map={},
            min_val=None,
            max_val=None,
            register=register,
            ts_format=ts_format if field_name.endswith("_ts") else "unix",
            **status,
        )

    def period_tags(period: str, ch_base: int, scale: float, offset: float, index: int,
                    lo, hi, suffix: str) -> tuple:
        """(value tag, time tag) for minute / block / hour, or (None, None)."""
        if f"{period}_value" not in fields:
            return None, None
        value = tag(ch_base, f"{period}_value", value_dt, value_wo, scale, offset, index, suffix)
        value = replace(
            value,
            status_address=(_protocol(ch_base + fields[f"{period}_status"], conn.address_base)
                            if f"{period}_status" in fields else None),
            status_map=status_map,
            min_val=lo,
            max_val=hi,
        )
        ts = (tag(ch_base, f"{period}_ts", ts_dt, ts_wo, 1.0, 0.0, index, f"{suffix}_ts")
              if f"{period}_ts" in fields else None)
        return value, ts

    channels, seen, seen_index = [], set(), set()
    for i, c in enumerate(site_raw.get("channels") or []):
        station = str(c["station"])
        parameter = str(c["parameter"])
        station_type = str(c["type"])
        if station_type not in VALID_STATION_TYPES:
            raise ValueError(f"{station} {parameter}: type must be one of {sorted(VALID_STATION_TYPES)}")
        if (station, parameter) in seen:
            raise ValueError(f"duplicate channel for {station} {parameter}")
        seen.add((station, parameter))

        index = int(c.get("index", i))
        if index in seen_index:
            raise ValueError(f"{station} {parameter}: duplicate channel index {index}")
        seen_index.add(index)
        ch_base = base + index * stride
        scale = float(c.get("scale", layout_scale))
        offset = float(c.get("offset", layout_offset))
        # Instrument plausibility range only (range_min / range_max). Compliance limits
        # come from the regulatory catalogue and never feed the fault check.
        lo, hi = _opt_float(c.get("range_min")), _opt_float(c.get("range_max"))

        minute, minute_ts = period_tags("minute", ch_base, scale, offset, index, lo, hi, "min")
        block, block_ts = period_tags("block", ch_base, scale, offset, index, lo, hi, "blk")
        hour, hour_ts = period_tags("hour", ch_base, scale, offset, index, lo, hi, "hr")

        all_fields = [minute, minute_ts, block, block_ts, hour, hour_ts]
        start, count, spans = _span(all_fields)
        channels.append(Channel(
            station_id=station,
            station_type=station_type,
            parameter=parameter,
            unit=str(c.get("unit", "")),
            index=index,
            minute=minute,
            minute_ts=minute_ts,
            block=block,
            block_ts=block_ts,
            span_start=start,
            span_count=count,
            register=_channel_register(all_fields),
            pollutant=str(c.get("pollutant", "")),
            process=str(c.get("process", "")),
            min_val=lo,
            max_val=hi,
            hour=hour,
            hour_ts=hour_ts,
            spans=spans,
            clock=clock,
        ))
    if not channels:
        raise ValueError("site file has no channels")
    return channels


# ---- site resolution -------------------------------------------------------

def site_label(path) -> str:
    p = Path(path)
    return p.parent.name if p.name.lower() in SITE_FILENAMES else p.stem


def list_site_paths(sites_dir=None) -> list:
    """Flat config/sites/*.yaml files and per-factory config/sites/<factory>/site.yaml folders."""
    base = Path(sites_dir) if sites_dir is not None else SITES_DIR
    if not base.exists():
        return []
    out = sorted(base.glob("*.yaml")) + sorted(base.glob("*.yml"))
    for name in SITE_FILENAMES:
        out += sorted(p for p in base.glob(f"*/{name}") if p.is_file())
    return sorted(set(out))


def resolve_site_path(path) -> Path:
    p = Path(path)
    if p.is_dir():
        for name in SITE_FILENAMES:
            candidate = p / name
            if candidate.exists():
                return candidate
        raise FileNotFoundError(f"no site.yaml or site.yml in {p}")
    return p


def _device_path(site_path: Path, device_name: str) -> Path:
    """A device file next to the site file (per-factory folders) or in config/devices."""
    site_resolved = site_path.resolve()
    candidates = [
        site_path.parent / f"{device_name}.yaml",
        site_path.parent / "devices" / f"{device_name}.yaml",
        DEVICES_DIR / f"{device_name}.yaml",
    ]
    for candidate in candidates:
        if candidate.resolve() == site_resolved:
            continue
        if candidate.exists():
            return candidate
    raise FileNotFoundError(
        f"device file '{device_name}.yaml' not found in "
        + ", ".join(str(c.parent) for c in candidates))


def _site_id(raw: dict, site_path: Path) -> str:
    candidate = raw.get("site_id")
    if candidate is None or str(candidate).strip() == "":
        candidate = site_label(site_path)
    text = str(candidate).strip()
    if not SITE_ID_RE.fullmatch(text):
        raise ValueError(
            f"site_id {text!r} must be 1-40 characters of letters, digits, '_' or '-', "
            "starting with a letter or digit")
    return text


def load_site_profile(site_path) -> SiteProfile:
    """A site profile from YAML files. Used only by the one-time import and by tests: at run
    time sites come from the database (storage/site_config.py)."""
    site_path = resolve_site_path(site_path)
    site_raw = _read_yaml(site_path)
    device_name = str(site_raw["site"]["device"])
    device_raw = _read_yaml(_device_path(site_path, device_name))
    return profile_from_raw(site_raw, device_raw, device_name, site_label(site_path))


def profile_from_raw(site_raw: dict, device_raw: dict, device_name: str | None = None,
                     default_site_id: str = "") -> SiteProfile:
    """A site profile from the site and device dictionaries (no files): what load_site_profile
    reads from YAML, built in memory (onboarding activation stores one per DAS)."""
    s = site_raw["site"]
    device_name = str(device_name or s["device"])
    d = device_raw.get("device") or {}
    conn = _connection(d.get("connection"), site_raw.get("connection"))

    version = int(device_raw.get("profile_version", 1))
    das_type = _choice(d.get("das_type"), VALID_DAS_TYPES, DAS_AVERAGES, "das_type")
    period_minutes = _period_minutes_option(das_type, d.get("period_minutes"))
    if "layout" in d:
        channels = _channels_from_layout(site_raw, device_raw, conn, das_type)
        version = max(version, 2)
    else:
        channels = _channels_from_tags(site_raw, device_raw, device_name, conn, das_type)

    registers = {}
    for key, value in (d.get("registers") or {}).items():
        registers[str(key)] = _protocol(value, conn.address_base)

    return SiteProfile(
        site_id=_site_id(s, Path(default_site_id or "site")),
        name=str(s["name"]),
        state=str(s.get("state") or "UNIVERSAL"),   # older files: a label only (one universal rule set)
        timezone=str(s.get("timezone", "Asia/Kolkata")),
        device=device_name,
        connection=conn,
        polling=_polling(d.get("polling")),
        channels=tuple(channels),
        industries=tuple(str(x) for x in (s.get("industries") or [])),
        industry_name=str(s.get("industry_name", "") or ""),
        attributes={str(k): str(v) for k, v in (s.get("attributes") or {}).items()},
        registers=registers,
        profile_version=version,
        address=str(s.get("address", "") or ""),
        city=str(s.get("city", "") or ""),
        district=str(s.get("district", "") or ""),
        state_name=str(s.get("state_name", "") or ""),
        conditions=dict(s.get("conditions") or {}) if isinstance(s.get("conditions"), dict) else {},
        das_type=das_type,
        period_minutes=period_minutes,
        standard=_standard_code(s.get("standard")),
    )


def _standard_code(raw) -> str:
    """site.standard: a file in config/standards (blank = india_cpcb, as before)."""
    from common.standards import DEFAULT_STANDARD, load_standard
    code = str(raw or "").strip() or DEFAULT_STANDARD
    load_standard(code)            # unknown code: a clear error naming the files
    return code
