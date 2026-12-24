"""Validation gate for an OCEMS site configuration.

Runs offline checks (profile, state rules, channels, ranges) and, unless --offline,
a read-only live check against the DAS. Exit code 0 means the site is safe to run.

    python -m tools.validate_site <site_id> [--device <DAS>]
    python -m tools.validate_site <site_id> --offline
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from common.device_profile import DATATYPE_REGS, VALID_STATION_TYPES, SiteProfile
from common.state_rules import load_data_rules
from gateway.modbus_source import ChannelReading, ModbusSource


@dataclass
class LiveCheck:
    ok: bool
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    readings: list = field(default_factory=list)
    das: dict = field(default_factory=dict)


# What each kind of DAS publishes: (label, ChannelReading field prefix).
MAIN_PERIOD = {"das_averages": ("1-minute value", "minute"), "instant": ("live value", "minute"),
               "period_15m": ("15-minute value", "block"), "period_1h": ("1-hour value", "hour")}


def main_period(profile) -> tuple:
    if getattr(profile, "das_type", "") == "period_n":
        return (f"{profile.period_minutes}-minute value", "block")
    return MAIN_PERIOD.get(getattr(profile, "das_type", "das_averages"), MAIN_PERIOD["das_averages"])


def period_fit_warning(profile, start) -> str | None:
    """period_n: a DAS time that is not on an N-minute slot means N is set wrong."""
    n = getattr(profile, "period_minutes", 0) if getattr(profile, "das_type", "") == "period_n" else 0
    if not n or start is None:
        return None
    if start.second or (start.hour * 60 + start.minute) % n:
        return (f"DAS time {start:%H:%M} does not fit {n}-minute periods: check 'every N min' "
                "against the DAS vendor document (the collector would refuse these values)")
    return None


def main_value(r: ChannelReading, prefix: str) -> tuple:
    """(value, flag, start) of the period this DAS publishes."""
    return (getattr(r, f"{prefix}_value"), getattr(r, f"{prefix}_status") or "F",
            getattr(r, f"{prefix}_start"))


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
        load_data_rules(profile.timezone)
    except Exception as exc:
        errors.append(f"data rules: {exc}")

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

        main = next((t for t in (ch.minute, ch.block, ch.hour) if t is not None), None)
        if main is None:
            errors.append(f"{label}: channel has no value register")
            continue
        if main.datatype not in DATATYPE_REGS:
            errors.append(f"{label}: unsupported value datatype {main.datatype}")
        if main.scale == 0:
            errors.append(f"{label}: value scale cannot be 0")
        if ch.min_val is not None and ch.max_val is not None and ch.min_val > ch.max_val:
            errors.append(f"{label}: min {ch.min_val} is greater than max {ch.max_val}")
        if ch.span_count <= 0:
            errors.append(f"{label}: channel has an empty read span")
        if ch.block is None and ch.block_ts is not None:
            errors.append(f"{label}: block_ts needs a block value register")
        tags = [t for t in (ch.minute, ch.minute_ts, ch.block, ch.block_ts, ch.hour, ch.hour_ts)
                if t is not None]
        if any(t.address < 0 for t in tags):
            errors.append(f"{label}: negative register address")
        for name, tag in (("minute", ch.minute), ("block", ch.block), ("hour", ch.hour)):
            if tag is not None and tag.status_address is not None and tag.status_type == "code" \
                    and not tag.status_map:
                errors.append(f"{label}: {name} status register has no status_map")

    return errors


def validate_live(profile: SiteProfile, fresh_simulator: bool = False) -> LiveCheck:
    """Read-only test against the DAS. Fails on connection/read failures or zero usable data.

    Judged by what this kind of DAS publishes (1-minute, live, 15-minute or 1-hour value).
    fresh_simulator: a temporary simulator that has just started cannot have finished a
    15-minute or 1-hour period, so for those types a clean register read passes."""
    label_main, prefix = main_period(profile)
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

    waiting = fresh_simulator and prefix in ("block", "hour")   # period_n uses block too
    for r, ch in zip(readings, profile.channels):
        label = f"{ch.station_id} {ch.parameter}"
        value, flag, start = main_value(r, prefix)
        if r.error and "channel read failed" in r.error:
            errors.append(f"{label}: {r.error}")
        elif waiting and start is None:
            continue
        elif flag == "F":
            warnings.append(f"{label}: no usable {label_main} ({r.error or 'status F'})")
        elif flag != "U":
            warnings.append(f"{label}: current {label_main} flag is {flag}")
        fit = period_fit_warning(profile, start) if ch.clock == "das" else None
        if fit:
            warnings.append(f"{label}: {fit}")

    usable = sum(1 for r in readings if main_value(r, prefix)[1] == "U")
    if waiting and not errors and all(main_value(r, prefix)[2] is None for r in readings):
        warnings.append(f"Registers were read, but the simulator has not finished its first "
                        f"{label_main.split(' ')[0]} period yet, so no {label_main} exists to check. "
                        "The real DAS will have published one.")
    elif usable == 0:
        errors.append(f"no channel has a usable {label_main}; check addresses, datatype, "
                      "word order, status map / bits, timestamps and plausible range")

    if das.get("errors"):
        # Declared status registers that cannot be read are a configuration mistake.
        errors.extend(f"DAS status register: {e}" for e in das["errors"])
    if profile.registers.get("channel_count") is not None and "channel_count" in das:
        highest = max(ch.index for ch in profile.channels) + 1
        if int(das["channel_count"]) < highest:
            errors.append(f"DAS reports {das['channel_count']} channels, but site file uses "
                          f"channel index up to {highest - 1}")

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
    """python -m tools.validate_site <site_id> [--device <DAS>] [--offline]: every DAS of the
    site (or the one named), from the database configuration."""
    args = sys.argv[1:]
    if not args:
        print("usage: python -m tools.validate_site <site_id> [--device <DAS>] [--offline]")
        return 1
    offline = "--offline" in args
    device = args[args.index("--device") + 1] if "--device" in args else None
    try:
        from storage.site_config import load_site_config
        cfg = load_site_config(args[0])
        profiles = [cfg.device(device)] if device else list(cfg.devices)
    except Exception as exc:
        print(f"FAIL: could not load site {args[0]}: {exc}")
        return 1
    worst = 0
    for profile in profiles:
        worst = max(worst, _validate_one(profile, offline))
    return worst


def _validate_one(profile, offline: bool) -> int:
    print(f"\nSite: {profile.site_id} ({profile.name}) | "
          f"timezone {profile.timezone} | DAS {profile.device} | profile v{profile.profile_version}")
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
