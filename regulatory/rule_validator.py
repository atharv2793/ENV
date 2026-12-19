"""Integrity and governance checks for the regulatory catalogue.

    python -m regulatory.rule_validator          # prints problems, exit 1 on errors

Errors make a rule unusable; warnings flag data that is usable for design/testing but
not for production compliance (illustrative / legacy / missing metadata).
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass

from regulatory.calculations import validate_calculation
from regulatory.catalogue import (AUTHORITY_LEVELS, LIMIT_OPERATORS, MEDIA, REQUIREMENT_KINDS,
                                  RULE_STATUSES, RULE_TYPES, Catalogue, load_catalogue)
from regulatory.conditions import normalize_unit, to_date, to_number, validate_condition

RULE_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_.-]{1,79}$")


@dataclass
class CatalogueIssue:
    level: str          # error | warning
    where: str
    message: str

    def text(self) -> str:
        return f"[{self.level}] {self.where}: {self.message}"


def validate_catalogue(cat: Catalogue) -> list[CatalogueIssue]:
    issues: list[CatalogueIssue] = []

    def err(where, msg):
        issues.append(CatalogueIssue("error", where, msg))

    def warn(where, msg):
        issues.append(CatalogueIssue("warning", where, msg))

    for msg in cat.load_errors:
        err("load", msg)

    for key, a in cat.attributes.items():
        if a["scope"] not in ("site", "process_unit", "monitoring_point"):
            err(f"attribute {key}", f"scope '{a['scope']}' must be site, process_unit or monitoring_point")
        if a["data_type"] not in ("number", "date", "category", "multi_category", "boolean", "text"):
            err(f"attribute {key}", f"unknown data_type '{a['data_type']}'")

    for code, ind in cat.industries.items():
        for pc in ind.get("process_categories") or []:
            if pc not in cat.process_categories:
                err(f"industry {code}", f"process category '{pc}' is not defined")
        for t in ind.get("templates") or []:
            if t.get("process_category") not in cat.process_categories:
                err(f"industry {code}", f"template process category '{t.get('process_category')}' is not defined")

    for code, rule in cat.rules.items():
        where = f"rule {code}"
        if not RULE_CODE_RE.match(code):
            err(where, "rule_code must be 2-80 upper-case letters/digits/_ . -")
        if not rule["title"]:
            err(where, "title is required")
        if rule["rule_type"] not in RULE_TYPES:
            err(where, f"rule_type '{rule['rule_type']}' must be one of {RULE_TYPES}")
        if rule["authority_level"] not in AUTHORITY_LEVELS:
            err(where, f"authority_level '{rule['authority_level']}' must be one of {AUTHORITY_LEVELS}")
        scope = rule["scope"]
        for ind in scope["industries"]:
            if ind not in cat.industries:
                err(where, f"scope industry '{ind}' is not defined")
        for pc in scope["process_categories"]:
            if pc not in cat.process_categories:
                err(where, f"scope process category '{pc}' is not defined")
        for m in scope["media"]:
            if m not in MEDIA:
                err(where, f"scope medium '{m}' must be one of {MEDIA}")
        if scope["plant_categories"]:
            known = {p.get("code") for i in (scope["industries"] or cat.industries)
                     for p in (cat.industries.get(i) or {}).get("plant_categories") or []}
            for pcat in scope["plant_categories"]:
                if pcat not in known:
                    err(where, f"scope plant category '{pcat}' is not defined for its industries")
        if not rule["versions"]:
            err(where, "rule has no versions")
            continue

        seen = set()
        live = []
        for v in rule["versions"]:
            vw = f"{where} v{v['version_no']}"
            if v["version_no"] in seen:
                err(vw, "duplicate version_no")
            seen.add(v["version_no"])
            status = v["status"]
            if status not in RULE_STATUSES:
                err(vw, f"status '{status}' must be one of {RULE_STATUSES}")
            if v["source_id"] and v["source_id"] not in cat.sources:
                err(vw, f"source_id '{v['source_id']}' is not in sources")
            try:
                start = to_date(v["effective_from"]) if v["effective_from"] else None
                end = to_date(v["effective_to"]) if v["effective_to"] else None
                if start and end and end <= start:
                    err(vw, "effective_to must be after effective_from")
                if status != "retired":
                    live.append((start, end, v["version_no"]))
            except ValueError as exc:
                err(vw, str(exc))
            if v["supersedes"] is not None and int(v["supersedes"]) not in {x["version_no"] for x in rule["versions"]}:
                err(vw, f"supersedes version {v['supersedes']} which does not exist")

            if status == "verified":
                src = cat.sources.get(v["source_id"] or "") or {}
                missing = []
                if not v["source_id"]:
                    missing.append("source_id")
                if not (src.get("url") or src.get("document_path")):
                    missing.append("source URL or document")
                if not src.get("reference_no") or "VERIFY" in str(src.get("reference_no")).upper():
                    missing.append("exact notification/rule reference")
                if not (v["clause_ref"] or v["table_ref"]):
                    missing.append("clause/table reference")
                if not v["publication_date"] and not src.get("publication_date"):
                    missing.append("publication date")
                if not v["effective_from"]:
                    missing.append("effective_from")
                if not v["reviewed_by"] or not v["reviewed_at"]:
                    missing.append("reviewer and review date")
                if missing:
                    err(vw, "verified rule is missing: " + ", ".join(missing))
            elif status == "illustrative":
                warn(vw, "ILLUSTRATIVE - not verified law; not for production compliance")
            elif status == "legacy_unverified":
                warn(vw, "in-house transcription (legacy_unverified); verify against the official source before production use")
            elif status == "draft":
                warn(vw, "draft - not reviewed")

            for msg in validate_condition(v["conditions"], cat.attributes):
                err(vw, msg)
            if not v["requirements"]:
                err(vw, "version has no requirements")
            for r in v["requirements"]:
                rw = f"{vw} {r['requirement_id']}"
                _validate_requirement(cat, r, rw, err, warn)

        live.sort(key=lambda t: (t[0] is not None, t[0] or to_date("1900-01-01")))
        for (s1, e1, n1), (s2, e2, n2) in zip(live, live[1:]):
            if e1 is None or (s2 is not None and s2 < e1):
                err(where, f"versions {n1} and {n2} have overlapping effective periods")
    return issues


def _validate_requirement(cat: Catalogue, r: dict, where: str, err, warn) -> None:
    if r["kind"] not in REQUIREMENT_KINDS:
        err(where, f"kind '{r['kind']}' must be one of {REQUIREMENT_KINDS}")
        return
    if not r["parameter"]:
        err(where, "parameter is required")
    elif r["parameter"] not in cat.parameters:
        err(where, f"parameter '{r['parameter']}' is not in the parameter catalogue")
    else:
        canonical = cat.parameter_unit(r["parameter"])
        if canonical and r["unit"] and normalize_unit(canonical) != normalize_unit(r["unit"]):
            warn(where, f"unit '{r['unit']}' differs from catalogue unit '{canonical}' (no automatic conversion)")
    if not r["unit"]:
        err(where, "unit is required")
    try:
        if r["kind"] == "limit":
            if r["operator"] not in LIMIT_OPERATORS:
                err(where, f"operator '{r['operator']}' must be one of {LIMIT_OPERATORS}")
            if to_number(r["value"]) is None:
                err(where, "limit needs a numeric 'value'")
        elif r["kind"] == "range":
            lo, hi = to_number(r["min"]), to_number(r["max"])
            if lo is None or hi is None:
                err(where, "range needs 'min' and 'max'")
            elif lo > hi:
                err(where, "range min is greater than max")
        else:
            if r["operator"] not in LIMIT_OPERATORS:
                err(where, f"calculated requirement needs operator in {LIMIT_OPERATORS}")
            for msg in validate_calculation(r["calculation"] or {}, cat.attributes):
                err(where, msg)
    except ValueError as exc:
        err(where, str(exc))


def main() -> int:
    cat = load_catalogue()
    issues = validate_catalogue(cat)
    for i in issues:
        print(i.text())
    errors = sum(1 for i in issues if i.level == "error")
    print(f"{len(cat.rules)} rules, {errors} errors, {len(issues) - errors} warnings")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
