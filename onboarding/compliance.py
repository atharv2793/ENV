"""Reviewer decisions on applicability candidates -> confirmed compliance assignments.

Rules are never silently assigned:

* only an APPLICABLE candidate can be confirmed;
* a candidate whose rule is not `verified` (illustrative, draft, legacy) can only be
  confirmed with an explicit acknowledgement;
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
        if cand.verification_status != "verified" and not acknowledged_unverified:
            errors.append(f"{cand.rule_code} is {cand.verification_status}: tick the acknowledgement "
                          "that this rule is not verified law before confirming it")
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
                "source": c.source,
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


def assignment_for(assignments: list[dict], monitoring_point_id: str, parameter: str) -> list[dict]:
    return [a for a in assignments or []
            if a["monitoring_point_id"] == monitoring_point_id and a["parameter"] == parameter]


__all__ = ["DECISIONS", "decision_state", "set_decision", "clear_decision", "review_summary",
           "build_assignments", "assignment_for", "APPLICABLE", "UNRESOLVED"]
