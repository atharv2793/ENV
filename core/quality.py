"""Canonical quality model shared by all drivers and rule packs.

Raw vendor/CPCB status is preserved in the raw layer; this module translates it
to the canonical semantic qualities used by aggregation, availability and reports.
"""
from __future__ import annotations

from typing import Optional

QUALITIES = (
    "valid",
    "out_of_range",
    "calibration",
    "maintenance",
    "fault",
    "offline",
    "suspect",
    "estimated",
    "not_applicable",
)
QUALITY_SET = frozenset(QUALITIES)

CPCB_STATUS_TO_QUALITY = {
    "U": "valid",
    "C": "calibration",
    "Z": "calibration",
    "M": "maintenance",
    "D": "suspect",
    "F": "fault",
}

# Display mapping back to the legacy CPCB report letters (used by reports/uploader).
QUALITY_TO_CPCB_FLAG = {
    "valid": "U",
    "calibration": "C",
    "maintenance": "M",
    "suspect": "D",
    "fault": "F",
    "out_of_range": "F",
    "offline": "F",
    "estimated": "U",
    "not_applicable": "F",
}

DEFAULT_EXCLUDED_FROM_DENOMINATOR = ("calibration", "maintenance")


def normalize_quality(value: str | None, default: str = "fault") -> str:
    text = str(value or "").strip().lower()
    return text if text in QUALITY_SET else default


def canonical_from_cpcb(code: str | None) -> str:
    return CPCB_STATUS_TO_QUALITY.get(str(code or "").strip().upper(), "fault")


def map_raw_quality(raw_status, quality_map: dict | None = None,
                    error: str | None = None) -> str:
    """Resolve canonical quality for a driver observation.

    `quality_map` may map raw status strings to canonical qualities. If the read
    failed produce 'offline' (connection/read error) or 'fault'; otherwise default
    to 'valid'. Unknown mapped values are normalized safely.
    """
    if error:
        text = str(error).lower()
        if any(token in text for token in ("connect", "timeout", "timed out", "refused", "offline")):
            return "offline"
        return "fault"
    if raw_status is None:
        return "valid"
    raw = str(raw_status).strip()
    mapping = quality_map or {}
    for key in (raw, raw.upper(), raw.lower()):
        if key in mapping:
            return normalize_quality(mapping[key])
    if raw.upper() in CPCB_STATUS_TO_QUALITY:
        return CPCB_STATUS_TO_QUALITY[raw.upper()]
    if raw.lower() in QUALITY_SET:
        return raw.lower()
    if raw.lower() in ("ok", "good", "normal", "online", "true", "1"):
        return "valid"
    if raw.lower() in ("error", "bad", "false", "0", "fail", "failed"):
        return "fault"
    return "valid"


def is_valid(quality: str) -> bool:
    return normalize_quality(quality) == "valid"


def flag_letter(quality: str) -> str:
    return QUALITY_TO_CPCB_FLAG.get(normalize_quality(quality), "F")


def classify_compliance(value, quality: str, limit_min: Optional[float],
                        limit_max: Optional[float]) -> str:
    if not is_valid(str(quality or "")) or value is None:
        return {
            "valid": "OK",
            "calibration": "Calibration",
            "maintenance": "Maintenance",
            "suspect": "Suspect",
            "estimated": "Estimated",
            "not_applicable": "Not applicable",
        }.get(str(quality or ""), "Faulty / No data")
    val = float(value)
    if limit_min is not None and val < float(limit_min):
        return "EXCEEDANCE (Below Min)"
    if limit_max is not None and val > float(limit_max):
        return "EXCEEDANCE"
    return "OK"
