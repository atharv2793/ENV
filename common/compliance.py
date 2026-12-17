"""Shared compliance helpers: industry conditions and live limit resolution.

Limits are always read fresh from config/compliance/industries.yaml so the onboarding
preview and the compliance reports use the same rules. Simulation reference values
live separately in config/compliance/parameters.yaml and are not compliance limits.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
INDUSTRIES_FILE = ROOT / "config" / "compliance" / "industries.yaml"


def load_industries(path=None) -> dict:
    p = Path(path) if path is not None else INDUSTRIES_FILE
    if not p.exists():
        return {}
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return raw.get("industries") or {}


def norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text).strip().lower()).strip("_")


# Backwards-compatible private alias used by older helpers/tests.
_norm_key = norm_key


def pretty_label(field: str) -> str:
    return field.replace("_", " ").strip().title()


_pretty_label = pretty_label


def parse_condition_spec(field: str, spec) -> dict | None:
    """Normalize any condition entry from industries.yaml into a UI widget descriptor."""
    if isinstance(spec, list):
        if not spec:
            return None
        return {
            "field": field,
            "label": pretty_label(field),
            "input_type": "multiselect" if len(spec) > 12 else "select",
            "options": [str(x) for x in spec],
            "unit": "",
            "default": None,
            "help": "",
        }
    if isinstance(spec, dict):
        unit = str(spec.get("unit") or "").strip()
        label = str(spec.get("label") or pretty_label(field)).strip()
        if unit and f"({unit})" not in label:
            label = f"{label} ({unit})"
        options = spec.get("options")
        raw_type = str(spec.get("input_type") or "").strip().lower()
        if isinstance(options, list) and options:
            input_type = "multiselect" if raw_type == "multiselect" or (not raw_type and len(options) > 12) else "select"
            return {
                "field": field,
                "label": label,
                "input_type": input_type,
                "options": [str(x) for x in options],
                "unit": unit,
                "default": spec.get("default"),
                "help": str(spec.get("description") or spec.get("help") or "").strip(),
            }
        if raw_type in ("number", "float", "int") or "unit" in spec or "value" in spec:
            return {
                "field": field,
                "label": label,
                "input_type": "number",
                "options": [],
                "unit": unit,
                "default": spec.get("value"),
                "help": str(spec.get("description") or spec.get("help") or "").strip(),
            }
        if raw_type == "text":
            return {
                "field": field,
                "label": label,
                "input_type": "text",
                "options": [],
                "unit": unit,
                "default": str(spec.get("value") or ""),
                "help": str(spec.get("description") or spec.get("help") or "").strip(),
            }
    return None


_parse_condition_spec = parse_condition_spec


def industry_conditions(industry_code: str, industries: dict | None = None) -> dict | None:
    """Read selectable monitoring conditions for an industry from industries.yaml."""
    data = load_industries() if industries is None else industries
    ind = data.get(str(industry_code or "").upper())
    if not ind:
        return None
    mon = ind.get("monitoring") or {}
    result = {}
    for section, sec in mon.items():
        if not isinstance(sec, dict):
            continue
        conds = sec.get("conditions") or {}
        specs = []
        for field, raw_spec in conds.items():
            parsed = parse_condition_spec(str(field), raw_spec)
            if parsed is not None:
                specs.append(parsed)
        if specs:
            result[str(section)] = specs
    return result or None


_industry_conditions = industry_conditions


def selected_keys_for_section(selected_conditions: dict, section: str) -> set[str]:
    """Normalized condition values for a monitoring section (with cross-section fallback)."""
    keys: set[str] = set()
    sec_vals = (selected_conditions or {}).get(section) or {}
    sources = [sec_vals] if sec_vals else list((selected_conditions or {}).values())
    for group in sources:
        if not isinstance(group, dict):
            continue
        for val in group.values():
            if isinstance(val, list):
                keys.update(norm_key(v) for v in val if v is not None and str(v).strip())
            elif val is not None and str(val).strip():
                keys.add(norm_key(val))
    return keys


_selected_keys_for_section = selected_keys_for_section


def resolve_param_limits(raw_limits, selected_keys: set[str]) -> tuple[float | None, float | None]:
    """Resolve (min, max) from fixed or condition-keyed limits in industries.yaml."""
    if raw_limits is None:
        return None, None
    if isinstance(raw_limits, (int, float)):
        return None, float(raw_limits)
    if not isinstance(raw_limits, dict):
        return None, None

    lo = next((raw_limits[k] for k in ("min", "min_exclusive", "limit_min")
               if raw_limits.get(k) is not None), None)
    hi = next((raw_limits[k] for k in ("max", "max_exclusive", "limit_max")
               if raw_limits.get(k) is not None), None)
    lo_f = None if lo is None else float(lo)
    hi_f = None if hi is None else float(hi)

    for k, v in raw_limits.items():
        if norm_key(k) in selected_keys and v is not None:
            sub_lo, sub_hi = resolve_param_limits(v, selected_keys)
            if sub_lo is not None:
                lo_f = sub_lo
            if sub_hi is not None:
                hi_f = sub_hi
    return lo_f, hi_f


_resolve_param_limits = resolve_param_limits


def industry_parameter_preview(industry_code: str, selected_conditions: dict,
                               industries: dict | None = None) -> list[dict]:
    """Return resolved stations, parameters, units, and compliance limits for an industry."""
    data = load_industries() if industries is None else industries
    ind = data.get(str(industry_code or "").upper())
    if not ind:
        return []
    mon = ind.get("monitoring") or {}
    out = []
    for section, sec in mon.items():
        if not isinstance(sec, dict):
            continue
        keys = selected_keys_for_section(selected_conditions, str(section))
        for unit in sec.get("units_of_operation") or []:
            for station in unit.get("stations") or []:
                mtype = str(station.get("monitoring_type") or "")
                stype = "STACK" if str(section).upper() == "STACK" or mtype.upper() == "CEMS" else "EFFLUENT"
                station_name = str(station.get("station_name") or unit.get("unit_name") or stype)
                for p in station.get("parameters") or []:
                    pol_id = str(p["id"])
                    lo, hi = resolve_param_limits(p.get("limits"), keys)
                    out.append({
                        "section": str(section),
                        "type": stype,
                        "unit_name": str(unit.get("unit_name") or ""),
                        "station_name": station_name,
                        "parameter": pol_id.upper() if pol_id.islower() else pol_id,
                        "pollutant": pol_id,
                        "name": str(p.get("name") or pol_id),
                        "unit": str(p.get("unit") or ""),
                        "min": lo,
                        "max": hi,
                        "raw_limits": p.get("limits") or {},
                    })
    return out


def match_preview_item(preview: list[dict], *, station_type: str = "", station: str = "",
                       process: str = "", pollutant: str = "") -> dict | None:
    """Pick the compliance entry matching a site channel.

    Industries can define several outlets with the same pollutant but different limits
    (e.g. STEEL: Blast Furnace TSS 50 vs Coke Oven TSS 100). Matching prefers the
    station/process/unit name before falling back to the first entry for that pollutant.
    """
    pol = norm_key(pollutant)
    candidates = [
        item for item in (preview or [])
        if pol and pol in {norm_key(item.get("pollutant", "")), norm_key(item.get("parameter", ""))}
    ]
    if not candidates:
        return None
    if station_type:
        typed = [i for i in candidates
                 if str(i.get("type", "")).upper() == str(station_type).strip().upper()]
        if typed:
            candidates = typed

    station_key = norm_key(station)
    process_key = norm_key(process)
    generic_tokens = {"effluent", "outlet", "plant", "station", "unit", "steel", "industry",
                      "monitoring", "stack", "final", "treated", "shop", "basic", "oxygen", "furnace"}

    def score(item: dict) -> int:
        names = [norm_key(item.get(k, "")) for k in ("station_name", "unit_name")]
        names = [n for n in names if n]
        best = 0
        for key in (station_key, process_key):
            if not key:
                continue
            for name in names:
                if key == name:
                    best = max(best, 5)
                elif name in key or key in name:
                    best = max(best, 3)
        channel_tokens = set(re.split(r"[^a-z0-9]+", f"{station_key} {process_key}"))
        item_tokens = set(re.split(r"[^a-z0-9]+", " ".join(names)))
        common = (channel_tokens & item_tokens) - generic_tokens - {""}
        best = max(best, min(len(common), 2))
        return best

    scored = [(score(item), idx, item) for idx, item in enumerate(candidates)]
    best_score = max(s for s, _, _ in scored)
    if best_score <= 0:
        return candidates[0]
    for s, _, item in scored:
        if s == best_score:
            return item
    return candidates[0]


def site_conditions_from_meta(site_meta: dict) -> dict:
    """Convert site.conditions / site.attributes into {section: {field: value}} for limit lookup."""
    meta = site_meta or {}
    conds = meta.get("conditions") or {}
    out: dict = {}
    if isinstance(conds, dict):
        for k, v in conds.items():
            if isinstance(v, dict):
                out[str(k)] = dict(v)
            elif "." in str(k):
                sec, fld = str(k).split(".", 1)
                out.setdefault(sec, {})[fld] = v
            else:
                out.setdefault("DEFAULT", {})[str(k)] = v
    attrs = meta.get("attributes") or {}
    if isinstance(attrs, dict) and attrs:
        out.setdefault("DEFAULT", {}).update(attrs)
    return out


def format_conditions(site_meta: dict) -> str:
    meta = site_meta or {}
    conds = meta.get("conditions") or {}
    attrs = meta.get("attributes") or {}
    parts = []
    if isinstance(conds, dict):
        for k, v in conds.items():
            if isinstance(v, dict):
                for fk, fv in v.items():
                    parts.append(f"{k}.{fk}={fv}")
            else:
                parts.append(f"{k}={v}")
    if isinstance(attrs, dict):
        for k, v in attrs.items():
            parts.append(f"{k}={v}")
    return ", ".join(parts) if parts else "-"
