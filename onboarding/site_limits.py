"""Site limits: the limits a factory must meet, entered in onboarding (Step 6).

Each site keeps its own list of limit rows (``draft["site_limits"]``), one per
monitoring point + parameter:

    {"monitoring_point_id": "STACK_1", "parameter": "PM", "limit_type": "max",
     "min": None, "max": 30.0, "unit": "mg/Nm3", "averaging": "daily average",
     "source": "Consent to Operate No. 123, condition 4",
     "rule_code": "", "version_no": None, "monitored": True}

* A row can be typed by hand (any country, any permit) or filled from a standards
  library (today: the regulatory catalogue, Indian rules). A library row keeps its
  ``rule_code`` / ``version_no`` / source / averaging (stored, not shown in Step 6); once
  its values are edited it becomes the site's own limit and the rule code is cleared.
* Source and averaging are optional (Step 6 does not ask for them).
* ``monitored`` (the tick in Step 6, default True): an unticked row keeps its limit but the
  parameter gets no channel in Step 7 and is left out of reports and analytics.
* Limits are never written into device or channel configuration.

Older drafts / site files have no ``site_limits``; they are filled from the limits that
were confirmed before (``from_assignments``) or from the library (``fill_from_library``).
"""
from __future__ import annotations

import re

from onboarding.compliance import AUTO_BY, _now, parameter_rows
from regulatory.rule_matcher import APPLICABLE, ApplicabilityReport

LIMIT_TYPES = ("max", "min", "range")
LIMIT_TYPE_LABELS = {"max": "maximum (not above)", "min": "minimum (not below)", "range": "range (min to max)"}
AVERAGING_OPTIONS = ["", "15-minute value", "half-hourly average", "hourly average", "daily average",
                     "monthly average", "instantaneous"]
FIELDS = ["monitoring_point_id", "parameter", "limit_type", "min", "max", "unit", "averaging", "source",
          "rule_code", "version_no", "monitored"]
CUSTOM_INDUSTRY = "CUSTOM"
PARAM_CODE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,14}$")   # parameter_code is VARCHAR(15)

# Physical bounds used only to catch typing mistakes (not regulatory values).
PHYSICAL = {"pH": (0.0, 14.0), "O2": (0.0, 21.0)}
MAY_BE_NEGATIVE = {"TEMP"}


def _num(v):
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "bad"
    return None if f != f else f    # NaN -> None


def blank_row(mp_id: str = "", parameter: str = "", unit: str = "") -> dict:
    return {"monitoring_point_id": mp_id, "parameter": parameter, "limit_type": "max", "min": None,
            "max": None, "unit": unit, "averaging": "", "source": "", "rule_code": "", "version_no": None, "monitored": True}


def is_monitored(row: dict) -> bool:
    """Rows without the tick (older files) count as monitored."""
    v = row.get("monitored", True)
    return True if v is None or v == "" else bool(v) and str(v).strip().lower() not in ("false", "0", "no")


def monitored_rows(draft: dict) -> list[dict]:
    return [r for r in draft.get("site_limits") or [] if is_monitored(r)]


def clean_row(row: dict) -> dict:
    out = blank_row()
    out.update({k: row.get(k) for k in FIELDS if k in row})
    for k in ("monitoring_point_id", "parameter", "limit_type", "unit", "averaging", "source", "rule_code"):
        out[k] = str(out.get(k) or "").strip()
    out["limit_type"] = out["limit_type"] or "max"
    for k in ("min", "max"):
        v = _num(out.get(k))
        out[k] = None if v == "bad" else v
    if out["limit_type"] == "max":
        out["min"] = None
    elif out["limit_type"] == "min":
        out["max"] = None
    vn = out.get("version_no")
    out["version_no"] = int(vn) if vn not in (None, "") and _num(vn) not in (None, "bad") else None
    if not out["rule_code"]:
        out["version_no"] = None
    out["monitored"] = is_monitored(out)
    return out


# ---- parameters ------------------------------------------------------------------------------

def custom_parameters(draft: dict) -> dict:
    """{code: {"name", "unit"}} parameters added in onboarding (not in the catalogue)."""
    return {p["code"]: p for p in draft.get("custom_parameters") or [] if p.get("code")}


def resolve_parameter(catalogue, draft: dict, text) -> str | None:
    code = catalogue.resolve_parameter(text)
    if code:
        return code
    raw = str(text or "").strip()
    return raw if raw in custom_parameters(draft) else None


def parameter_options(catalogue, draft: dict) -> list[str]:
    return sorted(catalogue.parameters) + sorted(c for c in custom_parameters(draft) if c not in catalogue.parameters)


def parameter_name(catalogue, draft: dict, code: str) -> str:
    p = catalogue.parameters.get(code) or custom_parameters(draft).get(code) or {}
    return str(p.get("name") or code)


def parameter_unit(catalogue, draft: dict, code: str) -> str:
    return catalogue.parameter_unit(code) or str((custom_parameters(draft).get(code) or {}).get("unit") or "")


def add_custom_parameter(catalogue, draft: dict, code: str, name: str, unit: str) -> list[str]:
    code, name, unit = str(code or "").strip(), str(name or "").strip(), str(unit or "").strip()
    errors = []
    if not PARAM_CODE_RE.match(code):
        errors.append("Code: 1-15 letters, digits or '_', starting with a letter (e.g. HCL, HF, TOC)")
    elif catalogue.resolve_parameter(code) or code in custom_parameters(draft):
        errors.append(f"'{code}' already exists: pick it from the list")
    if not unit:
        errors.append("Unit is required")
    if len(unit) > 16:
        errors.append("Unit: at most 16 characters")
    if not errors:
        draft.setdefault("custom_parameters", []).append({"code": code, "name": name or code, "unit": unit})
    return errors


# ---- limit text / library -------------------------------------------------------------------

def limit_text(row: dict) -> str:
    unit = f" {row.get('unit')}" if row.get("unit") else ""
    lo, hi = row.get("min"), row.get("max")
    if row.get("limit_type") == "range" and lo is not None and hi is not None:
        return f"{lo:g}–{hi:g}{unit}"
    if row.get("limit_type") == "min" and lo is not None:
        return f"≥ {lo:g}{unit}"
    if hi is not None:
        return f"≤ {hi:g}{unit}"
    return ""


def row_from_requirement(mp_id: str, req: dict, cand) -> dict | None:
    """A site-limit row from a catalogue requirement; None if it is not a numeric limit."""
    kind = req.get("kind")
    unit = str(req.get("unit") or "")
    if kind == "range":
        lo, hi, ltype = _num(req.get("min")), _num(req.get("max")), "range"
    elif kind == "limit" or (kind == "calculated" and req.get("resolved") and req.get("value") is not None):
        # A calculated requirement, once worked out from the site's answers, is a plain limit.
        op = str(req.get("operator") or "LTE").upper()
        value = _num(req.get("value"))
        lo, hi, ltype = (None, value, "max") if op in ("LTE", "LT") else (value, None, "min")
    else:
        return None
    refs = getattr(cand, "references", None) or {}
    source = refs.get("table_ref") or refs.get("clause_ref") or getattr(cand, "rule_title", "") or cand.rule_code
    return clean_row({"monitoring_point_id": mp_id, "parameter": req["parameter"], "limit_type": ltype,
                      "min": lo, "max": hi, "unit": unit, "averaging": str(req.get("averaging_period") or ""),
                      "source": source, "rule_code": cand.rule_code, "version_no": cand.version_no})


def _same_values(a: dict, b: dict) -> bool:
    return all(a.get(k) == b.get(k) for k in ("limit_type", "min", "max", "unit"))


def library_suggestions(draft: dict, report: ApplicabilityReport) -> list[dict]:
    """What the standards library says for each monitoring point + parameter.

    {"monitoring_point_id", "parameter", "state": ok|choose|missing, "options": [row, ...],
     "missing_attributes": [...]}. ``options`` has one row when exactly one rule applies.
    """
    out = []
    for r in parameter_rows(draft, report):
        options = []
        for c in r["applicable"]:
            req = next((q for q in c.requirements if q["parameter"] == r["parameter"]), None)
            row = row_from_requirement(r["monitoring_point_id"], req, c) if req else None
            if row:
                options.append(row)
        state = "missing" if r["unresolved"] else ("ok" if len(options) == 1 else ("choose" if options else "missing"))
        out.append({"monitoring_point_id": r["monitoring_point_id"], "parameter": r["parameter"],
                    "parameter_name": r["parameter_name"], "state": state, "options": options,
                    "missing_attributes": r["missing_attributes"]})
    return out


def _unit_key(u) -> str:
    return str(u or "").replace(" ", "").lower()


def compare_with_library(row: dict, lib: dict) -> str:
    """'same', 'stricter', 'looser', 'differs' (different kind, e.g. max vs range) or
    'not comparable' (different units) for an entered limit against a library limit."""
    if _unit_key(row.get("unit")) != _unit_key(lib.get("unit")):
        return "not comparable"
    if _same_values(row, lib):
        return "same"
    rt, lt = row.get("limit_type"), lib.get("limit_type")
    looser = stricter = False
    if rt == lt or (rt == "range" and lt in ("max", "min")):
        if lt in ("max", "range"):
            if row.get("max") is None or lib.get("max") is None:
                return "differs"
            looser |= row["max"] > lib["max"]
            stricter |= row["max"] < lib["max"]
        if lt in ("min", "range"):
            if row.get("min") is None or lib.get("min") is None:
                return "differs"
            looser |= row["min"] < lib["min"]
            stricter |= row["min"] > lib["min"]
        if rt == "range" and lt != "range":
            stricter = True          # a range adds a bound the library does not have
    else:
        return "differs"
    if looser:
        return "looser"
    return "stricter" if stricter else "same"


def cross_check(draft: dict, report: ApplicabilityReport) -> list[tuple[str, str]]:
    """(severity, message) for limits entered by hand that differ from what the library suggests
    for the same point and parameter. Never changes or picks a value: the person decides.
    Looser than the library = warning; stricter = info."""
    out = []
    library = {(s["monitoring_point_id"], s["parameter"]): s["options"]
               for s in library_suggestions(draft, report) if s["options"]}
    for row in monitored_rows(draft):
        r = clean_row(row)
        if r.get("rule_code"):
            continue                 # taken from the library unchanged
        for lib in library.get((r["monitoring_point_id"], r["parameter"])) or []:
            where = f"{r['monitoring_point_id']} {r['parameter']}"
            verdict = compare_with_library(r, lib)
            ref = f"library {limit_text(lib)} ({lib.get('rule_code')})"
            if verdict == "looser":
                out.append(("warning", f"{where}: {limit_text(r)} is looser than the {ref}; check the factory's "
                                       "consent"))
            elif verdict == "stricter":
                out.append(("info", f"{where}: {limit_text(r)} is stricter than the {ref}: fine when the "
                                    "consent says so"))
            elif verdict == "differs":
                out.append(("warning", f"{where}: {limit_text(r)} is a different kind of limit than the {ref}; "
                                       "check it"))
            elif verdict == "not comparable":
                out.append(("info", f"{where}: unit {r.get('unit')} differs from the {ref}; not compared"))
    return out


def rows_for(draft: dict, mp_id: str, parameter: str) -> list[dict]:
    return [r for r in draft.get("site_limits") or []
            if r.get("monitoring_point_id") == mp_id and r.get("parameter") == parameter]


def add_row(draft: dict, row: dict) -> bool:
    """Add a limit row unless this point + parameter already has one. Returns True if added."""
    row = clean_row(row)
    if rows_for(draft, row["monitoring_point_id"], row["parameter"]):
        return False
    draft.setdefault("site_limits", []).append(row)
    return True


def fill_from_library(draft: dict, report: ApplicabilityReport) -> int:
    """Add every library limit that is unambiguous (one rule applies) and not yet entered."""
    added = 0
    for s in library_suggestions(draft, report):
        if s["state"] == "ok" and add_row(draft, s["options"][0]):
            added += 1
    return added


def detach_edited_rows(draft: dict, report: ApplicabilityReport) -> None:
    """A library row whose values were edited becomes the site's own limit (rule code cleared)."""
    library = {(o["monitoring_point_id"], o["parameter"], o["rule_code"]): o
               for s in library_suggestions(draft, report) for o in s["options"]}
    for row in draft.get("site_limits") or []:
        if not row.get("rule_code"):
            continue
        lib = library.get((row["monitoring_point_id"], row["parameter"], row["rule_code"]))
        if lib is not None and not _same_values(row, lib):
            if row.get("source") == lib.get("source"):
                row["source"] = ""          # the library's source no longer describes the edited value
            row["rule_code"], row["version_no"] = "", None


def from_assignments(assignments: list[dict]) -> list[dict]:
    """Site-limit rows from limits confirmed with the earlier Step 6 (older drafts / site files)."""
    out, seen = [], set()
    for a in assignments or []:
        key = (a.get("monitoring_point_id"), a.get("parameter"))
        if key in seen:
            continue

        class _C:   # minimal candidate view for row_from_requirement
            rule_code = a.get("rule_code") or ""
            version_no = a.get("version_no")
            rule_title = a.get("rule_title") or ""
            references = a.get("references") or {}

        req = dict(a.get("requirement") or {})
        req.setdefault("parameter", a.get("parameter"))
        req["parameter"] = a.get("parameter")
        row = row_from_requirement(a.get("monitoring_point_id"), req, _C)
        if row:
            seen.add(key)
            out.append(row)
    return out


# ---- assignments (library rows only, kept for the database audit trail) ----------------------

def library_assignments(draft: dict, report: ApplicabilityReport) -> list[dict]:
    """Assignment snapshots for site-limit rows that come unchanged from a library rule."""
    site_id = (draft.get("site") or {}).get("site_id") or ""
    by = (draft.get("review") or {}).get("reviewer") or AUTO_BY
    at = _now()
    cands = {(c.monitoring_point_id, c.rule_code): c for c in report.candidates if c.applicability == APPLICABLE}
    out = []
    for row in monitored_rows(draft):
        c = cands.get((row.get("monitoring_point_id"), row.get("rule_code")))
        if c is None:
            continue
        for req in c.requirements:
            if req["parameter"] != row["parameter"]:
                continue
            out.append({
                "assignment_id": f"{c.key}|{req['requirement_id']}", "site_id": site_id,
                "monitoring_point_id": c.monitoring_point_id, "process_unit_id": c.process_unit_id,
                "parameter": req["parameter"], "rule_code": c.rule_code, "rule_title": c.rule_title,
                "version_no": c.version_no, "verification_status": c.verification_status,
                "authority_level": c.authority_level, "jurisdiction": c.jurisdiction, "requirement": req,
                "condition_text": c.condition_text,
                "matched_conditions": [t.to_dict() for t in c.scope_traces + c.condition_traces],
                "references": c.references, "effective_from": c.effective_from, "effective_to": c.effective_to,
                "confirmed_by": by, "confirmed_at": at, "acknowledged_unverified": False, "note": "",
                "candidate_fingerprint": c.fingerprint, "catalogue_fingerprint": report.catalogue_fingerprint,
                "evaluated_as_of": report.as_of,
            })
    return out


def prepare(draft: dict, report: ApplicabilityReport) -> list[dict]:
    """Bring the draft's site limits up to date. Returns the library assignments."""
    if draft.get("site_limits") is None:          # older draft: keep what it had confirmed
        from onboarding.compliance import build_assignments, sync_selection
        sync_selection(draft, report, (draft.get("review") or {}).get("reviewer"))
        draft["site_limits"] = from_assignments(build_assignments(draft, report))
    draft["site_limits"] = [clean_row(r) for r in draft.get("site_limits") or []]
    detach_edited_rows(draft, report)
    return library_assignments(draft, report)


# ---- checks ----------------------------------------------------------------------------------

def issues(draft: dict, catalogue) -> list[tuple[str, str]]:
    """(severity, message) for Step 6."""
    out = []
    mps = {m.get("monitoring_point_id") for m in draft.get("monitoring_points") or []}
    seen = set()
    rows = draft.get("site_limits") or []
    for i, raw in enumerate(rows):
        r = clean_row(raw)
        where = f"Limit row {i + 1} ({r['monitoring_point_id'] or '?'} / {r['parameter'] or '?'})"
        if r["monitoring_point_id"] not in mps:
            out.append(("error", f"{where}: choose a monitoring point from Step 4"))
        param = resolve_parameter(catalogue, draft, r["parameter"])
        if param is None:
            out.append(("error", f"{where}: unknown parameter; pick one from the list or add it as a new parameter"))
        key = (r["monitoring_point_id"], param or r["parameter"])
        if key in seen:
            out.append(("error", f"{where}: this point already has a limit for {r['parameter']}"))
        seen.add(key)
        if r["limit_type"] not in LIMIT_TYPES:
            out.append(("error", f"{where}: limit type must be maximum, minimum or range"))
            continue
        for k in ("min", "max"):
            if _num(raw.get(k)) == "bad":
                out.append(("error", f"{where}: {k} must be a number"))
        lo, hi = r["min"], r["max"]
        if r["limit_type"] in ("max", "range") and hi is None:
            out.append(("error", f"{where}: enter the maximum value"))
        if r["limit_type"] in ("min", "range") and lo is None:
            out.append(("error", f"{where}: enter the minimum value"))
        if r["limit_type"] == "range" and lo is not None and hi is not None and lo >= hi:
            out.append(("error", f"{where}: minimum must be below maximum"))
        if not r["unit"]:
            out.append(("error", f"{where}: unit is required"))
        if param in PHYSICAL:
            pmin, pmax = PHYSICAL[param]
            for v in (lo, hi):
                if v is not None and not pmin <= v <= pmax:
                    out.append(("error", f"{where}: {v:g} is impossible for {param} ({pmin:g}–{pmax:g})"))
        elif param not in MAY_BE_NEGATIVE:
            if any(v is not None and v < 0 for v in (lo, hi)):
                out.append(("error", f"{where}: a limit cannot be negative"))
        known = catalogue.parameter_unit(param) if param else ""
        if known and r["unit"] and r["unit"].replace(" ", "").lower() != known.replace(" ", "").lower():
            out.append(("warning", f"{where}: unit '{r['unit']}' differs from the usual unit '{known}' for "
                                   f"{param}; check the DAS reports the same unit"))
    if not rows:
        out.append(("warning", "No limits entered: readings will be stored and shown, but nothing is "
                               "checked against a limit"))
    elif not any(is_monitored(r) for r in rows):
        out.append(("warning", "No limit is ticked as monitored: no parameter gets a channel or a report"))
    return out


__all__ = ["LIMIT_TYPES", "LIMIT_TYPE_LABELS", "AVERAGING_OPTIONS", "FIELDS", "CUSTOM_INDUSTRY", "blank_row",
           "is_monitored", "monitored_rows", "clean_row", "custom_parameters", "resolve_parameter", "parameter_options", "parameter_name",
           "parameter_unit", "add_custom_parameter", "limit_text", "row_from_requirement",
           "library_suggestions", "compare_with_library", "cross_check", "rows_for", "add_row",
           "fill_from_library", "detach_edited_rows",
           "from_assignments", "library_assignments", "prepare", "issues"]
