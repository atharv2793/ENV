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
channels: a channel only carries `limit_ref` (the confirmed assignment ids), and the
limit itself is read from the regulatory catalogue (regulatory.limits).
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

    From confirmed assignments of *measured* parameters (stack height etc. excluded).
    A regulation listing a parameter does not mean it is installed: the user decides
    which of these get a channel.
    """
    seen, out = set(), []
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
    if len(devices) > 1:
        warnings.append(f"{len(devices)} devices configured: the current collector polls one device per "
                        f"site file, so only '{device['device_id']}' is exported to the collector files. "
                        "All devices are kept in the draft and the database registry.")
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
        unit = m.get("unit") or catalogue.parameter_unit(param)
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
    }
    site_cfg = {
        "site_id": site.get("site_id"), "name": site.get("name"), "state": site.get("state_rules"),
        "timezone": site.get("timezone"), "device_label": device.get("name") or device["device_id"],
        "industries": ind.get("industry_code") or "",
        "industry_name": catalogue.industry_name(ind.get("industry_code")) if ind.get("industry_code") else "",
        "attributes": "", "address": site.get("address"), "city": site.get("city"),
        "district": site.get("district"), "state_name": site.get("geographic_state"),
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


def onboarding_section(draft: dict, assignments: list[dict]) -> dict:
    """Factory configuration + confirmed assignments stored alongside the legacy site keys."""
    return {
        "schema_version": draft.get("schema_version", 1),
        "company": draft.get("company"),
        "site": {k: v for k, v in (draft.get("site") or {}).items()
                 if k in ("authority", "identifiers", "consents", "geographic_state", "state_rules")},
        "industry": draft.get("industry"),
        "site_attributes": draft.get("site_attributes"),
        "process_units": draft.get("process_units"),
        "monitoring_points": draft.get("monitoring_points"),
        "devices": draft.get("devices"),
        "channel_mappings": draft.get("mappings"),
        "channels": [{k: c.get(k) for k in ("device_id", "channel_id", "address_source")}
                     for c in draft.get("channels") or []],
        "compliance_assignments": [{
            "assignment_id": a["assignment_id"], "monitoring_point_id": a["monitoring_point_id"],
            "parameter": a["parameter"], "rule_code": a["rule_code"], "version_no": a["version_no"],
            "verification_status": a["verification_status"], "authority_level": a["authority_level"],
            "requirement": {k: a["requirement"].get(k) for k in (
                "kind", "operator", "value", "min", "max", "min_inclusive", "max_inclusive", "unit",
                "averaging_period", "reference_conditions", "monitoring_method", "limit_text",
                "requirement_type")},
            "condition_text": a["condition_text"],
            "source": {k: (a.get("source") or {}).get(k) for k in ("source_id", "title", "reference_no", "url")},
            "references": a.get("references"),
            "confirmed_by": a["confirmed_by"], "confirmed_at": a["confirmed_at"],
        } for a in assignments or []],
        "review": draft.get("review"),
    }
