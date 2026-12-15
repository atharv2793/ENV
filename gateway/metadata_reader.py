"""Reads industry and station labels from the DAS and stores them in station_metadata.

The register layout is the simulator's (das_simulator/metadata_map.py). A real logger with its
own labels would need its own map here, written from its vendor document.
Read-only: this module never writes to the DAS.
"""
from __future__ import annotations

from das_simulator import metadata_map as mm
from common.device_profile import SiteProfile
from gateway.modbus_source import ModbusSource

UPSERT_SQL = """
INSERT INTO station_metadata (station_id, industry_name, station_type, process_name, read_at)
VALUES (%(station_id)s, %(industry_name)s, %(station_type)s, %(process_name)s, now())
ON CONFLICT (station_id) DO UPDATE SET
    industry_name = EXCLUDED.industry_name,
    station_type  = EXCLUDED.station_type,
    process_name  = EXCLUDED.process_name,
    read_at       = now();
"""


def labels_from_site(site: SiteProfile) -> list:
    """Labels typed in the onboarding/site file, for a real DAS with no metadata registers."""
    if not site.industry_name and not site.industries:
        return []
    industry = site.industry_name or ", ".join(site.industries) or site.name
    rows, seen = [], set()
    for ch in site.channels:
        if ch.station_id in seen:
            continue
        seen.add(ch.station_id)
        rows.append({"station_id": ch.station_id, "industry_name": industry,
                     "station_type": ch.station_type,
                     "process_name": ch.process or ""})
    return rows


def read_station_labels(source: ModbusSource, site: SiteProfile) -> list:
    """One label row per station. Channel i of the logger's metadata is channel i of the site file.
    If the DAS has no metadata registers (real loggers usually do not), falls back to the
    labels stored in the site file by the onboarding UI."""
    try:
        industry = mm.regs_to_text(source._read_with_retry(mm.INDUSTRY_BASE, mm.INDUSTRY_REGS))
        span = mm.TYPE_OFF + mm.TYPE_REGS

        rows, seen = [], set()
        for i, ch in enumerate(site.channels):
            if ch.station_id in seen:
                continue
            seen.add(ch.station_id)

            regs = source._read_with_retry(mm.ch_meta_base(i), span)
            station = mm.regs_to_text(regs[mm.STATION_OFF:mm.STATION_OFF + mm.STATION_REGS])
            process = mm.regs_to_text(regs[mm.PROCESS_OFF:mm.PROCESS_OFF + mm.PROCESS_REGS])
            stype = mm.regs_to_text(regs[mm.TYPE_OFF:mm.TYPE_OFF + mm.TYPE_REGS])

            if station != ch.station_id:
                raise ValueError(f"channel {i + 1}: logger says station '{station}', "
                                 f"site file says '{ch.station_id}'")
            rows.append({"station_id": ch.station_id, "industry_name": industry,
                         "station_type": stype, "process_name": process})
        return rows
    except ValueError:
        # Station mismatch between DAS metadata and site file: keep it visible.
        raise
    except Exception:
        rows = labels_from_site(site)
        if rows:
            return rows
        raise


def store_labels(conn, rows: list) -> int:
    if not rows:
        return 0
    with conn.cursor() as cur:
        cur.executemany(UPSERT_SQL, rows)
    conn.commit()
    return len(rows)