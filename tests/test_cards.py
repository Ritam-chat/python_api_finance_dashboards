"""Unit tests for Backend/cards.py statement metrics and route validation."""

import os
import sys
import unittest
from datetime import date

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import cards  # noqa: E402
import app as flask_app  # noqa: E402


class TestCardsHelpers(unittest.TestCase):
    def test_validate_due_rule(self):
        rule, err = cards._validate_due_rule(None)
        self.assertIsNone(err)
        self.assertEqual(rule, {"type": "OFFSET_DAYS", "days": 14})

        rule, err = cards._validate_due_rule({"type": "FIXED_DAY", "day": 5})
        self.assertIsNone(err)
        self.assertEqual(rule, {"type": "FIXED_DAY", "day": 5})

        _, err = cards._validate_due_rule({"type": "FIXED_DAY", "day": 35})
        self.assertIsNotNone(err)

        _, err = cards._validate_due_rule({"type": "UNKNOWN"})
        self.assertIsNotNone(err)

    def test_compute_statement_metrics_open_and_paid(self):
        card = {"cutoffShiftDays": 0}
        txns = [
            {"_docId": "2026-11-01T10:00:00", "amount": "1200", "type": "Debit", "to_from": "Amazon"},
            {"_docId": "2026-11-15T20:00:00", "amount": "800", "type": "Debit", "to_from": "Swiggy"},
            {"_docId": "2026-11-16T09:00:00", "amount": "500", "type": "Debit", "to_from": "NextCycle"},
            {"_docId": "2026-11-20T12:00:00", "amount": "2000", "type": "Credit", "tags": ["CC Repayment"], "to_from": "BillPay"},
        ]

        # Open cycle on 2026-11-10
        computed, status, boundary = cards.compute_statement_metrics(
            card, txns, "2026-10-16", "2026-11-15", "2026-11-29", as_of=date(2026, 11, 10)
        )
        self.assertEqual(status, "OPEN")
        self.assertEqual(computed["spend"], 2000.0)
        self.assertEqual(computed["txnCount"], 2)
        self.assertEqual(len(boundary), 2)  # 2026-11-15 and 2026-11-16 are within 2 days of 2026-11-15

        # Closed cycle after payment on 2026-11-25
        computed2, status2, _ = cards.compute_statement_metrics(
            card, txns, "2026-10-16", "2026-11-15", "2026-11-29", as_of=date(2026, 11, 25)
        )
        self.assertEqual(status2, "PAID")
        self.assertEqual(computed2["spend"], 2000.0)

    def test_post_cards_validation(self):
        client = flask_app.app.test_client()
        res = client.post("/cards", json={"bankName": "AXIS", "accountDigits": "12", "statementDay": 15})
        self.assertEqual(res.status_code, 400)

        res2 = client.post("/cards", json={"bankName": "AXIS", "accountDigits": "1234", "statementDay": 40})
        self.assertEqual(res2.status_code, 400)


if __name__ == "__main__":
    unittest.main()
