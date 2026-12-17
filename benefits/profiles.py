"""Benefit profile loader and normalizer (Firestore approved + local knowledge/profiles)."""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional

KNOWLEDGE_PROFILES_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "knowledge",
    "profiles",
)


def _parse_inr_number(raw: Any) -> Optional[float]:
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


def _normalize_profile(raw: Dict[str, Any]) -> Dict[str, Any]:
    reward_raw = raw.get("reward") or {}
    pv = reward_raw.get("pointValueInr")
    if pv is None and reward_raw.get("pointValueText"):
        pv = _parse_inr_number(reward_raw.get("pointValueText"))

    unit = reward_raw.get("unit")
    if not unit:
        unit = "points" if pv is not None and pv != 1 else "cashback"

    if unit == "cashback" and pv is None:
        pv = 1.0

    # Normalize earn rules
    earn_rules: List[Dict[str, Any]] = []
    for idx, rule in enumerate(raw.get("earnRules") or []):
        earn = rule.get("earn") or {}
        kind = earn.get("kind") or "text"
        val = earn.get("value")
        match = rule.get("match") or {}
        if not match and ("all other" in str(rule.get("label", "")).lower() or "other spends" in str(rule.get("label", "")).lower()):
            match = {"all": True}
        elif not match:
            # Infer match keywords from label if categories not explicitly listed
            match = {"labelKeywords": _extract_keywords(rule.get("label", ""))}

        earn_rules.append(
            {
                "id": rule.get("id") or f"r{idx + 1}",
                "label": rule.get("label") or f"Rule {idx + 1}",
                "priority": int(rule.get("priority") or (idx + 1) * 10),
                "match": match,
                "earn": {
                    "kind": kind,
                    "value": float(val) if val is not None else None,
                    "points": earn.get("points"),
                    "per": earn.get("per"),
                },
                "cap": rule.get("cap"),
                "rounding": rule.get("rounding") or "floor",
                "note": rule.get("note") or rule.get("rateText"),
            }
        )
    earn_rules.sort(key=lambda r: r["priority"])

    # Normalize feeWaiver
    fw = raw.get("feeWaiver")
    if not fw and raw.get("feeWaiverText"):
        waiver_spend = _parse_inr_number(raw.get("feeWaiverText"))
        fw = {
            "annualFee": None,
            "waiverSpend": waiver_spend,
            "period": "CARD_YEAR",
            "note": raw.get("feeWaiverText"),
        }

    return {
        "profileId": raw.get("profileId"),
        "catalogId": raw.get("catalogId"),
        "status": raw.get("status") or "draft",
        "version": raw.get("version") or 1,
        "source": raw.get("source") or {},
        "reward": {
            "unit": unit,
            "pointValueInr": pv if pv is not None else 1.0,
        },
        "quarterBasis": raw.get("quarterBasis") or "CALENDAR",
        "earnRules": earn_rules,
        "exclusions": raw.get("exclusions") or [],
        "milestones": raw.get("milestones") or [],
        "feeWaiver": fw,
        "entitlements": raw.get("entitlements") or [],
        "reviewFlags": raw.get("reviewFlags") or [],
    }


def _extract_keywords(label: str) -> List[str]:
    lowered = label.lower()
    known = [
        "swiggy",
        "zomato",
        "blinkit",
        "amazon",
        "flipkart",
        "myntra",
        "airtel",
        "ola",
        "uber",
        "bigbasket",
        "district",
        "dining",
        "food",
        "grocery",
        "groceries",
        "utility",
        "utilities",
        "bill",
        "recharge",
        "travel",
        "flight",
        "hotel",
        "shopping",
        "online",
        "upi",
        "fuel",
        "entertainment",
        "movie",
    ]
    return [kw for kw in known if kw in lowered]


def load_profile_for_card(
    card: Dict[str, Any],
    db: Any = None,
) -> Optional[Dict[str, Any]]:
    """Load the best matching benefit profile (approved Firestore first, else local draft)."""
    catalog_id = card.get("catalogId")
    profile_id = card.get("benefitProfileId")

    if db is not None and profile_id:
        try:
            snap = db.collection("benefitProfiles").document(profile_id).get()
            if snap.exists:
                data = snap.to_dict() or {}
                if data.get("status") == "approved":
                    return _normalize_profile(data)
        except Exception:
            pass

    candidates: List[str] = []
    if catalog_id:
        candidates.append(os.path.join(KNOWLEDGE_PROFILES_DIR, f"{catalog_id}.draft.json"))
    if profile_id:
        slug = profile_id.replace("--v1-draft", "")
        candidates.append(os.path.join(KNOWLEDGE_PROFILES_DIR, f"{slug}.draft.json"))

    for path in candidates:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return _normalize_profile(json.load(f))
            except Exception:
                continue
    return None


def load_profile_by_id(profile_id: str, db: Any = None) -> Optional[Dict[str, Any]]:
    if db is not None:
        try:
            snap = db.collection("benefitProfiles").document(profile_id).get()
            if snap.exists:
                return _normalize_profile(snap.to_dict() or {})
        except Exception:
            pass

    slug = profile_id.replace("--v1-draft", "").replace("--v1", "")
    path = os.path.join(KNOWLEDGE_PROFILES_DIR, f"{slug}.draft.json")
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return _normalize_profile(json.load(f))
        except Exception:
            return None
    return None
