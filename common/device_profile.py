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
its timestamp in separate transactions.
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
STATES_DIR = ROOT / "config" / "states"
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
CHANNEL_TAG_FIELDS = ("minute", "minute_ts", "block", "block_ts")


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


@dataclass(frozen=True)
class Channel:
    station_id: str
    station_type: str
    parameter: str
    unit: str
    index: int
    minute: DeviceTag
    minute_ts: DeviceTag
    block: Optional[DeviceTag]
    block_ts: Optional[DeviceTag]
    span_start: int
    span_count: int
    register: str = "holding"
    pollutant: str = ""
    process: str = ""
    min_val: Optional[float] = None
    max_val: Optional[float] = None


@dataclass(frozen=True)
class TextField:
    offset: int
    registers: int


@dataclass(frozen=True)
class ChannelMetadata:
    base: int
    stride: int
    station: TextField
    process: TextField
    type: TextField
    register: str = "holding"


@dataclass(frozen=True)
class MetadataLayout:
    """Optional DAS-published station labels (ASCII text registers)."""
    industry_address: int
    industry_registers: int
    channels: ChannelMetadata
    register: str = "holding"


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
    metadata: Optional[MetadataLayout] = None
    profile_version: int = 1
    # Additive factory / company metadata (older site files leave these empty).
    address: str = ""
    city: str = ""
    district: str = ""
    state_name: str = ""
    conditions: dict = field(default_factory=dict)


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
    """Smallest contiguous register range that covers every field of a channel."""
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
    if end - start > MAX_SPAN:
        raise ValueError(
            f"channel needs {end - start} contiguous registers, above the Modbus limit of {MAX_SPAN}; "
            "spread the fields closer together or use a separate device for this channel")
    return start, end - start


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
    return DeviceTag(
        key=key,
        address=_protocol(t["address"], address_base),
        count=int(t.get("count", DATATYPE_REGS[datatype])),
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
    )


def _channels_from_tags(site_raw: dict, device_raw: dict, device_name: str,
                        conn: Connection) -> list:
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

        if "minute" not in c or "minute_ts" not in c:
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

        fields = [refs["minute"], refs["minute_ts"], refs["block"], refs["block_ts"]]
        start, count = _span(fields)
        lo, hi = refs["minute"].min_val, refs["minute"].max_val   # instrument range (range_min/max)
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
        ))
    if not channels:
        raise ValueError("site file has no channels")
    return channels


# ---- layout (profile_version 2) -------------------------------------------

def _channels_from_layout(site_raw: dict, device_raw: dict, conn: Connection) -> list:
    d = device_raw.get("device") or {}
    layout = d.get("layout") or {}
    fields = {str(k): int(v) for k, v in (layout.get("fields") or {}).items()}
    for required in ("minute_value", "minute_ts"):
        if required not in fields:
            raise ValueError(f"layout.fields must include '{required}'")

    base = int(layout.get("base", 0))
    stride = int(layout["stride"])
    if stride <= 0:
        raise ValueError(f"layout.stride must be positive, got {stride}")
    value_dt = _datatype(layout.get("value_datatype"), "float32")
    value_wo = _word_order(layout.get("value_word_order"), "ABCD")
    ts_dt = _datatype(layout.get("ts_datatype"), "uint32")
    ts_wo = _word_order(layout.get("ts_word_order"), "ABCD")
    status_map = _status_map(layout.get("status_map"))
    register = _register_type(layout.get("register") or d.get("register"), conn.register)
    layout_scale = float(layout.get("scale", 1.0))
    layout_offset = float(layout.get("offset", 0.0))

    field_sizes = {
        "minute_value": DATATYPE_REGS[value_dt],
        "minute_status": 1,
        "minute_ts": DATATYPE_REGS[ts_dt],
        "block_value": DATATYPE_REGS[value_dt],
        "block_status": 1,
        "block_ts": DATATYPE_REGS[ts_dt],
    }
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
            count=DATATYPE_REGS[datatype],
            datatype=datatype,
            word_order=word_order,
            scale=scale,
            offset=offset,
            status_address=None,
            status_map={},
            min_val=None,
            max_val=None,
            register=register,
        )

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

        minute = tag(ch_base, "minute_value", value_dt, value_wo, scale, offset, index, "min")
        minute = replace(
            minute,
            status_address=(_protocol(ch_base + fields["minute_status"], conn.address_base)
                            if "minute_status" in fields else None),
            status_map=status_map,
            min_val=lo,
            max_val=hi,
        )
        minute_ts = tag(ch_base, "minute_ts", ts_dt, ts_wo, 1.0, 0.0, index, "min_ts")

        block = block_ts = None
        if "block_value" in fields:
            block = tag(ch_base, "block_value", value_dt, value_wo, scale, offset, index, "blk")
            block = replace(
                block,
                status_address=(_protocol(ch_base + fields["block_status"], conn.address_base)
                                if "block_status" in fields else None),
                status_map=status_map,
                min_val=lo,
                max_val=hi,
            )
            if "block_ts" in fields:
                block_ts = tag(ch_base, "block_ts", ts_dt, ts_wo, 1.0, 0.0, index, "blk_ts")

        all_fields = [minute, minute_ts, block, block_ts]
        start, count = _span(all_fields)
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
        ))
    if not channels:
        raise ValueError("site file has no channels")
    return channels


# ---- optional DAS-published metadata --------------------------------------

def _text_field(raw: dict, default_offset: int, default_regs: int) -> TextField:
    raw = raw or {}
    offset, regs = int(raw.get("offset", default_offset)), int(raw.get("registers", default_regs))
    if offset < 0 or regs <= 0:
        raise ValueError(f"metadata field needs offset >= 0 and registers > 0, got {offset}/{regs}")
    return TextField(offset=offset, registers=regs)


def _metadata_layout(d: dict, conn: Connection) -> Optional[MetadataLayout]:
    raw = d.get("metadata")
    if not raw:
        return None
    raw = raw if isinstance(raw, dict) else {}
    register = _register_type(raw.get("register") or d.get("register"), conn.register)
    industry = raw.get("industry") or {}
    if not industry or "address" not in industry:
        raise ValueError("device.metadata needs industry.address")
    ch = raw.get("channel") or {}
    if "base" not in ch or "stride" not in ch:
        raise ValueError("device.metadata.channel needs base and stride")
    channels = ChannelMetadata(
        base=_protocol(ch["base"], conn.address_base),
        stride=int(ch["stride"]),
        station=_text_field(ch.get("station"), 0, 10),
        process=_text_field(ch.get("process"), 10, 40),
        type=_text_field(ch.get("type"), 50, 4),
        register=register,
    )
    return MetadataLayout(
        industry_address=_protocol(industry["address"], conn.address_base),
        industry_registers=int(industry.get("registers", 32)),
        channels=channels,
        register=register,
    )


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
    site_path = resolve_site_path(site_path)
    site_raw = _read_yaml(site_path)
    s = site_raw["site"]
    device_name = str(s["device"])
    device_raw = _read_yaml(_device_path(site_path, device_name))
    d = device_raw.get("device") or {}
    conn = _connection(d.get("connection"), site_raw.get("connection"))

    version = int(device_raw.get("profile_version", 1))
    if "layout" in d:
        channels = _channels_from_layout(site_raw, device_raw, conn)
        version = max(version, 2)
    else:
        channels = _channels_from_tags(site_raw, device_raw, device_name, conn)

    registers = {}
    for key, value in (d.get("registers") or {}).items():
        registers[str(key)] = _protocol(value, conn.address_base)

    return SiteProfile(
        site_id=_site_id(s, site_path),
        name=str(s["name"]),
        state=str(s["state"]),
        timezone=str(s.get("timezone", "Asia/Kolkata")),
        device=device_name,
        connection=conn,
        polling=_polling(d.get("polling")),
        channels=tuple(channels),
        industries=tuple(str(x) for x in (s.get("industries") or [])),
        industry_name=str(s.get("industry_name", "") or ""),
        attributes={str(k): str(v) for k, v in (s.get("attributes") or {}).items()},
        registers=registers,
        metadata=_metadata_layout(d, conn),
        profile_version=version,
        address=str(s.get("address", "") or ""),
        city=str(s.get("city", "") or ""),
        district=str(s.get("district", "") or ""),
        state_name=str(s.get("state_name", "") or ""),
        conditions=dict(s.get("conditions") or {}) if isinstance(s.get("conditions"), dict) else {},
    )
