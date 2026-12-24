"""Device -> device channel -> channel mapping -> monitoring point parameter.

Device channels hold only how to read a value (registers, datatype, word order,
scale/offset, status map) and where the addresses came from:

    vendor_document       transcribed from the DAS vendor's register document
    register_scan         confirmed with the read-only register scanner
    synthetic_simulator   generated layout; allowed ONLY on devices marked simulated

Addresses are never inferred from parameter order for a real device.

`export_legacy_files` turns a reviewed draft into the existing site.yaml + device
YAML format, so the collector, DAS simulator, register scanner, live monitor and
reports keep working unchanged. Limits are never written to the device or site
channels: the site's limits are stored once in the site file's onboarding section
(``site_limits``) and read through regulatory.limits.
"""
from __future__ import annotations

from onboarding.legacy_config import DEFAULT_STATUS_MAP, build_configs
from onboarding.models import find, slug_id

CHANNEL_FIELDS = [
    "device_id", "channel_id", "minute_addr", "minute_status_addr", "minute_ts_addr",
    "block_addr", "block_status_addr", "block_ts_addr", "datatype", "word_order",
    "status_map", "scale", "offset", "address_source",
]
MAPPING_FIELDS = ["device_id", "channel_id", "monitoring_point_id", "parameter", "unit"]
SYNTHETIC_STRIDE = 10
SYNTHETIC_OFFSETS = {"minute_addr": 0, "minute_status_addr": 2, "minute_ts_addr": 3,
                     "block_addr": 5, "block_status_addr": 7, "block_ts_addr": 8}
DB_LIMITS = {"station_id": 40, "parameter_code": 15, "unit": 16, "process_name": 120}


def blank_channel(device_id: str, channel_id: str, address_source: str = "vendor_document") -> dict:
    return {"device_id": device_id, "channel_id": channel_id,
            "minute_addr": None, "minute_status_addr": None, "minute_ts_addr": None,
            "block_addr": None, "block_status_addr": None, "block_ts_addr": None,
            "datatype": "float32", "word_order": "ABCD", "status_map": DEFAULT_STATUS_MAP,
            "scale": 1.0, "offset": 0.0, "address_source": address_source}


def measured_targets(draft: dict, assignments: list[dict], catalogue) -> list[dict]:
    """Monitoring point parameters that are candidates for a CEMS/OCEMS channel.

    From the site's limits (Step 6), or for older drafts from confirmed assignments of
    *measured* parameters. The user decides which of these get a channel.
    """
    seen, out = set(), []
    if isinstance(draft.get("site_limits"), list):
        from onboarding.site_limits import monitored_rows, parameter_unit
        for r in monitored_rows(draft):
            key = (r.get("monitoring_point_id"), r.get("parameter"))
            if not all(key) or key in seen:
                continue
            seen.add(key)
            out.append({"monitoring_point_id": key[0], "parameter": key[1],
                        "unit": r.get("unit") or parameter_unit(catalogue, draft, key[1])})
        return out
    for a in assignments or []:
        req = a.get("requirement") or {}
        if req.get("parameter_kind", "measured") != "measured":
            continue
        key = (a["monitoring_point_id"], a["parameter"])
        if key in seen:
            continue
        seen.add(key)
        out.append({"monitoring_point_id": a["monitoring_point_id"], "parameter": a["parameter"],
                    "unit": req.get("unit") or catalogue.parameter_unit(a["parameter"])})
    return out


def add_channels_for_targets(draft: dict, device_id: str, targets: list[dict],
                             synthetic: bool = False) -> int:
    """Create a channel + mapping per target that is not mapped yet. Returns count added.

    Real devices get channels with EMPTY addresses (to be filled from the vendor
    document or a register scan). Synthetic layouts only for simulated devices.
    """
    device = find(draft.get("devices"), "device_id", device_id)
    if device is None:
        raise ValueError(f"device {device_id} does not exist")
    if synthetic and not device.get("simulated"):
        raise ValueError("synthetic register layouts are only allowed for a device marked 'simulated'")
    mapped = {(m["monitoring_point_id"], m["parameter"]) for m in draft.get("mappings") or []}
    existing_ids = {c["channel_id"] for c in draft.get("channels") or [] if c["device_id"] == device_id}
    added = 0
    for t in targets:
        if (t["monitoring_point_id"], t["parameter"]) in mapped:
            continue
        ch_id = slug_id(f"{t['monitoring_point_id']}_{t['parameter']}", existing_ids)
        existing_ids.add(ch_id)
        ch = blank_channel(device_id, ch_id, "synthetic_simulator" if synthetic else "vendor_document")
        draft.setdefault("channels", []).append(ch)
        draft.setdefault("mappings", []).append({
            "device_id": device_id, "channel_id": ch_id,
            "monitoring_point_id": t["monitoring_point_id"], "parameter": t["parameter"],
            "unit": t.get("unit") or ""})
        added += 1
    if synthetic:
        apply_synthetic_layout(draft, device_id)
    return added


def unmonitored_targets(draft: dict, catalogue) -> list[dict]:
    """Step 6 rows unticked as "not monitored" (no monitored row for the same point + parameter)."""
    from onboarding.site_limits import is_monitored, resolve_parameter
    if not isinstance(draft.get("site_limits"), list):
        return []
    def key(mp, p):
        return mp, resolve_parameter(catalogue, draft, p) or p
    on = {key(r.get("monitoring_point_id"), r.get("parameter")) for r in draft["site_limits"] if is_monitored(r)}
    out, seen = [], set()
    for r in draft["site_limits"]:
        k = key(r.get("monitoring_point_id"), r.get("parameter"))
        if is_monitored(r) or k in on or k in seen or not all(k):
            continue
        seen.add(k)
        out.append({"monitoring_point_id": k[0], "parameter": k[1], "unit": r.get("unit") or ""})
    return out


def unmonitored_mappings(draft: dict, catalogue) -> list[dict]:
    """Mappings of parameters that are unticked in Step 6 (they still have a channel)."""
    from onboarding.site_limits import resolve_parameter
    off = {(t["monitoring_point_id"], t["parameter"]) for t in unmonitored_targets(draft, catalogue)}
    return [m for m in draft.get("mappings") or []
            if (m.get("monitoring_point_id"), resolve_parameter(catalogue, draft, m.get("parameter"))
                or m.get("parameter")) in off]


def remove_mappings(draft: dict, mappings: list[dict]) -> int:
    """Remove these mappings and their channels (a channel still used by another mapping is kept)."""
    gone = {(m.get("device_id"), m.get("channel_id"), m.get("monitoring_point_id"), m.get("parameter"))
            for m in mappings}
    draft["mappings"] = [m for m in draft.get("mappings") or []
                         if (m.get("device_id"), m.get("channel_id"), m.get("monitoring_point_id"),
                             m.get("parameter")) not in gone]
    used = {(m.get("device_id"), m.get("channel_id")) for m in draft["mappings"]}
    drop = {(g[0], g[1]) for g in gone} - used
    draft["channels"] = [c for c in draft.get("channels") or [] if (c.get("device_id"), c.get("channel_id")) not in drop]
    return len(gone)


def apply_synthetic_layout(draft: dict, device_id: str) -> None:
    """(Re)number a simulated device's channels with the simulator's uniform layout."""
    device = find(draft.get("devices"), "device_id", device_id)
    if device is None or not device.get("simulated"):
        raise ValueError("synthetic register layouts are only allowed for a device marked 'simulated'")
    order = [m["channel_id"] for m in draft.get("mappings") or [] if m["device_id"] == device_id]
    channels = [c for c in draft.get("channels") or [] if c["device_id"] == device_id]
    channels.sort(key=lambda c: order.index(c["channel_id"]) if c["channel_id"] in order else len(order))
    for i, ch in enumerate(channels):
        base = i * SYNTHETIC_STRIDE
        for k, off in SYNTHETIC_OFFSETS.items():
            ch[k] = base + off
        ch.update({"datatype": "float32", "word_order": "ABCD", "status_map": DEFAULT_STATUS_MAP,
                   "address_source": "synthetic_simulator"})


def export_legacy_files(draft: dict, catalogue, assignments: list[dict], device_id: str | None = None):
    """Return (device_name, device_dict, site_dict, warnings) for one device."""
    warnings: list[str] = []
    devices = draft.get("devices") or []
    if not devices:
        raise ValueError("add a device (Step 7) before exporting")
    device = find(devices, "device_id", device_id) if device_id else devices[0]
    if device is None:
        raise ValueError(f"device {device_id} does not exist")
    site = draft.get("site") or {}
    ind = draft.get("industry") or {}
    mps = {m["monitoring_point_id"]: m for m in draft.get("monitoring_points") or []}
    pus = {p["process_unit_id"]: p for p in draft.get("process_units") or []}
    channels = {c["channel_id"]: c for c in draft.get("channels") or [] if c["device_id"] == device["device_id"]}

    rows, compat = [], []   # compat: assignment ids per exported channel
    for m in draft.get("mappings") or []:
        if m["device_id"] != device["device_id"]:
            continue
        ch = channels.get(m["channel_id"])
        mp = mps.get(m["monitoring_point_id"])
        if ch is None or mp is None:
            raise ValueError(f"mapping {m['channel_id']} -> {m['monitoring_point_id']} points to a missing "
                             "channel or monitoring point")
        pu = pus.get(mp.get("process_unit_id")) or {}
        param = catalogue.resolve_parameter(m["parameter"]) or m["parameter"]
        unit = m.get("unit") or catalogue.parameter_unit(param) or _site_unit(draft, mp["monitoring_point_id"], param)
        row = {
            "station": mp["monitoring_point_id"],
            "type": "STACK" if mp.get("medium") == "AIR" else "EFFLUENT",
            "process": (pu.get("name") or mp.get("name") or "")[:DB_LIMITS["process_name"]],
            "parameter": param, "pollutant": param, "unit": unit,
        }
        for k in ("minute_addr", "minute_status_addr", "minute_ts_addr", "block_addr",
                  "block_status_addr", "block_ts_addr", "datatype", "word_order", "status_map",
                  "scale", "offset"):
            row[k] = ch.get(k)
        rows.append(row)
        # Limits are NOT copied into the channel: they stay in the regulatory catalogue and
        # are looked up through the confirmed assignments (regulatory.limits).
        compat.append([a["assignment_id"] for a in assignments or []
                       if a["monitoring_point_id"] == mp["monitoring_point_id"] and a["parameter"] == param])
    if not rows:
        raise ValueError(f"device {device['device_id']} has no mapped channels")

    conn_cfg = {
        "type": device.get("protocol", "tcp"), "timeout_s": float(device.get("timeout_s") or 3),
        "unit_id": int(device.get("unit_id") or 1), "interval_s": float(device.get("interval_s") or 10),
        "retries": int(device.get("retries") or 3), "backoff_s": float(device.get("backoff_s") or 1),
        "register": device.get("register") or "holding", "address_base": int(device.get("address_base") or 0),
        "host": device.get("host"), "port": int(device.get("port") or 502),
        "serial_port": device.get("serial_port"), "baudrate": int(device.get("baudrate") or 9600),
        "parity": device.get("parity") or "N", "stopbits": int(device.get("stopbits") or 1),
        # Kind of DAS (blank = today's DAS averages, status codes, Unix time)
        "das_type": device.get("das_type"), "status_type": device.get("status_type"),
        "status_bits": device.get("status_bits"), "ts_format": device.get("ts_format"),
        "period_minutes": device.get("period_minutes"),
    }
    site_cfg = {
        "site_id": site.get("site_id"), "name": site.get("name"),
        "timezone": site.get("timezone"), "device_label": device.get("name") or device["device_id"],
        "industries": ind.get("industry_code") or "",
        "industry_name": (ind.get("industry_name") or "").strip()
        or (catalogue.industry_name(ind.get("industry_code")) if ind.get("industry_code") else ""),
        "attributes": "", "address": site.get("address"), "city": site.get("city"),
        "district": site.get("district"), "state_name": site.get("geographic_state"),
        "standard": site.get("standard"),
    }
    device_name = device["device_id"]
    device_dict, site_dict = build_configs(rows, device_name, site_cfg, conn_cfg)
    for ch, refs in zip(site_dict["channels"], compat):
        ch.pop("min", None)
        ch.pop("max", None)
        if refs:
            ch["limit_ref"] = refs
    device_dict.setdefault("device", {})["simulated"] = bool(device.get("simulated"))
    site_dict["onboarding"] = onboarding_section(draft, assignments)
    return device_name, device_dict, site_dict, warnings


def export_site_devices(draft: dict, catalogue, assignments: list[dict]) -> list:
    """[(device_name, device_dict, site_dict, warnings)] for EVERY device of the draft: a
    factory may have any number of DAS units; each gets its own collector."""
    devices = draft.get("devices") or []
    if not devices:
        raise ValueError("add a device (Step 7) before exporting")
    return [export_legacy_files(draft, catalogue, assignments, d["device_id"]) for d in devices]


def runtime_profiles(exports: list) -> list:
    """One run-time profile per DAS, built in memory from the exported dictionaries (the
    database stores these; no file is read)."""
    from common.device_profile import profile_from_raw
    from storage.site_config import check_devices
    profiles = [profile_from_raw(site_dict, device_dict, name) for name, device_dict, site_dict, _ in exports]
    check_devices(profiles)
    return profiles


def _site_unit(draft: dict, mp_id: str, param: str) -> str:
    """Unit of the site limit (or added parameter) when the catalogue does not know the parameter."""
    row = next((r for r in draft.get("site_limits") or []
                if r.get("monitoring_point_id") == mp_id and r.get("parameter") == param), None)
    if row and row.get("unit"):
        return row["unit"]
    custom = next((p for p in draft.get("custom_parameters") or [] if p.get("code") == param), None)
    return (custom or {}).get("unit") or ""


def _limits_for_export(draft: dict, assignments: list[dict]) -> list[dict]:
    """The site's limits; a draft without any (older flow) exports its confirmed limits."""
    from onboarding.site_limits import clean_row, from_assignments
    rows = [clean_row(r) for r in draft.get("site_limits") or []]
    return rows or from_assignments(assignments)


def onboarding_section(draft: dict, assignments: list[dict]) -> dict:
    """Factory configuration + confirmed assignments stored alongside the legacy site keys."""
    return {
        "schema_version": draft.get("schema_version", 1),
        "company": draft.get("company"),
        "site": {k: v for k, v in (draft.get("site") or {}).items()
                 if k in ("authority", "identifiers", "consents", "geographic_state")},
        "industry": draft.get("industry"),
        "site_attributes": draft.get("site_attributes"),
        "process_units": draft.get("process_units"),
        "monitoring_points": draft.get("monitoring_points"),
        "devices": draft.get("devices"),
        "channel_mappings": draft.get("mappings"),
        "channels": [{k: c.get(k) for k in ("device_id", "channel_id", "address_source")}
                     for c in draft.get("channels") or []],
        "not_monitored": {k: list(v) for k, v in (draft.get("not_monitored") or {}).items() if v},
        "site_limits": _limits_for_export(draft, assignments),
        "custom_parameters": list(draft.get("custom_parameters") or []),
        "compliance_assignments": [{
            "assignment_id": a["assignment_id"], "monitoring_point_id": a["monitoring_point_id"],
            "parameter": a["parameter"], "rule_code": a["rule_code"], "version_no": a["version_no"],
            "verification_status": a["verification_status"], "authority_level": a["authority_level"],
            "requirement": {k: a["requirement"].get(k) for k in (
                "kind", "operator", "value", "min", "max", "min_inclusive", "max_inclusive", "unit",
                "averaging_period", "reference_conditions", "monitoring_method", "limit_text",
                "requirement_type")},
            "condition_text": a["condition_text"],
            "references": a.get("references"),
            "confirmed_by": a["confirmed_by"], "confirmed_at": a["confirmed_at"],
        } for a in assignments or []],
        "review": draft.get("review"),
    }
