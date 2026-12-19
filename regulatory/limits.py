"""The one place every consumer gets a compliance limit from.

Limits are defined only in the regulatory catalogue (config/regulatory/rules/*.yaml).
Nobody types a limit during onboarding, and site/device channel files never hold one.
Reports, the simulators and the live views ask this module:

    site_channel_limits(site_path)  ->  {(station_id, parameter): ChannelLimit}

How a channel gets its limit, in order:

1. Confirmed assignments (sites onboarded with the guided flow). The site file stores
   which rule version a reviewer confirmed for each monitoring point + parameter; the
   limit is read from that rule version in the catalogue. Rule versions are immutable,
   so an old report keeps showing the limit that was in force when it was confirmed.
2. Catalogue match (older sites with no confirmed assignment yet). The site is
   described as a draft and run through the rule engine; an APPLICABLE rule for the
   point + parameter is used and labelled "not yet confirmed".
3. Otherwise no limit: the report says so instead of guessing. Several different
   applicable limits are never resolved automatically (no stricter/looser pick).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

import yaml

from regulatory.catalogue import Catalogue, load_catalogue
from regulatory.rule_matcher import evaluate_applicability, limit_text

SOURCE_CONFIRMED = "catalogue_confirmed"
SOURCE_CANDIDATE = "catalogue_candidate"
SOURCE_NONE = "none"

ACTIVE_STATUSES = ("verified", "draft", "illustrative", "legacy_unverified")
LIMIT_KINDS = ("limit", "range")


@dataclass
class ChannelLimit:
    min: float | None = None
    max: float | None = None
    min_inclusive: bool = True
    max_inclusive: bool = True
    unit: str = ""
    source: str = SOURCE_NONE
    source_label: str = "No compliance limit in the regulatory catalogue"
    rule_code: str = ""
    version_no: int | None = None
    verification_status: str = ""
    limit_text: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def requirement_bounds(req: dict) -> tuple:
    """(min, max, min_inclusive, max_inclusive) of a limit/range requirement."""
    if req.get("kind") == "range":
        return (_f(req.get("min")), _f(req.get("max")),
                bool(req.get("min_inclusive", True)), bool(req.get("max_inclusive", True)))
    value, op = _f(req.get("value")), str(req.get("operator") or "LTE").upper()
    if op in ("LTE", "LT"):
        return None, value, True, op == "LTE"
    return value, None, op == "GTE", True


def _f(v):
    return None if v is None or v == "" else float(v)


def _from_requirement(req: dict, rule_code: str, version: dict | None, source: str, label: str) -> ChannelLimit:
    lo, hi, lo_inc, hi_inc = requirement_bounds(req)
    return ChannelLimit(
        min=lo, max=hi, min_inclusive=lo_inc, max_inclusive=hi_inc, unit=str(req.get("unit") or ""),
        source=source, source_label=label, rule_code=rule_code,
        version_no=(int(version["version_no"]) if version else None),
        verification_status=str((version or {}).get("status") or ""), limit_text=limit_text(req))


def _status_suffix(status: str) -> str:
    return "" if status == "verified" else f", {status.replace('_', ' ')}"


def _rule_version(cat: Catalogue, rule_code: str, version_no) -> dict | None:
    rule = cat.rules.get(rule_code) or {}
    return next((v for v in rule.get("versions") or [] if int(v["version_no"]) == int(version_no or 0)), None)


def _confirmed_limit(cat: Catalogue, assignments: list[dict], parameter: str) -> ChannelLimit:
    found = []
    for a in assignments:
        version = _rule_version(cat, a["rule_code"], a.get("version_no"))
        if version is None:
            return ChannelLimit(note=f"confirmed rule {a['rule_code']} v{a.get('version_no')} is missing "
                                     "from the regulatory catalogue")
        for req in version["requirements"]:
            if (cat.resolve_parameter(req["parameter"]) or req["parameter"]) == parameter \
                    and req.get("kind") in LIMIT_KINDS:
                found.append((a["rule_code"], version, req))
    if not found:
        return ChannelLimit(note="confirmed assignment has no numeric limit for this parameter")
    if len(found) > 1:
        codes = ", ".join(f"{c} v{v['version_no']}" for c, v, _ in found)
        return ChannelLimit(note=f"{len(found)} confirmed limits ({codes}); not combined automatically")
    code, version, req = found[0]
    return _from_requirement(req, code, version, SOURCE_CONFIRMED,
                             f"Confirmed: {code} v{version['version_no']}{_status_suffix(version['status'])}")


def _site_raw(site_path) -> tuple[Path, dict]:
    from common.device_profile import resolve_site_path
    path = resolve_site_path(site_path)
    return path, (yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def site_channel_limits(site_path, profile=None, catalogue: Catalogue | None = None,
                        as_of: date | None = None) -> dict[tuple[str, str], ChannelLimit]:
    """Limit for every channel of a site, read from the regulatory catalogue."""
    from common.device_profile import load_site_profile
    cat = catalogue or load_catalogue()
    path, raw = _site_raw(site_path)
    profile = profile or load_site_profile(path)
    section = raw.get("onboarding") if isinstance(raw.get("onboarding"), dict) else {}
    assignments = list(section.get("compliance_assignments") or [])

    out: dict[tuple[str, str], ChannelLimit] = {}
    pending = []
    for ch in profile.channels:
        param = cat.resolve_parameter(ch.parameter) or cat.resolve_parameter(ch.pollutant) or ch.parameter
        mine = [a for a in assignments if a.get("monitoring_point_id") == ch.station_id
                and (cat.resolve_parameter(a.get("parameter")) or a.get("parameter")) == param]
        if mine:
            out[(ch.station_id, ch.parameter)] = _confirmed_limit(cat, mine, param)
        else:
            pending.append((ch, param))
    if not pending:
        return out

    candidates = _candidate_limits(cat, path, as_of)
    for ch, param in pending:
        found = candidates.get((ch.station_id, param), [])
        if not found:
            note = candidates.get(("__note__", ch.station_id), "")
            out[(ch.station_id, ch.parameter)] = ChannelLimit(note=note)
        elif len({(c.min, c.max, c.min_inclusive, c.max_inclusive) for c in found}) > 1:
            codes = ", ".join(c.rule_code for c in found)
            out[(ch.station_id, ch.parameter)] = ChannelLimit(
                note=f"several applicable rules with different limits ({codes}); confirm one in onboarding")
        else:
            out[(ch.station_id, ch.parameter)] = found[0]
    return out


def _candidate_limits(cat: Catalogue, path: Path, as_of: date | None) -> dict:
    """{(mp_id, parameter): [ChannelLimit]} from APPLICABLE catalogue rules (unconfirmed)."""
    from onboarding.drafts import draft_from_site
    try:
        draft = draft_from_site(path, cat)
    except Exception as exc:  # a broken site file must not break the report page
        return {}
    report = evaluate_applicability(cat, draft, as_of=as_of, include_statuses=ACTIVE_STATUSES)
    out: dict = {}
    for c in report.candidates:
        if c.applicability == "UNRESOLVED" and c.missing_attributes:
            out.setdefault(("__note__", c.monitoring_point_id),
                           "limit depends on " + ", ".join(c.missing_attributes) + " (not set for this site)")
        if c.applicability != "APPLICABLE":
            continue
        version = _rule_version(cat, c.rule_code, c.version_no)
        for req in c.requirements:
            if req.get("kind") not in LIMIT_KINDS:
                continue
            limit = _from_requirement(req, c.rule_code, version, SOURCE_CANDIDATE,
                                      f"Catalogue: {c.rule_code} v{c.version_no} (not yet confirmed"
                                      f"{_status_suffix(c.verification_status)})")
            out.setdefault((c.monitoring_point_id, req["parameter"]), []).append(limit)
    return out


def is_exceedance(value: float, limit: ChannelLimit) -> str | None:
    """'above' / 'below' when the value breaks the limit, else None."""
    if limit.max is not None and (value > limit.max or (not limit.max_inclusive and value == limit.max)):
        return "above"
    if limit.min is not None and (value < limit.min or (not limit.min_inclusive and value == limit.min)):
        return "below"
    return None


# ---- industry-level lookup (scenario simulators) ----------------------------------

def industry_parameter_limits(industry: str, attributes: dict | None = None, catalogue: Catalogue | None = None,
                              as_of: date | None = None) -> dict[str, list[ChannelLimit]]:
    """{parameter: [ChannelLimit]} for every catalogue rule of an industry whose conditions
    hold for `attributes` (attributes not given make a condition UNKNOWN -> skipped)."""
    from regulatory.conditions import evaluate
    cat = catalogue or load_catalogue()
    as_of = as_of or date.today()
    attrs = dict(attributes or {})
    attrs.setdefault("industry", industry)
    out: dict[str, list[ChannelLimit]] = {}
    for code, rule in cat.rules.items():
        if industry not in (rule["scope"].get("industries") or []):
            continue
        version = cat.version_in_force(rule, as_of, ACTIVE_STATUSES)
        if version is None or evaluate(version["conditions"], attrs, cat.attributes).result != "TRUE":
            continue
        for req in version["requirements"]:
            if req.get("kind") in LIMIT_KINDS:
                out.setdefault(req["parameter"], []).append(
                    _from_requirement(req, code, version, SOURCE_CANDIDATE, f"Catalogue: {code} v{version['version_no']}"))
    return out
