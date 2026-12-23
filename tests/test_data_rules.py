import unittest

from common.state_rules import DATA_RULES_FILE, load_data_rules, load_state, rules_from_dict
from das_simulator.das_engine import DasEngine


class DataRulesTests(unittest.TestCase):
    """One universal data-rules file (no state / board / country)."""

    def test_universal_rules(self):
        r = load_data_rules("Europe/London")
        self.assertTrue(DATA_RULES_FILE.exists())
        self.assertEqual((r.block_minutes, r.block_min_valid_count, r.block_grace_minutes), (15, 12, 2))
        self.assertEqual(r.minute_min_valid_fraction, 0.75)
        self.assertEqual((r.valid_code, r.fault_code), ("U", "F"))
        self.assertEqual(r.timezone, "Europe/London")             # the site's timezone
        self.assertFalse(hasattr(r, "o2_fault_limit"))

    def test_old_state_value_is_ignored(self):
        self.assertEqual(load_state("CPCB_MPCB", "Asia/Kolkata"), load_data_rules("Asia/Kolkata"))

    def test_flag_codes_must_match_the_database(self):
        raw = {"flags": {"valid": "OK", "calibration_span": "C", "calibration_zero": "Z", "maintenance": "M",
                         "drift": "D", "fault": "F"}, "block": {"minutes": 15}}
        with self.assertRaises(ValueError):
            rules_from_dict(raw)
        raw["flags"]["valid"] = "U"
        raw["block"]["minutes"] = 7
        with self.assertRaises(ValueError):
            rules_from_dict(raw)


class SimulatorPassesValuesOnTests(unittest.TestCase):
    """The DAS simulator sends the analyser value as it is (no O2 normalisation)."""

    def test_value_is_not_changed(self):
        from types import SimpleNamespace
        s = DasEngine._condition(SimpleNamespace(value=42.0, hint="U"))
        self.assertEqual((s.value, s.status), (42.0, "U"))
        s = DasEngine._condition(SimpleNamespace(value=80.0, hint="C"))
        self.assertEqual((s.value, s.status), (80.0, "C"))
        s = DasEngine._condition(SimpleNamespace(value=None, hint="U"))
        self.assertEqual((s.value, s.status), (None, "F"))


if __name__ == "__main__":
    unittest.main()
