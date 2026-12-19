"""Regulatory applicability engine.

Input: an onboarding draft (factory, process units, monitoring points, attribute
values) and the regulatory catalogue. Output: for every monitoring point, every
candidate rule with

    APPLICABLE       scope and all conditions hold; requirement resolved
    NOT_APPLICABLE   scope or a condition is false
    UNRESOLVED       information is missing / cannot be compared, or a formula
                     input is missing: never silently assigned

plus the explanation (which conditions matched, which failed, what is missing),
conflicts (several applicable rules for the same point + parameter) and gaps
(candidate rules exist for a parameter but none applies).

Scope is evaluated with the same three-valued condition engine, so a missing
plant category produces UNRESOLVED rather than a silent mismatch.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date

from regulatory.calculations import run_calculation
from regulatory.catalogue import Catalogue
from regulatory.conditions import (FALSE, TRUE, UNKNOWN, attributes_used, describe, evaluate,
                                   to_number)

APPLICABLE = "APPLICABLE"
NOT_APPLICABLE = "NOT_APPLICABLE"
UNRESOLVED = "UNRESOLVED"

_SCOPE_ATTR = {
    "industries": "industry",
    "plant_categories": "plant_category",
    "process_categories": "process_category",
    "media": "medium",
    "point_types": "point_type",
}


# ---- attribute context -------------------------------------------------------------

def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def site_context(draft: dict) -> dict:
    ind = draft.get("industry") or {}
    site = draft.get("site") or {}
    ctx = {
        "industry": ind.get("industry_code") or None,
        "plant_category": ind.get("plant_category") or None,
        "plant_commissioning_date": ind.get("commissioning_date") or None,
        "production_capacity": ind.get("production_capacity"),
        "geographic_state": site.get("geographic_state") or None,
    }
    for k, v in (draft.get("site_attributes") or {}).items():
        if not _blank(v):
            ctx[k] = v
    return ctx


def process_unit_context(pu: dict | None) -> dict:
    if not pu:
        return {}
    ctx = {"process_category": pu.get("process_category") or None,
           "process_capacity": pu.get("capacity")}
    for k, v in (pu.get("attributes") or {}).items():
        if not _blank(v):
            ctx[k] = v
    return ctx


def monitoring_point_context(mp: dict) -> dict:
    ctx = {
        "medium": mp.get("medium") or None,
        "point_type": mp.get("point_type") or None,
        "stack_height_m": mp.get("stack_height_m"),
        "discharge_destination": mp.get("discharge_destination") or None,
    }
    for k, v in (mp.get("attributes") or {}).items():
        if not _blank(v):
            ctx[k] = v
    return ctx


def point_context(draft: dict, mp: dict) -> dict:
    pu = next((p for p in draft.get("process_units") or []
               if p.get("process_unit_id") == mp.get("process_unit_id")), None)
    ctx = site_context(draft)
    ctx.update({k: v for k, v in process_unit_context(pu).items() if not _blank(v)})
    ctx.update({k: v for k, v in monitoring_point_context(mp).items() if not _blank(v)})
    return ctx


def scope_condition(scope: dict) -> dict:
    leaves = []
    for key, attr in _SCOPE_ATTR.items():
        values = scope.get(key) or []
        if values:
            leaves.append({"attribute": attr, "op": "IN", "values": list(values),
                           "source_ref": f"rule scope: {key}"})
    return {"all": leaves}


# ---- results ---------------------------------------------------------------------------

@dataclass
class Candidate:
    key: str
    monitoring_point_id: str
    process_unit_id: str
    rule_code: str
    rule_title: str
    rule_type: str
    authority_level: str
    jurisdiction: str
    version_no: int
    verification_status: str
    applicability: str
    scope_traces: list
    condition_traces: list
    missing_attributes: list
    condition_text: str
    requirements: list
    source: dict
    references: dict
    effective_from: str | None
    effective_to: str | None
    warnings: list = field(default_factory=list)
    fingerprint: str = ""

    @property
    def parameters(self) -> list[str]:
        return [r["parameter"] for r in self.requirements]

    def to_dict(self) -> dict:
        return {
            "key": self.key, "monitoring_point_id": self.monitoring_point_id,
            "process_unit_id": self.process_unit_id, "rule_code": self.rule_code,
            "rule_title": self.rule_title, "rule_type": self.rule_type,
            "authority_level": self.authority_level, "jurisdiction": self.jurisdiction,
            "version_no": self.version_no, "verification_status": self.verification_status,
            "applicability": self.applicability,
            "scope_traces": [t.to_dict() for t in self.scope_traces],
            "condition_traces": [t.to_dict() for t in self.condition_traces],
            "missing_attributes": list(self.missing_attributes),
            "condition_text": self.condition_text, "requirements": self.requirements,
            "source": self.source, "references": self.references,
            "effective_from": self.effective_from, "effective_to": self.effective_to,
            "warnings": list(self.warnings), "fingerprint": self.fingerprint,
        }


@dataclass
class ApplicabilityReport:
    as_of: str
    candidates: list
    conflicts: list
    gaps: list
    points_without_rules: list
    catalogue_fingerprint: str

    def by_point(self, mp_id: str) -> list:
        return [c for c in self.candidates if c.monitoring_point_id == mp_id]

    def get(self, key: str):
        return next((c for c in self.candidates if c.key == key), None)

    def needing_decision(self) -> list:
        return [c for c in self.candidates if c.applicability in (APPLICABLE, UNRESOLVED)]


# ---- requirement resolution ------------------------------------------------------------

def limit_text(req: dict) -> str:
    unit = f" {req.get('unit')}" if req.get("unit") else ""
    sym = {"LTE": "≤", "LT": "<", "GTE": "≥", "GT": ">"}
    if req.get("kind") == "range":
        lo_b = "[" if req.get("min_inclusive", True) else "("
        hi_b = "]" if req.get("max_inclusive", True) else ")"
        return f"{lo_b}{req.get('min'):g} – {req.get('max'):g}{hi_b}{unit}"
    value = req.get("value")
    if value is None:
        return "not resolved"
    return f"{sym.get(req.get('operator'), req.get('operator'))} {float(value):g}{unit}"


def _resolve_requirement(cat: Catalogue, req: dict, ctx: dict) -> dict:
    out = dict(req)
    out["parameter_name"] = (cat.parameters.get(req["parameter"]) or {}).get("name", req["parameter"])
    out["parameter_kind"] = (cat.parameters.get(req["parameter"]) or {}).get("kind", "measured")
    out["calculation_result"] = None
    out["resolved"] = True
    out["missing_inputs"] = []
    if req["kind"] == "calculated":
        calc = run_calculation(req.get("calculation") or {}, ctx)
        out["calculation_result"] = calc.to_dict()
        if calc.ok:
            out["value"] = calc.value
        else:
            out["value"] = None
            out["resolved"] = False
            out["missing_inputs"] = list(calc.missing_inputs)
        out["requirement_type"] = "calculated requirement"
    else:
        out["requirement_type"] = "fixed range" if req["kind"] == "range" else "fixed limit"
    out["limit_text"] = limit_text(out)
    # Onboarding-time check of physical requirements (e.g. actual stack height vs required).
    if out["parameter"] == "STACK_HEIGHT" and out.get("value") is not None:
        actual = None
        try:
            actual = to_number(ctx.get("stack_height_m"))
        except ValueError:
            actual = None
        if actual is not None:
            ok = _compare(req.get("operator") or "GTE", actual, float(out["value"]))
            out["design_check"] = {"actual": actual, "required": out["value"], "unit": out["unit"],
                                   "result": "meets requirement" if ok else "DOES NOT MEET requirement"}
    return out


def _compare(op: str, actual: float, limit: float) -> bool:
    return {"LTE": actual <= limit, "LT": actual < limit,
            "GTE": actual >= limit, "GT": actual > limit}.get(op, False)


def _fingerprint(data: dict) -> str:
    blob = json.dumps(data, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ---- public API --------------------------------------------------------------------------

def _rule_iter(cat: Catalogue, as_of: date, include_statuses):
    for rule in cat.rules.values():
        version = cat.version_in_force(rule, as_of, include_statuses)
        if version is not None:
            yield rule, version


def candidate_rules_for_point(cat: Catalogue, draft: dict, mp: dict, as_of: date,
                              include_statuses=None):
    """Rules whose scope is not definitely false for this monitoring point."""
    ctx = point_context(draft, mp)
    for rule, version in _rule_iter(cat, as_of, include_statuses):
        scope_out = evaluate(scope_condition(rule["scope"]), ctx, cat.attributes)
        if scope_out.result != FALSE:
            yield rule, version, scope_out, ctx


def required_attributes(cat: Catalogue, draft: dict, as_of: date, include_statuses=None) -> list[dict]:
    """Non-builtin attributes referenced by candidate rules, grouped by where to ask them.

    Returns [{scope, entity_id, entity_label, attribute, definition, rules: [codes]}].
    """
    requests: dict[tuple, dict] = {}
    units = {p.get("process_unit_id"): p for p in draft.get("process_units") or []}
    for mp in draft.get("monitoring_points") or []:
        for rule, version, _scope, _ctx in candidate_rules_for_point(cat, draft, mp, as_of, include_statuses):
            keys = attributes_used(version["conditions"])
            for req in version["requirements"]:
                for inp in ((req.get("calculation") or {}).get("inputs") or []):
                    if inp.get("attribute") and inp["attribute"] not in keys:
                        keys.append(inp["attribute"])
            for key in keys:
                definition = cat.attributes.get(key)
                if definition is None or definition.get("builtin"):
                    continue
                scope = definition["scope"]
                if scope == "site":
                    entity_id, label = "site", "Factory / site"
                elif scope == "process_unit":
                    pu = units.get(mp.get("process_unit_id"))
                    if not pu:
                        continue
                    entity_id = pu["process_unit_id"]
                    label = f"Process unit {pu.get('name') or entity_id}"
                else:
                    entity_id = mp["monitoring_point_id"]
                    label = f"Monitoring point {mp.get('name') or entity_id}"
                item = requests.setdefault((scope, entity_id, key), {
                    "scope": scope, "entity_id": entity_id, "entity_label": label,
                    "attribute": key, "definition": definition, "rules": []})
                if rule["rule_code"] not in item["rules"]:
                    item["rules"].append(rule["rule_code"])
    order = {"site": 0, "process_unit": 1, "monitoring_point": 2}
    return sorted(requests.values(), key=lambda r: (order[r["scope"]], r["entity_id"], r["attribute"]))


def missing_builtin_attributes(cat: Catalogue, draft: dict, as_of: date, include_statuses=None) -> list[dict]:
    """Built-in attributes referenced by candidate rules but empty in steps 1-4."""
    out: dict[tuple, dict] = {}
    for mp in draft.get("monitoring_points") or []:
        for rule, version, scope_out, ctx in candidate_rules_for_point(cat, draft, mp, as_of, include_statuses):
            keys = set(attributes_used(version["conditions"])) | set(scope_out.missing)
            for key in keys:
                definition = cat.attributes.get(key) or {}
                if definition.get("builtin") and _blank(ctx.get(key)):
                    item = out.setdefault((key, mp["monitoring_point_id"]), {
                        "attribute": key, "label": definition.get("label", key),
                        "captured_in": definition.get("captured_in", ""),
                        "monitoring_point_id": mp["monitoring_point_id"], "rules": []})
                    item["rules"].append(rule["rule_code"])
    return list(out.values())


def evaluate_applicability(cat: Catalogue, draft: dict, as_of: date | None = None,
                           include_statuses=None) -> ApplicabilityReport:
    as_of = as_of or date.today()
    candidates: list[Candidate] = []
    points_without_rules = []
    for mp in draft.get("monitoring_points") or []:
        mp_id = mp["monitoring_point_id"]
        found = False
        for rule, version, scope_out, ctx in candidate_rules_for_point(cat, draft, mp, as_of, include_statuses):
            found = True
            cond_out = evaluate(version["conditions"], ctx, cat.attributes)
            requirements = [_resolve_requirement(cat, r, ctx) for r in version["requirements"]]
            missing = list(dict.fromkeys(scope_out.missing + cond_out.missing))
            if scope_out.result == TRUE and cond_out.result == TRUE:
                calc_missing = [m for r in requirements for m in r["missing_inputs"]]
                if calc_missing or not all(r["resolved"] for r in requirements):
                    applicability = UNRESOLVED
                    missing += [m for m in calc_missing if m not in missing]
                else:
                    applicability = APPLICABLE
            elif FALSE in (scope_out.result, cond_out.result):
                applicability = NOT_APPLICABLE
            else:
                applicability = UNRESOLVED
            source = dict(cat.sources.get(version.get("source_id") or "") or {})
            warnings = []
            if version["status"] != "verified":
                warnings.append({
                    "illustrative": "ILLUSTRATIVE rule — not verified law",
                    "legacy_unverified": "Legacy limit — source not verified",
                    "draft": "Draft rule — not reviewed",
                }.get(version["status"], f"status {version['status']}"))
            for r in requirements:
                if r.get("design_check") and "NOT" in r["design_check"]["result"]:
                    warnings.append(f"Stack height {r['design_check']['actual']:g} m is below the "
                                    f"required {r['design_check']['required']:g} m")
            cand = Candidate(
                key=f"{mp_id}|{rule['rule_code']}|v{version['version_no']}",
                monitoring_point_id=mp_id, process_unit_id=str(mp.get("process_unit_id") or ""),
                rule_code=rule["rule_code"], rule_title=rule["title"], rule_type=rule["rule_type"],
                authority_level=rule["authority_level"], jurisdiction=rule["jurisdiction"],
                version_no=int(version["version_no"]), verification_status=version["status"],
                applicability=applicability, scope_traces=scope_out.traces,
                condition_traces=cond_out.traces, missing_attributes=missing,
                condition_text=describe(version["conditions"]), requirements=requirements,
                source=source,
                references={k: version.get(k) for k in ("clause_ref", "table_ref", "page_ref",
                                                        "publication_date", "reviewed_by", "reviewed_at")},
                effective_from=version.get("effective_from"), effective_to=version.get("effective_to"),
                warnings=warnings,
            )
            cand.fingerprint = _fingerprint({
                "key": cand.key, "applicability": applicability,
                "requirements": [{k: r.get(k) for k in ("parameter", "kind", "operator", "value", "min",
                                                        "max", "unit", "averaging_period")}
                                 for r in requirements],
                "traces": [t.to_dict() for t in cond_out.traces],
            })
            candidates.append(cand)
        if not found:
            points_without_rules.append(mp_id)

    conflicts, gaps = [], []
    by_param: dict[tuple, list] = {}
    for c in candidates:
        for p in c.parameters:
            by_param.setdefault((c.monitoring_point_id, p), []).append(c)
    for (mp_id, param), cands in by_param.items():
        applicable = [c for c in cands if c.applicability == APPLICABLE]
        rules = {c.rule_code for c in applicable}
        if len(rules) > 1:
            levels = sorted({c.authority_level for c in applicable})
            policy = _matching_policy(cat, levels)
            conflicts.append({
                "monitoring_point_id": mp_id, "parameter": param,
                "rules": sorted(rules), "authority_levels": levels,
                "policy": policy,
                "message": (f"Applied reviewed policy {policy['policy_id']}: {policy.get('resolution')}"
                            if policy else
                            "More than one applicable requirement. Both are preserved; a domain expert "
                            "must confirm the precedence (the platform does not pick the stricter or "
                            "looser limit)."),
            })
        if not applicable and not any(c.applicability == UNRESOLVED for c in cands):
            gaps.append({
                "monitoring_point_id": mp_id, "parameter": param,
                "candidate_rules": sorted({c.rule_code for c in cands}),
                "message": (f"No candidate rule applies for {param}. The catalogue may not contain the "
                            "matching source row; verify against the source (no limit is invented)."),
            })
    return ApplicabilityReport(
        as_of=as_of.isoformat(), candidates=candidates, conflicts=conflicts, gaps=gaps,
        points_without_rules=points_without_rules, catalogue_fingerprint=cat.fingerprint())


def _matching_policy(cat: Catalogue, levels: list[str]) -> dict | None:
    for p in cat.policies or []:
        if str(p.get("status")) != "verified":
            continue
        wanted = set(p.get("authority_levels") or [])
        if wanted and set(levels) <= wanted:
            return p
    return None
