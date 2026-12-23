"""Monitoring standards: the period a country judges values on, and when they are valid.

One file per standard in config/standards/<code>.yaml. A site names its standard in
site.yaml (`site.standard`); a site without one uses india_cpcb, which reproduces exactly
what the system did before standards existed.

    compliance_period   the period the dashboard and the default report use (15m, 30m, 1h)
    hour                how 1-hour values are made (optional)
    half_hour           how 30-minute values are made (optional)
    day                 when a day counts (dashboard day status and 1-day values)

Rule kinds:
    any            at least one valid piece (India's dashboard day, as before)
    min_fraction   value = share of the pieces that must be valid (0.75 = 75 %)
    min_count      value = number of pieces that must be valid
    max_missing    value = at most this many pieces may be missing (EU day: 5 of 48)
    each_quarter   a valid piece in each 15-minute quarter of the hour (US hour)

Official rules and our own settings are kept apart in each file (`official`,
`our_settings`), so a report can say which is which. Nothing here is a limit value.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

import yaml

STANDARDS_DIR = Path(__file__).resolve().parent.parent / "config" / "standards"
DEFAULT_STANDARD = "india_cpcb"
COMPLIANCE_PERIODS = ("15m", "30m", "1h")
RULE_KINDS = ("any", "min_fraction", "min_count", "max_missing", "each_quarter")
SOURCE_CODES = ("1m", "15m", "30m", "1h")


@dataclass(frozen=True)
class Rule:
    kind: str
    value: float = 0.0
    source: str = ""                # which period the pieces are ("" = the finest available)

    def min_valid(self, expected: int) -> int:
        """Valid pieces needed out of `expected` (each_quarter: 4 quarters, checked apart)."""
        if self.kind == "any":
            return 1
        if self.kind == "min_fraction":
            return max(1, math.ceil(round(self.value * expected, 9)))
        if self.kind == "min_count":
            return max(1, int(self.value))
        if self.kind == "max_missing":
            return max(1, expected - int(self.value))
        return 1

    def is_valid(self, valid: int, expected: int) -> bool:
        if valid <= 0:
            return False
        return valid >= self.min_valid(expected)

    @property
    def text(self) -> str:
        if self.kind == "any":
            return "at least one valid value"
        if self.kind == "min_fraction":
            return f"at least {self.value:.0%} of its values valid"
        if self.kind == "min_count":
            return f"at least {int(self.value)} valid values"
        if self.kind == "max_missing":
            return f"at most {int(self.value)} values missing"
        return "a valid value in each 15-minute quarter"


@dataclass(frozen=True)
class Standard:
    code: str
    name: str
    region: str
    compliance_period: str
    day: Rule
    hour: Rule | None = None
    half_hour: Rule | None = None
    official: dict = field(default_factory=dict)
    our_settings: dict = field(default_factory=dict)
    sources: tuple = ()
    notes: tuple = ()


def _rule(raw, where: str, allow_quarter: bool = False):
    if raw is None:
        return None
    if not isinstance(raw, dict) or "rule" not in raw:
        raise ValueError(f"{where}: must be a mapping with 'rule'")
    kind = str(raw["rule"]).strip()
    if kind not in RULE_KINDS or (kind == "each_quarter" and not allow_quarter):
        raise ValueError(f"{where}: rule {kind!r} is not allowed here")
    value = float(raw.get("value", 0) or 0)
    if kind == "min_fraction" and not 0 < value <= 1:
        raise ValueError(f"{where}: min_fraction value must be in (0, 1]")
    if kind in ("min_count", "max_missing") and (value < 0 or value != int(value)):
        raise ValueError(f"{where}: {kind} value must be a whole number >= 0")
    source = str(raw.get("from", "") or "")
    if source and source not in SOURCE_CODES:
        raise ValueError(f"{where}: from must be one of {list(SOURCE_CODES)}")
    return Rule(kind, value, source)


def standard_from_dict(code: str, raw: dict) -> Standard:
    where = f"standard {code}"
    period = str(raw.get("compliance_period", ""))
    if period not in COMPLIANCE_PERIODS:
        raise ValueError(f"{where}: compliance_period must be one of {list(COMPLIANCE_PERIODS)}")
    day = _rule(raw.get("day") or {"rule": "any"}, f"{where}: day")
    notes = tuple(str(raw[k]) for k in ("note", "not_yet") if raw.get(k))
    return Standard(
        code=code, name=str(raw.get("name") or code), region=str(raw.get("region") or ""),
        compliance_period=period, day=day,
        hour=_rule(raw.get("hour"), f"{where}: hour", allow_quarter=True),
        half_hour=_rule(raw.get("half_hour"), f"{where}: half_hour"),
        official={str(k): str(v) for k, v in (raw.get("official") or {}).items()},
        our_settings={str(k): str(v) for k, v in (raw.get("our_settings") or {}).items()},
        sources=tuple(str(s) for s in raw.get("sources") or ()),
        notes=notes)


def list_standards(folder=None) -> dict:
    """{code: name} of every standard file, India first."""
    base = Path(folder) if folder else STANDARDS_DIR
    out = {}
    for p in sorted(base.glob("*.yaml")):
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        out[p.stem] = str(raw.get("name") or p.stem)
    return dict(sorted(out.items(), key=lambda kv: (kv[0] != DEFAULT_STANDARD, kv[1])))


def load_standard(code: str | None = None, folder=None) -> Standard:
    code = str(code or DEFAULT_STANDARD).strip()
    base = Path(folder) if folder else STANDARDS_DIR
    path = base / f"{code}.yaml"
    if not path.exists():
        raise ValueError(f"unknown monitoring standard {code!r} (files in {base}: "
                         f"{', '.join(list_standards(base)) or 'none'})")
    return standard_from_dict(code, yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def site_standard(profile) -> Standard:
    return load_standard(getattr(profile, "standard", "") or DEFAULT_STANDARD)
