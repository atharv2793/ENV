"""Uploads the DAS's completed 15-minute values to the state board portal (MPCB / CPCB).

    python -m gateway.uploader <site_id> [--once] [--dry-run]     (site from the database)

The uploader never computes values: it submits rows from das_block_values, the exact
15-minute values the DAS published. Each block is attempted until the portal accepts
it (or UPLOAD_MAX_ATTEMPTS is reached); progress is recorded in upload_log.

Portal endpoints and credentials vary by vendor/board, so configure them through
environment variables:

    UPLOAD_URL             portal endpoint (POST, JSON body)
    UPLOAD_API_KEY         optional API key/token
    UPLOAD_AUTH_HEADER     default Authorization
    UPLOAD_AUTH_PREFIX     default "Bearer "
    UPLOAD_INTERVAL_S      default 900 (15 minutes)
    UPLOAD_LAG_MINUTES     default 2 (wait for the DAS block to settle)
    UPLOAD_TIMEOUT_S       default 20
    UPLOAD_BATCH_SIZE      default 200 blocks per request
    UPLOAD_MAX_ATTEMPTS    default 5

The JSON body is:

    {"site_id": "...", "site_name": "...", "state": "...", "timezone": "...",
     "generated_at": "...", "blocks": [
       {"station_id": "...", "station_type": "STACK", "parameter_code": "PM",
        "unit": "mg/Nm3", "block_start": "...", "block_end": "...",
        "value": 111.4, "status": "U"}, ...]}
"""
from __future__ import annotations

import json
import logging
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

import psycopg

from common.device_profile import SiteProfile
from gateway.settings import Settings

log = logging.getLogger("uploader")

PENDING_SQL = """
SELECT d.site_id, d.station_id, d.station_type, d.parameter_code, d.unit,
       d.block_start, d.block_end, d.value, d.status_code
FROM das_block_values d
LEFT JOIN upload_log l
       ON l.site_id = d.site_id
      AND l.station_id = d.station_id
      AND l.parameter_code = d.parameter_code
      AND l.block_start = d.block_start
WHERE d.site_id = %(site_id)s
  AND d.block_end <= now() - make_interval(secs => %(lag_s)s)
  AND (l.status IS NULL OR (l.status = 'failed' AND l.attempts < %(max_attempts)s))
ORDER BY d.block_start, d.station_id, d.parameter_code
LIMIT %(limit)s;
"""

MARK_SQL = """
INSERT INTO upload_log
    (site_id, station_id, parameter_code, block_start,
     status, attempts, last_error, updated_at)
VALUES
    (%(site_id)s, %(station_id)s, %(parameter_code)s, %(block_start)s,
     %(status)s, 1, %(last_error)s, now())
ON CONFLICT (site_id, station_id, parameter_code, block_start) DO UPDATE SET
    status     = EXCLUDED.status,
    attempts   = upload_log.attempts + 1,
    last_error = EXCLUDED.last_error,
    updated_at = now();
"""


def build_payload(site: SiteProfile, rows: list) -> dict:
    tz = ZoneInfo(site.timezone)
    generated = datetime.now(tz).isoformat(timespec="seconds")
    return {
        "site_id": site.site_id,
        "site_name": site.name,
        "state": site.state,
        "timezone": site.timezone,
        "generated_at": generated,
        "blocks": [{
            "station_id": r["station_id"],
            "station_type": r["station_type"],
            "parameter_code": r["parameter_code"],
            "unit": r["unit"],
            "block_start": r["block_start"].astimezone(tz).isoformat(timespec="seconds"),
            "block_end": r["block_end"].astimezone(tz).isoformat(timespec="seconds"),
            "value": r["value"],
            "status": r["status_code"],
        } for r in rows],
    }


def post_payload(url: str, payload: dict, cfg: Settings) -> tuple[bool, str | None]:
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "ocems-gateway/1.0"}
    if cfg.upload_api_key:
        headers[cfg.upload_auth_header] = f"{cfg.upload_auth_prefix}{cfg.upload_api_key}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=cfg.upload_timeout_s) as response:
            if 200 <= response.status < 300:
                return True, None
            return False, f"HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(500).decode("utf-8", errors="replace")
        except Exception:
            pass
        return False, f"HTTP {exc.code}: {detail}".strip()
    except Exception as exc:
        return False, str(exc)


def _mark(conn, rows: list, status: str, error: str | None) -> None:
    with conn.cursor() as cur:
        cur.executemany(MARK_SQL, [{
            "site_id": r["site_id"], "station_id": r["station_id"],
            "parameter_code": r["parameter_code"], "block_start": r["block_start"],
            "status": status, "last_error": error,
        } for r in rows])
    conn.commit()


def fetch_pending(conn, site_id: str, cfg: Settings) -> list:
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(PENDING_SQL, {
            "site_id": site_id,
            "lag_s": max(0.0, cfg.upload_lag_minutes * 60.0),
            "max_attempts": max(1, cfg.upload_max_attempts),
            "limit": max(1, cfg.upload_batch_size),
        })
        return list(cur.fetchall())


def upload_once(conn, site: SiteProfile, cfg: Settings, dry_run: bool = False) -> dict:
    """Upload the next batch of pending 15-minute blocks. Returns counts."""
    rows = fetch_pending(conn, site.site_id, cfg)
    if not rows:
        return {"batches": 0, "sent": 0, "failed": 0}
    payload = build_payload(site, rows)
    if dry_run:
        print(json.dumps(payload, indent=2))
        return {"batches": 0, "sent": 0, "failed": 0, "preview_blocks": len(rows)}
    if not cfg.upload_url:
        raise ValueError("UPLOAD_URL is not set (set it in the environment, or use --dry-run)")
    ok, error = post_payload(cfg.upload_url, payload, cfg)
    if ok:
        _mark(conn, rows, "sent", None)
        log.info("uploaded %d blocks (%s .. %s)",
                 len(rows), payload["blocks"][0]["block_start"], payload["blocks"][-1]["block_start"])
        return {"batches": 1, "sent": len(rows), "failed": 0}
    _mark(conn, rows, "failed", error)
    log.error("upload failed for %d blocks: %s", len(rows), error)
    return {"batches": 1, "sent": 0, "failed": len(rows), "error": error}


def run(site_id: str, once: bool = False, dry_run: bool = False) -> None:
    from storage.site_config import load_site_config
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Settings()
    site = load_site_config(site_id, cfg.db_dsn).profile
    log.info("Uploader started: site %s (%s) | every %gs | url %s",
             site.site_id, site.name, cfg.upload_interval_s,
             cfg.upload_url or "(not configured)")

    conn = None
    try:
        while True:
            started = time.monotonic()
            try:
                if conn is None or conn.closed:
                    conn = psycopg.connect(cfg.db_dsn)
                stats = upload_once(conn, site, cfg, dry_run=dry_run)
                if dry_run:
                    return
                while stats["batches"] and stats["failed"] == 0:
                    stats = upload_once(conn, site, cfg)
                    if stats["batches"] == 0:
                        break
                    log.info("batch: %d sent, %d failed", stats["sent"], stats["failed"])
                # If failure backoff applies, skip draining and wake on the next interval.
            except Exception as exc:
                log.error("upload cycle failed: %s", exc)
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                conn = None
            if once:
                break
            time.sleep(max(0.0, cfg.upload_interval_s - (time.monotonic() - started)))
    except KeyboardInterrupt:
        log.info("Uploader stopped")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print("usage: python -m gateway.uploader <site_id> [--once] [--dry-run]")
        sys.exit(1)
    run(args[0], once="--once" in args[1:], dry_run="--dry-run" in args[1:])
