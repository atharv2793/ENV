"""Station labels (industry, station type, process) from the site file written by onboarding.

Labels are never read from DAS registers. The database row is keyed by
(site_id, station_id), so two factories with the same station ID do not overwrite
each other.
"""
from __future__ import annotations

from common.device_profile import SiteProfile

UPSERT_SQL = """
INSERT INTO station_metadata
    (site_id, station_id, industry_name, station_type, process_name, read_at)
VALUES
    (%(site_id)s, %(station_id)s, %(industry_name)s, %(station_type)s, %(process_name)s, now())
ON CONFLICT (site_id, station_id) DO UPDATE SET
    industry_name = EXCLUDED.industry_name,
    station_type  = EXCLUDED.station_type,
    process_name  = EXCLUDED.process_name,
    read_at       = now();
"""


def labels_from_site(site: SiteProfile) -> list:
    """Labels typed in the onboarding/site file."""
    if not site.industry_name and not site.industries:
        return []
    industry = site.industry_name or ", ".join(site.industries) or site.name
    rows, seen = [], set()
    for ch in site.channels:
        if ch.station_id in seen:
            continue
        seen.add(ch.station_id)
        rows.append({"site_id": site.site_id, "station_id": ch.station_id,
                     "industry_name": industry, "station_type": ch.station_type,
                     "process_name": ch.process or site.attributes.get("process", "")})
    return rows


def read_station_labels(site: SiteProfile) -> list:
    """One label row per station, from the labels stored in the site file by onboarding."""
    rows = labels_from_site(site)
    if rows:
        return rows
    raise ValueError(f"site '{site.site_id}' has no industry/industry_name label")


def store_labels(conn, rows: list) -> int:
    if not rows:
        return 0
    with conn.cursor() as cur:
        cur.executemany(UPSERT_SQL, rows)
    conn.commit()
    return len(rows)
