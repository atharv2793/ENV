"""Serialize/deserialize legacy SiteProfile objects into DB config snapshots.

Allows the existing Modbus DAS reader/collector logic to run from the DB-backed
registry with no runtime dependency on YAML files.
"""
from __future__ import annotations

from typing import Optional

from common.device_profile import (
    Channel,
    Connection,
    DeviceTag,
    Polling,
    SiteProfile,
)


def _tag_to_dict(tag: Optional[DeviceTag]) -> dict | None:
    if tag is None:
        return None
    return {
        "key": tag.key,
        "address": tag.address,
        "count": tag.count,
        "datatype": tag.datatype,
        "word_order": tag.word_order,
        "scale": tag.scale,
        "offset": tag.offset,
        "status_address": tag.status_address,
        "status_map": {str(k): v for k, v in tag.status_map.items()},
        "min_val": tag.min_val,
        "max_val": tag.max_val,
        "register": tag.register,
        "null_value": tag.null_value,
        "status_type": tag.status_type,
        "status_bits": [[bit, flag] for bit, flag in tag.status_bits],
        "ts_format": tag.ts_format,
    }


def _tag_from_dict(data: dict | None) -> DeviceTag | None:
    if not data:
        return None
    status_map = {int(k): v for k, v in (data.get("status_map") or {}).items()}
    return DeviceTag(
        key=str(data["key"]),
        address=int(data["address"]),
        count=int(data["count"]),
        datatype=str(data["datatype"]),
        word_order=str(data["word_order"]),
        scale=float(data.get("scale", 1.0)),
        offset=float(data.get("offset", 0.0)),
        status_address=(int(data["status_address"])
                        if data.get("status_address") is not None else None),
        status_map=status_map,
        min_val=(float(data["min_val"]) if data.get("min_val") is not None else None),
        max_val=(float(data["max_val"]) if data.get("max_val") is not None else None),
        register=str(data.get("register", "holding")),
        null_value=(float(data["null_value"]) if data.get("null_value") is not None else None),
        status_type=str(data.get("status_type", "code")),
        status_bits=tuple((int(b), str(f)) for b, f in (data.get("status_bits") or [])),
        ts_format=str(data.get("ts_format", "unix")),
    )


def profile_to_snapshot(profile: SiteProfile) -> dict:
    conn = profile.connection
    return {
        "profile_version": profile.profile_version,
        "site_id": profile.site_id,
        "name": profile.name,
        "state": profile.state,
        "timezone": profile.timezone,
        "device": profile.device,
        "industries": list(profile.industries),
        "industry_name": profile.industry_name,
        "attributes": dict(profile.attributes),
        "address": profile.address,
        "city": profile.city,
        "district": profile.district,
        "state_name": profile.state_name,
        "conditions": dict(profile.conditions),
        "connection": {
            "type": conn.type,
            "host": conn.host,
            "port": conn.port,
            "serial_port": conn.serial_port,
            "baudrate": conn.baudrate,
            "parity": conn.parity,
            "stopbits": conn.stopbits,
            "timeout_s": conn.timeout_s,
            "unit_id": conn.unit_id,
            "address_base": conn.address_base,
            "register": conn.register,
        },
        "polling": {
            "interval_s": profile.polling.interval_s,
            "retries": profile.polling.retries,
            "backoff_s": profile.polling.backoff_s,
        },
        "registers": dict(profile.registers),
        "das_type": profile.das_type,
        "period_minutes": getattr(profile, "period_minutes", 0),
        "standard": getattr(profile, "standard", "india_cpcb"),
        "channels": [{
            "station_id": ch.station_id,
            "station_type": ch.station_type,
            "parameter": ch.parameter,
            "unit": ch.unit,
            "index": ch.index,
            "minute": _tag_to_dict(ch.minute),
            "minute_ts": _tag_to_dict(ch.minute_ts),
            "block": _tag_to_dict(ch.block),
            "block_ts": _tag_to_dict(ch.block_ts),
            "hour": _tag_to_dict(ch.hour),
            "hour_ts": _tag_to_dict(ch.hour_ts),
            "spans": [list(x) for x in ch.spans],
            "clock": ch.clock,
            "span_start": ch.span_start,
            "span_count": ch.span_count,
            "register": ch.register,
            "pollutant": ch.pollutant,
            "process": ch.process,
            "min_val": ch.min_val,
            "max_val": ch.max_val,
        } for ch in profile.channels],
    }


def profile_from_snapshot(data: dict) -> SiteProfile:
    c = data.get("connection") or {}
    conn = Connection(
        type=str(c.get("type", "tcp")),
        host=c.get("host"),
        port=int(c.get("port", 502)),
        serial_port=c.get("serial_port"),
        baudrate=int(c.get("baudrate", 9600)),
        parity=str(c.get("parity", "N")),
        stopbits=int(c.get("stopbits", 1)),
        timeout_s=float(c.get("timeout_s", 3)),
        unit_id=int(c.get("unit_id", 1)),
        address_base=int(c.get("address_base", 0)),
        register=str(c.get("register", "holding")),
    )
    p = data.get("polling") or {}
    polling = Polling(
        interval_s=float(p.get("interval_s", 10)),
        retries=max(1, int(p.get("retries", 3))),
        backoff_s=float(p.get("backoff_s", 1)),
    )
    channels = []
    for ch in data.get("channels") or []:
        channels.append(Channel(
            station_id=str(ch["station_id"]),
            station_type=str(ch["station_type"]),
            parameter=str(ch["parameter"]),
            unit=str(ch.get("unit", "")),
            index=int(ch["index"]),
            minute=_tag_from_dict(ch.get("minute")),
            minute_ts=_tag_from_dict(ch.get("minute_ts")),
            hour=_tag_from_dict(ch.get("hour")),
            hour_ts=_tag_from_dict(ch.get("hour_ts")),
            spans=tuple((int(a), int(n)) for a, n in (ch.get("spans") or [])),
            clock=str(ch.get("clock", "das")),
            block=_tag_from_dict(ch.get("block")),
            block_ts=_tag_from_dict(ch.get("block_ts")),
            span_start=int(ch["span_start"]),
            span_count=int(ch["span_count"]),
            register=str(ch.get("register", "holding")),
            pollutant=str(ch.get("pollutant", "")),
            process=str(ch.get("process", "")),
            min_val=(float(ch["min_val"]) if ch.get("min_val") is not None else None),
            max_val=(float(ch["max_val"]) if ch.get("max_val") is not None else None),
        ))
    return SiteProfile(
        site_id=str(data["site_id"]),
        name=str(data["name"]),
        state=str(data["state"]),
        timezone=str(data.get("timezone", "Asia/Kolkata")),
        device=str(data["device"]),
        connection=conn,
        polling=polling,
        channels=tuple(channels),
        industries=tuple(str(x) for x in (data.get("industries") or [])),
        industry_name=str(data.get("industry_name", "")),
        attributes={str(k): str(v) for k, v in (data.get("attributes") or {}).items()},
        registers={str(k): int(v) for k, v in (data.get("registers") or {}).items()},
        profile_version=int(data.get("profile_version", 1)),
        address=str(data.get("address", "")),
        city=str(data.get("city", "")),
        district=str(data.get("district", "")),
        state_name=str(data.get("state_name", "")),
        conditions=dict(data.get("conditions") or {}),
        das_type=str(data.get("das_type", "das_averages")),
        period_minutes=int(data.get("period_minutes") or 0),
        standard=str(data.get("standard") or "india_cpcb"),
    )
