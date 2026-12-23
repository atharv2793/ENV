"""Collector: reads a site's DAS over Modbus (read-only) and stores its values.

Each cycle: the site's adapter (gateway/adapters) reads the DAS and returns standard
Readings (gateway/contract.py); the ingester (gateway/ingester.py) stores each NEW
1-minute and 15-minute value once and fills unrecoverable minute gaps as faulty (F)
rows so capture percentages stay honest; our 15-minute audit blocks are rebuilt when
new minutes arrive. Every 5 minutes it refreshes station labels; every cycle it
updates collector_health.

    python -m gateway.collector config/sites/<site>.yaml [--once]

Read-only towards the DAS. With the DAS-averages adapter (every current site) all
averaging happens inside the DAS; the gateway only stores and audit-checks the
completed values it publishes.
"""
from __future__ import annotations

import json
import logging
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import psycopg

from common.device_profile import SiteProfile, load_site_profile
from common.state_rules import load_data_rules
from gateway.adapters import make_adapter
from gateway.adapters.das_averages import readings_from_channel
from gateway.aggregator import aggregate, block_keys, hour_keys
from gateway.buffer import ReadingBuffer, buffer_path
from gateway.ingester import (BLOCK_SQL, LAST_BLOCK_SQL, LAST_MINUTE_SQL,  # noqa: F401 (re-exported)
                              MAX_GAP_FILL_MINUTES, MINUTE_SQL, SCHEMA_ENV20, SCHEMA_ENV21, SCHEMA_LEGACY,
                              has_env20,
                              SeenValues, load_seen, missing_minute_rows, schema_level,
                              store_readings, usable)
from gateway.metadata_reader import read_station_labels, store_labels
from gateway.modbus_source import ChannelReading
from gateway.rollup import refresh_blocks
from gateway.settings import Settings

log = logging.getLogger("collector")
LABELS_EVERY_S = 300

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


def _usable(value, code: str):
    return usable(value, code)


def _missing_minute_rows(base: dict, prev: datetime, current: datetime) -> list:
    return missing_minute_rows(base, prev, current)


def store_new_values(conn, readings: list[ChannelReading], block_minutes: int,
                     seen: SeenValues, site_id: str) -> dict:
    """Store DAS channel readings: kept for callers of the old interface."""
    standard = [x for r in readings for x in readings_from_channel(r)]
    return store_readings(conn, standard, block_minutes, seen, site_id)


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


class CollectorLoop:
    """One site's collector: read the DAS, buffer, then store (testable without a database).

    The DAS is read and buffered every cycle even when the database is down, so a database
    outage or a collector restart in between loses nothing (gateway/buffer.py).
    """

    def __init__(self, site: SiteProfile, rules, adapter, buffer: ReadingBuffer, connect,
                 block_lookback_hours: int = 2):
        self.site = site
        self.rules = rules
        self.tz = ZoneInfo(site.timezone)
        self.adapter = adapter
        self.buffer = buffer
        self.connect = connect
        self.lookback = block_lookback_hours
        self.seen = SeenValues()
        self.conn = None
        self.schema = SCHEMA_LEGACY
        self.last_labels = None
        self.last_seq = None

    def _db(self):
        if self.conn is None or self.conn.closed:
            self.conn = self.connect()
            schema = schema_level(self.conn)
            log.info("database schema: %s%s", schema,
                     "" if has_env20(schema) else
                     " (apply sql/migrations/003_env20_collector.sql for hourly values, "
                     "gap causes and raw DAS values)")
            self.schema = schema
            if self.site.das_type == "period_n" and self.site.period_minutes not in (15, 60) \
                    and schema != SCHEMA_ENV21:
                log.error("das_type period_n (%d min): apply sql/migrations/004_env21_any_period.sql; "
                          "readings wait in the disk buffer until then", self.site.period_minutes)
            if not has_env20(schema) and (block_keys(self.site) or hour_keys(self.site)) \
                    and self.site.das_type != "das_averages":
                log.warning("das_type %s: 15-minute / 1-hour values are made only with "
                            "migration 003 applied", self.site.das_type)
            self.seen = SeenValues()
            load_seen(self.conn, self.site.site_id, self.seen, schema)
            # Rebuild recent audit blocks in case the previous run stopped mid-block.
            refresh_blocks(self.conn, self.rules, datetime.now(self.tz), self.lookback,
                           self.site.site_id)
        return self.conn

    def cycle(self) -> dict:
        site = self.site
        health = {"ok": False, "error": None, "heartbeat": None, "minute_seq": None,
                  "missed_minutes": 0, "faulty_channels": len(site.channels)}
        out = {"buffered": 0, "waiting": len(self.buffer), "stored": None, "error": None}

        # 1. Read the DAS and buffer what is new (independent of the database).
        try:
            snapshot = self.adapter.read()
            out["buffered"] = self.buffer.add(snapshot.readings, now=datetime.now(self.tz))
            health["faulty_channels"] = snapshot.faulty_channels
            das = self.adapter.read_das_status()
        except Exception as exc:
            log.error("DAS read failed: %s", exc)
            self.adapter.close()
            snapshot, das = None, {}
            health["error"] = f"DAS read failed: {exc}"
        out["waiting"] = len(self.buffer)

        seq = das.get("minute_seq")
        missed = _missed_minutes(self.last_seq, seq)
        if seq is not None:
            self.last_seq = seq
        if missed:
            log.warning("DAS minute sequence jumped: %d minute(s) missed", missed)
        if das.get("errors"):
            log.warning("DAS status registers: %s", "; ".join(das["errors"]))

        # 2. Store everything waiting in the buffer.
        try:
            conn = self._db()
            # Cheap upsert every cycle: keeps sites correct if the schema is re-applied
            # or a row is removed while the collector is running.
            store_site(conn, site)
            if self.last_labels is None or time.monotonic() - self.last_labels >= LABELS_EVERY_S:
                try:
                    n = store_labels(conn, read_station_labels(site))
                    log.info("labels stored: %d stations", n)
                except Exception as exc:
                    log.warning("label read failed (values continue): %s", exc)
                self.last_labels = time.monotonic()

            waiting = self.buffer.pending()
            result = store_readings(conn, waiting, self.rules.block_minutes, self.seen,
                                    site.site_id, self.schema)
            self.buffer.clear()
            out["stored"] = result

            computed = 0
            if result["minutes"]:
                computed = refresh_blocks(conn, self.rules, datetime.now(self.tz), self.lookback,
                                          site.site_id)
            if has_env20(self.schema) and (result["minutes"] or result["blocks"]
                                           or result["hours"] or result.get("periods")):
                made = aggregate(conn, site, self.rules, datetime.now(self.tz), self.lookback,
                                 with_periods=self.schema == SCHEMA_ENV21)
                out["made"] = made
            if snapshot is not None:
                health.update(ok=True, heartbeat=das.get("heartbeat"), minute_seq=seq,
                              missed_minutes=missed)
            store_health(conn, site, **health)
            log.info("new: %d minute (%d gap-fill), %d block, %d hour, %d N-min | gaps: %d | refused: %d | "
                     "faulty channels: %d | our blocks updated: %d | from buffer: %d",
                     result["minutes"] - result["gap_minutes"], result["gap_minutes"],
                     result["blocks"], result["hours"], result.get("periods", 0),
                     result["gaps"] + missed,
                     result["rejected"], health["faulty_channels"], computed, len(waiting))
        except Exception as exc:
            log.error("database step failed (%d reading(s) kept in the buffer): %s",
                      len(self.buffer), exc)
            out["error"] = str(exc)
            health["error"] = health["error"] or str(exc)
            if self.conn is not None and not self.conn.closed:
                try:
                    self.conn.rollback()
                    store_health(self.conn, site, **health)
                except Exception:
                    pass
            _close(self.conn)
            self.conn = None
        out["waiting"] = len(self.buffer)
        return out

    def close(self) -> None:
        self.adapter.close()
        _close(self.conn)


def run(site_path: str, once: bool = False) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Settings()
    site = load_site_profile(site_path)
    rules = load_data_rules(site.timezone)
    adapter = make_adapter(site, rules)
    buffer = ReadingBuffer(buffer_path(cfg.buffer_dir, site.site_id), cfg.buffer_max_days)
    loop = CollectorLoop(site, rules, adapter, buffer, lambda: psycopg.connect(cfg.db_dsn),
                         cfg.block_lookback_hours)
    interval = site.polling.interval_s

    log.info("Collector started: site %s (%s) | %d channels | %s adapter | poll every %ss | "
             "buffer %s (%d waiting)", site.site_id, site.name, len(site.channels), adapter.kind,
             interval, buffer.path, len(buffer))
    try:
        while True:
            started = time.monotonic()
            loop.cycle()
            if once:
                break
            time.sleep(max(0.0, interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        log.info("Collector stopped")
    finally:
        loop.close()


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print("usage: python -m gateway.collector config/sites/<site>.yaml [--once]")
        sys.exit(1)
    run(args[0], once="--once" in args[1:])
