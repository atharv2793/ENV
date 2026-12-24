"""Receiver-side live console. Shows everything the DAS publishes over Modbus.

    streamlit run tools/receiver_ui.py

Read-only: it uses the same site/device files and Modbus reader as the collector.
Tabs:
  Live from DAS  - 1-min and 15-min values, flags, times, errors, plausible ranges
  Register map   - every device tag address, datatype, status map, live raw registers
  Database       - what the collector stored (station_metadata, minute/block tables)
"""


from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# Running via "streamlit run tools/receiver_ui.py" puts tools/ on sys.path, not the project root.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd
import streamlit as st

from common.device_profile import Channel, DeviceTag, SiteProfile
from common.state_rules import load_data_rules
from gateway.modbus_source import ChannelReading, ModbusSource
from gateway.settings import Settings

STATUS_LEGEND = {
    "U": "Usable",
    "C": "Calibration (span)",
    "Z": "Zero calibration",
    "M": "Maintenance",
    "D": "Calibration drift",
    "F": "Faulty / no data",
}


def _fmt_time(dt) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt is not None else "-"


def _fmt_value(v) -> str:
    return "" if v is None else f"{v:.3f}"


# ---- Modbus reads ---------------------------------------------------------

def _connect(profile: SiteProfile) -> ModbusSource:
    source = ModbusSource(profile)
    try:
        source._ensure_connected()
    except Exception:
        source.close()
        raise
    return source


def _read_raw(source: ModbusSource, tags: dict) -> tuple[dict, dict]:
    """Reads the raw registers for every unique (address, count) used by the channel tags.
    Returns ({key: raw_regs or None}, {key: error message})."""
    raw, errors = {}, {}
    for key, tag in tags.items():
        addr = tag.address
        if tag.status_address is not None:
            cache_key = (addr, tag.count)
            status_key = ("status", tag.status_address, 1)
            try:
                if cache_key not in raw:
                    raw[cache_key] = source._read_with_retry(addr, tag.count)
                if status_key not in raw:
                    raw[status_key] = source._read_with_retry(tag.status_address, 1)
            except Exception as exc:
                errors[key] = str(exc)
    return raw, errors


def _channel_tags(ch: Channel) -> dict:
    tags = {
        "minute": ch.minute,
        "minute_ts": ch.minute_ts,
        "block": ch.block,
        "block_ts": ch.block_ts,
        "hour": ch.hour,
        "hour_ts": ch.hour_ts,
    }
    return {name: tag for name, tag in tags.items() if tag is not None}


def _span_text(tag) -> str | None:
    return f"{tag.address}-{tag.address + tag.count - 1}" if tag is not None else None


def _all_tags(profile: SiteProfile) -> dict:
    out = {}
    for ch in profile.channels:
        for name, tag in _channel_tags(ch).items():
            out[f"{ch.station_id} | {ch.parameter} | {name}"] = tag
    return out


# ---- rendering helpers ----------------------------------------------------

def _tag_row(tag: DeviceTag, raw: dict | None) -> dict:
    regs = None
    if raw is not None:
        regs = raw.get((tag.address, tag.count))
    status_regs = raw.get(("status", tag.status_address, 1)) if (raw and tag.status_address is not None) else None
    return {
        "key": tag.key,
        "address": tag.address,
        "count": tag.count,
        "datatype": tag.datatype,
        "word_order": tag.word_order,
        "scale": tag.scale,
        "offset": tag.offset,
        "status_address": str(tag.status_address) if tag.status_address is not None else "",
        "status_map": str(tag.status_map) if tag.status_map else "",
        "min": str(tag.min_val) if tag.min_val is not None else "",
        "max": str(tag.max_val) if tag.max_val is not None else "",
        "raw_regs": str(regs) if regs is not None else "",
        "raw_status_regs": str(status_regs) if status_regs is not None else "",
    }


def _channel_addresses(ch) -> dict:
    def span(tag):
        return f"{tag.address}-{tag.address + tag.count - 1}" if tag is not None else "-"

    def status(tag):
        return tag.status_address if (tag is not None and tag.status_address is not None) else "-"

    return {
        "1-min value reg": span(ch.minute),
        "1-min status reg": status(ch.minute),
        "1-min time reg": span(ch.minute_ts),
        "15-min value reg": span(ch.block),
        "15-min status reg": status(ch.block),
        "15-min time reg": span(ch.block_ts),
        **({"1-h value reg": span(ch.hour), "1-h status reg": status(ch.hour),
            "1-h time reg": span(ch.hour_ts)} if ch.hour is not None else {}),
        "read span": f"{ch.span_start}-{ch.span_start + ch.span_count - 1} ({ch.register})",
        "plausible range": f"{ch.min_val if ch.min_val is not None else '-'}"
                           f" .. {ch.max_val if ch.max_val is not None else '-'}",
    }


# ---- tabs -----------------------------------------------------------------

def read_live(profile: SiteProfile) -> dict:
    source = _connect(profile)
    try:
        readings = source.read_snapshot()
        raw, raw_errors = _read_raw(source, _all_tags(profile))
    finally:
        source.close()
    # Station labels come from the site file (onboarding), never from DAS registers.
    industry = profile.industry_name or ", ".join(profile.industries)
    return {"readings": readings, "industry": industry,
            "raw": raw, "raw_errors": raw_errors}


def _render_summary(profile: SiteProfile, data: dict) -> None:
    readings: list[ChannelReading] = data["readings"]
    usable = sum(1 for r in readings if r.minute_status == "U")
    stations = {r.station_id for r in readings}
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Channels", len(readings))
    c2.metric("Usable 1-min", f"{usable}/{len(readings)}")
    c3.metric("Stations", len(stations))
    c4.metric("Industry", data["industry"] or "-")
    st.caption(f"Read at {datetime.now(ZoneInfo(profile.timezone)):%Y-%m-%d %H:%M:%S %Z} | "
               f"device {profile.device}")


def _render_readings(profile: SiteProfile, data: dict) -> None:
    readings: list[ChannelReading] = data["readings"]
    raw = data["raw"]

    rows = []
    for i, r in enumerate(readings):
        ch = profile.channels[i]
        rows.append({
            "#": i + 1,
            "Station": r.station_id,
            "Type": r.station_type,
            "Process": ch.process,
            "Pollutant": r.parameter,
            "Unit": r.unit,
            "1-min value": None if r.minute_value is None else round(r.minute_value, 3),
            "1-min flag": r.minute_status,
            "1-min time": _fmt_time(r.minute_start),
            "15-min value": None if r.block_value is None else round(r.block_value, 3),
            "15-min flag": r.block_status,
            "15-min time": _fmt_time(r.block_start),
            "Error": r.error or "",
        })
    st.subheader("All channels")
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)

    st.subheader("Per-channel register details and raw registers")
    for i, r in enumerate(readings):
        ch = profile.channels[i]
        title = (f"#{i + 1}  {r.station_id} / {r.parameter}  "
                 f"[{r.minute_status}] {_fmt_value(r.minute_value) or 'blank'} {r.unit}  |  "
                 f"regs {ch.span_start}-{ch.span_start + ch.span_count - 1}")
        with st.expander(title):
            st.write("**Channel from site/device files**")
            st.json({
                "station": r.station_id,
                "station_type": r.station_type,
                "process": ch.process,
                "pollutant": r.parameter,
                "unit": r.unit,
                "register_addresses": _channel_addresses(ch),
            })
            st.write("**Live values and status**")
            st.json({
                "1-minute": {
                    "value": _fmt_value(r.minute_value) or None,
                    "flag": r.minute_status,
                    "flag_meaning": STATUS_LEGEND.get(r.minute_status, ""),
                    "start": _fmt_time(r.minute_start),
                    "value_register": _span_text(ch.minute),
                    "status_register": ch.minute.status_address if ch.minute is not None else None,
                    "time_register": _span_text(ch.minute_ts),
                },
                "15-minute": {
                    "value": _fmt_value(r.block_value) or None,
                    "flag": r.block_status,
                    "flag_meaning": STATUS_LEGEND.get(r.block_status, ""),
                    "start": _fmt_time(r.block_start),
                    "value_register": (f"{ch.block.address}-{ch.block.address + ch.block.count - 1}"
                                       if ch.block is not None else None),
                    "status_register": ch.block.status_address if ch.block is not None else None,
                    "time_register": (f"{ch.block_ts.address}-{ch.block_ts.address + ch.block_ts.count - 1}"
                                      if ch.block_ts is not None else None),
                },
                **({"1-hour": {
                    "value": _fmt_value(r.hour_value) or None,
                    "flag": r.hour_status,
                    "flag_meaning": STATUS_LEGEND.get(r.hour_status, ""),
                    "start": _fmt_time(r.hour_start),
                    "value_register": _span_text(ch.hour),
                    "status_register": ch.hour.status_address,
                    "time_register": _span_text(ch.hour_ts),
                }} if ch.hour is not None else {}),
                "error": r.error,
            })
            st.write("**Device tags and raw registers (read just now)**")
            tag_rows = [_tag_row(tag, raw) for tag in _channel_tags(ch).values()]
            st.dataframe(pd.DataFrame(tag_rows), width="stretch", hide_index=True)


def _render_register_map(profile: SiteProfile, data: dict) -> None:
    raw = data["raw"]
    st.subheader("Device tags (config/devices)")
    tag_rows = [_tag_row(tag, raw) for tag in _all_tags(profile).values()]
    st.dataframe(pd.DataFrame(tag_rows), width="stretch", hide_index=True)

    st.subheader("Channel -> tag mapping")
    rows = []
    for i, ch in enumerate(profile.channels):
        rows.append({
            "#": i + 1,
            "Station": ch.station_id,
            "Type": ch.station_type,
            "Pollutant": ch.parameter,
            "Unit": ch.unit,
            "minute tag": ch.minute.key if ch.minute is not None else "-",
            "minute_ts tag": ch.minute_ts.key if ch.minute_ts is not None else "-",
            "block tag": ch.block.key if ch.block is not None else "-",
            "block_ts tag": ch.block_ts.key if ch.block_ts is not None else "-",
            **_channel_addresses(ch),
        })
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    if data["raw_errors"]:
        st.warning("Some raw register reads failed: "
                   + "; ".join(f"{k}: {v}" for k, v in data["raw_errors"].items()))


def _db_query(conn, sql: str, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params or {})
        cols = [d.name for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=cols)


def _render_database(profile: SiteProfile) -> None:
    st.subheader("Stored by the collector")
    try:
        import psycopg
        conn = psycopg.connect(Settings().db_dsn, connect_timeout=3)
    except Exception as exc:
        st.info(f"Database not reachable: {exc}")
        return

    site = {"site_id": profile.site_id}
    try:
        sections = [
            ("sites", "SELECT site_id, name, state, timezone, industry_code, updated_at "
                      "FROM sites ORDER BY site_id", None),
            ("collector_health (live gateway status)",
             "SELECT * FROM collector_health WHERE site_id = %(site_id)s ORDER BY device", site),
            ("station_metadata (labels per site)",
             "SELECT * FROM station_metadata WHERE site_id = %(site_id)s "
             "ORDER BY station_id", site),
            ("minute_values (latest 200)",
             "SELECT site_id, station_id, station_type, parameter_code, unit, minute_ts, value, "
             "status_code, valid_samples, expected_samples "
             "FROM minute_values WHERE site_id = %(site_id)s "
             "ORDER BY minute_ts DESC LIMIT 200", site),
            ("das_block_values (latest 200)",
             "SELECT site_id, station_id, station_type, parameter_code, unit, block_start, block_end, "
             "value, status_code FROM das_block_values WHERE site_id = %(site_id)s "
             "ORDER BY block_start DESC LIMIT 200", site),
            ("block_15min_readings (latest 200)",
             "SELECT site_id, station_id, monitoring_type, parameter_code, unit, block_start, "
             "block_end, value, valid_minutes, total_minutes, status_code "
             "FROM block_15min_readings WHERE site_id = %(site_id)s "
             "ORDER BY block_start DESC LIMIT 200", site),
            ("v_daily_availability",
             "SELECT * FROM v_daily_availability WHERE site_id = %(site_id)s "
             "ORDER BY report_day DESC", site),
            ("v_block_compare (audit, latest 200)",
             "SELECT * FROM v_block_compare WHERE site_id = %(site_id)s "
             "ORDER BY block_start DESC LIMIT 200", site),
        ]
        for title, sql, params in sections:
            st.write(f"**{title}**")
            try:
                st.dataframe(_db_query(conn, sql, params), width="stretch", hide_index=True)
            except Exception as exc:
                st.warning(f"{title}: {exc}")
    finally:
        conn.close()


def render_page(site_id: str, device: str | None = None) -> None:
    """One DAS of a site, from the database configuration (no file is read)."""
    from gateway.collector import device_profile
    from regulatory.limits import site_channel_limits
    from storage.site_config import load_site_config
    from tools.dashboard_data import reported_profile
    cfg = load_site_config(site_id)
    profile = device_profile(cfg, device)
    profile = reported_profile(profile, site_channel_limits(cfg, profile=profile))
    rules = load_data_rules(profile.timezone)

    st.subheader(profile.name)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Site", profile.name)
    c2.metric("Site ID", profile.site_id)
    c3.metric("Device", profile.device)
    c4.metric("Data rules", f"{rules.block_minutes}-min blocks")

    try:
        data = read_live(profile)
    except Exception as exc:
        st.error(f"Connection failed: {exc}")
        return

    _render_summary(profile, data)
    tabs = st.tabs(["Live from DAS", "Register map", "Database"])
    with tabs[0]:
        _render_readings(profile, data)
    with tabs[1]:
        _render_register_map(profile, data)
    with tabs[2]:
        _render_database(profile)


def main() -> None:
    st.set_page_config(page_title="OCEMS receiver console", layout="wide")
    st.title("OCEMS receiver console")
    st.caption("Read-only view of everything the DAS publishes over Modbus, plus what the "
               "collector stored in PostgreSQL.")

    from tools.site_picker import pick_device, pick_site
    cfg = pick_site("rx_site", where=st.sidebar)
    if cfg is None:
        return
    device = pick_device(cfg, "rx_das", where=st.sidebar)
    refresh = st.sidebar.selectbox("Auto refresh", ["Off", "5 s", "10 s", "30 s"], index=0)
    st.sidebar.button("Refresh now")

    if refresh == "Off":
        render_page(cfg.site_id, device)
    else:
        seconds = int(refresh.split()[0])
        st.fragment(run_every=seconds)(render_page)(cfg.site_id, device)


if __name__ == "__main__":
    main()


