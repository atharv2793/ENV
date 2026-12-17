"""OCEMS compliance report generator (Emission / Effluent) with CSV, Excel & PDF exports.

Limits are resolved live from config/compliance/industries.yaml at report time using:
industry + site conditions + station type + pollutant. If no industry limit matches,
the channel's configured min/max range is used as a fallback and labelled as such.
"""
from __future__ import annotations

import io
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

from common.compliance import (
    format_conditions,
    industry_parameter_preview,
    match_preview_item,
    site_conditions_from_meta,
)
from common.device_profile import SiteProfile, list_site_paths, load_site_profile, resolve_site_path, site_label
from gateway.settings import Settings

STATUS_TEXT = {
    "U": "Valid",
    "C": "Calibration",
    "Z": "Zero Cal",
    "M": "Maintenance",
    "D": "Drift",
    "F": "Fault / No Data",
}

LIMIT_SOURCE_INDUSTRY = "industry"
LIMIT_SOURCE_CHANNEL = "channel"
LIMIT_SOURCE_NONE = "none"


def _site_yaml_meta(site_path: Path) -> dict:
    raw = yaml.safe_load(site_path.read_text(encoding="utf-8")) or {}
    return raw.get("site") or {}


def _conditions_for_preview(site_meta: dict) -> dict:
    """Convert site.conditions / site.attributes into {section: {field: value}} for limit lookup."""
    return site_conditions_from_meta(site_meta)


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
        "state_rules": profile.state,
        "timezone": profile.timezone,
    }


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
    if source == LIMIT_SOURCE_INDUSTRY:
        return f"Industry limit ({industry_code})" if industry_code else "Industry limit"
    if source == LIMIT_SOURCE_CHANNEL:
        return "Channel range (fallback)"
    return "No compliance limit configured"


def resolve_channel_limit_details(profile: SiteProfile, site_meta: dict) -> dict[tuple[str, str], dict]:
    """Resolve per-channel limits using industry + conditions + station type + pollutant.

    Returns {(station_id, parameter): {min, max, source, source_label, industry_code}}.
    Industry limits come live from industries.yaml; otherwise the channel min/max range is
    used as a fallback, and when neither exists the source is 'none'.
    """
    preview_items: list[dict] = []
    selected = _conditions_for_preview(site_meta)

    for ind_code in profile.industries:
        for item in industry_parameter_preview(ind_code, selected):
            if item["min"] is None and item["max"] is None:
                continue
            preview_items.append({
                **item,
                "industry_code": str(ind_code),
                "source": LIMIT_SOURCE_INDUSTRY,
            })

    details: dict[tuple[str, str], dict] = {}
    for ch in profile.channels:
        match = match_preview_item(
            preview_items,
            station_type=ch.station_type,
            station=ch.station_id,
            process=ch.process,
            pollutant=ch.pollutant or ch.parameter,
        )
        key = (ch.station_id, ch.parameter)
        if match is not None:
            details[key] = {
                "min": match["min"],
                "max": match["max"],
                "source": LIMIT_SOURCE_INDUSTRY,
                "industry_code": match.get("industry_code", ""),
                "source_label": _limit_source_label(
                    LIMIT_SOURCE_INDUSTRY, match.get("industry_code", "")),
            }
        elif ch.min_val is not None or ch.max_val is not None:
            details[key] = {
                "min": ch.min_val,
                "max": ch.max_val,
                "source": LIMIT_SOURCE_CHANNEL,
                "industry_code": "",
                "source_label": _limit_source_label(LIMIT_SOURCE_CHANNEL),
            }
        else:
            details[key] = {
                "min": None,
                "max": None,
                "source": LIMIT_SOURCE_NONE,
                "industry_code": "",
                "source_label": _limit_source_label(LIMIT_SOURCE_NONE),
            }
    return details


def resolve_channel_limits(profile: SiteProfile, site_meta: dict) -> dict[tuple[str, str], tuple[float | None, float | None]]:
    """Return {(station_id, parameter): (limit_min, limit_max)} using industry compliance limits."""
    details = resolve_channel_limit_details(profile, site_meta)
    return {key: (d["min"], d["max"]) for key, d in details.items()}


def classify_compliance(value, status_code: str, limit_min: float | None, limit_max: float | None) -> str:
    if status_code != "U" or value is None or pd.isna(value):
        return STATUS_TEXT.get(status_code, status_code)
    val = float(value)
    if limit_min is not None and val < limit_min:
        return "EXCEEDANCE (Below Min)"
    if limit_max is not None and val > limit_max:
        return "EXCEEDANCE"
    return "OK"


def fetch_report_data(db_dsn: str, profile: SiteProfile, start_day: date, end_day: date,
                      granularity: str = "15-minute (DAS blocks)") -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Query readings, daily availability, and station labels from PostgreSQL."""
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
    else:
        sql = """
        SELECT minute_ts AS ts, NULL::timestamptz AS block_end, station_id, station_type,
               parameter_code, unit, value, status_code
        FROM minute_values
        WHERE site_id = %(site_id)s AND minute_ts >= %(start)s AND minute_ts < %(end)s
        ORDER BY minute_ts ASC, station_id, parameter_code
        """

    avail_sql = """
    SELECT report_day, station_id, parameter_code, minutes_recorded,
           valid_minutes, calibration_minutes, zero_calibration_minutes,
           maintenance_minutes, drift_minutes, fault_minutes, availability_pct
    FROM v_daily_availability
    WHERE site_id = %(site_id)s AND report_day >= %(start_day)s AND report_day <= %(end_day)s
    ORDER BY report_day DESC, station_id, parameter_code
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

            cur.execute(avail_sql, {"site_id": profile.site_id, "start_day": start_day, "end_day": end_day})
            avail_df = pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])

            cur.execute(meta_sql, {"site_id": profile.site_id})
            meta_rows = cur.fetchall()
            station_labels = {r[0]: {"industry_name": r[1], "station_type": r[2], "process_name": r[3]}
                              for r in meta_rows}

    if not readings_df.empty:
        readings_df["ts_local"] = pd.to_datetime(readings_df["ts"], utc=True).dt.tz_convert(tz)
        readings_df["timestamp"] = readings_df["ts_local"].dt.strftime("%Y-%m-%d %H:%M")

    if not avail_df.empty:
        avail_df["meets_85pct"] = avail_df["availability_pct"].apply(
            lambda v: "YES" if v is not None and float(v) >= 85.0 else "NO"
        )

    return readings_df, avail_df, station_labels


def build_report_tables(readings_df: pd.DataFrame, profile: SiteProfile, site_meta: dict,
                        station_labels: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Attach compliance limits, classify exceedances, and compute per-parameter summary."""
    limit_details = resolve_channel_limit_details(profile, site_meta)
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
        compliance = classify_compliance(val, status, lo, hi)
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


# ---- Exports ---------------------------------------------------------------

def export_csv(detail_df: pd.DataFrame) -> bytes:
    return detail_df.to_csv(index=False).encode("utf-8")


def _factory_meta_items(header: dict) -> list[tuple[str, str]]:
    fi = header.get("factory_info") or {}
    return [
        ("Factory", str(fi.get("name") or header.get("site_name", "-"))),
        ("Site ID", str(fi.get("site_id") or header.get("site_id", "-"))),
        ("Industry", str(fi.get("industry") or header.get("industry", "-"))),
        ("Industry Codes", str(fi.get("industry_codes") or "-")),
        ("Conditions / Process", str(fi.get("conditions_text") or header.get("conditions_text", "-"))),
        ("Address", str(fi.get("address") or "-")),
        ("City", str(fi.get("city") or "-")),
        ("District", str(fi.get("district") or "-")),
        ("Geographic State", str(fi.get("state_name") or "-")),
        ("State Rules", str(fi.get("state_rules") or header.get("state", "-"))),
        ("Timezone", str(fi.get("timezone") or "-")),
        ("Period", str(header.get("period", "-"))),
        ("Granularity", str(header.get("granularity", "-"))),
        ("Generated At", str(header.get("generated_at", "-"))),
    ]


def export_excel(header: dict, summary_df: pd.DataFrame, avail_df: pd.DataFrame,
                 detail_df: pd.DataFrame) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws_sum = wb.active
    ws_sum.title = "Summary"

    title_font = Font(bold=True, size=13)
    section_font = Font(bold=True, size=11)
    hdr_font = Font(bold=True, color="FFFFFF")
    hdr_fill = PatternFill("solid", fgColor="1F4E78")
    exc_fill = PatternFill("solid", fgColor="FCE4D6")

    ws_sum["A1"] = "OCEMS Compliance Report"
    ws_sum["A1"].font = title_font
    meta_items = _factory_meta_items(header)
    for idx, (k, v) in enumerate(meta_items, start=3):
        ws_sum[f"A{idx}"] = k
        ws_sum[f"A{idx}"].font = Font(bold=True)
        ws_sum[f"B{idx}"] = str(v)

    def write_df(ws, df: pd.DataFrame, start_row: int, highlight_exceed: bool = False) -> None:
        if df.empty:
            ws.cell(row=start_row, column=1, value="No records for selected period.")
            return
        for c_idx, col_name in enumerate(df.columns, start=1):
            cell = ws.cell(row=start_row, column=c_idx, value=str(col_name))
            cell.font = hdr_font
            cell.fill = hdr_fill
        comp_col = list(df.columns).index("Compliance") + 1 if "Compliance" in df.columns else None
        for r_idx, row in enumerate(df.itertuples(index=False), start=start_row + 1):
            is_exc = highlight_exceed and comp_col and str(row[comp_col - 1]).startswith("EXCEEDANCE")
            for c_idx, val in enumerate(row, start=1):
                out_val = None if pd.isna(val) else (str(val) if isinstance(val, date) and not isinstance(val, datetime) else val)
                cell = ws.cell(row=r_idx, column=c_idx, value=out_val)
                if is_exc:
                    cell.fill = exc_fill

    def autofit(ws) -> None:
        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 3, 12), 60)

    write_df(ws_sum, summary_df, start_row=3 + len(meta_items) + 2)
    autofit(ws_sum)

    ws_info = wb.create_sheet("Factory Info")
    ws_info["A1"] = "Factory Information"
    ws_info["A1"].font = title_font
    row_no = 3
    for k, v in meta_items:
        ws_info[f"A{row_no}"] = k
        ws_info[f"A{row_no}"].font = Font(bold=True)
        ws_info[f"B{row_no}"] = str(v)
        row_no += 1

    row_no += 1
    ws_info[f"A{row_no}"] = "Stations, Processes & Monitored Parameters"
    ws_info[f"A{row_no}"].font = section_font
    row_no += 1
    station_rows = header.get("station_rows") or []
    station_df = pd.DataFrame(station_rows, columns=["Station", "Type", "Process", "Parameters"])
    write_df(ws_info, station_df, start_row=row_no)
    autofit(ws_info)

    ws_av = wb.create_sheet("Daily Availability")
    write_df(ws_av, avail_df, start_row=1)
    autofit(ws_av)

    ws_det = wb.create_sheet("Readings")
    write_df(ws_det, detail_df, start_row=1, highlight_exceed=True)
    autofit(ws_det)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _latin(text) -> str:
    if text is None or (isinstance(text, float) and pd.isna(text)):
        return "-"
    return (str(text)
            .replace("\u2014", "-").replace("\u2013", "-").replace("\u00b5", "u")
            .encode("latin-1", errors="replace").decode("latin-1"))


def export_pdf(header: dict, summary_df: pd.DataFrame, avail_df: pd.DataFrame,
               detail_df: pd.DataFrame, max_detail_rows: int = 400) -> bytes:
    from fpdf import FPDF

    pdf = FPDF(orientation="L", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.add_page()

    fi = header.get("factory_info") or {}
    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(0, 8, _latin(f"OCEMS Compliance Report - {fi.get('name') or header.get('site_name', '-')}"),
             new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 5, "Factory Information", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 8.5)
    info_rows = [
        ("Site ID / Industry", f"{fi.get('site_id') or header.get('site_id', '-')} | "
                               f"{fi.get('industry') or header.get('industry', '-')}"),
        ("Conditions / Process", str(fi.get("conditions_text") or header.get("conditions_text", "-"))),
        ("Address", f"{fi.get('address', '-')}, {fi.get('city', '-')}, {fi.get('district', '-')}, "
                    f"{fi.get('state_name', '-')}"),
        ("Rules / Timezone", f"{fi.get('state_rules') or header.get('state', '-')} | "
                             f"{fi.get('timezone', '-')}"),
        ("Period / Granularity", f"{header.get('period', '-')} | {header.get('granularity', '-')}"),
        ("Generated", str(header.get("generated_at", "-"))),
    ]
    for k, v in info_rows:
        pdf.cell(0, 4.6, _latin(f"{k}: {v}"), new_x="LMARGIN", new_y="NEXT")

    station_rows = header.get("station_rows") or []
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 6, "Stations, Processes & Monitored Parameters", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 8)
    if station_rows:
        for row in station_rows:
            line = (f"{row.get('Station', '-')} [{row.get('Type', '-')}] - "
                    f"{row.get('Process', '-')}: {row.get('Parameters', '-')}")
            pdf.multi_cell(0, 4.2, _latin(line), new_x="LMARGIN", new_y="NEXT")
    else:
        pdf.cell(0, 4.5, "No stations configured.", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)

    def draw_table(title: str, df: pd.DataFrame, widths: list[int], cols: list[str]) -> None:
        pdf.set_font("Helvetica", "B", 11)
        pdf.cell(0, 7, _latin(title), new_x="LMARGIN", new_y="NEXT")
        if df.empty:
            pdf.set_font("Helvetica", "I", 9)
            pdf.cell(0, 6, "No data for selected period.", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(2)
            return

        def header_row():
            pdf.set_font("Helvetica", "B", 8)
            pdf.set_fill_color(31, 78, 120)
            pdf.set_text_color(255, 255, 255)
            for col_name, w in zip(cols, widths):
                pdf.cell(w, 6, _latin(col_name)[:28], border=1, fill=True)
            pdf.ln()
            pdf.set_text_color(0, 0, 0)
            pdf.set_font("Helvetica", "", 7.5)

        header_row()
        for _, row in df.iterrows():
            if pdf.get_y() > 190:
                pdf.add_page()
                header_row()
            is_exc = "Compliance" in df.columns and str(row.get("Compliance", "")).startswith("EXCEEDANCE")
            if is_exc:
                pdf.set_fill_color(252, 228, 214)
            for col_name, w in zip(cols, widths):
                val = row.get(col_name)
                txt = "-" if val is None or (isinstance(val, float) and pd.isna(val)) else str(val)
                pdf.cell(w, 5.5, _latin(txt)[:30], border=1, fill=is_exc)
            pdf.ln()
        pdf.ln(3)

    sum_cols = ["Station", "Type", "Process / Category", "Parameter", "Unit", "Limit Min",
                "Limit Max", "Limit Source", "Total Periods", "Valid (U)", "Min Value",
                "Avg Value", "Max Value", "Exceedances"]
    sum_widths = [30, 14, 28, 20, 14, 14, 14, 42, 16, 14, 14, 14, 14, 16]
    draw_table("Parameter Summary", summary_df, sum_widths, sum_cols)

    if not avail_df.empty:
        av_cols = ["report_day", "station_id", "parameter_code", "valid_minutes",
                   "calibration_minutes", "maintenance_minutes", "fault_minutes", "availability_pct", "meets_85pct"]
        av_widths = [24, 42, 26, 24, 24, 24, 22, 24, 20]
        draw_table("Daily Availability (85% CPCB Target)", avail_df, av_widths, av_cols)

    det_slice = detail_df.head(max_detail_rows)
    det_cols = ["Time", "Station", "Parameter", "Unit", "Value", "Limit Min", "Limit Max", "Flag", "Compliance"]
    det_widths = [32, 40, 26, 18, 22, 20, 20, 12, 42]
    title = "Detailed Readings" if len(detail_df) <= max_detail_rows else f"Detailed Readings (first {max_detail_rows} of {len(detail_df)} rows; use CSV/Excel for full export)"
    draw_table(title, det_slice, det_widths, det_cols)

    return bytes(pdf.output())


# ---- Streamlit page --------------------------------------------------------

def _format_conditions(site_meta: dict) -> str:
    return format_conditions(site_meta)


def page_reports() -> None:
    st.caption("Generate emission & effluent compliance reports from PostgreSQL + live industry limits.")

    site_paths = list_site_paths()
    if not site_paths:
        st.info("No site files found in config/sites.")
        return

    c1, c2, c3, c4 = st.columns([1.4, 1, 1, 1.3])
    with c1:
        choice = st.selectbox("Site", site_paths, format_func=site_label, key="rep_site")
    profile = load_site_profile(choice)
    site_meta = _site_yaml_meta(resolve_site_path(choice))
    tz = ZoneInfo(profile.timezone)
    today = datetime.now(tz).date()

    with c2:
        start_day = st.date_input("From date", value=today, key="rep_start")
    with c3:
        end_day = st.date_input("To date", value=today, key="rep_end")
    with c4:
        granularity = st.selectbox(
            "Granularity",
            ["15-minute (DAS blocks)", "1-minute values"],
            key="rep_granularity",
        )

    db_dsn = st.text_input("PostgreSQL DSN", value=Settings().db_dsn, key="rep_dsn")

    if start_day > end_day:
        st.error("'From date' cannot be after 'To date'.")
        return

    factory = factory_information(profile, site_meta)
    stations = station_summary_rows(profile)
    header = {
        "site_id": profile.site_id,
        "site_name": profile.name,
        "industry": factory["industry"],
        "state": profile.state,
        "conditions_text": factory["conditions_text"],
        "period": f"{start_day} to {end_day}",
        "granularity": granularity,
        "generated_at": datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S %Z"),
        "factory_info": factory,
        "station_rows": stations,
    }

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
            st.write(f"**Geographic state:** {factory['state_name']}")
            st.write(f"**State rules file:** `{factory['state_rules']}`")
            st.write(f"**Industry codes:** {factory['industry_codes']}")
        st.markdown("**Stations, processes & monitored parameters**")
        st.dataframe(pd.DataFrame(stations, columns=["Station", "Type", "Process", "Parameters"]),
                     width="stretch", hide_index=True)

    try:
        readings_df, avail_df, station_labels = fetch_report_data(
            db_dsn, profile, start_day, end_day, granularity)
    except Exception as exc:
        st.error(f"Could not read database: {exc}")
        return

    summary_df, detail_df = build_report_tables(readings_df, profile, site_meta, station_labels)

    if detail_df.empty:
        st.info("No data recorded in PostgreSQL for this site and date range yet. "
                "(Note: 15-minute blocks appear after the first 15-min boundary; try '1-minute values' if you just started.)")
        return

    stations_filter = ["All"] + sorted(detail_df["Station"].unique().tolist())
    sel_station = st.selectbox("Filter by station", stations_filter, key="rep_station")
    if sel_station != "All":
        detail_view = detail_df[detail_df["Station"] == sel_station].reset_index(drop=True)
        summary_view = summary_df[summary_df["Station"] == sel_station].reset_index(drop=True)
        avail_view = avail_df[avail_df["station_id"] == sel_station].reset_index(drop=True) if not avail_df.empty else avail_df
    else:
        detail_view, summary_view, avail_view = detail_df, summary_df, avail_df

    total_rows = int(len(detail_view))
    valid_rows = int((detail_view["Flag"] == "U").sum())
    exceed_rows = int(detail_view["Compliance"].str.startswith("EXCEEDANCE").sum())
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Records", total_rows)
    k2.metric("Valid (U)", valid_rows)
    k3.metric("Fault / Other", total_rows - valid_rows)
    k4.metric("Exceedances", exceed_rows)

    d1, d2, d3 = st.columns(3)
    stem = f"{profile.site_id}_{start_day}_{end_day}"
    with d1:
        st.download_button(
            "Download CSV",
            data=export_csv(detail_view),
            file_name=f"{stem}.csv",
            mime="text/csv",
            use_container_width=True,
        )
    with d2:
        st.download_button(
            "Download Excel (.xlsx)",
            data=export_excel(header, summary_view, avail_view, detail_view),
            file_name=f"{stem}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )
    with d3:
        st.download_button(
            "Download PDF",
            data=export_pdf(header, summary_view, avail_view, detail_view),
            file_name=f"{stem}.pdf",
            mime="application/pdf",
            use_container_width=True,
        )

    st.subheader("Parameter Summary")
    st.dataframe(summary_view, width="stretch", hide_index=True)

    if not avail_view.empty:
        st.subheader("Daily Availability (CPCB 85% target)")
        st.dataframe(avail_view, width="stretch", hide_index=True)

    st.subheader("Detailed Readings & Compliance")
    st.dataframe(detail_view, width="stretch", hide_index=True)


def main() -> None:
    st.set_page_config(page_title="OCEMS Reports", layout="wide")
    st.title("OCEMS Compliance Reports")
    page_reports()


if __name__ == "__main__":
    main()
