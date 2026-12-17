"""Card catalog, user cards, and statement lifecycle routes."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from flask import request, send_from_directory
from flask_restful import Api, Resource

import cycles
import fb_manager

IST = timezone(timedelta(hours=5, minutes=30))
LAST4_RE = re.compile(r"^\d{4}$")
KNOWLEDGE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "knowledge")

ISSUER_TO_BANK_NAME = {
    "IDFC FIRST": "IDFC",
    "YES BANK": "YES BANK",
    "AXIS": "AXIS",
    "HDFC": "HDFC",
    "HSBC": "HSBC",
}

ISSUER_DEFAULT_SENDERS = {
    "AXIS": ["AXISBK"],
    "HDFC": ["HDFCBK"],
    "IDFC": ["IDFCFB"],
    "HSBC": ["HSBCIN"],
    "YES BANK": ["YESBNK"],
}


def _parse_fee_inr(raw: Any) -> Optional[float]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    cleaned = re.sub(r"[^\d.]", "", str(raw))
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def load_local_catalog() -> List[Dict[str, Any]]:
    seed_path = os.path.join(KNOWLEDGE_DIR, "cards_seed.json")
    if not os.path.exists(seed_path):
        return []
    try:
        with open(seed_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []

    items: List[Dict[str, Any]] = []
    for raw in data.get("cards", []):
        issuer = str(raw.get("issuer") or "").strip().upper()
        bank_name = ISSUER_TO_BANK_NAME.get(issuer, issuer)
        catalog_id = raw.get("catalogId") or ""
        variants = raw.get("variants") or []
        first_variant = variants[0] if variants else {}
        items.append(
            {
                "catalogId": catalog_id,
                "issuer": issuer,
                "bankName": bank_name,
                "product": raw.get("product") or "",
                "variant": first_variant.get("label") or "",
                "variants": variants,
                "tier": raw.get("tier") or "low",
                "network": raw.get("network") or "",
                "annualFee": _parse_fee_inr(raw.get("standardAnnualFee")),
                "joiningFee": _parse_fee_inr(raw.get("standardJoiningFee")),
                "standardAnnualFee": raw.get("standardAnnualFee"),
                "standardJoiningFee": raw.get("standardJoiningFee"),
                "feeWaiverCondition": raw.get("feeWaiverCondition"),
                "feeNote": raw.get("feeNote"),
                "lifetimeFreePermanent": bool(raw.get("lifetimeFreePermanent", False)),
                "feeEditableByUser": bool(raw.get("feeEditableByUser", True)),
                "smsSenderIds": ISSUER_DEFAULT_SENDERS.get(bank_name, []),
                "benefitProfileId": f"{catalog_id}--v1-draft" if catalog_id else None,
                "imageUrl": raw.get("imageUrl"),
                "detailUrl": raw.get("detailUrl"),
                "rulesStatus": raw.get("rulesStatus") or "draft_normalized",
                "notes": raw.get("notes"),
                "status": "active",
            }
        )
    return items


def _get_user() -> str:
    return (request.headers.get("user") or request.headers.get("Username") or "Ritam").strip() or "Ritam"


def _cards_collection(db: Any, user: str):
    return db.collection(user).document("Cards").collection("items")


def _statements_collection(db: Any, user: str):
    return db.collection(user).document("Statements").collection("items")


def _parse_amount(raw: Any) -> float:
    try:
        return float(str(raw).replace(",", "").strip())
    except (ValueError, TypeError):
        return 0.0


def _is_repayment(txn: Dict[str, Any]) -> bool:
    tags = txn.get("tags") or []
    mode = str(txn.get("mode") or "").lower()
    if "CC Repayment" in tags or "Ignore" in tags or mode == "repayment":
        return True
    return False


def _validate_due_rule(due_rule: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if due_rule is None:
        return dict(cycles.DEFAULT_DUE_RULE), None
    if not isinstance(due_rule, dict):
        return None, "dueRule must be an object"
    rtype = due_rule.get("type")
    if rtype == "OFFSET_DAYS":
        try:
            days = int(due_rule.get("days"))
        except (TypeError, ValueError):
            return None, "dueRule.days must be an integer"
        if days < 1 or days > 60:
            return None, "dueRule.days must be between 1 and 60"
        return {"type": "OFFSET_DAYS", "days": days}, None
    if rtype == "FIXED_DAY":
        try:
            day = int(due_rule.get("day"))
        except (TypeError, ValueError):
            return None, "dueRule.day must be an integer"
        if day < 1 or day > 31:
            return None, "dueRule.day must be between 1 and 31"
        return {"type": "FIXED_DAY", "day": day}, None
    return None, "dueRule.type must be OFFSET_DAYS or FIXED_DAY"


def _sync_configured_bank(user: str, card: Dict[str, Any], remove: bool = False) -> bool:
    """Keep Settings.configuredBanks synchronized with Cards for SMS ingestion routing."""
    settings = fb_manager.get_settings(user) or {}
    configured: List[Dict[str, Any]] = list(settings.get("configuredBanks") or [])
    card_id = card["cardId"]
    legacy_id = card.get("legacyConfiguredBankId")
    latest_rule = cycles.effective_billing_rule(
        card.get("billing") or [], datetime.now(IST).date().isoformat()
    )
    statement_day = latest_rule.get("statementDay") if latest_rule else 1

    match_idx = None
    for idx, entry in enumerate(configured):
        if entry.get("id") in (card_id, legacy_id):
            match_idx = idx
            break
        if (
            entry.get("accountType") == "Credit Card"
            and str(entry.get("bankName", "")).strip().upper() == card["bankName"]
            and str(entry.get("accountDigits", "")).strip() == card["accountDigits"]
        ):
            match_idx = idx
            break

    if remove or card.get("status") == "inactive":
        if match_idx is not None:
            configured.pop(match_idx)
            return fb_manager.update_settings(user, {"configuredBanks": configured})
        return True

    new_entry: Dict[str, Any] = {
        "id": (configured[match_idx].get("id") if match_idx is not None else None) or card_id,
        "bankName": card["bankName"],
        "accountDigits": card["accountDigits"],
        "accountType": "Credit Card",
        "nickname": card.get("nickname") or card.get("productName") or card["bankName"],
        "statementDay": statement_day,
    }
    if card.get("senderIds"):
        new_entry["senderIds"] = card["senderIds"]
    elif match_idx is not None and configured[match_idx].get("senderIds"):
        new_entry["senderIds"] = configured[match_idx]["senderIds"]

    if match_idx is not None:
        configured[match_idx] = {**configured[match_idx], **new_entry}
    else:
        configured.append(new_entry)

    return fb_manager.update_settings(user, {"configuredBanks": configured})


_TXN_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_TXN_CACHE_TTL = 300
_TXN_CACHE_EPOCH = 0

_CARDS_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_CARDS_CACHE_TTL = 300


def _local_cache_path(name: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "app_data", name)


def _read_local_cache(name: str) -> Any:
    try:
        p = _local_cache_path(name)
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return None


def _write_local_cache(name: str, data: Any) -> None:
    try:
        p = _local_cache_path(name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


def invalidate_cards_cache(user: str) -> None:
    _CARDS_CACHE.pop(user, None)


def patch_cached_transaction(
    user: str,
    bank_name: str,
    account_digits: str,
    doc_id: str,
    fields: Dict[str, Any],
) -> None:
    """Update a single edited transaction in memory + disk cache without re-reading Firestore."""
    cache_key = f"{user}:{bank_name}:{account_digits}"
    disk_name = f"txns_{user}_{bank_name}_{account_digits}.json".replace(" ", "_")

    disk = _read_local_cache(disk_name)
    if isinstance(disk, list):
        updated = False
        for item in disk:
            if item.get("_docId") == doc_id:
                item.update(fields)
                updated = True
                break
        if updated:
            _write_local_cache(disk_name, disk)
            _TXN_CACHE.pop(cache_key, None)


def prune_cached_transactions(
    user: str,
    bank_name: str,
    account_digits: str,
    window_start: str,
    live_ids: set,
) -> None:
    """Remove deleted transactions >= window_start from memory + disk cache."""
    cache_key = f"{user}:{bank_name}:{account_digits}"
    disk_name = f"txns_{user}_{bank_name}_{account_digits}.json".replace(" ", "_")
    disk = _read_local_cache(disk_name)
    if isinstance(disk, list):
        filtered = [
            item
            for item in disk
            if not item.get("_docId")
            or item["_docId"] < window_start
            or item["_docId"] in live_ids
        ]
        if len(filtered) != len(disk):
            _write_local_cache(disk_name, filtered)
            _TXN_CACHE.pop(cache_key, None)


def _get_user_cards(db: Any, user: str) -> List[Dict[str, Any]]:
    import time as _time
    cached = _CARDS_CACHE.get(user)
    if cached and (_time.time() - cached[0] < _CARDS_CACHE_TTL):
        return cached[1]

    if db is not None:
        try:
            cards: List[Dict[str, Any]] = []
            for doc in _cards_collection(db, user).stream():
                if not doc.exists:
                    continue
                data = doc.to_dict() or {}
                cards.append({"cardId": doc.id, **data})
            _CARDS_CACHE[user] = (_time.time(), cards)
            _write_local_cache(f"cards_{user}.json", cards)
            return cards
        except Exception as e:
            print(f"[WARNING] _get_user_cards fallback ({user}): {e}")

    if cached:
        return cached[1]
    disk = _read_local_cache(f"cards_{user}.json")
    if isinstance(disk, list):
        _CARDS_CACHE[user] = (_time.time(), disk)
        return disk
    return []


class QuotaExceededError(Exception):
    """Raised when Firestore returns 429 and no local cache is available."""


def _fetch_card_transactions(
    db: Any,
    user: str,
    bank_name: str,
    account_digits: str,
    lookback_days: int = 210,
) -> List[Dict[str, Any]]:
    """Scoped incremental read of one card's transactions (never re-reads old history)."""
    import time as _time
    from google.cloud.firestore_v1.field_path import FieldPath

    global _TXN_CACHE_EPOCH
    if fb_manager._CACHE_TIMESTAMP == 0 and _TXN_CACHE_EPOCH != 0:
        _TXN_CACHE.clear()
        _TXN_CACHE_EPOCH = 0

    cache_key = f"{user}:{bank_name}:{account_digits}"
    disk_name = f"txns_{user}_{bank_name}_{account_digits}.json".replace(" ", "_")
    cached = _TXN_CACHE.get(cache_key)
    if cached and (_time.time() - cached[0] < _TXN_CACHE_TTL):
        return cached[1]

    # Reuse fb_manager's 5-minute records cache if available (0 extra Firestore reads)
    if fb_manager._RECORDS_CACHE and (_time.time() - fb_manager._CACHE_TIMESTAMP < fb_manager.CACHE_TTL):
        bank_map = fb_manager._RECORDS_CACHE.get(bank_name) or {}
        docs_map = bank_map.get(account_digits)
        if isinstance(docs_map, dict):
            txns = [{**v, "_docId": k} for k, v in docs_map.items()]
            _TXN_CACHE[cache_key] = (_time.time(), txns)
            _TXN_CACHE_EPOCH = 1
            _write_local_cache(disk_name, txns)
            return txns

    # Load existing disk cache so we only query documents newer than our latest _docId
    disk = _read_local_cache(disk_name)
    existing_by_id: Dict[str, Dict[str, Any]] = {}
    if isinstance(disk, list):
        for item in disk:
            if item.get("_docId"):
                existing_by_id[item["_docId"]] = item

    if db is not None:
        try:
            coll = db.collection(user).document(bank_name).collection(account_digits)
            if existing_by_id:
                from google.cloud.firestore_v1.base_query import FieldFilter
                cutoff_iso = max(existing_by_id.keys())
                # Also catch backfilled/edited docs via updatedAt >= disk_mtime_ms
                disk_p = _local_cache_path(disk_name)
                last_sync_ms = int(os.path.getmtime(disk_p) * 1000) - 60000 if os.path.exists(disk_p) else 0
                if last_sync_ms > 0:
                    for doc in coll.where(filter=FieldFilter("updatedAt", ">=", last_sync_ms)).stream():
                        if doc.exists:
                            data = doc.to_dict() or {}
                            data["_docId"] = doc.id
                            existing_by_id[doc.id] = data
            else:
                # Cold start: only fetch recent lookback window (default 210 days = ~7 months)
                cutoff_iso = (datetime.now(IST).date() - timedelta(days=lookback_days)).isoformat()

            query = coll.where(FieldPath.document_id(), ">=", coll.document(cutoff_iso))
            for doc in query.stream():
                if not doc.exists:
                    continue
                data = doc.to_dict() or {}
                data["_docId"] = doc.id
                existing_by_id[doc.id] = data

            # Cheap count() check (1 read) to detect direct DB deletions in cached window
            if existing_by_id:
                try:
                    min_id = min(existing_by_id.keys())
                    agg = coll.where(FieldPath.document_id(), ">=", coll.document(min_id)).count().get()
                    server_count = agg[0][0].value if agg and agg[0] else len(existing_by_id)
                    if server_count < len(existing_by_id):
                        live_ids = {
                            d.id
                            for d in coll.where(FieldPath.document_id(), ">=", coll.document(min_id)).select([]).stream()
                        }
                        existing_by_id = {k: v for k, v in existing_by_id.items() if k in live_ids}
                except Exception:
                    pass

            txns = list(existing_by_id.values())
            _TXN_CACHE[cache_key] = (_time.time(), txns)
            _TXN_CACHE_EPOCH = 1
            _write_local_cache(disk_name, txns)
            return txns
        except Exception as e:
            print(f"[WARNING] _fetch_card_transactions incremental fallback ({cache_key}): {e}")
            if not cached and not existing_by_id and ("Quota" in str(e) or "ResourceExhausted" in str(e) or "429" in str(e)):
                raise QuotaExceededError(str(e))

    if cached:
        return cached[1]
    if existing_by_id:
        txns = list(existing_by_id.values())
        _TXN_CACHE[cache_key] = (_time.time(), txns)
        _TXN_CACHE_EPOCH = 1
        return txns
    return []


def compute_statement_metrics(
    card: Dict[str, Any],
    txns: List[Dict[str, Any]],
    cycle_start: str,
    cycle_end: str,
    due_date: str,
    actual: Optional[Dict[str, Any]] = None,
    as_of: Optional[date] = None,
) -> Tuple[Dict[str, Any], str, List[Dict[str, Any]]]:
    """Compute statement totals, status, and boundary transactions (±2 days of cycle edges)."""
    today = as_of or datetime.now(IST).date()
    start_d = date.fromisoformat(cycle_start)
    end_d = date.fromisoformat(cycle_end)
    due_d = date.fromisoformat(due_date)
    shift = int(card.get("cutoffShiftDays") or 0)

    spend = 0.0
    refunds = 0.0
    payments = 0.0
    txn_count = 0
    post_cycle_payments = 0.0
    boundary: List[Dict[str, Any]] = []

    for txn in txns:
        raw_time = txn.get("_docId") or txn.get("time")
        if not raw_time:
            continue
        try:
            txn_d = cycles.parse_ist_date(str(raw_time)) + timedelta(days=shift)
        except Exception:
            if txn.get("time") and raw_time != txn.get("time"):
                try:
                    txn_d = cycles.parse_ist_date(str(txn["time"])) + timedelta(days=shift)
                except Exception:
                    continue
            else:
                continue

        amount = _parse_amount(txn.get("amount"))
        txn_type = str(txn.get("type") or "").strip()

        # Boundary check: within 2 days of cycleStart or cycleEnd
        if abs((txn_d - start_d).days) <= 2 or abs((txn_d - end_d).days) <= 2:
            boundary.append(
                {
                    "docId": txn.get("_docId"),
                    "date": txn_d.isoformat(),
                    "merchant": txn.get("to_from") or "Unknown",
                    "amount": amount,
                    "type": txn_type,
                }
            )

        if start_d <= txn_d <= end_d:
            txn_count += 1
            if txn_type == "Debit":
                if not _is_repayment(txn):
                    spend += amount
            elif txn_type == "Credit":
                if _is_repayment(txn):
                    payments += amount
                else:
                    refunds += amount
        elif txn_d > end_d and txn_type == "Credit" and _is_repayment(txn):
            post_cycle_payments += amount

    computed = {
        "spend": round(spend, 2),
        "refunds": round(refunds, 2),
        "payments": round(payments, 2),
        "txnCount": txn_count,
    }

    actual_total = (actual or {}).get("totalDue")
    target_due = float(actual_total) if actual_total is not None else max(0.0, spend - refunds)

    if today <= end_d:
        status = "OPEN"
    else:
        total_paid = payments + post_cycle_payments
        if target_due > 0 and total_paid >= target_due - 1.0:
            status = "PAID"
        elif target_due > 0 and total_paid > 0:
            status = "PARTIALLY_PAID" if today <= due_d else "OVERDUE"
        elif today > due_d and target_due > 0:
            status = "OVERDUE"
        else:
            status = "BILLED"

    boundary.sort(key=lambda b: b["date"], reverse=True)
    return computed, status, boundary


def _enrich_card(card: Dict[str, Any], as_of: Optional[date] = None) -> Dict[str, Any]:
    today = as_of or datetime.now(IST).date()
    billing = card.get("billing") or []
    latest_rule = cycles.effective_billing_rule(billing, today.isoformat()) or {
        "statementDay": 1,
        "dueRule": dict(cycles.DEFAULT_DUE_RULE),
    }
    statement_day = int(latest_rule.get("statementDay") or 1)
    due_rule = latest_rule.get("dueRule") or dict(cycles.DEFAULT_DUE_RULE)
    shift = int(card.get("cutoffShiftDays") or 0)
    current = cycles.cycle_for(today, statement_day, cutoff_shift_days=shift)
    due_date = cycles.due_date_for(current["end"], due_rule)

    end_d = date.fromisoformat(current["end"])
    due_d = date.fromisoformat(due_date)
    image_url = card.get("imageUrl")
    if not image_url and card.get("catalogId"):
        for cat in load_local_catalog():
            if cat.get("catalogId") == card.get("catalogId"):
                image_url = cat.get("imageUrl")
                break
    return {
        **card,
        "imageUrl": image_url,
        "currentCycle": {
            "cycleStart": current["start"],
            "cycleEnd": current["end"],
            "dueDate": due_date,
            "statementDay": statement_day,
            "dueRule": due_rule,
            "daysToStatement": (end_d - today).days,
            "daysToDue": (due_d - today).days,
        },
    }


class CatalogCards(Resource):
    def get(self):
        """
        List active credit card catalog entries (local knowledge base + Firestore overrides).
        ---
        tags:
          - Cards
        parameters:
          - name: issuer
            in: query
            type: string
            required: false
        responses:
          200:
            description: List of catalog cards
        """
        issuer = (request.args.get("issuer") or "").strip().upper()
        merged: Dict[str, Dict[str, Any]] = {}
        for item in load_local_catalog():
            merged[item["catalogId"]] = item

        db = fb_manager.get_db()
        if db is not None:
            for doc in db.collection("cardCatalog").stream():
                if not doc.exists:
                    continue
                data = doc.to_dict() or {}
                if data.get("status", "active") != "active":
                    merged.pop(doc.id, None)
                    continue
                merged[doc.id] = {**merged.get(doc.id, {}), "catalogId": doc.id, **data}

        items = list(merged.values())
        if issuer:
            items = [
                c
                for c in items
                if str(c.get("issuer", "")).strip().upper() == issuer
                or str(c.get("bankName", "")).strip().upper() == issuer
            ]

        items.sort(key=lambda c: (c.get("issuer", ""), c.get("product", ""), c.get("variant", "")))
        return items, 200


class CardsCollection(Resource):
    def get(self):
        """
        List user's credit cards enriched with current cycle and due info.
        ---
        tags:
          - Cards
        parameters:
          - name: includeInactive
            in: query
            type: boolean
            required: false
        responses:
          200:
            description: User's cards
        """
        user = _get_user()
        include_inactive = request.args.get("includeInactive", "false").lower() == "true"
        db = fb_manager.get_db()
        if db is None:
            return [], 200

        cards: List[Dict[str, Any]] = []
        for data in _get_user_cards(db, user):
            if not include_inactive and data.get("status", "active") != "active":
                continue
            cards.append(_enrich_card(data))

        cards.sort(key=lambda c: (c.get("bankName", ""), c.get("accountDigits", "")))
        return cards, 200

    def post(self):
        """
        Create a new credit card and sync Settings.configuredBanks.
        ---
        tags:
          - Cards
        responses:
          201:
            description: Card created
          400:
            description: Validation error
          409:
            description: Duplicate card
        """
        user = _get_user()
        payload = request.get_json(silent=True) or {}

        bank_name = str(payload.get("bankName") or "").strip().upper()
        account_digits = str(payload.get("accountDigits") or "").strip()
        if not bank_name:
            return {"message": "bankName is required"}, 400
        if not LAST4_RE.match(account_digits):
            return {"message": "accountDigits must be exactly 4 digits"}, 400

        try:
            statement_day = int(payload.get("statementDay"))
        except (TypeError, ValueError):
            return {"message": "statementDay must be an integer between 1 and 31"}, 400
        if statement_day < 1 or statement_day > 31:
            return {"message": "statementDay must be between 1 and 31"}, 400

        due_rule, err = _validate_due_rule(payload.get("dueRule"))
        if err:
            return {"message": err}, 400

        db = fb_manager.get_db()
        if db is None:
            return {"message": "Database unavailable"}, 500

        for doc in _cards_collection(db, user).stream():
            if not doc.exists:
                continue
            existing = doc.to_dict() or {}
            if (
                existing.get("status", "active") == "active"
                and str(existing.get("bankName", "")).upper() == bank_name
                and str(existing.get("accountDigits", "")) == account_digits
            ):
                return {"message": f"Card {bank_name} ••{account_digits} already exists"}, 409

        card_id = uuid.uuid4().hex[:10]
        today = datetime.now(IST).date()
        current_cycle = cycles.cycle_for(today, statement_day)
        credit_limit = payload.get("creditLimit")
        if credit_limit is not None and credit_limit != "":
            try:
                credit_limit = float(credit_limit)
            except (TypeError, ValueError):
                return {"message": "creditLimit must be numeric"}, 400
        else:
            credit_limit = None

        sender_ids = payload.get("senderIds")
        if isinstance(sender_ids, list):
            sender_ids = [str(s).strip().upper() for s in sender_ids if str(s).strip()]
        else:
            sender_ids = []

        card_doc: Dict[str, Any] = {
            "cardId": card_id,
            "legacyConfiguredBankId": card_id,
            "bankName": bank_name,
            "accountDigits": account_digits,
            "catalogId": payload.get("catalogId") or None,
            "productName": str(payload.get("productName") or "").strip(),
            "variant": str(payload.get("variant") or "").strip(),
            "network": str(payload.get("network") or "").strip(),
            "nickname": str(payload.get("nickname") or payload.get("productName") or bank_name).strip(),
            "creditLimit": credit_limit,
            "annualFee": _parse_fee_inr(payload.get("annualFee")),
            "joiningFee": _parse_fee_inr(payload.get("joiningFee")),
            "lifetimeFree": bool(payload.get("lifetimeFree", False)),
            "feeWaiverCondition": payload.get("feeWaiverCondition") or None,
            "imageUrl": payload.get("imageUrl") or None,
            "benefitProfileId": payload.get("benefitProfileId") or None,
            "anniversaryDate": payload.get("anniversaryDate") or None,
            "cutoffShiftDays": int(payload.get("cutoffShiftDays") or 0),
            "senderIds": sender_ids,
            "billing": [
                {
                    "effectiveFromStatementDate": current_cycle["end"],
                    "statementDay": statement_day,
                    "dueRule": due_rule,
                }
            ],
            "status": "active",
            "replacedByCardId": None,
            "needsCompletion": False,
            "createdAt": datetime.now(timezone.utc).isoformat(),
            "updatedAt": int(time.time() * 1000),
        }

        _cards_collection(db, user).document(card_id).set(card_doc)
        invalidate_cards_cache(user)
        _sync_configured_bank(user, card_doc)
        return _enrich_card(card_doc), 201


class CardItem(Resource):
    def patch(self, card_id: str):
        """
        Update card metadata or append a new effective-dated billing rule.
        ---
        tags:
          - Cards
        parameters:
          - name: card_id
            in: path
            type: string
            required: true
        responses:
          200:
            description: Updated card
          404:
            description: Card not found
        """
        user = _get_user()
        payload = request.get_json(silent=True) or {}
        db = fb_manager.get_db()
        if db is None:
            return {"message": "Database unavailable"}, 500

        existing_card = next((c for c in _get_user_cards(db, user) if c.get("cardId") == card_id), None)
        if not existing_card:
            return {"message": "Card not found"}, 404

        doc_ref = _cards_collection(db, user).document(card_id)
        card = dict(existing_card)
        card["cardId"] = card_id

        for field in (
            "nickname",
            "anniversaryDate",
            "catalogId",
            "productName",
            "variant",
            "network",
            "status",
            "feeWaiverCondition",
            "imageUrl",
            "benefitProfileId",
        ):
            if field in payload:
                card[field] = payload[field]

        if "lifetimeFree" in payload:
            card["lifetimeFree"] = bool(payload["lifetimeFree"])

        for fee_field in ("annualFee", "joiningFee"):
            if fee_field in payload:
                card[fee_field] = _parse_fee_inr(payload[fee_field])

        if "creditLimit" in payload:
            val = payload["creditLimit"]
            card["creditLimit"] = float(val) if val not in (None, "") else None

        if "cutoffShiftDays" in payload:
            card["cutoffShiftDays"] = int(payload["cutoffShiftDays"] or 0)

        if "senderIds" in payload and isinstance(payload["senderIds"], list):
            card["senderIds"] = [str(s).strip().upper() for s in payload["senderIds"] if str(s).strip()]

        if "statementDay" in payload or "dueRule" in payload:
            today = datetime.now(IST).date()
            existing_billing = list(card.get("billing") or [])
            prev_rule = cycles.effective_billing_rule(existing_billing, today.isoformat()) or {}

            new_stmt_day = int(payload.get("statementDay") or prev_rule.get("statementDay") or 1)
            if new_stmt_day < 1 or new_stmt_day > 31:
                return {"message": "statementDay must be between 1 and 31"}, 400

            due_rule, err = _validate_due_rule(payload.get("dueRule", prev_rule.get("dueRule")))
            if err:
                return {"message": err}, 400

            effective_from = payload.get("effectiveFromStatementDate") or today.isoformat()
            # Replace any entry for the same effective date or future-dated entries superseded by this immediate edit
            existing_billing = [
                b
                for b in existing_billing
                if b.get("effectiveFromStatementDate") != effective_from
                and (
                    payload.get("effectiveFromStatementDate") is not None
                    or b.get("effectiveFromStatementDate", "") <= today.isoformat()
                )
            ]
            existing_billing.append(
                {
                    "effectiveFromStatementDate": effective_from,
                    "statementDay": new_stmt_day,
                    "dueRule": due_rule,
                }
            )
            existing_billing.sort(key=lambda b: b.get("effectiveFromStatementDate", ""))
            card["billing"] = existing_billing

        if any(k in payload for k in ("catalogId", "productName", "anniversaryDate")):
            card["needsCompletion"] = False

        card["updatedAt"] = int(time.time() * 1000)

        try:
            doc_ref.set(card, merge=True)
        except Exception as e:
            if "Quota" in str(e) or "ResourceExhausted" in str(e) or "429" in str(e):
                return {"message": "Firestore quota exceeded; could not save card", "quotaService": "Firestore"}, 503
            return {"message": f"Failed to save card: {e}"}, 500

        # Update local disk & memory cache immediately
        cached_cards = _read_local_cache(f"cards_{user}.json")
        if isinstance(cached_cards, list):
            updated_list = [card if c.get("cardId") == card_id else c for c in cached_cards]
            _write_local_cache(f"cards_{user}.json", updated_list)
        invalidate_cards_cache(user)
        try:
            _sync_configured_bank(user, card)
        except Exception:
            pass
        return _enrich_card(card), 200


class CardReplace(Resource):
    def post(self, card_id: str):
        """
        Reissue a card with a new last-4 digits while preserving benefit period continuity.
        ---
        tags:
          - Cards
        parameters:
          - name: card_id
            in: path
            type: string
            required: true
        responses:
          201:
            description: Replacement card created
          400:
            description: Validation error
          404:
            description: Original card not found
        """
        user = _get_user()
        payload = request.get_json(silent=True) or {}
        new_digits = str(payload.get("accountDigits") or "").strip()
        if not LAST4_RE.match(new_digits):
            return {"message": "accountDigits must be exactly 4 digits"}, 400

        db = fb_manager.get_db()
        if db is None:
            return {"message": "Database unavailable"}, 500

        old_ref = _cards_collection(db, user).document(card_id)
        old_doc = old_ref.get()
        if not old_doc.exists:
            return {"message": "Original card not found"}, 404

        old_card = old_doc.to_dict() or {}
        new_id = uuid.uuid4().hex[:10]
        new_card = {
            **old_card,
            "cardId": new_id,
            "legacyConfiguredBankId": new_id,
            "accountDigits": new_digits,
            "nickname": str(payload.get("nickname") or old_card.get("nickname") or old_card.get("bankName")),
            "status": "active",
            "replacesCardId": card_id,
            "replacedByCardId": None,
            "createdAt": datetime.now(timezone.utc).isoformat(),
            "updatedAt": int(time.time() * 1000),
        }

        _cards_collection(db, user).document(new_id).set(new_card)
        old_ref.set({"replacedByCardId": new_id, "status": "inactive", "updatedAt": int(time.time() * 1000)}, merge=True)
        invalidate_cards_cache(user)
        _sync_configured_bank(user, old_card, remove=True)
        _sync_configured_bank(user, new_card)

        return _enrich_card(new_card), 201


class CardStatements(Resource):
    def get(self, card_id: str):
        """
        Get recent statements for a card (lazy upsert in Statements collection).
        ---
        tags:
          - Statements
        parameters:
          - name: card_id
            in: path
            type: string
            required: true
          - name: count
            in: query
            type: integer
            required: false
        responses:
          200:
            description: List of statements
          404:
            description: Card not found
        """
        user = _get_user()
        try:
            count = max(1, min(24, int(request.args.get("count", 6))))
        except (TypeError, ValueError):
            count = 6

        db = fb_manager.get_db()
        if db is None:
            return {"message": "Database unavailable"}, 500

        card_doc = _cards_collection(db, user).document(card_id).get()
        if not card_doc.exists:
            return {"message": "Card not found"}, 404
        card = card_doc.to_dict() or {}
        card["cardId"] = card_id

        today = datetime.now(IST).date()
        billing = card.get("billing") or []
        latest_rule = cycles.effective_billing_rule(billing, today.isoformat()) or {
            "statementDay": 1,
            "dueRule": dict(cycles.DEFAULT_DUE_RULE),
        }
        shift = int(card.get("cutoffShiftDays") or 0)
        window_list = cycles.recent_cycles(
            statement_day=int(latest_rule.get("statementDay") or 1),
            due_rule=latest_rule.get("dueRule"),
            count=count,
            as_of=today,
            cutoff_shift_days=shift,
        )

        txns = _fetch_card_transactions(db, user, card["bankName"], card["accountDigits"])
        stmt_coll = _statements_collection(db, user)

        results: List[Dict[str, Any]] = []
        for win in window_list:
            # Re-resolve effective rule per cycle end
            eff = cycles.effective_billing_rule(billing, win["cycleEnd"]) or latest_rule
            due_date = cycles.due_date_for(win["cycleEnd"], eff.get("dueRule"))
            stmt_id = cycles.statement_id_for(card_id, win["cycleEnd"])

            existing_snap = stmt_coll.document(stmt_id).get()
            existing = existing_snap.to_dict() if existing_snap.exists else {}
            actual = existing.get("actual") or {
                "totalDue": None,
                "minDue": None,
                "enteredBy": None,
            }

            computed, auto_status, boundary = compute_statement_metrics(
                card=card,
                txns=txns,
                cycle_start=win["cycleStart"],
                cycle_end=win["cycleEnd"],
                due_date=due_date,
                actual=actual,
                as_of=today,
            )
            status = existing.get("manualStatus") or auto_status

            stmt_doc = {
                "statementId": stmt_id,
                "cardId": card_id,
                "cycleStart": win["cycleStart"],
                "cycleEnd": win["cycleEnd"],
                "dueDate": due_date,
                "status": status,
                "computed": computed,
                "actual": actual,
                "varianceNote": existing.get("varianceNote"),
            }
            # Lazy upsert without overwriting user-entered actuals/manualStatus
            stmt_coll.document(stmt_id).set(stmt_doc, merge=True)
            results.append({**stmt_doc, "boundaryTransactions": boundary})

        return results, 200


class StatementItem(Resource):
    def patch(self, statement_id: str):
        """
        Update actual statement totals, variance note, or manual status.
        ---
        tags:
          - Statements
        parameters:
          - name: statement_id
            in: path
            type: string
            required: true
        responses:
          200:
            description: Statement updated
        """
        user = _get_user()
        payload = request.get_json(silent=True) or {}
        db = fb_manager.get_db()
        if db is None:
            return {"message": "Database unavailable"}, 500

        doc_ref = _statements_collection(db, user).document(statement_id)
        snap = doc_ref.get()
        existing = snap.to_dict() if snap.exists else {"statementId": statement_id}

        update_data: Dict[str, Any] = {}
        if "actual" in payload and isinstance(payload["actual"], dict):
            prev_actual = existing.get("actual") or {}
            actual_in = payload["actual"]
            update_data["actual"] = {
                "totalDue": float(actual_in["totalDue"]) if actual_in.get("totalDue") is not None else prev_actual.get("totalDue"),
                "minDue": float(actual_in["minDue"]) if actual_in.get("minDue") is not None else prev_actual.get("minDue"),
                "enteredBy": actual_in.get("enteredBy") or "user",
            }
        if "varianceNote" in payload:
            update_data["varianceNote"] = payload["varianceNote"]
        if "status" in payload:
            update_data["status"] = payload["status"]
            update_data["manualStatus"] = payload["status"]

        update_data["updatedAt"] = int(time.time() * 1000)
        doc_ref.set(update_data, merge=True)
        updated = doc_ref.get().to_dict() or {}
        return {"statementId": statement_id, **updated}, 200


class CardImageAsset(Resource):
    def get(self, filename: str):
        img_dir = os.path.join(KNOWLEDGE_DIR, "card_images")
        return send_from_directory(img_dir, filename)


def register_routes(api: Api) -> None:
    api.add_resource(CardImageAsset, "/card-images/<string:filename>")
    api.add_resource(CatalogCards, "/catalog/cards")
    api.add_resource(CardsCollection, "/cards")
    api.add_resource(CardItem, "/cards/<string:card_id>")
    api.add_resource(CardReplace, "/cards/<string:card_id>/replace")
    api.add_resource(CardStatements, "/cards/<string:card_id>/statements")
    api.add_resource(StatementItem, "/statements/<string:statement_id>")
