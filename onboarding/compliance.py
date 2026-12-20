"""Parameter selection and decisions on applicability candidates -> compliance assignments.

Step 6 works per monitoring point and parameter: every parameter that the applicable
standards set for a point starts ticked; the user unticks the parameters this factory
does not emit / monitor (``draft["not_monitored"]``, a factory setting, not a judgement
on the rule). A ticked parameter with exactly one applicable rule is confirmed by
``sync_selection``; a ticked parameter whose limit depends on a missing answer, or that
has several different applicable limits, blocks until the answer / a choice is given.

Rules are never silently assigned:

* only an APPLICABLE candidate can be confirmed;
* UNRESOLVED candidates must be resolved (provide the missing information) or be
  explicitly deferred/rejected with a note before activation;
* every decision stores the candidate fingerprint, so a decision becomes STALE when
  factory data or the catalogue changes what the candidate says.

An assignment stores a full snapshot of the requirement, source and explanation, so
historical reports do not change when the catalogue is amended later.
"""
from __future__ import annotations

from datetime import datetime, timezone

from regulatory.rule_matcher import APPLICABLE, UNRESOLVED, ApplicabilityReport, Candidate

DECISIONS = ("confirmed", "rejected", "deferred")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def decision_state(draft: dict, cand: Candidate) -> str:
    d = (draft.get("decisions") or {}).get(cand.key)
    if not d:
        return "pending"
    if d.get("fingerprint") != cand.fingerprint:
        return "stale"
    return d.get("decision", "pending")


def set_decision(draft: dict, cand: Candidate, decision: str, by: str, note: str = "",
                 acknowledged_unverified: bool = False) -> list[str]:
    errors = []
    if decision not in DECISIONS:
        errors.append(f"decision must be one of {DECISIONS}")
    if not str(by or "").strip():
        errors.append("reviewer name is required for every decision")
    if decision == "confirmed":
        if cand.applicability != APPLICABLE:
            errors.append(f"only APPLICABLE rules can be confirmed ({cand.rule_code} is {cand.applicability})")
    if decision in ("rejected", "deferred") and not str(note or "").strip():
        errors.append(f"a note is required when a rule is {decision}")
    if errors:
        return errors
    draft.setdefault("decisions", {})[cand.key] = {
        "decision": decision, "fingerprint": cand.fingerprint, "by": str(by).strip(),
        "at": _now(), "note": str(note or "").strip(),
        "acknowledged_unverified": bool(acknowledged_unverified),
        "rule_code": cand.rule_code, "version_no": cand.version_no,
        "monitoring_point_id": cand.monitoring_point_id,
    }
    return []


def clear_decision(draft: dict, key: str) -> None:
    (draft.get("decisions") or {}).pop(key, None)


def review_summary(draft: dict, report: ApplicabilityReport) -> dict:
    counts = {"pending": 0, "stale": 0, "confirmed": 0, "rejected": 0, "deferred": 0}
    blocking = []
    for c in report.needing_decision():
        state = decision_state(draft, c)
        counts[state] = counts.get(state, 0) + 1
        if state in ("pending", "stale"):
            blocking.append(c)
        elif state == "confirmed" and c.applicability != APPLICABLE:
            blocking.append(c)
    return {"counts": counts, "blocking": blocking}


def build_assignments(draft: dict, report: ApplicabilityReport) -> list[dict]:
    """One assignment per confirmed candidate requirement (snapshot, reproducible)."""
    site_id = (draft.get("site") or {}).get("site_id") or ""
    out = []
    for c in report.candidates:
        if decision_state(draft, c) != "confirmed" or c.applicability != APPLICABLE:
            continue
        if all(not is_monitored(draft, c.monitoring_point_id, p) for p in c.parameters):
            continue
        d = draft["decisions"][c.key]
        for req in c.requirements:
            out.append({
                "assignment_id": f"{c.key}|{req['requirement_id']}",
                "site_id": site_id,
                "monitoring_point_id": c.monitoring_point_id,
                "process_unit_id": c.process_unit_id,
                "parameter": req["parameter"],
                "rule_code": c.rule_code,
                "rule_title": c.rule_title,
                "version_no": c.version_no,
                "verification_status": c.verification_status,
                "authority_level": c.authority_level,
                "jurisdiction": c.jurisdiction,
                "requirement": req,
                "condition_text": c.condition_text,
                "matched_conditions": [t.to_dict() for t in c.scope_traces + c.condition_traces],
                "references": c.references,
                "effective_from": c.effective_from,
                "effective_to": c.effective_to,
                "confirmed_by": d["by"],
                "confirmed_at": d["at"],
                "acknowledged_unverified": d.get("acknowledged_unverified", False),
                "note": d.get("note", ""),
                "candidate_fingerprint": c.fingerprint,
                "catalogue_fingerprint": report.catalogue_fingerprint,
                "evaluated_as_of": report.as_of,
            })
    return out


# ---- Step 6: parameter selection (tick = monitored at this factory) -------------------------

AUTO_BY = "onboarding user"
NOT_MONITORED_TEXT = "Not emitted / not monitored at this factory"


def _pkey(mp_id: str, parameter: str) -> str:
    return f"{mp_id}|{parameter}"


def is_monitored(draft: dict, mp_id: str, parameter: str) -> bool:
    return parameter not in ((draft.get("not_monitored") or {}).get(mp_id) or [])


def set_monitored(draft: dict, mp_id: str, parameter: str, monitored: bool) -> None:
    nm = draft.get("not_monitored")
    if nm is None:
        nm = draft["not_monitored"] = {}
    params = [p for p in nm.get(mp_id) or [] if p != parameter]
    if not monitored:
        params.append(parameter)
    if params:
        nm[mp_id] = sorted(params)
    else:
        nm.pop(mp_id, None)


def parameter_rows(draft: dict, report: ApplicabilityReport) -> list[dict]:
    """One row per (monitoring point, parameter) that an applicable or unresolved rule sets.

    state: "ok" (one limit), "choose" (several different applicable limits, no valid choice
    yet), "missing" (the limit depends on an answer that is still empty).
    """
    choices = draft.get("limit_choice") or {}
    changes = draft.get("limit_changes") or {}
    order = [m["monitoring_point_id"] for m in draft.get("monitoring_points") or []]
    grouped: dict[tuple, list] = {}
    for c in report.needing_decision():
        for p in c.parameters:
            grouped.setdefault((c.monitoring_point_id, p), []).append(c)
    rows = []
    for (mp_id, param), cands in grouped.items():
        applicable = [c for c in cands if c.applicability == APPLICABLE]
        unresolved = [c for c in cands if c.applicability == UNRESOLVED]
        req = next((r for r in (applicable or cands)[0].requirements if r["parameter"] == param), {})
        chosen, state = None, "ok"
        if unresolved:
            state = "missing"
        elif len(applicable) == 1:
            chosen = applicable[0]
        else:
            chosen = next((c for c in applicable if c.rule_code == choices.get(_pkey(mp_id, param))), None)
            state = "ok" if chosen else "choose"
        limit = None
        if chosen:
            limit = next(r for r in chosen.requirements if r["parameter"] == param)["limit_text"]
        change = changes.get(_pkey(mp_id, param)) or {}
        rows.append({
            "monitoring_point_id": mp_id, "process_unit_id": cands[0].process_unit_id,
            "parameter": param, "parameter_name": req.get("parameter_name") or param,
            "monitored": is_monitored(draft, mp_id, param), "state": state,
            "applicable": applicable, "unresolved": unresolved, "chosen": chosen,
            "limit_text": limit,
            "missing_attributes": sorted({a for c in unresolved for a in c.missing_attributes}),
            "changed_from": change.get("from") if limit and change.get("to") == limit else None,
        })
    rows.sort(key=lambda r: (order.index(r["monitoring_point_id"]) if r["monitoring_point_id"] in order
                             else len(order), r["parameter"]))
    return rows


def _init_not_monitored(draft: dict, rows: list[dict]) -> None:
    """Drafts made before Step 6 had ticks: parameters that already have a channel are
    ticked, the others unticked. A draft with no channels yet starts with all ticked."""
    mapped = {(m.get("monitoring_point_id"), m.get("parameter")) for m in draft.get("mappings") or []}
    draft["not_monitored"] = {}
    if not mapped:
        return
    for r in rows:
        if (r["monitoring_point_id"], r["parameter"]) not in mapped:
            set_monitored(draft, r["monitoring_point_id"], r["parameter"], False)


def sync_selection(draft: dict, report: ApplicabilityReport, by: str = "") -> list[dict]:
    """Make the confirmed decisions follow the ticks. Returns the parameter rows.

    Ticked + one limit (or a chosen one) -> that rule confirmed, any other confirmed rule
    for the same point/parameter cleared. Unticked -> confirmed rules for it cleared.
    A limit that differs from the one confirmed before is remembered in limit_changes.
    """
    rows = parameter_rows(draft, report)
    if draft.get("not_monitored") is None:
        _init_not_monitored(draft, rows)
        rows = parameter_rows(draft, report)
    by = str(by or "").strip() or AUTO_BY
    decisions = draft.setdefault("decisions", {})
    confirmed_limits = draft.setdefault("confirmed_limits", {})
    changes = draft.setdefault("limit_changes", {})
    for r in rows:
        mp_id, param, chosen = r["monitoring_point_id"], r["parameter"], r["chosen"]
        keep = chosen.key if (r["monitored"] and chosen is not None) else None
        for c in r["applicable"] + r["unresolved"]:
            if c.key != keep and (decisions.get(c.key) or {}).get("decision") == "confirmed":
                decisions.pop(c.key, None)
        if keep is None:
            continue
        if decision_state(draft, chosen) != "confirmed":
            set_decision(draft, chosen, "confirmed", by)
        pk = _pkey(mp_id, param)
        before = confirmed_limits.get(pk)
        if before and before != r["limit_text"]:
            changes[pk] = {"from": before, "to": r["limit_text"]}
            r["changed_from"] = before
        confirmed_limits[pk] = r["limit_text"]
    return rows


def selection_issues(draft: dict, rows: list[dict], attribute_labels: dict | None = None) -> list[tuple]:
    """(severity, message) for Step 6: what still blocks the ticked parameters."""
    labels = attribute_labels or {}
    out = []
    for r in rows:
        if not r["monitored"]:
            continue
        where = f"{r['monitoring_point_id']} / {r['parameter_name']}"
        if r["state"] == "missing":
            asked = ", ".join(labels.get(a, a) for a in r["missing_attributes"]) or "the missing information"
            out.append(("error", f"{where}: the limit depends on {asked}. Answer it in Step 5, or untick "
                                 f"{r['parameter_name']} if this factory does not monitor it."))
        elif r["state"] == "choose":
            out.append(("error", f"{where}: more than one limit applies. Choose which limit applies."))
    if rows and not any(r["monitored"] for r in rows):
        out.append(("error", "Tick at least one parameter."))
    return out


def assignment_for(assignments: list[dict], monitoring_point_id: str, parameter: str) -> list[dict]:
    return [a for a in assignments or []
            if a["monitoring_point_id"] == monitoring_point_id and a["parameter"] == parameter]


__all__ = ["DECISIONS", "decision_state", "set_decision", "clear_decision", "review_summary",
           "build_assignments", "assignment_for", "APPLICABLE", "UNRESOLVED", "is_monitored",
           "set_monitored", "parameter_rows", "sync_selection", "selection_issues",
           "NOT_MONITORED_TEXT"]
