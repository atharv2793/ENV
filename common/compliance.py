"""Display helpers for the factory conditions stored in a site file.

Compliance limits are NOT resolved here any more: the single source of limits is the
regulatory catalogue (config/regulatory), read through regulatory.limits.
"""
from __future__ import annotations


def format_conditions(site_meta: dict) -> str:
    meta = site_meta or {}
    conds = meta.get("conditions") or {}
    attrs = meta.get("attributes") or {}
    parts = []
    if isinstance(conds, dict):
        for k, v in conds.items():
            if isinstance(v, dict):
                for fk, fv in v.items():
                    parts.append(f"{k}.{fk}={fv}")
            else:
                parts.append(f"{k}={v}")
    if isinstance(attrs, dict):
        for k, v in attrs.items():
            parts.append(f"{k}={v}")
    return ", ".join(parts) if parts else "-"
