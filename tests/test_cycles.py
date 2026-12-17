"""Tests for Backend/cycles.py against shared fixtures/cycles.json."""

import json
import os
import sys
import unittest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(BACKEND_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from cycles import cycle_for, due_date_for, effective_billing_rule, statement_id_for


class TestCycles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture_path = os.path.join(REPO_ROOT, "fixtures", "cycles.json")
        with open(fixture_path, "r", encoding="utf-8") as f:
            cls.fixtures = json.load(f)

    def test_cycle_cases(self):
        for case in self.fixtures["cycleCases"]:
            with self.subTest(case=case["name"]):
                result = cycle_for(case["txnDate"], case["statementDay"])
                self.assertEqual(result["start"], case["expectedStart"])
                self.assertEqual(result["end"], case["expectedEnd"])

    def test_due_cases(self):
        for case in self.fixtures["dueCases"]:
            with self.subTest(case=case["name"]):
                result = due_date_for(case["cycleEnd"], case["dueRule"])
                self.assertEqual(result, case["expectedDue"])

    def test_effective_billing_rule(self):
        entries = [
            {
                "effectiveFromStatementDate": "2026-01-15",
                "statementDay": 15,
                "dueRule": {"type": "OFFSET_DAYS", "days": 14},
            },
            {
                "effectiveFromStatementDate": "2026-10-20",
                "statementDay": 20,
                "dueRule": {"type": "FIXED_DAY", "day": 5},
            },
        ]
        self.assertEqual(effective_billing_rule(entries, "2026-09-15")["statementDay"], 15)
        self.assertEqual(effective_billing_rule(entries, "2026-10-20")["statementDay"], 20)
        self.assertEqual(effective_billing_rule(entries, "2026-11-20")["statementDay"], 20)

    def test_statement_id(self):
        self.assertEqual(statement_id_for("card123", "2026-11-15"), "card123_2026-11")


if __name__ == "__main__":
    unittest.main()
