"""Rule-driven factory onboarding wizard (Streamlit).

    streamlit run app.py              -> "1. Factory Onboarding"
    streamlit run tools/onboarding_ui.py

Eight steps; the draft is plain JSON in st.session_state["onb_draft"] and can be saved
to config/onboarding/<site_id>.json at any time:

    1 Company & factory      2 Industry & plant       3 Processes
    4 Monitoring points      5 Applicability info     6 Limits
    7 Devices & mappings     8 Test & activate

All logic lives in the pure `regulatory` and `onboarding` packages; this module only
renders widgets and moves values in and out of the draft.
"""
from __future__ import annotations

import copy
import math
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd
import streamlit as st
import yaml

from onboarding import site_limits as sl
from onboarding.device_mapping import (CHANNEL_FIELDS, add_channels_for_targets, apply_synthetic_layout,
                                       export_site_devices, measured_targets,
                                       remove_mappings, runtime_profiles, unmonitored_mappings,
                                       unmonitored_targets)
from common.state_rules import load_data_rules
from onboarding.drafts import DRAFTS_DIR, draft_from_database, list_drafts, load_draft, save_draft
from common.periods import DAS_PERIOD_CHOICES, period_label
from common.standards import list_standards, load_standard
from onboarding.legacy_config import (DAS_TYPE_LABELS, DEFAULT_STATUS_MAP, TS_FORMAT_LABELS,
                                      VALID_WORD_ORDERS)
from onboarding.models import (ADDRESS_SOURCES, MEDIA, MONITORING_METHODS, OTHER_CHOICE, OTHER_NAME_MAX, POINT_TYPES,
                               blank_device, find, new_draft, normalize_draft, other_key, suggest_from_industry)
from onboarding.validation import STEP_NAMES, attribute_value, validate_all
from regulatory.catalogue import load_catalogue, option_labels, option_values
from regulatory.fields import industry_fields
from regulatory.conditions import to_date, to_number
from regulatory.rule_matcher import evaluate_applicability, missing_builtin_attributes, required_attributes
from regulatory.rule_validator import validate_catalogue

# ---- session helpers ---------------------------------------------------------------

def _draft() -> dict:
    if "onb_draft" not in st.session_state:
        st.session_state["onb_draft"] = new_draft()
        st.session_state["onb_rev"] = 0
    return st.session_state["onb_draft"]


def _rev() -> int:
    return int(st.session_state.get("onb_rev", 0))


def _replace_draft(draft: dict) -> None:
    st.session_state["onb_draft"] = normalize_draft(draft)
    st.session_state["onb_rev"] = _rev() + 1
    for k in [k for k in st.session_state if str(k).startswith(("base_", "onb_test", "onb_validated"))]:
        del st.session_state[k]


def _k(name: str) -> str:
    """Widget key tied to the current draft revision (loading a draft refreshes widgets)."""
    return f"w{_rev()}_{name}"


@st.cache_resource(show_spinner=False)
def _catalogue_cached(stamp: float):
    cat = load_catalogue()
    return cat, validate_catalogue(cat)


def _catalogue():
    base = ROOT / "config"
    files = list((base / "regulatory").rglob("*.y*ml")) + [base / "compliance" / "parameters.yaml"]
    stamp = max((f.stat().st_mtime for f in files if f.exists()), default=0.0)
    return _catalogue_cached(stamp)


def _blank(v) -> bool:
    return v is None or (isinstance(v, float) and math.isnan(v)) or (isinstance(v, str) and not v.strip()) \
        or v is pd.NA


# ---- table editor helpers ------------------------------------------------------------

def _frame(records: list[dict], schema: dict) -> pd.DataFrame:
    df = pd.DataFrame([{c: r.get(c) for c in schema} for r in records or []], columns=list(schema))
    for col, kind in schema.items():
        if kind in ("num", "int"):
            df[col] = pd.to_numeric(df[col], errors="coerce").astype("float64")
        elif kind == "bool":
            df[col] = df[col].fillna(False).astype("bool")
        elif kind == "tick":            # a checkbox that is ticked unless set to False
            df[col] = df[col].fillna(True).astype("bool")
        else:
            df[col] = df[col].astype("object").where(df[col].notna(), "")
    return df


def _records(df: pd.DataFrame, schema: dict) -> list[dict]:
    out = []
    for row in df.to_dict("records"):
        clean = {}
        for col, kind in schema.items():
            v = row.get(col)
            if _blank(v):
                v = True if kind == "tick" else (
                    False if kind == "bool" else (None if kind in ("num", "int") else ""))
            elif kind == "int":
                f = float(v)
                v = int(f) if f.is_integer() else f
            elif kind == "num":
                v = float(v)
            elif kind in ("bool", "tick"):
                v = bool(v)
            else:
                v = str(v).strip()
            clean[col] = v
        if all(clean[c] in (None, "", False) for c in schema if schema[c] != "tick"):
            continue
        out.append(clean)
    return out


def _editor(name: str, records: list[dict], schema: dict, column_config: dict, **kwargs) -> list[dict]:
    if st.session_state.get(f"cols_{name}") != tuple(schema):
        st.session_state[f"cols_{name}"] = tuple(schema)
        _reset_editor(name)
    ver = st.session_state.get(f"ver_{name}", 0)
    ed_key = f"ed_{name}_{_rev()}_{ver}"
    base_key = f"base_{name}"
    if ed_key not in st.session_state or base_key not in st.session_state:
        st.session_state[base_key] = _frame(records, schema)
    edited = st.data_editor(st.session_state[base_key], key=ed_key, num_rows="dynamic", hide_index=True,
                            width="stretch", column_config=column_config, **kwargs)
    return _records(edited, schema)


def _reset_editor(name: str) -> None:
    st.session_state[f"ver_{name}"] = st.session_state.get(f"ver_{name}", 0) + 1
    st.session_state.pop(f"base_{name}", None)


def _merge_attributes(new_rows: list[dict], old_rows: list[dict], id_key: str,
                      hidden: tuple = ()) -> list[dict]:
    """Carry over Step-5 attributes and the values of columns hidden for this industry
    (so switching the industry back does not lose what was typed)."""
    old = {r.get(id_key): r for r in old_rows or []}
    for i, r in enumerate(new_rows):
        prev = old.get(r.get(id_key)) or (old_rows[i] if i < len(old_rows or []) else {})
        r["attributes"] = dict((prev or {}).get("attributes") or {})
        for k in hidden:
            r[k] = (prev or {}).get(k)
    return new_rows


# ---- draft management bar -----------------------------------------------------------------

def _draft_bar(draft: dict) -> None:
    site_id = draft["site"].get("site_id") or "(no site ID yet)"
    status = draft.get("status", "draft")
    with st.expander(f"Draft: **{site_id}** — {status}"
                     + (f" — saved {draft.get('saved_at')}" if draft.get("saved_at") else ""), expanded=False):
        c1, c2, c3 = st.columns(3)
        with c1:
            st.caption("Start over")
            if st.button("New empty draft", key="onb_new"):
                _replace_draft(new_draft())
                st.rerun()
        with c2:
            st.caption(f"Saved drafts ({DRAFTS_DIR.relative_to(ROOT)})")
            drafts = list_drafts()
            if drafts:
                choice = st.selectbox("Draft", drafts, format_func=lambda p: p.stem, key="onb_draft_pick",
                                      label_visibility="collapsed")
                if st.button("Load draft", key="onb_load"):
                    _replace_draft(load_draft(choice))
                    st.rerun()
            else:
                st.write("No saved drafts yet.")
        with c3:
            st.caption("Re-onboard an existing site (from the database)")
            try:
                from storage.site_config import list_sites
                sites = [e for e in list_sites() if e.version_no is not None]
            except Exception as exc:
                sites = []
                st.caption(f":orange[Database not reachable: {exc}]")
            if sites:
                labels = {e.site_id: f"{e.site_id} (v{e.version_no})" for e in sites}
                pick = st.selectbox("Site", list(labels), format_func=labels.get, key="onb_site_pick",
                                    label_visibility="collapsed")
                if st.button("Open its active configuration as a draft", key="onb_import"):
                    try:
                        _replace_draft(draft_from_database(pick))
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not open: {exc}")
        if st.button("Save draft", key="onb_save_top", type="primary"):
            try:
                path = save_draft(draft)
                st.success(f"Saved {path.relative_to(ROOT)}")
            except Exception as exc:
                st.error(str(exc))
        for h in draft.get("history") or []:
            st.caption(f"{h.get('at')}: {h.get('event')} — {h.get('note', '')}")


# ---- steps ---------------------------------------------------------------------------------------

def _standard_caption(std) -> str:
    """Official rules and our own settings (marked editable) of a monitoring standard."""
    parts = [f"Official: {k} - {v}" for k, v in std.official.items()]
    parts += [f"Our setting (editable in config/standards/{std.code}.yaml): {k} - {v}"
              for k, v in std.our_settings.items()]
    return "  \n".join(parts)


def step1_company(draft: dict) -> None:
    company, site = draft["company"], draft["site"]
    st.subheader("Company")
    c1, c2 = st.columns(2)
    company["name"] = c1.text_input("Company name", company.get("name", ""), key=_k("co_name"))
    company["company_id"] = c2.text_input("Company ID (stable key)", company.get("company_id", ""),
                                          key=_k("co_id"), help="1-40 letters, digits, '_' or '-'. Never changes.")

    st.subheader("Factory / site")
    c1, c2, c3 = st.columns(3)
    site["name"] = c1.text_input("Factory / site name", site.get("name", ""), key=_k("site_name"))
    site["site_id"] = c2.text_input("Site ID (stable database key)", site.get("site_id", ""), key=_k("site_id"),
                                    help="Used as site_id in PostgreSQL and by the collector.")
    site["timezone"] = c3.text_input("Timezone", site.get("timezone") or "Asia/Kolkata", key=_k("tz"))
    c1, c2, c3 = st.columns(3)
    site["address"] = c1.text_input("Address", site.get("address", ""), key=_k("addr"))
    site["city"] = c2.text_input("City", site.get("city", ""), key=_k("city"))
    site["district"] = c3.text_input("District", site.get("district", ""), key=_k("district"))

    c1, c2 = st.columns(2)
    site["geographic_state"] = c1.text_input("State / region", site.get("geographic_state", ""),
                                             key=_k("geo"), help="e.g. Maharashtra, Bavaria, Texas")
    standards = [load_standard(code) for code in list_standards()]      # India first
    codes = [s.code for s in standards]
    names = {s.code: f"{s.name} - judged on {period_label(s.compliance_period)} values" for s in standards}
    current = site.get("standard") or "india_cpcb"
    site["standard"] = c2.selectbox(
        "Monitoring standard", codes, index=codes.index(current) if current in codes else 0,
        format_func=lambda c: names[c], key=_k("standard"),
        help="Sets the period the dashboard and reports judge on (India 15-min, EU 30-min, "
             "US / China 1-hour) and when an hour or day counts as valid. Files: config/standards.")
    chosen = next((s for s in standards if s.code == site["standard"]), None)
    if chosen is not None:
        c2.caption(_standard_caption(chosen))


def step2_industry(draft: dict, cat) -> None:
    ind = draft["industry"]
    codes = sorted(cat.industries, key=lambda c: cat.industries[c]["name"])
    options = [""] + codes + [sl.CUSTOM_INDUSTRY]

    def fmt(c):
        if not c:
            return "(select industry)"
        if c == sl.CUSTOM_INDUSTRY:
            return "Other industry (not in the standards library)"
        return f"{cat.industries[c]['name']} [{c}]"

    c1, c2 = st.columns(2)
    current = ind.get("industry_code") or ""
    ind["industry_code"] = c1.selectbox("Industry", options, index=options.index(current) if current in options else 0,
                                        format_func=fmt, key=_k("industry"))
    custom = ind["industry_code"] == sl.CUSTOM_INDUSTRY
    if custom:
        ind["industry_name"] = c2.text_input("Industry name", ind.get("industry_name") or "",
                                             key=_k("industry_name"), help="e.g. Waste incinerator, Dairy")
        st.caption("Not in the standards library: nothing is suggested. Enter this factory's limits in Step 6 "
                   "from its consent; everything else (points, channels, reports) works as for any industry.")
        ind["plant_category"], ind["plant_category_other"] = "", ""
        fields = {"production_capacity", "plant_commissioning_date"}      # for the record only
    else:
        ind["industry_name"] = ""
        fields = industry_fields(cat, ind["industry_code"])
    pcs = cat.plant_categories(ind["industry_code"]) if "plant_category" in fields else []
    pc_codes = [""] + [p["code"] for p in pcs] + [OTHER_CHOICE]
    pc_names = {p["code"]: p["name"] for p in pcs}
    pc_names[OTHER_CHOICE] = "Other (not in the list)"
    if pcs:
        cur = ind.get("plant_category") or ""
        if cur and cur not in pc_codes:          # no longer in the catalogue: keep it visible
            pc_codes.insert(1, cur)
            pc_names[cur] = f"{cur} (no longer in the catalogue)"
        ind["plant_category"] = c2.selectbox(
            "Plant category / subcategory", pc_codes, index=pc_codes.index(cur) if cur in pc_codes else 0,
            format_func=lambda c: pc_names.get(c, "(not specified)"), key=_k("plant_cat"),
            help="Only helps: it decides which library limits are suggested in Step 6. Results always "
                 "use the limits entered in Step 6.")
        if ind["plant_category"] == OTHER_CHOICE:
            ind["plant_category_other"] = c2.text_input(
                "Plant category name", ind.get("plant_category_other") or "", max_chars=OTHER_NAME_MAX,
                key=_k("plant_cat_other"), help="e.g. Dairy, Malt, Edible oil").strip()
            c2.caption("Not in the catalogue: library limits that depend on the category are not "
                       "suggested. Enter this factory's limits in Step 6 from its consent.")
        else:
            ind["plant_category_other"] = ""

    # Only the plant details this industry's rules use are asked (regulatory.fields).
    c1, c2, c3 = st.columns(3)
    if "production_capacity" in fields:
        cap = c1.text_input("Production capacity", "" if ind.get("production_capacity") is None
                            else f"{ind['production_capacity']:g}", key=_k("cap"))
        try:
            ind["production_capacity"] = to_number(cap)
        except ValueError:
            c1.error("Enter a number")
        hint = (cat.industries.get(ind["industry_code"]) or {}).get("capacity_unit_hint", "")
        ind["production_capacity_unit"] = c2.text_input("Capacity unit",
                                                        ind.get("production_capacity_unit") or hint,
                                                        key=_k("cap_unit"))
    if "plant_commissioning_date" in fields:
        cd = to_date(ind.get("commissioning_date")) if ind.get("commissioning_date") else None
        picked = c3.date_input("Plant commissioning date", value=cd, min_value=date(1900, 1, 1),
                               max_value=date(2100, 12, 31), key=_k("commissioned"), format="YYYY-MM-DD")
        ind["commissioning_date"] = picked.isoformat() if picked else None
    if custom:
        return
    if ind["industry_code"] and not fields & {"plant_category", "production_capacity", "plant_commissioning_date"}:
        st.info("No plant details (category, capacity, commissioning date) are needed: none of this "
                "industry's rules depend on them.")
    if ind["industry_code"]:
        rules = [r for r in cat.rules.values() if not r["scope"]["industries"]
                 or ind["industry_code"] in r["scope"]["industries"]]
        statuses: dict[str, int] = {}
        for r in rules:
            for v in r["versions"]:
                statuses[v["status"]] = statuses.get(v["status"], 0) + 1
        st.caption(f"Regulatory catalogue: {len(rules)} rules in scope for this industry "
                   f"({', '.join(f'{n} {s}' for s, n in sorted(statuses.items())) or 'none'}). "
                   "Steps 5-6 ask only for the information these rules need.")


def step3_processes(draft: dict, cat) -> None:
    st.caption("A factory can have several process units. Suggestions come from the industry catalogue; "
               "edit, remove or add anything — the list is not an exhaustive schema.")
    ind = draft["industry"].get("industry_code")
    if st.button("Add suggested process units & monitoring points", disabled=not ind,
                 help="Adds the industry template's units and their stacks/outlets (Step 4)."):
        draft["process_units"], draft["monitoring_points"] = suggest_from_industry(draft, cat)
        _reset_editor("process_units")
        _reset_editor("monitoring_points")
        st.rerun()
    pc_options = cat.process_categories_for(ind) if ind else list(cat.process_categories)
    for p in draft["process_units"]:
        if p.get("process_category") and p["process_category"] not in pc_options:
            pc_options.append(p["process_category"])
    fields = industry_fields(cat, ind)
    schema = {"process_unit_id": "text", "name": "text", "process_category": "text"}
    hidden: tuple = ("capacity", "capacity_unit")
    if "process_capacity" in fields:
        schema.update({"capacity": "num", "capacity_unit": "text"})
        hidden = ()
    rows = _editor("process_units", draft["process_units"], schema, {
        "process_unit_id": st.column_config.TextColumn("process_unit_id", required=True,
                                                       help="Stable ID, e.g. KILN_1"),
        "process_category": st.column_config.SelectboxColumn("process_category", options=pc_options,
                                                             required=True),
    })
    draft["process_units"] = _merge_attributes(rows, draft["process_units"], "process_unit_id", hidden)
    with st.expander("Process categories in the catalogue"):
        st.dataframe(pd.DataFrame([{"code": c, "name": p["name"], "media": ", ".join(p["media"])}
                                   for c, p in cat.process_categories.items()]), hide_index=True)


def step4_points(draft: dict, cat) -> None:
    st.caption("Stacks (AIR) and effluent outlets (EFFLUENT). Each needs a stable monitoring_point_id "
               "(it becomes the station ID used by the collector and reports).")
    pu_ids = [p["process_unit_id"] for p in draft["process_units"] if p.get("process_unit_id")]
    fields = industry_fields(cat, draft["industry"].get("industry_code"))
    optional = {"discharge_destination": "text"}
    schema = {"monitoring_point_id": "text", "name": "text", "medium": "text", "point_type": "text",
              "process_unit_id": "text", "location": "text"}
    schema.update({k: t for k, t in optional.items() if k in fields})
    schema["monitoring_method"] = "text"
    hidden = tuple(k for k in optional if k not in fields)
    rows = _editor("monitoring_points", draft["monitoring_points"], schema, {
        "monitoring_point_id": st.column_config.TextColumn("monitoring_point_id", required=True, max_chars=40),
        "medium": st.column_config.SelectboxColumn("medium", options=list(MEDIA), required=True),
        "point_type": st.column_config.SelectboxColumn(
            "point_type", options=sorted({t for ts in POINT_TYPES.values() for t in ts}), required=True),
        "process_unit_id": st.column_config.SelectboxColumn("process_unit_id", options=pu_ids, required=True),
        "discharge_destination": st.column_config.TextColumn(
            "discharge_destination", help="EFFLUENT only, e.g. inland surface water, public sewer, land, ZLD"),
        "monitoring_method": st.column_config.SelectboxColumn("monitoring_method", options=MONITORING_METHODS),
    })
    draft["monitoring_points"] = _merge_attributes(rows, draft["monitoring_points"], "monitoring_point_id", hidden)


def _attribute_widget(definition: dict, value, key: str):
    label = definition["label"] + (f" ({definition['unit']})" if definition.get("unit") else "")
    help_text = definition.get("help") or None
    dt = definition["data_type"]
    if dt in ("category", "multi_category") and definition.get("options"):
        values = option_values(definition) + [OTHER_CHOICE]
        labels = {**option_labels(definition), OTHER_CHOICE: "Other (not in the list)"}
        if dt == "multi_category":
            cur = [v for v in (value or []) if v in values]
            return st.multiselect(label, values, default=cur, format_func=lambda v: labels.get(v, v),
                                  key=key, help=help_text) or None
        opts = [""] + values
        return st.selectbox(label, opts, index=opts.index(value) if value in opts else 0,
                            format_func=lambda v: labels.get(v, v) if v else "(not provided)",
                            key=key, help=help_text) or None
    if dt == "boolean":
        opts = ["", "yes", "no"]
        cur = "" if value is None else ("yes" if value in (True, "yes", "true") else "no")
        picked = st.selectbox(label, opts, index=opts.index(cur), key=key, help=help_text,
                              format_func=lambda v: v or "(not provided)")
        return None if not picked else picked == "yes"
    if dt == "date":
        cur = to_date(value) if value else None
        picked = st.date_input(label, value=cur, min_value=date(1900, 1, 1), max_value=date(2100, 12, 31),
                               key=key, help=help_text, format="YYYY-MM-DD")
        return picked.isoformat() if picked else None
    text = st.text_input(label, "" if value is None else str(value), key=key, help=help_text)
    if dt == "number":
        try:
            return to_number(text)
        except ValueError:
            st.error(f"{definition['label']}: enter a number")
            return value
    return text.strip() or None


def _set_attribute(draft: dict, scope: str, entity_id: str, key: str, value) -> None:
    if scope == "site":
        target = draft.setdefault("site_attributes", {})
    else:
        items = draft["process_units"] if scope == "process_unit" else draft["monitoring_points"]
        id_key = "process_unit_id" if scope == "process_unit" else "monitoring_point_id"
        entity = next((e for e in items if e.get(id_key) == entity_id), None)
        if entity is None:
            return
        target = entity.setdefault("attributes", {})
    if value is None:
        target.pop(key, None)
    else:
        target[key] = value


def step5_applicability(draft: dict, cat, as_of: date, statuses) -> None:
    requests = required_attributes(cat, draft, as_of, statuses)
    missing_builtin = missing_builtin_attributes(cat, draft, as_of, statuses)
    if not draft["monitoring_points"]:
        st.info("Add monitoring points (Step 4) first: applicability is evaluated per monitoring point.")
        return
    if not requests and not missing_builtin:
        st.success("The candidate rules need no additional information for this factory.")
    if missing_builtin:
        st.warning("Candidate rules use information that is empty in earlier steps:")
        st.dataframe(pd.DataFrame([{"information": m["label"], "enter it in": m["captured_in"],
                                    "monitoring point": m["monitoring_point_id"],
                                    "needed by": ", ".join(sorted(set(m["rules"])))}
                                   for m in missing_builtin]), hide_index=True)
    groups: dict[tuple, list] = {}
    for r in requests:
        groups.setdefault((r["scope"], r["entity_id"], r["entity_label"]), []).append(r)
    for (scope, entity_id, label), items in groups.items():
        st.markdown(f"**{label}**")
        cols = st.columns(2)
        for i, r in enumerate(items):
            with cols[i % 2]:
                value = attribute_value(draft, scope, entity_id, r["attribute"])
                new = _attribute_widget(r["definition"], value, _k(f"attr_{scope}_{entity_id}_{r['attribute']}"))
                _set_attribute(draft, scope, entity_id, r["attribute"], new)
                okey = other_key(r["attribute"])
                if new == OTHER_CHOICE or (isinstance(new, list) and OTHER_CHOICE in new):
                    typed = st.text_input(f"{r['definition']['label']}: what is it?",
                                          attribute_value(draft, scope, entity_id, okey) or "",
                                          max_chars=OTHER_NAME_MAX,
                                          key=_k(f"attr_{scope}_{entity_id}_{okey}")).strip()
                    _set_attribute(draft, scope, entity_id, okey, typed or None)
                    st.caption("Not in the catalogue: library limits that need one of the listed answers "
                               "are not suggested. Enter them in Step 6 from the factory's consent.")
                else:
                    _set_attribute(draft, scope, entity_id, okey, None)


MEDIUM_WORD = {"AIR": "Air", "EFFLUENT": "Water"}
LIMIT_SCHEMA = {"monitored": "tick", "monitoring_point_id": "text", "parameter": "text", "limit_type": "text", "min": "num",
                "max": "num", "unit": "text", "averaging": "text", "source": "text", "rule_code": "text",
                "version_no": "int"}
SHOWN = ("monitoring_point_id", "parameter", "limit_type", "min", "max", "unit", "rule_code", "source")


def _library_panel(draft: dict, cat, report) -> None:
    """Optional: fill limits from the standards library (the regulatory catalogue)."""
    suggestions = sl.library_suggestions(draft, report)
    if not suggestions:
        return
    attr_label = {k: v.get("label", k) for k, v in cat.attributes.items()}
    with st.expander("Fill from the standards library (India: CPCB / E(P) Rules)",
                     expanded=not draft.get("site_limits")):
        new = [x for x in suggestions if x["state"] == "ok"
               and not sl.rows_for(draft, x["monitoring_point_id"], x["parameter"])]
        if st.button(f"Add {len(new)} library limit(s)", disabled=not new, key=_k("lib_add_all"),
                     help="Adds every limit the library gives one clear answer for. Edit or delete rows after."):
            sl.fill_from_library(draft, report)
            _reset_editor("site_limits")
            st.rerun()
        for x in suggestions:
            where = f"{x['monitoring_point_id']} · {x['parameter_name']}"
            have = sl.rows_for(draft, x["monitoring_point_id"], x["parameter"])
            c1, c2 = st.columns([1.4, 3])
            c1.markdown(where)
            if x["state"] == "missing":
                asked = ", ".join(attr_label.get(a, a) for a in x["missing_attributes"]) or "an answer"
                c2.caption(f"Library limit depends on {asked}: answer it in Step 5")
                continue
            for o in x["options"]:
                label = sl.limit_text(o)
                if have:
                    c2.caption(f"{label}  ·  " + ("added" if have[0].get("rule_code") == o["rule_code"]
                                                   else "a limit is already entered"))
                elif c2.button(f"Use {sl.limit_text(o)} ({o['rule_code']})", key=_k(f"lib_{where}_{o['rule_code']}")):
                    sl.add_row(draft, o)
                    _reset_editor("site_limits")
                    st.rerun()
                elif len(x["options"]) > 1:
                    c2.caption(label)


def _new_parameter_form(draft: dict, cat) -> None:
    with st.expander("Add a parameter that is not in the list"):
        c1, c2, c3, c4 = st.columns([1, 1.6, 1, 0.9])
        code = c1.text_input("Code", key=_k("np_code"), help="e.g. HCL, HF, TOC (max 15 characters)")
        name = c2.text_input("Name", key=_k("np_name"), help="e.g. Hydrogen chloride")
        unit = c3.text_input("Unit", key=_k("np_unit"), help="e.g. mg/Nm3")
        c4.write("")
        if c4.button("Add parameter", key=_k("np_add")):
            errors = sl.add_custom_parameter(cat, draft, code.strip().upper(), name, unit)
            for e in errors:
                st.error(e)
            if not errors:
                _reset_editor("site_limits")
                st.rerun()
        if draft.get("custom_parameters"):
            st.caption("Added: " + ", ".join(f"{p['code']} ({p.get('name') or p['code']}, {p['unit']})"
                                             for p in draft["custom_parameters"]))


def step6_limits(draft: dict, cat, report) -> None:
    if (draft["industry"].get("plant_category") == OTHER_CHOICE
            or draft["industry"].get("industry_code") == sl.CUSTOM_INDUSTRY):
        what = (draft["industry"].get("plant_category_other") or draft["industry"].get("industry_name")
                or "this factory")
        st.info(f"**{what}** is not in the standards library: limits that depend on it are not suggested. "
                "Enter them below from the factory's consent (Consent to Operate).")
    _library_panel(draft, cat, report)
    _new_parameter_form(draft, cat)
    mp_ids = [m["monitoring_point_id"] for m in draft["monitoring_points"] if m.get("monitoring_point_id")]
    if not mp_ids:
        st.info("Add monitoring points (Step 4) first.")
        return
    rows = _editor("site_limits", draft.get("site_limits") or [], LIMIT_SCHEMA, {
        "monitored": st.column_config.CheckboxColumn("monitor", default=True,
                                                     help="Untick if this factory does not monitor the parameter"),
        "monitoring_point_id": st.column_config.SelectboxColumn("point", options=mp_ids, required=True),
        "parameter": st.column_config.SelectboxColumn("parameter", options=sl.parameter_options(cat, draft),
                                                      required=True),
        "limit_type": st.column_config.SelectboxColumn("limit type", options=list(sl.LIMIT_TYPES),
                                                       help="max = not above · min = not below · range = min to max"),
        "min": st.column_config.NumberColumn("min", help="for min / range"),
        "max": st.column_config.NumberColumn("max", help="for max / range"),
        "unit": st.column_config.TextColumn("unit", help="blank = the parameter's usual unit"),
        "averaging": None,      # kept for library rows, not asked
        "source": None,         # stored (library rows keep their table reference), not shown
        "rule_code": None,
        "version_no": None,
    })
    cleaned = []
    for r in rows:
        c = sl.clean_row(r)
        if c["parameter"] and not c["unit"]:
            c["unit"] = sl.parameter_unit(cat, draft, c["parameter"])
        cleaned.append(c)
    draft["site_limits"] = cleaned
    sl.detach_edited_rows(draft, report)
    shown = lambda rs: [tuple(r.get(k) for k in SHOWN) for r in rs]     # noqa: E731
    if shown(draft["site_limits"]) != shown([{**sl.blank_row(), **r} for r in rows]):
        _reset_editor("site_limits")      # show filled units / cleared library codes
        st.rerun()
    if draft["site_limits"]:
        on = sl.monitored_rows(draft)
        off = len(draft["site_limits"]) - len(on)
        st.markdown(f"**{len(on)} monitored**" + (f" ({off} not monitored)" if off else "") + ": " + "  ·  ".join(
            f"{r['monitoring_point_id']} {sl.parameter_name(cat, draft, r['parameter'])} {sl.limit_text(r)}"
            for r in on))
        # Entered limits that differ from a library suggestion: shown, never changed.
        for sev, msg in sl.cross_check(draft, report):
            (st.warning if sev == "warning" else st.caption)(msg)


def step7_devices(draft: dict, cat, assignments) -> None:
    st.caption("Device configuration is independent of regulatory limits. Register addresses must come from "
               "the DAS vendor document or a verified register scan (sidebar: Register Scanner). Synthetic "
               "layouts are allowed only for devices marked **simulated**.")
    dev_schema = {"device_id": "text", "name": "text", "model": "text", "simulated": "bool", "protocol": "text",
                  "host": "text", "port": "int", "serial_port": "text", "baudrate": "int", "parity": "text",
                  "stopbits": "int", "unit_id": "int", "timeout_s": "num", "register": "text",
                  "address_base": "int", "interval_s": "num", "retries": "int", "backoff_s": "num",
                  "das_type": "text", "period_minutes": "text", "status_type": "text", "status_bits": "text",
                  "ts_format": "text"}
    if not draft["devices"] and st.button("Add a device"):
        draft["devices"] = [blank_device()]
        _reset_editor("devices")
        st.rerun()
    if draft["devices"]:
        st.caption("A factory can have any number of DAS units: one row each, every one with its own "
                   "address (simulated ones: port 5020, 5021 ...). Each gets its own collector.")
        if st.button("Add another DAS", key=_k("add_das")):
            ids = [d.get("device_id") for d in draft["devices"]]
            draft["devices"].append(blank_device(ids, devices=draft["devices"]))
            _reset_editor("devices")
            st.rerun()
    draft["devices"] = _editor("devices", draft["devices"], dev_schema, {
        "device_id": st.column_config.TextColumn("device_id", required=True),
        "simulated": st.column_config.CheckboxColumn("simulated", help="General simulator / test device"),
        "protocol": st.column_config.SelectboxColumn("protocol", options=["tcp", "rtu"], required=True),
        "parity": st.column_config.SelectboxColumn("parity", options=["N", "E", "O"]),
        "register": st.column_config.SelectboxColumn("register", options=["holding", "input"]),
        "address_base": st.column_config.NumberColumn(
            "address_base", help="0 = 0-based, 1 = 1-based, 40001 = 4xxxx documented addresses"),
        "interval_s": st.column_config.NumberColumn("poll interval_s", help="Gateway polling interval "
                                                    "(not the DAS record interval, not the averaging period)"),
        "das_type": st.column_config.SelectboxColumn(
            "DAS sends", options=list(DAS_TYPE_LABELS),
            help="; ".join(f"{k} = {v}" for k, v in DAS_TYPE_LABELS.items())
            + ". For period_1h and period_n enter the period's registers in the block_* columns. "
            "Blank = das_averages."),
        "period_minutes": st.column_config.SelectboxColumn(
            "every N min", options=[""] + [str(n) for n in DAS_PERIOD_CHOICES],
            help="Only for period_n: how often the DAS publishes an average (minutes). It must fit "
                 "evenly into one hour. Reports then show only periods that are whole multiples "
                 "of it (e.g. 30-min DAS: no 15-minute report)."),
        "status_type": st.column_config.SelectboxColumn(
            "status", options=["code", "bits", "none"],
            help="code = a number per flag (status_map per channel); bits = one bit per condition "
                 "(status_bits); none = the DAS has no status register. Blank = code."),
        "status_bits": st.column_config.TextColumn(
            "status_bits", help="Only for status bits, from the vendor register map: bit:flag in "
                                "priority order, e.g. 3:F,5:C,6:M,0:U (first set bit wins; when the "
                                "U bit is not set the value is F)"),
        "ts_format": st.column_config.SelectboxColumn(
            "time format", options=list(TS_FORMAT_LABELS),
            help="; ".join(f"{k} = {v}" for k, v in TS_FORMAT_LABELS.items()) + ". Blank = unix."),
    })
    dev_ids = [d["device_id"] for d in draft["devices"] if d.get("device_id")]
    if not dev_ids:
        return

    st.markdown("**Parameters with a limit in Step 6** (one channel each)")
    targets = measured_targets(draft, assignments, cat)
    off_targets = unmonitored_targets(draft, cat)
    stale = unmonitored_mappings(draft, cat)
    mapped = {(m["monitoring_point_id"], m["parameter"]) for m in draft["mappings"]}
    stale_keys = {(m["monitoring_point_id"], sl.resolve_parameter(cat, draft, m["parameter"]) or m["parameter"])
                  for m in stale}
    rows = [{**t, "channel": "mapped" if (t["monitoring_point_id"], t["parameter"]) in mapped else "not mapped"}
            for t in targets]
    rows += [{**t, "channel": "not monitored – channel still mapped"
              if (t["monitoring_point_id"], t["parameter"]) in stale_keys else "not monitored"}
             for t in off_targets]
    if rows:
        grey = lambda r: ["color: #888" if str(r["channel"]).startswith("not monitored") else ""] * len(r)  # noqa: E731
        st.dataframe(pd.DataFrame(rows).style.apply(grey, axis=1), hide_index=True, width="stretch")
    else:
        st.caption("No limit is entered in Step 6 yet. You can still map channels manually below.")
    if stale:
        names = ", ".join(f"{m['monitoring_point_id']} {m['parameter']}" for m in stale)
        if st.button(f"Remove {len(stale)} channel(s) of not-monitored parameters",
                     help=f"Unticked in Step 6 but still mapped: {names}. Removes them from this draft only "
                          "(the database and stored data are not touched)."):
            remove_mappings(draft, stale)
            _reset_editor("channels")
            _reset_editor("mappings")
            st.rerun()
    c1, c2, c3 = st.columns([1, 1.3, 1.3])
    dev_pick = c1.selectbox("Device", dev_ids, key=_k("dev_pick"))
    device = next(d for d in draft["devices"] if d["device_id"] == dev_pick)
    unmapped = [t for t in targets if (t["monitoring_point_id"], t["parameter"]) not in mapped]
    if c2.button(f"Create {len(unmapped)} channel(s) with EMPTY addresses", disabled=not unmapped,
                 help="Fill the addresses from the vendor register document or a register scan."):
        add_channels_for_targets(draft, dev_pick, unmapped)
        _reset_editor("channels")
        _reset_editor("mappings")
        st.rerun()
    if c3.button("Apply synthetic simulator layout", disabled=not device.get("simulated"),
                 help="Only for simulated devices: creates missing channels and numbers all channels "
                      "base + 10·index (fields 0/2/3/5/7/8)."):
        add_channels_for_targets(draft, dev_pick, unmapped, synthetic=True)
        apply_synthetic_layout(draft, dev_pick)
        _reset_editor("channels")
        _reset_editor("mappings")
        st.rerun()

    st.markdown("**Device channels** (documented register addresses; no limits here)")
    ch_schema = {"device_id": "text", "channel_id": "text", "minute_addr": "int", "minute_status_addr": "int",
                 "minute_ts_addr": "int", "block_addr": "int", "block_status_addr": "int", "block_ts_addr": "int",
                 "datatype": "text", "word_order": "text", "status_map": "text", "scale": "num", "offset": "num",
                 "address_source": "text"}
    assert list(ch_schema) == CHANNEL_FIELDS
    draft["channels"] = _editor("channels", draft["channels"], ch_schema, {
        "device_id": st.column_config.SelectboxColumn("device_id", options=dev_ids, required=True),
        "datatype": st.column_config.SelectboxColumn(
            "datatype", options=["uint16", "int16", "uint32", "int32", "float32", "float64", "int64"]),
        "word_order": st.column_config.SelectboxColumn("word_order", options=VALID_WORD_ORDERS),
        "status_map": st.column_config.TextColumn("status_map", help="code:flag pairs, e.g. " + DEFAULT_STATUS_MAP),
        "address_source": st.column_config.SelectboxColumn("address_source", options=list(ADDRESS_SOURCES),
                                                           required=True),
    })
    st.markdown("**Channel mappings** — device channel → monitoring point + parameter")
    ch_ids = sorted({c["channel_id"] for c in draft["channels"] if c.get("channel_id")})
    mp_ids = [m["monitoring_point_id"] for m in draft["monitoring_points"] if m.get("monitoring_point_id")]
    draft["mappings"] = _editor("mappings", draft["mappings"],
                                {"device_id": "text", "channel_id": "text", "monitoring_point_id": "text",
                                 "parameter": "text", "unit": "text"}, {
        "device_id": st.column_config.SelectboxColumn("device_id", options=dev_ids, required=True),
        "channel_id": st.column_config.SelectboxColumn("channel_id", options=ch_ids, required=True),
        "monitoring_point_id": st.column_config.SelectboxColumn("monitoring_point_id", options=mp_ids, required=True),
        "parameter": st.column_config.SelectboxColumn("parameter", options=sl.parameter_options(cat, draft),
                                                      required=True),
        "unit": st.column_config.TextColumn("unit", help="blank = catalogue unit"),
    })
    st.caption("Extra non-regulated channels (O2, flow, temperature) can be mapped too. A regulated parameter "
               "without a channel is reported as manual / lab monitoring.")


def _issue_table(issues, step: int | None = None) -> None:
    rows = [i.to_dict() for i in issues if step is None or i.step == step]
    if rows:
        df = pd.DataFrame(rows)[["severity", "step", "step_name", "message"]]
        st.dataframe(df, hide_index=True, width="stretch")


def step8_activate(draft: dict, cat, report, assignments, issues_no_review) -> None:
    from storage.site_config import SiteConfig
    from tools.onboarding_ui import fingerprint, show_readings

    errors = [i for i in issues_no_review if i.severity == "error"]
    warnings = [i for i in issues_no_review if i.severity == "warning"]
    st.markdown(f"**Checks:** {len(errors)} error(s), {len(warnings)} warning(s) across steps 1-7")
    _issue_table(issues_no_review)
    if errors:
        st.error("Fix the errors above before testing and activation.")
        return

    # Every DAS of the factory: one run-time profile each (stored in the database on activation).
    try:
        exports = export_site_devices(draft, cat, assignments)
        profiles = runtime_profiles(exports)
    except Exception as exc:
        st.error(f"Cannot build the DAS configuration: {exc}")
        return
    for _, _, _, export_warnings in exports:
        for w in export_warnings:
            st.warning(w)
    texts = {name: yaml.safe_dump(dev, sort_keys=False, allow_unicode=True) for name, dev, _, _ in exports}
    site_view = view_site_dict(exports)
    site_text = yaml.safe_dump(site_view, sort_keys=False, allow_unicode=True)
    site = draft["site"]
    site_id = site["site_id"]
    names = [p.device for p in profiles]
    onboarding = exports[0][2].get("onboarding") or {}
    # The draft as the database would hold it (not stored yet): the simulator test, the
    # comparison with the active version and activation all use this, no file.
    draft_cfg = SiteConfig(site_id=site_id, name=site.get("name") or site_id, config_version_id=0,
                           version_no=0, devices=tuple(profiles), onboarding=onboarding, draft=draft)
    st.markdown(f"**{len(profiles)} DAS** (one collector each; stored in the database on activation)")
    st.dataframe(pd.DataFrame(das_rows(profiles, draft["devices"])), hide_index=True, use_container_width=True)
    with st.expander("View the configuration as YAML (the database is the master; no file is written)"):
        st.write("**Site** (every DAS, channels and limits)")
        st.download_button("Download site YAML", site_text, file_name=f"{site_id}_site.yaml",
                           mime="text/yaml", key=_k("dl_site"))
        st.code(site_text, language="yaml")
        for name, text in texts.items():
            st.write(f"**DAS {name}** (device configuration only, no limits)")
            st.download_button(f"Download {name} YAML", text, file_name=f"{site_id}_{name}.yaml",
                               mime="text/yaml", key=_k(f"dl_{name}"))
            st.code(text, language="yaml")
    # Reviewer name/approval and confirmed_at change on every redraw; they are not technical.
    technical = copy.deepcopy(site_view)
    technical.get("onboarding", {}).pop("review", None)
    for a in technical.get("onboarding", {}).get("compliance_assignments") or []:
        if isinstance(a, dict):
            a.pop("confirmed_at", None)
    current = fingerprint(yaml.safe_dump(technical, sort_keys=False, allow_unicode=True), *texts.values())

    st.markdown("**1. Offline validation** (the collector's own checks, every DAS)")
    if st.button("Validate configuration"):
        errs = offline_errors(profiles)
        if errs:
            st.session_state.pop("onb_validated", None)
            for e in errs:
                st.error(e)
        else:
            st.session_state["onb_validated"] = current
            st.success("Valid: " + "; ".join(f"{p.device} {len(p.channels)} channels" for p in profiles)
                       + f", site_id {profiles[0].site_id}.")
    validated = st.session_state.get("onb_validated") == current

    st.markdown("**2. Communication test** (read-only, optional)")
    c1, c2 = st.columns([1, 2])
    test_name = c1.selectbox("DAS to test", names, key=_k("test_das")) if len(names) > 1 else names[0]
    device = find(draft["devices"], "device_id", test_name) or draft["devices"][0]
    target = c2.radio("Test against", ["Real DAS (read-only)", "Temporary simulator"], horizontal=True,
                      index=1 if device.get("simulated") else 0, key=_k("test_target"),
                      help="Temporary simulator: one per DAS, built from this configuration in memory, "
                           "stopped after the test.")
    if not validated:
        st.caption("Click 'Validate configuration' first; the test uses the validated configuration.")
    b1, b2, _ = st.columns([1.3, 1.3, 2])
    run_one = b1.button(f"Test {test_name}", disabled=not validated, key=_k("test_one"))
    run_all = len(names) > 1 and b2.button(f"Test every DAS ({len(names)})", disabled=not validated,
                                           key=_k("test_all"))
    if run_one or run_all:
        temporary = target.startswith("Temporary")
        chosen = names if run_all else [test_name]
        with st.spinner("Testing " + ", ".join(chosen)
                        + (" against temporary simulators (up to about 1 minute)..." if temporary else "...")):
            found = communication_test(draft_cfg, chosen, temporary)
        stored = st.session_state.get("onb_test_results") or {}
        if stored.get("fp") != current:
            stored = {"fp": current, "results": {}}
        for name, (live, runtime_profile) in found.items():
            stored["results"][name] = {"live": live, "profile": runtime_profile, "temporary": temporary}
        st.session_state["onb_test_results"] = stored
    stored = st.session_state.get("onb_test_results") or {}
    results = stored.get("results") if stored.get("fp") == current else {}
    if results:
        st.dataframe(pd.DataFrame([
            {"DAS": n, "Against": "temporary simulator" if r["temporary"] else "real DAS",
             "Result": "passed" if r["live"] is not None and r["live"].ok else "failed",
             "Errors": "; ".join((r["live"].errors if r["live"] is not None else [])[:3])}
            for n, r in results.items()]), hide_index=True, use_container_width=True)
        shown = results.get(test_name)
        if shown:
            live, runtime_profile = shown["live"], shown["profile"]
            if runtime_profile is not None and live is not None:
                show_readings(runtime_profile, live, temporary=shown["temporary"])
            elif live is not None:
                for e in live.errors:
                    st.error(e)
            if live is not None and live.ok:
                st.success(f"Communication test passed for {test_name}: values decoded with timestamps and "
                           "status flags.")
        untested = [n for n in names if n not in results]
        if untested:
            st.caption("Not tested yet: " + ", ".join(untested))

    final = validate_all(draft, cat, report, required_attributes(cat, draft, _as_of(draft), _statuses(draft)),
                         missing_builtin_attributes(cat, draft, _as_of(draft), _statuses(draft)), assignments,
                         None)
    final_errors = [i for i in final if i.severity == "error"]

    st.markdown("**3. Activate** (stored in the database)")
    exists = _site_in_database(site["site_id"])
    points = {m["monitoring_point_id"] for m in draft["mappings"]}
    params = {(m["monitoring_point_id"], m["parameter"]) for m in draft["mappings"]}
    simulated = [d["device_id"] for d in draft["devices"] if d.get("simulated")]
    if exists:
        st.caption(f"Site {site['site_id']} already exists. Activating makes a new configuration version "
                   "(the old one is kept as history).")
        _show_changes(site_id, profiles, onboarding)
    else:
        st.caption(f"Saves {len(params)} parameter(s) on {len(points)} monitoring point(s) and "
                   f"{len(profiles)} DAS to the database.")

    confirm_key = _k("confirm_update")
    c1, c2 = st.columns([1.2, 2])
    start_sim = c2.checkbox(f"Start simulator after activation ({', '.join(simulated)})", value=True,
                            key=_k("start_sim")) if simulated else False
    if final_errors:
        c1.button("Update existing site" if exists else "Activate", type="primary", disabled=True,
                  key=_k("activate_off"))
        st.caption(":red[Fix the errors listed above first.]")
    elif exists and not st.session_state.get(confirm_key):
        if c1.button("Update existing site", type="primary", key=_k("update")):
            st.session_state[confirm_key] = True
            st.rerun()
    else:
        go = False
        if exists:
            st.warning(f"Are you sure? This replaces the active configuration of {site['site_id']}.")
            y, n, _ = st.columns([1, 1, 3])
            go = y.button("Yes, update", type="primary", key=_k("yes_update"))
            if n.button("Cancel", key=_k("cancel_update")):
                st.session_state.pop(confirm_key, None)
                st.rerun()
        else:
            go = c1.button("Activate", type="primary", key=_k("activate"))
        if go:
            st.session_state.pop(confirm_key, None)
            check_errors = offline_errors(profiles)
            if check_errors:
                st.error("The configuration did not pass the check, nothing was saved:")
                for e in check_errors:
                    st.caption(f":red[{e}]")
            else:
                st.session_state[_k("act_result")] = _activate(
                    draft, cat, report, assignments, exports, profiles, final, start_sim)
                st.rerun()

    result = st.session_state.get(_k("act_result"))
    if result:
        if result.get("db_error"):
            st.error(f"Not activated: the database could not be updated ({result['db_error']}). "
                     "Nothing was changed; the draft is kept. Check the database and press Activate again.")
        else:
            lines = [f"Activated: {result['site']} configuration v{result['version_no']} — {result['params']} "
                     f"parameter(s) on {result['points']} monitoring point(s), {result['das']} DAS."]
            if result.get("sim_ports"):
                lines.insert(1, "Simulator started: " + ", ".join(f"{d} on port {p}"
                                                                  for d, p in result["sim_ports"].items()))
            st.success("  \n".join(lines))
            for d, msg in (result.get("sim_errors") or {}).items():
                st.warning(f"Simulator for {d} not started: {msg}")
            _collector_panel(result["site"], result["version_no"])


def _show_changes(site_id: str, profiles: list, onboarding: dict) -> None:
    """What activating this draft changes against the active database version."""
    from storage.site_config import SiteNotReady, config_changes, load_site_config
    try:
        old = load_site_config(site_id, use_cache=False)
    except SiteNotReady:
        st.caption("The active version holds no run-time setup yet (listed as setup incomplete): "
                   "this activation completes it.")
        return
    except Exception as exc:
        st.caption(f"Cannot compare with the active version: {exc}")
        return
    changes = config_changes(old, profiles, onboarding)
    with st.expander(f"What changes from v{old.version_no}: "
                     + (f"{len(changes)} change(s)" if changes else "no change to DAS, channels or limits"),
                     expanded=bool(changes)):
        if not changes:
            st.write("DAS units, channels, registers and limits are the same as the active version "
                     "(names, company or review details may differ).")
        for line in changes:
            st.markdown(f"- {line}")


def _collector_panel(site_id: str, version_no: int) -> None:
    """After activation: the collector of each DAS (running ones reload by themselves)."""
    from gateway.settings import Settings
    from storage.site_config import load_site_config
    from tools.process_control import das_collector_status, start_das_collector
    try:
        cfg = load_site_config(site_id, use_cache=False)
    except Exception as exc:
        st.caption(f"Collector status not available: {exc}")
        return
    running = [d for d in cfg.device_names if das_collector_status(cfg, d)["running"]]
    stopped = [d for d in cfg.device_names if d not in running]
    if running:
        st.info(f"Collector running for {', '.join(running)}: it loads configuration v{version_no} by itself "
                "within about 60 s (no restart needed).")
    if stopped:
        if st.button(f"Start collector{'s' if len(stopped) > 1 else ''} ({', '.join(stopped)})", type="primary",
                     key=_k("start_collectors")):
            dsn = Settings().db_dsn
            for d in stopped:
                start_das_collector(cfg, d, dsn)
            st.rerun()
    else:
        st.caption("Every DAS has a collector running.")
    st.caption("Collectors keep running in the background; see and stop them on page 3. Collector & Simulator.")


DAS_KIND_SHORT = {"das_averages": "1-min + 15-min averages", "instant": "live values (we average)",
                  "period_15m": "15-min values", "period_1h": "1-hour values"}


def das_rows(profiles: list, devices: list) -> list:
    """Step 8 table: one row per DAS."""
    rows = []
    for p in profiles:
        d = find(devices, "device_id", p.device) or {}
        c = p.connection
        kind = (f"{p.period_minutes}-min values" if p.das_type == "period_n"
                else DAS_KIND_SHORT.get(p.das_type, p.das_type))
        rows.append({"DAS": p.device, "Name": d.get("name") or "", "Sends": kind,
                     "Address": (f"{c.host}:{c.port}" if c.type == "tcp" else f"{c.serial_port} {c.baudrate}")
                                + f" unit {c.unit_id}",
                     "Poll every": f"{p.polling.interval_s:g} s", "Channels": len(p.channels),
                     "Stations": ", ".join(dict.fromkeys(ch.station_id for ch in p.channels)),
                     "DAS kind": "simulated" if d.get("simulated") else "real"})
    return rows


def communication_test(cfg, names: list, temporary: bool) -> dict:
    """{DAS: (LiveCheck, profile)}: read-only, against the real DAS units or one temporary
    simulator each (all started together, so testing every DAS takes about 1 minute)."""
    if temporary:
        from tools.onboarding_ui import check_with_temp_simulators
        return check_with_temp_simulators(cfg, names)
    from tools.validate_site import validate_live
    out = {}
    for n in names:
        profile = cfg.device(n)
        out[n] = (validate_live(profile), profile)
    return out


def view_site_dict(exports: list) -> dict:
    """The site as one YAML to view or download (Step 8). One DAS: the site file layout it always
    had. Several: `devices:` and a `device:` on every channel. Never written or read by the project."""
    if len(exports) == 1:
        return exports[0][2]
    first = copy.deepcopy(exports[0][2])
    first["site"].pop("device", None)
    first["site"]["devices"] = [name for name, _, _, _ in exports]
    first["channels"] = [{"device": name, **ch} for name, _, site_dict, _ in exports
                         for ch in site_dict["channels"]]
    return first


def offline_errors(profiles: list) -> list:
    from tools.validate_site import validate_profile
    errors = []
    try:
        load_data_rules()
    except Exception as exc:
        errors.append(f"data rules: {exc}")
    for p in profiles:
        errors += [f"DAS {p.device}: {e}" for e in validate_profile(p)]
    return errors


def _site_in_database(site_id: str) -> bool:
    try:
        import psycopg
        from gateway.settings import Settings
        with psycopg.connect(Settings().db_dsn, connect_timeout=3) as conn, conn.cursor() as cur:
            cur.execute("SELECT active_config_version_id FROM sites WHERE site_id = %s", (site_id,))
            row = cur.fetchone()
        return bool(row and row[0])
    except Exception:
        return False


def _activate(draft, cat, report, assignments, exports, profiles, issues, start_sim) -> dict:
    """Store in the database (the master), then save the draft and start the simulators.
    Nothing is activated when the database cannot be updated. No site file is written."""
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    trial = copy.deepcopy(draft)
    trial["assignments"] = assignments
    trial["status"] = "activated"
    trial["review"].update(approved=True, approved_at=now)
    trial["review"]["reviewer"] = (trial["review"].get("reviewer") or "").strip() or "onboarding user"
    result = {"site": draft["site"]["site_id"], "das": len(profiles),
              "params": len({(m["monitoring_point_id"], m["parameter"]) for m in draft["mappings"]}),
              "points": len({m["monitoring_point_id"] for m in draft["mappings"]})}
    onboarding = exports[0][2].get("onboarding") or {}
    stored = _persist(trial, cat, assignments, issues, report, profiles, onboarding)
    if isinstance(stored, str):
        result["db_error"] = stored
        return result
    draft.clear()
    draft.update(trial)
    result["version_no"] = stored["config_version"]["version_no"]
    draft.pop("activated_files", None)          # older drafts: files are no longer written
    draft["db_pending"] = False
    draft.setdefault("history", []).append({"at": now, "event": "activated",
                                            "note": f"by {draft['review'].get('reviewer')}; "
                                                    f"{len(draft.get('site_limits') or [])} limit(s); "
                                                    f"{len(profiles)} DAS; configuration v{result['version_no']}"})
    save_draft(draft)
    if start_sim:
        from tools.process_control import start_site_simulator
        from storage.site_config import load_site_config
        result["sim_ports"], result["sim_errors"] = {}, {}
        try:
            cfg = load_site_config(result["site"])
        except Exception as exc:
            result["sim_errors"]["all"] = str(exc)
            return result
        for d in draft["devices"]:
            if not d.get("simulated"):
                continue
            try:
                entry = start_site_simulator(cfg, d["device_id"])
                result["sim_ports"][d["device_id"]] = entry.get("port")
            except Exception as exc:
                result["sim_errors"][d["device_id"]] = str(exc)
    return result


def _persist(draft, cat, assignments, issues, report, profiles, onboarding):
    """Store the activation in PostgreSQL (with each DAS's run-time setup). Returns the
    persistence result, or the error text (nothing stored)."""
    try:
        import psycopg

        from gateway.settings import Settings
        from onboarding.persistence import persist_activation
        from storage.site_config import runtime_section

        snapshot = {"draft": copy.deepcopy(draft), "applicability": [c.to_dict() for c in report.candidates],
                    "conflicts": report.conflicts, "gaps": report.gaps, "as_of": report.as_of,
                    "catalogue_fingerprint": report.catalogue_fingerprint,
                    "runtime": runtime_section(profiles, onboarding)}
        with psycopg.connect(Settings().db_dsn, connect_timeout=3) as conn:
            result = persist_activation(conn, draft=draft, catalogue=cat, assignments=assignments,
                                        profile=profiles[0], config_snapshot=snapshot,
                                        issues=[i.to_dict() for i in issues])
        draft.setdefault("history", []).append({
            "at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(), "event": "database",
            "note": f"configuration version {result['config_version']['version_no']}, "
                    f"{result['assignments']} assignment(s)"})
        return result
    except Exception as exc:
        text = str(exc).strip()
        return text.splitlines()[0][:200] if text else type(exc).__name__


# ---- page --------------------------------------------------------------------------------------------

def _as_of(draft: dict) -> date:
    v = (draft.get("evaluation") or {}).get("as_of")
    return to_date(v) if v else date.today()


def _statuses(draft: dict):
    return (draft.get("evaluation") or {}).get("include_statuses") or None


def page_guided_onboarding() -> None:
    draft = _draft()
    cat, cat_issues = _catalogue()
    cat_errors = [i for i in cat_issues if i.level == "error"]
    if cat_errors:
        with st.expander(f":red[Regulatory catalogue has {len(cat_errors)} error(s)]"):
            for i in cat_errors:
                st.write(i.text())

    _draft_bar(draft)

    with st.sidebar.expander("Applicability settings", expanded=False):
        ev = draft["evaluation"]
        picked = st.date_input("Evaluate rules in force on", value=_as_of(draft), key=_k("as_of"),
                               format="YYYY-MM-DD")
        ev["as_of"] = picked.isoformat() if picked else None
        ev["include_statuses"] = None   # every rule in the catalogue is considered (except retired)

    as_of, statuses = _as_of(draft), _statuses(draft)
    state_list = None

    def compute():
        rep = evaluate_applicability(cat, draft, as_of, statuses)
        asg = sl.prepare(draft, rep)
        iss = validate_all(draft, cat, rep, required_attributes(cat, draft, as_of, statuses),
                           missing_builtin_attributes(cat, draft, as_of, statuses), asg, state_list,
                           include_review=False)
        return rep, asg, iss

    report, assignments, issues = compute()
    status_strip = st.empty()
    step = st.radio("Step", list(STEP_NAMES), format_func=lambda n: f"{n}. {STEP_NAMES[n]}", horizontal=True,
                    key="onb_step", label_visibility="collapsed")
    st.subheader(f"Step {step}: {STEP_NAMES[step]}")
    if step == 1:
        step1_company(draft)
    elif step == 2:
        step2_industry(draft, cat)
    elif step == 3:
        step3_processes(draft, cat)
    elif step == 4:
        step4_points(draft, cat)
    elif step == 5:
        step5_applicability(draft, cat, as_of, statuses)
    elif step == 6:
        step6_limits(draft, cat, report)
    elif step == 7:
        step7_devices(draft, cat, assignments)
    else:
        step8_activate(draft, cat, report, assignments, issues)

    # Recompute after this step's widgets wrote into the draft, so the status strip is current.
    report, assignments, issues = compute()
    marks = []
    for n in range(1, 8):
        errs = sum(1 for i in issues if i.step == n and i.severity == "error")
        warns = sum(1 for i in issues if i.step == n and i.severity == "warning")
        marks.append(f"{'❌' if errs else ('⚠️' if warns else '✅')} {n}")
    status_strip.caption("Step status: " + "  ·  ".join(marks)
                         + f"  ·  rules in force on {as_of.isoformat()}")
    if step < 8:
        step_issues = [i for i in issues if i.step == step]
        if step_issues:
            with st.expander(f"Checks for this step ({len(step_issues)})", expanded=False):
                _issue_table(issues, step)
    c1, _, c3 = st.columns([1, 4, 1])
    if step > 1:
        c1.button("← Previous", key="onb_prev", on_click=_go_step, args=(step - 1,))
    if step < 8:
        c3.button("Next →", key="onb_next", on_click=_go_step, args=(step + 1,))


def _go_step(n: int) -> None:
    st.session_state["onb_step"] = n
