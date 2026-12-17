"""Unit tests for Backend/scripts/reconcile_mac_sms.py cleanup & dedup logic."""

import os
import sys
import unittest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(BACKEND_DIR, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import reconcile_mac_sms as rec  # noqa: E402


class TestReconcileMacSms(unittest.TestCase):
    def test_extract_amount_and_refno(self):
        body = "Spent Rs.1,250.50 on HDFC Card 6484 at SWIGGY. Ref No 123456789012."
        self.assertEqual(rec._extract_amount(body), 1250.50)
        self.assertEqual(rec._extract_refno(body), "123456789012")

    def test_non_txn_patterns(self):
        self.assertIsNotNone(rec.NON_TXN_PATTERNS.search("Your OTP for Rs.500 is 123456"))
        self.assertIsNotNone(rec.NON_TXN_PATTERNS.search("Your statement is generated. Total due Rs.5000"))
        self.assertIsNotNone(rec.NON_TXN_PATTERNS.search("Access Loan of INR 1,15,000.00 by providing consent here"))
        self.assertIsNotNone(rec.NON_TXN_PATTERNS.search("New Bill Alert: Your AxisBankCC Bill of Rs.34944.13 is due"))
        self.assertIsNotNone(rec.NON_TXN_PATTERNS.search("SmartPay Scheduled: Rs. 990.74 will auto-debit"))
        self.assertFalse(rec.is_bank_sender("HDFCBK-P"))
        self.assertTrue(rec.is_bank_sender("HDFCBK-T"))
        self.assertIsNone(rec.NON_TXN_PATTERNS.search("Debited INR 450.00 at Zomato via UPI"))

    def test_is_duplicate_txn(self):
        existing = [
            {
                "docId": "2026-12-10T14:30:00",
                "epoch": rec._parse_iso_epoch("2026-12-10T14:30:00"),
                "amount": 273.0,
                "refNo": "ABC123456",
            }
        ]
        # Match by refNo
        self.assertIsNotNone(
            rec.is_duplicate_txn(0.0, 999.0, "ABC123456", existing)
        )
        # Match by amount + within 5 minutes
        t_plus_2m = rec._parse_iso_epoch("2026-12-10T14:32:00")
        self.assertIsNotNone(
            rec.is_duplicate_txn(t_plus_2m, 273.0, None, existing)
        )
        # Different time (1 hour later) -> not duplicate
        t_plus_1h = rec._parse_iso_epoch("2026-12-10T15:30:00")
        self.assertIsNone(
            rec.is_duplicate_txn(t_plus_1h, 273.0, None, existing)
        )


if __name__ == "__main__":
    unittest.main()

