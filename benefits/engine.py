"""Pure, deterministic statement-cycle benefit evaluation engine (Section 5.3)."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import cycles

IST = timezone(timedelta(hours=5, minutes=30))

# Global merchant alias table (Section 5.5, priority 3)
GLOBAL_MERCHANT_ALIASES: Dict[str, str] = {
    "swiggy": "Food & Dining",
    "zomato": "Food & Dining",
    "blinkit": "Groceries",
    "zepto": "Groceries",
    "bigbasket": "Groceries",
    "instamart": "Groceries",
    "hello fresh": "Groceries",
    "star bazaar": "Groceries",
    "d mart": "Groceries",
    "dmart": "Groceries",
    "avenue supermart": "Groceries",
    "reliance fresh": "Groceries",
    "eat good": "Food & Dining",
    "amazon": "Shopping",
    "flipkart": "Shopping",
    "myntra": "Shopping",
    "ajio": "Shopping",
    "nykaa": "Shopping",
    "airtel": "Recharge",
    "jio": "Recharge",
    "vodafone": "Recharge",
    "vi": "Recharge",
    "bescom": "Bills",
    "tatapower": "Bills",
    "adani": "Bills",
    "ola": "Transport",
    "uber": "Transport",
    "rapido": "Transport",
    "irctc": "Travel",
    "makemytrip": "Travel",
    "goibibo": "Travel",
    "indigo": "Travel",
    "bookmyshow": "Entertainment",
    "district": "Entertainment",
    "pvr": "Entertainment",
    "inox": "Entertainment",
    "hpcl": "Fuel",
    "bpcl": "Fuel",
    "iocl": "Fuel",
    "indianoil": "Fuel",
    "shell": "Fuel",
}

# Fallback mapping from LLM category/tags to benefit categories (Section 5.5, priority 4)
LLM_CATEGORY_MAP: Dict[str, str] = {
    "food & dining": "Food & Dining",
    "food": "Food & Dining",
    "dining": "Food & Dining",
    "snacks": "Food & Dining",
    "restaurant": "Food & Dining",
    "cafe": "Food & Dining",
    "shopping": "Shopping",
    "bills & utilities": "Bills",
    "bills": "Bills",
    "utilities": "Bills",
    "utility": "Bills",
    "electricity": "Bills",
    "broadband": "Bills",
    "wifi": "Bills",
    "recharge": "Recharge",
    "dth": "Recharge",
    "mobile": "Recharge",
    "transportation": "Transport",
    "transport": "Transport",
    "cab": "Transport",
    "metro": "Transport",
    "travel": "Travel",
    "flight": "Travel",
    "hotel": "Travel",
    "train": "Travel",
    "fuel": "Fuel",
    "petrol": "Fuel",
    "diesel": "Fuel",
    "entertainment": "Entertainment",
    "movies": "Entertainment",
    "movie": "Entertainment",
    "health & wellness": "Health",
    "health": "Health",
    "medical": "Health",
    "pharmacy": "Health",
    "groceries": "Groceries",
    "grocery": "Groceries",
    "wallet": "Wallet",
    "rent": "Rent",
    "education": "Education",
    "insurance": "Insurance",
    "jewellery": "Jewellery",
    "jewelry": "Jewellery",
}


def normalize_merchant(name: Any) -> str:
    return " ".join(str(name or "").strip().lower().split())


def resolve_benefit_category(
    txn: Dict[str, Any],
    merchant_rules: Optional[Dict[str, str]] = None,
) -> Tuple[str, str]:
    """Return (benefitCategory, confidence: 'override'|'alias'|'tag'|'fallback')."""
    if txn.get("benefitCategory"):
        return str(txn["benefitCategory"]), "override"

    norm = normalize_merchant(txn.get("to_from"))
    if merchant_rules and norm in merchant_rules:
        return str(merchant_rules[norm]), "override"

    for alias_key, cat in GLOBAL_MERCHANT_ALIASES.items():
        if alias_key in norm:
            return cat, "alias"

    for tag in txn.get("tags") or []:
        t_low = str(tag).strip().lower()
        if t_low in LLM_CATEGORY_MAP:
            return LLM_CATEGORY_MAP[t_low], "tag"

    llm_cat = str(txn.get("category") or "").strip().lower()
    if llm_cat in LLM_CATEGORY_MAP:
        return LLM_CATEGORY_MAP[llm_cat], "fallback"

    return "Other", "fallback"


def _parse_amount(raw: Any) -> float:
    try:
        return float(str(raw).replace(",", "").strip())
    except (TypeError, ValueError):
        return 0.0


def _is_repayment(txn: Dict[str, Any]) -> bool:
    tags = txn.get("tags") or []
    tags_low = {str(t).strip().lower() for t in tags}
    mode = str(txn.get("mode") or "").lower()
    return (
        "CC Repayment" in tags
        or "Ignore" in tags
        or "self transfer" in tags_low
        or "self-transfer" in tags_low
        or mode == "repayment"
    )


def period_key_for(
    period_type: str,
    txn_date: date,
    card_id: str,
    cycle_end: str,
    anniversary_date: Optional[str] = None,
) -> str:
    pt = (period_type or "CYCLE").upper()
    if pt in ("CYCLE", "UNKNOWN"):
        return f"{card_id}:{cycle_end[:7]}"
    if pt == "MONTH":
        return txn_date.isoformat()[:7]
    if pt in ("CALENDAR_QUARTER", "QUARTER"):
        q = (txn_date.month - 1) // 3 + 1
        return f"{txn_date.year}-Q{q}"
    if pt == "CALENDAR_YEAR":
        return str(txn_date.year)
    if pt == "FY":
        fy_start = txn_date.year if txn_date.month >= 4 else txn_date.year - 1
        return f"{fy_start}-{str(fy_start + 1)[-2:]}"
    if pt in ("CARD_YEAR", "CARD_YEAR_BEFORE_RENEWAL"):
        if anniversary_date:
            try:
                anniv = date.fromisoformat(anniversary_date[:10])
                year_idx = txn_date.year - anniv.year
                if (txn_date.month, txn_date.day) < (anniv.month, anniv.day):
                    year_idx -= 1
                return f"{card_id}:anniv-{max(0, year_idx)}"
            except ValueError:
                pass
        return f"{card_id}:year-{txn_date.year}"
    return f"{card_id}:{cycle_end[:7]}"


def _matches_rule(rule: Dict[str, Any], txn: Dict[str, Any], category: str, norm_merchant: str) -> bool:
    match = rule.get("match") or {}
    modes = [m.lower() for m in (match.get("modes") or [])]
    if modes and str(txn.get("mode") or "").lower() not in modes:
        return False

    if match.get("all"):
        return True

    cats = [c.lower() for c in (match.get("categories") or [])]
    merchants = [m.lower() for m in (match.get("merchants") or [])]
    merchant_regex = match.get("merchantRegex")
    keywords = [k.lower() for k in (match.get("labelKeywords") or [])]

    if merchant_regex and norm_merchant:
        try:
            if re.search(str(merchant_regex), norm_merchant, re.IGNORECASE):
                return True
        except re.error:
            pass
    if cats and category.lower() in cats:
        return True
    if merchants and any(m in norm_merchant for m in merchants):
        return True
    if keywords:
        haystack = f"{norm_merchant} {category.lower()} {' '.join(str(t).lower() for t in (txn.get('tags') or []))}"
        if any(kw in haystack for kw in keywords):
            return True

    # Fallback: rule with empty match acts as catch-all only if priority >= 900 or "other" in label
    if not cats and not merchants and not merchant_regex and not keywords:
        lbl = str(rule.get("label") or "").lower()
        if rule.get("priority", 0) >= 900 or "other" in lbl or "all " in lbl:
            return True
    return False


def _is_excluded(exclusions: List[Dict[str, Any]], category: str, txn: Dict[str, Any]) -> bool:
    cat_low = category.lower()
    mode_low = str(txn.get("mode") or "").lower()
    for ex in exclusions:
        applies_to = ex.get("appliesTo") or ["earn"]
        if "earn" not in applies_to:
            continue
        match = ex.get("match") or {}
        ex_cats = [c.lower() for c in (match.get("categories") or [])]
        ex_modes = [m.lower() for m in (match.get("modes") or [])]
        if cat_low in ex_cats or (mode_low and mode_low in ex_modes):
            return True
        if not match and ex.get("text"):
            if cat_low in str(ex.get("text")).lower() and cat_low != "other":
                return True
    return False


def _compute_raw_reward_inr(
    rule: Dict[str, Any],
    amount: float,
    point_value_inr: float,
) -> float:
    earn = rule.get("earn") or {}
    kind = earn.get("kind")
    val = earn.get("value")

    if kind == "percent" and val is not None:
        return round(amount * (float(val) / 100.0), 2)

    if kind == "per_spend":
        points = float(earn.get("points") or val or 0)
        per = float(earn.get("per") or 100)
        if per <= 0:
            return 0.0
        units = math.floor(amount / per) if rule.get("rounding", "floor") == "floor" else (amount / per)
        return round(units * points * point_value_inr, 2)

    if kind == "multiplier" and val is not None:
        # Base 1 point per ₹100 * multiplier * pointValueInr (conservative estimate)
        units = math.floor(amount / 100.0)
        return round(units * float(val) * point_value_inr, 2)

    return 0.0


def evaluate_card_benefits(
    card: Dict[str, Any],
    profile: Optional[Dict[str, Any]],
    transactions: List[Dict[str, Any]],
    merchant_rules: Optional[Dict[str, str]] = None,
    as_of: Optional[date] = None,
) -> Dict[str, Any]:
    """Evaluate statement-cycle rewards, caps, milestones, and fee waiver deterministically."""
    today = as_of or datetime.now(IST).date()
    card_id = card["cardId"]
    billing = card.get("billing") or []
    shift = int(card.get("cutoffShiftDays") or 0)
    latest_rule = cycles.effective_billing_rule(billing, today.isoformat()) or {
        "statementDay": 1,
        "dueRule": dict(cycles.DEFAULT_DUE_RULE),
    }
    statement_day = int(latest_rule.get("statementDay") or 1)
    due_rule = latest_rule.get("dueRule") or dict(cycles.DEFAULT_DUE_RULE)

    recent_wins = cycles.recent_cycles(
        statement_day=statement_day,
        due_rule=due_rule,
        count=6,
        as_of=today,
        cutoff_shift_days=shift,
    )
    current_win = recent_wins[0]
    current_cycle_key = f"{card_id}:{current_win['cycleEnd'][:7]}"

    # Sort transactions ascending by _docId (canonical ISO timestamp)
    ordered_txns = sorted(
        transactions,
        key=lambda t: str(t.get("_docId") or t.get("time") or ""),
    )

    seen_dedupe = set()
    cap_counters: Dict[Tuple[str, str], float] = {}
    cap_meta: Dict[Tuple[str, str], Dict[str, Any]] = {}
    cycle_buckets: Dict[str, Dict[str, Any]] = {
        w["cycleEnd"]: {
            "cycleStart": w["cycleStart"],
            "cycleEnd": w["cycleEnd"],
            "dueDate": w["dueDate"],
            "periodKey": f"{card_id}:{w['cycleEnd'][:7]}",
            "spend": 0.0,
            "eligibleSpend": 0.0,
            "estimatedRewardInr": 0.0,
            "txnCount": 0,
            "ledger": [],
            "uncertainCategoryCount": 0,
            "unmatchedRefunds": [],
        }
        for w in recent_wins
    }

    earn_rules = (profile or {}).get("earnRules") or []
    exclusions = (profile or {}).get("exclusions") or []
    point_value_inr = float(((profile or {}).get("reward") or {}).get("pointValueInr") or 1.0)
    anniversary = card.get("anniversaryDate")

    # Track debits for refund matching
    debit_events: List[Dict[str, Any]] = []
    fee_waiver_spend = 0.0
    total_ytd_reward = 0.0
    total_lifetime_reward = 0.0
    fw_cfg = (profile or {}).get("feeWaiver") or {}
    fw_period_type = fw_cfg.get("period") or "CARD_YEAR"
    current_fw_key = period_key_for(fw_period_type, today, card_id, current_win["cycleEnd"], anniversary)

    for txn in ordered_txns:
        raw_time = txn.get("_docId") or txn.get("time")
        if not raw_time:
            continue
        try:
            txn_d = cycles.parse_ist_date(str(raw_time))
        except Exception:
            if txn.get("time") and raw_time != txn.get("time"):
                try:
                    txn_d = cycles.parse_ist_date(str(txn["time"]))
                except Exception:
                    continue
            else:
                continue

        amount = _parse_amount(txn.get("amount"))
        if amount <= 0:
            continue

        # Deduplicate duplicate SMS when a real refNo is present
        ref_no = str(txn.get("refNo") or "").strip()
        if ref_no and ref_no.upper() not in ("N/A", "NA", "NONE", "NULL"):
            dedupe_key = (ref_no, round(amount, 2), str(raw_time))
            if dedupe_key in seen_dedupe:
                continue
            seen_dedupe.add(dedupe_key)

        txn_type = str(txn.get("type") or "").strip()
        if _is_repayment(txn):
            continue

        txn_iso = txn_d.isoformat()
        matched_win = next(
            (w for w in recent_wins if w["cycleStart"] <= txn_iso <= w["cycleEnd"]),
            None,
        )
        if matched_win is not None:
            cyc_end = matched_win["cycleEnd"]
        else:
            eff_rule = cycles.effective_billing_rule(billing, txn_iso) or latest_rule
            s_day = int(eff_rule.get("statementDay") or statement_day)
            cyc = cycles.cycle_for(txn_d, s_day, cutoff_shift_days=shift)
            cyc_end = cyc["end"]
        cyc_key = f"{card_id}:{cyc_end[:7]}"

        category, confidence = resolve_benefit_category(txn, merchant_rules)
        norm_merchant = normalize_merchant(txn.get("to_from"))
        bucket = cycle_buckets.get(cyc_end)

        if txn_type == "Debit":
            excluded = _is_excluded(exclusions, category, txn)
            raw_reward = 0.0
            granted = 0.0
            matched_rule_id = None
            matched_rule_label = "No matching rule"
            capped_by = None

            if not excluded and earn_rules:
                for rule in earn_rules:
                    if _matches_rule(rule, txn, category, norm_merchant):
                        matched_rule_id = rule["id"]
                        matched_rule_label = rule["label"]
                        raw_reward = _compute_raw_reward_inr(rule, amount, point_value_inr)
                        cap = rule.get("cap")
                        if cap and cap.get("amount"):
                            cap_amt = float(cap["amount"])
                            cap_period = cap.get("period") or "CYCLE"
                            p_key = period_key_for(cap_period, txn_d, card_id, cyc_end, anniversary)
                            c_group = cap.get("group") or rule["id"]
                            counter_key = (c_group, p_key)
                            used = cap_counters.get(counter_key, 0.0)
                            remaining_cap = max(0.0, cap_amt - used)
                            granted = round(min(raw_reward, remaining_cap), 2)
                            cap_counters[counter_key] = round(used + granted, 2)
                            cap_meta[counter_key] = {
                                "group": c_group,
                                "label": rule["label"],
                                "periodKey": p_key,
                                "period": cap_period,
                                "cap": cap_amt,
                                "used": cap_counters[counter_key],
                            }
                            if granted < raw_reward:
                                capped_by = c_group
                        else:
                            granted = raw_reward
                        break

            event = {
                "txnId": txn.get("_docId") or str(raw_time),
                "date": txn_d.isoformat(),
                "merchant": txn.get("to_from") or "Unknown",
                "amount": round(amount, 2),
                "type": "Debit",
                "category": category,
                "categoryConfidence": confidence,
                "ruleId": matched_rule_id,
                "ruleLabel": matched_rule_label,
                "rawRewardInr": raw_reward,
                "grantedRewardInr": granted,
                "cappedBy": capped_by,
                "refNo": ref_no or None,
                "cycleEnd": cyc_end,
                "normMerchant": norm_merchant,
            }
            debit_events.append(event)

            if period_key_for(fw_period_type, txn_d, card_id, cyc_end, anniversary) == current_fw_key:
                if not excluded:
                    fee_waiver_spend += amount

            total_lifetime_reward += granted
            if txn_d.year == today.year:
                total_ytd_reward += granted

            if bucket is not None:
                bucket["spend"] = round(bucket["spend"] + amount, 2)
                if not excluded:
                    bucket["eligibleSpend"] = round(bucket["eligibleSpend"] + amount, 2)
                bucket["estimatedRewardInr"] = round(bucket["estimatedRewardInr"] + granted, 2)
                bucket["txnCount"] += 1
                if confidence == "fallback":
                    bucket["uncertainCategoryCount"] += 1
                bucket["ledger"].append(event)

        elif txn_type == "Credit":
            # Refund matching: by refNo first, else merchant + amount in same/previous cycle
            matched_debit = None
            for ev in reversed(debit_events):
                if ev.get("_reversed"):
                    continue
                if ref_no and ev.get("refNo") == ref_no:
                    matched_debit = ev
                    break
                if ev["normMerchant"] == norm_merchant and abs(ev["amount"] - amount) < 0.01:
                    matched_debit = ev
                    break

            reversal = 0.0
            if matched_debit is not None:
                matched_debit["_reversed"] = True
                reversal = -matched_debit["grantedRewardInr"]
                total_lifetime_reward += reversal
                if str(matched_debit.get("date", "")).startswith(str(today.year)):
                    total_ytd_reward += reversal
            elif bucket is not None:
                bucket["unmatchedRefunds"].append(
                    {
                        "txnId": txn.get("_docId") or str(raw_time),
                        "date": txn_d.isoformat(),
                        "merchant": txn.get("to_from") or "Unknown",
                        "amount": round(amount, 2),
                    }
                )

            if bucket is not None:
                bucket["spend"] = round(max(0.0, bucket["spend"] - amount), 2)
                bucket["estimatedRewardInr"] = round(bucket["estimatedRewardInr"] + reversal, 2)
                bucket["ledger"].append(
                    {
                        "txnId": txn.get("_docId") or str(raw_time),
                        "date": txn_d.isoformat(),
                        "merchant": txn.get("to_from") or "Refund",
                        "amount": round(amount, 2),
                        "type": "Credit",
                        "category": category,
                        "categoryConfidence": confidence,
                        "ruleId": "refund",
                        "ruleLabel": "Refund reversal" if matched_debit else "Unmatched refund",
                        "rawRewardInr": reversal,
                        "grantedRewardInr": reversal,
                        "cappedBy": None,
                    }
                )

    current_bucket = cycle_buckets[current_win["cycleEnd"]]
    current_period_keys = {
        current_cycle_key,
        today.isoformat()[:7],
        f"{today.year}-Q{(today.month - 1) // 3 + 1}",
        str(today.year),
        period_key_for("FY", today, card_id, current_win["cycleEnd"], anniversary),
        period_key_for("CARD_YEAR", today, card_id, current_win["cycleEnd"], anniversary),
    }
    current_caps = [
        v for (_, pk), v in cap_meta.items() if pk in current_period_keys
    ]

    annual_fee = card.get("annualFee")
    if annual_fee is None:
        annual_fee = fw_cfg.get("annualFee")
    if card.get("lifetimeFree"):
        annual_fee = 0.0

    waiver_spend = fw_cfg.get("waiverSpend")
    waived = bool(
        card.get("lifetimeFree")
        or (waiver_spend is not None and fee_waiver_spend >= float(waiver_spend))
    )
    fee_waiver_summary = None
    if waiver_spend is not None or annual_fee is not None:
        w_target = float(waiver_spend) if waiver_spend is not None else 0.0
        fee_waiver_summary = {
            "annualFee": float(annual_fee) if annual_fee is not None else 0.0,
            "waiverSpend": w_target if waiver_spend is not None else None,
            "spent": round(fee_waiver_spend, 2),
            "remaining": round(max(0.0, w_target - fee_waiver_spend), 2) if waiver_spend is not None else None,
            "progressPct": min(100, round((fee_waiver_spend / w_target) * 100)) if w_target > 0 else 0,
            "waived": waived,
        }

    net_fee = 0.0 if waived else float(annual_fee or 0.0)
    net_card_value = round(total_ytd_reward - net_fee, 2)

    cycles_list = [
        {k: v for k, v in cycle_buckets[w["cycleEnd"]].items() if k != "ledger"}
        for w in recent_wins
    ]

    inputs_payload = json.dumps(
        {
            "cardId": card_id,
            "profileId": (profile or {}).get("profileId"),
            "cutoffShiftDays": shift,
            "txnIds": [t.get("_docId") for t in ordered_txns],
            "merchantRules": merchant_rules or {},
        },
        sort_keys=True,
    )
    inputs_hash = hashlib.sha256(inputs_payload.encode("utf-8")).hexdigest()[:16]

    return {
        "cardId": card_id,
        "profileId": (profile or {}).get("profileId"),
        "profileStatus": (profile or {}).get("status", "none"),
        "profileSource": (profile or {}).get("source", {}),
        "reviewFlags": (profile or {}).get("reviewFlags", []),
        "pointValueInr": point_value_inr,
        "currentCycle": current_bucket,
        "cycles": cycles_list,
        "caps": current_caps,
        "feeWaiver": fee_waiver_summary,
        "annualRewardInr": round(max(0.0, total_ytd_reward), 2),
        "lifetimeRewardInr": round(max(0.0, total_lifetime_reward), 2),
        "netCardValueInr": net_card_value,
        "computedAt": datetime.now(timezone.utc).isoformat(),
        "inputsHash": inputs_hash,
    }
