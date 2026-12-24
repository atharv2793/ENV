"""Onboarding draft: the factory configuration being built, as plain JSON-able dicts.

Four responsibilities stay separate and are connected only by stable IDs:

    factory configuration   company, site, industry, process_units, monitoring_points,
                            site_attributes / entity attributes
    site limits             site_limits: the limits this factory must meet, each with its
                            source (typed, or filled from the standards library)
    device configuration    devices, channels (register details only, no limits)
    mappings                device channel -> monitoring point + parameter

Display names are never identities: process_unit_id / monitoring_point_id / device_id
/ channel_id are explicit and validated.
"""
from __future__ import annotations

import copy
import re

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
MEDIA = ("AIR", "EFFLUENT")
POINT_TYPES = {"AIR": ["stack", "vent"], "EFFLUENT": ["outlet", "inlet"]}
MONITORING_METHODS = ["CEMS", "OCEMS", "manual / lab", "not monitored"]
ADDRESS_SOURCES = ("vendor_document", "register_scan", "synthetic_simulator")
AUTHORITY_TYPES = ["CTE", "CTO", "Authorization", "Other"]
DRAFT_SCHEMA_VERSION = 1


def new_draft() -> dict:
    return {
        "schema_version": DRAFT_SCHEMA_VERSION,
        "status": "draft",
        "company": {"company_id": "", "name": "", "identifiers": {}},
        "site": {
            "site_id": "", "name": "", "address": "", "city": "", "district": "",
            "geographic_state": "",
            "timezone": "Asia/Kolkata", "standard": "india_cpcb", "identifiers": {}, "consents": [],
        },
        "industry": {
            "industry_code": "", "industry_name": "", "plant_category": "", "plant_category_other": "",
            "production_capacity": None,
            "production_capacity_unit": "", "commissioning_date": None, "operating_notes": "",
        },
        "site_attributes": {},
        "process_units": [],
        "monitoring_points": [],
        "evaluation": {"as_of": None, "include_statuses": None},
        "decisions": {},
        "not_monitored": {},       # {monitoring_point_id: [parameter, ...]} unticked in Step 6
        "limit_choice": {},        # {"MP|PARAM": rule_code} when several different limits apply
        "confirmed_limits": {},    # {"MP|PARAM": limit text} last confirmed (to show changes)
        "limit_changes": {},       # {"MP|PARAM": {"from": text, "to": text}}
        "assignments": [],
        "site_limits": [],         # the site's limits (Step 6), see onboarding.site_limits
        "custom_parameters": [],   # parameters added in onboarding: [{code, name, unit}]
        "devices": [],
        "channels": [],
        "mappings": [],
        "review": {"reviewer": "", "role": "", "approved": False, "approved_at": None, "notes": ""},
        "history": [],
    }


# "Other (not in the list)": an answer or plant category the catalogue does not know. Rules that
# depend on it are simply not suggested (the catalogue helps, it never blocks); the typed text
# is kept next to it (plant_category_other, or <attribute>__other in the attributes).
OTHER_CHOICE = "OTHER"
OTHER_NAME_MAX = 50          # "Other: <name>" fits sites.plant_category VARCHAR(60)


def other_key(attribute: str) -> str:
    return f"{attribute}__other"


def plant_category_label(industry: dict, catalogue=None) -> str:
    """What the plant category is, in words: the catalogue name, 'Other: <typed>', or ''."""
    code = (industry or {}).get("plant_category") or ""
    if code == OTHER_CHOICE:
        name = ((industry or {}).get("plant_category_other") or "").strip()
        return f"Other: {name}" if name else "Other"
    if code and catalogue is not None:
        for p in catalogue.plant_categories((industry or {}).get("industry_code") or ""):
            if p["code"] == code:
                return p["name"]
    return code


def normalize_draft(draft: dict | None) -> dict:
    """Fill in any keys missing from an older/partial draft (never drops data)."""
    base = new_draft()
    if not draft:
        return base
    legacy_selection = "not_monitored" not in draft     # made before Step 6 had ticks
    legacy_limits = draft.get("site_limits") is None    # made before limits were entered per site
    out = copy.deepcopy(draft)
    for key, default in base.items():
        if key not in out or out[key] is None:
            out[key] = copy.deepcopy(default)
        elif isinstance(default, dict):
            for k2, v2 in default.items():
                out[key].setdefault(k2, copy.deepcopy(v2))
    for pu in out["process_units"]:
        pu.setdefault("attributes", {})
    for mp in out["monitoring_points"]:
        mp.setdefault("attributes", {})
    if legacy_selection:
        out["not_monitored"] = None    # sync_selection derives the ticks from existing channels
    if legacy_limits:
        out["site_limits"] = None      # site_limits.prepare fills them from the confirmed limits
    return out


def slug_id(text: str, existing=(), max_len: int = 40, upper: bool = True) -> str:
    """Stable ID suggestion from a display name; unique against `existing`."""
    raw = re.sub(r"[^A-Za-z0-9]+", "_", str(text or "")).strip("_")
    raw = raw.upper() if upper else raw.lower()
    raw = (raw or "ID")[:max_len].rstrip("_")
    if not raw[0].isalnum():
        raw = "X" + raw
    existing = set(existing)
    if raw not in existing:
        return raw
    n = 2
    while True:
        suffix = f"_{n}"
        cand = f"{raw[:max_len - len(suffix)]}{suffix}"
        if cand not in existing:
            return cand
        n += 1


def process_unit_ids(draft: dict) -> list[str]:
    return [p["process_unit_id"] for p in draft.get("process_units") or [] if p.get("process_unit_id")]


def monitoring_point_ids(draft: dict) -> list[str]:
    return [m["monitoring_point_id"] for m in draft.get("monitoring_points") or []
            if m.get("monitoring_point_id")]


def find(items: list, key: str, value):
    return next((i for i in items or [] if i.get(key) == value), None)


def suggest_from_industry(draft: dict, catalogue) -> tuple[list, list]:
    """Process units + monitoring points suggested by the industry's templates.

    Suggestions only: the user edits, removes or adds units/points freely. Existing
    IDs are kept; suggestions are added with new unique IDs.
    """
    ind = (draft.get("industry") or {}).get("industry_code")
    templates = (catalogue.industries.get(ind) or {}).get("templates") or []
    pus = [dict(p) for p in draft.get("process_units") or []]
    mps = [dict(m) for m in draft.get("monitoring_points") or []]
    pu_ids = {p["process_unit_id"] for p in pus}
    mp_ids = {m["monitoring_point_id"] for m in mps}
    for t in templates:
        pu_id = slug_id(t.get("name") or t["process_category"], pu_ids, max_len=30)
        pu_ids.add(pu_id)
        pus.append({"process_unit_id": pu_id, "process_category": t["process_category"],
                    "name": t.get("name") or t["process_category"], "capacity": None,
                    "capacity_unit": "", "attributes": {}})
        for pt in t.get("points") or []:
            mp_id = slug_id(pt.get("name") or pu_id, mp_ids, max_len=30)
            mp_ids.add(mp_id)
            mps.append({
                "monitoring_point_id": mp_id, "name": pt.get("name") or mp_id,
                "medium": pt.get("medium") or "AIR", "point_type": pt.get("point_type") or "stack",
                "process_unit_id": pu_id, "location": "", "discharge_destination": "",
                "monitoring_method": "CEMS" if (pt.get("medium") or "AIR") == "AIR" else "OCEMS",
                "attributes": {},
            })
    return pus, mps


def blank_process_unit(existing=()) -> dict:
    return {"process_unit_id": slug_id("PU", existing), "process_category": "OTHER", "name": "",
            "capacity": None, "capacity_unit": "", "attributes": {}}


def blank_monitoring_point(existing=(), process_unit_id: str = "") -> dict:
    return {"monitoring_point_id": slug_id("MP", existing), "name": "", "medium": "AIR",
            "point_type": "stack", "process_unit_id": process_unit_id, "location": "",
            "discharge_destination": "",
            "monitoring_method": "CEMS", "attributes": {}}


def next_simulator_port(devices) -> int:
    """5020 for the first local DAS, then 5021, 5022 ...: each simulated DAS listens on its own."""
    used = set()
    for d in devices or []:
        try:
            used.add(int(d.get("port")))
        except (TypeError, ValueError):
            pass
    port = 5020
    while port in used:
        port += 1
    return port


def blank_device(existing=(), devices=None) -> dict:
    """A new DAS. The first gets port 502 (a real DAS); a further one on this computer gets the
    next free simulator port so two DAS units never share an address."""
    port = next_simulator_port(devices) if devices else 502
    return {"device_id": slug_id("DAS", existing, upper=True), "name": "Factory DAS",
            "model": "", "simulated": False, "protocol": "tcp", "host": "127.0.0.1", "port": port,
            "serial_port": "COM1", "baudrate": 9600, "parity": "N", "stopbits": 1,
            "unit_id": 1, "timeout_s": 3.0, "register": "holding", "address_base": 0,
            "interval_s": 10.0, "retries": 3, "backoff_s": 1.0,
            "das_type": "das_averages", "status_type": "code", "status_bits": "", "ts_format": "unix",
            "period_minutes": ""}
