"""Makes the averages a DAS does not publish, from the values it does publish.

- 15-minute values from stored 1-minute values, for channels whose DAS has no 15-minute
  register (instant DAS, or a 1-minute-only DAS): valid with >= 12 of 15 valid minutes.
  Stored in das_block_values with source 'collector', so reports work unchanged.
- 1-hour values from 15-minute values, for channels whose DAS has no 1-hour register:
  valid with >= hour.min_valid_blocks (3) of 4 valid blocks. Stored in hourly_values.

Same rule as common/averaging.py: only U values with a number count; an invalid result
takes the most common non-U flag (F when none). A value the DAS published (source 'das')
is never replaced. Needs migration 003 (source column, hourly_values): without it nothing
is made, so a collector value can never be mistaken for a DAS value.
Recomputed every cycle over the lookback window, so late values correct earlier results.

With migration 004 it also builds, from the finest values the DAS sent (common.periods):
- 15-minute blocks and 1-hour values from N-minute DAS values (das_type period_n)
- 30-minute, 8-hour (00-08, 08-16, 16-24 site time) and 1-day values into period_values
A period is built only when it is a whole multiple of what the DAS sends; each is valid
when periods.<code>.min_valid_fraction (75 %) of its pieces are valid (config/data_rules.yaml).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import math
from typing import NamedTuple, Optional

from common.device_profile import (DAS_AVERAGES, DAS_INSTANT, DAS_PERIOD_N, SiteProfile,
                                   das_period_minutes)
from common.state_rules import DataRules

BLOCKS_FROM_MINUTES_SQL = """
INSERT INTO das_block_values
    (site_id, station_id, station_type, parameter_code, unit, block_start, block_end,
     value, status_code, source, computed_at)
SELECT
    m.site_id, m.station_id, MAX(m.station_type), m.parameter_code, MAX(m.unit),
    m.block_start, m.block_start + make_interval(mins => %(block)s::int),
    CASE WHEN COUNT(*) FILTER (WHERE m.status_code = 'U' AND m.value IS NOT NULL) >= %(min_valid)s::int
         THEN AVG(m.value) FILTER (WHERE m.status_code = 'U' AND m.value IS NOT NULL) END,
    CASE WHEN COUNT(*) FILTER (WHERE m.status_code = 'U' AND m.value IS NOT NULL) >= %(min_valid)s::int
         THEN 'U'
         ELSE COALESCE(mode() WITHIN GROUP (ORDER BY m.status_code)
                       FILTER (WHERE m.status_code <> 'U'), 'F') END,
    'collector', now()
FROM (
    SELECT site_id, station_id, station_type, parameter_code, unit, status_code, value,
           date_bin(make_interval(mins => %(block)s::int), minute_ts, %(origin)s) AS block_start
    FROM minute_values
    WHERE site_id = %(site_id)s AND minute_ts >= %(start)s AND minute_ts < %(end)s
      AND station_id || '|' || parameter_code = ANY(%(keys)s)
) m
GROUP BY m.site_id, m.station_id, m.parameter_code, m.block_start
ON CONFLICT (site_id, station_id, parameter_code, block_start) DO UPDATE SET
    station_type = EXCLUDED.station_type,
    unit         = EXCLUDED.unit,
    block_end    = EXCLUDED.block_end,
    value        = EXCLUDED.value,
    status_code  = EXCLUDED.status_code,
    source       = EXCLUDED.source,
    computed_at  = now()
WHERE das_block_values.source <> 'das';
"""

HOURS_FROM_BLOCKS_SQL = """
INSERT INTO hourly_values
    (site_id, station_id, station_type, parameter_code, unit, hour_start, hour_end,
     value, status_code, valid_blocks, total_blocks, source, computed_at)
SELECT
    b.site_id, b.station_id, MAX(b.station_type), b.parameter_code, MAX(b.unit),
    b.hour_start, b.hour_start + interval '1 hour',
    CASE WHEN COUNT(*) FILTER (WHERE b.status_code = 'U' AND b.value IS NOT NULL) >= %(min_valid)s::int
         THEN AVG(b.value) FILTER (WHERE b.status_code = 'U' AND b.value IS NOT NULL) END,
    CASE WHEN COUNT(*) FILTER (WHERE b.status_code = 'U' AND b.value IS NOT NULL) >= %(min_valid)s::int
         THEN 'U'
         ELSE COALESCE(mode() WITHIN GROUP (ORDER BY b.status_code)
                       FILTER (WHERE b.status_code <> 'U'), 'F') END,
    COUNT(*) FILTER (WHERE b.status_code = 'U' AND b.value IS NOT NULL),
    %(per_hour)s::int,
    'collector', now()
FROM (
    SELECT site_id, station_id, station_type, parameter_code, unit, status_code, value,
           date_bin(interval '1 hour', block_start, %(origin)s) AS hour_start
    FROM das_block_values
    WHERE site_id = %(site_id)s AND block_start >= %(start)s AND block_start < %(end)s
      AND station_id || '|' || parameter_code = ANY(%(keys)s)
) b
GROUP BY b.site_id, b.station_id, b.parameter_code, b.hour_start
ON CONFLICT (site_id, station_id, parameter_code, hour_start) DO UPDATE SET
    station_type = EXCLUDED.station_type,
    unit         = EXCLUDED.unit,
    hour_end     = EXCLUDED.hour_end,
    value        = EXCLUDED.value,
    status_code  = EXCLUDED.status_code,
    valid_blocks = EXCLUDED.valid_blocks,
    total_blocks = EXCLUDED.total_blocks,
    source       = EXCLUDED.source,
    computed_at  = now()
WHERE hourly_values.source <> 'das';
"""


# ---- built from any stored period (migration 004) ---------------------------------------
# Source tables by the code of what they hold. das_period_values holds every N-minute DAS.
SOURCES = {
    "1m": ("minute_values", "minute_ts", ""),
    "15m": ("das_block_values", "block_start", ""),
    "1h": ("hourly_values", "hour_start", ""),
    "N": ("das_period_values", "period_start", "AND period_minutes = %(n)s::int"),
    "P30": ("period_values", "period_start", "AND period_code = '30m'"),   # built half-hours
}

# Start of the period a value at time t falls in. 8h and 1d follow the site's local clock.
BUCKETS = {
    "15m": "date_bin(interval '15 minutes', {t}, %(origin)s)",
    "30m": "date_bin(interval '30 minutes', {t}, %(origin)s)",
    "1h": "date_bin(interval '1 hour', {t}, %(origin)s)",
    "8h": ("((date_trunc('day', {t} AT TIME ZONE %(tz)s) + make_interval(hours => "
           "(floor(extract(hour FROM {t} AT TIME ZONE %(tz)s) / 8) * 8)::int)) AT TIME ZONE %(tz)s)"),
    "1d": "(date_trunc('day', {t} AT TIME ZONE %(tz)s) AT TIME ZONE %(tz)s)",
}
LENGTH_MINUTES = {"15m": 15, "30m": 30, "1h": 60, "8h": 480, "1d": 1440}

_PIECES = """
    SELECT site_id, station_id, station_type, parameter_code, unit, status_code, value,
           {bucket} AS p_start, {t} AS p_t
    FROM {table}
    WHERE site_id = %(site_id)s AND {t} >= %(start)s AND {t} < %(end)s {extra}
      AND (station_id || '|' || parameter_code) = ANY(%(keys)s)
"""
_AVG = """
    CASE WHEN {cond}
         THEN AVG(s.value) FILTER (WHERE s.status_code = 'U' AND s.value IS NOT NULL) END,
    CASE WHEN {cond}
         THEN 'U'
         ELSE COALESCE(mode() WITHIN GROUP (ORDER BY s.status_code)
                       FILTER (WHERE s.status_code <> 'U'), 'F') END"""
# Valid when enough valid pieces; or (each_quarter, US) a valid piece in each 15-minute quarter
_COUNT_COND = "COUNT(*) FILTER (WHERE s.status_code = 'U' AND s.value IS NOT NULL) >= %(min_valid)s::int"
_QUARTER_COND = ("COUNT(DISTINCT date_bin(interval '15 minutes', s.p_t, %(origin)s)) "
                 "FILTER (WHERE s.status_code = 'U' AND s.value IS NOT NULL) >= 4")

TARGET_SQL = {
    "period_values": """
INSERT INTO period_values
    (site_id, station_id, station_type, parameter_code, unit, period_code, period_start,
     period_end, value, status_code, valid_count, expected_count, built_from, source, computed_at)
SELECT s.site_id, s.station_id, MAX(s.station_type), s.parameter_code, MAX(s.unit), %(code)s,
       s.p_start, s.p_start + make_interval(mins => %(length)s::int),{avg},
       COUNT(*) FILTER (WHERE s.status_code = 'U' AND s.value IS NOT NULL), %(expected)s::int,
       %(built_from)s, 'collector', now()
FROM ({pieces}) s
GROUP BY s.site_id, s.station_id, s.parameter_code, s.p_start
ON CONFLICT (site_id, station_id, parameter_code, period_code, period_start) DO UPDATE SET
    station_type   = EXCLUDED.station_type,
    unit           = EXCLUDED.unit,
    period_end     = EXCLUDED.period_end,
    value          = EXCLUDED.value,
    status_code    = EXCLUDED.status_code,
    valid_count    = EXCLUDED.valid_count,
    expected_count = EXCLUDED.expected_count,
    built_from     = EXCLUDED.built_from,
    computed_at    = now()
WHERE period_values.source <> 'das';
""",
    "hourly_values": """
INSERT INTO hourly_values
    (site_id, station_id, station_type, parameter_code, unit, hour_start, hour_end,
     value, status_code, valid_blocks, total_blocks, source, computed_at)
SELECT s.site_id, s.station_id, MAX(s.station_type), s.parameter_code, MAX(s.unit),
       s.p_start, s.p_start + interval '1 hour',{avg},
       COUNT(*) FILTER (WHERE s.status_code = 'U' AND s.value IS NOT NULL), %(expected)s::int,
       'collector', now()
FROM ({pieces}) s
GROUP BY s.site_id, s.station_id, s.parameter_code, s.p_start
ON CONFLICT (site_id, station_id, parameter_code, hour_start) DO UPDATE SET
    station_type = EXCLUDED.station_type,
    unit         = EXCLUDED.unit,
    hour_end     = EXCLUDED.hour_end,
    value        = EXCLUDED.value,
    status_code  = EXCLUDED.status_code,
    valid_blocks = EXCLUDED.valid_blocks,
    total_blocks = EXCLUDED.total_blocks,
    source       = EXCLUDED.source,
    computed_at  = now()
WHERE hourly_values.source <> 'das';
""",
    "das_block_values": """
INSERT INTO das_block_values
    (site_id, station_id, station_type, parameter_code, unit, block_start, block_end,
     value, status_code, source, computed_at)
SELECT s.site_id, s.station_id, MAX(s.station_type), s.parameter_code, MAX(s.unit),
       s.p_start, s.p_start + interval '15 minutes',{avg},
       'collector', now()
FROM ({pieces}) s
GROUP BY s.site_id, s.station_id, s.parameter_code, s.p_start
ON CONFLICT (site_id, station_id, parameter_code, block_start) DO UPDATE SET
    station_type = EXCLUDED.station_type,
    unit         = EXCLUDED.unit,
    block_end    = EXCLUDED.block_end,
    value        = EXCLUDED.value,
    status_code  = EXCLUDED.status_code,
    source       = EXCLUDED.source,
    computed_at  = now()
WHERE das_block_values.source <> 'das';
""",
}


def build_sql(target: str, code: str, source: str, quarters: bool = False) -> str:
    """INSERT ... SELECT that builds `code` periods from `source` values into `target`.
    Table and column names come only from the fixed maps above (never from input)."""
    table, t, extra = SOURCES[source]
    pieces = _PIECES.format(bucket=BUCKETS[code].format(t=t), table=table, t=t, extra=extra)
    avg = _AVG.format(cond=_QUARTER_COND if quarters else _COUNT_COND)
    return TARGET_SQL[target].format(avg=avg, pieces=pieces)


class Step(NamedTuple):
    """One build step: `code` periods from `source` values into `target`, `expected`
    pieces each. rule: the standard's rule (common.standards.Rule); None = data_rules.yaml."""
    target: str
    code: str
    source: str
    expected: int
    rule: Optional[object] = None


def _standard_of(profile):
    from common.standards import load_standard
    return load_standard(getattr(profile, "standard", "") or None)


def standard_hours(standard) -> bool:
    """True when the standard has its own 1-hour rule (not India's 3 of 4 blocks)."""
    h = standard.hour
    return h is not None and not (h.kind == "min_count" and h.source == "15m")


def build_plan(profile: SiteProfile, with_periods: bool, standard=None) -> list:
    """What to build for this site: [Step, ...], in order.

    with_periods: migration 004 is applied (das_period_values / period_values exist).
    Only whole multiples of what the DAS sends are built; the rest stays not available.
    The site's monitoring standard (common.standards) decides the 1-hour, 30-minute and
    1-day rules; India (the default) builds exactly what it built before standards.
    """
    if not with_periods:
        return []
    from common.periods import report_available
    from common.standards import Rule
    std = standard or _standard_of(profile)
    das = das_period_minutes(profile)
    n_das = profile.das_type == DAS_PERIOD_N and das not in (15, 60)
    plan = []
    if n_das and 15 % das == 0:
        plan.append(Step("das_block_values", "15m", "N", 15 // das))
    if standard_hours(std) and das != 60:
        source, expected = ("1m", 60) if das == 1 else ("15m", 4) if das == 15 else ("N", 60 // das)
        rule = std.hour
        if rule.kind == "each_quarter" and (das > 15 or 15 % das):
            rule = Rule("min_fraction", 0.75)       # pieces do not fit quarters (20-, 30-minute)
        plan.append(Step("hourly_values", "1h", source, expected, rule))
    elif n_das:
        plan.append(Step("hourly_values", "1h", "N", 60 // das))
    half = std.half_hour
    if das == 1:
        plan.append(Step("period_values", "30m", "1m", 30, half))
    elif das == 15:
        plan.append(Step("period_values", "30m", "15m", 2, half))
    elif n_das and 30 % das == 0 and das != 30:
        plan.append(Step("period_values", "30m", "N", 30 // das, half))
    plan.append(Step("period_values", "8h", "1h", 8))
    day = std.day if std.day.kind != "any" else None
    if day is not None and day.source == "30m" and report_available("30m", das):
        plan.append(Step("period_values", "1d", "N" if das == 30 else "P30", 48, day))
    else:
        own = day if day is not None and day.source in ("", "1h") else None
        plan.append(Step("period_values", "1d", "1h", 24, own))
    return plan


def _floor_local(dt: datetime, code: str) -> datetime:
    """Start of the period of `code` that holds dt (dt in the site's timezone)."""
    if code == "1d":
        return dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if code == "8h":
        return dt.replace(hour=dt.hour // 8 * 8, minute=0, second=0, microsecond=0)
    return _floor(dt, LENGTH_MINUTES[code])


def block_keys(profile: SiteProfile) -> list:
    """'station|parameter' of channels whose DAS publishes no 15-minute value."""
    if profile.das_type not in (DAS_AVERAGES, DAS_INSTANT):
        return []
    return [f"{c.station_id}|{c.parameter}" for c in profile.channels if c.block is None]


def hour_keys(profile: SiteProfile) -> list:
    """'station|parameter' of channels whose DAS publishes no 1-hour value.

    Made from 15-minute blocks, so only for DAS types that have them. An N-minute DAS
    (period_n, N not 15) gets its hours from the N-minute values instead (built later).
    """
    minutes = das_period_minutes(profile)
    if minutes == 60 or (profile.das_type == DAS_PERIOD_N and minutes != 15):
        return []
    return [f"{c.station_id}|{c.parameter}" for c in profile.channels if c.hour is None]


def _floor(dt: datetime, minutes: int) -> datetime:
    day = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = int((dt - day).total_seconds() // 60)
    return day + timedelta(minutes=(elapsed // minutes) * minutes)


def aggregate(conn, profile: SiteProfile, rules: DataRules, now: datetime,
              lookback_hours: int, with_periods: bool = False) -> dict:
    """Make missing values for completed periods: 15-minute and 1-hour (migration 003), and
    with migration 004 (with_periods) also those from N-minute values, 30-minute, 8-hour
    and 1-day. One commit."""
    tz = ZoneInfo(rules.timezone)
    cutoff = now.astimezone(tz) - timedelta(minutes=rules.block_grace_minutes)
    origin = datetime(2000, 1, 1, tzinfo=tz)
    made = {"blocks": 0, "hours": 0, "periods": 0}
    std = _standard_of(profile)
    plan = build_plan(profile, with_periods, std)
    own_hours = any(st.target == "hourly_values" and st.rule is not None for st in plan)
    with conn.cursor() as cur:
        keys = block_keys(profile)
        if keys:
            end = _floor(cutoff, rules.block_minutes)
            cur.execute(BLOCKS_FROM_MINUTES_SQL, {
                "site_id": profile.site_id, "keys": keys, "block": rules.block_minutes,
                "min_valid": rules.block_min_valid_count, "origin": origin,
                "start": end - timedelta(hours=lookback_hours), "end": end})
            made["blocks"] = cur.rowcount
        # N-minute DAS: 15-minute blocks first, so nothing below depends on order
        for st in plan:
            if st.target == "das_block_values":
                made["blocks"] += _build(cur, profile, rules, st, cutoff, origin, tz, lookback_hours)
        keys = [] if own_hours else hour_keys(profile)    # a standard's own hour rule replaces 3 of 4
        if keys:
            end = _floor(cutoff, 60)
            cur.execute(HOURS_FROM_BLOCKS_SQL, {
                "site_id": profile.site_id, "keys": keys,
                "min_valid": rules.hour_min_valid_blocks, "per_hour": rules.blocks_per_hour,
                "origin": origin, "start": end - timedelta(hours=lookback_hours), "end": end})
            made["hours"] = cur.rowcount
        for st in plan:
            if st.target == "hourly_values":
                made["hours"] += _build(cur, profile, rules, st, cutoff, origin, tz, lookback_hours)
        # Longer periods last, in plan order (a day from half-hours comes after them)
        for st in plan:
            if st.target == "period_values":
                made["periods"] += _build(cur, profile, rules, st, cutoff, origin, tz, lookback_hours)
    conn.commit()
    return made


def _build(cur, profile: SiteProfile, rules: DataRules, step: Step, cutoff: datetime,
           origin: datetime, tz, lookback_hours: int) -> int:
    """One build step over completed periods in the lookback window. Rows written."""
    target, code, source, expected, rule = step
    end = _floor_local(cutoff, code)
    hours = max(lookback_hours, 48) if code in ("8h", "1d") else lookback_hours
    start = _floor_local(end - timedelta(hours=hours), code)
    quarters = rule is not None and rule.kind == "each_quarter"
    if rule is not None:
        min_valid = 4 if quarters else rule.min_valid(expected)
    elif code == "1h" and target == "hourly_values":
        min_valid = rules.period_min_valid("1h", expected)
    elif code == "15m":
        min_valid = math.ceil(round(rules.block_min_valid_fraction * expected, 9))
    else:
        min_valid = rules.period_min_valid(code, expected)
    built_from = {"N": "%dm" % das_period_minutes(profile), "P30": "30m"}.get(source, source)
    cur.execute(build_sql(target, code, source, quarters), {
        "site_id": profile.site_id, "code": code, "length": LENGTH_MINUTES[code],
        "min_valid": min_valid, "expected": expected, "built_from": built_from,
        "n": das_period_minutes(profile), "origin": origin, "tz": str(tz),
        "start": start, "end": end, "keys": channel_keys(profile)})
    return cur.rowcount


def channel_keys(profile: SiteProfile) -> list:
    """'station|parameter' of this DAS's channels: a factory with several DAS units runs one
    collector per DAS, and each builds periods only from its own channels' values."""
    return [f"{c.station_id}|{c.parameter}" for c in profile.channels]
