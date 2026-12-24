"""OCEMS compliance report generator (Emission / Effluent).

Limits come only from the regulatory catalogue (config/regulatory/rules), through the
rule versions confirmed for the site during onboarding (or, for sites not yet
confirmed, the applicable catalogue rule, labelled as such). Channel min/max values in
site/device files are never used as compliance limits.
"""
from __future__ import annotations

from dataclasses import replace

import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd
import streamlit as st

from common.compliance import format_conditions
from common.device_profile import SiteProfile, das_period_minutes
from common.periods import (period_code, period_label, period_minutes, report_available, report_periods,
                            unavailable_reason)
from common.state_rules import load_data_rules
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


def _site_meta(profile: SiteProfile) -> dict:
    """The factory details of the site's configuration (from the database)."""
    return {"conditions": dict(profile.conditions or {}), "address": profile.address, "city": profile.city,
            "district": profile.district, "state_name": profile.state_name}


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


def resolve_channel_limit_details(profile: SiteProfile, site_meta: dict,
                                  site_path=None) -> dict[tuple[str, str], dict]:
    """Per-channel limits, read ONLY through regulatory.limits (site limits / catalogue).

    Returns {(station_id, parameter): {min, max, min_inclusive, max_inclusive, source,
    source_label, rule_code, version_no, verification_status, note, industry_code}}.
    Channel min/max in site/device files are never used as limits.
    """
    # site_path: the site's configuration (storage.site_config.SiteConfig), or a site file in tests
    limits = site_channel_limits(site_path, profile=profile) if site_path is not None else {}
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


# ---- report periods (common.periods) ---------------------------------------
# A period is offered only when it equals, or is a whole multiple of, what the DAS sends;
# the others are listed with the reason they are not available (never estimated).

def site_das_minutes(profile: SiteProfile) -> int:
    return das_period_minutes(profile)


def report_choices(profile: SiteProfile) -> list[str]:
    """Period codes for the report selector, finest first (available or not)."""
    return report_periods(site_das_minutes(profile))


def _compliance_period(profile: SiteProfile) -> str:
    """The period the site's monitoring standard judges on (India 15m, EU 30m, US / China 1h)."""
    from common.standards import site_standard
    try:
        return site_standard(profile).compliance_period
    except ValueError:
        return "15m"


def default_report_period(profile: SiteProfile) -> str:
    """The standard's compliance period when this DAS allows it, else 15-minute, else the
    DAS's own period."""
    das = site_das_minutes(profile)
    for code in (_compliance_period(profile), "15m"):
        if report_available(code, das):
            return code
    return period_code(das)


def not_available_reason(profile: SiteProfile, code: str) -> str | None:
    """Why this period cannot be shown for the site's DAS, or None."""
    return unavailable_reason(code, site_das_minutes(profile))


def choice_label(profile: SiteProfile, code: str) -> str:
    das = site_das_minutes(profile)
    label = f"{period_label(code)} values"
    if code == period_code(das) and das != 1:
        label += " (as sent by the DAS)"
    if code == _compliance_period(profile) and report_available(code, das):
        label += " (compliance period)"
    if not report_available(code, das):
        label += " (not available)"
    return label


_COLS = ("station_id, station_type, parameter_code, unit, value, status_code")


def period_query(code: str, das_minutes: int) -> tuple[str, str, str, str]:
    """(select sql, table, time column, extra WHERE) for one report period.

    The select returns ts, block_end, station_id, station_type, parameter_code, unit, value,
    status_code, valid_count, expected_count. Table names come only from this function.
    """
    if code == "1m":
        return (f"SELECT minute_ts AS ts, NULL::timestamptz AS block_end, {_COLS}, "
                "NULL::int AS valid_count, NULL::int AS expected_count FROM minute_values",
                "minute_values", "minute_ts", "")
    if code == "15m":
        return (f"SELECT block_start AS ts, block_end, {_COLS}, NULL::int AS valid_count, "
                "NULL::int AS expected_count FROM das_block_values",
                "das_block_values", "block_start", "")
    if code == "1h":
        return (f"SELECT hour_start AS ts, hour_end AS block_end, {_COLS}, "
                "valid_blocks::int AS valid_count, total_blocks::int AS expected_count FROM hourly_values",
                "hourly_values", "hour_start", "")
    if code in ("8h", "1d") or (code == "30m" and das_minutes != 30):
        return (f"SELECT period_start AS ts, period_end AS block_end, {_COLS}, valid_count, "
                "expected_count FROM period_values",
                "period_values", "period_start", f"AND period_code = '{code}'")
    # the DAS's own N-minute values (also 30-minute when the DAS sends 30-minute values)
    n = period_minutes(code)
    return (f"SELECT period_start AS ts, period_end AS block_end, {_COLS}, NULL::int AS valid_count, "
            "NULL::int AS expected_count FROM das_period_values",
            "das_period_values", "period_start", f"AND period_minutes = {int(n)}")


# Month / year from the daily values: valid when the share of valid days reaches
# periods.1mo / periods.1y.min_valid_fraction (75 %) of the days in that month / year.
CALENDAR_SQL = """
SELECT (d.p_local AT TIME ZONE %(tz)s) AS ts,
       ((d.p_local + %(step)s::interval) AT TIME ZONE %(tz)s) AS block_end,
       d.station_id, MAX(d.station_type) AS station_type, d.parameter_code, MAX(d.unit) AS unit,
       CASE WHEN COUNT(*) FILTER (WHERE d.status_code = 'U' AND d.value IS NOT NULL)
                 >= CEIL(%(fraction)s * d.days - 1e-9)
            THEN AVG(d.value) FILTER (WHERE d.status_code = 'U' AND d.value IS NOT NULL) END AS value,
       CASE WHEN COUNT(*) FILTER (WHERE d.status_code = 'U' AND d.value IS NOT NULL)
                 >= CEIL(%(fraction)s * d.days - 1e-9) THEN 'U'
            ELSE COALESCE(mode() WITHIN GROUP (ORDER BY d.status_code)
                          FILTER (WHERE d.status_code <> 'U'), 'F') END AS status_code,
       COUNT(*) FILTER (WHERE d.status_code = 'U' AND d.value IS NOT NULL)::int AS valid_count,
       d.days::int AS expected_count
FROM (
    SELECT v.*, date_trunc(%(unit)s, v.period_start AT TIME ZONE %(tz)s) AS p_local,
           ((date_trunc(%(unit)s, v.period_start AT TIME ZONE %(tz)s) + %(step)s::interval)::date
            - date_trunc(%(unit)s, v.period_start AT TIME ZONE %(tz)s)::date) AS days
    FROM period_values v
    WHERE v.site_id = %(site_id)s AND v.period_code = '1d'
      AND v.period_start >= %(start)s AND v.period_start < %(end)s
) d
GROUP BY d.station_id, d.parameter_code, d.p_local, d.days
ORDER BY ts ASC, d.station_id, d.parameter_code
"""


def _calendar_bounds(code: str, start_day: date, end_day: date) -> tuple[date, date]:
    """Whole months / years that cover the chosen dates (end exclusive)."""
    if code == "1y":
        return date(start_day.year, 1, 1), date(end_day.year + 1, 1, 1)
    nxt = date(end_day.year + (end_day.month == 12), end_day.month % 12 + 1, 1)
    return date(start_day.year, start_day.month, 1), nxt


def fetch_report_data(db_dsn: str, profile: SiteProfile, start_day: date, end_day: date,
                      code: str = "15m") -> tuple[pd.DataFrame, dict]:
    """Query one report period's values and the station labels from PostgreSQL."""
    import psycopg

    tz = ZoneInfo(profile.timezone)
    if code in ("1mo", "1y"):
        first, after = _calendar_bounds(code, start_day, end_day)
        start_dt = datetime.combine(first, time.min, tzinfo=tz)
        end_dt = datetime.combine(after, time.min, tzinfo=tz)
        rules = load_data_rules(profile.timezone)
        sql = CALENDAR_SQL
        params = {"site_id": profile.site_id, "start": start_dt, "end": end_dt, "tz": profile.timezone,
                  "unit": "year" if code == "1y" else "month",
                  "step": "1 year" if code == "1y" else "1 month",
                  "fraction": rules.period_fraction(code)}
    else:
        start_dt = datetime.combine(start_day, time.min, tzinfo=tz)
        end_dt = datetime.combine(end_day + timedelta(days=1), time.min, tzinfo=tz)
        select, _, ts, extra = period_query(code, site_das_minutes(profile))
        sql = (f"{select} WHERE site_id = %(site_id)s AND {ts} >= %(start)s AND {ts} < %(end)s {extra} "
               f"ORDER BY {ts} ASC, station_id, parameter_code")
        params = {"site_id": profile.site_id, "start": start_dt, "end": end_dt}

    meta_sql = """
    SELECT station_id, industry_name, station_type, process_name
    FROM station_metadata
    WHERE site_id = %(site_id)s
    ORDER BY station_id
    """

    with psycopg.connect(db_dsn, connect_timeout=4) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            readings_df = pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])

            cur.execute(meta_sql, {"site_id": profile.site_id})
            meta_rows = cur.fetchall()
            station_labels = {r[0]: {"industry_name": r[1], "station_type": r[2], "process_name": r[3]}
                              for r in meta_rows}

    if not readings_df.empty:
        readings_df["ts_local"] = pd.to_datetime(readings_df["ts"], utc=True).dt.tz_convert(tz)
        fmt = {"1d": "%Y-%m-%d", "1mo": "%Y-%m", "1y": "%Y"}.get(code, "%Y-%m-%d %H:%M")
        readings_df["timestamp"] = readings_df["ts_local"].dt.strftime(fmt)

    return readings_df, station_labels


def available_data_range(db_dsn: str, profile: SiteProfile, code: str) -> tuple[date, date] | None:
    """First and last local date that has values of this period (for the 'no data' hint)."""
    import psycopg

    _, table, ts, extra = period_query("1d" if code in ("1mo", "1y") else code, site_das_minutes(profile))
    sql = (f"SELECT MIN(({ts} AT TIME ZONE %(tz)s)::date), MAX(({ts} AT TIME ZONE %(tz)s)::date) "
           f"FROM {table} WHERE site_id = %(site_id)s {extra}")
    with psycopg.connect(db_dsn, connect_timeout=4) as conn, conn.cursor() as cur:
        cur.execute(sql, {"tz": profile.timezone, "site_id": profile.site_id})
        first, last = cur.fetchone()
    return None if first is None else (first, last)


def _valid_pieces(r) -> str:
    """'20 of 24' for a built period (how much of it had valid data), else ''."""
    valid, expected = r.get("valid_count"), r.get("expected_count")
    if valid is None or expected is None or pd.isna(valid) or pd.isna(expected):
        return ""
    return f"{int(valid)} of {int(expected)}"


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
            "Valid pieces": _valid_pieces(r),
            "Compliance": compliance,
        })

    detail_df = pd.DataFrame(rows)
    if not detail_df["Valid pieces"].astype(bool).any():
        detail_df = detail_df.drop(columns=["Valid pieces"])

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

    from tools.site_picker import pick_site
    cfg = pick_site("rep_site")
    if cfg is None:
        return
    path = cfg                                                    # the database configuration
    limits = site_channel_limits(cfg)
    profile = reported_profile(cfg.profile, limits)               # without "not monitored" parameters
    site_meta = _site_meta(cfg.profile)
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


def _render_readings(profile: SiteProfile, site_meta: dict, site_path, db_dsn: str,
                     medium: str | None) -> None:
    """The 'Readings' tab: every value of the chosen period with its compliance."""
    from tools.dashboard_data import medium_of
    from storage.site_config import SiteConfig

    # DAS units of different kinds in one factory: the periods depend on the DAS, so pick one.
    if isinstance(site_path, SiteConfig) and len({das_period_minutes(d) for d in site_path.devices}) > 1:
        names = site_path.device_names
        das = st.selectbox("DAS", names, key=f"rep_das_{profile.site_id}",
                           help="This factory's DAS units send values of different lengths, so the "
                                "periods offered depend on the DAS.")
        dev = site_path.device(das)
        keep = {(c.station_id, c.parameter) for c in dev.channels}
        profile = replace(dev, channels=tuple(c for c in profile.channels
                                             if (c.station_id, c.parameter) in keep))

    tz = ZoneInfo(profile.timezone)
    today = datetime.now(tz).date()
    c1, c2, c3 = st.columns([1, 1, 1.3])
    with c1:
        start_day = st.date_input("From date", value=today, key="rep_start")
    with c2:
        end_day = st.date_input("To date", value=today, key="rep_end")
    with c3:
        choices = report_choices(profile)
        granularity = st.selectbox(
            "Period",
            choices,
            index=choices.index(default_report_period(profile)),
            format_func=lambda c: choice_label(profile, c),
            key=f"rep_period_{profile.site_id}",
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
        text = str(exc)
        if "hourly_values" in text:
            st.info("1-hour values need the database addition "
                    "`sql/migrations/003_env20_collector.sql` (python -m tools.migrate_db).")
        elif "period_values" in text:
            st.info(f"{period_label(granularity)} values need the database addition "
                    "`sql/migrations/004_env21_any_period.sql` (python -m tools.migrate_db).")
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
        kind = period_label(granularity)
        if available:
            st.info(f"No {kind} values between {start_day} and {end_day}. This site has {kind} values "
                    f"from **{available[0]}** to **{available[1]}**: change 'From date' / 'To date'.")
        else:
            st.info(f"No {kind} values recorded for this site yet. Each value appears once its "
                    "period has ended (a day's value after midnight, a month's after the month).")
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
