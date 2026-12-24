"""Validation of an onboarding draft, grouped by wizard step.

Severity:
    error    blocks activation (only for real mistakes)
    warning  allowed, but shown to the reviewer
    info     for information (e.g. an "Other" answer the catalogue does not know)

Missing catalogue knowledge (a plant category or answer that is not listed) is never an
error: the catalogue only suggests; the limits entered in Step 6 decide the results.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from zoneinfo import ZoneInfo

from common.device_profile import SITE_ID_RE, VALID_DATATYPES, VALID_REGISTERS
from onboarding import site_limits as sl
from onboarding.device_mapping import DB_LIMITS
from onboarding.legacy_config import (DAS_TYPE_LABELS, _word_order, das_options, default_options,
                                      parse_status_map, required_addresses)
from onboarding.models import (ADDRESS_SOURCES, ID_RE, MEDIA, OTHER_CHOICE, OTHER_NAME_MAX, POINT_TYPES,
                               other_key)
from regulatory.conditions import to_date, to_number
from regulatory.fields import OPTIONAL_FIELDS, industry_fields
from regulatory.rule_matcher import ApplicabilityReport

STEP_NAMES = {
    1: "Company & factory", 2: "Industry & plant", 3: "Processes", 4: "Monitoring points",
    5: "Applicability information", 6: "Limits", 7: "Devices & mappings",
    8: "Test & activate",
}


@dataclass
class Issue:
    step: int
    severity: str
    message: str

    def to_dict(self) -> dict:
        return {"step": self.step, "step_name": STEP_NAMES.get(self.step, ""),
                "severity": self.severity, "message": self.message}


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def validate_step1(draft: dict, state_names: list[str] | None = None) -> list[Issue]:
    out = []
    company, site = draft.get("company") or {}, draft.get("site") or {}
    if _blank(company.get("company_id")):
        out.append(Issue(1, "error", "Company ID is required (stable key)"))
    elif not ID_RE.match(company["company_id"]):
        out.append(Issue(1, "error", "Company ID must be 1-40 letters/digits/_/-, starting alphanumeric"))
    if _blank(company.get("name")):
        out.append(Issue(1, "error", "Company name is required"))
    if _blank(site.get("site_id")):
        out.append(Issue(1, "error", "Site ID is required (stable database key)"))
    elif not SITE_ID_RE.fullmatch(site["site_id"]):
        out.append(Issue(1, "error", "Site ID must be 1-40 letters/digits/_/-, starting alphanumeric"))
    if _blank(site.get("name")):
        out.append(Issue(1, "error", "Factory / site name is required"))
    for key, label in (("address", "Address"), ("city", "City"), ("district", "District"),
                       ("geographic_state", "State / region")):
        if _blank(site.get(key)):
            out.append(Issue(1, "warning", f"{label} is empty"))
    try:
        ZoneInfo(str(site.get("timezone") or ""))
    except Exception:
        out.append(Issue(1, "error", f"Unknown timezone '{site.get('timezone')}'"))
    if not _blank(site.get("standard")):
        from common.standards import load_standard
        try:
            load_standard(str(site["standard"]))
        except ValueError as exc:
            out.append(Issue(1, "error", f"Monitoring standard: {exc}"))
    for i, c in enumerate(site.get("consents") or []):
        if _blank(c.get("reference")):
            out.append(Issue(1, "error", f"Consent row {i + 1}: reference number is required"))
        try:
            vf, vt = to_date(c.get("valid_from")), to_date(c.get("valid_to"))
            if vf and vt and vt < vf:
                out.append(Issue(1, "error", f"Consent {c.get('reference')}: valid_to is before valid_from"))
            if vt and vt < date.today():
                out.append(Issue(1, "warning", f"Consent {c.get('reference')} expired on {vt}"))
        except ValueError as exc:
            out.append(Issue(1, "error", f"Consent row {i + 1}: {exc}"))
    return out


def validate_step2(draft: dict, catalogue) -> list[Issue]:
    out = []
    ind = draft.get("industry") or {}
    code = ind.get("industry_code")
    if _blank(code):
        out.append(Issue(2, "error", "Select an industry"))
        return out
    if code == sl.CUSTOM_INDUSTRY:
        if _blank(ind.get("industry_name")):
            out.append(Issue(2, "error", "Enter the industry name"))
        return out
    if code not in catalogue.industries:
        out.append(Issue(2, "error", f"Industry '{code}' is not in the regulatory catalogue"))
        return out
    fields = industry_fields(catalogue, code)
    cats = [p["code"] for p in catalogue.plant_categories(code)] if "plant_category" in fields else []
    pc = ind.get("plant_category")
    if pc == OTHER_CHOICE:
        name = (ind.get("plant_category_other") or "").strip()
        if not name:
            out.append(Issue(2, "error", "Plant category is 'Other': type its name (e.g. Dairy)"))
        elif len(name) > OTHER_NAME_MAX:
            out.append(Issue(2, "error", f"Plant category name: at most {OTHER_NAME_MAX} characters"))
        elif cats:
            out.append(Issue(2, "info", f"Plant category '{name}' is not in the catalogue: library limits "
                                        "that depend on the category are not suggested; enter them in Step 6 "
                                        "from the factory's consent"))
    elif cats and _blank(pc):
        out.append(Issue(2, "warning", "Plant category is empty: choose one, or 'Other' and type it "
                                       "(library limits that depend on it are not suggested until then)"))
    elif pc and cats and pc not in cats:
        out.append(Issue(2, "warning", f"Plant category '{pc}' is no longer in the catalogue for {code}: "
                                       "choose one again, or 'Other'"))
    if "production_capacity" in fields:
        try:
            cap = to_number(ind.get("production_capacity"))
            if cap is not None and cap < 0:
                out.append(Issue(2, "error", "Production capacity cannot be negative"))
            if cap is not None and _blank(ind.get("production_capacity_unit")):
                out.append(Issue(2, "error", "Production capacity needs a unit"))
        except ValueError as exc:
            out.append(Issue(2, "error", f"Production capacity: {exc}"))
    if "plant_commissioning_date" in fields:
        try:
            cd = to_date(ind.get("commissioning_date"))
            if cd and cd > date.today():
                out.append(Issue(2, "warning", "Commissioning date is in the future"))
        except ValueError as exc:
            out.append(Issue(2, "error", f"Commissioning date: {exc}"))
    return out


def validate_step3(draft: dict, catalogue) -> list[Issue]:
    out, seen = [], set()
    fields = industry_fields(catalogue, (draft.get("industry") or {}).get("industry_code"))
    pus = draft.get("process_units") or []
    if not pus:
        out.append(Issue(3, "error", "Add at least one process unit"))
    for p in pus:
        pid = p.get("process_unit_id")
        if _blank(pid) or not ID_RE.match(str(pid)):
            out.append(Issue(3, "error", f"Process unit ID '{pid}' must be 1-40 letters/digits/_/-"))
            continue
        if pid in seen:
            out.append(Issue(3, "error", f"Duplicate process unit ID '{pid}'"))
        seen.add(pid)
        if _blank(p.get("name")):
            out.append(Issue(3, "error", f"Process unit {pid}: name is required"))
        if p.get("process_category") not in catalogue.process_categories:
            out.append(Issue(3, "error", f"Process unit {pid}: unknown process category '{p.get('process_category')}'"))
        if "process_capacity" not in fields:
            continue
        try:
            cap = to_number(p.get("capacity"))
            if cap is not None and cap < 0:
                out.append(Issue(3, "error", f"Process unit {pid}: capacity cannot be negative"))
            if cap is not None and _blank(p.get("capacity_unit")):
                out.append(Issue(3, "error", f"Process unit {pid}: capacity needs a unit"))
        except ValueError as exc:
            out.append(Issue(3, "error", f"Process unit {pid}: capacity {exc}"))
    return out


def validate_step4(draft: dict, catalogue=None) -> list[Issue]:
    """Monitoring points. Optional fields are checked only when the industry's rules use
    them (regulatory.fields); without a catalogue every optional field is checked."""
    out, seen = [], set()
    code = (draft.get("industry") or {}).get("industry_code")
    fields = industry_fields(catalogue, code) if catalogue is not None else set(OPTIONAL_FIELDS)
    pu_ids = {p.get("process_unit_id") for p in draft.get("process_units") or []}
    mps = draft.get("monitoring_points") or []
    if not mps:
        out.append(Issue(4, "error", "Add at least one monitoring point (stack or effluent outlet)"))
    for m in mps:
        mid = m.get("monitoring_point_id")
        if _blank(mid) or not ID_RE.match(str(mid)):
            out.append(Issue(4, "error", f"Monitoring point ID '{mid}' must be 1-40 letters/digits/_/-"))
            continue
        if mid in seen:
            out.append(Issue(4, "error", f"Duplicate monitoring point ID '{mid}'"))
        seen.add(mid)
        if len(mid) > DB_LIMITS["station_id"]:
            out.append(Issue(4, "error", f"{mid}: longer than {DB_LIMITS['station_id']} characters"))
        if _blank(m.get("name")):
            out.append(Issue(4, "error", f"Monitoring point {mid}: name is required"))
        if m.get("medium") not in MEDIA:
            out.append(Issue(4, "error", f"Monitoring point {mid}: medium must be AIR or EFFLUENT"))
        elif m.get("point_type") not in POINT_TYPES[m["medium"]]:
            out.append(Issue(4, "error", f"Monitoring point {mid}: point type must be one of "
                                         f"{POINT_TYPES[m['medium']]} for {m['medium']}"))
        if m.get("process_unit_id") not in pu_ids:
            out.append(Issue(4, "error", f"Monitoring point {mid}: process unit '{m.get('process_unit_id')}' does not exist"))
        if "discharge_destination" in fields and m.get("medium") == "EFFLUENT" \
                and _blank(m.get("discharge_destination")):
            out.append(Issue(4, "warning", f"Outlet {mid}: discharge destination is empty"))
    return out


def validate_step5(requests: list[dict], draft: dict, missing_builtin: list[dict]) -> list[Issue]:
    out = []
    for r in requests:
        value = attribute_value(draft, r["scope"], r["entity_id"], r["attribute"])
        d = r["definition"]
        if _blank(value):
            out.append(Issue(5, "warning", f"{r['entity_label']}: '{d['label']}' is not provided "
                                           f"(needed by {', '.join(r['rules'])})"))
            continue
        if value == OTHER_CHOICE or (isinstance(value, list) and OTHER_CHOICE in value):
            typed = attribute_value(draft, r["scope"], r["entity_id"], other_key(r["attribute"]))
            if _blank(typed):
                out.append(Issue(5, "warning", f"{r['entity_label']}: '{d['label']}' is 'Other': type what it is"))
            else:
                out.append(Issue(5, "info", f"{r['entity_label']}: '{d['label']}' = {typed} (not in the "
                                            f"catalogue): {', '.join(r['rules'])} not suggested if they need "
                                            "a listed answer"))
            continue
        try:
            if d["data_type"] == "number":
                v = to_number(value)
                if d.get("min") is not None and v < float(d["min"]):
                    out.append(Issue(5, "error", f"{d['label']}: {v} is below the minimum {d['min']}"))
                if d.get("max") is not None and v > float(d["max"]):
                    out.append(Issue(5, "error", f"{d['label']}: {v} is above the maximum {d['max']}"))
            elif d["data_type"] == "date":
                to_date(value)
        except ValueError as exc:
            out.append(Issue(5, "error", f"{d['label']}: {exc}"))
    for m in missing_builtin:
        out.append(Issue(5, "warning", f"'{m['label']}' ({m['captured_in']}) is empty but needed by "
                                       f"{', '.join(sorted(set(m['rules'])))}"))
    return out


def attribute_value(draft: dict, scope: str, entity_id: str, key: str):
    if scope == "site":
        return (draft.get("site_attributes") or {}).get(key)
    items = draft.get("process_units") if scope == "process_unit" else draft.get("monitoring_points")
    id_key = "process_unit_id" if scope == "process_unit" else "monitoring_point_id"
    entity = next((e for e in items or [] if e.get(id_key) == entity_id), None)
    return (entity or {}).get("attributes", {}).get(key)


def validate_step6(draft: dict, report: ApplicabilityReport, catalogue=None) -> list[Issue]:
    """The site's limits: complete, physically possible, one per point + parameter."""
    if catalogue is None or draft.get("site_limits") is None:
        return []
    out = [Issue(6, sev, msg) for sev, msg in sl.issues(draft, catalogue)]
    out += [Issue(6, sev, msg) for sev, msg in sl.cross_check(draft, report)]
    return out


def validate_step7(draft: dict, catalogue, assignments: list[dict]) -> list[Issue]:
    out = []
    devices = draft.get("devices") or []
    if not devices:
        out.append(Issue(7, "error", "Add at least one device / DAS"))
        return out
    dev_ids = set()
    for d in devices:
        did = d.get("device_id")
        if _blank(did) or not ID_RE.match(str(did)):
            out.append(Issue(7, "error", f"Device ID '{did}' must be 1-40 letters/digits/_/-"))
            continue
        if did in dev_ids:
            out.append(Issue(7, "error", f"Duplicate device ID '{did}'"))
        dev_ids.add(did)
        if d.get("protocol") == "tcp" and _blank(d.get("host")):
            out.append(Issue(7, "error", f"Device {did}: host is required for Modbus TCP"))
        if d.get("protocol") == "rtu" and _blank(d.get("serial_port")):
            out.append(Issue(7, "error", f"Device {did}: serial port is required for Modbus RTU"))
        if d.get("register") not in VALID_REGISTERS:
            out.append(Issue(7, "error", f"Device {did}: register type must be holding or input"))
    # Several DAS units in one factory: each gets its own collector, so each needs its own address.
    seen_addr = {}
    for d in devices:
        if d.get("protocol") == "rtu":
            addr = f"{d.get('serial_port')} unit {d.get('unit_id') or 1}"
        else:
            addr = f"{d.get('host')}:{d.get('port') or 502} unit {d.get('unit_id') or 1}"
        if addr in seen_addr and d.get("device_id"):
            out.append(Issue(7, "error", f"Devices {seen_addr[addr]} and {d.get('device_id')} use the same address "
                                         f"({addr}); simulated DAS units need their own port (5020, 5021 ...)"))
        seen_addr.setdefault(addr, d.get("device_id"))
    if len(devices) > 1:
        mapped_devices = {m.get("device_id") for m in draft.get("mappings") or []}
        for d in devices:
            if d.get("device_id") and d["device_id"] not in mapped_devices:
                out.append(Issue(7, "error", f"Device {d['device_id']} has no mapped channel: map one or "
                                             "remove the device"))

    dev_options = {}
    for d in devices:
        try:
            dev_options[d.get("device_id")] = das_options(d)
        except ValueError as exc:
            out.append(Issue(7, "error", f"Device {d.get('device_id')}: {exc}"))
    mps = {m["monitoring_point_id"]: m for m in draft.get("monitoring_points") or []}
    channel_keys = set()
    sim = {d["device_id"]: bool(d.get("simulated")) for d in devices if d.get("device_id")}
    for c in draft.get("channels") or []:
        key = (c.get("device_id"), c.get("channel_id"))
        where = f"Channel {c.get('device_id')}/{c.get('channel_id')}"
        if c.get("device_id") not in dev_ids:
            out.append(Issue(7, "error", f"{where}: device does not exist"))
            continue
        if _blank(c.get("channel_id")) or not ID_RE.match(str(c.get("channel_id"))):
            out.append(Issue(7, "error", f"{where}: channel ID must be 1-40 letters/digits/_/-"))
        if key in channel_keys:
            out.append(Issue(7, "error", f"{where}: duplicate channel ID"))
        channel_keys.add(key)
        src = c.get("address_source")
        if src not in ADDRESS_SOURCES:
            out.append(Issue(7, "error", f"{where}: address source must be one of {ADDRESS_SOURCES}"))
        elif src == "synthetic_simulator" and not sim.get(c["device_id"]):
            out.append(Issue(7, "error", f"{where}: synthetic addresses are not allowed on a real device; "
                                         "enter addresses from the vendor document or a register scan"))
        elif src != "synthetic_simulator" and sim.get(c["device_id"]):
            out.append(Issue(7, "warning", f"{where}: simulated device with {src} addresses"))
        opts = dev_options.get(c.get("device_id"))
        needed = required_addresses(opts["das_type"], opts["ts_format"]) if opts else (
            "minute_addr", "minute_ts_addr")
        for k in needed:
            if k and _blank(c.get(k)):
                out.append(Issue(7, "error", f"{where}: {k} is required"
                                 + ("" if opts is None or default_options(opts) else
                                    f" ({DAS_TYPE_LABELS[opts['das_type']]})")))
        for k in ("minute_addr", "minute_status_addr", "minute_ts_addr", "block_addr",
                  "block_status_addr", "block_ts_addr"):
            v = c.get(k)
            if _blank(v):
                continue
            try:
                f = float(v)
                if f < 0 or not f.is_integer():
                    raise ValueError
            except (TypeError, ValueError):
                out.append(Issue(7, "error", f"{where}: {k} must be a non-negative integer"))
        if not _blank(c.get("block_ts_addr")) and _blank(c.get("block_addr")):
            out.append(Issue(7, "error", f"{where}: block_ts_addr needs block_addr"))
        if c.get("datatype") not in VALID_DATATYPES:
            out.append(Issue(7, "error", f"{where}: datatype must be one of {sorted(VALID_DATATYPES)}"))
        try:
            _word_order(c.get("word_order") or "")
            parse_status_map(c.get("status_map") or "")
        except ValueError as exc:
            out.append(Issue(7, "error", f"{where}: {exc}"))

    mapped_channels, mapped_targets = set(), set()
    for m in draft.get("mappings") or []:
        where = f"Mapping {m.get('device_id')}/{m.get('channel_id')}"
        key = (m.get("device_id"), m.get("channel_id"))
        if key not in channel_keys:
            out.append(Issue(7, "error", f"{where}: channel does not exist"))
        if key in mapped_channels:
            out.append(Issue(7, "error", f"{where}: channel is mapped more than once"))
        mapped_channels.add(key)
        if m.get("monitoring_point_id") not in mps:
            out.append(Issue(7, "error", f"{where}: monitoring point '{m.get('monitoring_point_id')}' does not exist"))
        param = sl.resolve_parameter(catalogue, draft, m.get("parameter"))
        if param is None:
            out.append(Issue(7, "error", f"{where}: parameter '{m.get('parameter')}' is not in the parameter list "
                                         "(add it in Step 6 as a new parameter)"))
        else:
            if len(param) > DB_LIMITS["parameter_code"]:
                out.append(Issue(7, "error", f"{where}: parameter code longer than {DB_LIMITS['parameter_code']}"))
            target = (m.get("monitoring_point_id"), param)
            if target in mapped_targets:
                out.append(Issue(7, "error", f"{where}: {target[0]}/{param} is already mapped to another channel"))
            mapped_targets.add(target)
            unit = m.get("unit") or sl.parameter_unit(catalogue, draft, param)
            if len(unit or "") > DB_LIMITS["unit"]:
                out.append(Issue(7, "error", f"{where}: unit longer than {DB_LIMITS['unit']} characters"))
    for key in channel_keys - mapped_channels:
        out.append(Issue(7, "warning", f"Channel {key[0]}/{key[1]} is not mapped to a monitoring point"))
    if not draft.get("mappings"):
        out.append(Issue(7, "error", "Map at least one channel to a monitoring point parameter"))
    for r in draft.get("site_limits") or []:
        key = (r.get("monitoring_point_id"), sl.resolve_parameter(catalogue, draft, r.get("parameter"))
               or r.get("parameter"))
        if not sl.is_monitored(r):
            if key in mapped_targets:
                out.append(Issue(7, "warning", f"{key[0]}/{key[1]} is not monitored (unticked in Step 6) but has "
                                               "a channel: remove the mapping or tick it in Step 6"))
        elif key not in mapped_targets:
            out.append(Issue(7, "warning", f"{key[0]}/{key[1]} has a limit but no channel "
                                           "(manual / lab monitoring?)"))
    return out


def validate_step8(draft: dict) -> list[Issue]:
    """No separate review/approval step: clicking Activate is the approval."""
    return []


def validate_all(draft: dict, catalogue, report: ApplicabilityReport, requests: list[dict],
                 missing_builtin: list[dict], assignments: list[dict],
                 state_names: list[str] | None = None, include_review: bool = True) -> list[Issue]:
    issues = (validate_step1(draft, state_names) + validate_step2(draft, catalogue)
              + validate_step3(draft, catalogue) + validate_step4(draft, catalogue)
              + validate_step5(requests, draft, missing_builtin) + validate_step6(draft, report, catalogue)
              + validate_step7(draft, catalogue, assignments))
    if include_review:
        issues += validate_step8(draft)
    return issues
