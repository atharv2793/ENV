"""Validation gate for an OCEMS site configuration.

Runs offline checks (profile, state rules, channels, ranges) and, unless --offline,
a read-only live check against the DAS. Exit code 0 means the site is safe to run.

    python -m tools.validate_site config/sites/<site>.yaml
    python -m tools.validate_site config/sites/<site>.yaml --offline
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from common.device_profile import (DATATYPE_REGS, VALID_STATION_TYPES, SiteProfile,
                                   load_site_profile, resolve_site_path)
from common.state_rules import load_state
from gateway.modbus_source import ChannelReading, ModbusSource


@dataclass
class LiveCheck:
    ok: bool
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    readings: list = field(default_factory=list)
    das: dict = field(default_factory=dict)


def validate_profile(profile: SiteProfile) -> list:
    """Offline structural validation. Returns a list of error strings."""
    errors: list = []

    if not profile.name.strip():
        errors.append("site.name is empty")
    try:
        ZoneInfo(profile.timezone)
    except Exception:
        errors.append(f"site.timezone '{profile.timezone}' is not a valid timezone")
    try:
        load_state(profile.state)
    except Exception as exc:
        errors.append(f"state rules: {exc}")

    conn = profile.connection
    if conn.type == "tcp" and not conn.host:
        errors.append("connection.host is required for TCP")
    if conn.type == "rtu" and not conn.serial_port:
        errors.append("connection.serial_port is required for RTU")
    if not 0 <= conn.unit_id <= 247:
        errors.append(f"connection.unit_id {conn.unit_id} must be 0..247")
    if conn.timeout_s <= 0:
        errors.append("connection.timeout_s must be > 0")
    if profile.polling.interval_s <= 0:
        errors.append("polling.interval_s must be > 0")

    if not profile.channels:
        errors.append("site file has no channels")
    seen_keys, seen_index = set(), set()
    for ch in profile.channels:
        label = f"{ch.station_id} {ch.parameter}"
        if ch.station_type not in VALID_STATION_TYPES:
            errors.append(f"{label}: station type must be STACK or EFFLUENT")
        if not ch.parameter.strip():
            errors.append(f"{ch.station_id}: parameter is empty")
        if not ch.unit.strip():
            errors.append(f"{label}: unit is empty")
        if (ch.station_id, ch.parameter) in seen_keys:
            errors.append(f"{label}: duplicate station+parameter channel")
        seen_keys.add((ch.station_id, ch.parameter))
        if ch.index in seen_index:
            errors.append(f"{label}: duplicate channel index {ch.index}")
        seen_index.add(ch.index)

        if ch.minute.datatype not in DATATYPE_REGS:
            errors.append(f"{label}: unsupported minute datatype {ch.minute.datatype}")
        if ch.minute.scale == 0:
            errors.append(f"{label}: minute scale cannot be 0")
        if ch.min_val is not None and ch.max_val is not None and ch.min_val > ch.max_val:
            errors.append(f"{label}: min {ch.min_val} is greater than max {ch.max_val}")
        if ch.span_count <= 0:
            errors.append(f"{label}: channel has an empty read span")
        if ch.block is None and ch.block_ts is not None:
            errors.append(f"{label}: block_ts needs a block value register")
        if ch.minute.address < 0 or ch.minute_ts.address < 0:
            errors.append(f"{label}: negative register address")
        if ch.minute.status_address is not None and not ch.minute.status_map:
            errors.append(f"{label}: minute status register has no status_map")
        if ch.block is not None and ch.block.status_address is not None and not ch.block.status_map:
            errors.append(f"{label}: block status register has no status_map")

    if profile.metadata is not None:
        cl = profile.metadata.channels
        if cl.stride <= 0:
            errors.append("device metadata.channel.stride must be positive")
        if profile.metadata.industry_registers <= 0:
            errors.append("device metadata.industry.registers must be positive")
        span = max(cl.station.offset + cl.station.registers,
                   cl.process.offset + cl.process.registers,
                   cl.type.offset + cl.type.registers)
        if span > cl.stride:
            errors.append(f"device metadata channel fields span {span} registers, "
                          f"larger than stride {cl.stride}")
    return errors


def validate_live(profile: SiteProfile) -> LiveCheck:
    """Read-only test against the DAS. Fails on connection/read failures or zero usable data."""
    source = ModbusSource(profile)
    try:
        try:
            source._ensure_connected()
            readings: list[ChannelReading] = source.read_snapshot()
            das = source.read_das_status()
        except Exception as exc:
            return LiveCheck(False, [f"connection failed: {exc}"])
    finally:
        source.close()

    errors, warnings = [], []
    if not readings:
        return LiveCheck(False, ["read returned no channels"])

    for r, ch in zip(readings, profile.channels):
        label = f"{ch.station_id} {ch.parameter}"
        if r.error and "channel read failed" in r.error:
            errors.append(f"{label}: {r.error}")
        elif r.minute_status == "F":
            warnings.append(f"{label}: no usable 1-minute value ({r.error or 'status F'})")
        elif r.minute_status != "U":
            warnings.append(f"{label}: current 1-minute flag is {r.minute_status}")

    if sum(1 for r in readings if r.minute_status == "U") == 0:
        errors.append("no channel has a usable 1-minute value; check addresses, datatype, "
                      "word order, status map, timestamps and plausible range")

    if das.get("errors"):
        # Declared status registers that cannot be read are a configuration mistake.
        errors.extend(f"DAS status register: {e}" for e in das["errors"])
    if profile.registers.get("channel_count") is not None and "channel_count" in das:
        highest = max(ch.index for ch in profile.channels) + 1
        if int(das["channel_count"]) < highest:
            errors.append(f"DAS reports {das['channel_count']} channels, but site file uses "
                          f"channel index up to {highest - 1}")

    if profile.metadata is not None:
        from gateway.metadata_reader import read_station_labels
        probe = ModbusSource(profile)
        try:
            read_station_labels(probe, profile)
        except ValueError as exc:
            errors.append(f"DAS metadata mismatch: {exc}")
        except Exception as exc:
            warnings.append(f"DAS metadata registers not readable ({exc}); site-file labels will be used")
        finally:
            probe.close()

    return LiveCheck(not errors, errors, warnings, readings, das)


def _fmt_table(readings: list, channels) -> str:
    lines = [f"{'station':<20}{'parameter':<10}{'1-min':>12}{'flag':>5}  {'time':<16}"
             f"{'15-min':>12}{'flag':>5}  error"]
    for r, ch in zip(readings, channels):
        m = "" if r.minute_value is None else f"{r.minute_value:.3f}"
        b = "" if r.block_value is None else f"{r.block_value:.3f}"
        mt = r.minute_start.strftime("%Y-%m-%d %H:%M") if r.minute_start else "-"
        lines.append(f"{r.station_id[:19]:<20}{r.parameter[:9]:<10}{m:>12}{r.minute_status:>5}  "
                     f"{mt:<16}{b:>12}{r.block_status:>5}  {r.error or ''}")
    return "\n".join(lines)


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print("usage: python -m tools.validate_site config/sites/<site>.yaml [--offline]")
        return 1
    offline = "--offline" in args
    args = [a for a in args if a != "--offline"]
    path = resolve_site_path(args[0])
    try:
        profile = load_site_profile(path)
    except Exception as exc:
        print(f"FAIL: could not load site profile: {exc}")
        return 1

    print(f"Site: {profile.site_id} ({profile.name}) | state {profile.state} | "
          f"timezone {profile.timezone} | device {profile.device} | profile v{profile.profile_version}")
    errors = validate_profile(profile)
    if errors:
        print("\nOffline validation failed:")
        for e in errors:
            print(f"  - {e}")
        return 1
    print(f"Offline validation OK: {len(profile.channels)} channels")

    if offline:
        return 0

    live = validate_live(profile)
    for w in live.warnings:
        print(f"WARN: {w}")
    if live.readings:
        print()
        print(_fmt_table(live.readings, profile.channels))
    if live.das:
        print(f"\nDAS status: { {k: v for k, v in live.das.items() if k != 'errors'} }")
    if live.errors:
        print("\nLive validation failed:")
        for e in live.errors:
            print(f"  - {e}")
        return 1
    print("\nLive validation OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
