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
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from common.device_profile import DAS_INSTANT, DAS_PERIOD_1H, DAS_AVERAGES, SiteProfile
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


def block_keys(profile: SiteProfile) -> list:
    """'station|parameter' of channels whose DAS publishes no 15-minute value."""
    if profile.das_type not in (DAS_AVERAGES, DAS_INSTANT):
        return []
    return [f"{c.station_id}|{c.parameter}" for c in profile.channels if c.block is None]


def hour_keys(profile: SiteProfile) -> list:
    """'station|parameter' of channels whose DAS publishes no 1-hour value."""
    if profile.das_type == DAS_PERIOD_1H:
        return []
    return [f"{c.station_id}|{c.parameter}" for c in profile.channels if c.hour is None]


def _floor(dt: datetime, minutes: int) -> datetime:
    day = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = int((dt - day).total_seconds() // 60)
    return day + timedelta(minutes=(elapsed // minutes) * minutes)


def aggregate(conn, profile: SiteProfile, rules: DataRules, now: datetime,
              lookback_hours: int) -> dict:
    """Make missing 15-minute and 1-hour values for completed periods. One commit."""
    tz = ZoneInfo(rules.timezone)
    cutoff = now.astimezone(tz) - timedelta(minutes=rules.block_grace_minutes)
    origin = datetime(2000, 1, 1, tzinfo=tz)
    made = {"blocks": 0, "hours": 0}
    with conn.cursor() as cur:
        keys = block_keys(profile)
        if keys:
            end = _floor(cutoff, rules.block_minutes)
            cur.execute(BLOCKS_FROM_MINUTES_SQL, {
                "site_id": profile.site_id, "keys": keys, "block": rules.block_minutes,
                "min_valid": rules.block_min_valid_count, "origin": origin,
                "start": end - timedelta(hours=lookback_hours), "end": end})
            made["blocks"] = cur.rowcount
        keys = hour_keys(profile)
        if keys:
            end = _floor(cutoff, 60)
            cur.execute(HOURS_FROM_BLOCKS_SQL, {
                "site_id": profile.site_id, "keys": keys,
                "min_valid": rules.hour_min_valid_blocks, "per_hour": rules.blocks_per_hour,
                "origin": origin, "start": end - timedelta(hours=lookback_hours), "end": end})
            made["hours"] = cur.rowcount
    conn.commit()
    return made
