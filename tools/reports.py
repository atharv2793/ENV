"""Simple OCEMS compliance report generator (Emission / Effluent) with CSV, Excel & PDF exports."""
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

from common.device_profile import SiteProfile, list_site_paths, load_site_profile, resolve_site_path, site_label
from gateway.settings import Settings
from tools.onboarding_ui import industry_parameter_preview

STATUS_TEXT = {
    "U": "Valid",
    "C": "Calibration",
    "Z": "Zero Cal",
    "M": "Maintenance",
    "D": "Drift",
    "F": "Fault / No Data",
}


def _site_yaml_meta(site_path: Path) -> dict:
    raw = yaml.safe_load(site_path.read_text(encoding="utf-8")) or {}
    return raw.get("site") or {}


def _conditions_for_preview(site_meta: dict) -> dict:
    """Convert site.conditions / site.attributes into {section: {field: value}} for limit lookup."""
    conds = site_meta.get("conditions") or {}
    out: dict = {}
    if isinstance(conds, dict):
        for k, v in conds.items():
            if isinstance(v, dict):
                out[str(k)] = dict(v)
            elif "." in str(k):
                sec, fld = str(k).split(".", 1)
                out.setdefault(sec, {})[fld] = v
            else:
                out.setdefault("DEFAULT", {})[str(k)] = v
    attrs = site_meta.get("attributes") or {}
    if isinstance(attrs, dict) and attrs:
        out.setdefault("DEFAULT", {}).update(attrs)
    return out


def resolve_channel_limits(profile: SiteProfile, site_meta: dict) -> dict[tuple[str, str], tuple[float | None, float | None]]:
    """Return {(station_id, parameter): (limit_min, limit_max)} using industry compliance limits if available."""
    ind_limits: dict[tuple[str, str], tuple[float | None, float | None]] = {}
    ind_by_pol: dict[str, tuple[float | None, float | None]] = {}
    selected = _conditions_for_preview(site_meta)

    for ind_code in profile.industries:
        for item in industry_parameter_preview(ind_code, selected):
            pair = (item["min"], item["max"])
            ind_limits[(item["type"], item["pollutant"].lower())] = pair
            ind_by_pol[item["pollutant"].lower()] = pair

    limits: dict[tuple[str, str], tuple[float | None, float | None]] = {}
    for ch in profile.channels:
        pol = (ch.pollutant or ch.parameter).lower()
        match = ind_limits.get((ch.station_type, pol)) or ind_by_pol.get(pol)
        if match is not None and (match[0] is not None or match[1] is not None):
            limits[(ch.station_id, ch.parameter)] = match
        else:
            limits[(ch.station_id, ch.parameter)] = (ch.min_val, ch.max_val)
    return limits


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
    limits = resolve_channel_limits(profile, site_meta)
    proc_from_cfg = {ch.station_id: ch.process for ch in profile.channels if ch.process}

    if readings_df.empty:
        return pd.DataFrame(), pd.DataFrame()

    rows = []
    for _, r in readings_df.iterrows():
        st_id = r["station_id"]
        param = r["parameter_code"]
        lo, hi = limits.get((st_id, param), (None, None))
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
        valid = grp[grp["Flag"] == "U"]["Value"].dropna()
        exceed = int(grp["Compliance"].str.startswith("EXCEEDANCE").sum())
        summary_rows.append({
            "Station": st_id,
            "Type": stype,
            "Parameter": param,
            "Unit": unit,
            "Limit Min": lo if pd.notna(lo) else None,
            "Limit Max": hi if pd.notna(hi) else None,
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


def export_excel(header: dict, summary_df: pd.DataFrame, avail_df: pd.DataFrame,
                 detail_df: pd.DataFrame) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws_sum = wb.active
    ws_sum.title = "Summary"

    title_font = Font(bold=True, size=13)
    hdr_font = Font(bold=True, color="FFFFFF")
    hdr_fill = PatternFill("solid", fgColor="1F4E78")
    exc_fill = PatternFill("solid", fgColor="FCE4D6")

    ws_sum["A1"] = "OCEMS Compliance Report"
    ws_sum["A1"].font = title_font
    meta_items = [
        ("Factory", header["site_name"]),
        ("Site ID", header["site_id"]),
        ("Industry", header["industry"]),
        ("State Rules", header["state"]),
        ("Conditions", header["conditions_text"]),
        ("Period", header["period"]),
        ("Granularity", header["granularity"]),
        ("Generated At", header["generated_at"]),
    ]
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
        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 3, 12), 42)

    write_df(ws_sum, summary_df, start_row=12)

    ws_av = wb.create_sheet("Daily Availability")
    write_df(ws_av, avail_df, start_row=1)

    ws_det = wb.create_sheet("Readings")
    write_df(ws_det, detail_df, start_row=1, highlight_exceed=True)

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

    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(0, 8, _latin(f"OCEMS Compliance Report - {header['site_name']}"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(
        0, 5,
        _latin(f"Site ID: {header['site_id']}  |  Industry: {header['industry']}  |  "
               f"Rules: {header['state']}  |  Period: {header['period']}  |  {header['granularity']}"),
        new_x="LMARGIN", new_y="NEXT",
    )
    if header["conditions_text"] and header["conditions_text"] != "-":
        pdf.cell(0, 5, _latin(f"Conditions: {header['conditions_text']}"), new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 5, _latin(f"Generated: {header['generated_at']}"), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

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
                pdf.cell(w, 6, _latin(col_name)[:24], border=1, fill=True)
            pdf.ln()
            pdf.set_text_color(0, 0, 0)
            pdf.set_font("Helvetica", "", 8)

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
                pdf.cell(w, 5.5, _latin(txt)[:28], border=1, fill=is_exc)
            pdf.ln()
        pdf.ln(3)

    sum_cols = ["Station", "Type", "Parameter", "Unit", "Limit Min", "Limit Max",
                "Total Periods", "Valid (U)", "Min Value", "Avg Value", "Max Value", "Exceedances"]
    sum_widths = [38, 18, 24, 18, 18, 18, 22, 18, 20, 20, 20, 22]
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
    conds = site_meta.get("conditions") or {}
    parts = []
    if isinstance(conds, dict):
        for k, v in conds.items():
            if isinstance(v, dict):
                for fk, fv in v.items():
                    parts.append(f"{k}.{fk}={fv}")
            else:
                parts.append(f"{k}={v}")
    return ", ".join(parts) if parts else "-"


def page_reports() -> None:
    st.caption("Generate simple emission & effluent compliance reports from PostgreSQL + site limits.")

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

    try:
        readings_df, avail_df, station_labels = fetch_report_data(
            db_dsn, profile, start_day, end_day, granularity)
    except Exception as exc:
        st.error(f"Could not read database: {exc}")
        return

    summary_df, detail_df = build_report_tables(readings_df, profile, site_meta, station_labels)

    industry_label = profile.industry_name or ", ".join(profile.industries) or "-"
    cond_text = _format_conditions(site_meta)
    header = {
        "site_id": profile.site_id,
        "site_name": profile.name,
        "industry": industry_label,
        "state": profile.state,
        "conditions_text": cond_text,
        "period": f"{start_day} to {end_day}",
        "granularity": granularity,
        "generated_at": datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S %Z"),
    }

    st.caption(f"**Factory:** {profile.name} (`{profile.site_id}`) | **Industry:** {industry_label} | **Conditions:** {cond_text}")

    if detail_df.empty:
        st.info("No data recorded in PostgreSQL for this site and date range yet. "
                "(Note: 15-minute blocks appear after the first 15-min boundary; try '1-minute values' if you just started.)")
        return

    stations = ["All"] + sorted(detail_df["Station"].unique().tolist())
    sel_station = st.selectbox("Filter by station", stations, key="rep_station")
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
