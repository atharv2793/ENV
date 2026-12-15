"""Receiver-side live console. Shows everything the DAS publishes over Modbus.

    streamlit run tools/receiver_ui.py

Read-only: it uses the same site/device files and Modbus reader as the collector.
Tabs:
  Live from DAS  - 1-min and 15-min values, flags, times, errors, plausible ranges
  DAS metadata   - industry name, per-channel station/process/type from registers 8000+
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
import yaml

from common.device_profile import DeviceTag, SiteProfile, load_site_profile
from common.state_rules import load_state
from das_simulator import metadata_map as mm
from gateway.modbus_source import ChannelReading, ModbusSource
from gateway.settings import Settings

SITES_DIR = Path("config/sites")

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


def _site_raw(site_path: Path) -> dict:
    return yaml.safe_load(site_path.read_text(encoding="utf-8")) or {}


# ---- Modbus reads ---------------------------------------------------------

def _connect(profile: SiteProfile) -> ModbusSource:
    source = ModbusSource(profile)
    try:
        source._ensure_connected()
    except Exception:
        source.close()
        raise
    return source


def _read_metadata(source: ModbusSource, site: SiteProfile) -> tuple[str, list]:
    """Industry name + one row per channel from the metadata registers (read-only)."""
    industry = mm.regs_to_text(source._read_with_retry(mm.INDUSTRY_BASE, mm.INDUSTRY_REGS))
    span = mm.TYPE_OFF + mm.TYPE_REGS
    rows = []
    for i, ch in enumerate(site.channels):
        base = mm.ch_meta_base(i)
        regs = source._read_with_retry(base, span)
        station = mm.regs_to_text(regs[mm.STATION_OFF:mm.STATION_OFF + mm.STATION_REGS])
        process = mm.regs_to_text(regs[mm.PROCESS_OFF:mm.PROCESS_OFF + mm.PROCESS_REGS])
        stype = mm.regs_to_text(regs[mm.TYPE_OFF:mm.TYPE_OFF + mm.TYPE_REGS])
        rows.append({
            "channel": i + 1,
            "register_base": base,
            "register_end": base + span - 1,
            "station_das": station,
            "type_das": stype,
            "process": process,
            "station_file": ch.station_id,
            "matches_file": station == ch.station_id,
        })
    return industry, rows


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


def _channel_tags(ch: "Channel") -> dict:
    return {
        "minute": ch.minute,
        "minute_ts": ch.minute_ts,
        "block": ch.block,
        "block_ts": ch.block_ts,
    }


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
    return {
        "1-min value reg": f"{ch.minute.address}-{ch.minute.address + ch.minute.count - 1}",
        "1-min status reg": ch.minute.status_address if ch.minute.status_address is not None else "-",
        "1-min time reg": f"{ch.minute_ts.address}-{ch.minute_ts.address + ch.minute_ts.count - 1}",
        "15-min value reg": f"{ch.block.address}-{ch.block.address + ch.block.count - 1}",
        "15-min status reg": ch.block.status_address if ch.block.status_address is not None else "-",
        "15-min time reg": f"{ch.block_ts.address}-{ch.block_ts.address + ch.block_ts.count - 1}",
        "plausible range": f"{ch.minute.min_val if ch.minute.min_val is not None else '-'}"
                           f" .. {ch.minute.max_val if ch.minute.max_val is not None else '-'}",
    }


def _station_summary(profile: SiteProfile, meta_rows: list) -> list:
    meta_by_channel = {m["channel"]: m for m in meta_rows}
    stations = {}
    for i, ch in enumerate(profile.channels):
        st = stations.setdefault(ch.station_id, {
            "station": ch.station_id,
            "type": ch.station_type,
            "process": "",
            "pollutants": [],
            "units": [],
            "channels": 0,
        })
        meta = meta_by_channel.get(i + 1)
        if meta:
            if not st["process"]:
                st["process"] = meta["process"]
            if meta["type_das"] and st["type"] != meta["type_das"]:
                st["type"] = f"{ch.station_type} (DAS: {meta['type_das']})"
        st["pollutants"].append(ch.parameter)
        if ch.unit:
            st["units"].append(ch.unit)
        st["channels"] += 1
    return list(stations.values())


# ---- tabs -----------------------------------------------------------------

def read_live(profile: SiteProfile) -> dict:
    source = _connect(profile)
    try:
        readings = source.read_snapshot()
        try:
            industry, meta_rows = _read_metadata(source, profile)
            meta_error = None
        except Exception as exc:
            industry, meta_rows, meta_error = "", [], str(exc)
        raw, raw_errors = _read_raw(source, _all_tags(profile))
    finally:
        source.close()
    return {"readings": readings, "industry": industry, "meta": meta_rows,
            "meta_error": meta_error, "raw": raw, "raw_errors": raw_errors}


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
               f"{profile.state} rules | device {profile.device}")


def _render_readings(profile: SiteProfile, data: dict) -> None:
    readings: list[ChannelReading] = data["readings"]
    meta_by_channel = {m["channel"]: m for m in data["meta"]}
    raw = data["raw"]

    rows = []
    for i, r in enumerate(readings):
        ch = profile.channels[i]
        meta = meta_by_channel.get(i + 1) or {}
        rows.append({
            "#": i + 1,
            "Station": r.station_id,
            "Type": r.station_type,
            "Process": meta.get("process", ""),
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
        meta = meta_by_channel.get(i + 1) or {}
        title = (f"#{i + 1}  {r.station_id} / {r.parameter}  "
                 f"[{r.minute_status}] {_fmt_value(r.minute_value) or 'blank'} {r.unit}  |  "
                 f"regs {ch.minute.address}-{ch.minute.address + 9}")
        with st.expander(title):
            left, right = st.columns(2)
            with left:
                st.write("**Channel from site/device files**")
                st.json({
                    "station": r.station_id,
                    "station_type": r.station_type,
                    "pollutant": r.parameter,
                    "unit": r.unit,
                    "register_addresses": _channel_addresses(ch),
                })
            with right:
                st.write("**Labels read from DAS metadata**")
                if meta:
                    st.json({
                        "register_range": f"{meta['register_base']}-{meta['register_end']}",
                        "station": meta["station_das"],
                        "type": meta["type_das"],
                        "process": meta["process"],
                        "matches_site_file": meta["matches_file"],
                    })
                else:
                    st.info("Metadata registers not read (see DAS metadata tab).")
            st.write("**Live values and status**")
            st.json({
                "1-minute": {
                    "value": _fmt_value(r.minute_value) or None,
                    "flag": r.minute_status,
                    "flag_meaning": STATUS_LEGEND.get(r.minute_status, ""),
                    "start": _fmt_time(r.minute_start),
                    "value_register": f"{ch.minute.address}-{ch.minute.address + ch.minute.count - 1}",
                    "status_register": ch.minute.status_address,
                    "time_register": f"{ch.minute_ts.address}-{ch.minute_ts.address + ch.minute_ts.count - 1}",
                },
                "15-minute": {
                    "value": _fmt_value(r.block_value) or None,
                    "flag": r.block_status,
                    "flag_meaning": STATUS_LEGEND.get(r.block_status, ""),
                    "start": _fmt_time(r.block_start),
                    "value_register": f"{ch.block.address}-{ch.block.address + ch.block.count - 1}",
                    "status_register": ch.block.status_address,
                    "time_register": f"{ch.block_ts.address}-{ch.block_ts.address + ch.block_ts.count - 1}",
                },
                "error": r.error,
            })
            st.write("**Device tags and raw registers (read just now)**")
            tag_rows = [_tag_row(tag, raw) for tag in _channel_tags(ch).values()]
            st.dataframe(pd.DataFrame(tag_rows), width="stretch", hide_index=True)


def _render_metadata(profile: SiteProfile, data: dict) -> None:
    meta_rows = data["meta"]
    st.subheader("Industry name from DAS")
    if data["meta_error"]:
        st.error(f"Could not read metadata registers: {data['meta_error']}")
        return
    st.json({
        "register_range": f"{mm.INDUSTRY_BASE}-{mm.INDUSTRY_BASE + mm.INDUSTRY_REGS - 1}",
        "industry_name": data["industry"],
    })

    st.subheader("Stations and processes")
    if meta_rows:
        stations = _station_summary(profile, meta_rows)
        st.dataframe(pd.DataFrame([{
            "Station": s["station"],
            "Type": s["type"],
            "Process": s["process"],
            "Pollutants": ", ".join(s["pollutants"]),
            "Units": ", ".join(s["units"]),
            "Channels": s["channels"],
        } for s in stations]), width="stretch", hide_index=True)

        st.subheader("Per-channel labels from registers 8100+")
        df = pd.DataFrame([{
            "#": m["channel"],
            "Register range": f"{m['register_base']}-{m['register_end']}",
            "Station (DAS)": m["station_das"],
            "Type (DAS)": m["type_das"],
            "Process (DAS)": m["process"],
            "Station (site file)": m["station_file"],
            "Matches": m["matches_file"],
        } for m in meta_rows])
        st.dataframe(df, width="stretch", hide_index=True)
        st.caption("Metadata registers: 8000 industry (32 regs); 8100+60*i: station (10 regs), "
                   "process (40 regs), type (4 regs).")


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
            "minute tag": ch.minute.key,
            "minute_ts tag": ch.minute_ts.key,
            "block tag": ch.block.key,
            "block_ts tag": ch.block_ts.key,
            **_channel_addresses(ch),
        })
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    if data["raw_errors"]:
        st.warning("Some raw register reads failed: "
                   + "; ".join(f"{k}: {v}" for k, v in data["raw_errors"].items()))


def _db_query(conn, sql: str):
    with conn.cursor() as cur:
        cur.execute(sql)
        cols = [d.name for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=cols)


def _render_database() -> None:
    st.subheader("Stored by the collector")
    try:
        import psycopg
        conn = psycopg.connect(Settings().db_dsn, connect_timeout=3)
    except Exception as exc:
        st.info(f"Database not reachable: {exc}")
        return

    try:
        sections = [
            ("station_metadata (labels read from DAS)", "SELECT * FROM station_metadata ORDER BY station_id"),
            ("minute_values (latest 200)",
             "SELECT station_id, station_type, parameter_code, unit, minute_ts, value, "
             "status_code, valid_samples, expected_samples "
             "FROM minute_values ORDER BY minute_ts DESC LIMIT 200"),
            ("das_block_values (latest 200)",
             "SELECT station_id, station_type, parameter_code, unit, block_start, block_end, "
             "value, status_code FROM das_block_values ORDER BY block_start DESC LIMIT 200"),
            ("block_15min_readings (latest 200)",
             "SELECT station_id, monitoring_type, parameter_code, unit, block_start, block_end, "
             "value, valid_minutes, total_minutes, status_code "
             "FROM block_15min_readings ORDER BY block_start DESC LIMIT 200"),
            ("v_daily_availability", "SELECT * FROM v_daily_availability ORDER BY report_day DESC"),
        ]
        for title, sql in sections:
            st.write(f"**{title}**")
            try:
                st.dataframe(_db_query(conn, sql), width="stretch", hide_index=True)
            except Exception as exc:
                st.warning(f"{title}: {exc}")
    finally:
        conn.close()


def render_page(site_path: str) -> None:
    profile = load_site_profile(site_path)
    raw_site = _site_raw(Path(site_path)).get("site", {})
    rules = load_state(profile.state)

    st.subheader(profile.name)
    conn = profile.connection
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Site", profile.name)
    c2.metric("Device", profile.device)
    c3.metric("State", rules.state)
    c4.metric("Timezone", profile.timezone)
    st.caption(
        f"Connection: {conn.type} {conn.host or conn.serial_port}:{conn.port} "
        f"| Unit ID {conn.unit_id} | Poll every {profile.polling.interval_s:g}s "
        f"| Industries (site file): {', '.join(raw_site.get('industries') or []) or '-'} "
        f"| Attributes: {raw_site.get('attributes') or {}}"
    )

    try:
        data = read_live(profile)
    except Exception as exc:
        st.error(f"Connection failed: {exc}")
        return

    _render_summary(profile, data)
    tabs = st.tabs(["Live from DAS", "DAS metadata", "Register map", "Database"])
    with tabs[0]:
        _render_readings(profile, data)
    with tabs[1]:
        _render_metadata(profile, data)
    with tabs[2]:
        _render_register_map(profile, data)
    with tabs[3]:
        _render_database()


def main() -> None:
    st.set_page_config(page_title="OCEMS receiver console", layout="wide")
    st.title("OCEMS receiver console")
    st.caption("Read-only view of everything the DAS publishes over Modbus, plus what the "
               "collector stored in PostgreSQL.")

    names = sorted(p.stem for p in SITES_DIR.glob("*.yaml")) if SITES_DIR.exists() else []
    if not names:
        st.info("No site files found in config/sites.")
        return
    choice = st.sidebar.selectbox("Site file", names)
    refresh = st.sidebar.selectbox("Auto refresh", ["Off", "5 s", "10 s", "30 s"], index=0)
    st.sidebar.button("Refresh now")

    site_path = str(SITES_DIR / f"{choice}.yaml")
    if refresh == "Off":
        render_page(site_path)
    else:
        seconds = int(refresh.split()[0])
        st.fragment(run_every=seconds)(render_page)(site_path)


if __name__ == "__main__":
    main()
