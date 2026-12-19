"""Rule-driven factory onboarding wizard (Streamlit).

    streamlit run app.py              -> "1. Factory Onboarding"
    streamlit run tools/onboarding_ui.py

Eight steps; the draft is plain JSON in st.session_state["onb_draft"] and can be saved
to config/onboarding/<site_id>.json at any time:

    1 Company & factory      2 Industry & plant       3 Processes
    4 Monitoring points      5 Applicability info     6 Applicable standards (review)
    7 Devices & mappings     8 Test, review & activate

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

from common.device_profile import list_site_paths, load_site_profile, site_label
from common.state_rules import list_state_metadata, match_state_for_geography
from onboarding import compliance as oc
from onboarding.device_mapping import (CHANNEL_FIELDS, add_channels_for_targets, apply_synthetic_layout,
                                       export_legacy_files, measured_targets)
from onboarding.drafts import DRAFTS_DIR, draft_from_site, list_drafts, load_draft, save_draft
from onboarding.legacy_config import DEFAULT_STATUS_MAP, VALID_WORD_ORDERS
from onboarding.models import (ADDRESS_SOURCES, MEDIA, MONITORING_METHODS, POINT_TYPES,
                               blank_device, new_draft, normalize_draft, suggest_from_industry)
from onboarding.validation import STEP_NAMES, attribute_value, validate_all
from regulatory.catalogue import load_catalogue, option_labels, option_values
from regulatory.fields import industry_fields
from regulatory.conditions import FALSE, TRUE, to_date, to_number
from regulatory.rule_matcher import (APPLICABLE, NOT_APPLICABLE, UNRESOLVED, evaluate_applicability,
                                     missing_builtin_attributes, required_attributes)
from regulatory.rule_validator import validate_catalogue

STATUS_BADGE = {
    "verified": ":green-badge[verified]",
    "illustrative": ":orange-badge[ILLUSTRATIVE — not verified law]",
    "legacy_unverified": ":orange-badge[legacy — unverified]",
    "draft": ":gray-badge[draft]",
}
APPLICABILITY_BADGE = {
    APPLICABLE: ":green-badge[APPLICABLE]",
    UNRESOLVED: ":orange-badge[UNRESOLVED]",
    NOT_APPLICABLE: ":gray-badge[not applicable]",
}
DECISION_BADGE = {
    "pending": ":gray-badge[pending review]", "stale": ":red-badge[changed — review again]",
    "confirmed": ":green-badge[confirmed]", "rejected": ":red-badge[rejected]",
    "deferred": ":orange-badge[deferred]",
}
ALL_STATUSES = ["verified", "draft", "illustrative", "legacy_unverified"]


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
    for k in [k for k in st.session_state if str(k).startswith(("base_", "onb_tested", "onb_validated"))]:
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
                v = False if kind == "bool" else (None if kind in ("num", "int") else "")
            elif kind == "int":
                f = float(v)
                v = int(f) if f.is_integer() else f
            elif kind == "num":
                v = float(v)
            elif kind == "bool":
                v = bool(v)
            else:
                v = str(v).strip()
            clean[col] = v
        if all(clean[c] in (None, "", False) for c in schema):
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
            st.caption("Re-onboard an existing site")
            sites = list_site_paths()
            if sites:
                pick = st.selectbox("Site", sites, format_func=site_label, key="onb_site_pick",
                                    label_visibility="collapsed")
                if st.button("Import site into a draft", key="onb_import"):
                    cat, _ = _catalogue()
                    try:
                        _replace_draft(draft_from_site(pick, cat))
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not import: {exc}")
        if st.button("Save draft", key="onb_save_top", type="primary"):
            try:
                path = save_draft(draft)
                st.success(f"Saved {path.relative_to(ROOT)}")
            except Exception as exc:
                st.error(str(exc))
        for h in draft.get("history") or []:
            st.caption(f"{h.get('at')}: {h.get('event')} — {h.get('note', '')}")


# ---- steps ---------------------------------------------------------------------------------------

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

    states = list_state_metadata()
    names = [s["name"] for s in states]
    c1, c2, c3 = st.columns(3)
    site["geographic_state"] = c1.text_input("State (geographic)", site.get("geographic_state", ""),
                                             key=_k("geo"), help="e.g. Maharashtra, Gujarat")
    matched = match_state_for_geography(site["geographic_state"])
    current = site.get("state_rules") or matched or (names[0] if names else "")
    if matched and not site.get("state_rules"):
        current = matched
    idx = names.index(current) if current in names else 0
    site["state_rules"] = c2.selectbox(
        "State board data-handling rules", names, index=idx, key=_k("state_rules"),
        help="config/states file: DAS flags, block length, data-capture rules. This is NOT the "
             "regulatory limit catalogue.") if names else ""
    board = next((s["board"] for s in states if s["name"] == site["state_rules"]), "")
    site["authority"] = c3.text_input("Pollution control authority", site.get("authority") or board,
                                      key=_k("authority"))
    if site["geographic_state"] and not matched:
        st.caption(":orange[No state rules file is mapped to this state yet; choose one manually or add "
                   "a config/states file with `geographic_states`.]")
    c1, c2 = st.columns(2)
    site["file_name"] = c1.text_input("Site file / folder name (config/sites)",
                                      site.get("file_name") or site.get("site_id") or "", key=_k("file_name"))
    site["factory_folder"] = c2.checkbox("Save as a per-factory folder (site.yaml + device file together)",
                                         value=bool(site.get("factory_folder", True)), key=_k("folder"))


def step2_industry(draft: dict, cat) -> None:
    ind = draft["industry"]
    codes = sorted(cat.industries, key=lambda c: cat.industries[c]["name"])
    options = [""] + codes

    def fmt(c):
        if not c:
            return "(select industry)"
        return f"{cat.industries[c]['name']} [{c}]"

    c1, c2 = st.columns(2)
    current = ind.get("industry_code") or ""
    ind["industry_code"] = c1.selectbox("Industry", options, index=options.index(current) if current in options else 0,
                                        format_func=fmt, key=_k("industry"))
    fields = industry_fields(cat, ind["industry_code"])
    pcs = cat.plant_categories(ind["industry_code"]) if "plant_category" in fields else []
    pc_codes = [""] + [p["code"] for p in pcs]
    pc_names = {p["code"]: p["name"] for p in pcs}
    if pcs:
        cur = ind.get("plant_category") or ""
        ind["plant_category"] = c2.selectbox(
            "Plant category / subcategory", pc_codes, index=pc_codes.index(cur) if cur in pc_codes else 0,
            format_func=lambda c: pc_names.get(c, "(not specified)"), key=_k("plant_cat"))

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
    optional = {"stack_height_m": "num", "stack_diameter_m": "num", "discharge_destination": "text"}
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
        "stack_height_m": st.column_config.NumberColumn("stack_height_m (m)", min_value=0.0),
        "stack_diameter_m": st.column_config.NumberColumn("stack_diameter_m (m)", min_value=0.0),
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
        values = option_values(definition)
        labels = option_labels(definition)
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
                st.caption("Needed by: " + ", ".join(r["rules"]))
    st.caption("Only information referenced by candidate rules (matching industry, plant category, process "
               "and medium) is asked. Questions disappear when no candidate rule needs them.")


def _trace_rows(traces) -> list[dict]:
    icon = {TRUE: "✅", FALSE: "❌"}
    return [{"": icon.get(t.result, "❔"), "condition": f"{t.attribute} {t.op} {t.expected}".strip(),
             "actual": "(missing)" if t.actual is None else str(t.actual), "note": t.reason,
             "source ref": t.source_ref} for t in traces]


def _requirement_rows(c) -> list[dict]:
    rows = []
    for r in c.requirements:
        rows.append({
            "parameter": f"{r['parameter_name']} ({r['parameter']})",
            "requirement": r["limit_text"],
            "type": r.get("requirement_type"),
            "averaging period": r.get("averaging_period") or "not specified in catalogue",
            "reference conditions": ", ".join(f"{k}={v}" for k, v in (r.get("reference_conditions") or {}).items())
                                    or "-",
            "monitoring method": r.get("monitoring_method") or "-",
            "notes": r.get("notes") or "",
        })
    return rows


def _candidate_card(draft: dict, c, reviewer: str) -> None:
    state = oc.decision_state(draft, c)
    with st.container(border=True):
        st.markdown(f"{APPLICABILITY_BADGE[c.applicability]} {STATUS_BADGE.get(c.verification_status, '')} "
                    f"{DECISION_BADGE[state]}  \n**{c.rule_code}** v{c.version_no} — {c.rule_title}")
        st.dataframe(pd.DataFrame(_requirement_rows(c)), hide_index=True, width="stretch")
        for r in c.requirements:
            calc = r.get("calculation_result")
            if calc:
                text = calc.get("formula_text") or calc.get("implementation")
                if calc.get("ok"):
                    st.caption(f"Calculated with approved implementation `{calc['implementation']}` "
                               f"v{calc['implementation_version']}: {text}. Inputs: "
                               + ", ".join(f"{k}={v['value']} {v['unit']}" for k, v in calc["inputs"].items())
                               + f" → {calc['value']} {calc['unit']}")
                else:
                    st.caption(f"Calculation `{calc.get('implementation')}` not evaluated: missing "
                               f"{', '.join(calc.get('missing_inputs') or [])} {'; '.join(calc.get('errors') or [])}")
            if r.get("design_check"):
                fn = st.success if "meets" in r["design_check"]["result"] and "NOT" not in r["design_check"]["result"] \
                    else st.error
                fn(f"Stack height check: actual {r['design_check']['actual']:g} m vs required "
                   f"{r['design_check']['required']:g} m — {r['design_check']['result']}")
        refs = {k: v for k, v in (c.references or {}).items() if v}
        st.caption(" | ".join(f"{k}: {v}" for k, v in refs.items())
                   + (" | " if refs else "")
                   + f"effective {c.effective_from or '-'} → {c.effective_to or 'open'} | "
                   f"authority: {c.authority_level} ({c.jurisdiction})")
        st.caption(f"Applies when: {c.condition_text}")
        with st.expander("Why — matched / failed / missing conditions"):
            st.dataframe(pd.DataFrame(_trace_rows(c.scope_traces + c.condition_traces)), hide_index=True,
                         width="stretch")
        for w in c.warnings:
            st.warning(w)
        if c.missing_attributes:
            st.info("Missing information: " + ", ".join(c.missing_attributes) + " (Step 5 or Steps 1-4)")

        options = ["confirmed", "rejected", "deferred"] if c.applicability == APPLICABLE else ["deferred", "rejected"]
        cur = (draft.get("decisions") or {}).get(c.key) or {}
        cols = st.columns([1.2, 2.5, 1.6, 1])
        choice = cols[0].selectbox("Decision", options,
                                   index=options.index(cur["decision"]) if cur.get("decision") in options else 0,
                                   key=_k(f"dec_{c.key}"))
        note = cols[1].text_input("Note (required to reject/defer)", cur.get("note", ""), key=_k(f"note_{c.key}"))
        ack = False
        if c.verification_status != "verified" and choice == "confirmed":
            ack = cols[2].checkbox("I acknowledge this rule is not verified law", value=bool(cur.get(
                "acknowledged_unverified")), key=_k(f"ack_{c.key}"))
        if cols[3].button("Save", key=_k(f"save_{c.key}")):
            errors = oc.set_decision(draft, c, choice, reviewer, note, ack)
            if errors:
                for e in errors:
                    st.error(e)
            else:
                st.rerun()
        if cur:
            st.caption(f"Last decision: {cur.get('decision')} by {cur.get('by')} at {cur.get('at')}"
                       + (" — inputs changed since then, review again" if state == "stale" else ""))


def step6_standards(draft: dict, cat, report) -> None:
    # No reviewer field here: decisions are recorded under the Step 8 reviewer, if already entered.
    decided_by = (draft["review"].get("reviewer") or "").strip() or "onboarding user"
    summary = oc.review_summary(draft, report)
    counts = summary["counts"]
    c = st.columns(6)
    c[0].metric("Applicable", sum(1 for x in report.candidates if x.applicability == APPLICABLE))
    c[1].metric("Unresolved", sum(1 for x in report.candidates if x.applicability == UNRESOLVED))
    c[2].metric("Confirmed", counts.get("confirmed", 0))
    c[3].metric("Pending / stale", counts.get("pending", 0) + counts.get("stale", 0))
    c[4].metric("Conflicts", len(report.conflicts))
    c[5].metric("Gaps", len(report.gaps))
    for conflict in report.conflicts:
        st.error(f"**Conflict** {conflict['monitoring_point_id']} / {conflict['parameter']}: rules "
                 f"{', '.join(conflict['rules'])} ({', '.join(conflict['authority_levels'])}). {conflict['message']}")
    for gap in report.gaps:
        st.warning(f"**Gap** {gap['monitoring_point_id']} / {gap['parameter']}: {gap['message']} "
                   f"Candidates checked: {', '.join(gap['candidate_rules'])}")
    for mp_id in report.points_without_rules:
        st.info(f"{mp_id}: no catalogue rule covers this monitoring point (industry / process / medium).")
    if not report.candidates:
        st.info("No candidate rules. Check industry (Step 2), process categories (Step 3) and monitoring points (Step 4).")
        return
    if summary["blocking"]:
        bulk = [x for x in summary["blocking"] if x.applicability == APPLICABLE and x.verification_status == "verified"]
        if bulk and st.button(f"Confirm all {len(bulk)} pending APPLICABLE verified rules"):
            for x in bulk:
                oc.set_decision(draft, x, "confirmed", decided_by)
            st.rerun()
    for mp in draft["monitoring_points"]:
        cands = report.by_point(mp["monitoring_point_id"])
        if not cands:
            continue
        decide = [x for x in cands if x.applicability in (APPLICABLE, UNRESOLVED)]
        other = [x for x in cands if x.applicability == NOT_APPLICABLE]
        open_n = sum(1 for x in decide if oc.decision_state(draft, x) in ("pending", "stale"))
        with st.expander(f"{mp['monitoring_point_id']} — {mp.get('name', '')} ({mp.get('medium')}): "
                         f"{len(decide)} to review, {open_n} open", expanded=open_n > 0):
            for x in decide:
                _candidate_card(draft, x, decided_by)
            if other:
                st.caption("Candidate rules that do not apply:")
                st.dataframe(pd.DataFrame([{
                    "rule": f"{x.rule_code} v{x.version_no}", "parameters": ", ".join(x.parameters),
                    "status": x.verification_status,
                    "why not": "; ".join(f"{t.attribute} {t.op} {t.expected} (actual {t.actual})"
                                         for t in x.scope_traces + x.condition_traces if t.result == FALSE),
                } for x in other]), hide_index=True, width="stretch")


def step7_devices(draft: dict, cat, assignments) -> None:
    st.caption("Device configuration is independent of regulatory limits. Register addresses must come from "
               "the DAS vendor document or a verified register scan (sidebar: Register Scanner). Synthetic "
               "layouts are allowed only for devices marked **simulated**.")
    dev_schema = {"device_id": "text", "name": "text", "model": "text", "simulated": "bool", "protocol": "text",
                  "host": "text", "port": "int", "serial_port": "text", "baudrate": "int", "parity": "text",
                  "stopbits": "int", "unit_id": "int", "timeout_s": "num", "register": "text",
                  "address_base": "int", "interval_s": "num", "retries": "int", "backoff_s": "num"}
    if not draft["devices"] and st.button("Add a device"):
        draft["devices"] = [blank_device()]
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
    })
    dev_ids = [d["device_id"] for d in draft["devices"] if d.get("device_id")]
    if not dev_ids:
        return

    st.markdown("**Monitoring point parameters from confirmed requirements**")
    targets = measured_targets(draft, assignments, cat)
    mapped = {(m["monitoring_point_id"], m["parameter"]) for m in draft["mappings"]}
    if targets:
        st.dataframe(pd.DataFrame([{**t, "channel": "mapped" if (t["monitoring_point_id"], t["parameter"]) in mapped
                                    else "not mapped"} for t in targets]), hide_index=True, width="stretch")
    else:
        st.caption("No confirmed measured requirements yet (Step 6). You can still map channels manually below.")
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
        "parameter": st.column_config.SelectboxColumn("parameter", options=sorted(cat.parameters), required=True),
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
    from tools.onboarding_ui import (_check_with_temp_general_simulator, _write_onboarded_site, fingerprint,
                                     show_readings, validate_texts)

    errors = [i for i in issues_no_review if i.severity == "error"]
    warnings = [i for i in issues_no_review if i.severity == "warning"]
    st.markdown(f"**Checks:** {len(errors)} error(s), {len(warnings)} warning(s) across steps 1-7")
    _issue_table(issues_no_review)
    if errors:
        st.error("Fix the errors above before testing and activation.")
        return

    try:
        device_name, device_dict, site_dict, export_warnings = export_legacy_files(draft, cat, assignments)
        site_text = yaml.safe_dump(site_dict, sort_keys=False, allow_unicode=True)
        device_text = yaml.safe_dump(device_dict, sort_keys=False, allow_unicode=True)
    except Exception as exc:
        st.error(f"Cannot build collector files: {exc}")
        return
    for w in export_warnings:
        st.warning(w)
    site = draft["site"]
    folder = bool(site.get("factory_folder"))
    file_name = site.get("file_name") or site["site_id"]
    site_rel = f"config/sites/{file_name}/site.yaml" if folder else f"config/sites/{file_name}.yaml"
    dev_rel = f"config/sites/{file_name}/{device_name}.yaml" if folder else f"config/devices/{device_name}.yaml"
    with st.expander("Preview collector files (existing site/device format)"):
        st.write(f"**{dev_rel}** (device configuration only — no limits)")
        st.code(device_text, language="yaml")
        st.write(f"**{site_rel}**")
        st.code(site_text, language="yaml")
    # Reviewer name/approval are written into the site file too; they must not invalidate the
    # technical validation, so they are excluded from the fingerprint.
    technical = copy.deepcopy(site_dict)
    technical.get("onboarding", {}).pop("review", None)
    current = fingerprint(yaml.safe_dump(technical, sort_keys=False, allow_unicode=True), device_text)

    st.markdown("**1. Offline validation** (the collector's own loader)")
    if st.button("Validate collector files"):
        profile, errs = validate_texts(site_text, device_text, site["state_rules"], "")
        if errs:
            st.session_state.pop("onb_validated", None)
            for e in errs:
                st.error(e)
        else:
            st.session_state["onb_validated"] = current
            st.success(f"Valid: {len(profile.channels)} channels, site_id {profile.site_id}, "
                       f"profile v{profile.profile_version}.")
    validated = st.session_state.get("onb_validated") == current

    st.markdown("**2. Communication test (read-only, optional)**")
    device = draft["devices"][0]
    target = st.radio("Test against", ["Real DAS (read-only)", "Temporary General simulator"], horizontal=True,
                      index=1 if device.get("simulated") else 0, key=_k("test_target"))
    if st.button("Run communication test", disabled=not validated):
        if target.startswith("Temporary"):
            with st.spinner("Starting a temporary General simulator and waiting for the first 1-minute value..."):
                live, runtime_profile = _check_with_temp_general_simulator(site_text, device_text)
            if runtime_profile is not None:
                show_readings(runtime_profile, live)
            for e in ([] if runtime_profile is not None else live.errors):
                st.error(e)
        else:
            profile, _ = validate_texts(site_text, device_text, site["state_rules"], "")
            live = show_readings(profile)
        if live.ok:
            st.session_state["onb_tested"] = current
            st.success("Communication test passed: values decoded with timestamps and status flags.")
    if st.session_state.get("onb_tested") == current:
        st.caption("Communication tested for these exact files.")

    st.markdown("**3. Review & approval**")
    review = draft["review"]
    c1, c2 = st.columns(2)
    review["reviewer"] = c1.text_input("Authorised reviewer", review.get("reviewer", ""), key=_k("reviewer8"))
    review["role"] = c2.text_input("Role", review.get("role", ""), key=_k("role8"))
    review["notes"] = st.text_area("Review notes", review.get("notes", ""), key=_k("notes8"), height=70)
    unverified = sorted({a["rule_code"] for a in assignments if a["verification_status"] != "verified"})
    if unverified:
        st.warning(f"{len(unverified)} assigned rule(s) are not verified law: {', '.join(unverified)}. "
                   "They were individually acknowledged in Step 6.")
    review["approved"] = st.checkbox(
        "I have reviewed the factory configuration, applicable requirements, sources and device mappings",
        value=bool(review.get("approved")), key=_k("approved8"))
    final = validate_all(draft, cat, report, required_attributes(cat, draft, _as_of(draft), _statuses(draft)),
                         missing_builtin_attributes(cat, draft, _as_of(draft), _statuses(draft)), assignments,
                         [s["name"] for s in list_state_metadata()])
    final_errors = [i for i in final if i.severity == "error"]

    st.markdown("**4. Activate**")
    target_path = ROOT / site_rel
    overwrite_ok = True
    if target_path.exists():
        overwrite_ok = st.checkbox(f"{site_rel} already exists — overwrite it", key=_k("overwrite"))
    c1, c2, c3 = st.columns(3)
    if c1.button("Save draft", key="onb_save_bottom"):
        st.success(f"Saved {save_draft(draft).relative_to(ROOT)}")
    can_activate = validated and not final_errors and overwrite_ok
    if not validated:
        st.caption("Run offline validation first.")
    for i in final_errors:
        if i.step == 8:
            st.caption(f":red[{i.message}]")
    activate = c2.button("Activate onboarding", type="primary", disabled=not can_activate)
    start_sim = c3.checkbox("Start General simulator after activation", value=bool(device.get("simulated")),
                            key=_k("start_sim"), disabled=not device.get("simulated"))
    if activate:
        _activate(draft, cat, report, assignments, site_text, device_text, device_name, folder, file_name,
                  final, start_sim and bool(device.get("simulated")), _write_onboarded_site)
    if draft.get("status") == "activated" and draft.get("db_pending"):
        if st.button("Retry database persistence"):
            _persist(draft, cat, assignments, final, report)


def _activate(draft, cat, report, assignments, site_text, device_text, device_name, folder, file_name,
              issues, start_sim, write_fn) -> None:
    saved = write_fn(folder, file_name, device_name, site_text, device_text)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    draft["assignments"] = assignments
    draft["status"] = "activated"
    draft["review"]["approved_at"] = now
    draft["activated_files"] = {"site": str(saved.relative_to(ROOT)) if str(saved).startswith(str(ROOT))
                                else str(saved)}
    draft.setdefault("history", []).append({"at": now, "event": "activated",
                                            "note": f"by {draft['review'].get('reviewer')}; "
                                                    f"{len(assignments)} requirement assignment(s)"})
    st.success(f"Wrote {draft['activated_files']['site']} and the device file. "
               "Start its collector from '3. Collector & Simulator'.")
    _persist(draft, cat, assignments, issues, report)
    st.caption(f"Draft saved: {save_draft(draft).relative_to(ROOT)}")
    if start_sim:
        try:
            from tools.process_control import start_site_simulator
            profile = load_site_profile(saved)
            entry = start_site_simulator(profile.site_id, str(saved))
            st.success(f"General simulator started on port {entry.get('port')} (PID {entry.get('pid')}).")
        except Exception as exc:
            st.error(f"Could not start the General simulator: {exc}")


def _persist(draft, cat, assignments, issues, report) -> None:
    try:
        import psycopg

        from gateway.settings import Settings
        from onboarding.persistence import persist_activation

        site_path = ROOT / draft["activated_files"]["site"]
        profile = load_site_profile(site_path)
        snapshot = {"draft": copy.deepcopy(draft), "applicability": [c.to_dict() for c in report.candidates],
                    "conflicts": report.conflicts, "gaps": report.gaps, "as_of": report.as_of,
                    "catalogue_fingerprint": report.catalogue_fingerprint}
        with psycopg.connect(Settings().db_dsn, connect_timeout=3) as conn:
            result = persist_activation(conn, draft=draft, catalogue=cat, assignments=assignments,
                                        profile=profile, config_snapshot=snapshot,
                                        issues=[i.to_dict() for i in issues])
        draft["db_pending"] = False
        st.success(f"Database: configuration version {result['config_version']['version_no']} active, "
                   f"{result['assignments']} assignment(s), {result['regulatory']['rules']} catalogue rules seeded.")
    except Exception as exc:
        draft["db_pending"] = True
        st.warning(f"Files are saved, but the database was not updated: {exc}. Apply migrations "
                   "(`python -m tools.migrate_db`) and use 'Retry database persistence'.")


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
        chosen = st.multiselect("Rule statuses to consider", ALL_STATUSES,
                                default=ev.get("include_statuses") or ALL_STATUSES, key=_k("statuses"),
                                help="Remove 'illustrative' / 'legacy_unverified' to see only verified rules.")
        ev["include_statuses"] = None if set(chosen) == set(ALL_STATUSES) else chosen

    as_of, statuses = _as_of(draft), _statuses(draft)
    state_list = [s["name"] for s in list_state_metadata()]

    def compute():
        rep = evaluate_applicability(cat, draft, as_of, statuses)
        asg = oc.build_assignments(draft, rep)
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
        step6_standards(draft, cat, report)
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
