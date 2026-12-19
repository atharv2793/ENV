import unittest
from datetime import date

from regulatory.calculations import run_calculation, validate_calculation
from regulatory.conditions import FALSE, TRUE, UNKNOWN, describe, evaluate, validate_condition

DEFS = {
    "d": {"data_type": "date"},
    "n": {"data_type": "number", "unit": "%"},
    "c": {"data_type": "category", "options": ["a", "b", "c"]},
    "b": {"data_type": "boolean"},
    "m": {"data_type": "multi_category"},
}


def leaf(**kw):
    return evaluate(kw, ATTRS, DEFS).result


ATTRS = {"d": "2015-01-01", "n": 0.25, "c": "B", "b": False, "m": ["x", "y"]}


class OperatorTests(unittest.TestCase):
    def test_comparisons(self):
        self.assertEqual(leaf(attribute="n", op="EQ", value=0.25), TRUE)
        self.assertEqual(leaf(attribute="n", op="NE", value=0.25), FALSE)
        self.assertEqual(leaf(attribute="n", op="GT", value=0.25), FALSE)
        self.assertEqual(leaf(attribute="n", op="GTE", value=0.25), TRUE)
        self.assertEqual(leaf(attribute="n", op="LT", value=0.25), FALSE)
        self.assertEqual(leaf(attribute="n", op="LTE", value=0.25), TRUE)

    def test_sets_case_insensitive(self):
        self.assertEqual(leaf(attribute="c", op="IN", values=["a", "b"]), TRUE)
        self.assertEqual(leaf(attribute="c", op="NOT_IN", values=["a", "b"]), FALSE)
        self.assertEqual(leaf(attribute="m", op="IN", values=["y", "z"]), TRUE)

    def test_between_inclusivity(self):
        self.assertEqual(leaf(attribute="n", op="BETWEEN", min=0.25, max=0.5), TRUE)
        self.assertEqual(leaf(attribute="n", op="BETWEEN", min=0.25, max=0.5, min_inclusive=False), FALSE)

    def test_dates(self):
        self.assertEqual(leaf(attribute="d", op="BEFORE", value="2015-01-01"), FALSE)
        self.assertEqual(leaf(attribute="d", op="ON_OR_AFTER", value="2015-01-01"), TRUE)
        self.assertEqual(leaf(attribute="d", op="AFTER", value="2015-01-01"), FALSE)
        self.assertEqual(evaluate({"attribute": "d", "op": "BEFORE", "value": date(2016, 1, 1)},
                                  {"d": date(2015, 6, 1)}, DEFS).result, TRUE)

    def test_booleans(self):
        self.assertEqual(leaf(attribute="b", op="IS_FALSE"), TRUE)
        self.assertEqual(leaf(attribute="b", op="IS_TRUE"), FALSE)
        self.assertEqual(leaf(attribute="b", op="EQ", value=False), TRUE)

    def test_missing_is_unknown(self):
        out = evaluate({"attribute": "zz", "op": "EQ", "value": 1}, {}, {})
        self.assertEqual(out.result, UNKNOWN)
        self.assertEqual(out.missing, ["zz"])

    def test_unit_mismatch_is_unknown(self):
        out = evaluate({"attribute": "n", "op": "LT", "value": 1, "unit": "mg/L"}, ATTRS, DEFS)
        self.assertEqual(out.result, UNKNOWN)

    def test_three_valued_groups(self):
        t = {"attribute": "n", "op": "EQ", "value": 0.25}
        f = {"attribute": "n", "op": "EQ", "value": 9}
        u = {"attribute": "missing", "op": "EQ", "value": 1}
        self.assertEqual(evaluate({"all": [t, u]}, ATTRS, DEFS).result, UNKNOWN)
        self.assertEqual(evaluate({"all": [f, u]}, ATTRS, DEFS).result, FALSE)
        self.assertEqual(evaluate({"any": [t, u]}, ATTRS, DEFS).result, TRUE)
        self.assertEqual(evaluate({"any": [f, u]}, ATTRS, DEFS).result, UNKNOWN)
        self.assertEqual(evaluate({"not": f}, ATTRS, DEFS).result, TRUE)
        self.assertEqual(evaluate({"all": [t, {"any": [f, {"not": u}]}]}, ATTRS, DEFS).result, UNKNOWN)
        self.assertEqual(evaluate({}, ATTRS, DEFS).result, TRUE)

    def test_describe(self):
        text = describe({"all": [{"attribute": "a", "op": "GTE", "value": 1},
                                 {"any": [{"attribute": "b", "op": "IS_TRUE"},
                                          {"attribute": "c", "op": "IN", "values": [1, 2]}]}]})
        self.assertIn("AND", text)
        self.assertIn("OR", text)


class ValidationTests(unittest.TestCase):
    def test_rejects_code_like_keys(self):
        errors = validate_condition({"attribute": "n", "op": "EQ", "value": 1, "python": "__import__('os')"}, DEFS)
        self.assertTrue(any("unknown keys" in e for e in errors))

    def test_rejects_unknown_operator_and_attribute(self):
        self.assertTrue(validate_condition({"attribute": "n", "op": "LIKE", "value": 1}, DEFS))
        self.assertTrue(validate_condition({"attribute": "nope", "op": "EQ", "value": 1}, DEFS))

    def test_rejects_bad_option_and_between(self):
        self.assertTrue(validate_condition({"attribute": "c", "op": "EQ", "value": "zzz"}, DEFS))
        self.assertTrue(validate_condition({"attribute": "n", "op": "BETWEEN", "min": 2, "max": 1}, DEFS))

    def test_valid_tree(self):
        tree = {"all": [{"attribute": "d", "op": "BEFORE", "value": "2014-08-25"},
                        {"any": [{"attribute": "c", "op": "IN", "values": ["a"]},
                                 {"attribute": "b", "op": "IS_TRUE"}]}]}
        self.assertEqual(validate_condition(tree, DEFS), [])


class CalculationTests(unittest.TestCase):
    SPEC = {"implementation": "power_law_v1",
            "inputs": [{"key": "Q", "attribute": "q", "unit": "kg/h"}],
            "constants": {"coefficient": 14, "exponent": 0.3, "floor": 30},
            "output_unit": "m", "rounding": {"mode": "ceil", "decimals": 1}}

    def test_power_law_with_floor(self):
        small = run_calculation(self.SPEC, {"q": 2})
        self.assertTrue(small.ok)
        self.assertEqual(small.value, 30.0)
        big = run_calculation(self.SPEC, {"q": 100})
        self.assertAlmostEqual(big.value, 55.8, places=1)   # 14 * 100^0.3 = 55.73 -> ceil 55.8

    def test_missing_input(self):
        res = run_calculation(self.SPEC, {})
        self.assertFalse(res.ok)
        self.assertEqual(res.missing_inputs, ["q"])

    def test_formula_strings_never_executed(self):
        bad = dict(self.SPEC, formula="__import__('os').system('x')")
        self.assertTrue(any("must not contain" in e for e in validate_calculation(bad)))
        self.assertFalse(run_calculation(bad, {"q": 2}).ok)
        unknown = dict(self.SPEC, implementation="eval")
        self.assertFalse(run_calculation(unknown, {"q": 2}).ok)



class IterLeavesTests(unittest.TestCase):
    def test_empty_condition_has_no_leaves(self):
        from regulatory.conditions import iter_leaves
        self.assertEqual(list(iter_leaves({})), [])
        self.assertEqual(list(iter_leaves({"all": []})), [])
        self.assertEqual(len(list(iter_leaves({"all": [{"attribute": "a", "op": "EQ", "value": 1}]}))), 1)

if __name__ == "__main__":
    unittest.main()
