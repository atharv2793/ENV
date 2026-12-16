"""Station labels: read them from the DAS when its profile declares a metadata layout,
otherwise use the labels typed into the site file during onboarding.

Read-only: this module never writes to the DAS. The database row is keyed by
(site_id, station_id), so two factories with the same station ID do not overwrite
each other.
"""
from __future__ import annotations

from common.device_profile import SiteProfile
from gateway.modbus_source import ModbusSource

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
    """Labels typed in the onboarding/site file, for a real DAS with no metadata registers."""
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


def read_station_labels(source: ModbusSource, site: SiteProfile) -> list:
    """One label row per station. Uses the device's optional metadata layout when present,
    otherwise the labels stored in the site file by the onboarding UI."""
    layout = site.metadata
    if layout is None:
        rows = labels_from_site(site)
        if rows:
            return rows
        raise ValueError(
            f"device '{site.device}' has no metadata layout and site '{site.site_id}' "
            "has no industry/industry_name label")

    ch_layout = layout.channels
    span = max(ch_layout.station.offset + ch_layout.station.registers,
               ch_layout.process.offset + ch_layout.process.registers,
               ch_layout.type.offset + ch_layout.type.registers)
    try:
        industry = source.read_text_block(
            layout.industry_address, layout.industry_registers, layout.register)

        rows, seen = [], set()
        for ch in site.channels:
            if ch.station_id in seen:
                continue
            seen.add(ch.station_id)

            base = ch_layout.base + ch.index * ch_layout.stride
            regs = source._read_with_retry(base, span, ch_layout.register)
            station = _text(regs, ch_layout.station)
            process = _text(regs, ch_layout.process)
            stype = _text(regs, ch_layout.type)

            if station != ch.station_id:
                raise ValueError(f"channel index {ch.index}: logger says station '{station}', "
                                 f"site file says '{ch.station_id}'")
            rows.append({"site_id": site.site_id, "station_id": ch.station_id,
                         "industry_name": industry, "station_type": stype,
                         "process_name": process})
        return rows
    except ValueError:
        # Station mismatch between DAS metadata and site file: keep it visible.
        raise
    except Exception:
        rows = labels_from_site(site)
        if rows:
            return rows
        raise


def _text(regs: list, field) -> str:
    part = regs[field.offset:field.offset + field.registers]
    raw = b"".join(int(r).to_bytes(2, "big") for r in part)
    return raw.decode("ascii", errors="replace").strip()


def store_labels(conn, rows: list) -> int:
    if not rows:
        return 0
    with conn.cursor() as cur:
        cur.executemany(UPSERT_SQL, rows)
    conn.commit()
    return len(rows)
