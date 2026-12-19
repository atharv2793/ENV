"""Compliance evaluation of an averaged value against an assigned requirement snapshot.

Data quality, device health and compliance are separate concepts:

    data quality   valid | invalid | missing | maintenance | suspect
    compliance     COMPLIANT | EXCEEDED | NOT_EVALUABLE | INSUFFICIENT_DATA | NOT_APPLICABLE

A missing or invalid value is never treated as compliant. The requirement snapshot
is the one stored on the assignment at confirmation time, so a later catalogue
amendment does not silently change historical results.
"""
from __future__ import annotations

from dataclasses import dataclass

COMPLIANT = "COMPLIANT"
EXCEEDED = "EXCEEDED"
NOT_EVALUABLE = "NOT_EVALUABLE"
INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
NOT_APPLICABLE = "NOT_APPLICABLE"


@dataclass
class EvaluationResult:
    result: str
    reason: str
    evaluated_value: float | None
    limit_text: str
    valid_samples: int
    total_samples: int

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def evaluate_requirement(requirement: dict, value, *, valid_samples: int, total_samples: int,
                         min_valid_fraction: float, unit: str | None = None,
                         applicable: bool = True) -> EvaluationResult:
    lt = str(requirement.get("limit_text") or "")
    if not applicable:
        return EvaluationResult(NOT_APPLICABLE, "requirement not applicable in this period", None, lt,
                                valid_samples, total_samples)
    if total_samples <= 0 or valid_samples <= 0 or value is None:
        return EvaluationResult(INSUFFICIENT_DATA, "no valid data", None, lt, valid_samples, total_samples)
    if valid_samples / total_samples < float(min_valid_fraction):
        return EvaluationResult(INSUFFICIENT_DATA,
                                f"{valid_samples}/{total_samples} valid samples is below "
                                f"{min_valid_fraction:.0%}", None, lt, valid_samples, total_samples)
    if unit and requirement.get("unit") and unit != requirement.get("unit"):
        return EvaluationResult(NOT_EVALUABLE, f"unit {unit} differs from requirement unit "
                                f"{requirement.get('unit')} (no conversion defined)",
                                float(value), lt, valid_samples, total_samples)
    v = float(value)
    kind = requirement.get("kind")
    if kind == "range":
        lo, hi = float(requirement["min"]), float(requirement["max"])
        lo_ok = v >= lo if requirement.get("min_inclusive", True) else v > lo
        hi_ok = v <= hi if requirement.get("max_inclusive", True) else v < hi
        ok = lo_ok and hi_ok
    else:
        limit = requirement.get("value")
        if limit is None:
            return EvaluationResult(NOT_EVALUABLE, "requirement value is not resolved", v, lt,
                                    valid_samples, total_samples)
        limit = float(limit)
        op = requirement.get("operator") or "LTE"
        ok = {"LTE": v <= limit, "LT": v < limit, "GTE": v >= limit, "GT": v > limit}.get(op)
        if ok is None:
            return EvaluationResult(NOT_EVALUABLE, f"unsupported operator {op}", v, lt,
                                    valid_samples, total_samples)
    return EvaluationResult(COMPLIANT if ok else EXCEEDED, "", v, lt, valid_samples, total_samples)
