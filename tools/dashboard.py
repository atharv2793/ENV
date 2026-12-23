"""Period report and year-on-year comparison (on screen only).

    streamlit run app.py   ->  "5. Compliance Report", tabs "Period report" and "Year-on-year"
    (render_period / render_yoy are called from tools/reports.py; page_dashboard is the
    stand-alone page: streamlit run tools/dashboard.py)

Air (stack) and water (effluent / ETP) are shown separately: a site with both gets an
Air | Water switch. Air mass is in tonnes; effluent load in kg plus volume discharged (m3).

Period report: any range of months (one month = a monthly report). Headline cards,
summary, year-wise and month-wise tables, charts per parameter, where the high values
are, data capture and (where flow is monitored) mass and volume.
Year-on-year: the selected Indian financial year (April-March) next to the previous one.
All numbers come from the values of the site's compliance period, set by its monitoring standard
(India 15-minute, EU 30-minute, US / China 1-hour); limits only from the regulatory catalogue.
The text below says "15-minute"; _t() puts the site's period in its place (India: unchanged).
See tools/dashboard_data.py for the rules.
"""
from __future__ import annotations

import contextvars
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import altair as alt
import pandas as pd
import streamlit as st

from common.device_profile import list_site_paths, load_site_profile, resolve_site_path, site_label
from gateway.settings import Settings
from regulatory.limits import site_channel_limits
from tools.dashboard_data import (INDIA_BASIS, MASS_DISPLAY, MEDIUM_AIR, MEDIUM_WATER, daily_table,
                                  dashboard_basis, dashboard_channels, reported_profile,
                                  fetch_daily, fy_bounds, fy_label, fy_start_year, low_days, media, month_bounds,
                                  monthly_table, most_polluted, of_medium, period_summary, plant_mass,
                                  plant_volume, top_days, value_status, yearly_table, yoy_table)

GREEN, RED, GREY, NAVY, BLUE = "#2ca02c", "#d62728", "#9e9e9e", "#2f5d5a", "#1f77b4"
WITHIN, ABOVE = "Within limit", "Above limit"
STATUS_SCALE = alt.Scale(domain=[WITHIN, "Above limit", "Below limit", "No limit"],
                         range=[GREEN, RED, RED, GREY])
PALETTE = ["#9db9b6", "#ff7f0e", "#1f77b4", "#2ca02c", "#9467bd", "#8c564b"]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
FY_MONTHS = MONTHS[3:] + MONTHS[:3]
MEDIUM_LABEL = {MEDIUM_AIR: "Air (Stack)", MEDIUM_WATER: "Water (Effluent / ETP)"}
# Wording per medium.
WORDS = {
    MEDIUM_AIR: {"what": "Emissions", "avg": "Average concentration", "worst": "Most polluted"},
    MEDIUM_WATER: {"what": "Effluent discharge quality", "avg": "Average value", "worst": "Worst"},
}


# ---- the site's period (set on each page run; a context variable keeps sessions apart) ---------

_BASIS = contextvars.ContextVar("dashboard_basis", default=INDIA_BASIS)


def _t(text: str) -> str:
    """Wording for the site's period. India (15-minute) text comes back unchanged."""
    b = _BASIS.get()
    if b.code == "15m":
        return text
    return (text.replace("DAS 15-minute values", "15-minute values")      # may be built, not sent
            .replace("15-minute block", f"{b.long} value").replace("15 minutes", f"{b.minutes} minutes")
            .replace("15-minute", b.long).replace("15-min", b.short).replace("of the blocks", "of the values"))


def _tdf(df: pd.DataFrame) -> pd.DataFrame:
    """Same, for column names."""
    return df.rename(columns={c: _t(c) for c in df.columns if isinstance(c, str)})


def _standard_note() -> str:
    """' | Standard: EU ... (30-minute values; a day counts with ...)'; India adds nothing."""
    b = _BASIS.get()
    if b.code == "15m" and b.day_rule is None:
        return ""
    day = f"; a day counts with {b.day_rule.text}" if b.day_rule is not None else ""
    return f" | Standard: {b.standard} ({b.long} values{day})"


# ---- formatting -----------------------------------------------------------------------------

def _fmt(v, digits: int = 2) -> str:
    return "-" if v is None or pd.isna(v) else f"{float(v):,.{digits}f}"


def _fmt_time(ts) -> str:
    if ts is None or pd.isna(ts):          # NaT is a datetime too, so check isna first
        return "-"
    return ts.strftime("%d %b %Y %H:%M")


def _colour(status) -> str:
    if status is None or (not isinstance(status, str) and pd.isna(status)):
        return GREY
    return GREEN if status == WITHIN else RED


def _status_or_none(value, c) -> str:
    return value_status(value, c) or "No limit"


def _channel_title(c) -> str:
    return f"{c.station_id} - {c.parameter}"


def _limit_layers(c) -> list:
    layers = []
    for value, name in ((c.limit.max, "Limit (max)"), (c.limit.min, "Limit (min)")):
        if value is not None:
            layers.append(alt.Chart(pd.DataFrame({"y": [float(value)], "name": [f"{name} {value:g} {c.unit}"]}))
                          .mark_rule(color=RED, strokeDash=[6, 4], strokeWidth=1.8)
                          .encode(y="y:Q", tooltip=[alt.Tooltip("name:N", title="")]))
    return layers


# ---- charts -----------------------------------------------------------------------------------

def chart_daily(d: pd.DataFrame, c, period_avg) -> alt.Chart:
    """Daily 15-minute peak (bars, red when the peak breaks the limit) + daily average line,
    period average and limit lines, and a label on the highest peak."""
    data = d[d["valid_blocks"] > 0][["day", "daily_avg", "peak_value", "peak_at", "low_value", "low_at",
                                       "over_blocks", "valid_blocks", "status"]].copy()
    if data.empty:
        return alt.Chart(pd.DataFrame({"x": []})).mark_point().properties(title=_channel_title(c))
    if c.is_range:
        return _chart_daily_range(data, c, period_avg)
    data["day"] = pd.to_datetime(data["day"])
    data["peak_time"] = [_fmt_time(t) for t in data["peak_at"]]
    data["peak_status"] = [_status_or_none(v, c) for v in data["peak_value"]]
    data = data.drop(columns=["peak_at", "low_at"])
    x = alt.X("day:T", title=None, axis=alt.Axis(format="%d %b"))
    tooltip = [alt.Tooltip("day:T", title="Day", format="%d %b %Y"),
               alt.Tooltip("peak_value:Q", title=_t("Peak 15-min"), format=",.2f"),
               alt.Tooltip("peak_time:N", title="Peak at"),
               alt.Tooltip("daily_avg:Q", title="Daily average", format=",.2f"),
               alt.Tooltip("over_blocks:Q", title=_t("15-min values above limit")),
               alt.Tooltip("status:N", title="Day (daily average)")]
    bars = alt.Chart(data).mark_bar(opacity=0.85).encode(
        x=x, y=alt.Y("peak_value:Q", title=f"{c.parameter} ({c.unit})"),
        color=alt.Color("peak_status:N", title=_t("15-min peak"), scale=STATUS_SCALE), tooltip=tooltip)
    line = alt.Chart(data).mark_line(color=NAVY, point=alt.OverlayMarkDef(size=18, color=NAVY)).encode(
        x=x, y="daily_avg:Q", tooltip=tooltip)
    layers = [bars, line]
    if period_avg is not None:
        layers.append(alt.Chart(pd.DataFrame({"y": [period_avg], "n": [f"Period average {period_avg:,.2f}"]}))
                      .mark_rule(color=BLUE, strokeDash=[2, 3], strokeWidth=1.5)
                      .encode(y="y:Q", tooltip=[alt.Tooltip("n:N", title="")]))
    layers += _limit_layers(c)
    top = data.loc[data["peak_value"].idxmax()]
    layers.append(alt.Chart(pd.DataFrame({"day": [top["day"]], "y": [top["peak_value"]],
                                          "t": [f"Peak {top['peak_value']:,.1f} at {top['peak_time'][-5:]}"]}))
                  .mark_text(align="left", dx=6, dy=-8, fontSize=11, color="#333")
                  .encode(x="day:T", y="y:Q", text="t:N"))
    return alt.layer(*layers).properties(
        title=_t(f"{_channel_title(c)}: daily peak (bars) and daily average (line) of 15-minute values"),
        height=300)


def _chart_daily_range(data: pd.DataFrame, c, period_avg) -> alt.Chart:
    """Range limits (e.g. pH): a bar from the day's lowest to highest 15-minute value, red when
    either end is outside the range, plus the daily average line and both limit lines."""
    data["day"] = pd.to_datetime(data["day"])
    data["peak_time"] = [_fmt_time(t) for t in data["peak_at"]]
    data["low_time"] = [_fmt_time(t) for t in data["low_at"]]
    data["band_status"] = ["No limit" if not c.has_limit
                           else WITHIN if value_status(lo, c) == WITHIN and value_status(hi, c) == WITHIN
                           else "Outside range"
                           for lo, hi in zip(data["low_value"], data["peak_value"])]
    data = data.drop(columns=["peak_at", "low_at"])
    x = alt.X("day:T", title=None, axis=alt.Axis(format="%d %b"))
    tooltip = [alt.Tooltip("day:T", title="Day", format="%d %b %Y"),
               alt.Tooltip("low_value:Q", title=_t("Lowest 15-min"), format=",.2f"),
               alt.Tooltip("low_time:N", title="Lowest at"),
               alt.Tooltip("peak_value:Q", title=_t("Highest 15-min"), format=",.2f"),
               alt.Tooltip("peak_time:N", title="Highest at"),
               alt.Tooltip("daily_avg:Q", title="Daily average", format=",.2f"),
               alt.Tooltip("over_blocks:Q", title=_t("15-min values outside limit")),
               alt.Tooltip("status:N", title="Day (daily average)")]
    scale = alt.Scale(domain=[WITHIN, "Outside range", "No limit"], range=[GREEN, RED, GREY])
    band = alt.Chart(data).mark_bar(opacity=0.8, size=6).encode(
        x=x, y=alt.Y("low_value:Q", title=f"{c.parameter} ({c.unit})", scale=alt.Scale(zero=False)),
        y2="peak_value:Q", color=alt.Color("band_status:N", title=_t("Lowest-highest 15-min"), scale=scale),
        tooltip=tooltip)
    line = alt.Chart(data).mark_line(color=NAVY, point=alt.OverlayMarkDef(size=18, color=NAVY)).encode(
        x=x, y="daily_avg:Q", tooltip=tooltip)
    layers = [band, line]
    if period_avg is not None:
        layers.append(alt.Chart(pd.DataFrame({"y": [period_avg], "n": [f"Period average {period_avg:,.2f}"]}))
                      .mark_rule(color=BLUE, strokeDash=[2, 3], strokeWidth=1.5)
                      .encode(y="y:Q", tooltip=[alt.Tooltip("n:N", title="")]))
    layers += _limit_layers(c)
    return alt.layer(*layers).properties(
        title=_t(f"{_channel_title(c)}: daily lowest-highest (bars) and daily average (line) of 15-minute values"),
        height=300)


def chart_monthly(m: pd.DataFrame, c, worst: dict | None) -> alt.Chart:
    data = m[m["avg"].notna()].copy()
    data["Month"] = data["month"].dt.strftime("%b %Y")
    data["status"] = [_status_or_none(v, c) for v in data["avg"]]
    order = list(data["Month"])
    base = alt.Chart(data).encode(x=alt.X("Month:N", sort=order, title=None, axis=alt.Axis(labelAngle=-40)))
    bars = base.mark_bar(size=26).encode(
        y=alt.Y("avg:Q", title=f"Monthly average ({c.unit})"),
        color=alt.Color("status:N", title="", scale=STATUS_SCALE),
        tooltip=["Month:N", alt.Tooltip("avg:Q", title="Average", format=",.2f"),
                 alt.Tooltip("peak:Q", title="Peak", format=",.2f"), "over_blocks:Q", "days_exceeded:Q"])
    text = base.mark_text(dy=-6, fontSize=10).encode(y="avg:Q", text=alt.Text("avg:Q", format=",.1f"))
    title = f"{_channel_title(c)}: monthly average"
    if worst:
        title += f" (most polluted: {worst['label']})"
    return alt.layer(bars, text, *_limit_layers(c)).properties(title=title, height=280)


def chart_year_by_month(m: pd.DataFrame, c) -> alt.Chart:
    data = m[m["avg"].notna()].copy()
    data["FY"] = [fy_label(fy_start_year(t.date())) for t in data["month"]]
    data["Month"] = [MONTHS[t.month - 1] for t in data["month"]]
    bars = alt.Chart(data).mark_bar().encode(
        x=alt.X("Month:N", sort=FY_MONTHS, title=None),
        xOffset=alt.XOffset("FY:N"),
        y=alt.Y("avg:Q", title=f"Monthly average ({c.unit})"),
        color=alt.Color("FY:N", scale=alt.Scale(range=PALETTE)),
        tooltip=["FY:N", "Month:N", alt.Tooltip("avg:Q", title="Average", format=",.2f")])
    return alt.layer(bars, *_limit_layers(c)).properties(
        title=f"{_channel_title(c)}: monthly average, year by year (financial years)", height=280)


def chart_yearly(y: pd.DataFrame, c) -> alt.Chart:
    data = y[y["avg"].notna()].copy()
    data["status"] = [_status_or_none(v, c) for v in data["avg"]]
    data["label"] = [f"{a:,.1f}" + ("" if ch is None or pd.isna(ch) else f" ({ch:+.1f}%)")
                     for a, ch in zip(data["avg"], data["change_pct"])]
    base = alt.Chart(data).encode(x=alt.X("fy_label:N", title=None, sort=list(data["fy_label"])))
    bars = base.mark_bar(size=40).encode(
        y=alt.Y("avg:Q", title=f"Yearly average ({c.unit})"),
        color=alt.Color("status:N", title="", scale=STATUS_SCALE),
        tooltip=["fy_label:N", alt.Tooltip("avg:Q", format=",.2f"), alt.Tooltip("change_pct:Q", title="Change %")])
    text = base.mark_text(dy=-6, fontSize=10).encode(y="avg:Q", text="label:N")
    return alt.layer(bars, text, *_limit_layers(c)).properties(
        title=f"{_channel_title(c)}: yearly average (change against previous year)", height=280)


def chart_over_per_month(m: pd.DataFrame, c) -> alt.Chart:
    data = m.copy()
    data["Month"] = data["month"].dt.strftime("%b %Y")
    data["over_blocks"] = data["over_blocks"].fillna(0).astype(int)
    order = list(data["Month"])
    base = alt.Chart(data).encode(x=alt.X("Month:N", sort=order, title=None, axis=alt.Axis(labelAngle=-40)))
    bars = base.mark_bar(color=RED, size=26).encode(
        y=alt.Y("over_blocks:Q", title=_t("15-min values above limit")),
        tooltip=["Month:N", "over_blocks:Q", alt.Tooltip("days_exceeded:Q", title="Exceedance days")])
    text = base.mark_text(dy=-6, fontSize=10).encode(y="over_blocks:Q", text="over_blocks:Q")
    return alt.layer(bars, text).properties(
        title=_t(f"{_channel_title(c)}: 15-minute values above limit per month"), height=240)


def fy_bars(df: pd.DataFrame, value_col: str, title: str, fmt: str = ",.2f") -> alt.Chart:
    """Two horizontal bars (this FY vs previous FY), like an annual sustainability summary.

    Each row gets a fixed height (alt.Step) so the two years never overlap, whatever the
    container size; the x scale leaves room on the right for the value labels.
    """
    data = df.copy()
    data[value_col] = pd.to_numeric(data[value_col], errors="coerce")
    top = float(data[value_col].max()) if data[value_col].notna().any() else 0.0
    order = list(data["FY"])
    y = alt.Y("FY:N", sort=order, title=None,
              axis=alt.Axis(labelLimit=180, labelPadding=8, ticks=False, domain=False, labelFontSize=12))
    x = alt.X(f"{value_col}:Q", title=None, axis=None,
              scale=alt.Scale(domain=[0, top * 1.25 if top > 0 else 1], nice=False))
    base = alt.Chart(data).encode(y=y, x=x)
    bars = base.mark_bar(height=18, cornerRadiusEnd=2).encode(
        color=alt.Color("FY:N", legend=None, sort=order, scale=alt.Scale(range=["#2f8f86", "#a7b8ba"])),
        tooltip=["FY:N", alt.Tooltip(f"{value_col}:Q", format=fmt)])
    text = base.mark_text(align="left", baseline="middle", dx=6, fontSize=12, fontWeight="bold",
                          color="#8fa3a5").encode(text=alt.Text(f"{value_col}:Q", format=fmt))
    return (bars + text).properties(title=alt.TitleParams(title, anchor="start", fontSize=14),
                                    height=alt.Step(34), view=alt.ViewBackground(stroke=None))


# ---- data loading (cached) ---------------------------------------------------------------------

def _site_and_channels(key: str):
    site_paths = list_site_paths()
    if not site_paths:
        st.info("No site files found in config/sites. Create one in Factory Onboarding first.")
        return None
    choice = st.selectbox("Site", site_paths, format_func=site_label, key=f"{key}_site")
    path = resolve_site_path(choice)
    profile = load_site_profile(path)
    limits = site_channel_limits(path, profile=profile)
    profile = reported_profile(profile, limits)
    return profile, dashboard_channels(profile, limits)


def _signature(channels) -> tuple:
    return tuple((c.station_id, c.parameter, c.unit, c.limit.min, c.limit.max, c.limit.min_inclusive,
                  c.limit.max_inclusive, c.flow_parameter, c.mass_factor) for c in channels)


@st.cache_data(ttl=60, show_spinner="Reading values...")
def _cached_raw(db_dsn: str, site_id: str, timezone: str, signature: tuple, start_day: date, end_day: date,
                _channels: list, basis_key: tuple = (), _basis=None) -> pd.DataFrame:
    return fetch_daily(db_dsn, site_id, timezone, _channels, start_day, end_day, _basis)


def _load_daily(profile, channels, start_day, end_day, db_dsn):
    basis = _BASIS.get()
    key = (basis.code, basis.table, basis.extra, str(basis.day_rule))   # cache per period and rule
    raw = _cached_raw(db_dsn, profile.site_id, profile.timezone, _signature(channels),
                      start_day, end_day, channels, key, basis)
    return daily_table(raw, channels, start_day, end_day, profile.timezone, basis=basis)


# ---- period report tab -----------------------------------------------------------------------

def _period_picker(today: date):
    years = list(range(today.year, today.year - 6, -1))
    c1, c2, c3, c4 = st.columns(4)
    fy = c1.selectbox("From year", years, key="dash_p_fy")
    fm = c2.selectbox("From month", list(range(1, 13)), index=today.month - 1,
                      format_func=lambda m: MONTHS[m - 1], key="dash_p_fm")
    ty = c3.selectbox("To year", years, key="dash_p_ty")
    tm = c4.selectbox("To month", list(range(1, 13)), index=today.month - 1,
                      format_func=lambda m: MONTHS[m - 1], key="dash_p_tm")
    return (fy, fm), (ty, tm)


def _headline_cards(summary: pd.DataFrame, channels) -> None:
    ranged = {(c.station_id, c.parameter) for c in channels if c.is_range}
    rows = summary[~summary["is_flow"]].to_dict("records")
    for start in range(0, len(rows), 3):
        cols = st.columns(3)
        for col, r in zip(cols, rows[start:start + 3]):
            colour = _colour(r["Average status"])
            status = r["Average status"] or "no limit in catalogue"
            is_range = (r["Station"], r["Parameter"]) in ranged
            word = "outside" if is_range else "above"
            share = ("-" if r["15-min values above limit"] is None or pd.isna(r["15-min values above limit"])
                     else f"{int(r['15-min values above limit'])} of {r['Valid 15-min values']} "
                          f"({_fmt(r['Share above limit %'], 1)}% of time)")
            low = (f"<small>lowest <b style='color:{_colour(r['Lowest status'])}'>{_fmt(r['Lowest'])}</b> "
                   f"at {_fmt_time(r['Lowest time'])}</small>  \n" if is_range else "")
            high = "highest" if is_range else "peak"
            with col.container(border=True):
                st.markdown(
                    f"**{r['Station']} - {r['Parameter']}** &nbsp; <small>limit {r['Limit']}</small>  \n"
                    f"<span style='color:{colour};font-size:1.9rem;font-weight:600'>"
                    f"{_fmt(r['Period average'])} {r['Unit']}</span>  \n"
                    f"<span style='color:{colour}'>period average: {status.lower()}</span>  \n"
                    f"{low}<small>{high} <b style='color:{_colour(r['Peak status'])}'>{_fmt(r['Peak'])}</b> "
                    f"at {_fmt_time(r['Peak time'])}</small>  \n"
                    f"<small>{_t('15-min')} values {word} limit: {share}</small>  \n"
                    f"<small>exceedance days (daily average): {r['Days exceeded']}</small>",
                    unsafe_allow_html=True)


STATUS_COLS = {"Period average": "Average status", "Peak": "Peak status", "Lowest": "Lowest status"}


def _summary_view(summary: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(table shown, the status of each coloured value). The status columns are kept apart: the
    Streamlit table does not honour hidden Styler columns."""
    s = summary[~summary["is_flow"]].copy()
    s["Peak time"] = [_fmt_time(t) for t in s["Peak time"]]
    s["Lowest time"] = [_fmt_time(t) for t in s["Lowest time"]]
    # The lowest value only matters for a lower limit (min / range); the peak colour only for an
    # upper limit (max / range). A parameter with no limit keeps both values, uncoloured.
    lower = s["has_lower"].astype(bool) if "has_lower" in s else pd.Series(True, index=s.index)
    upper = s["has_upper"].astype(bool) if "has_upper" in s else pd.Series(True, index=s.index)
    no_upper_but_lower = lower & ~upper
    upper_only = upper & ~lower
    s["Lowest"] = s["Lowest"].astype(object)
    s.loc[upper_only, ["Lowest", "Lowest time", "Lowest status"]] = None
    s.loc[no_upper_but_lower, "Peak status"] = None
    cols = ["Station", "Parameter", "Unit", "Limit", "Period average", "Lowest", "Lowest time", "Peak",
            "Peak time", "Days normal", "Days exceeded", "Days no valid data", "15-min values above limit",
            "Share above limit %"]
    if not lower.any():                          # no lower limit on this page: lowest adds nothing
        cols.remove("Lowest")
        cols.remove("Lowest time")
    elif s["Lowest status"].isna().all():
        cols.remove("Lowest time")
    if _BASIS.get().day_rule is not None and "Days not valid" in s:   # the standard has a day rule
        cols.insert(cols.index("Days no valid data") + 1, "Days not valid")
    view = s[cols].reset_index(drop=True)
    view = _tdf(view.rename(columns={"15-min values above limit": "15-min values outside limit",
                                     "Share above limit %": "Share outside limit %"}))
    statuses = s[list(STATUS_COLS.values())].reset_index(drop=True)
    return view, statuses


def _styled_summary(summary: pd.DataFrame):
    view, statuses = _summary_view(summary)

    def colour_row(row):
        out = [""] * len(row)
        for col, status_col in STATUS_COLS.items():
            status = statuses.at[row.name, status_col]
            if col in row.index and isinstance(status, str) and status:
                out[list(row.index).index(col)] = f"color: {_colour(status)}; font-weight: 600"
        return out

    return view.style.apply(colour_row, axis=1).format({"Period average": "{:,.3f}", "Lowest": "{:,.3f}", "Peak": "{:,.3f}",
                          _t("15-min values outside limit"): "{:,.0f}", "Share outside limit %": "{:.1f}"},
                         na_rep="-")


def _hour_only(profile) -> bool:
    """Set the site's period for this page run (its monitoring standard's compliance period).
    True, with a note, when the DAS cannot give that period (e.g. an EU site with a 1-hour DAS)."""
    basis, reason = dashboard_basis(profile)
    if basis is None:
        st.info(reason)
        return True
    _BASIS.set(basis)
    return False


def render_period(profile, channels, db_dsn: str, medium: str = MEDIUM_AIR) -> None:
    if _hour_only(profile):
        return
    today = datetime.now(ZoneInfo(profile.timezone)).date()
    (fy, fm), (ty, tm) = _period_picker(today)
    start_day, _ = month_bounds(fy, fm)
    _, end_day = month_bounds(ty, tm)
    if start_day > end_day:
        st.warning("'From' must be the same month as 'To' or earlier.")
        return
    if start_day > today:
        st.info("This period has not started yet.")
        return
    end_day = min(end_day, today)
    try:
        daily = _load_daily(profile, channels, start_day, end_day, db_dsn)
    except Exception as exc:
        st.error(f"Could not read database: {exc}")
        return
    if daily.empty or int(daily["blocks"].sum()) == 0:
        st.info(_t(f"No 15-minute values stored for {MEDIUM_LABEL[medium]} between {start_day} and {end_day}."))
        return

    words = WORDS[medium]
    mass_label, mass_unit, _ = MASS_DISPLAY[medium]
    mass_col = f"{mass_label} ({mass_unit})"
    n_months = (ty - fy) * 12 + tm - fm + 1
    multi_month = n_months > 1
    multi_year = fy_start_year(start_day) != fy_start_year(end_day)
    period = (f"{MONTHS[fm - 1]} {fy}" if n_months == 1 else f"{MONTHS[fm - 1]} {fy} - {MONTHS[tm - 1]} {ty}")
    summary = period_summary(daily, channels)
    pollutants = [c for c in channels if not c.is_flow]
    monthly = monthly_table(daily)
    yearly = yearly_table(daily)

    st.header(f"{words['what']}: {period}")
    st.caption(_t(f"{MEDIUM_LABEL[medium]} | {start_day} to {end_day} | DAS 15-minute values, valid (U) only, "
                  f"{profile.timezone} | green = within the catalogue limit, red = outside it | exceedance day = "
                  "daily average outside the limit") + _standard_note())
    _headline_cards(summary, channels)

    st.subheader("1. Summary by parameter")
    st.dataframe(_styled_summary(summary), width="stretch", hide_index=True)

    if multi_year:
        st.subheader("2. Year-wise comparison (financial years)")
        y = yearly[~yearly["parameter"].isin([c.parameter for c in channels if c.is_flow])]
        st.dataframe(pd.DataFrame({
            "Financial year": y["fy_label"], "Station": y["station_id"], "Parameter": y["parameter"],
            "Average": y["avg"].round(3), "Change vs previous year %": y["change_pct"],
            "Peak": y["peak"].round(3), _t("15-min values above limit"): y["over_blocks"],
            "Exceedance days": y["days_exceeded"], mass_col: _mass(y["tonnes"], medium)}),
            width="stretch", hide_index=True)

    if multi_month:
        st.subheader(("3" if multi_year else "2") + ". Month-wise comparison")
        mm = monthly[~monthly["parameter"].isin([c.parameter for c in channels if c.is_flow])]
        st.dataframe(pd.DataFrame({
            "Month": mm["month"].dt.strftime("%b %Y"), "Station": mm["station_id"], "Parameter": mm["parameter"],
            "Average": mm["avg"].round(3), "Peak": mm["peak"].round(3),
            _t("15-min values above limit"): mm["over_blocks"], "Exceedance days": mm["days_exceeded"],
            mass_col: _mass(mm["tonnes"], medium)}), width="stretch", hide_index=True)

    st.subheader("Graphs")
    tabs = st.tabs([_channel_title(c) for c in channels])
    for tab, c in zip(tabs, channels):
        with tab:
            d = daily[(daily["station_id"] == c.station_id) & (daily["parameter"] == c.parameter)]
            avg = summary[(summary["Station"] == c.station_id) & (summary["Parameter"] == c.parameter)][
                "Period average"].iloc[0]
            st.altair_chart(chart_daily(d, c, None if avg is None or pd.isna(avg) else float(avg)),
                            width="stretch")
            m = monthly[(monthly["station_id"] == c.station_id) & (monthly["parameter"] == c.parameter)]
            if multi_month:
                st.altair_chart(chart_monthly(m, c, most_polluted(daily, c, "month")), width="stretch")
            if multi_year:
                y = yearly[(yearly["station_id"] == c.station_id) & (yearly["parameter"] == c.parameter)]
                st.altair_chart(chart_year_by_month(m, c), width="stretch")
                st.altair_chart(chart_yearly(y, c), width="stretch")
            if multi_month and c.has_limit:
                st.altair_chart(chart_over_per_month(m, c), width="stretch")
            st.caption(f"Limit: {c.limit.limit_text or 'none in catalogue'}")

    st.subheader("Where the high values are")
    for c in pollutants:
        st.markdown(f"**{_channel_title(c)}**")
        worst = most_polluted(daily, c, "month" if multi_month else "day")
        if worst:
            what = "month" if multi_month else "date"
            st.write(f"{words['worst']} {what} (highest average): **{worst['label']}**, average "
                     f"{_fmt(worst['avg'])} {c.unit}, peak {_fmt(worst['peak'])} {c.unit} at "
                     f"{_fmt_time(worst['peak_at'])}.")
        if c.is_range:
            left, right = st.columns(2)
            left.caption(_t("Highest daily 15-minute values"))
            left.dataframe(_tdf(top_days(daily, c)), width="stretch", hide_index=True)
            right.caption(_t("Lowest daily 15-minute values"))
            right.dataframe(_tdf(low_days(daily, c)), width="stretch", hide_index=True)
        else:
            st.caption(_t("Highest daily 15-minute peaks"))
            st.dataframe(_tdf(top_days(daily, c)), width="stretch", hide_index=True)

    st.subheader("Data capture (monitor reliability)")
    st.caption(_t("Valid 15-minute values as a % of the blocks in the period, excluding calibration (C/Z) and "
                  "maintenance (M) time. No target is applied."))
    st.dataframe(_tdf(summary[["Station", "Parameter", "Valid 15-min values", "Data capture %"]]),
                 width="stretch", hide_index=True)

    _mass_section(summary, medium)

    with st.expander("Daily values"):
        show = daily[["day", "station_id", "parameter", "unit", "daily_avg", "daily_min", "daily_max",
                      "peak_at", "valid_blocks", "over_blocks", "calibration_blocks", "maintenance_blocks",
                      "fault_blocks", "status", "tonnes", "volume_m3"]].copy()
        show["peak_at"] = [_fmt_time(t) for t in show["peak_at"]]
        show["tonnes"] = _mass(show["tonnes"], medium)
        show = show.rename(columns={"tonnes": mass_col})
        if medium == MEDIUM_AIR:
            show = show.drop(columns=["volume_m3"])
        show["daily_avg"] = show["daily_avg"].map(lambda v: None if v is None or pd.isna(v) else round(v, 3))
        st.dataframe(show, width="stretch", hide_index=True)


def _mass(tonnes: pd.Series, medium: str) -> pd.Series:
    """Tonnes -> the medium's mass unit (t for air, kg for effluent), rounded."""
    return (pd.to_numeric(tonnes, errors="coerce") * MASS_DISPLAY[medium][2]).round(3)


def _mass_section(summary: pd.DataFrame, medium: str) -> None:
    label, unit, _ = MASS_DISPLAY[medium]
    if medium == MEDIUM_WATER:
        st.subheader("Effluent discharged and pollution load")
        volume = plant_volume(summary)
        if volume is None:
            st.info("No effluent flow meter mapped at the ETP outlet, so the volume discharged and the "
                    "pollution load (kg) are not calculated. Map a FLOW channel in onboarding Step 7.")
        else:
            flows = summary[summary["is_flow"]]
            st.metric(_t("Effluent discharged (valid 15-minute flow values)"), f"{volume:,.0f} m3")
            st.caption(_t("Sum of flow x 15 minutes over valid flow values only; data capture of the flow "
                          "meter: ") + ", ".join(f"{r['Station']} {_fmt(r['Data capture %'], 1)}%"
                                             for r in flows.to_dict("records")))
        st.caption(_t(f"{label} = concentration x flow for each 15-minute block where both are valid "
                      "(1 mg/L x 1 m3 = 1 g). pH and other non-concentration parameters have no load."))
    else:
        st.subheader("Mass emissions (tonnes)")
        st.caption(_t("Concentration x flow for each 15-minute block where both are valid. "
                      "Not calculated where the station has no flow channel or the units cannot be converted."))
    view = summary[~summary["is_flow"]][["Station", "Parameter", "Mass", "Mass coverage %"]]
    st.dataframe(view.rename(columns={"Mass": f"{label} ({unit})"}), width="stretch", hide_index=True)


# ---- year-on-year tab ----------------------------------------------------------------------

def render_yoy(profile, channels, db_dsn: str, medium: str = MEDIUM_AIR) -> None:
    if _hour_only(profile):
        return
    today = datetime.now(ZoneInfo(profile.timezone)).date()
    current_fy = fy_start_year(today)
    fy = st.selectbox("Financial year (April-March)", list(range(current_fy, current_fy - 6, -1)),
                      format_func=fy_label, key="dash_y_fy")
    cur_start, cur_end = fy_bounds(fy)
    prev_start, prev_end = fy_bounds(fy - 1)
    cur_end = min(cur_end, today)
    cur_label, prev_label = fy_label(fy), fy_label(fy - 1)
    try:
        daily = _load_daily(profile, channels, prev_start, cur_end, db_dsn)
    except Exception as exc:
        st.error(f"Could not read database: {exc}")
        return
    if daily.empty or int(daily["blocks"].sum()) == 0:
        st.info(_t(f"No 15-minute values stored for {MEDIUM_LABEL[medium]} in {prev_label} or {cur_label}."))
        return
    in_cur = (pd.to_datetime(daily["day"]) >= pd.Timestamp(cur_start))
    cur_sum = period_summary(daily[in_cur], channels)
    prev_sum = period_summary(daily[~in_cur], channels)
    partial = " (so far)" if fy == current_fy else ""
    st.caption(f"{cur_label}{partial}: {cur_start} to {cur_end} | {prev_label}: {prev_start} to {prev_end}"
               + _standard_note())

    label, unit, _ = MASS_DISPLAY[medium]
    if medium == MEDIUM_WATER:
        st.subheader("Effluent discharged (m3)")
        cur_v, prev_v = plant_volume(cur_sum), plant_volume(prev_sum)
        if cur_v is None and prev_v is None:
            st.info("No effluent flow meter mapped at the ETP outlet, so volume and pollution load are not "
                    "calculated. Quality comparisons are shown below.")
        else:
            df = pd.DataFrame({"FY": [cur_label + partial, prev_label], "Volume": [cur_v, prev_v]})
            st.altair_chart(fy_bars(df, "Volume", "Effluent discharged (m3)", ",.0f"), width="stretch")

    st.subheader("Absolute emissions (tonnes)" if medium == MEDIUM_AIR else f"{label} ({unit})")
    cur_t, prev_t = plant_mass(cur_sum), plant_mass(prev_sum)
    params = sorted(set(cur_t["Parameter"]) | set(prev_t["Parameter"]))
    if not params:
        st.info(f"{label} needs a monitored flow channel at the station (map a FLOW channel in onboarding "
                "Step 7). Concentration and exceedance comparisons are shown below.")
    else:
        cols = st.columns(min(3, len(params)))
        for i, p in enumerate(params):
            df = pd.DataFrame({"FY": [cur_label + partial, prev_label], "Mass": [
                float(cur_t.loc[cur_t["Parameter"] == p, "Mass"].sum()),
                float(prev_t.loc[prev_t["Parameter"] == p, "Mass"].sum())]})
            title = f"{p} - absolute emissions (t)" if medium == MEDIUM_AIR else f"{p} - load ({unit})"
            with cols[i % len(cols)]:
                st.altair_chart(fy_bars(df, "Mass", title), width="stretch")

    st.subheader(WORDS[medium]["avg"])
    pollutants = [c for c in channels if not c.is_flow]
    cols = st.columns(min(3, max(1, len(pollutants))))
    for i, c in enumerate(pollutants):
        sel = lambda s: s[(s["Station"] == c.station_id) & (s["Parameter"] == c.parameter)]["Period average"]
        a, b = sel(cur_sum), sel(prev_sum)
        df = pd.DataFrame({"FY": [cur_label + partial, prev_label],
                           "Average": [a.iloc[0] if not a.empty else None, b.iloc[0] if not b.empty else None]})
        with cols[i % len(cols)]:
            st.altair_chart(fy_bars(df, "Average", f"{_channel_title(c)} ({c.unit})", ",.2f"),
                            width="stretch")

    st.subheader("Comparison table")
    st.dataframe(yoy_table(cur_sum[~cur_sum["is_flow"]], prev_sum[~prev_sum["is_flow"]], cur_label, prev_label),
                 width="stretch", hide_index=True)


# ---- page -------------------------------------------------------------------------------------

def page_dashboard() -> None:
    st.caption("Period report and year-on-year comparison from the values of each site's compliance "
               "period (its monitoring standard). "
               "Limits come from the regulatory catalogue. Air (stack) and water (effluent) are "
               "reported separately.")
    picked = _site_and_channels("dash")
    if picked is None:
        return
    profile, channels = picked
    present = media(channels)
    if not present:
        st.info("This site has no channels.")
        return
    if len(present) > 1:
        medium = st.radio("Show", present, format_func=MEDIUM_LABEL.get, horizontal=True, key="dash_medium")
    else:
        medium = present[0]
        st.caption(f"This site monitors {MEDIUM_LABEL[medium].lower()} only.")
    channels = of_medium(channels, medium)
    with st.expander("Database"):
        db_dsn = st.text_input("PostgreSQL DSN", value=Settings().db_dsn, key="dash_dsn")
    tab_p, tab_y = st.tabs(["Period report", "Year-on-year"])
    with tab_p:
        render_period(profile, channels, db_dsn, medium)
    with tab_y:
        render_yoy(profile, channels, db_dsn, medium)


def main() -> None:
    st.set_page_config(page_title="OCEMS Environmental Dashboard", layout="wide")
    st.title("Environmental Dashboard")
    page_dashboard()


if __name__ == "__main__":
    main()
