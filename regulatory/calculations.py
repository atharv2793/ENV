"""Approved calculation implementations for formula-based requirements.

Regulatory data names an implementation by id and supplies typed constants and
inputs; it never contains a formula string that is executed. Adding a formula means
adding a reviewed function here and registering it with an id and version.

Used by: TEXTILE-TDS (intake_increment_cap_v1, G.S.R. 978(E) note 7). The stack-height
rule was removed: the platform checks measured emission values only. Example rule data
(illustrative):

    calculation:
      implementation: power_law_v1
      inputs:
        - key: Q
          attribute: <a site attribute>
          unit: <its unit>
      constants: {coefficient: 14, exponent: 0.3, floor: 30}
      output_unit: <unit>
      rounding: {mode: ceil, decimals: 1}
      formula_text: "Y = 14 × Q^0.3, minimum 30"
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable

from regulatory.conditions import normalize_unit, to_number


@dataclass(frozen=True)
class Implementation:
    id: str
    version: str
    description: str
    input_keys: tuple
    constant_keys: tuple
    optional_constants: tuple
    func: Callable[[dict, dict], float]


@dataclass
class CalculationResult:
    ok: bool
    value: float | None = None
    unit: str = ""
    implementation: str = ""
    implementation_version: str = ""
    inputs: dict = field(default_factory=dict)
    constants: dict = field(default_factory=dict)
    missing_inputs: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    formula_text: str = ""

    def to_dict(self) -> dict:
        return {
            "ok": self.ok, "value": self.value, "unit": self.unit,
            "implementation": self.implementation,
            "implementation_version": self.implementation_version,
            "inputs": self.inputs, "constants": self.constants,
            "missing_inputs": self.missing_inputs, "errors": self.errors,
            "steps": self.steps, "formula_text": self.formula_text,
        }


def _power_law(inputs: dict, constants: dict) -> float:
    """y = coefficient × (input_scale × x) ^ exponent, optionally not below `floor`."""
    (x,) = inputs.values()
    if x <= 0:
        raise ValueError("input must be greater than zero")
    scale = constants.get("input_scale", 1.0)
    y = constants["coefficient"] * (scale * x) ** constants["exponent"]
    if constants.get("floor") is not None:
        y = max(y, constants["floor"])
    return y


def _fixed_minimum(inputs: dict, constants: dict) -> float:
    """A fixed minimum value (no inputs); kept as an implementation for uniform audit trails."""
    return constants["value"]


def _intake_increment_cap(inputs: dict, constants: dict) -> float:
    """y = base when x <= threshold, otherwise x + increment, never above cap.

    Textile TDS (G.S.R. 978(E), note 7): 2100 mg/l, or intake TDS + 1000 mg/l when the
    intake is above 1100 mg/l, at most 3100 mg/l.
    """
    (x,) = inputs.values()
    if x < 0:
        raise ValueError("input must not be negative")
    if x <= constants["threshold"]:
        return constants["base"]
    return min(x + constants["increment"], constants["cap"])


REGISTRY: dict[str, Implementation] = {
    "power_law_v1": Implementation(
        id="power_law_v1", version="1",
        description="coefficient × (input_scale × x)^exponent, optional floor (single input)",
        input_keys=("x",), constant_keys=("coefficient", "exponent"),
        optional_constants=("input_scale", "floor"), func=_power_law),
    "fixed_minimum_v1": Implementation(
        id="fixed_minimum_v1", version="1",
        description="fixed minimum requirement",
        input_keys=(), constant_keys=("value",), optional_constants=(), func=_fixed_minimum),
    "intake_increment_cap_v1": Implementation(
        id="intake_increment_cap_v1", version="1",
        description="base when x <= threshold, else x + increment, at most cap (single input)",
        input_keys=("x",), constant_keys=("base", "threshold", "increment", "cap"),
        optional_constants=(), func=_intake_increment_cap),
}


def validate_calculation(spec: dict, attribute_defs: dict | None = None) -> list[str]:
    errors: list[str] = []
    if not isinstance(spec, dict):
        return ["calculation must be a mapping"]
    impl = REGISTRY.get(str(spec.get("implementation") or ""))
    if impl is None:
        return [f"calculation implementation '{spec.get('implementation')}' is not an approved "
                f"implementation ({sorted(REGISTRY)})"]
    for bad in ("formula", "expression", "python", "sql", "eval", "code"):
        if bad in spec:
            errors.append(f"calculation must not contain '{bad}' (only approved implementations run)")
    inputs = spec.get("inputs") or []
    if len(inputs) != len(impl.input_keys):
        errors.append(f"{impl.id} needs {len(impl.input_keys)} input(s), got {len(inputs)}")
    for i, inp in enumerate(inputs):
        if not isinstance(inp, dict) or not inp.get("attribute"):
            errors.append(f"input {i}: needs 'attribute'")
            continue
        definition = (attribute_defs or {}).get(inp["attribute"])
        if attribute_defs is not None and definition is None:
            errors.append(f"input {i}: attribute '{inp['attribute']}' is not defined")
        elif definition:
            if definition.get("data_type") != "number":
                errors.append(f"input {i}: attribute '{inp['attribute']}' must be numeric")
            if inp.get("unit") and definition.get("unit") and \
                    normalize_unit(inp["unit"]) != normalize_unit(definition["unit"]):
                errors.append(f"input {i}: unit '{inp['unit']}' differs from attribute unit "
                              f"'{definition['unit']}'")
    constants = spec.get("constants") or {}
    for key in impl.constant_keys:
        if key not in constants:
            errors.append(f"{impl.id}: constant '{key}' is required")
    for key, value in constants.items():
        if key not in impl.constant_keys + impl.optional_constants:
            errors.append(f"{impl.id}: unknown constant '{key}'")
            continue
        try:
            to_number(value)
        except ValueError as exc:
            errors.append(f"constant '{key}': {exc}")
    rounding = spec.get("rounding") or {}
    if rounding and str(rounding.get("mode", "round")) not in ("round", "ceil", "floor"):
        errors.append("rounding.mode must be round, ceil or floor")
    if not spec.get("output_unit"):
        errors.append("calculation needs 'output_unit'")
    return errors


def _round(value: float, rounding: dict) -> float:
    if not rounding:
        return value
    decimals = int(rounding.get("decimals", 0))
    mode = str(rounding.get("mode", "round"))
    factor = 10 ** decimals
    if mode == "ceil":
        return math.ceil(value * factor - 1e-9) / factor
    if mode == "floor":
        return math.floor(value * factor + 1e-9) / factor
    return round(value, decimals)


def run_calculation(spec: dict, attributes: dict) -> CalculationResult:
    """Run an approved implementation with inputs taken from attribute values."""
    impl = REGISTRY.get(str((spec or {}).get("implementation") or ""))
    result = CalculationResult(ok=False, unit=str((spec or {}).get("output_unit") or ""),
                               formula_text=str((spec or {}).get("formula_text") or ""))
    if impl is None:
        result.errors.append(f"implementation '{(spec or {}).get('implementation')}' is not approved")
        return result
    result.implementation, result.implementation_version = impl.id, impl.version
    errors = validate_calculation(spec)
    if errors:
        result.errors.extend(errors)
        return result
    constants = {k: float(to_number(v)) for k, v in (spec.get("constants") or {}).items()}
    result.constants = constants
    values = {}
    for impl_key, inp in zip(impl.input_keys, spec.get("inputs") or []):
        attr = inp["attribute"]
        try:
            value = to_number(attributes.get(attr))
        except ValueError as exc:
            result.errors.append(f"{attr}: {exc}")
            continue
        if value is None:
            result.missing_inputs.append(attr)
            continue
        values[impl_key] = value
        result.inputs[attr] = {"value": value, "unit": inp.get("unit", ""), "symbol": inp.get("key", attr)}
    if result.missing_inputs or result.errors:
        return result
    try:
        raw = impl.func(values, constants)
    except (ValueError, ArithmeticError) as exc:
        result.errors.append(str(exc))
        return result
    rounded = _round(raw, spec.get("rounding") or {})
    result.steps = [f"raw result {raw:.6g} {result.unit}",
                    f"rounded ({(spec.get('rounding') or {}).get('mode', 'none')}) → {rounded:g} {result.unit}"]
    result.value = rounded
    result.ok = True
    return result
