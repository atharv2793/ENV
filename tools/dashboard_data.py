"""Data for the environmental dashboard: period report and year-on-year comparison.

Built from the values of the site's compliance period (its monitoring standard,
common/standards.py): India 15-minute values in das_block_values (the official values; the
gateway never re-averages them), EU 30-minute values, US / China 1-hour values. Below,
"15-minute" stands for that period (Basis); India keeps exactly its earlier queries and rules. Limits come only from regulatory.limits (the regulatory
catalogue). Nothing is estimated:

* A day's average uses valid (U) 15-minute values only. A day with none is "No valid data".
* A day is an exceedance when its average breaks the catalogue limit.
* Mass is calculated only for a station that has exactly one monitored flow channel,
  from 15-minute blocks where both the concentration and the flow are valid, and only for
  the unit pairs listed in _CONC / _FLOW below. Otherwise the dashboard says why not.
* Air (STACK stations) and water (EFFLUENT stations) are reported separately, never mixed:
  air mass in tonnes, effluent pollution load in kg, and for effluent the volume
  discharged (m3) from the flow meter's valid 15-minute values.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from regulatory.limits import ChannelLimit, is_exceedance

BLOCK = timedelta(minutes=15)
BLOCK_HOURS = 0.25
BLOCKS_PER_DAY = 96
FLOW_PARAMETERS = {"FLOW"}

STATUS_NORMAL = "Normal"
STATUS_EXCEEDANCE = "Exceedance"
STATUS_NO_DATA = "No valid data"
STATUS_NO_LIMIT = "No limit"
STATUS_DAY_NOT_VALID = "Day not valid"     # the standard's day rule is not met (e.g. EU: > 5 of 48 missing)

MEDIUM_AIR = "Air"
MEDIUM_WATER = "Water"
# Mass shown per medium: (label, unit, multiplier from tonnes).
MASS_DISPLAY = {MEDIUM_AIR: ("Mass emitted", "t", 1.0), MEDIUM_WATER: ("Pollution load", "kg", 1000.0)}


def medium_of(station_type: str) -> str:
    return MEDIUM_WATER if str(station_type or "").strip().upper() == "EFFLUENT" else MEDIUM_AIR

# ---- mass emission units ---------------------------------------------------------------
# Concentration -> kg per m3 of gas/water, and the volume basis it refers to.
_CONC = {
    "mg/nm3": ("normal", 1e-6),
    "mg/m3": ("actual", 1e-6),
    "mg/l": ("liquid", 1e-3),      # 1 mg/L = 1 g/m3
}
# Flow -> m3 per hour, and the volume basis.
_FLOW = {
    "nm3/h": ("normal", 1.0), "nm3/hr": ("normal", 1.0), "nm3/s": ("normal", 3600.0),
    "m3/h": ("actual", 1.0), "m3/hr": ("actual", 1.0), "m3/s": ("actual", 3600.0),
    "m3/d": ("actual", 1 / 24), "m3/day": ("actual", 1 / 24),
    "kld": ("actual", 1 / 24), "mld": ("actual", 1000 / 24),
}


def _unit_key(unit: str) -> str:
    return str(unit or "").strip().lower().replace(" ", "").replace("³", "3")


def mass_factor(conc_unit: str, flow_unit: str) -> tuple[float | None, str]:
    """kg/h per (concentration x flow), or (None, reason) when the pair is not supported."""
    conc, flow = _CONC.get(_unit_key(conc_unit)), _FLOW.get(_unit_key(flow_unit))
    if conc is None:
        return None, f"concentration unit '{conc_unit}' cannot be converted to a mass"
    if flow is None:
        return None, f"flow unit '{flow_unit}' is not supported"
    conc_basis, kg_per_m3 = conc
    flow_basis, m3_per_h = flow
    if conc_basis == "liquid":
        if flow_basis == "normal":
            return None, f"liquid concentration '{conc_unit}' with gas flow '{flow_unit}'"
    elif conc_basis != flow_basis:
        return None, (f"'{conc_unit}' and '{flow_unit}' use different volume bases "
                      "(normal vs actual m3); not converted")
    return kg_per_m3 * m3_per_h, ""


def volume_factor(flow_unit: str) -> float | None:
    """m3 per hour per unit of an effluent (actual volume) flow reading, or None."""
    flow = _FLOW.get(_unit_key(flow_unit))
    return flow[1] if flow is not None and flow[0] == "actual" else None


# ---- financial year ---------------------------------------------------------------------

def fy_start_year(day: date) -> int:
    """Indian financial year (April-March) that contains `day`."""
    return day.year if day.month >= 4 else day.year - 1


def fy_bounds(start_year: int) -> tuple[date, date]:
    return date(start_year, 4, 1), date(start_year + 1, 3, 31)


def fy_label(start_year: int) -> str:
    return f"FY {start_year}-{(start_year + 1) % 100:02d}"


def month_bounds(year: int, month: int) -> tuple[date, date]:
    first = date(year, month, 1)
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


# ---- channels ---------------------------------------------------------------------------

@dataclass
class DashChannel:
    station_id: str
    station_type: str
    parameter: str
    unit: str
    limit: ChannelLimit = field(default_factory=ChannelLimit)
    is_flow: bool = False
    flow_parameter: str = ""        # flow channel used for mass (same station), if any
    flow_unit: str = ""
    mass_note: str = ""             # why tonnes are not available ("" = available)
    mass_factor: float | None = None
    volume_factor: float | None = None   # effluent flow channels: m3/h per unit

    @property
    def has_limit(self) -> bool:
        return self.limit.min is not None or self.limit.max is not None

    @property
    def medium(self) -> str:
        return medium_of(self.station_type)

    @property
    def is_range(self) -> bool:
        return self.limit.min is not None


def media(channels: list[DashChannel]) -> list[str]:
    """Media present at the site, air first."""
    return [m for m in (MEDIUM_AIR, MEDIUM_WATER) if any(c.medium == m for c in channels)]


def of_medium(channels: list[DashChannel], medium: str) -> list[DashChannel]:
    return [c for c in channels if c.medium == medium]


def dashboard_channels(profile, limits: dict) -> list[DashChannel]:
    """One entry per site channel, with its catalogue limit and mass-emission pairing."""
    chans = [DashChannel(ch.station_id, ch.station_type, ch.parameter, ch.unit,
                         limits.get((ch.station_id, ch.parameter)) or ChannelLimit(),
                         is_flow=_is_flow(ch))
             for ch in profile.channels]
    for c in chans:
        if c.is_flow:
            if c.medium == MEDIUM_WATER:
                c.volume_factor = volume_factor(c.unit)
            continue
        flows = [f for f in chans if f.is_flow and f.station_id == c.station_id]
        if not flows:
            c.mass_note = "no flow monitored at this station"
        elif len(flows) > 1:
            c.mass_note = "several flow channels at this station; not combined automatically"
        else:
            factor, reason = mass_factor(c.unit, flows[0].unit)
            c.flow_parameter, c.flow_unit = flows[0].parameter, flows[0].unit
            c.mass_factor, c.mass_note = factor, reason
    return chans


def reported_profile(profile, limits: dict):
    """The site profile without the channels unticked in onboarding Step 6 ("not monitored").

    Flow channels are always kept: mass emissions and effluent load are calculated from them.
    Older sites (no Step 6 ticks) keep every channel.
    """
    from dataclasses import replace
    keep = tuple(ch for ch in profile.channels
                 if _is_flow(ch) or getattr(limits.get((ch.station_id, ch.parameter)), "monitored", True))
    return profile if len(keep) == len(profile.channels) else replace(profile, channels=keep)


def _is_flow(ch) -> bool:
    return any(str(x or "").strip().upper() in FLOW_PARAMETERS for x in (ch.parameter, ch.pollutant))


# ---- basis: the period the dashboard is built from ----------------------------------------

@dataclass(frozen=True)
class Basis:
    code: str                 # 15m / 30m / 1h
    minutes: int
    short: str                # "15-min"
    long: str                 # "15-minute"
    table: str
    ts: str
    extra: str = ""           # extra WHERE, with {a} for the table alias
    day_rule: object = None   # common.standards.Rule (None / any: every valid value counts)
    standard: str = "India (CPCB)"

    def where(self, alias: str) -> str:
        return self.extra.format(a=alias) if self.extra else ""

    @property
    def per_day(self) -> int:
        return 1440 // self.minutes


INDIA_BASIS = Basis("15m", 15, "15-min", "15-minute", "das_block_values", "block_start")


def dashboard_basis(profile):
    """(Basis, None) for the site's standard, or (None, reason) when its DAS cannot give the
    standard's compliance period (e.g. an EU site whose DAS sends only 1-hour values)."""
    from common.device_profile import das_period_minutes
    from common.periods import period_code, period_label, report_available
    from common.standards import site_standard

    std = site_standard(profile)
    das = das_period_minutes(profile)
    code = std.compliance_period
    if not report_available(code, das):
        return None, (f"Not available: {std.name} judges values on {period_label(code)} periods, and this "
                      f"site's DAS sends {period_label(period_code(das))} values, so they cannot be made. "
                      "See the Readings tab for the periods this DAS allows.")
    rule = std.day if std.day.kind != "any" else None
    if code == "15m":
        return Basis("15m", 15, "15-min", "15-minute", "das_block_values", "block_start", "",
                     rule, std.name), None
    if code == "30m":
        if das == 30:
            return Basis("30m", 30, "30-min", "30-minute", "das_period_values", "period_start",
                         "AND {a}.period_minutes = 30", rule, std.name), None
        return Basis("30m", 30, "30-min", "30-minute", "period_values", "period_start",
                     "AND {a}.period_code = '30m'", rule, std.name), None
    return Basis("1h", 60, "1-hour", "1-hour", "hourly_values", "hour_start", "", rule, std.name), None


# ---- database ---------------------------------------------------------------------------

# Limits are numbers from the regulatory catalogue, passed as query parameters (no formulas).
DAILY_SQL = """
WITH lim AS (
    SELECT * FROM unnest(%(l_station)s::text[], %(l_param)s::text[], %(l_lo)s::float8[],
                         %(l_hi)s::float8[], %(l_lo_inc)s::bool[], %(l_hi_inc)s::bool[])
             AS l(station_id, parameter_code, lo, hi, lo_inc, hi_inc)
)
SELECT (b.{ts} AT TIME ZONE %(tz)s)::date                     AS day,
       b.station_id, b.parameter_code,
       COUNT(*)                                                       AS blocks,
       COUNT(*) FILTER (WHERE b.status_code = 'U')                    AS valid_blocks,
       COUNT(*) FILTER (WHERE b.status_code IN ('C', 'Z'))            AS calibration_blocks,
       COUNT(*) FILTER (WHERE b.status_code = 'M')                    AS maintenance_blocks,
       COUNT(*) FILTER (WHERE b.status_code IN ('F', 'D'))            AS fault_blocks,
       SUM(b.value) FILTER (WHERE b.status_code = 'U')                AS value_sum,
       MIN(b.value) FILTER (WHERE b.status_code = 'U')                AS value_min,
       MAX(b.value) FILTER (WHERE b.status_code = 'U')                AS value_max,
       COUNT(*) FILTER (WHERE b.status_code = 'U' AND (
             (l.hi IS NOT NULL AND (b.value > l.hi OR (NOT l.hi_inc AND b.value = l.hi)))
          OR (l.lo IS NOT NULL AND (b.value < l.lo OR (NOT l.lo_inc AND b.value = l.lo)))
       ))                                                             AS over_blocks
FROM {table} b
LEFT JOIN lim l ON l.station_id = b.station_id AND l.parameter_code = b.parameter_code
WHERE b.site_id = %(site_id)s AND b.{ts} >= %(start)s AND b.{ts} < %(end)s{extra_b}
GROUP BY 1, 2, 3
"""

# Highest valid value of each day, with the time it occurred.
PEAK_SQL = """
SELECT DISTINCT ON (1, 2, 3)
       ({ts} AT TIME ZONE %(tz)s)::date AS day, station_id, parameter_code,
       value AS peak_value, {ts} AS peak_at
FROM {table}
WHERE site_id = %(site_id)s AND {ts} >= %(start)s AND {ts} < %(end)s{extra_x}
  AND status_code = 'U' AND value IS NOT NULL
ORDER BY 1, 2, 3, value DESC, {ts}
"""

# Lowest valid value of each day, with the time (matters for range limits such as pH).
LOW_SQL = """
SELECT DISTINCT ON (1, 2, 3)
       ({ts} AT TIME ZONE %(tz)s)::date AS day, station_id, parameter_code,
       value AS low_value, {ts} AS low_at
FROM {table}
WHERE site_id = %(site_id)s AND {ts} >= %(start)s AND {ts} < %(end)s{extra_x}
  AND status_code = 'U' AND value IS NOT NULL
ORDER BY 1, 2, 3, value ASC, {ts}
"""

MASS_SQL = """
SELECT (c.{ts} AT TIME ZONE %(tz)s)::date AS day,
       c.station_id, c.parameter_code,
       SUM(c.value * f.value)                    AS cq_sum,
       COUNT(*)                                  AS paired_blocks
FROM {table} c
JOIN {table} f
  ON f.site_id = c.site_id AND f.station_id = c.station_id
 AND f.{ts} = c.{ts} AND f.parameter_code = %(flow)s AND f.status_code = 'U'{extra_f}
WHERE c.site_id = %(site_id)s AND c.station_id = %(station)s
  AND c.parameter_code = ANY(%(params)s) AND c.status_code = 'U'
  AND c.{ts} >= %(start)s AND c.{ts} < %(end)s{extra_c}
GROUP BY 1, 2, 3
"""


def _period(tz: ZoneInfo, start_day: date, end_day: date) -> tuple[datetime, datetime]:
    return (datetime.combine(start_day, time.min, tzinfo=tz),
            datetime.combine(end_day + timedelta(days=1), time.min, tzinfo=tz))


def basis_sql(template: str, basis: Basis | None = None) -> str:
    """A query above for this basis (India: exactly the earlier text). Names come only
    from dashboard_basis, never from input."""
    b = basis or INDIA_BASIS
    aliases = {"b": "b", "x": b.table, "c": "c", "f": "f"}       # x: the table itself (no alias)
    extra = {f"extra_{k}": (" " + b.where(a) if b.extra else "") for k, a in aliases.items()}
    return template.format(table=b.table, ts=b.ts, **extra)


def fetch_daily(db_dsn: str, site_id: str, timezone: str, channels: list[DashChannel],
                start_day: date, end_day: date, basis: Basis | None = None) -> pd.DataFrame:
    """Raw per-day aggregates of the basis values (plus mass sums) from PostgreSQL."""
    import psycopg

    tz = ZoneInfo(timezone)
    start, end = _period(tz, start_day, end_day)
    params = {"tz": timezone, "site_id": site_id, "start": start, "end": end}
    lim = [c for c in channels if c.has_limit]
    limit_params = {
        "l_station": [c.station_id for c in lim], "l_param": [c.parameter for c in lim],
        "l_lo": [c.limit.min for c in lim], "l_hi": [c.limit.max for c in lim],
        "l_lo_inc": [bool(c.limit.min_inclusive) for c in lim],
        "l_hi_inc": [bool(c.limit.max_inclusive) for c in lim],
    }
    with psycopg.connect(db_dsn, connect_timeout=4) as conn, conn.cursor() as cur:
        cur.execute(basis_sql(DAILY_SQL, basis), {**params, **limit_params})
        daily = pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])
        cur.execute(basis_sql(PEAK_SQL, basis), params)
        peaks = pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])
        if not daily.empty and not peaks.empty:
            daily = daily.merge(peaks, how="left", on=["day", "station_id", "parameter_code"])
        if any(c.is_range for c in channels):
            cur.execute(basis_sql(LOW_SQL, basis), params)
            lows = pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])
            if not daily.empty and not lows.empty:
                daily = daily.merge(lows, how="left", on=["day", "station_id", "parameter_code"])
        mass_frames = []
        by_flow: dict[tuple[str, str], list[str]] = {}
        for c in channels:
            if c.mass_factor is not None:
                by_flow.setdefault((c.station_id, c.flow_parameter), []).append(c.parameter)
        for (station, flow), plist in by_flow.items():
            cur.execute(basis_sql(MASS_SQL, basis),
                        {**params, "station": station, "flow": flow, "params": plist})
            mass_frames.append(pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description]))
    mass = pd.concat(mass_frames, ignore_index=True) if mass_frames else pd.DataFrame(
        columns=["day", "station_id", "parameter_code", "cq_sum", "paired_blocks"])
    return _merge_mass(daily, mass)


def _merge_mass(daily: pd.DataFrame, mass: pd.DataFrame) -> pd.DataFrame:
    if daily.empty:
        return daily
    out = daily.merge(mass, how="left", on=["day", "station_id", "parameter_code"])
    out["cq_sum"] = pd.to_numeric(out["cq_sum"], errors="coerce")
    out["paired_blocks"] = pd.to_numeric(out["paired_blocks"], errors="coerce").fillna(0).astype(int)
    return out


# ---- daily evaluation -------------------------------------------------------------------

def expected_blocks(day: date, timezone: str, now: datetime | None = None, minutes: int = 15) -> int:
    """Periods of `minutes` in `day` that have already ended (15-minute: 96 for a past day)."""
    tz = ZoneInfo(timezone)
    now = now or datetime.now(tz)
    start, end = _period(tz, day, day)
    end = min(end, now)
    if end <= start:
        return 0
    return int((end - start) // timedelta(minutes=minutes))


def daily_table(raw: pd.DataFrame, channels: list[DashChannel], start_day: date, end_day: date,
                timezone: str, now: datetime | None = None, basis: Basis | None = None) -> pd.DataFrame:
    """One row per channel per day of the period (days not yet started are left out)."""
    basis = basis or INDIA_BASIS
    raw_idx = {}
    if raw is not None and not raw.empty:
        for r in raw.to_dict("records"):
            raw_idx[(pd.Timestamp(r["day"]).date(), r["station_id"], r["parameter_code"])] = r
    rows = []
    day = start_day
    while day <= end_day:
        exp = expected_blocks(day, timezone, now, basis.minutes)
        if exp > 0:
            for c in channels:
                rows.append(_day_row(day, exp, c, raw_idx.get((day, c.station_id, c.parameter), {}),
                                     timezone, basis))
        day += timedelta(days=1)
    return pd.DataFrame(rows)


def _num(v, default=0.0):
    return default if v is None or pd.isna(v) else float(v)


def _local(ts, timezone: str):
    if ts is None or pd.isna(ts):
        return None
    return pd.Timestamp(ts).tz_convert(timezone).to_pydatetime()


def _day_row(day: date, expected: int, c: DashChannel, r: dict, timezone: str = "UTC",
             basis: Basis | None = None) -> dict:
    basis = basis or INDIA_BASIS
    hours = basis.minutes / 60.0
    valid = int(_num(r.get("valid_blocks")))
    value_sum = _num(r.get("value_sum"))
    avg = value_sum / valid if valid else None
    day_ok = basis.day_rule is None or basis.day_rule.is_valid(valid, expected)
    if avg is None:
        status = STATUS_NO_DATA
    elif not day_ok:
        status, avg = STATUS_DAY_NOT_VALID, None
    elif not c.has_limit:
        status = STATUS_NO_LIMIT
    else:
        status = STATUS_EXCEEDANCE if is_exceedance(avg, c.limit) else STATUS_NORMAL
    tonnes = None
    if c.mass_factor is not None and int(_num(r.get("paired_blocks"))) > 0:
        tonnes = _num(r.get("cq_sum")) * c.mass_factor * hours / 1000.0
    volume = value_sum * c.volume_factor * hours if c.volume_factor is not None and valid else None
    return {
        "day": day, "station_id": c.station_id, "parameter": c.parameter, "unit": c.unit,
        "is_flow": c.is_flow,
        "expected_blocks": expected,
        "blocks": int(_num(r.get("blocks"))),
        "valid_blocks": valid,
        "calibration_blocks": int(_num(r.get("calibration_blocks"))),
        "maintenance_blocks": int(_num(r.get("maintenance_blocks"))),
        "fault_blocks": int(_num(r.get("fault_blocks"))),
        "value_sum": value_sum,
        "daily_avg": avg,
        "daily_min": None if valid == 0 else _num(r.get("value_min"), None),
        "daily_max": None if valid == 0 else _num(r.get("value_max"), None),
        "over_blocks": int(_num(r.get("over_blocks"))) if c.has_limit else None,
        "peak_value": None if valid == 0 else _num(r.get("peak_value"), None),
        "peak_at": _local(r.get("peak_at"), timezone),
        "low_value": None if valid == 0 else _num(r.get("low_value"), None),
        "low_at": _local(r.get("low_at"), timezone),
        "limit_min": c.limit.min, "limit_max": c.limit.max,
        "status": status,
        "paired_blocks": int(_num(r.get("paired_blocks"))),
        "tonnes": tonnes,
        "volume_m3": volume,
    }


# ---- period summaries ---------------------------------------------------------------------

def capture_pct(valid: int, expected: int, calibration: int, maintenance: int) -> float | None:
    """Valid 15-minute values as % of the blocks that should exist, excluding planned
    calibration (C/Z) and maintenance (M) time. No target is applied here."""
    denominator = expected - calibration - maintenance
    if denominator <= 0:
        return None
    return round(100.0 * valid / denominator, 1)


def period_summary(daily: pd.DataFrame, channels: list[DashChannel]) -> pd.DataFrame:
    """Per channel over the whole period: compliance days, average, peak, data capture, tonnes."""
    rows = []
    for c in channels:
        g = _of(daily, c)
        valid = int(g["valid_blocks"].sum()) if not g.empty else 0
        expected = int(g["expected_blocks"].sum()) if not g.empty else 0
        status = g["status"].value_counts() if not g.empty else pd.Series(dtype=int)
        avgs = g["daily_avg"].dropna() if not g.empty else pd.Series(dtype=float)
        tonnes = g["tonnes"].dropna() if not g.empty else pd.Series(dtype=float)
        paired = int(g["paired_blocks"].sum()) if not g.empty else 0
        over = int(g["over_blocks"].fillna(0).sum()) if c.has_limit and not g.empty else None
        peak = _peak_row(g)
        low = _low_row(g)
        label, mass_unit, scale = MASS_DISPLAY[c.medium]
        mass_t = round(float(tonnes.sum()), 6) if c.mass_factor is not None and not tonnes.empty else None
        volumes = g["volume_m3"].dropna() if not g.empty and "volume_m3" in g else pd.Series(dtype=float)
        avg = round(float(g["value_sum"].sum()) / valid, 3) if valid else None
        rows.append({
            "Station": c.station_id,
            "Type": c.station_type,
            "Medium": c.medium,
            "Parameter": c.parameter,
            "Unit": c.unit,
            "Limit": c.limit.limit_text or ("-" if not c.has_limit else ""),
            "Days normal": int(status.get(STATUS_NORMAL, 0)),
            "Days exceeded": int(status.get(STATUS_EXCEEDANCE, 0)),
            "Days no valid data": int(status.get(STATUS_NO_DATA, 0)),
            "Days not valid": int(status.get(STATUS_DAY_NOT_VALID, 0)),
            "Period average": avg,
            "Average status": value_status(avg, c),
            "Lowest": round(float(g["daily_min"].dropna().min()), 3) if not g.empty and g["daily_min"].notna().any() else None,
            "Lowest time": None if low is None else low["low_at"],
            "Lowest status": None if low is None else value_status(float(low["low_value"]), c),
            "Peak": None if peak is None else round(float(peak["peak_value"]), 3),
            "Peak time": None if peak is None else peak["peak_at"],
            "Peak status": None if peak is None else value_status(float(peak["peak_value"]), c),
            "Highest daily average": round(float(avgs.max()), 3) if not avgs.empty else None,
            "Valid 15-min values": valid,
            "15-min values above limit": over,
            "Share above limit %": (round(100.0 * over / valid, 1) if over is not None and valid else None),
            "Data capture %": capture_pct(valid, expected,
                                          int(g["calibration_blocks"].sum()) if not g.empty else 0,
                                          int(g["maintenance_blocks"].sum()) if not g.empty else 0),
            "Tonnes": None if mass_t is None else round(mass_t, 3),
            "Mass": None if mass_t is None else round(mass_t * scale, 3),
            "Mass unit": mass_unit,
            "Volume m3": round(float(volumes.sum()), 1) if c.volume_factor is not None and not volumes.empty else None,
            "Mass coverage %": (round(100.0 * paired / expected, 1)
                                if c.mass_factor is not None and expected else None),
            "is_flow": c.is_flow,
            "has_lower": c.limit.min is not None,     # min / range limit: the lowest value matters
            "has_upper": c.limit.max is not None,     # max / range limit: the peak value matters
        })
    return pd.DataFrame(rows)


def _of(daily: pd.DataFrame, c: DashChannel) -> pd.DataFrame:
    if daily is None or daily.empty:
        return pd.DataFrame(columns=list(daily.columns) if daily is not None else [])
    return daily[(daily["station_id"] == c.station_id) & (daily["parameter"] == c.parameter)]


def _peak_row(g: pd.DataFrame):
    if g.empty or "peak_value" not in g or g["peak_value"].notna().sum() == 0:
        return None
    return g.loc[g["peak_value"].astype(float).idxmax()]


def _low_row(g: pd.DataFrame):
    if g.empty or "low_value" not in g or g["low_value"].notna().sum() == 0:
        return None
    return g.loc[g["low_value"].astype(float).idxmin()]


def value_status(value, c: DashChannel) -> str | None:
    """'Within limit' / 'Above limit' / 'Below limit' for a value, None when there is nothing to judge."""
    if value is None or pd.isna(value) or not c.has_limit:
        return None
    side = is_exceedance(float(value), c.limit)
    return {"above": "Above limit", "below": "Below limit"}.get(side, "Within limit")


def _grouped(daily: pd.DataFrame, key: str) -> pd.DataFrame:
    """Aggregate daily rows by a period column (already present in `daily`)."""
    g = daily.groupby([key, "station_id", "parameter", "unit"], as_index=False).agg(
        value_sum=("value_sum", "sum"), valid_blocks=("valid_blocks", "sum"),
        over_blocks=("over_blocks", lambda s: s.sum(min_count=1)),
        days_exceeded=("status", lambda s: int((s == STATUS_EXCEEDANCE).sum())),
        peak=("peak_value", "max"),
        low=("daily_min", "min"),
        tonnes=("tonnes", lambda s: s.sum(min_count=1)),
        volume_m3=("volume_m3", lambda s: s.sum(min_count=1)))
    g["avg"] = [vs / vb if vb else None for vs, vb in zip(g["value_sum"], g["valid_blocks"])]
    for col in ("avg", "peak", "low", "tonnes", "volume_m3", "over_blocks"):
        g[col] = pd.to_numeric(g[col], errors="coerce")
    return g.drop(columns=["value_sum"])


MONTHLY_COLUMNS = ["month", "station_id", "parameter", "unit", "valid_blocks", "over_blocks",
                   "days_exceeded", "peak", "low", "tonnes", "volume_m3", "avg"]


def monthly_table(daily: pd.DataFrame) -> pd.DataFrame:
    """Per channel per calendar month: average, peak, 15-min values above limit, exceedance days, tonnes."""
    if daily.empty:
        return pd.DataFrame(columns=MONTHLY_COLUMNS)
    d = daily.copy()
    d["month"] = pd.to_datetime(d["day"]).dt.to_period("M").dt.to_timestamp()
    return _grouped(d, "month")


def yearly_table(daily: pd.DataFrame) -> pd.DataFrame:
    """Per channel per financial year (April-March), with % change of the average vs the year before."""
    if daily.empty:
        return pd.DataFrame(columns=["fy", "fy_label", "station_id", "parameter", "unit", "avg", "change_pct"])
    d = daily.copy()
    d["fy"] = [fy_start_year(x) for x in d["day"]]
    g = _grouped(d, "fy").sort_values(["station_id", "parameter", "fy"])
    g["fy_label"] = g["fy"].map(fy_label)
    g["change_pct"] = None
    for _, grp in g.groupby(["station_id", "parameter"]):
        prev = None
        for idx in grp.index:
            g.at[idx, "change_pct"] = _change(g.at[idx, "avg"], prev)
            prev = g.at[idx, "avg"]
    g["change_pct"] = pd.to_numeric(g["change_pct"], errors="coerce")
    return g


def top_days(daily: pd.DataFrame, c: DashChannel, n: int = 10) -> pd.DataFrame:
    """The n days with the highest 15-minute peak for one channel."""
    g = _of(daily, c)
    g = g[g["peak_value"].notna()] if not g.empty else g
    if g.empty:
        return pd.DataFrame(columns=["Date", "Peak", "Peak time", "Daily average", "15-min values above limit",
                                     "Day status"])
    g = g.sort_values("peak_value", ascending=False).head(n)
    return _days_frame(g, c)


def low_days(daily: pd.DataFrame, c: DashChannel, n: int = 10) -> pd.DataFrame:
    """The n days with the lowest 15-minute value (for range limits such as pH)."""
    g = _of(daily, c)
    g = g[g["low_value"].notna()] if not g.empty and "low_value" in g else g.iloc[0:0]
    if g.empty:
        return pd.DataFrame(columns=["Date", "Lowest", "Lowest time", "Daily average", "15-min values outside limit",
                                     "Day status"])
    g = g.sort_values("low_value").head(n)
    return _days_frame(g, c, low=True)


def _days_frame(g: pd.DataFrame, c: DashChannel, low: bool = False) -> pd.DataFrame:
    word = "outside" if c.is_range else "above"
    val, at, name = ("low_value", "low_at", "Lowest") if low else ("peak_value", "peak_at", "Peak")
    return pd.DataFrame({
        "Date": g["day"].values,
        name: [round(float(v), 3) for v in g[val]],
        f"{name} time": [None if t is None or pd.isna(t) else t.strftime("%H:%M") for t in g[at]],
        "Daily average": [None if v is None or pd.isna(v) else round(float(v), 3) for v in g["daily_avg"]],
        f"15-min values {word} limit": g["over_blocks"].values,
        "Day status": g["status"].values,
    })


def most_polluted(daily: pd.DataFrame, c: DashChannel, by: str = "day") -> dict | None:
    """Day (by='day') or calendar month (by='month') with the highest average for one channel."""
    g = _of(daily, c)
    if g.empty or g["daily_avg"].notna().sum() == 0:
        return None
    if by == "day":
        r = g.loc[g["daily_avg"].astype(float).idxmax()]
        return {"label": r["day"].strftime("%d %b %Y"), "avg": float(r["daily_avg"]),
                "peak": _num(r["peak_value"], None), "peak_at": r["peak_at"]}
    m = monthly_table(g)
    m = m[m["avg"].notna()]
    if m.empty:
        return None
    r = m.loc[m["avg"].astype(float).idxmax()]
    month_days = g[pd.to_datetime(g["day"]).dt.to_period("M").dt.to_timestamp() == r["month"]]
    pk = _peak_row(month_days)
    return {"label": r["month"].strftime("%b %Y"), "avg": float(r["avg"]),
            "peak": None if pk is None else float(pk["peak_value"]),
            "peak_at": None if pk is None else pk["peak_at"]}


def yoy_table(current: pd.DataFrame, previous: pd.DataFrame, cur_label: str, prev_label: str) -> pd.DataFrame:
    """Side-by-side period summaries of two financial years, per channel."""
    keys = ["Station", "Parameter", "Unit"]
    cols = ["Period average", "Days exceeded", "Data capture %", "Mass"]
    a = current[keys + ["Limit"] + cols].rename(columns={c: f"{c} {cur_label}" for c in cols})
    b = previous[keys + cols].rename(columns={c: f"{c} {prev_label}" for c in cols})
    out = a.merge(b, on=keys, how="left")
    out["Average change %"] = [
        _change(x, y) for x, y in zip(out[f"Period average {cur_label}"], out[f"Period average {prev_label}"])]
    unit = current["Mass unit"].iloc[0] if "Mass unit" in current and not current.empty else "t"
    return out.rename(columns={f"Mass {lbl}": f"Mass ({unit}) {lbl}" for lbl in (cur_label, prev_label)})


def _change(new, old):
    if new is None or old is None or pd.isna(new) or pd.isna(old) or float(old) == 0:
        return None
    return round(100.0 * (float(new) - float(old)) / float(old), 1)


def plant_mass(summary: pd.DataFrame) -> pd.DataFrame:
    """Site-wide mass per parameter in the medium's unit (t for air, kg for water)."""
    s = summary[summary["Mass"].notna()]
    if s.empty:
        return pd.DataFrame(columns=["Parameter", "Mass", "Mass unit"])
    return s.groupby(["Parameter", "Mass unit"], as_index=False)["Mass"].sum()


def plant_volume(summary: pd.DataFrame) -> float | None:
    """Total effluent discharged (m3) over the summary's flow channels, None if no meter."""
    v = summary["Volume m3"].dropna() if "Volume m3" in summary else pd.Series(dtype=float)
    return None if v.empty else float(v.sum())
