"""PostgreSQL persistence for an activated onboarding.

Writes, in one transaction (after the legacy `sites` upsert the collector also does):

    companies, sites (extra columns)               factory configuration
    process_units, monitoring_points               hierarchy (env-13 tables, extended)
    regulatory_sources ... compliance_calculations regulatory master (seeded from YAML)
    parameter_catalog                              parameters used
    connection_profiles, sources, source_points    devices and device channels
    monitored_parameters, point_mappings           channel -> monitoring point parameter
    config_versions (+ sites.active_config_version_id)
    compliance_assignments                         previous active ones -> superseded
    onboarding_reviews                             reviewer approval

Needs sql/migrations 001 + 002 (python -m tools.migrate_db). Nothing is deleted:
superseded rows keep their history.
"""
from __future__ import annotations

import hashlib
import json

from regulatory.conditions import iter_leaves

REQUIRED_TABLES = ("companies", "compliance_rules", "compliance_assignments", "process_units",
                   "monitoring_points", "sources", "point_mappings", "config_versions")


def _j(value) -> str:
    return json.dumps(value, default=str, sort_keys=True)


def missing_tables(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
        have = {r[0] for r in cur.fetchall()}
    return [t for t in REQUIRED_TABLES if t not in have]


def version_sha(rule: dict, version: dict) -> str:
    payload = {"rule": {k: rule[k] for k in ("rule_code", "title", "rule_type", "authority_level",
                                              "jurisdiction", "scope")}, "version": version}
    return hashlib.sha256(_j(payload).encode("utf-8")).hexdigest()


def seed_regulatory_master(conn, catalogue) -> dict:
    """Upsert the catalogue. A verified version whose content changed is refused."""
    counts = {"sources": 0, "rules": 0, "versions": 0}
    with conn.cursor() as cur:
        for sid, s in catalogue.sources.items():
            cur.execute(
                """INSERT INTO regulatory_sources (source_id, title, issuer, document_type, reference_no,
                       publication_date, url, document_path, notes, updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
                   ON CONFLICT (source_id) DO UPDATE SET title=EXCLUDED.title, issuer=EXCLUDED.issuer,
                       document_type=EXCLUDED.document_type, reference_no=EXCLUDED.reference_no,
                       publication_date=EXCLUDED.publication_date, url=EXCLUDED.url,
                       document_path=EXCLUDED.document_path, notes=EXCLUDED.notes, updated_at=now()""",
                (sid, s.get("title") or sid, s.get("issuer"), s.get("document_type"), s.get("reference_no"),
                 s.get("publication_date"), s.get("url"), s.get("document_path"), s.get("notes")))
            counts["sources"] += 1
        for code, ind in catalogue.industries.items():
            cur.execute(
                """INSERT INTO industry_categories (code, name, plant_categories, process_categories, origin, updated_at)
                   VALUES (%s,%s,%s::jsonb,%s::jsonb,%s, now())
                   ON CONFLICT (code) DO UPDATE SET name=EXCLUDED.name, plant_categories=EXCLUDED.plant_categories,
                       process_categories=EXCLUDED.process_categories, origin=EXCLUDED.origin, updated_at=now()""",
                (code, ind["name"], _j(ind.get("plant_categories") or []),
                 _j(ind.get("process_categories") or []), ind.get("origin")))
        for code, pc in catalogue.process_categories.items():
            cur.execute(
                """INSERT INTO process_categories (code, name, media, point_types, industries, updated_at)
                   VALUES (%s,%s,%s::jsonb,%s::jsonb,%s::jsonb, now())
                   ON CONFLICT (code) DO UPDATE SET name=EXCLUDED.name, media=EXCLUDED.media,
                       point_types=EXCLUDED.point_types, industries=EXCLUDED.industries, updated_at=now()""",
                (code, pc["name"], _j(pc.get("media") or []), _j(pc.get("point_types") or []),
                 _j(pc.get("industries") or [])))
        for key, a in catalogue.attributes.items():
            cur.execute(
                """INSERT INTO regulatory_attributes (key, label, scope, data_type, unit, definition, updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s::jsonb, now())
                   ON CONFLICT (key) DO UPDATE SET label=EXCLUDED.label, scope=EXCLUDED.scope,
                       data_type=EXCLUDED.data_type, unit=EXCLUDED.unit, definition=EXCLUDED.definition,
                       updated_at=now()""",
                (key, a["label"], a["scope"], a["data_type"], a.get("unit") or "", _j(a)))
        for code, p in catalogue.parameters.items():
            cur.execute(
                """INSERT INTO parameter_catalog (code, name, unit, aliases, kind)
                   VALUES (%s,%s,%s,%s::jsonb,%s)
                   ON CONFLICT (code) DO UPDATE SET kind = EXCLUDED.kind""",
                (code, p["name"], p.get("unit") or "", _j(p.get("aliases") or []), p.get("kind") or "measured"))
        for code, rule in catalogue.rules.items():
            cur.execute(
                """INSERT INTO compliance_rules (rule_code, title, rule_type, authority_level, jurisdiction,
                       scope, origin, updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s, now())
                   ON CONFLICT (rule_code) DO UPDATE SET title=EXCLUDED.title, rule_type=EXCLUDED.rule_type,
                       authority_level=EXCLUDED.authority_level, jurisdiction=EXCLUDED.jurisdiction,
                       scope=EXCLUDED.scope, origin=EXCLUDED.origin, updated_at=now()""",
                (code, rule["title"], rule["rule_type"], rule["authority_level"], rule["jurisdiction"],
                 _j(rule["scope"]), rule.get("origin")))
            counts["rules"] += 1
            for v in rule["versions"]:
                _upsert_version(cur, rule, v)
                counts["versions"] += 1
    return counts


def _upsert_version(cur, rule: dict, v: dict) -> int:
    sha = version_sha(rule, v)
    cur.execute("SELECT id, content_sha256, status FROM compliance_rule_versions "
                "WHERE rule_code = %s AND version_no = %s", (rule["rule_code"], v["version_no"]))
    row = cur.fetchone()
    if row and row[1] == sha:
        return int(row[0])
    if row and row[2] == "verified":
        raise ValueError(f"{rule['rule_code']} v{v['version_no']} is verified in the database and its "
                         "content changed: publish a new version instead of editing a verified one")
    params = (v["status"], v.get("source_id"), v.get("clause_ref"), v.get("table_ref"), v.get("page_ref"),
              v.get("publication_date"), v.get("effective_from"), v.get("effective_to"), v.get("supersedes"),
              _j(v.get("conditions") or {}), _j(v), sha, v.get("reviewed_by"), v.get("reviewed_at"),
              v.get("notes"))
    if row:
        version_id = int(row[0])
        cur.execute(
            """UPDATE compliance_rule_versions SET status=%s, source_id=%s, clause_ref=%s, table_ref=%s,
                   page_ref=%s, publication_date=%s, effective_from=%s, effective_to=%s,
                   supersedes_version_no=%s, conditions=%s::jsonb, definition=%s::jsonb,
                   content_sha256=%s, reviewed_by=%s, reviewed_at=%s, notes=%s WHERE id=%s""",
            params + (version_id,))
        for table in ("compliance_rule_conditions", "compliance_rule_limits", "compliance_calculations"):
            cur.execute(f"DELETE FROM {table} WHERE rule_version_id = %s", (version_id,))
    else:
        cur.execute(
            """INSERT INTO compliance_rule_versions (rule_code, version_no, status, source_id, clause_ref,
                   table_ref, page_ref, publication_date, effective_from, effective_to, supersedes_version_no,
                   conditions, definition, content_sha256, reviewed_by, reviewed_at, notes)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s,%s) RETURNING id""",
            (rule["rule_code"], v["version_no"]) + params)
        version_id = int(cur.fetchone()[0])
    for i, leaf in enumerate(iter_leaves(v.get("conditions") or {})):
        comparison = {k: leaf.get(k) for k in ("value", "values", "min", "max", "min_inclusive",
                                                "max_inclusive") if k in leaf}
        cur.execute(
            """INSERT INTO compliance_rule_conditions (rule_version_id, path, attribute_key, operator,
                   comparison, unit, required, source_ref) VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s,%s)""",
            (version_id, f"leaf[{i}]", leaf.get("attribute"), str(leaf.get("op")).upper(), _j(comparison),
             leaf.get("unit"), bool(leaf.get("required", True)), leaf.get("source_ref")))
    for r in v.get("requirements") or []:
        cur.execute(
            """INSERT INTO compliance_rule_limits (rule_version_id, requirement_id, parameter_code,
                   requirement_kind, operator, value, min_value, max_value, min_inclusive, max_inclusive,
                   unit, averaging_period, reference_conditions, monitoring_method, notes)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s)""",
            (version_id, r["requirement_id"], r["parameter"], r["kind"], r.get("operator"),
             r.get("value") if r["kind"] == "limit" else None, r.get("min"), r.get("max"),
             r.get("min_inclusive", True), r.get("max_inclusive", True), r.get("unit") or "",
             r.get("averaging_period"), _j(r.get("reference_conditions") or {}), r.get("monitoring_method"),
             r.get("notes")))
        calc = r.get("calculation")
        if calc:
            cur.execute(
                """INSERT INTO compliance_calculations (rule_version_id, requirement_id, implementation_id,
                       inputs, constants, output_unit, rounding, formula_text)
                   VALUES (%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s::jsonb,%s)""",
                (version_id, r["requirement_id"], calc.get("implementation"), _j(calc.get("inputs") or []),
                 _j(calc.get("constants") or {}), calc.get("output_unit") or "", _j(calc.get("rounding") or {}),
                 calc.get("formula_text")))
    return version_id


def persist_activation(conn, *, draft: dict, catalogue, assignments: list[dict], profile,
                       config_snapshot: dict, issues: list[dict]) -> dict:
    """Persist an activated onboarding. Raises on error (caller rolls back)."""
    from gateway.collector import store_site

    missing = missing_tables(conn)
    if missing:
        raise RuntimeError("database is missing tables " + ", ".join(missing)
                           + ": run `python -m tools.migrate_db` first")
    store_site(conn, profile)          # legacy row the collector also maintains (commits)

    site, company, ind = draft["site"], draft["company"], draft["industry"]
    site_id = site["site_id"]
    result = {"site_id": site_id}
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO companies (company_id, name, identifiers, updated_at) VALUES (%s,%s,%s::jsonb, now())
               ON CONFLICT (company_id) DO UPDATE SET name=EXCLUDED.name, identifiers=EXCLUDED.identifiers,
                   updated_at=now()""",
            (company["company_id"], company["name"], _j(company.get("identifiers") or {})))
        cur.execute(
            """UPDATE sites SET company_id=%s, authority=%s, plant_category=%s, commissioning_date=%s,
                   production_capacity=%s, production_capacity_unit=%s, identifiers=%s::jsonb,
                   consents=%s::jsonb, site_attributes=%s::jsonb, onboarding_status='active', updated_at=now()
               WHERE site_id=%s""",
            (company["company_id"], site.get("authority") or None, ind.get("plant_category") or None,
             ind.get("commissioning_date") or None, ind.get("production_capacity"),
             ind.get("production_capacity_unit") or None, _j(site.get("identifiers") or {}),
             _j(site.get("consents") or []), _j(draft.get("site_attributes") or {}), site_id))

    result["regulatory"] = seed_regulatory_master(conn, catalogue)

    with conn.cursor() as cur:
        pu_ids = {}
        for pu in draft["process_units"]:
            cur.execute(
                """INSERT INTO process_units (site_id, code, name, process_category, capacity, capacity_unit,
                       attributes, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb, now())
                   ON CONFLICT (site_id, code) DO UPDATE SET name=EXCLUDED.name,
                       process_category=EXCLUDED.process_category, capacity=EXCLUDED.capacity,
                       capacity_unit=EXCLUDED.capacity_unit, attributes=EXCLUDED.attributes, updated_at=now()
                   RETURNING id""",
                (site_id, pu["process_unit_id"], pu["name"], pu.get("process_category"), pu.get("capacity"),
                 pu.get("capacity_unit") or None, _j(pu.get("attributes") or {})))
            pu_ids[pu["process_unit_id"]] = cur.fetchone()[0]
        mp_ids = {}
        for mp in draft["monitoring_points"]:
            meta = {k: mp.get(k) for k in ("location", "stack_height_m", "stack_diameter_m",
                                           "discharge_destination", "monitoring_method")}
            cur.execute(
                """INSERT INTO monitoring_points (site_id, process_unit_id, code, name, point_type, medium,
                       metadata, attributes, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb, now())
                   ON CONFLICT (site_id, code) DO UPDATE SET process_unit_id=EXCLUDED.process_unit_id,
                       name=EXCLUDED.name, point_type=EXCLUDED.point_type, medium=EXCLUDED.medium,
                       metadata=EXCLUDED.metadata, attributes=EXCLUDED.attributes, updated_at=now()
                   RETURNING id""",
                (site_id, pu_ids.get(mp.get("process_unit_id")), mp["monitoring_point_id"], mp["name"],
                 mp["point_type"], mp["medium"], _j(meta), _j(mp.get("attributes") or {})))
            mp_ids[mp["monitoring_point_id"]] = cur.fetchone()[0]

        sp_ids = {}
        for dev in draft["devices"]:
            conn_cfg = {k: dev.get(k) for k in ("protocol", "host", "port", "serial_port", "baudrate", "parity",
                                                 "stopbits", "unit_id", "timeout_s", "register", "address_base")}
            cur.execute(
                """INSERT INTO connection_profiles (site_id, name, protocol, config, updated_at)
                   VALUES (%s,%s,%s,%s::jsonb, now())
                   ON CONFLICT (site_id, name) DO UPDATE SET protocol=EXCLUDED.protocol, config=EXCLUDED.config,
                       updated_at=now() RETURNING id""",
                (site_id, dev["device_id"], f"modbus_{dev.get('protocol', 'tcp')}", _j(conn_cfg)))
            cp_id = cur.fetchone()[0]
            dev_cfg = {k: dev.get(k) for k in ("model", "simulated", "interval_s", "retries", "backoff_s")}
            cur.execute(
                """INSERT INTO sources (site_id, code, name, driver, capability, connection_profile_id, config,
                       active, updated_at) VALUES (%s,%s,%s,%s,'publishing',%s,%s::jsonb, TRUE, now())
                   ON CONFLICT (site_id, code) DO UPDATE SET name=EXCLUDED.name, driver=EXCLUDED.driver,
                       connection_profile_id=EXCLUDED.connection_profile_id, config=EXCLUDED.config,
                       active=TRUE, updated_at=now() RETURNING id""",
                (site_id, dev["device_id"], dev.get("name") or dev["device_id"], "modbus_das", cp_id, _j(dev_cfg)))
            src_id = cur.fetchone()[0]
            for ch in draft["channels"]:
                if ch["device_id"] != dev["device_id"]:
                    continue
                cur.execute(
                    """INSERT INTO source_points (source_id, point_key, name, config) VALUES (%s,%s,%s,%s::jsonb)
                       ON CONFLICT (source_id, point_key) DO UPDATE SET config=EXCLUDED.config RETURNING id""",
                    (src_id, ch["channel_id"], ch["channel_id"], _j(ch)))
                sp_ids[(dev["device_id"], ch["channel_id"])] = cur.fetchone()[0]

        active_mapping_ids = []
        for m in draft["mappings"]:
            param = catalogue.resolve_parameter(m["parameter"]) or m["parameter"]
            unit = m.get("unit") or catalogue.parameter_unit(param)
            cur.execute(
                """INSERT INTO parameter_catalog (code, name, unit) VALUES (%s,%s,%s)
                   ON CONFLICT (code) DO NOTHING""", (param, param, unit))
            cur.execute(
                """INSERT INTO monitored_parameters (site_id, monitoring_point_id, parameter_code, unit, active)
                   VALUES (%s,%s,%s,%s, TRUE)
                   ON CONFLICT (monitoring_point_id, parameter_code) DO UPDATE SET unit=EXCLUDED.unit, active=TRUE
                   RETURNING id""",
                (site_id, mp_ids[m["monitoring_point_id"]], param, unit))
            mpar_id = cur.fetchone()[0]
            cur.execute(
                """INSERT INTO point_mappings (source_point_id, monitored_parameter_id, is_primary, active)
                   VALUES (%s,%s, TRUE, TRUE)
                   ON CONFLICT (source_point_id, monitored_parameter_id) DO UPDATE SET active=TRUE
                   RETURNING id""",
                (sp_ids[(m["device_id"], m["channel_id"])], mpar_id))
            active_mapping_ids.append(cur.fetchone()[0])
        cur.execute(
            """UPDATE point_mappings pm SET active = FALSE
               FROM source_points sp JOIN sources s ON s.id = sp.source_id
               WHERE pm.source_point_id = sp.id AND s.site_id = %s AND NOT (pm.id = ANY(%s))""",
            (site_id, active_mapping_ids or [0]))

        cur.execute("SELECT COALESCE(MAX(version_no), 0) + 1 FROM config_versions WHERE site_id = %s", (site_id,))
        version_no = int(cur.fetchone()[0])
        cur.execute("UPDATE config_versions SET status='retired', retired_at=now() "
                    "WHERE site_id=%s AND status='active'", (site_id,))
        cur.execute(
            """INSERT INTO config_versions (site_id, version_no, status, snapshot, notes, created_by, activated_at)
               VALUES (%s,%s,'active',%s::jsonb,%s,%s, now()) RETURNING id""",
            (site_id, version_no, _j(config_snapshot), draft["review"].get("notes") or None,
             draft["review"].get("reviewer")))
        config_version_id = cur.fetchone()[0]
        cur.execute("UPDATE sites SET active_config_version_id=%s WHERE site_id=%s", (config_version_id, site_id))
        result["config_version"] = {"id": config_version_id, "version_no": version_no}

        cur.execute(
            """UPDATE compliance_assignments SET status='superseded', valid_to=now()
               WHERE site_id=%s AND status='active'""", (site_id,))
        for a in assignments:
            cur.execute("SELECT id FROM compliance_rule_versions WHERE rule_code=%s AND version_no=%s",
                        (a["rule_code"], a["version_no"]))
            row = cur.fetchone()
            cur.execute(
                """INSERT INTO compliance_assignments (assignment_key, site_id, process_unit_code,
                       monitoring_point_code, parameter_code, rule_code, rule_version_id, verification_status,
                       status, requirement_snapshot, explanation, config_version_id, confirmed_by, confirmed_at,
                       acknowledged_unverified)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'active',%s::jsonb,%s::jsonb,%s,%s,%s,%s)""",
                (a["assignment_id"], site_id, a.get("process_unit_id"), a["monitoring_point_id"], a["parameter"],
                 a["rule_code"], row[0] if row else None, a["verification_status"], _j(a),
                 _j({"condition_text": a["condition_text"], "matched": a["matched_conditions"],
                     "source": a.get("source"), "references": a.get("references")}),
                 config_version_id, a["confirmed_by"], a["confirmed_at"], a.get("acknowledged_unverified", False)))
        result["assignments"] = len(assignments)

        review = draft["review"]
        cur.execute(
            """INSERT INTO onboarding_reviews (site_id, config_version_id, reviewer, role, decision, notes, issues)
               VALUES (%s,%s,%s,%s,'approved',%s,%s::jsonb)""",
            (site_id, config_version_id, review.get("reviewer"), review.get("role") or None,
             review.get("notes") or None, _j(issues)))
    conn.commit()
    return result
