"""Site configuration from the database: the master for everything that runs.

The active configuration version of a site (config_versions, sites.active_config_version_id)
holds in its snapshot a "runtime" section, written at onboarding activation (or by the
one-time YAML import, tools/import_sites.py):

    runtime:
      version: 1
      devices:    [profile snapshot per DAS]   (core/profile_codec.py, same content the YAML gave)
      onboarding: {...}                         (site limits, confirmed assignments, review)

    load_site_config(site_id)  ->  SiteConfig (one SiteProfile per DAS, same site_id)
    list_sites()               ->  [SiteEntry]  every site in the database, ready or not

YAML files are only a view (written at activation for reading); nothing here reads them.
When the database cannot be reached, the last configuration loaded from it is used
(.runtime/config_cache/<site_id>.json), so a collector can still start, read its DAS and
buffer (owner decision 2026-12-24).
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

from common.device_profile import SiteProfile, das_period_minutes
from core.profile_codec import profile_from_snapshot, profile_to_snapshot

log = logging.getLogger("site_config")
ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / ".runtime" / "config_cache"
RUNTIME_VERSION = 1

ACTIVE_SQL = """
SELECT s.site_id, s.name, cv.id, cv.version_no, cv.snapshot -> 'runtime', cv.snapshot -> 'draft'
FROM sites s LEFT JOIN config_versions cv ON cv.id = s.active_config_version_id
WHERE s.site_id = %s
"""
LIST_SQL = """
SELECT s.site_id, s.name, cv.version_no, cv.snapshot -> 'runtime' -> 'devices'
FROM sites s LEFT JOIN config_versions cv ON cv.id = s.active_config_version_id
ORDER BY s.site_id
"""
VERSION_SQL = "SELECT active_config_version_id FROM sites WHERE site_id = %s"


class SiteNotReady(RuntimeError):
    """The site exists but has no usable configuration (never activated, or activated before
    the database held the run-time setup): activate it again in onboarding."""


@dataclass(frozen=True)
class SiteConfig:
    site_id: str
    name: str
    config_version_id: int
    version_no: int
    devices: tuple                       # SiteProfile per DAS, in onboarding order
    onboarding: dict = field(default_factory=dict)
    draft: dict | None = None
    from_cache: bool = False

    @property
    def device_names(self) -> list:
        return [d.device for d in self.devices]

    def device(self, name: str) -> SiteProfile:
        for d in self.devices:
            if d.device == name:
                return d
        raise KeyError(f"site {self.site_id} has no DAS {name!r} (has {', '.join(self.device_names)})")

    def device_of(self, station_id: str, parameter: str) -> SiteProfile | None:
        for d in self.devices:
            if any(c.station_id == station_id and c.parameter == parameter for c in d.channels):
                return d
        return None

    @property
    def profile(self) -> SiteProfile:
        """The whole site as one profile (reports, dashboard, limits): every DAS's channels.
        One DAS: exactly that DAS's profile. Several: the first DAS's connection, and the
        DAS type of the DAS with the longest period, so no report claims a period that one
        of the DAS units cannot give (reports pick per station where it matters)."""
        if len(self.devices) == 1:
            return self.devices[0]
        coarsest = max(self.devices, key=das_period_minutes)
        channels = tuple(c for d in self.devices for c in d.channels)
        return replace(self.devices[0], channels=channels, das_type=coarsest.das_type,
                       period_minutes=coarsest.period_minutes)


@dataclass(frozen=True)
class SiteEntry:
    site_id: str
    name: str
    ready: bool
    version_no: int | None
    devices: tuple = ()
    reason: str = ""

    @property
    def label(self) -> str:
        return self.site_id if self.ready else f"{self.site_id} (setup incomplete)"


# ---- building the runtime section ------------------------------------------------------------

def runtime_section(devices: list, onboarding: dict | None) -> dict:
    """What onboarding activation and the YAML import store in the configuration version."""
    if not devices:
        raise ValueError("a site needs at least one DAS")
    site_ids = {p.site_id for p in devices}
    if len(site_ids) != 1:
        raise ValueError(f"all DAS units of a site need the same site_id, got {sorted(site_ids)}")
    check_devices(devices)
    return {"version": RUNTIME_VERSION, "devices": [profile_to_snapshot(p) for p in devices],
            "onboarding": onboarding or {}}


def check_devices(devices: list) -> None:
    """Several DAS units in one factory: unique names, unique addresses, and each station +
    parameter on one DAS only (a value must never come from two places)."""
    names = [p.device for p in devices]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise ValueError(f"DAS name used twice: {', '.join(dup)}")
    where = {}
    for p in devices:
        c = p.connection
        addr = (f"{c.host}:{c.port}" if c.type == "tcp" else f"{c.serial_port}") + f" unit {c.unit_id}"
        if addr in where:
            raise ValueError(f"DAS {p.device} and {where[addr]} use the same address ({addr})")
        where[addr] = p.device
    owner = {}
    for p in devices:
        for ch in p.channels:
            key = (ch.station_id, ch.parameter)
            if key in owner and owner[key] != p.device:
                raise ValueError(f"{ch.station_id} {ch.parameter} is mapped on DAS {owner[key]} and on "
                                 f"DAS {p.device}; keep it on one DAS")
            owner[key] = p.device


def config_from_runtime(site_id: str, name: str, version_id: int, version_no: int, runtime: dict,
                        draft: dict | None = None, from_cache: bool = False) -> SiteConfig:
    if not runtime or not runtime.get("devices"):
        raise SiteNotReady(f"site {site_id}: the active configuration has no run-time setup; "
                           "activate the site again in onboarding (or run python -m tools.import_sites)")
    devices = tuple(profile_from_snapshot(d) for d in runtime["devices"])
    return SiteConfig(site_id=site_id, name=name or devices[0].name, config_version_id=int(version_id),
                      version_no=int(version_no), devices=devices,
                      onboarding=dict(runtime.get("onboarding") or {}), draft=draft, from_cache=from_cache)


# ---- what a new version changes ---------------------------------------------------------------

REGISTER_FIELDS = ("minute", "minute_ts", "block", "block_ts", "hour", "hour_ts", "register",
                   "span_start", "span_count", "spans")


def _diff(old, new, names) -> list:
    return [f"{n} {getattr(old, n)!r} -> {getattr(new, n)!r}" for n in names if getattr(old, n) != getattr(new, n)]


def _limit_text(row: dict) -> str:
    parts = []
    if row.get("min") is not None:
        parts.append(f"min {row['min']}")
    if row.get("max") is not None:
        parts.append(f"max {row['max']}")
    return (" ".join(parts) or "no number") + (f" {row['unit']}" if row.get("unit") else "")


def _limits(onboarding: dict | None) -> dict:
    return {(r.get("monitoring_point_id"), r.get("parameter")): _limit_text(r)
            for r in (onboarding or {}).get("site_limits") or [] if r.get("monitored", True)}


def config_changes(old: SiteConfig, new_devices, new_onboarding: dict | None = None) -> list:
    """What activating new_devices (+ new_onboarding) changes against the active version old:
    DAS added / removed / changed, channels added / removed / moved to another DAS / with new
    registers or settings, limits added / removed / changed. Empty when nothing technical changes."""
    out = []
    old_by = {d.device: d for d in old.devices}
    new_by = {d.device: d for d in new_devices}
    for n, d in new_by.items():
        if n not in old_by:
            out.append(f"DAS {n} added ({len(d.channels)} channels)")
    for n, d in old_by.items():
        if n not in new_by:
            out.append(f"DAS {n} removed (its collector stops; {len(d.channels)} channels)")
    for n, d in new_by.items():
        o = old_by.get(n)
        if o is None:
            continue
        conn = _diff(o.connection, d.connection, [f.name for f in fields(d.connection)])
        if conn:
            out.append(f"DAS {n} connection: " + ", ".join(conn))
        kind = _diff(o, d, ("das_type", "period_minutes")) + _diff(o.polling, d.polling,
                                                                  [f.name for f in fields(d.polling)])
        if kind:
            out.append(f"DAS {n} settings: " + ", ".join(kind))

    def channels(devs):
        return {(c.station_id, c.parameter): (d.device, c) for d in devs for c in d.channels}

    oc, nc = channels(old.devices), channels(new_devices)
    for key, (dev, _) in nc.items():
        if key not in oc:
            out.append(f"{key[0]} {key[1]} added on DAS {dev}")
    for key, (dev, _) in oc.items():
        if key not in nc:
            out.append(f"{key[0]} {key[1]} removed (was on DAS {dev})")
    for key, (dev, ch) in nc.items():
        if key not in oc:
            continue
        odev, och = oc[key]
        if odev != dev:
            out.append(f"{key[0]} {key[1]} moved from DAS {odev} to DAS {dev}")
        regs = [n for n in REGISTER_FIELDS if getattr(och, n) != getattr(ch, n)]
        other = [f.name for f in fields(ch)
                 if f.name not in REGISTER_FIELDS and f.name != "index" and getattr(och, f.name) != getattr(ch, f.name)]
        if regs:
            out.append(f"{key[0]} {key[1]} registers changed ({', '.join(regs)})")
        if other:
            out.append(f"{key[0]} {key[1]} changed: " + ", ".join(_diff(och, ch, other)))

    if new_devices:
        site = _diff(old.devices[0], new_devices[0], ("name", "timezone", "standard"))
        if site:
            out.append("Site: " + ", ".join(site))
    ol, nl = _limits(old.onboarding), _limits(new_onboarding)
    for key, text in nl.items():
        if key not in ol:
            out.append(f"Limit {key[0]} {key[1]} added: {text}")
        elif ol[key] != text:
            out.append(f"Limit {key[0]} {key[1]} changed: {ol[key]} -> {text}")
    for key, text in ol.items():
        if key not in nl:
            out.append(f"Limit {key[0]} {key[1]} removed (was {text})")
    return out


# ---- loading ---------------------------------------------------------------------------------

def _dsn(dsn):
    if dsn:
        return dsn
    from gateway.settings import Settings
    return Settings().db_dsn


def _cache_path(site_id: str, cache_dir=None) -> Path:
    return Path(cache_dir or CACHE_DIR) / f"{site_id}.json"


def _write_cache(cfg_row: dict, cache_dir=None) -> None:
    path = _cache_path(cfg_row["site_id"], cache_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg_row, default=str), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:              # a cache problem must never stop the collector
        log.warning("could not write configuration cache %s: %s", path, exc)


def _read_cache(site_id: str, cache_dir=None) -> SiteConfig | None:
    path = _cache_path(site_id, cache_dir)
    if not path.exists():
        return None
    row = json.loads(path.read_text(encoding="utf-8"))
    return config_from_runtime(row["site_id"], row["name"], row["version_id"], row["version_no"],
                               row["runtime"], row.get("draft"), from_cache=True)


def load_site_config_conn(conn, site_id: str, cache_dir=None) -> SiteConfig:
    """From an open connection (no cache fallback; the cache is refreshed)."""
    with conn.cursor() as cur:
        cur.execute(ACTIVE_SQL, (site_id,))
        row = cur.fetchone()
    if row is None:
        raise KeyError(f"site {site_id!r} is not in the database")
    sid, name, version_id, version_no, runtime, draft = row
    if version_id is None:
        raise SiteNotReady(f"site {site_id}: never activated; activate it in onboarding")
    cfg = config_from_runtime(sid, name, version_id, version_no, runtime, draft)
    _write_cache({"site_id": sid, "name": name, "version_id": version_id, "version_no": version_no,
                  "runtime": runtime, "draft": draft}, cache_dir)
    return cfg


def load_site_config(site_id: str, dsn: str | None = None, use_cache: bool = True,
                     cache_dir=None) -> SiteConfig:
    """The site's active configuration from the database; when the database cannot be
    reached, the last one loaded (if any)."""
    import psycopg
    try:
        with psycopg.connect(_dsn(dsn), connect_timeout=4) as conn:
            return load_site_config_conn(conn, site_id, cache_dir)
    except psycopg.OperationalError as exc:
        cached = _read_cache(site_id, cache_dir) if use_cache else None
        if cached is None:
            raise
        log.warning("database not reachable (%s): using the last configuration loaded "
                    "(version %d)", str(exc).strip().splitlines()[0] if str(exc).strip() else exc,
                    cached.version_no)
        return cached


def active_version_id(conn, site_id: str) -> int | None:
    with conn.cursor() as cur:
        cur.execute(VERSION_SQL, (site_id,))
        row = cur.fetchone()
    return None if row is None or row[0] is None else int(row[0])


def list_sites(dsn: str | None = None, conn=None) -> list:
    """Every site in the database; ready = it has a run-time setup to run and report from."""
    def fetch(c):
        with c.cursor() as cur:
            cur.execute(LIST_SQL)
            return cur.fetchall()

    if conn is not None:
        rows = fetch(conn)
    else:
        import psycopg
        with psycopg.connect(_dsn(dsn), connect_timeout=4) as c:
            rows = fetch(c)
    out = []
    for site_id, name, version_no, devices in rows:
        if version_no is None:
            out.append(SiteEntry(site_id, name or site_id, False, None, (), "never activated"))
        elif not devices:
            out.append(SiteEntry(site_id, name or site_id, False, version_no, (),
                                 "activated before the database held the run-time setup"))
        else:
            out.append(SiteEntry(site_id, name or site_id, True, version_no,
                                 tuple(str(d.get("device")) for d in devices)))
    return out


def ready_site_ids(dsn: str | None = None) -> list:
    return [s.site_id for s in list_sites(dsn) if s.ready]
