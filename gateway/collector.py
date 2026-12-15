# """Collector for a DAS that already publishes 1-minute and 15-minute averages over Modbus.

# Read-only. Each cycle it reads the DAS, stores every NEW 1-minute and 15-minute value once,
# flags gaps, and recomputes our own 15-minute blocks only when new minute data arrived.

#     python -m gateway.collector config/sites/<site>.yaml
# """
# from __future__ import annotations

# import logging
# import sys
# import time
# from datetime import datetime, timedelta
# from zoneinfo import ZoneInfo

# import psycopg

# from common.device_profile import load_site_profile
# from common.state_rules import load_state
# from gateway.modbus_source import ChannelReading, ModbusSource
# from gateway.rollup import refresh_blocks
# from gateway.settings import Settings

# log = logging.getLogger("collector")

# MINUTE_SQL = """
# INSERT INTO minute_values
#     (station_id, station_type, parameter_code, unit, minute_ts, value,
#      valid_samples, expected_samples, status_code, computed_at)
# VALUES
#     (%(station_id)s, %(station_type)s, %(parameter)s, %(unit)s, %(minute_ts)s, %(value)s,
#      %(valid)s, 1, %(status)s, now())
# ON CONFLICT (station_id, parameter_code, minute_ts) DO UPDATE SET
#     station_type     = EXCLUDED.station_type,
#     unit             = EXCLUDED.unit,
#     value            = EXCLUDED.value,
#     valid_samples    = EXCLUDED.valid_samples,
#     expected_samples = EXCLUDED.expected_samples,
#     status_code      = EXCLUDED.status_code,
#     computed_at      = now();
# """

# BLOCK_SQL = """
# INSERT INTO das_block_values
#     (station_id, station_type, parameter_code, unit, block_start, block_end,
#      value, status_code, computed_at)
# VALUES
#     (%(station_id)s, %(station_type)s, %(parameter)s, %(unit)s, %(block_start)s, %(block_end)s,
#      %(value)s, %(status)s, now())
# ON CONFLICT (station_id, parameter_code, block_start) DO UPDATE SET
#     station_type = EXCLUDED.station_type,
#     unit         = EXCLUDED.unit,
#     block_end    = EXCLUDED.block_end,
#     value        = EXCLUDED.value,
#     status_code  = EXCLUDED.status_code,
#     computed_at  = now();
# """


# class SeenValues:
#     """Remembers what was already stored, so each DAS value is written once."""

#     def __init__(self):
#         self.minute: dict = {}   # (station, parameter) -> last minute_start stored
#         self.block: dict = {}    # (station, parameter) -> (block_start, value, status) last stored


# def _usable(value, code: str):
#     """Keep the value only when the DAS flag is U. Otherwise store it blank with its flag."""
#     if code == "U" and value is not None:
#         return value, "U"
#     return None, ("F" if code == "U" else code)


# def store_new_values(conn, readings: list[ChannelReading], block_minutes: int,
#                      seen: SeenValues) -> dict:
#     minutes, blocks, gaps = [], [], 0
#     for r in readings:
#         key = (r.station_id, r.parameter)
#         base = {"station_id": r.station_id, "station_type": r.station_type,
#                 "parameter": r.parameter, "unit": r.unit}

#         if r.minute_start is not None and seen.minute.get(key) != r.minute_start:
#             prev = seen.minute.get(key)
#             if prev is not None and r.minute_start - prev > timedelta(minutes=1):
#                 gaps += 1
#             value, status = _usable(r.minute_value, r.minute_status)
#             minutes.append({**base, "minute_ts": r.minute_start, "value": value,
#                             "status": status, "valid": 1 if status == "U" else 0})
#             seen.minute[key] = r.minute_start

#         if r.block_start is not None:
#             value, status = _usable(r.block_value, r.block_status)
#             signature = (r.block_start, value, status)
#             if seen.block.get(key) != signature:
#                 blocks.append({**base, "block_start": r.block_start,
#                                "block_end": r.block_start + timedelta(minutes=block_minutes),
#                                "value": value, "status": status})
#                 seen.block[key] = signature

#     with conn.cursor() as cur:
#         if minutes:
#             cur.executemany(MINUTE_SQL, minutes)
#         if blocks:
#             cur.executemany(BLOCK_SQL, blocks)
#     conn.commit()
#     return {"minutes": len(minutes), "blocks": len(blocks), "gaps": gaps}


# def _close(conn) -> None:
#     if conn is not None:
#         try:
#             conn.close()
#         except Exception:
#             pass


# def run(site_path: str) -> None:
#     logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
#     cfg = Settings()
#     site = load_site_profile(site_path)
#     rules = load_state(site.state)
#     tz = ZoneInfo(site.timezone)
#     source = ModbusSource(site)
#     interval = site.polling.interval_s
#     seen = SeenValues()
#     conn = None

#     log.info("Collector started: %s | state %s | %d channels | poll every %ss",
#              site.name, rules.state, len(site.channels), interval)

#     while True:
#         started = time.monotonic()
#         try:
#             if conn is None or conn.closed:
#                 conn = psycopg.connect(cfg.db_dsn)

#             readings = source.read_snapshot()
#             result = store_new_values(conn, readings, rules.block_minutes, seen)
#             faulty = sum(1 for r in readings if r.minute_status == "F")

#             computed = 0
#             if result["minutes"]:
#                 computed = refresh_blocks(conn, rules, datetime.now(tz), cfg.block_lookback_hours)

#             log.info("new: %d minute, %d block | gaps: %d | faulty channels: %d | our blocks updated: %d",
#                      result["minutes"], result["blocks"], result["gaps"], faulty, computed)
#         except Exception as exc:
#             log.error("cycle failed: %s", exc)
#             _close(conn)
#             conn = None

#         time.sleep(max(0.0, interval - (time.monotonic() - started)))


# if __name__ == "__main__":
#     if len(sys.argv) < 2:
#         print("usage: python -m gateway.collector config/sites/<site>.yaml")
#         sys.exit(1)
#     run(sys.argv[1])


"""Collector for a DAS that publishes 1-minute and 15-minute values over Modbus (read-only).

Each cycle: reads the DAS, stores each NEW 1-minute and 15-minute value once, and rebuilds our
15-minute blocks when new minutes arrive. Every 5 minutes it also refreshes the station labels
(industry, station type, process) in station_metadata.

    python -m gateway.collector config/sites/<site>.yaml
"""
from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg

from common.device_profile import load_site_profile
from common.state_rules import load_state
from gateway.metadata_reader import read_station_labels, store_labels
from gateway.modbus_source import ChannelReading, ModbusSource
from gateway.rollup import refresh_blocks
from gateway.settings import Settings

log = logging.getLogger("collector")
LABELS_EVERY_S = 300

MINUTE_SQL = """
INSERT INTO minute_values
    (station_id, station_type, parameter_code, unit, minute_ts, value,
     valid_samples, expected_samples, status_code, computed_at)
VALUES
    (%(station_id)s, %(station_type)s, %(parameter)s, %(unit)s, %(minute_ts)s, %(value)s,
     %(valid)s, 1, %(status)s, now())
ON CONFLICT (station_id, parameter_code, minute_ts) DO UPDATE SET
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
    (station_id, station_type, parameter_code, unit, block_start, block_end,
     value, status_code, computed_at)
VALUES
    (%(station_id)s, %(station_type)s, %(parameter)s, %(unit)s, %(block_start)s, %(block_end)s,
     %(value)s, %(status)s, now())
ON CONFLICT (station_id, parameter_code, block_start) DO UPDATE SET
    station_type = EXCLUDED.station_type,
    unit         = EXCLUDED.unit,
    block_end    = EXCLUDED.block_end,
    value        = EXCLUDED.value,
    status_code  = EXCLUDED.status_code,
    computed_at  = now();
"""


class SeenValues:
    """Remembers what was already stored, so each DAS value is written once."""

    def __init__(self):
        self.minute: dict = {}
        self.block: dict = {}


def _usable(value, code: str):
    if code == "U" and value is not None:
        return value, "U"
    return None, ("F" if code == "U" else code)


def store_new_values(conn, readings: list[ChannelReading], block_minutes: int,
                     seen: SeenValues) -> dict:
    minutes, blocks, gaps = [], [], 0
    for r in readings:
        key = (r.station_id, r.parameter)
        base = {"station_id": r.station_id, "station_type": r.station_type,
                "parameter": r.parameter, "unit": r.unit}

        if r.minute_start is not None and seen.minute.get(key) != r.minute_start:
            prev = seen.minute.get(key)
            if prev is not None and r.minute_start - prev > timedelta(minutes=1):
                gaps += 1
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
    return {"minutes": len(minutes), "blocks": len(blocks), "gaps": gaps}


def _close(conn) -> None:
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def run(site_path: str) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Settings()
    site = load_site_profile(site_path)
    rules = load_state(site.state)
    tz = ZoneInfo(site.timezone)
    source = ModbusSource(site)
    interval = site.polling.interval_s
    seen = SeenValues()
    conn = None
    last_labels = None

    log.info("Collector started: %s | state %s | %d channels | poll every %ss",
             site.name, rules.state, len(site.channels), interval)

    while True:
        started = time.monotonic()
        try:
            if conn is None or conn.closed:
                conn = psycopg.connect(cfg.db_dsn)

            if last_labels is None or time.monotonic() - last_labels >= LABELS_EVERY_S:
                try:
                    n = store_labels(conn, read_station_labels(source, site))
                    log.info("labels stored: %d stations", n)
                except Exception as exc:
                    log.warning("label read failed (values continue): %s", exc)
                last_labels = time.monotonic()

            readings = source.read_snapshot()
            result = store_new_values(conn, readings, rules.block_minutes, seen)
            faulty = sum(1 for r in readings if r.minute_status == "F")

            computed = 0
            if result["minutes"]:
                computed = refresh_blocks(conn, rules, datetime.now(tz), cfg.block_lookback_hours)

            log.info("new: %d minute, %d block | gaps: %d | faulty channels: %d | our blocks updated: %d",
                     result["minutes"], result["blocks"], result["gaps"], faulty, computed)
        except Exception as exc:
            log.error("cycle failed: %s", exc)
            _close(conn)
            conn = None

        time.sleep(max(0.0, interval - (time.monotonic() - started)))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: python -m gateway.collector config/sites/<site>.yaml")
        sys.exit(1)
    run(sys.argv[1])