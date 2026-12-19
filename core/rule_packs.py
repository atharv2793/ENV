"""Rule pack seeding/loading and state-rule adaptation.

Rule packs are declarative, versioned JSON documents in PostgreSQL. CPCB state
rules and industry limits are seeded from the existing config files once, then
the runtime reads only the database.
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from common.state_rules import StateRules
from core.quality import CPCB_STATUS_TO_QUALITY

ROOT = Path(__file__).resolve().parent.parent
STATES_DIR = ROOT / "config" / "states"
PARAMETERS_FILE = ROOT / "config" / "compliance" / "parameters.yaml"
INDUSTRY_PACK_CODE = "INDUSTRIES_CPCB"


def _ensure_rule_pack(conn, code: str, name: str, description: str = "") -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO rule_packs (code, name, description)
            VALUES (%s, %s, %s)
            ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name,
                                             description = EXCLUDED.description
            RETURNING id
            """,
            (code, name, description))
        pack_id = cur.fetchone()[0]
    return pack_id


def _publish_rule_pack_version(conn, pack_id: int, definition: dict) -> int:
    """Ensure an active version exists; create a new active version if definition changed."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT v.id, v.definition FROM rule_pack_versions v
            WHERE v.rule_pack_id = %s AND v.status = 'active'
            """, (pack_id,))
        row = cur.fetchone()
        if row and row[1] == definition:
            return int(row[0])
        cur.execute(
            "SELECT COALESCE(MAX(version_no), 0) + 1 FROM rule_pack_versions WHERE rule_pack_id = %s",
            (pack_id,))
        version_no = int(cur.fetchone()[0])
        if row:
            cur.execute(
                "UPDATE rule_pack_versions SET status = 'retired' WHERE id = %s",
                (row[0],))
        cur.execute(
            """
            INSERT INTO rule_pack_versions
                (rule_pack_id, version_no, status, definition, activated_at)
            VALUES (%s, %s, 'active', %s::jsonb, now())
            RETURNING id
            """,
            (pack_id, version_no, json.dumps(definition, default=str)))
        new_id = int(cur.fetchone()[0])
    conn.commit()
    return new_id


def state_rule_definition(raw: dict) -> dict:
    raw = raw or {}
    flags = {str(k): str(v) for k, v in (raw.get("flags") or {}).items()}
    minute = raw.get("minute") or {}
    block = raw.get("block") or {}
    o2 = raw.get("o2_correction") or {}
    return {
        "kind": "state_rules",
        "state": str(raw.get("state", "")),
        "board": str(raw.get("board", "") or ""),
        "timezone": str(raw.get("timezone", "Asia/Kolkata")),
        "geographic_states": list(raw.get("geographic_states") or []),
        "flags": flags,
        "minute": {
            "min_valid_fraction": float(minute.get("min_valid_fraction", 0.75)),
        },
        "block": {
            "minutes": int(block.get("minutes", 15)),
            "align": str(block.get("align", "clock")),
            "min_valid_fraction": float(block.get("min_valid_fraction", 0.75)),
            "grace_minutes": int(block.get("grace_minutes", 2)),
        },
        "o2_correction": {
            "fault_limit": float(o2.get("fault_limit", 19.0)),
        },
        "quality_policy": {
            "valid_quality": "valid",
            "excluded_from_denominator": ["calibration", "maintenance"],
            "status_to_canonical": dict(CPCB_STATUS_TO_QUALITY),
        },
        "aggregation": {
            "interval_kind": "15min",
            "minutes": int(block.get("minutes", 15)),
            "grace_minutes": int(block.get("grace_minutes", 2)),
            "min_valid_fraction": float(block.get("min_valid_fraction", 0.75)),
            "min_valid_samples": 1,
        },
        "plugin_refs": [],
    }


def seed_reference_data(conn) -> dict:
    """Seed parameter catalog, state rule packs and industry limits from config files.

    This is the only place the new runtime reads YAML files; it is a seed/import step.
    """
    seeded = {"state_packs": {}, "industry_pack": None, "parameters": 0}

    # Parameter catalog (from generic simulation catalog; editable in DB afterwards)
    parameters = {}
    if PARAMETERS_FILE.exists():
        raw = yaml.safe_load(PARAMETERS_FILE.read_text(encoding="utf-8")) or {}
        parameters = raw.get("parameters") or {}
    with conn.cursor() as cur:
        for code, spec in parameters.items():
            spec = spec or {}
            cur.execute(
                """
                INSERT INTO parameter_catalog (code, name, unit, aliases, default_aggregation)
                VALUES (%s, %s, %s, %s::jsonb, %s::jsonb)
                ON CONFLICT (code) DO UPDATE SET
                    name = EXCLUDED.name,
                    unit = EXCLUDED.unit,
                    aliases = EXCLUDED.aliases
                """,
                (str(spec.get("name") or code), str(spec.get("label") or code),
                 str(spec.get("unit") or ""),
                 json.dumps(spec.get("aliases") or []),
                 json.dumps((spec.get("simulation") or {}).get("aggregation") or {})))
            seeded["parameters"] += 1
    conn.commit()

    # State rule packs
    if STATES_DIR.exists():
        for path in sorted(STATES_DIR.glob("*.y*ml")):
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            code = str(raw.get("state") or path.stem.upper())
            definition = state_rule_definition(raw)
            pack_id = _ensure_rule_pack(conn, code, str(raw.get("board") or code),
                                        f"State rules seeded from {path.name}")
            version_id = _publish_rule_pack_version(conn, pack_id, definition)
            seeded["state_packs"][code] = version_id
    conn.commit()

    # Industry limits are not seeded here: they live in the regulatory catalogue
    # (config/regulatory) and are seeded by onboarding.persistence.seed_regulatory_master.
    return seeded


def get_active_rule_pack_version(conn, pack_code: str) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT v.id, v.version_no, v.definition, p.id AS rule_pack_id, p.code, p.name
            FROM rule_pack_versions v
            JOIN rule_packs p ON p.id = v.rule_pack_id
            WHERE p.code = %s AND v.status = 'active'
            """, (pack_code,))
        row = cur.fetchone()
    if not row:
        return None
    return {
        "id": int(row[0]), "version_no": int(row[1]), "definition": row[2],
        "rule_pack_id": int(row[3]), "code": row[4], "name": row[5],
    }


def get_rule_pack_version_by_id(conn, version_id: int) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT v.id, v.version_no, v.definition, p.id AS rule_pack_id, p.code, p.name
            FROM rule_pack_versions v
            JOIN rule_packs p ON p.id = v.rule_pack_id
            WHERE v.id = %s
            """, (version_id,))
        row = cur.fetchone()
    if not row:
        return None
    return {
        "id": int(row[0]), "version_no": int(row[1]), "definition": row[2],
        "rule_pack_id": int(row[3]), "code": row[4], "name": row[5],
    }


def state_rules_from_definition(definition: dict) -> StateRules:
    d = definition or {}
    flags = {str(k): str(v) for k, v in (d.get("flags") or {}).items()}
    minute = d.get("minute") or {}
    block = d.get("block") or {}
    o2 = d.get("o2_correction") or {}
    return StateRules(
        state=str(d.get("state", "")),
        timezone=str(d.get("timezone", "Asia/Kolkata")),
        flags=flags,
        minute_min_valid_fraction=float(minute.get("min_valid_fraction", 0.75)),
        block_minutes=int(block.get("minutes", 15)),
        block_min_valid_fraction=float(block.get("min_valid_fraction", 0.75)),
        block_grace_minutes=int(block.get("grace_minutes", 2)),
        o2_fault_limit=float(o2.get("fault_limit", 19.0)),
    )


def industry_data_from_definition(definition: dict) -> dict:
    return (definition or {}).get("industries") or {}
