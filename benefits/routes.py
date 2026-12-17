"""Flask routes for statement-cycle benefits, ledger, merchant rules, and reconciliation."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from flask import request
from flask_restful import Api, Resource

import cards as cards_mod
import cycles
import fb_manager
from benefits.engine import evaluate_card_benefits, normalize_merchant
from benefits.profiles import load_profile_by_id, load_profile_for_card

IST = timezone(timedelta(hours=5, minutes=30))
_MERCHANT_RULES_CACHE: Dict[str, Dict[str, str]] = {}

BENEFIT_TO_APP_CATEGORY = {
    "Food & Dining": "Food & Dining",
    "Groceries": "Shopping",
    "Shopping": "Shopping",
    "Bills": "Bills & Utilities",
    "Recharge": "Bills & Utilities",
    "Transport": "Transportation",
    "Travel": "Travel",
    "Fuel": "Fuel",
    "Entertainment": "Entertainment",
    "Health": "Health & Wellness",
    "Education": "Miscellaneous",
    "Insurance": "Bills & Utilities",
    "Wallet": "Miscellaneous",
    "Other": "Miscellaneous",
}


def _get_user() -> str:
    return (request.headers.get("user") or request.headers.get("Username") or "Ritam").strip() or "Ritam"


def _load_merchant_rules(db: Any, user: str) -> Dict[str, str]:
    if user in _MERCHANT_RULES_CACHE:
        return dict(_MERCHANT_RULES_CACHE[user])
    rules: Dict[str, str] = {}
    if db is not None:
        try:
            for doc in db.collection(user).document("MerchantRules").collection("items").stream():
                if doc.exists:
                    data = doc.to_dict() or {}
                    if data.get("benefitCategory"):
                        rules[doc.id] = str(data["benefitCategory"])
            _MERCHANT_RULES_CACHE[user] = rules
            cards_mod._write_local_cache(f"merchant_rules_{user}.json", rules)
            return dict(rules)
        except Exception as e:
            print(f"[WARNING] _load_merchant_rules error: {e}")

    disk = cards_mod._read_local_cache(f"merchant_rules_{user}.json")
    if isinstance(disk, dict):
        _MERCHANT_RULES_CACHE[user] = disk
        return dict(disk)
    return dict(rules)


def _load_reconciliation(db: Any, user: str, card_id: str, period_key: str) -> Optional[Dict[str, Any]]:
    if db is None:
        return None
    try:
        doc_id = f"{card_id}_{period_key.replace(':', '_')}"
        snap = db.collection(user).document("RewardReconciliation").collection("items").document(doc_id).get()
        if snap.exists:
            return snap.to_dict()
    except Exception:
        pass
    return None


def _evaluate_card(
    db: Any,
    user: str,
    card: Dict[str, Any],
    as_of: date,
    override_txns: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    if override_txns is not None:
        txns = override_txns
    else:
        txns = cards_mod._fetch_card_transactions(db, user, card["bankName"], card["accountDigits"])
        # Include transactions from replaced card if linked for continuity
        if card.get("replacesCardId"):
            old_card = next((c for c in cards_mod._get_user_cards(db, user) if c.get("cardId") == card["replacesCardId"]), None)
            if old_card:
                txns.extend(
                    cards_mod._fetch_card_transactions(db, user, old_card.get("bankName", ""), old_card.get("accountDigits", ""))
                )

    profile = load_profile_for_card(card, db=db)
    merchant_rules = _load_merchant_rules(db, user)
    result = evaluate_card_benefits(card, profile, txns, merchant_rules=merchant_rules, as_of=as_of)

    cur = result["currentCycle"]
    recon = None if override_txns is not None else _load_reconciliation(db, user, card["cardId"], cur["periodKey"])
    result["reconciliation"] = recon

    # Cache aggregate (non-blocking best effort, skip on local override evaluation)
    if db is not None and override_txns is None:
        try:
            agg_id = f"{card['cardId']}_CYCLE_{cur['cycleEnd'][:7]}"
            db.collection(user).document("BenefitAggregates").collection("items").document(agg_id).set(
                {
                    "cardId": card["cardId"],
                    "periodType": "CYCLE",
                    "periodKey": cur["periodKey"],
                    "spend": cur["spend"],
                    "eligibleSpend": cur["eligibleSpend"],
                    "estimatedRewardInr": cur["estimatedRewardInr"],
                    "computedAt": result["computedAt"],
                    "inputsHash": result["inputsHash"],
                },
                merge=True,
            )
        except Exception:
            pass

    return result


class BenefitSummary(Resource):
    def get(self):
        """
        Get statement-cycle benefit summary for a card.
        ---
        tags:
          - Benefits
        parameters:
          - name: cardId
            in: query
            type: string
            required: true
          - name: asOf
            in: query
            type: string
            required: false
        responses:
          200:
            description: Card benefit summary
          404:
            description: Card not found
        """
        user = _get_user()
        card_id = (request.args.get("cardId") or "").strip()
        if not card_id:
            return {"message": "cardId is required"}, 400

        as_of_raw = request.args.get("asOf")
        as_of = cycles.parse_ist_date(as_of_raw) if as_of_raw else datetime.now(IST).date()

        db = fb_manager.get_db()
        card = next((c for c in cards_mod._get_user_cards(db, user) if c.get("cardId") == card_id), None)
        if not card:
            return {"message": "Card not found"}, 404

        try:
            return _evaluate_card(db, user, card, as_of), 200
        except cards_mod.QuotaExceededError:
            return {"message": "Firestore read quota exceeded; try again later", "quotaService": "Firestore"}, 503

    def post(self):
        """Evaluate statement-cycle benefits for a card using client-provided transactions."""
        user = _get_user()
        payload = request.get_json(silent=True) or {}
        card_id = str(payload.get("cardId") or "").strip()
        if not card_id:
            return {"message": "cardId is required"}, 400
        txns = payload.get("transactions")
        if not isinstance(txns, list):
            return {"message": "transactions array is required"}, 400

        as_of_raw = payload.get("asOf")
        as_of = cycles.parse_ist_date(as_of_raw) if as_of_raw else datetime.now(IST).date()

        db = fb_manager.get_db()
        card = next((c for c in cards_mod._get_user_cards(db, user) if c.get("cardId") == card_id), None)
        if not card:
            return {"message": "Card not found"}, 404

        filtered = [
            t for t in txns
            if str(t.get("bank", "")).upper() == card["bankName"].upper()
            and str(t.get("account", "")) == card["accountDigits"]
        ]
        return _evaluate_card(db, user, card, as_of, override_txns=filtered), 200


class BenefitOverview(Resource):
    def get(self):
        """
        Get statement-cycle spend and estimated rewards across all active cards.
        ---
        tags:
          - Benefits
        responses:
          200:
            description: Overview across all cards
        """
        user = _get_user()
        as_of_raw = request.args.get("asOf")
        as_of = cycles.parse_ist_date(as_of_raw) if as_of_raw else datetime.now(IST).date()

        db = fb_manager.get_db()
        if db is None:
            return {"totalCycleSpend": 0, "totalEstimatedRewardInr": 0, "cards": []}, 200

        card_summaries: List[Dict[str, Any]] = []
        total_spend = 0.0
        total_reward = 0.0
        total_annual_reward = 0.0
        total_lifetime_reward = 0.0
        next_due: Optional[str] = None

        try:
            for data in cards_mod._get_user_cards(db, user):
                if data.get("status", "active") != "active":
                    continue
                card = cards_mod._enrich_card(data, as_of=as_of)
                summary = _evaluate_card(db, user, card, as_of)
                cur = summary["currentCycle"]
                total_spend += cur["spend"]
                total_reward += cur["estimatedRewardInr"]
                total_annual_reward += summary.get("annualRewardInr", 0.0)
                total_lifetime_reward += summary.get("lifetimeRewardInr", 0.0)
                if cur.get("dueDate"):
                    if next_due is None or cur["dueDate"] < next_due:
                        next_due = cur["dueDate"]

                card_summaries.append(
                    {
                        "cardId": card["cardId"],
                        "bankName": card["bankName"],
                        "accountDigits": card["accountDigits"],
                        "nickname": card.get("nickname") or card.get("productName") or card["bankName"],
                        "imageUrl": card.get("imageUrl"),
                        "catalogId": card.get("catalogId"),
                        "profileId": summary["profileId"],
                        "profileStatus": summary["profileStatus"],
                        "currentCycle": {
                            "cycleStart": cur["cycleStart"],
                            "cycleEnd": cur["cycleEnd"],
                            "dueDate": cur["dueDate"],
                            "periodKey": cur["periodKey"],
                            "spend": cur["spend"],
                            "estimatedRewardInr": cur["estimatedRewardInr"],
                            "uncertainCategoryCount": cur["uncertainCategoryCount"],
                        },
                        "caps": summary["caps"],
                        "feeWaiver": summary["feeWaiver"],
                        "annualRewardInr": summary.get("annualRewardInr", 0.0),
                        "lifetimeRewardInr": summary.get("lifetimeRewardInr", 0.0),
                        "netCardValueInr": summary["netCardValueInr"],
                        "cycles": summary["cycles"],
                    }
                )
        except cards_mod.QuotaExceededError:
            return {"message": "Firestore read quota exceeded; try again later", "quotaService": "Firestore"}, 503

        card_summaries.sort(key=lambda c: (c["bankName"], c["accountDigits"]))
        return {
            "totalCycleSpend": round(total_spend, 2),
            "totalEstimatedRewardInr": round(total_reward, 2),
            "totalAnnualRewardInr": round(total_annual_reward, 2),
            "totalLifetimeRewardInr": round(total_lifetime_reward, 2),
            "nextDueDate": next_due,
            "cards": card_summaries,
            "computedAt": datetime.now(timezone.utc).isoformat(),
        }, 200

    def post(self):
        """Evaluate statement-cycle benefits across all cards using client-provided transactions."""
        user = _get_user()
        payload = request.get_json(silent=True) or {}
        txns = payload.get("transactions")
        if not isinstance(txns, list):
            return {"message": "transactions array is required"}, 400

        as_of_raw = payload.get("asOf")
        as_of = cycles.parse_ist_date(as_of_raw) if as_of_raw else datetime.now(IST).date()
        db = fb_manager.get_db()

        grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for t in txns:
            key = (str(t.get("bank", "")).upper(), str(t.get("account", "")))
            grouped.setdefault(key, []).append(t)

        card_summaries: List[Dict[str, Any]] = []
        total_spend = 0.0
        total_reward = 0.0
        total_annual_reward = 0.0
        total_lifetime_reward = 0.0
        next_due: Optional[str] = None

        for data in cards_mod._get_user_cards(db, user):
            if data.get("status", "active") != "active":
                continue
            card = cards_mod._enrich_card(data, as_of=as_of)
            card_txns = grouped.get((card["bankName"].upper(), card["accountDigits"]), [])
            summary = _evaluate_card(db, user, card, as_of, override_txns=card_txns)
            cur = summary["currentCycle"]
            total_spend += cur["spend"]
            total_reward += cur["estimatedRewardInr"]
            total_annual_reward += summary.get("annualRewardInr", 0.0)
            total_lifetime_reward += summary.get("lifetimeRewardInr", 0.0)
            if cur.get("dueDate"):
                if next_due is None or cur["dueDate"] < next_due:
                    next_due = cur["dueDate"]

            card_summaries.append(
                {
                    "cardId": card["cardId"],
                    "bankName": card["bankName"],
                    "accountDigits": card["accountDigits"],
                    "nickname": card.get("nickname") or card.get("productName") or card["bankName"],
                    "imageUrl": card.get("imageUrl"),
                    "catalogId": card.get("catalogId"),
                    "profileId": summary["profileId"],
                    "profileStatus": summary["profileStatus"],
                    "currentCycle": {
                        "cycleStart": cur["cycleStart"],
                        "cycleEnd": cur["cycleEnd"],
                        "dueDate": cur["dueDate"],
                        "periodKey": cur["periodKey"],
                        "spend": cur["spend"],
                        "estimatedRewardInr": cur["estimatedRewardInr"],
                        "uncertainCategoryCount": cur["uncertainCategoryCount"],
                    },
                    "caps": summary["caps"],
                    "feeWaiver": summary["feeWaiver"],
                    "annualRewardInr": summary.get("annualRewardInr", 0.0),
                    "lifetimeRewardInr": summary.get("lifetimeRewardInr", 0.0),
                    "netCardValueInr": summary["netCardValueInr"],
                    "cycles": summary["cycles"],
                }
            )

        card_summaries.sort(key=lambda c: (c["bankName"], c["accountDigits"]))
        return {
            "totalCycleSpend": round(total_spend, 2),
            "totalEstimatedRewardInr": round(total_reward, 2),
            "totalAnnualRewardInr": round(total_annual_reward, 2),
            "totalLifetimeRewardInr": round(total_lifetime_reward, 2),
            "nextDueDate": next_due,
            "cards": card_summaries,
            "computedAt": datetime.now(timezone.utc).isoformat(),
            "source": "app_transactions",
        }, 200


class BenefitLedger(Resource):
    def get(self):
        """
        Get per-transaction reward events for a card's current statement cycle.
        ---
        tags:
          - Benefits
        parameters:
          - name: cardId
            in: query
            type: string
            required: true
        responses:
          200:
            description: Reward ledger events
        """
        user = _get_user()
        card_id = (request.args.get("cardId") or "").strip()
        if not card_id:
            return {"message": "cardId is required"}, 400

        db = fb_manager.get_db()
        card = next((c for c in cards_mod._get_user_cards(db, user) if c.get("cardId") == card_id), None)
        if not card:
            return {"message": "Card not found"}, 404

        summary = _evaluate_card(db, user, card, datetime.now(IST).date())
        return {
            "cardId": card_id,
            "periodKey": summary["currentCycle"]["periodKey"],
            "ledger": list(reversed(summary["currentCycle"]["ledger"])),
        }, 200


class MerchantRuleResource(Resource):
    def post(self):
        """
        Save a merchant -> benefitCategory override for the user.
        ---
        tags:
          - Benefits
        responses:
          200:
            description: Merchant rule saved
        """
        user = _get_user()
        payload = request.get_json(silent=True) or {}
        merchant = normalize_merchant(payload.get("merchant"))
        benefit_category = str(payload.get("benefitCategory") or "").strip()
        if not merchant or not benefit_category:
            return {"message": "merchant and benefitCategory are required"}, 400

        db = fb_manager.get_db()
        if db is None:
            return {"message": "Database unavailable"}, 500

        # Update in-memory + local cache immediately
        if user not in _MERCHANT_RULES_CACHE:
            _MERCHANT_RULES_CACHE[user] = _load_merchant_rules(db, user)
        _MERCHANT_RULES_CACHE[user][merchant] = benefit_category
        cards_mod._write_local_cache(f"merchant_rules_{user}.json", _MERCHANT_RULES_CACHE[user])

        if db is not None:
            try:
                db.collection(user).document("MerchantRules").collection("items").document(merchant).set(
                    {
                        "merchant": merchant,
                        "benefitCategory": benefit_category,
                        "updatedAt": datetime.now(timezone.utc).isoformat(),
                    }
                )
            except Exception as e:
                print(f"[WARNING] MerchantRules Firestore write failed: {e}")

        # Also remember in Settings.categorizationRules for future SMS/transactions
        try:
            settings = fb_manager.get_settings(user) or {}
            cat_rules = dict(settings.get("categorizationRules") or {})
            cat_rules[merchant] = BENEFIT_TO_APP_CATEGORY.get(benefit_category, benefit_category)
            fb_manager.update_settings(user, {"categorizationRules": cat_rules})
        except Exception:
            pass

        return {"merchant": merchant, "benefitCategory": benefit_category}, 200


class RewardReconcileResource(Resource):
    def post(self):
        """
        Record actual rewards from a card statement for variance tracking.
        ---
        tags:
          - Benefits
        responses:
          200:
            description: Reconciliation saved
        """
        user = _get_user()
        payload = request.get_json(silent=True) or {}
        card_id = str(payload.get("cardId") or "").strip()
        period_key = str(payload.get("periodKey") or "").strip()
        actual_inr = payload.get("actualRewardInr")
        if not card_id or not period_key or actual_inr is None:
            return {"message": "cardId, periodKey, and actualRewardInr are required"}, 400

        db = fb_manager.get_db()
        if db is None:
            return {"message": "Database unavailable"}, 500

        doc_id = f"{card_id}_{period_key.replace(':', '_')}"
        doc = {
            "cardId": card_id,
            "periodKey": period_key,
            "actualRewardInr": float(actual_inr),
            "status": "confirmed",
            "updatedAt": datetime.now(timezone.utc).isoformat(),
        }
        db.collection(user).document("RewardReconciliation").collection("items").document(doc_id).set(doc)
        return doc, 200


class BenefitProfileItem(Resource):
    def get(self, profile_id: str):
        """
        Fetch a benefit profile (read-only).
        ---
        tags:
          - Benefits
        responses:
          200:
            description: Benefit profile
          404:
            description: Profile not found
        """
        db = fb_manager.get_db()
        profile = load_profile_by_id(profile_id, db=db)
        if not profile:
            return {"message": "Profile not found"}, 404
        return profile, 200


def register_routes(api: Api) -> None:
    api.add_resource(BenefitSummary, "/benefits/summary")
    api.add_resource(BenefitOverview, "/benefits/overview")
    api.add_resource(BenefitLedger, "/benefits/ledger")
    api.add_resource(MerchantRuleResource, "/benefits/merchant-rule")
    api.add_resource(RewardReconcileResource, "/benefits/reconcile")
    api.add_resource(BenefitProfileItem, "/benefit-profiles/<string:profile_id>")
