"""One-off idempotent migration from Settings.configuredBanks[] to /{user}/Cards/items/{cardId}.

Usage:
  python Backend/scripts/migrate_cards.py --dry-run
  python Backend/scripts/migrate_cards.py --user Ritam
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import fb_manager  # noqa: E402


def build_migrated_card(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a legacy configuredBanks Credit Card entry into a Cards document."""
    card_id = str(entry.get("id") or f"{entry.get('bankName', 'CARD')}_{entry.get('accountDigits', '')}").strip()
    statement_day = int(entry.get("statementDay") or entry.get("billingDay") or 1)
    statement_day = max(1, min(31, statement_day))

    due_day = entry.get("dueDay")
    if due_day is not None and str(due_day).strip() != "":
        due_rule: Dict[str, Any] = {"type": "FIXED_DAY", "day": max(1, min(31, int(due_day)))}
    else:
        due_rule = {"type": "OFFSET_DAYS", "days": 14}

    return {
        "cardId": card_id,
        "legacyConfiguredBankId": entry.get("id"),
        "bankName": str(entry.get("bankName", "")).strip().upper(),
        "accountDigits": str(entry.get("accountDigits", "")).strip(),
        "catalogId": None,
        "productName": "",
        "variant": "",
        "network": "",
        "nickname": entry.get("nickname") or str(entry.get("bankName", "")).strip(),
        "creditLimit": None,
        "anniversaryDate": None,
        "cutoffShiftDays": 0,
        "billing": [
            {
                "effectiveFromStatementDate": "2020-01-01",
                "statementDay": statement_day,
                "dueRule": due_rule,
            }
        ],
        "status": "active",
        "replacedByCardId": None,
        "needsCompletion": True,
        "createdAt": datetime.now(timezone.utc).isoformat(),
    }


def migrate_user_cards(user: str, dry_run: bool = True) -> List[Dict[str, Any]]:
    settings = fb_manager.get_settings(user)
    configured = settings.get("configuredBanks", [])
    cc_entries = [b for b in configured if b.get("accountType") == "Credit Card"]

    db = fb_manager.get_db()
    existing_ids = set()
    existing_legacy_ids = set()
    if db is not None:
        cards_coll = db.collection(user).document("Cards").collection("items")
        for doc in cards_coll.stream():
            if doc.exists:
                data = doc.to_dict() or {}
                existing_ids.add(doc.id)
                if data.get("legacyConfiguredBankId"):
                    existing_legacy_ids.add(data["legacyConfiguredBankId"])

    planned: List[Dict[str, Any]] = []
    for entry in cc_entries:
        card_doc = build_migrated_card(entry)
        cid = card_doc["cardId"]
        legacy_id = card_doc["legacyConfiguredBankId"]
        if cid in existing_ids or (legacy_id and legacy_id in existing_legacy_ids):
            print(f"[SKIP] Already migrated: {card_doc['bankName']} ••{card_doc['accountDigits']} ({cid})")
            continue
        planned.append(card_doc)
        if dry_run:
            print(f"[DRY-RUN] Would create /{user}/Cards/items/{cid}:")
            print(json.dumps(card_doc, indent=2))
        else:
            if db is None:
                raise RuntimeError("Firebase DB is not initialized; cannot write.")
            db.collection(user).document("Cards").collection("items").document(cid).set(card_doc)
            print(f"[CREATED] /{user}/Cards/items/{cid}")

    return planned


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate configuredBanks Credit Cards to Cards collection.")
    parser.add_argument("--user", default="Ritam", help="Target user collection (default: Ritam)")
    parser.add_argument("--dry-run", action="store_true", help="Print planned docs without writing to Firestore")
    args = parser.parse_args()
    planned = migrate_user_cards(args.user, dry_run=args.dry_run)
    print(f"Total planned/migrated: {len(planned)}")


if __name__ == "__main__":
    main()
