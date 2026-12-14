"""Build 15-minute block averages from 1-minute records, aligned to clock boundaries."""
from datetime import datetime


ROLLUP_SQL = """
INSERT INTO block_15min_readings
    (station_id, monitoring_type, parameter_code, unit, block_start, block_end,
     value, valid_minutes, total_minutes, status_code, computed_at)
SELECT
    m.station_id,
    MAX(m.monitoring_type),
    m.parameter_code,
    MAX(m.unit),
    m.block_start,
    m.block_start + INTERVAL '15 minutes',
    CASE WHEN COUNT(*) FILTER (WHERE m.status_code = 'U' AND m.value IS NOT NULL) >= %(min_fraction)s * 15
         THEN AVG(m.value) FILTER (WHERE m.status_code = 'U' AND m.value IS NOT NULL)
    END,
    COUNT(*) FILTER (WHERE m.status_code = 'U' AND m.value IS NOT NULL),
    COUNT(*),
    CASE WHEN COUNT(*) FILTER (WHERE m.status_code = 'U' AND m.value IS NOT NULL) >= %(min_fraction)s * 15
         THEN 'U' ELSE 'D' END,
    now()
FROM (
    SELECT station_id, monitoring_type, parameter_code, unit, status_code, value,
           date_bin(INTERVAL '15 minutes', minute_ts, TIMESTAMPTZ '2000-01-01 00:00:00+05:30') AS block_start
    FROM minute_readings
    WHERE minute_ts >= %(since)s AND minute_ts < %(until)s
) m
GROUP BY m.station_id, m.parameter_code, m.block_start
ON CONFLICT (station_id, parameter_code, block_start) DO UPDATE SET
    value         = EXCLUDED.value,
    valid_minutes = EXCLUDED.valid_minutes,
    total_minutes = EXCLUDED.total_minutes,
    status_code   = EXCLUDED.status_code,
    computed_at   = now();
"""


def floor_to_block(dt: datetime, minutes: int = 15) -> datetime:
    return dt.replace(minute=(dt.minute // minutes) * minutes, second=0, microsecond=0)


def refresh_15min_blocks(conn, min_fraction: float, since: datetime, until: datetime) -> None:
    with conn.cursor() as cur:
        cur.execute(ROLLUP_SQL, {"min_fraction": min_fraction, "since": since, "until": until})
    conn.commit()