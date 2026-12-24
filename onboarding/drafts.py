"""Save, load and import onboarding drafts.

Drafts are JSON files under config/onboarding/<site_id>.json so an onboarding can be
paused and resumed, reviewed by someone else, and kept in version control.

`draft_from_site` converts an already-onboarded site (site.yaml + device file) into a
draft, so existing factories can be re-reviewed with the rule-driven flow.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import yaml

from common.device_profile import load_site_profile, resolve_site_path
from onboarding.legacy_config import _status_text
from onboarding.models import new_draft, normalize_draft, slug_id
from regulatory.catalogue import code_of

ROOT = Path(__file__).resolve().parent.parent
DRAFTS_DIR = ROOT / "config" / "onboarding"


def draft_path(site_id: str, drafts_dir=None) -> Path:
    base = Path(drafts_dir) if drafts_dir is not None else DRAFTS_DIR
    return base / f"{site_id}.json"


def save_draft(draft: dict, drafts_dir=None) -> Path:
    site_id = (draft.get("site") or {}).get("site_id")
    if not site_id:
        raise ValueError("set the Site ID (Step 1) before saving the draft")
    path = draft_path(site_id, drafts_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = dict(draft)
    draft["saved_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(draft, indent=2, default=str, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return path


def load_draft(path) -> dict:
    return normalize_draft(json.loads(Path(path).read_text(encoding="utf-8")))


def list_drafts(drafts_dir=None) -> list[Path]:
    base = Path(drafts_dir) if drafts_dir is not None else DRAFTS_DIR
    if not base.exists():
        return []
    return sorted(base.glob("*.json"))


def _process_category_for(catalogue, industry: str, process_name: str, medium: str | None = None) -> str:
    """Best process category for an imported process name: the industry's own categories
    first (template / category name or code), then the industry's only category for this
    medium, then any catalogue category with that name; otherwise OTHER (reviewed in Step 3)."""
    key = code_of(process_name)
    own = list((catalogue.industries.get(industry) or {}).get("process_categories") or [])
    for t in (catalogue.industries.get(industry) or {}).get("templates") or []:
        names = {code_of(t.get("name"))} | {code_of(p.get("name")) for p in t.get("points") or []}
        if key in names or key == t["process_category"]:
            return t["process_category"]
    for code in own:
        if key in (code, code_of((catalogue.process_categories.get(code) or {}).get("name"))):
            return code
    if medium:
        same = [c for c in own if medium in ((catalogue.process_categories.get(c) or {}).get("media") or [])]
        if len(same) == 1:
            return same[0]
    for code, pc in catalogue.process_categories.items():
        if key in (code, code_of(pc.get("name"))):
            return code
    return "OTHER"


def draft_from_database(site_id: str, dsn: str | None = None) -> dict:
    """The draft of the site's active configuration version (the database is the master),
    to change and activate again as a new version."""
    import copy
    from storage.site_config import load_site_config
    cfg = load_site_config(site_id, dsn)
    if not cfg.draft:
        raise ValueError(f"configuration v{cfg.version_no} of {site_id} holds no onboarding draft")
    draft = copy.deepcopy(cfg.draft)
    draft["status"] = "draft"
    review = draft.setdefault("review", {})
    review.update(approved=False, approved_at=None)
    draft.setdefault("history", []).append({
        "at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(), "event": "opened",
        "note": f"from database configuration v{cfg.version_no}"})
    return normalize_draft(draft)


def draft_from_site(site_path, catalogue) -> dict:
    """Build a draft from an existing site file. Addresses are kept exactly as configured."""
    path = resolve_site_path(site_path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    profile = load_site_profile(path)
    draft = new_draft()
    draft["company"].update({"company_id": slug_id(profile.name, upper=False), "name": profile.name})
    draft["site"].update({
        "site_id": profile.site_id, "name": profile.name, "address": profile.address,
        "city": profile.city, "district": profile.district, "geographic_state": profile.state_name,
        "timezone": profile.timezone, "standard": profile.standard,
        "file_name": path.parent.name if path.name == "site.yaml" else path.stem,
        "factory_folder": path.name == "site.yaml",
    })
    industry = next((i for i in profile.industries if i in catalogue.industries), "")
    draft["industry"]["industry_code"] = industry

    # A site already onboarded with the rule-driven flow carries its full configuration.
    section = raw.get("onboarding") if isinstance(raw.get("onboarding"), dict) else None
    if section:
        for key in ("company", "industry", "site_attributes", "process_units", "monitoring_points",
                    "devices"):
            if section.get(key) is not None:
                draft[key] = section[key]
        draft["site"].update(section.get("site") or {})
        draft["mappings"] = section.get("channel_mappings") or []
        draft["custom_parameters"] = section.get("custom_parameters") or []
        if section.get("site_limits") is not None:
            draft["site_limits"] = section["site_limits"]
        else:   # activated before limits were entered per site: keep the confirmed limits
            from onboarding.site_limits import from_assignments
            draft["site_limits"] = from_assignments(section.get("compliance_assignments") or [])
    # Step 6 ticks: saved list, or (older site files) derived from the existing channels.
    draft["not_monitored"] = (section or {}).get("not_monitored")

    pus, mps = draft["process_units"], draft["monitoring_points"]
    if not section:
        draft["site_limits"] = None     # filled from the standards library when the wizard opens it
        pu_by_name: dict[str, str] = {}
        for ch in profile.channels:
            pname = ch.process or ch.station_id
            if pname not in pu_by_name:
                pid = slug_id(pname, [p["process_unit_id"] for p in pus], max_len=30)
                pu_by_name[pname] = pid
                pus.append({"process_unit_id": pid, "name": pname,
                            "process_category": _process_category_for(
                                catalogue, industry, pname, "AIR" if ch.station_type == "STACK" else "EFFLUENT"),
                            "capacity": None, "capacity_unit": "", "attributes": {}})
            if not any(m["monitoring_point_id"] == ch.station_id for m in mps):
                medium = "AIR" if ch.station_type == "STACK" else "EFFLUENT"
                mps.append({"monitoring_point_id": ch.station_id, "name": ch.process or ch.station_id,
                            "medium": medium, "point_type": "stack" if medium == "AIR" else "outlet",
                            "process_unit_id": pu_by_name[pname], "location": "",
                            "discharge_destination": "",
                            "monitoring_method": "CEMS" if medium == "AIR" else "OCEMS",
                            "attributes": {}})
        for section_name, values in (profile.conditions or {}).items():
            if not isinstance(values, dict):
                continue
            medium = "AIR" if str(section_name).upper() == "STACK" else "EFFLUENT"
            for m in mps:
                if m["medium"] == medium:
                    m["attributes"].update({k: v for k, v in values.items() if k in catalogue.attributes})

    conn = profile.connection
    device_id = slug_id(profile.device, upper=False)
    if not draft["devices"]:
        draft["devices"] = [{
            "device_id": device_id, "name": profile.device, "model": "",
            "simulated": bool(((yaml.safe_load(_device_text(path, profile.device)) or {}).get("device") or {})
                              .get("simulated", False)),
            "protocol": conn.type, "host": conn.host, "port": conn.port,
            "serial_port": conn.serial_port, "baudrate": conn.baudrate, "parity": conn.parity,
            "stopbits": conn.stopbits, "unit_id": conn.unit_id, "timeout_s": conn.timeout_s,
            "register": conn.register, "address_base": conn.address_base,
            "interval_s": profile.polling.interval_s, "retries": profile.polling.retries,
            "backoff_s": profile.polling.backoff_s,
            **_das_options_of(profile),
        }]
    device_id = draft["devices"][0]["device_id"]
    simulated = bool(draft["devices"][0].get("simulated"))
    base = conn.address_base
    channels, mappings = [], []
    existing = {(m.get("monitoring_point_id"), m.get("parameter")): m for m in draft.get("mappings") or []}
    for ch in profile.channels:
        prior = existing.get((ch.station_id, ch.parameter))
        ch_id = prior["channel_id"] if prior else slug_id(f"{ch.station_id}_{ch.parameter}",
                                                          [c["channel_id"] for c in channels])

        def doc(tag_addr):
            return None if tag_addr is None else int(tag_addr) + base

        # A 1-hour-only DAS keeps its hour registers in the block_* columns.
        blk, blk_ts = (ch.hour, ch.hour_ts) if ch.hour is not None else (ch.block, ch.block_ts)
        main = ch.minute or blk
        channels.append({
            "device_id": device_id, "channel_id": ch_id,
            "minute_addr": doc(ch.minute.address) if ch.minute else None,
            "minute_status_addr": doc(ch.minute.status_address) if ch.minute else None,
            "minute_ts_addr": doc(ch.minute_ts.address) if ch.minute_ts else None,
            "block_addr": doc(blk.address) if blk else None,
            "block_status_addr": doc(blk.status_address) if blk else None,
            "block_ts_addr": doc(blk_ts.address) if blk_ts else None,
            "datatype": main.datatype, "word_order": main.word_order,
            "status_map": _status_text(main.status_map) if main.status_map else "0:U",
            "scale": main.scale, "offset": main.offset,
            "address_source": "synthetic_simulator" if simulated else "vendor_document",
        })
        mappings.append({"device_id": device_id, "channel_id": ch_id,
                         "monitoring_point_id": ch.station_id,
                         "parameter": catalogue.resolve_parameter(ch.parameter) or ch.parameter,
                         "unit": ch.unit})
    draft["channels"], draft["mappings"] = channels, mappings
    draft["history"].append({
        "at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "event": f"imported from {path.relative_to(ROOT) if str(path).startswith(str(ROOT)) else path}",
        "note": "Register addresses kept exactly as configured; confirm their source (vendor document "
                "or register scan). Compliance assignments must be re-reviewed in Step 6.",
    })
    return normalize_draft(draft)


def _das_options_of(profile) -> dict:
    """The device's DAS options as the onboarding Step 7 device table shows them."""
    ch = profile.channels[0]
    value = next(t for t in (ch.minute, ch.block, ch.hour) if t is not None)
    ts = next((t for t in (ch.minute_ts, ch.block_ts, ch.hour_ts) if t is not None), None)
    return {"das_type": getattr(profile, "das_type", "das_averages"),
            "status_type": value.status_type if value.status_address is not None else "code",
            "status_bits": ",".join(f"{b}:{f}" for b, f in value.status_bits),
            "ts_format": "none" if ch.clock == "collector" else (ts.ts_format if ts else "unix"),
            "period_minutes": getattr(profile, "period_minutes", 0) or ""}


def _device_text(site_path: Path, device_name: str) -> str:
    from common.device_profile import _device_path
    try:
        return _device_path(site_path, device_name).read_text(encoding="utf-8")
    except Exception:
        return ""
