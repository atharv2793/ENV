# """Build 15-minute block averages from 1-minute records, aligned to clock boundaries."""
# from datetime import datetime


# ROLLUP_SQL = """
# INSERT INTO block_15min_readings
#     (station_id, monitoring_type, parameter_code, unit, block_start, block_end,
#      value, valid_minutes, total_minutes, status_code, computed_at)
# SELECT
#     m.station_id,
#     MAX(m.monitoring_type),
#     m.parameter_code,
#     MAX(m.unit),
#     m.block_start,
#     m.block_start + INTERVAL '15 minutes',
#     CASE WHEN COUNT(*) FILTER (WHERE m.status_code = 'U' AND m.value IS NOT NULL) >= %(min_fraction)s * 15
#          THEN AVG(m.value) FILTER (WHERE m.status_code = 'U' AND m.value IS NOT NULL)
#     END,
#     COUNT(*) FILTER (WHERE m.status_code = 'U' AND m.value IS NOT NULL),
#     COUNT(*),
#     CASE WHEN COUNT(*) FILTER (WHERE m.status_code = 'U' AND m.value IS NOT NULL) >= %(min_fraction)s * 15
#          THEN 'U' ELSE 'D' END,
#     now()
# FROM (
#     SELECT station_id, monitoring_type, parameter_code, unit, status_code, value,
#            date_bin(INTERVAL '15 minutes', minute_ts, TIMESTAMPTZ '2000-01-01 00:00:00+05:30') AS block_start
#     FROM minute_readings
#     WHERE minute_ts >= %(since)s AND minute_ts < %(until)s
# ) m
# GROUP BY m.station_id, m.parameter_code, m.block_start
# ON CONFLICT (station_id, parameter_code, block_start) DO UPDATE SET
#     value         = EXCLUDED.value,
#     valid_minutes = EXCLUDED.valid_minutes,
#     total_minutes = EXCLUDED.total_minutes,
#     status_code   = EXCLUDED.status_code,
#     computed_at   = now();
# """


# def floor_to_block(dt: datetime, minutes: int = 15) -> datetime:
#     return dt.replace(minute=(dt.minute // minutes) * minutes, second=0, microsecond=0)


# def refresh_15min_blocks(conn, min_fraction: float, since: datetime, until: datetime) -> None:
#     with conn.cursor() as cur:
#         cur.execute(ROLLUP_SQL, {"min_fraction": min_fraction, "since": since, "until": until})
#     conn.commit()


"""Builds 15-minute blocks from minute_values using the state's block rule.

- Blocks are aligned to the clock (:00 :15 :30 :45 in the state's timezone).
- total_minutes is always the block length, so missing minutes show up in reports.
- A block is valid (U) when valid minutes reach the state's threshold; otherwise it is F."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from common.state_rules import StateRules

ROLLUP_SQL = """
INSERT INTO block_15min_readings
    (station_id, monitoring_type, parameter_code, unit, block_start, block_end,
     value, valid_minutes, total_minutes, status_code, computed_at)
SELECT
    m.station_id,
    MAX(m.station_type),
    m.parameter_code,
    MAX(m.unit),
    m.block_start,
    m.block_start + make_interval(mins => %(block)s::int),
    CASE WHEN COUNT(*) FILTER (WHERE m.status_code = %(valid)s AND m.value IS NOT NULL)
              >= %(min_valid)s::int
         THEN AVG(m.value) FILTER (WHERE m.status_code = %(valid)s AND m.value IS NOT NULL)
    END,
    COUNT(*) FILTER (WHERE m.status_code = %(valid)s AND m.value IS NOT NULL),
    %(block)s::int,
    CASE WHEN COUNT(*) FILTER (WHERE m.status_code = %(valid)s AND m.value IS NOT NULL)
              >= %(min_valid)s::int
         THEN %(valid)s
         ELSE %(fault)s END,
    now()
FROM (
    SELECT station_id, station_type, parameter_code, unit, status_code, value,
           date_bin(make_interval(mins => %(block)s::int), minute_ts, %(origin)s) AS block_start
    FROM minute_values
    WHERE minute_ts >= %(start)s AND minute_ts < %(end)s
) m
GROUP BY m.station_id, m.parameter_code, m.block_start
ON CONFLICT (station_id, parameter_code, block_start) DO UPDATE SET
    monitoring_type = EXCLUDED.monitoring_type,
    unit            = EXCLUDED.unit,
    block_end       = EXCLUDED.block_end,
    value           = EXCLUDED.value,
    valid_minutes   = EXCLUDED.valid_minutes,
    total_minutes   = EXCLUDED.total_minutes,
    status_code     = EXCLUDED.status_code,
    computed_at     = now();
"""


def _floor_block(dt: datetime, block_minutes: int) -> datetime:
    return dt.replace(minute=(dt.minute // block_minutes) * block_minutes, second=0, microsecond=0)


def refresh_blocks(conn, rules: StateRules, now: datetime, lookback_hours: int) -> int:
    """Publish every block that ended at least `grace_minutes` ago, within the lookback window."""
    tz = ZoneInfo(rules.timezone)
    cutoff = now.astimezone(tz) - timedelta(minutes=rules.block_grace_minutes)
    until = _floor_block(cutoff, rules.block_minutes)
    start = until - timedelta(hours=lookback_hours)
    params = {
        "block": rules.block_minutes,
        "valid": rules.valid_code,
        "fault": rules.fault_code,
        "min_valid": rules.block_min_valid_count,
        "origin": datetime(2000, 1, 1, tzinfo=tz),
        "start": start,
        "end": until,
    }
    with conn.cursor() as cur:
        cur.execute(ROLLUP_SQL, params)
        n = cur.rowcount
    conn.commit()
    return n