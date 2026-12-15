"""Builds 1-minute values from raw tag_readings using the state's minute rule.

A minute is valid (U) when valid samples / expected samples >= the state's threshold.
Expected samples = 60 / poll interval, so missing polls count against the minute.
The last few minutes are recomputed on every cycle (upsert), so late data is corrected."""
from __future__ import annotations

from datetime import datetime, timedelta

from common.state_rules import StateRules

MINUTE_SQL = """
WITH agg AS (
    SELECT
        station_id,
        MAX(station_type)                                              AS station_type,
        parameter_code,
        MAX(unit)                                                      AS unit,
        date_trunc('minute', read_at)                                  AS minute_ts,
        COUNT(*) FILTER (WHERE status_code = %(valid)s AND value IS NOT NULL) AS valid,
        AVG(value) FILTER (WHERE status_code = %(valid)s AND value IS NOT NULL) AS avg_value,
        mode() WITHIN GROUP (ORDER BY status_code)
            FILTER (WHERE status_code <> %(valid)s)                    AS dominant
    FROM tag_readings
    WHERE read_at >= %(start)s AND read_at < %(end)s
    GROUP BY station_id, parameter_code, date_trunc('minute', read_at)
)
INSERT INTO minute_values
    (station_id, station_type, parameter_code, unit, minute_ts, value,
     valid_samples, expected_samples, status_code, computed_at)
SELECT
    station_id,
    station_type,
    parameter_code,
    unit,
    minute_ts,
    CASE WHEN valid::float8 / %(expected)s >= %(min_fraction)s THEN avg_value END,
    valid,
    %(expected)s,
    CASE WHEN valid::float8 / %(expected)s >= %(min_fraction)s
         THEN %(valid)s
         ELSE COALESCE(dominant, %(fault)s) END,
    now()
FROM agg
ON CONFLICT (station_id, parameter_code, minute_ts) DO UPDATE SET
    station_type     = EXCLUDED.station_type,
    unit             = EXCLUDED.unit,
    value            = EXCLUDED.value,
    valid_samples    = EXCLUDED.valid_samples,
    expected_samples = EXCLUDED.expected_samples,
    status_code      = EXCLUDED.status_code,
    computed_at      = now();
"""


def expected_samples(poll_interval_s: float) -> int:
    return max(1, round(60 / poll_interval_s))


def refresh_minutes(conn, rules: StateRules, now: datetime,
                    lookback_minutes: int, expected: int) -> int:
    """Recompute minute values for the last `lookback_minutes`. The current, incomplete minute is excluded."""
    end = now.replace(second=0, microsecond=0)
    start = end - timedelta(minutes=lookback_minutes)
    params = {
        "valid": rules.valid_code,
        "fault": rules.fault_code,
        "min_fraction": rules.minute_min_valid_fraction,
        "expected": expected,
        "start": start,
        "end": end,
    }
    with conn.cursor() as cur:
        cur.execute(MINUTE_SQL, params)
        n = cur.rowcount
    conn.commit()
    return n