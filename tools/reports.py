"""OCEMS compliance report generator (Emission / Effluent).

Limits come only from the regulatory catalogue (config/regulatory/rules), through the
rule versions confirmed for the site during onboarding (or, for sites not yet
confirmed, the applicable catalogue rule, labelled as such). Channel min/max values in
site/device files are never used as compliance limits.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd
import streamlit as st
import yaml

from common.compliance import format_conditions
from common.device_profile import SiteProfile, list_site_paths, load_site_profile, resolve_site_path, site_label
from gateway.settings import Settings
from regulatory.limits import (SOURCE_CANDIDATE, SOURCE_CONFIRMED, SOURCE_NONE, SOURCE_SITE, ChannelLimit,
                               is_exceedance, site_channel_limits)

STATUS_TEXT = {
    "U": "Valid",
    "C": "Calibration",
    "Z": "Zero Cal",
    "M": "Maintenance",
    "D": "Drift",
    "F": "Fault / No Data",
}

LIMIT_SOURCE_CONFIRMED = SOURCE_CONFIRMED
LIMIT_SOURCE_CANDIDATE = SOURCE_CANDIDATE
LIMIT_SOURCE_NONE = SOURCE_NONE


def _site_yaml_meta(site_path: Path) -> dict:
    raw = yaml.safe_load(site_path.read_text(encoding="utf-8")) or {}
    return raw.get("site") or {}


def factory_information(profile: SiteProfile, site_meta: dict) -> dict:
    """Basic factory intro shown in the page, Excel and PDF reports."""
    meta = site_meta or {}
    return {
        "name": profile.name,
        "site_id": profile.site_id,
        "industry": profile.industry_name or ", ".join(profile.industries) or "-",
        "industry_codes": ", ".join(profile.industries) or "-",
        "conditions": meta.get("conditions") or {},
        "conditions_text": format_conditions(meta),
        "address": meta.get("address") or profile.address or "-",
        "city": meta.get("city") or profile.city or "-",
        "district": meta.get("district") or profile.district or "-",
        "state_name": meta.get("state_name") or profile.state_name or "-",
        "data_rules": _data_rules_text(profile.timezone),
        "timezone": profile.timezone,
    }


def _data_rules_text(timezone: str) -> str:
    try:
        from common.state_rules import load_data_rules
        return load_data_rules(timezone).summary
    except Exception as exc:
        return f"not readable ({exc})"


def station_summary_rows(profile: SiteProfile) -> list[dict]:
    """One row per station with type, process label (ETP/STP/stack) and monitored parameters."""
    stations: dict = {}
    order: list = []
    for ch in profile.channels:
        st_id = ch.station_id
        if st_id not in stations:
            stations[st_id] = {
                "Station": st_id,
                "Type": ch.station_type,
                "Process": ch.process or "",
                "Parameters": [],
            }
            order.append(st_id)
        row = stations[st_id]
        if not row["Process"] and ch.process:
            row["Process"] = ch.process
        label = ch.parameter + (f" ({ch.unit})" if ch.unit else "")
        if label not in row["Parameters"]:
            row["Parameters"].append(label)
    out = []
    for st_id in order:
        row = stations[st_id]
        out.append({
            "Station": row["Station"],
            "Type": row["Type"],
            "Process": row["Process"] or "-",
            "Parameters": ", ".join(row["Parameters"]),
        })
    return out


def _limit_source_label(source: str, industry_code: str = "") -> str:
    if source == SOURCE_SITE:
        return "Site limit (entered in onboarding)"
    if source == LIMIT_SOURCE_CONFIRMED:
        return "Confirmed rule (regulatory catalogue)"
    if source == LIMIT_SOURCE_CANDIDATE:
        return "Catalogue rule (not yet confirmed)"
    return "No limit set for this parameter"


def _site_path_for(profile: SiteProfile, site_path=None) -> Path | None:
    if site_path is not None:
        return resolve_site_path(site_path)
    for candidate in list_site_paths():
        try:
            if load_site_profile(candidate).site_id == profile.site_id:
                return resolve_site_path(candidate)
        except Exception:
            continue
    return None


def resolve_channel_limit_details(profile: SiteProfile, site_meta: dict,
                                  site_path=None) -> dict[tuple[str, str], dict]:
    """Per-channel limits, read ONLY through regulatory.limits (site limits / catalogue).

    Returns {(station_id, parameter): {min, max, min_inclusive, max_inclusive, source,
    source_label, rule_code, version_no, verification_status, note, industry_code}}.
    Channel min/max in site/device files are never used as limits.
    """
    path = _site_path_for(profile, site_path)
    limits = site_channel_limits(path, profile=profile) if path is not None else {}
    industry = ", ".join(profile.industries)
    details: dict[tuple[str, str], dict] = {}
    for ch in profile.channels:
        lim = limits.get((ch.station_id, ch.parameter)) or ChannelLimit()
        d = lim.to_dict()
        label = lim.source_label
        if lim.note:
            label = f"{label} - {lim.note}" if lim.source != LIMIT_SOURCE_NONE else f"No limit - {lim.note}"
        d.update(source_label=label, industry_code=industry)
        details[(ch.station_id, ch.parameter)] = d
    return details


def resolve_channel_limits(profile: SiteProfile, site_meta: dict,
                           site_path=None) -> dict[tuple[str, str], tuple[float | None, float | None]]:
    """Return {(station_id, parameter): (limit_min, limit_max)} from the regulatory catalogue."""
    details = resolve_channel_limit_details(profile, site_meta, site_path)
    return {key: (d["min"], d["max"]) for key, d in details.items()}


def classify_compliance(value, status_code: str, limit_min: float | None, limit_max: float | None,
                        min_inclusive: bool = True, max_inclusive: bool = True) -> str:
    if status_code != "U" or value is None or pd.isna(value):
        return STATUS_TEXT.get(status_code, status_code)
    side = is_exceedance(float(value), ChannelLimit(min=limit_min, max=limit_max, min_inclusive=min_inclusive,
                                                    max_inclusive=max_inclusive))
    if side == "below":
        return "EXCEEDANCE (Below Min)"
    if side == "above":
        return "EXCEEDANCE"
    return "OK"


GRANULARITIES = ["15-minute (DAS blocks)", "1-minute values", "1-hour values"]
_DAS_SENDS = {"period_15m": ("15-minute", 15), "period_1h": ("1-hour", 60)}


def _granularity_minutes(granularity: str) -> int:
    return 15 if granularity.startswith("15-minute") else 60 if granularity.startswith("1-hour") else 1


def not_available_reason(profile: SiteProfile, granularity: str) -> str | None:
    """Why this view cannot be shown for the site's DAS (finer than what it sends), or None."""
    sends = _DAS_SENDS.get(getattr(profile, "das_type", "das_averages"))
    if sends and _granularity_minutes(granularity) < sends[1]:
        return (f"Not available: this site's DAS sends only {sends[0]} values, so "
                f"{granularity.split(' ')[0]} views cannot be made. Choose "
                f"'{GRANULARITIES[0] if sends[1] == 15 else GRANULARITIES[2]}'.")
    return None


def fetch_report_data(db_dsn: str, profile: SiteProfile, start_day: date, end_day: date,
                      granularity: str = "15-minute (DAS blocks)") -> tuple[pd.DataFrame, dict]:
    """Query readings and station labels from PostgreSQL."""
    import psycopg

    tz = ZoneInfo(profile.timezone)
    start_dt = datetime.combine(start_day, time.min, tzinfo=tz)
    end_dt = datetime.combine(end_day + timedelta(days=1), time.min, tzinfo=tz)

    if granularity.startswith("15-minute"):
        sql = """
        SELECT block_start AS ts, block_end, station_id, station_type,
               parameter_code, unit, value, status_code
        FROM das_block_values
        WHERE site_id = %(site_id)s AND block_start >= %(start)s AND block_start < %(end)s
        ORDER BY block_start ASC, station_id, parameter_code
        """
    elif granularity.startswith("1-hour"):
        sql = """
        SELECT hour_start AS ts, hour_end AS block_end, station_id, station_type,
               parameter_code, unit, value, status_code
        FROM hourly_values
        WHERE site_id = %(site_id)s AND hour_start >= %(start)s AND hour_start < %(end)s
        ORDER BY hour_start ASC, station_id, parameter_code
        """
    else:
        sql = """
        SELECT minute_ts AS ts, NULL::timestamptz AS block_end, station_id, station_type,
               parameter_code, unit, value, status_code
        FROM minute_values
        WHERE site_id = %(site_id)s AND minute_ts >= %(start)s AND minute_ts < %(end)s
        ORDER BY minute_ts ASC, station_id, parameter_code
        """

    meta_sql = """
    SELECT station_id, industry_name, station_type, process_name
    FROM station_metadata
    WHERE site_id = %(site_id)s
    ORDER BY station_id
    """

    with psycopg.connect(db_dsn, connect_timeout=4) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, {"site_id": profile.site_id, "start": start_dt, "end": end_dt})
            readings_df = pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])

            cur.execute(meta_sql, {"site_id": profile.site_id})
            meta_rows = cur.fetchall()
            station_labels = {r[0]: {"industry_name": r[1], "station_type": r[2], "process_name": r[3]}
                              for r in meta_rows}

    if not readings_df.empty:
        readings_df["ts_local"] = pd.to_datetime(readings_df["ts"], utc=True).dt.tz_convert(tz)
        readings_df["timestamp"] = readings_df["ts_local"].dt.strftime("%Y-%m-%d %H:%M")

    return readings_df, station_labels


def available_data_range(db_dsn: str, profile: SiteProfile, granularity: str) -> tuple[date, date] | None:
    """First and last local date that has values for this site (for the 'no data' hint)."""
    import psycopg

    table, ts = (("das_block_values", "block_start") if granularity.startswith("15-minute")
                 else ("hourly_values", "hour_start") if granularity.startswith("1-hour")
                 else ("minute_values", "minute_ts"))
    sql = (f"SELECT MIN(({ts} AT TIME ZONE %(tz)s)::date), MAX(({ts} AT TIME ZONE %(tz)s)::date) "
           f"FROM {table} WHERE site_id = %(site_id)s")
    with psycopg.connect(db_dsn, connect_timeout=4) as conn, conn.cursor() as cur:
        cur.execute(sql, {"tz": profile.timezone, "site_id": profile.site_id})
        first, last = cur.fetchone()
    return None if first is None else (first, last)


def build_report_tables(readings_df: pd.DataFrame, profile: SiteProfile, site_meta: dict,
                        station_labels: dict, site_path=None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Attach compliance limits, classify exceedances, and compute per-parameter summary."""
    limit_details = resolve_channel_limit_details(profile, site_meta, site_path)
    proc_from_cfg = {ch.station_id: ch.process for ch in profile.channels if ch.process}

    if readings_df.empty:
        return pd.DataFrame(), pd.DataFrame()

    rows = []
    for _, r in readings_df.iterrows():
        st_id = r["station_id"]
        param = r["parameter_code"]
        detail = limit_details.get((st_id, param)) or {
            "min": None, "max": None, "source": LIMIT_SOURCE_NONE,
            "source_label": _limit_source_label(LIMIT_SOURCE_NONE),
        }
        lo, hi = detail["min"], detail["max"]
        val = None if pd.isna(r["value"]) else float(r["value"])
        status = str(r["status_code"])
        compliance = classify_compliance(val, status, lo, hi, detail.get("min_inclusive", True),
                                         detail.get("max_inclusive", True))
        process = (station_labels.get(st_id, {}).get("process_name")
                   or proc_from_cfg.get(st_id, ""))
        rows.append({
            "Time": r["timestamp"],
            "Station": st_id,
            "Type": r["station_type"],
            "Process": process,
            "Parameter": param,
            "Unit": r["unit"],
            "Value": None if val is None else round(val, 3),
            "Limit Min": lo,
            "Limit Max": hi,
            "Limit": detail.get("limit_text") or "-",
            "Limit Source": detail["source_label"],
            "Flag": status,
            "Compliance": compliance,
        })

    detail_df = pd.DataFrame(rows)

    summary_rows = []
    for (st_id, stype, param, unit), grp in detail_df.groupby(
        ["Station", "Type", "Parameter", "Unit"], sort=True
    ):
        lo = grp["Limit Min"].iloc[0]
        hi = grp["Limit Max"].iloc[0]
        source = grp["Limit Source"].iloc[0]
        valid = grp[grp["Flag"] == "U"]["Value"].dropna()
        exceed = int(grp["Compliance"].str.startswith("EXCEEDANCE").sum())
        summary_rows.append({
            "Station": st_id,
            "Type": stype,
            "Process / Category": str(grp["Process"].iloc[0] or ""),
            "Parameter": param,
            "Unit": unit,
            "Limit Min": lo if pd.notna(lo) else None,
            "Limit Max": hi if pd.notna(hi) else None,
            "Limit Source": source,
            "Total Periods": int(len(grp)),
            "Valid (U)": int(len(valid)),
            "Non-Valid": int(len(grp) - len(valid)),
            "Min Value": round(float(valid.min()), 3) if not valid.empty else None,
            "Avg Value": round(float(valid.mean()), 3) if not valid.empty else None,
            "Max Value": round(float(valid.max()), 3) if not valid.empty else None,
            "Exceedances": exceed,
        })
    summary_df = pd.DataFrame(summary_rows)
    return summary_df, detail_df


# ---- Streamlit page --------------------------------------------------------

def _format_conditions(site_meta: dict) -> str:
    return format_conditions(site_meta)


def page_reports() -> None:
    """Compliance Report: readings, period report and year-on-year for one site (one page)."""
    from tools.dashboard import MEDIUM_LABEL, render_period, render_yoy
    from tools.dashboard_data import dashboard_channels, media, of_medium, reported_profile

    site_paths = list_site_paths()
    if not site_paths:
        st.info("No site files found in config/sites.")
        return

    choice = st.selectbox("Site", site_paths, format_func=site_label, key="rep_site")
    path = resolve_site_path(choice)
    limits = site_channel_limits(path)
    profile = reported_profile(load_site_profile(path), limits)    # without "not monitored" parameters
    site_meta = _site_yaml_meta(path)
    _factory_card(profile, site_meta)

    channels = dashboard_channels(profile, limits)
    present = media(channels)
    medium = None
    if len(present) > 1:
        medium = st.radio("Show", present, format_func=MEDIUM_LABEL.get, horizontal=True, key="rep_medium")
    elif present:
        medium = present[0]
        st.caption(f"This site monitors {MEDIUM_LABEL[medium].lower()} only.")
    with st.expander("Database"):
        db_dsn = st.text_input("PostgreSQL DSN", value=Settings().db_dsn, key="rep_dsn")

    tab_r, tab_p, tab_y = st.tabs(["Readings", "Period report", "Year-on-year"])
    with tab_r:
        _render_readings(profile, site_meta, path, db_dsn, medium)
    if medium is None:
        for tab in (tab_p, tab_y):
            tab.info("This site has no channels.")
        return
    medium_channels = of_medium(channels, medium)
    with tab_p:
        render_period(profile, medium_channels, db_dsn, medium)
    with tab_y:
        render_yoy(profile, medium_channels, db_dsn, medium)


def _factory_card(profile: SiteProfile, site_meta: dict) -> None:
    factory = factory_information(profile, site_meta)
    stations = station_summary_rows(profile)
    # Factory intro is shown even when the database has no readings yet.
    with st.container(border=True):
        st.markdown(f"### {factory['name']} (`{factory['site_id']}`)")
        i1, i2, i3 = st.columns(3)
        with i1:
            st.write(f"**Industry:** {factory['industry']}")
            st.write(f"**Conditions / process:** {factory['conditions_text']}")
            st.write(f"**Timezone:** {factory['timezone']}")
        with i2:
            st.write(f"**Address:** {factory['address']}")
            st.write(f"**City / District:** {factory['city']} / {factory['district']}")
        with i3:
            st.write(f"**State / region:** {factory['state_name']}")
            st.write(f"**Data rules:** {factory['data_rules']}")
            st.write(f"**Industry codes:** {factory['industry_codes']}")
        st.markdown("**Stations, processes & monitored parameters**")
        st.dataframe(pd.DataFrame(stations, columns=["Station", "Type", "Process", "Parameters"]),
                     width="stretch", hide_index=True)


def _render_readings(profile: SiteProfile, site_meta: dict, site_path: Path, db_dsn: str,
                     medium: str | None) -> None:
    """The 'Readings' tab: every 15-minute / 1-minute value with its compliance."""
    from tools.dashboard_data import medium_of

    tz = ZoneInfo(profile.timezone)
    today = datetime.now(tz).date()
    c1, c2, c3 = st.columns([1, 1, 1.3])
    with c1:
        start_day = st.date_input("From date", value=today, key="rep_start")
    with c2:
        end_day = st.date_input("To date", value=today, key="rep_end")
    with c3:
        granularity = st.selectbox(
            "Granularity",
            GRANULARITIES,
            key="rep_granularity",
        )

    if start_day > end_day:
        st.error("'From date' cannot be after 'To date'.")
        return
    reason = not_available_reason(profile, granularity)
    if reason:
        st.info(reason)
        return

    try:
        readings_df, station_labels = fetch_report_data(
            db_dsn, profile, start_day, end_day, granularity)
    except Exception as exc:
        if granularity.startswith("1-hour") and "hourly_values" in str(exc):
            st.info("1-hour values need the database addition "
                    "`sql/migrations/003_env20_collector.sql` (python -m tools.migrate_db).")
        else:
            st.error(f"Could not read database: {exc}")
        return
    if not readings_df.empty:      # only the site's reported channels (not monitored ones are left out)
        keep = {(ch.station_id, ch.parameter) for ch in profile.channels}
        readings_df = readings_df[[(s, p) in keep for s, p in zip(readings_df["station_id"],
                                                                  readings_df["parameter_code"])]]
        readings_df = readings_df.reset_index(drop=True)
    if medium and not readings_df.empty:
        readings_df = readings_df[readings_df["station_type"].map(medium_of) == medium].reset_index(drop=True)

    summary_df, detail_df = build_report_tables(readings_df, profile, site_meta, station_labels, site_path)

    if detail_df.empty:
        try:
            available = available_data_range(db_dsn, profile, granularity)
        except Exception:
            available = None
        kind = granularity.split(" ")[0]
        if available:
            st.info(f"No {kind} values between {start_day} and {end_day}. This site has {kind} values "
                    f"from **{available[0]}** to **{available[1]}**: change 'From date' / 'To date'.")
        else:
            st.info(f"No {kind} values recorded for this site yet. "
                    "(15-minute blocks appear after the first 15-min boundary; try '1-minute values' "
                    "if the collector just started.)")
        return

    stations_filter = ["All"] + sorted(detail_df["Station"].unique().tolist())
    sel_station = st.selectbox("Filter by station", stations_filter, key="rep_station")
    if sel_station != "All":
        detail_view = detail_df[detail_df["Station"] == sel_station].reset_index(drop=True)
        summary_view = summary_df[summary_df["Station"] == sel_station].reset_index(drop=True)
    else:
        detail_view, summary_view = detail_df, summary_df

    total_rows = int(len(detail_view))
    valid_rows = int((detail_view["Flag"] == "U").sum())
    exceed_rows = int(detail_view["Compliance"].str.startswith("EXCEEDANCE").sum())
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Records", total_rows)
    k2.metric("Valid (U)", valid_rows)
    k3.metric("Fault / Other", total_rows - valid_rows)
    k4.metric("Exceedances", exceed_rows)

    st.subheader("Parameter Summary")
    st.dataframe(summary_view, width="stretch", hide_index=True)

    st.subheader("Detailed Readings & Compliance")
    st.dataframe(detail_view, width="stretch", hide_index=True)


def main() -> None:
    st.set_page_config(page_title="OCEMS Reports", layout="wide")
    st.title("OCEMS Compliance Report")
    page_reports()


if __name__ == "__main__":
    main()
