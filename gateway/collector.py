"""Collector for a DAS that publishes 1-minute and 15-minute values over Modbus (read-only).

Each cycle: reads the DAS, stores each NEW 1-minute and 15-minute value once, fills
unrecoverable minute gaps as faulty (F) rows so capture percentages stay honest,
and rebuilds our 15-minute audit blocks when new minutes arrive. Every 5 minutes
it refreshes station labels; every cycle it updates collector_health.

    python -m gateway.collector config/sites/<site>.yaml [--once]

Read-only towards the DAS. All averaging happens inside the DAS; the gateway only
stores and audit-checks the completed values it publishes.
"""
from __future__ import annotations

import json
import logging
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg

from common.device_profile import SiteProfile, load_site_profile
from common.state_rules import load_data_rules
from gateway.metadata_reader import read_station_labels, store_labels
from gateway.modbus_source import ChannelReading, ModbusSource
from gateway.rollup import refresh_blocks
from gateway.settings import Settings

log = logging.getLogger("collector")
LABELS_EVERY_S = 300
MAX_GAP_FILL_MINUTES = 1440     # at most one day of F rows per gap between two observed minutes

SITE_SQL = """
INSERT INTO sites (site_id, name, state, timezone, industry_code, industry_name,
                   address, city, district, state_name, conditions, updated_at)
VALUES (%(site_id)s, %(name)s, %(state)s, %(timezone)s, %(industry_code)s,
        %(industry_name)s, %(address)s, %(city)s, %(district)s, %(state_name)s,
        %(conditions)s::jsonb, now())
ON CONFLICT (site_id) DO UPDATE SET
    name          = EXCLUDED.name,
    state         = EXCLUDED.state,
    timezone      = EXCLUDED.timezone,
    industry_code = EXCLUDED.industry_code,
    industry_name = EXCLUDED.industry_name,
    address       = EXCLUDED.address,
    city          = EXCLUDED.city,
    district      = EXCLUDED.district,
    state_name    = EXCLUDED.state_name,
    conditions    = EXCLUDED.conditions,
    updated_at    = now();
"""

# Used only when the database has not had sql/migrate_add_company_info.sql applied yet.
SITE_SQL_LEGACY = """
INSERT INTO sites (site_id, name, state, timezone, industry_code, updated_at)
VALUES (%(site_id)s, %(name)s, %(state)s, %(timezone)s, %(industry_code)s, now())
ON CONFLICT (site_id) DO UPDATE SET
    name          = EXCLUDED.name,
    state         = EXCLUDED.state,
    timezone      = EXCLUDED.timezone,
    industry_code = EXCLUDED.industry_code,
    updated_at    = now();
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

HEALTH_SQL = """
INSERT INTO collector_health
    (site_id, device, last_cycle_at, last_ok_at, last_error,
     heartbeat, minute_seq, missed_minutes, faulty_channels)
VALUES
    (%(site_id)s, %(device)s, now(),
     CASE WHEN %(ok)s THEN now() ELSE NULL END, %(error)s,
     %(heartbeat)s, %(minute_seq)s, %(missed_minutes)s, %(faulty_channels)s)
ON CONFLICT (site_id, device) DO UPDATE SET
    last_cycle_at   = now(),
    last_ok_at      = COALESCE(EXCLUDED.last_ok_at, collector_health.last_ok_at),
    last_error      = EXCLUDED.last_error,
    heartbeat       = COALESCE(EXCLUDED.heartbeat, collector_health.heartbeat),
    minute_seq      = COALESCE(EXCLUDED.minute_seq, collector_health.minute_seq),
    missed_minutes  = collector_health.missed_minutes + EXCLUDED.missed_minutes,
    faulty_channels = EXCLUDED.faulty_channels;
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


def _usable(value, code: str):
    if code == "U" and value is not None:
        return value, "U"
    return None, ("F" if code == "U" else code)


def load_seen(conn, site_id: str, seen: SeenValues) -> None:
    """Prime SeenValues from the database so gaps across a restart are still detected."""
    with conn.cursor() as cur:
        cur.execute(LAST_MINUTE_SQL, (site_id,))
        for station_id, parameter, minute_ts in cur.fetchall():
            seen.minute[(station_id, parameter)] = minute_ts
        cur.execute(LAST_BLOCK_SQL, (site_id,))
        for station_id, parameter, block_start, value, status_code in cur.fetchall():
            seen.block[(station_id, parameter)] = (block_start, value, status_code)


def store_site(conn, site: SiteProfile) -> None:
    industry_code = site.industries[0][:20] if site.industries else None
    legacy_params = {
        "site_id": site.site_id, "name": site.name, "state": site.state,
        "timezone": site.timezone, "industry_code": industry_code,
    }
    params = {
        **legacy_params,
        "industry_name": site.industry_name or None,
        "address": site.address or None,
        "city": site.city or None,
        "district": site.district or None,
        "state_name": site.state_name or None,
        "conditions": json.dumps(site.conditions or {}, default=str),
    }
    try:
        with conn.cursor() as cur:
            cur.execute(SITE_SQL, params)
    except psycopg.errors.UndefinedColumn:
        # Backward-compatible: older database without the additive company columns.
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(SITE_SQL_LEGACY, legacy_params)
    conn.commit()


def store_health(conn, site: SiteProfile, *, ok: bool, error: str | None,
                 heartbeat=None, minute_seq=None, missed_minutes: int = 0,
                 faulty_channels: int = 0) -> None:
    with conn.cursor() as cur:
        cur.execute(HEALTH_SQL, {
            "site_id": site.site_id, "device": site.device, "ok": ok, "error": error,
            "heartbeat": heartbeat, "minute_seq": minute_seq,
            "missed_minutes": missed_minutes, "faulty_channels": faulty_channels,
        })
    conn.commit()


def _missing_minute_rows(base: dict, prev: datetime, current: datetime) -> list:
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


def store_new_values(conn, readings: list[ChannelReading], block_minutes: int,
                     seen: SeenValues, site_id: str) -> dict:
    minutes, blocks, gap_events, gap_rows = [], [], 0, 0
    for r in readings:
        key = (r.station_id, r.parameter)
        base = {"site_id": site_id, "station_id": r.station_id, "station_type": r.station_type,
                "parameter": r.parameter, "unit": r.unit}

        if r.minute_start is not None and seen.minute.get(key) != r.minute_start:
            prev = seen.minute.get(key)
            if prev is None or r.minute_start > prev:
                if prev is not None and r.minute_start - prev > timedelta(minutes=1):
                    gap_events += 1
                    missing = _missing_minute_rows(base, prev, r.minute_start)
                    gap_rows += len(missing)
                    minutes.extend(missing)
                value, status = _usable(r.minute_value, r.minute_status)
                minutes.append({**base, "minute_ts": r.minute_start, "value": value,
                                "status": status, "valid": 1 if status == "U" else 0})
                seen.minute[key] = r.minute_start

        if r.block_start is not None:
            value, status = _usable(r.block_value, r.block_status)
            signature = (r.block_start, value, status)
            if seen.block.get(key) != signature:
                blocks.append({**base, "block_start": r.block_start,
                               "block_end": r.block_start + timedelta(minutes=block_minutes),
                               "value": value, "status": status})
                seen.block[key] = signature

    with conn.cursor() as cur:
        if minutes:
            cur.executemany(MINUTE_SQL, minutes)
        if blocks:
            cur.executemany(BLOCK_SQL, blocks)
    conn.commit()
    return {"minutes": len(minutes), "blocks": len(blocks),
            "gaps": gap_events, "gap_minutes": gap_rows}


def _missed_minutes(previous, current) -> int:
    """How many completed minutes the DAS advanced without us seeing them.

    The DAS minute sequence is a 16-bit counter. Re-reading it in the same minute
    (delta 0) means nothing was missed; a large backwards delta is a counter reset
    after a DAS restart, not a gap.
    """
    if previous is None or current is None:
        return 0
    delta = (int(current) - int(previous)) % 65536
    if delta > 32768:
        return 0
    return max(delta - 1, 0)


def _close(conn) -> None:
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def run(site_path: str, once: bool = False) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Settings()
    site = load_site_profile(site_path)
    rules = load_data_rules(site.timezone)
    tz = ZoneInfo(site.timezone)
    source = ModbusSource(site)
    interval = site.polling.interval_s
    seen = SeenValues()
    conn = None
    last_labels = None
    last_seq = None

    log.info("Collector started: site %s (%s) | state %s | %d channels | poll every %ss",
             site.site_id, site.name, rules.state, len(site.channels), interval)

    try:
        while True:
            started = time.monotonic()
            health = {"ok": False, "error": None, "heartbeat": None,
                      "minute_seq": None, "missed_minutes": 0,
                      "faulty_channels": len(site.channels)}
            try:
                if conn is None or conn.closed:
                    conn = psycopg.connect(cfg.db_dsn)
                    load_seen(conn, site.site_id, seen)
                    # Rebuild recent audit blocks in case the previous run stopped mid-block.
                    refresh_blocks(conn, rules, datetime.now(tz),
                                   cfg.block_lookback_hours, site.site_id)

                # Cheap upsert every cycle: keeps sites correct if the schema is re-applied
                # or a row is removed while the collector is running.
                store_site(conn, site)

                if last_labels is None or time.monotonic() - last_labels >= LABELS_EVERY_S:
                    try:
                        n = store_labels(conn, read_station_labels(site))
                        log.info("labels stored: %d stations", n)
                    except Exception as exc:
                        log.warning("label read failed (values continue): %s", exc)
                    last_labels = time.monotonic()

                readings = source.read_snapshot()
                result = store_new_values(conn, readings, rules.block_minutes, seen, site.site_id)
                faulty = sum(1 for r in readings if r.minute_status == "F")

                das = source.read_das_status()
                seq = das.get("minute_seq")
                missed = _missed_minutes(last_seq, seq)
                if seq is not None:
                    last_seq = seq
                if missed:
                    log.warning("DAS minute sequence jumped: %d minute(s) missed", missed)
                if das.get("errors"):
                    log.warning("DAS status registers: %s", "; ".join(das["errors"]))

                computed = 0
                if result["minutes"]:
                    computed = refresh_blocks(
                        conn, rules, datetime.now(tz), cfg.block_lookback_hours, site.site_id)

                health.update(ok=True, heartbeat=das.get("heartbeat"), minute_seq=seq,
                              missed_minutes=missed, faulty_channels=faulty)
                store_health(conn, site, **health)
                log.info("new: %d minute (%d gap-fill), %d block | gaps: %d | "
                         "faulty channels: %d | our blocks updated: %d",
                         result["minutes"] - result["gap_minutes"], result["blocks"],
                         result["gap_minutes"], result["gaps"] + missed, faulty, computed)
            except Exception as exc:
                log.error("cycle failed: %s", exc)
                health["error"] = str(exc)
                if conn is not None and not conn.closed:
                    try:
                        store_health(conn, site, **health)
                    except Exception:
                        pass
                _close(conn)
                conn = None
                source.close()

            if once:
                break
            time.sleep(max(0.0, interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        log.info("Collector stopped")
    finally:
        source.close()
        _close(conn)


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print("usage: python -m gateway.collector config/sites/<site>.yaml [--once]")
        sys.exit(1)
    run(args[0], once="--once" in args[1:])
