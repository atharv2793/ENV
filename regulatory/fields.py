"""Which optional onboarding fields an industry needs, decided by its rules.

Onboarding always asks for what every factory needs (company/site, industry, process
units, monitoring points, devices). The fields below are only asked when a rule of the
selected industry actually uses them, e.g. Cement asks for the commissioning date
because a PM rule depends on it; Stone Crushing (SPM limit only) asks for none of them.

A rule "uses" a field when it appears in its conditions, its scope (plant category),
the inputs of a calculation, or the stack-height check. An industry can force a field
on or off in config/regulatory/industries.yaml:

    STONE_CRUSHING:
      onboarding_fields:
        show: [production_capacity]   # ask even though no rule needs it
        hide: []                      # never ask
"""
from __future__ import annotations

from regulatory.conditions import attributes_used

# field key -> (wizard step, label)
OPTIONAL_FIELDS = {
    "plant_category": (2, "Plant category"),
    "plant_commissioning_date": (2, "Plant commissioning date"),
    "production_capacity": (2, "Production capacity and unit"),
    "process_capacity": (3, "Process unit capacity and unit"),
    "stack_height_m": (4, "Stack height"),
    "stack_diameter_m": (4, "Stack diameter"),
    "discharge_destination": (4, "Discharge destination"),
}


def _rules_for(cat, industry: str):
    for rule in cat.rules.values():
        inds = rule["scope"].get("industries") or []
        if inds and industry not in inds:
            continue
        versions = [v for v in rule.get("versions") or [] if v.get("status") != "retired"]
        if versions:
            yield rule, versions


def fields_used_by_rules(cat, industry: str) -> dict[str, list[str]]:
    """{field: [rule codes that need it]} for the optional fields."""
    used: dict[str, list[str]] = {}

    def add(field: str, code: str):
        if field in OPTIONAL_FIELDS and code not in used.setdefault(field, []):
            used[field].append(code)

    for rule, versions in _rules_for(cat, industry):
        code = rule["rule_code"]
        if rule["scope"].get("plant_categories"):
            add("plant_category", code)
        if rule.get("rule_type") == "stack_height":
            add("stack_height_m", code)
        for v in versions:
            for key in attributes_used(v.get("conditions") or {}):
                add(key, code)
            for req in v.get("requirements") or []:
                if req.get("parameter") == "STACK_HEIGHT":
                    add("stack_height_m", code)
                for inp in (req.get("calculation") or {}).get("inputs") or []:
                    add(str(inp.get("attribute") or ""), code)
    return {k: v for k, v in used.items() if v}


def industry_fields(cat, industry: str | None) -> set[str]:
    """Optional fields to show for an industry: needed by its rules, plus `show`, minus `hide`."""
    if not industry or industry not in cat.industries:
        return set()
    fields = set(fields_used_by_rules(cat, industry))
    override = (cat.industries[industry].get("onboarding_fields") or {})
    fields |= {f for f in override.get("show") or [] if f in OPTIONAL_FIELDS}
    fields -= set(override.get("hide") or [])
    return fields
