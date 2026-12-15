"""Loads a site file and the device file it references.

config/sites/<site>.yaml     device, state, connection overrides, and for each channel which device tags
                             hold its 1-minute value, 1-minute start time, 15-minute value, and 15-minute start time
config/devices/<device>.yaml how to read that DAS over Modbus (addresses, types, status codes)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

DEVICES_DIR = Path("config/devices")
VALID_DATATYPES = {"float32", "uint16", "int16", "uint32"}
VALID_WORD_ORDERS = {"big", "little"}
VALID_CONNECTIONS = {"tcp", "rtu"}
VALID_STATION_TYPES = {"STACK", "EFFLUENT"}
VALID_FLAG_CODES = set("UCZMDF")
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


@dataclass(frozen=True)
class Channel:
    station_id: str
    station_type: str
    parameter: str
    unit: str
    minute: DeviceTag
    minute_ts: DeviceTag
    block: DeviceTag
    block_ts: DeviceTag
    pollutant: str = ""
    process: str = ""


@dataclass(frozen=True)
class SiteProfile:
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


def _read_yaml(path) -> dict:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"file not found: {p}")
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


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
    )


def _polling(p: dict) -> Polling:
    p = p or {}
    return Polling(
        interval_s=float(p.get("interval_s", 10)),
        retries=max(1, int(p.get("retries", 3))),
        backoff_s=float(p.get("backoff_s", 1)),
    )


def _device_tag(t: dict) -> DeviceTag:
    key = str(t["key"])
    datatype = t.get("datatype", "float32")
    word_order = t.get("word_order", "big")
    if datatype not in VALID_DATATYPES:
        raise ValueError(f"tag {key}: bad datatype {datatype}")
    if word_order not in VALID_WORD_ORDERS:
        raise ValueError(f"tag {key}: bad word_order {word_order}")
    status_map = {int(k): str(v) for k, v in (t.get("status_map") or {}).items()}
    bad = [v for v in status_map.values() if v not in VALID_FLAG_CODES]
    if bad:
        raise ValueError(f"tag {key}: status_map uses unknown flags {bad}")
    default_count = 1 if datatype in ("uint16", "int16") else 2
    return DeviceTag(
        key=key,
        address=int(t["address"]),
        count=int(t.get("count", default_count)),
        datatype=datatype,
        word_order=word_order,
        scale=float(t.get("scale", 1.0)),
        offset=float(t.get("offset", 0.0)),
        status_address=int(t["status_address"]) if t.get("status_address") is not None else None,
        status_map=status_map,
        min_val=float(t["min"]) if t.get("min") is not None else None,
        max_val=float(t["max"]) if t.get("max") is not None else None,
    )


def load_site_profile(site_path) -> SiteProfile:
    site_raw = _read_yaml(site_path)
    s = site_raw["site"]
    device_name = str(s["device"])
    device_raw = _read_yaml(DEVICES_DIR / f"{device_name}.yaml")
    d = device_raw.get("device") or {}

    tags: dict = {}
    for t in device_raw.get("tags") or []:
        tag = _device_tag(t)
        if tag.key in tags:
            raise ValueError(f"device {device_name}: duplicate tag key {tag.key}")
        tags[tag.key] = tag

    channels, seen = [], set()
    for c in site_raw.get("channels") or []:
        station = str(c["station"])
        parameter = str(c["parameter"])
        station_type = str(c["type"])
        if station_type not in VALID_STATION_TYPES:
            raise ValueError(f"{station} {parameter}: type must be one of {sorted(VALID_STATION_TYPES)}")
        if (station, parameter) in seen:
            raise ValueError(f"duplicate channel for {station} {parameter}")
        seen.add((station, parameter))

        refs = {}
        for field in CHANNEL_TAG_FIELDS:
            if field not in c:
                raise ValueError(f"{station} {parameter}: missing '{field}'")
            key = str(c[field])
            if key not in tags:
                raise ValueError(f"{station} {parameter}: '{key}' is not a tag in device '{device_name}'")
            refs[field] = tags[key]
        if refs["minute"].datatype != "float32" or refs["block"].datatype != "float32":
            raise ValueError(f"{station} {parameter}: minute and block tags must be float32")
        if refs["minute_ts"].datatype != "uint32" or refs["block_ts"].datatype != "uint32":
            raise ValueError(f"{station} {parameter}: minute_ts and block_ts tags must be uint32")

        channels.append(Channel(
            station_id=station,
            station_type=station_type,
            parameter=parameter,
            unit=str(c.get("unit", "")),
            minute=refs["minute"],
            minute_ts=refs["minute_ts"],
            block=refs["block"],
            block_ts=refs["block_ts"],
            pollutant=str(c.get("pollutant", "")),
            process=str(c.get("process", "")),
        ))
    if not channels:
        raise ValueError("site file has no channels")

    return SiteProfile(
        name=str(s["name"]),
        state=str(s["state"]),
        timezone=str(s.get("timezone", "Asia/Kolkata")),
        device=device_name,
        connection=_connection(d.get("connection"), site_raw.get("connection")),
        polling=_polling(d.get("polling")),
        channels=tuple(channels),
        industries=tuple(str(x) for x in (s.get("industries") or [])),
        industry_name=str(s.get("industry_name", "") or ""),
        attributes={str(k): str(v) for k, v in (s.get("attributes") or {}).items()},
    )