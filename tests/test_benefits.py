"""Golden tests for Backend/benefits/engine.py and profile loader."""

import os
import sys
import unittest
from datetime import date

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from benefits.engine import evaluate_card_benefits  # noqa: E402
from benefits.profiles import load_profile_for_card  # noqa: E402


class TestBenefitsEngine(unittest.TestCase):
    def setUp(self):
        self.card = {
            "cardId": "card-test-1",
            "bankName": "AXIS",
            "accountDigits": "2981",
            "catalogId": "axis--ace",
            "benefitProfileId": "axis--ace--v1-draft",
            "annualFee": 499,
            "cutoffShiftDays": 0,
            "billing": [
                {
                    "effectiveFromStatementDate": "2026-01-15",
                    "statementDay": 15,
                    "dueRule": {"type": "OFFSET_DAYS", "days": 14},
                }
            ],
        }
        self.profile = load_profile_for_card(self.card)
        self.assertIsNotNone(self.profile)

    def test_statement_cycle_percent_cap_and_exclusion(self):
        txns = [
            # In current cycle (2026-10-16 to 2026-11-15):
            # 1) Bills 5% capped at 500 -> 12000 * 5% = 600, capped at 500
            {
                "_docId": "2026-11-01T10:00:00",
                "amount": "12000",
                "type": "Debit",
                "to_from": "BESCOM",
                "category": "Bills & Utilities",
            },
            # 2) Fuel excluded -> 0
            {
                "_docId": "2026-11-05T10:00:00",
                "amount": "2000",
                "type": "Debit",
                "to_from": "HPCL",
                "category": "Fuel",
            },
            # 3) Swiggy 4% -> 1000 * 4% = 40 (split uses gross 1000, not myShare 500)
            {
                "_docId": "2026-11-10T10:00:00",
                "amount": "1000",
                "type": "Debit",
                "to_from": "Swiggy",
                "category": "Food & Dining",
                "split": {"enabled": True, "myShare": 500},
            },
            # 4) Next cycle (2026-11-16) -> NOT in 2026-11-15 cycle
            {
                "_docId": "2026-11-16T10:00:00",
                "amount": "1000",
                "type": "Debit",
                "to_from": "BESCOM",
                "category": "Bills & Utilities",
            },
        ]

        res = evaluate_card_benefits(self.card, self.profile, txns, as_of=date(2026, 11, 14))
        cur = res["currentCycle"]
        self.assertEqual(cur["cycleStart"], "2026-10-16")
        self.assertEqual(cur["cycleEnd"], "2026-11-15")
        self.assertEqual(cur["spend"], 15000.0)
        self.assertEqual(cur["eligibleSpend"], 13000.0)
        self.assertEqual(cur["estimatedRewardInr"], 540.0)  # 500 capped + 0 fuel + 40 swiggy

    def test_per_spend_floor_and_shared_cap(self):
        profile = {
            "profileId": "custom-points",
            "status": "approved",
            "reward": {"unit": "points", "pointValueInr": 0.25},
            "earnRules": [
                {
                    "id": "r1",
                    "label": "Shopping",
                    "priority": 10,
                    "match": {"categories": ["Shopping"]},
                    "earn": {"kind": "per_spend", "points": 4, "per": 100},
                    "cap": {"amount": 25, "unit": "inr_reward", "period": "CYCLE", "group": "shared"},
                    "rounding": "floor",
                },
                {
                    "id": "r2",
                    "label": "Dining",
                    "priority": 20,
                    "match": {"categories": ["Food & Dining"]},
                    "earn": {"kind": "per_spend", "points": 4, "per": 100},
                    "cap": {"amount": 25, "unit": "inr_reward", "period": "CYCLE", "group": "shared"},
                    "rounding": "floor",
                },
            ],
            "exclusions": [],
        }
        txns = [
            # floor(1599 / 100) = 15 * 4 * 0.25 = 15.0 INR
            {"_docId": "2026-11-02T10:00:00", "amount": "1599", "type": "Debit", "to_from": "Amazon"},
            # floor(2000 / 100) = 20 * 4 * 0.25 = 20.0 INR -> shared cap 25 allows only 10.0
            {"_docId": "2026-11-03T10:00:00", "amount": "2000", "type": "Debit", "to_from": "Zomato"},
        ]
        res = evaluate_card_benefits(self.card, profile, txns, as_of=date(2026, 11, 10))
        self.assertEqual(res["currentCycle"]["estimatedRewardInr"], 25.0)
        self.assertEqual(res["currentCycle"]["ledger"][1]["cappedBy"], "shared")

    def test_refund_reverses_reward_and_idempotency(self):
        txns = [
            {
                "_docId": "2026-11-05T10:00:00",
                "amount": "1000",
                "type": "Debit",
                "to_from": "Swiggy",
                "refNo": "REF123",
            },
            {
                "_docId": "2026-11-07T10:00:00",
                "amount": "1000",
                "type": "Credit",
                "to_from": "Swiggy",
                "refNo": "REF123",
            },
        ]
        res1 = evaluate_card_benefits(self.card, self.profile, txns, as_of=date(2026, 11, 10))
        res2 = evaluate_card_benefits(self.card, self.profile, txns, as_of=date(2026, 11, 10))
        self.assertEqual(res1["currentCycle"]["estimatedRewardInr"], 0.0)
        self.assertEqual(res1["inputsHash"], res2["inputsHash"])


if __name__ == "__main__":
    unittest.main()
