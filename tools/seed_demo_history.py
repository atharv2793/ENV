"""TEST DATA ONLY: write simulated history of DAS 15-minute values for one site, so the
Compliance Report's Period report / Year-on-year tabs can be tried before months of real data exist.

    python -m tools.seed_demo_history --site zz_sugar_two_stacks --days 400     (site from the database)
    python -m tools.seed_demo_history --site zz_sugar_two_stacks --clear

* Writes das_block_values rows for the site's own channels, for the N days before today.
* Never overwrites anything: a block that already has a value is skipped.
* Every row it writes has computed_at = 2000-01-01 00:00 UTC. That marker is how --clear
  finds and deletes exactly these rows (and nothing the collector stored).
* Values are random around the catalogue limit (most days below, a few days above), with
  some calibration / maintenance / fault blocks. They are NOT measurements.
"""
from __future__ import annotations

import argparse
import random
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gateway.settings import Settings
from regulatory.limits import site_channel_limits
from tools.dashboard_data import FLOW_PARAMETERS

SEED_MARKER = datetime(2000, 1, 1, tzinfo=timezone.utc)
BLOCK = timedelta(minutes=15)


def _baseline(ch, limit) -> tuple[float, float]:
    """(typical value, day-to-day spread) for a channel."""
    if str(ch.parameter).upper() in FLOW_PARAMETERS:
        unit = str(ch.unit).lower()
        hourly = "/h" in unit or "/hr" in unit
        if str(ch.station_type).upper() == "EFFLUENT":      # ETP outlet: tens of m3/h
            return (40.0 if hourly else 960.0), 0.15
        return (250000.0 if hourly else 1000.0), 0.10
    if limit.min is not None and limit.max is not None:
        return (limit.min + limit.max) / 2, 0.04
    if limit.max is not None:
        return 0.6 * limit.max, 0.18
    if ch.min_val is not None and ch.max_val is not None:
        return (ch.min_val + ch.max_val) / 2, 0.10
    return 50.0, 0.15


def generate(profile, limits, days: int, today):
    tz = ZoneInfo(profile.timezone)
    rnd = random.Random(f"{profile.site_id}-demo")
    first = today - timedelta(days=days)
    for ch in profile.channels:
        lim = limits.get((ch.station_id, ch.parameter))
        base, spread = _baseline(ch, lim) if lim is not None else (50.0, 0.15)
        is_flow = str(ch.parameter).upper() in FLOW_PARAMETERS
        day = first
        while day < today:
            older = (today - day).days > 365          # previous year a little higher
            level = base * (1.08 if older else 1.0) * max(0.3, rnd.gauss(1.0, spread))
            if not is_flow and lim is not None and lim.max is not None and lim.min is None \
                    and rnd.random() < 0.05:
                level = lim.max * rnd.uniform(1.05, 1.6)   # an upset day
            elif not is_flow and lim is not None and lim.min is not None and lim.max is not None \
                    and rnd.random() < 0.04:                # range (pH): a low or a high day
                level = (lim.min * rnd.uniform(0.85, 0.97) if rnd.random() < 0.5
                         else lim.max * rnd.uniform(1.02, 1.12))
            calib_hour = rnd.randrange(24) if day.weekday() == 0 else None
            maint = rnd.random() < 0.01
            start = datetime.combine(day, time.min, tzinfo=tz)
            for i in range(96):
                ts = start + i * BLOCK
                status, value = "U", None
                if maint and 32 <= i < 56:
                    status = "M"
                elif calib_hour is not None and calib_hour * 4 <= i < calib_hour * 4 + 4:
                    status = "C"
                elif rnd.random() < 0.01:
                    status = "F"
                if status == "U":
                    value = round(max(0.0, level * rnd.gauss(1.0, 0.05)), 3)
                yield (profile.site_id, ch.station_id, ch.station_type, ch.parameter, ch.unit,
                       ts, ts + BLOCK, value, status, SEED_MARKER)
            day += timedelta(days=1)


def seed(site, days: int, dsn: str) -> int:
    import psycopg
    from storage.site_config import load_site_config
    cfg = load_site_config(site, dsn)
    profile = cfg.profile
    limits = site_channel_limits(cfg, profile=profile)
    today = datetime.now(ZoneInfo(profile.timezone)).date()
    cols = ("site_id, station_id, station_type, parameter_code, unit, block_start, block_end, "
            "value, status_code, computed_at")
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE seed_blocks (LIKE das_block_values INCLUDING DEFAULTS) ON COMMIT DROP")
        with cur.copy(f"COPY seed_blocks ({cols}) FROM STDIN") as cp:
            for row in generate(profile, limits, days, today):
                cp.write_row(row)
        cur.execute(f"INSERT INTO das_block_values ({cols}) SELECT {cols} FROM seed_blocks "
                    "ON CONFLICT (site_id, station_id, parameter_code, block_start) DO NOTHING")
        n = cur.rowcount
        conn.commit()
    return n


def clear(site, dsn: str) -> int:
    import psycopg
    from storage.site_config import load_site_config
    profile = load_site_config(site, dsn).profile
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM das_block_values WHERE site_id = %s AND computed_at = %s",
                    (profile.site_id, SEED_MARKER))
        n = cur.rowcount
        conn.commit()
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--site", required=True, help="site file or factory folder")
    ap.add_argument("--days", type=int, default=400, help="days of history before today (default 400)")
    ap.add_argument("--dsn", default=None, help="PostgreSQL DSN (default: DB_DSN setting)")
    ap.add_argument("--clear", action="store_true", help="delete the test rows written by this script")
    args = ap.parse_args()
    dsn = args.dsn or Settings().db_dsn
    if args.clear:
        print(f"deleted {clear(args.site, dsn)} test rows")
    else:
        print(f"inserted {seed(args.site, args.days, dsn)} test rows (marked computed_at = {SEED_MARKER:%Y-%m-%d})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
