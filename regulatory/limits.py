"""The one place every consumer gets a compliance limit from.

Limits are entered per site in onboarding (Step 6), each with its source (a permit,
consent or standard), typed by hand or filled from the standards library (the regulatory
catalogue, config/regulatory/rules/*.yaml). Device and channel files never hold a limit.
Reports, the simulators and the live views ask this module:

    site_channel_limits(site)  ->  {(station_id, parameter): ChannelLimit}

`site` is the site's configuration from the database (storage.site_config.SiteConfig: its
onboarding section and draft). A YAML site file path is still accepted for the one-time
import and tests; nothing at run time passes one.

How a channel gets its limit, in order:

0. Site limits (sites activated since limits are entered per site): the site file's
   ``onboarding.site_limits`` rows. A channel without a row has no limit; the catalogue is
   not consulted for such a site, because the site's limits were decided in onboarding.
1. Confirmed assignments (sites onboarded with the earlier guided flow). The site file stores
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

SOURCE_SITE = "site_limit"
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
    source_label: str = "No limit set for this parameter"
    rule_code: str = ""
    version_no: int | None = None
    verification_status: str = ""
    limit_text: str = ""
    averaging_period: str = ""     # as written in the catalogue rule; "" = not specified
    note: str = ""
    monitored: bool = True         # False: unticked in onboarding Step 6 (left out of reports)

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
        verification_status=str((version or {}).get("status") or ""), limit_text=limit_text(req),
        averaging_period=str(req.get("averaging_period") or ""))


def _status_suffix(status: str) -> str:
    return ""   # rule values are checked by the team before they are entered; no status label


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


def _site_limit(row: dict) -> ChannelLimit:
    """ChannelLimit from an onboarding site-limit row (see onboarding.site_limits)."""
    from onboarding.site_limits import clean_row, limit_text as text_of
    r = clean_row(row)
    lo = r["min"] if r["limit_type"] in ("min", "range") else None
    hi = r["max"] if r["limit_type"] in ("max", "range") else None
    origin = f" (library rule {r['rule_code']} v{r['version_no']})" if r["rule_code"] else ""
    label = f"Site limit: {r['source']}{origin}" if r["source"] else f"Site limit (entered in onboarding){origin}"
    return ChannelLimit(min=lo, max=hi, unit=r["unit"], source=SOURCE_SITE, source_label=label,
                        rule_code=r["rule_code"], version_no=r["version_no"], limit_text=text_of(r),
                        averaging_period=r["averaging"])


def _site_raw(site_path) -> tuple[Path, dict]:
    from common.device_profile import resolve_site_path
    path = resolve_site_path(site_path)
    return path, (yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def site_channel_limits(site, profile=None, catalogue: Catalogue | None = None,
                        as_of: date | None = None) -> dict[tuple[str, str], ChannelLimit]:
    """Limit for every channel of a site, read from the regulatory catalogue."""
    from storage.site_config import SiteConfig
    cat = catalogue or load_catalogue()
    if isinstance(site, SiteConfig):
        profile = profile or site.profile
        section = dict(site.onboarding or {})
        draft_of = (lambda: site.draft)
    else:                                   # a YAML file (import / tests only)
        from common.device_profile import load_site_profile
        path, raw = _site_raw(site)
        profile = profile or load_site_profile(path)
        section = raw.get("onboarding") if isinstance(raw.get("onboarding"), dict) else {}
        draft_of = (lambda: _draft_from_file(path, cat))
    assignments = list(section.get("compliance_assignments") or [])

    out: dict[tuple[str, str], ChannelLimit] = {}
    if isinstance(section.get("site_limits"), list):
        from onboarding.site_limits import is_monitored
        rows: dict[tuple, list] = {}
        for row in section["site_limits"]:
            p = cat.resolve_parameter(row.get("parameter")) or row.get("parameter")
            rows.setdefault((row.get("monitoring_point_id"), p), []).append(row)
        for ch in profile.channels:
            param = cat.resolve_parameter(ch.parameter) or cat.resolve_parameter(ch.pollutant) or ch.parameter
            entered = rows.get((ch.station_id, param)) or []
            mine = [r for r in entered if is_monitored(r)]
            if entered and not mine:
                out[(ch.station_id, ch.parameter)] = ChannelLimit(
                    monitored=False, source_label="Not monitored (unticked in onboarding Step 6)")
            elif len(mine) == 1:
                out[(ch.station_id, ch.parameter)] = _site_limit(mine[0])
            elif mine:
                out[(ch.station_id, ch.parameter)] = ChannelLimit(
                    note=f"{len(mine)} limits entered for this parameter; keep one in onboarding")
            else:
                out[(ch.station_id, ch.parameter)] = ChannelLimit(
                    source_label="No limit entered for this parameter in onboarding")
        return out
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

    candidates = _candidate_limits(cat, draft_of, as_of)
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


def _draft_from_file(path: Path, cat: Catalogue):
    from onboarding.drafts import draft_from_site
    return draft_from_site(path, cat)


def _candidate_limits(cat: Catalogue, draft_of, as_of: date | None) -> dict:
    """{(mp_id, parameter): [ChannelLimit]} from APPLICABLE catalogue rules (unconfirmed)."""
    try:
        draft = draft_of()
    except Exception:  # a broken site must not break the report page
        return {}
    if not draft:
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
