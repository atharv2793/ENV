"""Regulatory master-data catalogue: loading and normalisation.

Sources of data (all YAML, all versioned in git, seeded to PostgreSQL by
onboarding.persistence):

    config/regulatory/*.yaml          sources, industries, process categories,
                                      attributes, extra parameters, precedence
    config/regulatory/rules/*.yaml    compliance rules with versions
    config/compliance/parameters.yaml measured-parameter catalogue (existing file)

This catalogue is the ONLY place compliance limits are defined. Onboarding users never
type limits: they describe the factory, the engine finds the rules, and a reviewer
confirms them. Reports and simulators read limits from here (see regulatory.limits).

Rules are kept as plain dicts so that a rule version can be snapshotted verbatim into
an assignment (reports stay reproducible when the catalogue changes later).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import yaml

from regulatory.conditions import to_date

ROOT = Path(__file__).resolve().parent.parent
REGULATORY_DIR = ROOT / "config" / "regulatory"
MEASURED_PARAMETERS_FILE = ROOT / "config" / "compliance" / "parameters.yaml"

MEDIA = ("AIR", "EFFLUENT")
RULE_STATUSES = ("verified", "draft", "illustrative", "legacy_unverified", "retired")
AUTHORITY_LEVELS = ("central_statutory", "state_specific", "consent_condition", "internal_threshold")
RULE_TYPES = ("emission_limit", "discharge_limit", "stack_height", "monitoring_requirement", "other")
REQUIREMENT_KINDS = ("limit", "range", "calculated")
LIMIT_OPERATORS = ("LTE", "LT", "GTE", "GT")
SCOPE_KEYS = ("industries", "plant_categories", "process_categories", "media", "point_types")


def code_of(text) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", str(text or "").upper()).strip("_")


def norm(text) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").strip().lower()).strip("_")


def _read(path: Path) -> dict:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _iso(value):
    if value is None or value == "":
        return None
    return to_date(value).isoformat()


def option_values(definition: dict) -> list[str]:
    out = []
    for o in (definition or {}).get("options") or []:
        out.append(str(o.get("value")) if isinstance(o, dict) else str(o))
    return out


def option_labels(definition: dict) -> dict:
    out = {}
    for o in (definition or {}).get("options") or []:
        if isinstance(o, dict):
            out[str(o.get("value"))] = str(o.get("label") or o.get("value"))
        else:
            out[str(o)] = str(o)
    return out


@dataclass
class Catalogue:
    sources: dict = field(default_factory=dict)
    industries: dict = field(default_factory=dict)
    process_categories: dict = field(default_factory=dict)
    attributes: dict = field(default_factory=dict)
    parameters: dict = field(default_factory=dict)
    rules: dict = field(default_factory=dict)
    policies: list = field(default_factory=list)
    load_errors: list = field(default_factory=list)

    # ---- lookups ---------------------------------------------------------
    def resolve_parameter(self, text) -> str | None:
        if text is None or str(text).strip() == "":
            return None
        raw = str(text).strip()
        if raw in self.parameters:
            return raw
        key = norm(raw)
        for code, p in self.parameters.items():
            if norm(code) == key or key in {norm(a) for a in p.get("aliases") or []}:
                return code
        return None

    def parameter_unit(self, code: str) -> str:
        return str((self.parameters.get(code) or {}).get("unit") or "")

    def industry_name(self, code: str) -> str:
        return str((self.industries.get(code) or {}).get("name") or code)

    def plant_categories(self, industry: str) -> list:
        return list((self.industries.get(industry) or {}).get("plant_categories") or [])

    def process_categories_for(self, industry: str) -> list[str]:
        listed = list((self.industries.get(industry) or {}).get("process_categories") or [])
        generic = [c for c, p in self.process_categories.items() if not p.get("industries")]
        out = []
        for c in listed + generic:
            if c not in out:
                out.append(c)
        return out

    def version_in_force(self, rule: dict, as_of: date, include_statuses=None) -> dict | None:
        """The rule version effective on `as_of` (retired versions are never returned)."""
        best = None
        for v in rule.get("versions") or []:
            status = v.get("status")
            if status == "retired":
                continue
            if include_statuses is not None and status not in include_statuses:
                continue
            start = to_date(v.get("effective_from")) if v.get("effective_from") else None
            end = to_date(v.get("effective_to")) if v.get("effective_to") else None
            if start and as_of < start:
                continue
            if end and as_of >= end:
                continue
            if best is None or int(v["version_no"]) > int(best["version_no"]):
                best = v
        return best

    def to_snapshot(self) -> dict:
        return {
            "sources": self.sources, "industries": self.industries,
            "process_categories": self.process_categories, "attributes": self.attributes,
            "parameters": self.parameters, "rules": self.rules, "policies": self.policies,
        }

    def fingerprint(self) -> str:
        blob = json.dumps(self.to_snapshot(), sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---- normalisation -------------------------------------------------------------

def _norm_requirement(req: dict, idx: int) -> dict:
    kind = str(req.get("kind") or "limit").lower()
    out = {
        "requirement_id": str(req.get("requirement_id") or f"R{idx + 1}"),
        "parameter": str(req.get("parameter") or ""),
        "kind": kind,
        "operator": str(req.get("operator") or ("LTE" if kind == "limit" else "")).upper() or None,
        "value": req.get("value"),
        "min": req.get("min"),
        "max": req.get("max"),
        "min_inclusive": bool(req.get("min_inclusive", True)),
        "max_inclusive": bool(req.get("max_inclusive", True)),
        "unit": str(req.get("unit") or ""),
        "averaging_period": req.get("averaging_period"),
        "reference_conditions": dict(req.get("reference_conditions") or {}),
        "monitoring_method": req.get("monitoring_method"),
        "calculation": req.get("calculation"),
        "notes": str(req.get("notes") or ""),
    }
    return out


def _norm_version(v: dict) -> dict:
    return {
        "version_no": int(v.get("version_no") or 1),
        "status": str(v.get("status") or "draft"),
        "source_id": v.get("source_id"),
        "clause_ref": v.get("clause_ref"),
        "table_ref": v.get("table_ref"),
        "page_ref": v.get("page_ref"),
        "publication_date": _iso(v.get("publication_date")),
        "effective_from": _iso(v.get("effective_from")),
        "effective_to": _iso(v.get("effective_to")),
        "supersedes": v.get("supersedes"),
        "reviewed_by": v.get("reviewed_by"),
        "reviewed_at": _iso(v.get("reviewed_at")),
        "notes": str(v.get("notes") or ""),
        "conditions": v.get("conditions") or {},
        "requirements": [_norm_requirement(r, i) for i, r in enumerate(v.get("requirements") or [])],
    }


def _norm_rule(r: dict, origin: str) -> dict:
    scope = r.get("scope") or {}
    return {
        "rule_code": str(r.get("rule_code") or ""),
        "title": str(r.get("title") or ""),
        "rule_type": str(r.get("rule_type") or "other"),
        "authority_level": str(r.get("authority_level") or ""),
        "jurisdiction": str(r.get("jurisdiction") or ""),
        "scope": {k: [str(x) for x in (scope.get(k) or [])] for k in SCOPE_KEYS},
        "origin": origin,
        "versions": [_norm_version(v) for v in r.get("versions") or []],
    }


def _norm_attribute(key: str, spec: dict) -> dict:
    spec = spec or {}
    return {
        "key": key,
        "label": str(spec.get("label") or key.replace("_", " ").title()),
        "scope": str(spec.get("scope") or "site"),
        "data_type": str(spec.get("data_type") or "text"),
        "unit": str(spec.get("unit") or ""),
        "options": spec.get("options") or [],
        "min": spec.get("min"),
        "max": spec.get("max"),
        "help": str(spec.get("help") or ""),
        "builtin": bool(spec.get("builtin", False)),
        "captured_in": str(spec.get("captured_in") or ""),
        "origin": str(spec.get("origin") or "attributes.yaml"),
    }


# ---- loader ------------------------------------------------------------------------

def load_catalogue(regulatory_dir=None, parameters_file=None) -> Catalogue:
    base = Path(regulatory_dir) if regulatory_dir is not None else REGULATORY_DIR
    cat = Catalogue()

    # parameters: measured catalogue + regulatory extras
    measured = _read(Path(parameters_file) if parameters_file else MEASURED_PARAMETERS_FILE)
    for code, spec in (measured.get("parameters") or {}).items():
        spec = spec or {}
        cat.parameters[str(code)] = {
            "code": str(code), "name": str(spec.get("label") or code), "unit": str(spec.get("unit") or ""),
            "aliases": [str(a) for a in spec.get("aliases") or []], "kind": "measured"}
    for code, spec in (_read(base / "parameters.yaml").get("parameters") or {}).items():
        spec = spec or {}
        cat.parameters[str(code)] = {
            "code": str(code), "name": str(spec.get("label") or code), "unit": str(spec.get("unit") or ""),
            "aliases": [str(a) for a in spec.get("aliases") or []], "kind": str(spec.get("kind") or "measured")}

    for sid, spec in (_read(base / "sources.yaml").get("sources") or {}).items():
        spec = dict(spec or {})
        spec["source_id"] = str(sid)
        spec["publication_date"] = _iso(spec.get("publication_date"))
        cat.sources[str(sid)] = spec

    for code, spec in (_read(base / "process_categories.yaml").get("process_categories") or {}).items():
        spec = spec or {}
        cat.process_categories[str(code)] = {
            "code": str(code), "name": str(spec.get("name") or code),
            "media": [str(m) for m in spec.get("media") or []],
            "point_types": [str(t) for t in spec.get("point_types") or []],
            "industries": [str(i) for i in spec.get("industries") or []], "origin": "process_categories.yaml"}

    for code, spec in (_read(base / "industries.yaml").get("industries") or {}).items():
        spec = spec or {}
        cat.industries[str(code)] = {
            "code": str(code), "name": str(spec.get("name") or code),
            "plant_categories": [dict(p) for p in spec.get("plant_categories") or []],
            "process_categories": [str(p) for p in spec.get("process_categories") or []],
            "templates": [dict(t) for t in spec.get("templates") or []],
            "capacity_unit_hint": str(spec.get("capacity_unit_hint") or ""), "origin": "industries.yaml"}

    for key, spec in (_read(base / "attributes.yaml").get("attributes") or {}).items():
        cat.attributes[str(key)] = _norm_attribute(str(key), spec)

    cat.policies = list(_read(base / "precedence.yaml").get("policies") or [])

    rules_dir = base / "rules"
    if rules_dir.exists():
        for path in sorted(rules_dir.glob("*.y*ml")):
            try:
                for r in _read(path).get("rules") or []:
                    rule = _norm_rule(r, origin=f"rules/{path.name}")
                    if rule["rule_code"] in cat.rules:
                        cat.load_errors.append(f"duplicate rule_code {rule['rule_code']} in {path.name}")
                    cat.rules[rule["rule_code"]] = rule
            except Exception as exc:  # keep loading the rest; the validator reports it
                cat.load_errors.append(f"{path.name}: {exc}")

    return cat
