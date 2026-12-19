"""Safe, explicitly implemented rule-condition evaluator.

Regulatory data never contains executable code. A condition is plain data:

    leaf   {attribute: plant_commissioning_date, op: ON_OR_AFTER, value: 2014-08-25}
           {attribute: location_category, op: IN, values: [critically_polluted_area]}
           {attribute: pyritic_sulphur_pct, op: BETWEEN, min: 0.25, max: 0.5,
            min_inclusive: true, max_inclusive: true, unit: "%"}
           {attribute: co_processing, op: IS_FALSE}
    group  {all: [ ...nodes ]}     every child must hold  (empty list = always true)
           {any: [ ...nodes ]}     at least one child must hold
           {not: node}

Evaluation is three-valued: TRUE, FALSE or UNKNOWN. UNKNOWN means a required
attribute is missing (or cannot be compared), and the applicability engine reports
the rule as unresolved instead of guessing.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable

TRUE = "TRUE"
FALSE = "FALSE"
UNKNOWN = "UNKNOWN"

COMPARISON_OPS = ("EQ", "NE", "GT", "GTE", "LT", "LTE")
SET_OPS = ("IN", "NOT_IN")
RANGE_OPS = ("BETWEEN",)
DATE_OPS = ("BEFORE", "ON_OR_AFTER", "AFTER")
BOOL_OPS = ("IS_TRUE", "IS_FALSE")
OPERATORS = COMPARISON_OPS + SET_OPS + RANGE_OPS + DATE_OPS + BOOL_OPS

LEAF_KEYS = {"attribute", "op", "value", "values", "min", "max", "min_inclusive",
             "max_inclusive", "unit", "required", "source_ref", "description"}
GROUP_KEYS = {"all", "any", "not", "description"}
MAX_DEPTH = 8

OP_TEXT = {
    "EQ": "=", "NE": "≠", "GT": ">", "GTE": "≥", "LT": "<", "LTE": "≤",
    "IN": "in", "NOT_IN": "not in", "BETWEEN": "between",
    "BEFORE": "before", "ON_OR_AFTER": "on or after", "AFTER": "after",
    "IS_TRUE": "is true", "IS_FALSE": "is false",
}

# Unit spellings treated as identical. Anything else must match exactly, otherwise the
# leaf is UNKNOWN (never silently compared across units).
_UNIT_ALIASES = {
    "%": "%", "percent": "%", "pct": "%",
    "tpd": "t/day", "t/d": "t/day", "t/day": "t/day", "tonnes/day": "t/day", "tons/day": "t/day",
    "kg/hr": "kg/h", "kg/h": "kg/h", "kgph": "kg/h",
    "t/hr": "t/h", "t/h": "t/h", "tph": "t/h",
    "kld": "kL/day", "kl/day": "kL/day", "m3/day": "m3/day", "m³/day": "m3/day",
    "m": "m", "metre": "m", "meter": "m", "mw": "MW", "mwe": "MWe",
    "mg/nm3": "mg/Nm3", "mg/l": "mg/L",
}


def normalize_unit(unit: Any) -> str:
    text = str(unit or "").strip()
    return _UNIT_ALIASES.get(text.lower(), text)


@dataclass
class LeafTrace:
    """One evaluated leaf condition, kept for the 'why does this rule apply' explanation."""
    attribute: str
    op: str
    expected: str
    actual: Any
    result: str
    reason: str = ""
    source_ref: str = ""

    def text(self) -> str:
        shown = "(missing)" if self.actual is None else self.actual
        base = f"{self.attribute} {OP_TEXT.get(self.op, self.op)} {self.expected}".strip()
        return f"{base} — actual: {shown} → {self.result}" + (f" ({self.reason})" if self.reason else "")

    def to_dict(self) -> dict:
        return {"attribute": self.attribute, "op": self.op, "expected": self.expected,
                "actual": _jsonable(self.actual), "result": self.result,
                "reason": self.reason, "source_ref": self.source_ref}


@dataclass
class ConditionOutcome:
    result: str
    traces: list = field(default_factory=list)
    missing: list = field(default_factory=list)

    @property
    def matched(self) -> list:
        return [t for t in self.traces if t.result == TRUE]

    @property
    def failed(self) -> list:
        return [t for t in self.traces if t.result == FALSE]


def _jsonable(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    return value


# ---- value coercion ----------------------------------------------------------

def to_date(value) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        raise ValueError(f"'{value}' is not an ISO date (YYYY-MM-DD)")


def to_number(value) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"'{value}' is a boolean, not a number")
    try:
        f = float(str(value).strip())
    except ValueError:
        raise ValueError(f"'{value}' is not a number")
    if math.isnan(f) or math.isinf(f):
        raise ValueError(f"'{value}' is not a finite number")
    return f


def to_bool(value) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "yes", "y", "1"):
        return True
    if text in ("false", "no", "n", "0"):
        return False
    raise ValueError(f"'{value}' is not a yes/no value")


def _norm_cat(value) -> str:
    return " ".join(str(value).strip().lower().replace("-", "_").replace(" ", "_").split())


def _kind_for(definition: dict | None, sample) -> str:
    if definition and definition.get("data_type"):
        return str(definition["data_type"])
    if isinstance(sample, bool):
        return "boolean"
    if isinstance(sample, (int, float)):
        return "number"
    if isinstance(sample, (date, datetime)):
        return "date"
    return "category"


def _coerce(kind: str, value):
    if kind == "number":
        return to_number(value)
    if kind == "date":
        return to_date(value)
    if kind == "boolean":
        return to_bool(value)
    if kind in ("multi_category",):
        if value is None or value == "":
            return None
        items = value if isinstance(value, (list, tuple, set)) else [value]
        return {_norm_cat(v) for v in items}
    if value is None or str(value).strip() == "":
        return None
    return _norm_cat(value)


# ---- structure helpers -------------------------------------------------------

def is_group(node) -> bool:
    return isinstance(node, dict) and any(k in node for k in ("all", "any", "not"))


def iter_leaves(node) -> Iterable[dict]:
    if node is None:
        return
    if isinstance(node, list):
        for child in node:
            yield from iter_leaves(child)
        return
    if not isinstance(node, dict) or not node:      # {} = "no condition", not a leaf
        return
    if is_group(node):
        for key in ("all", "any"):
            if key in node:
                yield from iter_leaves(node[key])
        if "not" in node:
            yield from iter_leaves(node["not"])
        return
    yield node


def attributes_used(node) -> list[str]:
    seen: list[str] = []
    for leaf in iter_leaves(node):
        key = str(leaf.get("attribute") or "")
        if key and key not in seen:
            seen.append(key)
    return seen


def describe(node, depth: int = 0) -> str:
    """Human-readable text for a condition tree (for review screens and reports)."""
    if node is None or node == {} or node == []:
        return "always applies"
    if isinstance(node, list):
        node = {"all": node}
    if is_group(node):
        if "not" in node:
            return f"NOT ({describe(node['not'], depth + 1)})"
        key = "all" if "all" in node else "any"
        children = node.get(key) or []
        if not children:
            return "always applies" if key == "all" else "never applies"
        joiner = " AND " if key == "all" else " OR "
        parts = [describe(c, depth + 1) for c in children]
        text = joiner.join(parts)
        return f"({text})" if depth and len(parts) > 1 else text
    return _leaf_text(node)


def _leaf_text(leaf: dict) -> str:
    return f"{leaf.get('attribute')} {OP_TEXT.get(str(leaf.get('op')).upper(), leaf.get('op'))} {_expected_text(leaf)}".strip()


def _expected_text(leaf: dict) -> str:
    op = str(leaf.get("op") or "").upper()
    unit = f" {leaf['unit']}" if leaf.get("unit") else ""
    if op in SET_OPS:
        return "[" + ", ".join(str(v) for v in (leaf.get("values") or [])) + "]"
    if op in RANGE_OPS:
        lo_b = "[" if leaf.get("min_inclusive", True) else "("
        hi_b = "]" if leaf.get("max_inclusive", True) else ")"
        return f"{lo_b}{leaf.get('min')}, {leaf.get('max')}{hi_b}{unit}"
    if op in BOOL_OPS:
        return ""
    return f"{leaf.get('value')}{unit}"


# ---- validation --------------------------------------------------------------

def validate_condition(node, attribute_defs: dict | None = None, path: str = "conditions",
                       depth: int = 0) -> list[str]:
    """Return a list of problems. An empty list means the tree is safe to evaluate."""
    errors: list[str] = []
    if depth > MAX_DEPTH:
        return [f"{path}: nested deeper than {MAX_DEPTH} levels"]
    if node is None or node == {} or node == []:
        return errors
    if isinstance(node, list):
        for i, child in enumerate(node):
            errors += validate_condition(child, attribute_defs, f"{path}[{i}]", depth + 1)
        return errors
    if not isinstance(node, dict):
        return [f"{path}: must be a mapping, got {type(node).__name__}"]

    if is_group(node):
        unknown = set(node) - GROUP_KEYS
        if unknown:
            errors.append(f"{path}: unknown keys {sorted(unknown)} in a condition group")
        present = [k for k in ("all", "any", "not") if k in node]
        if len(present) != 1:
            errors.append(f"{path}: a group needs exactly one of all/any/not, got {present}")
        for key in ("all", "any"):
            if key in node:
                if not isinstance(node[key], list):
                    errors.append(f"{path}.{key}: must be a list")
                else:
                    for i, child in enumerate(node[key]):
                        errors += validate_condition(child, attribute_defs, f"{path}.{key}[{i}]", depth + 1)
        if "not" in node:
            errors += validate_condition(node["not"], attribute_defs, f"{path}.not", depth + 1)
        return errors

    unknown = set(node) - LEAF_KEYS
    if unknown:
        errors.append(f"{path}: unknown keys {sorted(unknown)} (conditions are data, not code)")
    attr = str(node.get("attribute") or "").strip()
    if not attr:
        errors.append(f"{path}: 'attribute' is required")
    op = str(node.get("op") or "").strip().upper()
    if op not in OPERATORS:
        errors.append(f"{path}: operator '{node.get('op')}' is not one of {list(OPERATORS)}")
        return errors
    definition = (attribute_defs or {}).get(attr) if attr else None
    if attribute_defs is not None and attr and definition is None:
        errors.append(f"{path}: attribute '{attr}' is not defined in the attribute catalogue")
    kind = _kind_for(definition, node.get("value", node.get("min")))

    try:
        if op in COMPARISON_OPS:
            if "value" not in node:
                errors.append(f"{path}: {op} needs 'value'")
            else:
                _coerce(kind, node["value"])
                if op in ("GT", "GTE", "LT", "LTE") and kind not in ("number", "date"):
                    errors.append(f"{path}: {op} needs a numeric or date attribute, '{attr}' is {kind}")
        elif op in SET_OPS:
            values = node.get("values")
            if not isinstance(values, list) or not values:
                errors.append(f"{path}: {op} needs a non-empty 'values' list")
            else:
                for v in values:
                    _coerce("category" if kind == "multi_category" else kind, v)
        elif op in RANGE_OPS:
            if node.get("min") is None or node.get("max") is None:
                errors.append(f"{path}: BETWEEN needs 'min' and 'max'")
            else:
                lo, hi = _coerce(kind, node["min"]), _coerce(kind, node["max"])
                if kind not in ("number", "date"):
                    errors.append(f"{path}: BETWEEN needs a numeric or date attribute")
                elif lo > hi:
                    errors.append(f"{path}: BETWEEN min {node['min']} is greater than max {node['max']}")
        elif op in DATE_OPS:
            if "value" not in node:
                errors.append(f"{path}: {op} needs 'value'")
            else:
                to_date(node["value"])
                if definition and definition.get("data_type") not in (None, "date"):
                    errors.append(f"{path}: {op} needs a date attribute, '{attr}' is {definition.get('data_type')}")
        elif op in BOOL_OPS:
            if definition and definition.get("data_type") not in (None, "boolean"):
                errors.append(f"{path}: {op} needs a boolean attribute")
    except ValueError as exc:
        errors.append(f"{path}: {exc}")

    if definition and definition.get("options") and kind == "category" and op in ("EQ", "NE", "IN", "NOT_IN"):
        allowed = {_norm_cat(o.get("value") if isinstance(o, dict) else o) for o in definition["options"]}
        values = node.get("values") if op in SET_OPS else [node.get("value")]
        for v in values or []:
            if _norm_cat(v) not in allowed:
                errors.append(f"{path}: '{v}' is not an allowed option for '{attr}'")
    if definition and node.get("unit") and definition.get("unit"):
        if normalize_unit(node["unit"]) != normalize_unit(definition["unit"]):
            errors.append(f"{path}: unit '{node['unit']}' differs from attribute unit '{definition['unit']}'")
    return errors


# ---- evaluation --------------------------------------------------------------

def evaluate(node, attributes: dict, attribute_defs: dict | None = None) -> ConditionOutcome:
    """Evaluate a condition tree against attribute values (three-valued logic)."""
    outcome = ConditionOutcome(result=TRUE)
    outcome.result = _eval(node, attributes or {}, attribute_defs or {}, outcome)
    return outcome


def _eval(node, attrs: dict, defs: dict, out: ConditionOutcome) -> str:
    if node is None or node == {} or node == []:
        return TRUE
    if isinstance(node, list):
        node = {"all": node}
    if is_group(node):
        if "not" in node:
            inner = _eval(node["not"], attrs, defs, out)
            return {TRUE: FALSE, FALSE: TRUE}.get(inner, UNKNOWN)
        if "all" in node:
            results = [_eval(c, attrs, defs, out) for c in node["all"] or []]
            if FALSE in results:
                return FALSE
            return UNKNOWN if UNKNOWN in results else TRUE
        results = [_eval(c, attrs, defs, out) for c in node.get("any") or []]
        if TRUE in results:
            return TRUE
        return UNKNOWN if UNKNOWN in results else FALSE
    trace = _eval_leaf(node, attrs, defs)
    out.traces.append(trace)
    if trace.result == UNKNOWN and trace.actual is None and trace.attribute not in out.missing:
        out.missing.append(trace.attribute)
    return trace.result


def _eval_leaf(leaf: dict, attrs: dict, defs: dict) -> LeafTrace:
    attr = str(leaf.get("attribute") or "")
    op = str(leaf.get("op") or "").upper()
    definition = defs.get(attr)
    raw = attrs.get(attr)
    trace = LeafTrace(attribute=attr, op=op, expected=_expected_text(leaf), actual=raw,
                      result=UNKNOWN, source_ref=str(leaf.get("source_ref") or ""))
    if op not in OPERATORS:
        trace.reason = f"unsupported operator {op}"
        return trace
    if raw is None or (isinstance(raw, str) and raw.strip() == "") or raw == []:
        trace.actual = None
        trace.reason = "information not provided"
        return trace

    if leaf.get("unit") and definition and definition.get("unit"):
        if normalize_unit(leaf["unit"]) != normalize_unit(definition["unit"]):
            trace.reason = f"unit mismatch: rule {leaf['unit']} vs attribute {definition['unit']}"
            return trace

    kind = "date" if op in DATE_OPS else _kind_for(definition, leaf.get("value", leaf.get("min")))
    if op in BOOL_OPS:
        kind = "boolean"
    try:
        actual = _coerce(kind, raw)
        if actual is None:
            trace.reason = "information not provided"
            trace.actual = None
            return trace
        ok = _compare(op, kind, actual, leaf)
    except (ValueError, TypeError) as exc:
        trace.reason = f"cannot compare: {exc}"
        return trace
    trace.result = TRUE if ok else FALSE
    return trace


def _compare(op: str, kind: str, actual, leaf: dict) -> bool:
    if op in BOOL_OPS:
        return actual is (op == "IS_TRUE")
    if op in SET_OPS:
        item_kind = "category" if kind == "multi_category" else kind
        options = {_coerce(item_kind, v) for v in leaf.get("values") or []}
        if kind == "multi_category":
            hit = bool(actual & options)
        else:
            hit = actual in options
        return hit if op == "IN" else not hit
    if op in RANGE_OPS:
        lo, hi = _coerce(kind, leaf["min"]), _coerce(kind, leaf["max"])
        lo_ok = actual >= lo if leaf.get("min_inclusive", True) else actual > lo
        hi_ok = actual <= hi if leaf.get("max_inclusive", True) else actual < hi
        return lo_ok and hi_ok
    expected = _coerce(kind, leaf.get("value"))
    if kind == "multi_category" and op in ("EQ", "NE"):
        expected_item = _coerce("category", leaf.get("value"))
        hit = expected_item in actual
        return hit if op == "EQ" else not hit
    if op in ("EQ",):
        return actual == expected
    if op == "NE":
        return actual != expected
    if op in ("GT", "AFTER"):
        return actual > expected
    if op == "GTE" or op == "ON_OR_AFTER":
        return actual >= expected
    if op in ("LT", "BEFORE"):
        return actual < expected
    if op == "LTE":
        return actual <= expected
    raise ValueError(f"unsupported operator {op}")
