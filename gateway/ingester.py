"""Stores standard Readings (gateway.contract) in PostgreSQL.

Device-independent: it never sees registers, only Readings, so every adapter shares it.

- each new 1-minute value is written once; an older or repeated minute is skipped
- minutes missed between two observed minutes are written as faulty (F) rows, so
  capture percentages stay honest
- each 15-minute value is written once, and again only when the DAS changes it
- only U values keep a number (the database allows a value only with status U)

With migration 003 (sql/migrations/003_env20_collector.sql) applied it also keeps the DAS's
own number for every flag (das_value), the source, sequence, raw status and read time,
stores 1-hour values, records each gap with a cause, and keeps refused readings with the
reason. Without it, it writes exactly what it always wrote (schema_level() decides).
A value made by the collector never replaces one the DAS published.

With migration 004 (sql/migrations/004_env21_any_period.sql) it also stores the averages of
a DAS that publishes every N minutes (das_period_values). Without it such readings are not
dropped: the database step fails with a clear message and they wait in the disk buffer.
"""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta, timezone

from common.periods import is_other_period
from gateway.contract import PERIOD_1HOUR, PERIOD_1MIN, PERIOD_15MIN, Reading, period_minutes

log = logging.getLogger("ingester")

MAX_GAP_FILL_MINUTES = 1440     # at most one day of F rows per gap between two observed minutes
FUTURE_TOLERANCE = timedelta(minutes=5)   # DAS clock may run a little ahead of ours

SCHEMA_LEGACY = "legacy"        # tables as in sql/schema.sql (+ 001/002)
SCHEMA_ENV20 = "env20"          # migration 003 applied
SCHEMA_ENV21 = "env21"          # migrations 003 and 004 applied


def has_env20(schema: str) -> bool:
    """Migration 003's tables and columns are there (also true once 004 is applied)."""
    return schema in (SCHEMA_ENV20, SCHEMA_ENV21)


class MigrationNeeded(RuntimeError):
    """Readings that have no table yet; they stay in the disk buffer."""

SCHEMA_SQL = """
SELECT table_name, column_name
FROM information_schema.columns
WHERE table_schema = current_schema()
  AND ((table_name IN ('minute_values', 'das_block_values') AND column_name = 'das_value')
       OR (table_name IN ('hourly_values', 'ingestion_gaps', 'rejected_readings',
                          'das_period_values', 'period_values')
           AND column_name = 'id'));
"""

MINUTE_SQL = """
INSERT INTO minute_values
    (site_id, station_id, station_type, parameter_code, unit, minute_ts, value,
     valid_samples, expected_samples, status_code, computed_at)
VALUES
    (%(site_id)s, %(station_id)s, %(station_type)s, %(parameter)s, %(unit)s, %(minute_ts)s, %(value)s,
     %(valid)s, 1, %(status)s, now())
ON CONFLICT (site_id, station_id, parameter_code, minute_ts) DO UPDATE SET
    station_type     = EXCLUDED.station_type,
    unit             = EXCLUDED.unit,
    value            = EXCLUDED.value,
    valid_samples    = EXCLUDED.valid_samples,
    expected_samples = EXCLUDED.expected_samples,
    status_code      = EXCLUDED.status_code,
    computed_at      = now();
"""

BLOCK_SQL = """
INSERT INTO das_block_values
    (site_id, station_id, station_type, parameter_code, unit, block_start, block_end,
     value, status_code, computed_at)
VALUES
    (%(site_id)s, %(station_id)s, %(station_type)s, %(parameter)s, %(unit)s, %(block_start)s, %(block_end)s,
     %(value)s, %(status)s, now())
ON CONFLICT (site_id, station_id, parameter_code, block_start) DO UPDATE SET
    station_type = EXCLUDED.station_type,
    unit         = EXCLUDED.unit,
    block_end    = EXCLUDED.block_end,
    value        = EXCLUDED.value,
    status_code  = EXCLUDED.status_code,
    computed_at  = now();
"""

# --- migration 003: same rows plus provenance; a collector value never replaces a DAS value
MINUTE_SQL_ENV20 = """
INSERT INTO minute_values
    (site_id, station_id, station_type, parameter_code, unit, minute_ts, value,
     valid_samples, expected_samples, status_code, computed_at,
     das_value, source, sequence, raw_status, received_at)
VALUES
    (%(site_id)s, %(station_id)s, %(station_type)s, %(parameter)s, %(unit)s, %(minute_ts)s, %(value)s,
     %(valid)s, 1, %(status)s, now(),
     %(das_value)s, %(source)s, %(sequence)s, %(raw_status)s, %(received_at)s)
ON CONFLICT (site_id, station_id, parameter_code, minute_ts) DO UPDATE SET
    station_type     = EXCLUDED.station_type,
    unit             = EXCLUDED.unit,
    value            = EXCLUDED.value,
    valid_samples    = EXCLUDED.valid_samples,
    expected_samples = EXCLUDED.expected_samples,
    status_code      = EXCLUDED.status_code,
    das_value        = EXCLUDED.das_value,
    source           = EXCLUDED.source,
    sequence         = EXCLUDED.sequence,
    raw_status       = EXCLUDED.raw_status,
    received_at      = EXCLUDED.received_at,
    computed_at      = now()
WHERE minute_values.source <> 'das' OR EXCLUDED.source = 'das';
"""

BLOCK_SQL_ENV20 = """
INSERT INTO das_block_values
    (site_id, station_id, station_type, parameter_code, unit, block_start, block_end,
     value, status_code, computed_at, das_value, source, sequence, raw_status, received_at)
VALUES
    (%(site_id)s, %(station_id)s, %(station_type)s, %(parameter)s, %(unit)s, %(block_start)s, %(block_end)s,
     %(value)s, %(status)s, now(), %(das_value)s, %(source)s, %(sequence)s, %(raw_status)s, %(received_at)s)
ON CONFLICT (site_id, station_id, parameter_code, block_start) DO UPDATE SET
    station_type = EXCLUDED.station_type,
    unit         = EXCLUDED.unit,
    block_end    = EXCLUDED.block_end,
    value        = EXCLUDED.value,
    status_code  = EXCLUDED.status_code,
    das_value    = EXCLUDED.das_value,
    source       = EXCLUDED.source,
    sequence     = EXCLUDED.sequence,
    raw_status   = EXCLUDED.raw_status,
    received_at  = EXCLUDED.received_at,
    computed_at  = now()
WHERE das_block_values.source <> 'das' OR EXCLUDED.source = 'das';
"""

HOUR_SQL = """
INSERT INTO hourly_values
    (site_id, station_id, station_type, parameter_code, unit, hour_start, hour_end,
     value, das_value, status_code, valid_blocks, total_blocks, source, sequence,
     raw_status, received_at, computed_at)
VALUES
    (%(site_id)s, %(station_id)s, %(station_type)s, %(parameter)s, %(unit)s, %(hour_start)s, %(hour_end)s,
     %(value)s, %(das_value)s, %(status)s, %(valid_blocks)s, %(total_blocks)s, %(source)s, %(sequence)s,
     %(raw_status)s, %(received_at)s, now())
ON CONFLICT (site_id, station_id, parameter_code, hour_start) DO UPDATE SET
    station_type = EXCLUDED.station_type,
    unit         = EXCLUDED.unit,
    hour_end     = EXCLUDED.hour_end,
    value        = EXCLUDED.value,
    das_value    = EXCLUDED.das_value,
    status_code  = EXCLUDED.status_code,
    valid_blocks = EXCLUDED.valid_blocks,
    total_blocks = EXCLUDED.total_blocks,
    source       = EXCLUDED.source,
    sequence     = EXCLUDED.sequence,
    raw_status   = EXCLUDED.raw_status,
    received_at  = EXCLUDED.received_at,
    computed_at  = now()
WHERE hourly_values.source <> 'das' OR EXCLUDED.source = 'das';
"""

GAP_SQL = """
INSERT INTO ingestion_gaps
    (site_id, station_id, parameter_code, period, gap_start, gap_end, missing, cause)
VALUES
    (%(site_id)s, %(station_id)s, %(parameter)s, %(period)s, %(gap_start)s, %(gap_end)s,
     %(missing)s, %(cause)s)
ON CONFLICT (site_id, station_id, parameter_code, period, gap_start) DO NOTHING;
"""

REJECT_SQL = """
INSERT INTO rejected_readings
    (site_id, station_id, parameter_code, period, reading_start, reason, payload)
VALUES
    (%(site_id)s, %(station_id)s, %(parameter)s, %(period)s, %(start)s, %(reason)s, %(payload)s::jsonb);
"""

LAST_HOUR_SQL = """
SELECT DISTINCT ON (station_id, parameter_code)
       station_id, parameter_code, hour_start, value, status_code
FROM hourly_values
WHERE site_id = %s
ORDER BY station_id, parameter_code, hour_start DESC;
"""

PERIOD_SQL = """
INSERT INTO das_period_values
    (site_id, station_id, station_type, parameter_code, unit, period_minutes, period_start,
     period_end, value, das_value, status_code, source, sequence, raw_status, received_at,
     computed_at)
VALUES
    (%(site_id)s, %(station_id)s, %(station_type)s, %(parameter)s, %(unit)s, %(period_minutes)s,
     %(period_start)s, %(period_end)s, %(value)s, %(das_value)s, %(status)s, %(source)s,
     %(sequence)s, %(raw_status)s, %(received_at)s, now())
ON CONFLICT (site_id, station_id, parameter_code, period_minutes, period_start) DO UPDATE SET
    station_type = EXCLUDED.station_type,
    unit         = EXCLUDED.unit,
    period_end   = EXCLUDED.period_end,
    value        = EXCLUDED.value,
    das_value    = EXCLUDED.das_value,
    status_code  = EXCLUDED.status_code,
    source       = EXCLUDED.source,
    sequence     = EXCLUDED.sequence,
    raw_status   = EXCLUDED.raw_status,
    received_at  = EXCLUDED.received_at,
    computed_at  = now()
WHERE das_period_values.source <> 'das' OR EXCLUDED.source = 'das';
"""

LAST_PERIOD_SQL = """
SELECT DISTINCT ON (station_id, parameter_code, period_minutes)
       station_id, parameter_code, period_minutes, period_start, value, status_code
FROM das_period_values
WHERE site_id = %s
ORDER BY station_id, parameter_code, period_minutes, period_start DESC;
"""

LAST_MINUTE_SQL = """
SELECT station_id, parameter_code, MAX(minute_ts)
FROM minute_values
WHERE site_id = %s
GROUP BY station_id, parameter_code;
"""

LAST_BLOCK_SQL = """
SELECT DISTINCT ON (station_id, parameter_code)
       station_id, parameter_code, block_start, value, status_code
FROM das_block_values
WHERE site_id = %s
ORDER BY station_id, parameter_code, block_start DESC;
"""


class SeenValues:
    """Remembers what was already stored, so each DAS value is written once."""

    def __init__(self):
        self.minute: dict = {}   # (station, parameter) -> last minute_start stored
        self.block: dict = {}    # (station, parameter) -> (block_start, value, status) last stored
        self.hour: dict = {}     # (station, parameter) -> (hour_start, value, status) last stored
        self.period: dict = {}   # (station, parameter, code) -> (start, value, status): N-minute
        self.from_db: set = set()  # (station, parameter, period) primed from the database:
                                   # their next gap spans a collector restart


def schema_level(conn) -> str:
    """SCHEMA_ENV21 (003 + 004 applied), SCHEMA_ENV20 (003) or SCHEMA_LEGACY. Read-only."""
    with conn.cursor() as cur:
        cur.execute(SCHEMA_SQL)
        found = {table for table, _ in cur.fetchall()}
    needed = {"minute_values", "das_block_values", "hourly_values", "ingestion_gaps",
              "rejected_readings"}
    if not needed <= found:
        return SCHEMA_LEGACY
    return SCHEMA_ENV21 if {"das_period_values", "period_values"} <= found else SCHEMA_ENV20


def usable(value, flag: str):
    """(value, flag) as stored: a number only with U; U without a number becomes F."""
    if flag == "U" and value is not None:
        return value, "U"
    return None, ("F" if flag == "U" else flag)


def load_seen(conn, site_id: str, seen: SeenValues, schema: str = SCHEMA_LEGACY) -> None:
    """Prime SeenValues from the database so gaps across a restart are still detected."""
    with conn.cursor() as cur:
        cur.execute(LAST_MINUTE_SQL, (site_id,))
        for station_id, parameter, minute_ts in cur.fetchall():
            seen.minute[(station_id, parameter)] = minute_ts
            seen.from_db.add((station_id, parameter, PERIOD_1MIN))
        cur.execute(LAST_BLOCK_SQL, (site_id,))
        for station_id, parameter, block_start, value, status_code in cur.fetchall():
            seen.block[(station_id, parameter)] = (block_start, value, status_code)
            seen.from_db.add((station_id, parameter, PERIOD_15MIN))
        if schema == SCHEMA_ENV21:
            cur.execute(LAST_PERIOD_SQL, (site_id,))
            for station_id, parameter, minutes, start, value, status_code in cur.fetchall():
                code = f"{int(minutes)}m"
                seen.period[(station_id, parameter, code)] = (start, value, status_code)
                seen.from_db.add((station_id, parameter, code))
        if has_env20(schema):
            cur.execute(LAST_HOUR_SQL, (site_id,))
            for station_id, parameter, hour_start, value, status_code in cur.fetchall():
                seen.hour[(station_id, parameter)] = (hour_start, value, status_code)
                seen.from_db.add((station_id, parameter, PERIOD_1HOUR))


def _finite(value):
    """The number, or None when the DAS sent NaN/infinity (a float register can hold them)."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _period_minutes(period: str, block_minutes: int) -> int:
    if period == PERIOD_15MIN:
        return block_minutes
    return period_minutes(period)


def check_reading(r: Reading, block_minutes: int, now: datetime):
    """Why the reading cannot be stored, or None. Starts are checked in the DAS's local time."""
    if r.start > now + FUTURE_TOLERANCE:
        return f"start {r.start.isoformat()} is in the future"
    step = _period_minutes(r.period, block_minutes)
    t = r.start
    if t.second or t.microsecond or (t.hour * 60 + t.minute) % step:
        return f"start {t.isoformat()} is not on a {step}-minute boundary"
    return None


def missing_minute_rows(base: dict, prev: datetime, current: datetime) -> list:
    """Faulty (F) rows for minutes between two consecutive values that we never saw."""
    gap = int((current - prev).total_seconds() // 60) - 1
    if gap <= 0:
        return []
    gap = min(gap, MAX_GAP_FILL_MINUTES)
    return [{
        **base,
        "minute_ts": prev + timedelta(minutes=i),
        "value": None, "status": "F", "valid": 0,
    } for i in range(1, gap + 1)]


def _gap(base: dict, period: str, first: datetime, last: datetime, missing: int,
         seen: SeenValues, key: tuple) -> dict:
    cause = "collector_down" if (*key, period) in seen.from_db else "not_read"
    return {"site_id": base["site_id"], "station_id": base["station_id"],
            "parameter": base["parameter"], "period": period, "gap_start": first,
            "gap_end": last, "missing": missing, "cause": cause}


def store_readings(conn, readings: list, block_minutes: int, seen: SeenValues, site_id: str,
                   schema: str = SCHEMA_LEGACY, now: datetime | None = None) -> dict:
    """Write the new values among `readings` in one commit. Returns counts for the log."""
    now = now or datetime.now(timezone.utc)
    received_now = now
    env20 = has_env20(schema)
    minutes, blocks, hours, gaps, rejected = [], [], [], [], []
    periods = []
    # Checked before anything is touched, so SeenValues stays as stored
    other = sorted({r.period for r in readings if isinstance(r, Reading) and is_other_period(r.period)})
    if other and schema != SCHEMA_ENV21:
        raise MigrationNeeded(
            f"{', '.join(other)} values need sql/migrations/004_env21_any_period.sql "
            "(python -m tools.migrate_db); they are kept in the disk buffer until then")
    gap_events = gap_rows = skipped_hours = 0
    for r in readings:
        if not isinstance(r, Reading):
            raise TypeError(f"expected a Reading, got {type(r).__name__}")
        key = (r.station_id, r.parameter)
        base = {"site_id": site_id, "station_id": r.station_id, "station_type": r.station_type,
                "parameter": r.parameter, "unit": r.unit}

        reason = check_reading(r, block_minutes, now)
        if reason:
            rejected.append({"site_id": site_id, "station_id": r.station_id,
                             "parameter": r.parameter, "period": r.period, "start": r.start,
                             "reason": reason, "payload": json.dumps(r.to_dict())})
            continue

        das_value = _finite(r.value)
        value, flag = usable(das_value, r.flag)
        extra = {"das_value": das_value, "source": r.source, "sequence": r.sequence,
                 "raw_status": r.raw_status, "received_at": r.received_at or received_now}

        if r.period == PERIOD_1MIN:
            prev = seen.minute.get(key)
            if prev == r.start or (prev is not None and r.start < prev):
                continue
            if prev is not None and r.start - prev > timedelta(minutes=1):
                gap_events += 1
                missing = missing_minute_rows(base, prev, r.start)
                gap_rows += len(missing)
                if env20:
                    for row in missing:
                        row.update({"das_value": None, "source": r.source, "sequence": None,
                                    "raw_status": None, "received_at": extra["received_at"]})
                minutes.extend(missing)
                count = int((r.start - prev).total_seconds() // 60) - 1
                gaps.append(_gap(base, PERIOD_1MIN, prev + timedelta(minutes=1),
                                 r.start - timedelta(minutes=1), count, seen, key))
            row = {**base, "minute_ts": r.start, "value": value,
                   "status": flag, "valid": 1 if flag == "U" else 0}
            minutes.append({**row, **extra} if env20 else row)
            seen.minute[key] = r.start
            seen.from_db.discard((*key, PERIOD_1MIN))

        elif r.period == PERIOD_15MIN:
            signature = (r.start, value, flag)
            last = seen.block.get(key)
            if last == signature:
                continue
            step = timedelta(minutes=block_minutes)
            if last is not None and r.start - last[0] > step:
                count = int((r.start - last[0]) / step) - 1
                gaps.append(_gap(base, PERIOD_15MIN, last[0] + step, r.start - step,
                                 count, seen, key))
            row = {**base, "block_start": r.start, "block_end": r.start + step,
                   "value": value, "status": flag}
            blocks.append({**row, **extra} if env20 else row)
            seen.block[key] = signature
            seen.from_db.discard((*key, PERIOD_15MIN))

        elif r.period == PERIOD_1HOUR:
            if not env20:
                skipped_hours += 1          # no table for them before migration 003
                continue
            signature = (r.start, value, flag)
            last = seen.hour.get(key)
            if last == signature:
                continue
            step = timedelta(hours=1)
            if last is not None and r.start - last[0] > step:
                count = int((r.start - last[0]) / step) - 1
                gaps.append(_gap(base, PERIOD_1HOUR, last[0] + step, r.start - step,
                                 count, seen, key))
            hours.append({**base, **extra, "hour_start": r.start, "hour_end": r.start + step,
                          "value": value, "status": flag,
                          "valid_blocks": None, "total_blocks": None})
            seen.hour[key] = signature
            seen.from_db.discard((*key, PERIOD_1HOUR))

        else:                               # an N-minute DAS value (migration 004)
            n = period_minutes(r.period)
            pkey = (*key, r.period)
            signature = (r.start, value, flag)
            last = seen.period.get(pkey)
            if last == signature:
                continue
            step = timedelta(minutes=n)
            if last is not None and r.start - last[0] > step:
                count = int((r.start - last[0]) / step) - 1
                gaps.append(_gap(base, r.period, last[0] + step, r.start - step,
                                 count, seen, key))
            periods.append({**base, **extra, "period_minutes": n, "period_start": r.start,
                            "period_end": r.start + step, "value": value, "status": flag})
            seen.period[pkey] = signature
            seen.from_db.discard(pkey)

    for item in rejected:
        log.warning("refused %s %s %s: %s", item["station_id"], item["parameter"],
                    item["period"], item["reason"])
    if skipped_hours:
        log.warning("%d hourly value(s) not stored: apply sql/migrations/003_env20_collector.sql",
                    skipped_hours)

    with conn.cursor() as cur:
        if minutes:
            cur.executemany(MINUTE_SQL_ENV20 if env20 else MINUTE_SQL, minutes)
        if blocks:
            cur.executemany(BLOCK_SQL_ENV20 if env20 else BLOCK_SQL, blocks)
        if env20 and hours:
            cur.executemany(HOUR_SQL, hours)
        if periods:
            cur.executemany(PERIOD_SQL, periods)
        if env20 and gaps:
            cur.executemany(GAP_SQL, gaps)
        if env20 and rejected:
            cur.executemany(REJECT_SQL, rejected)
    conn.commit()
    return {"minutes": len(minutes), "blocks": len(blocks), "hours": len(hours),
            "periods": len(periods),
            "gaps": gap_events, "gap_minutes": gap_rows, "rejected": len(rejected)}
