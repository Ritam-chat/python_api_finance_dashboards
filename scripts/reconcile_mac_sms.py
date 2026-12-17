#!/usr/bin/env python3
"""Reconcile Mac Messages (chat.db) against existing Finance Tracker transactions.

Step 1 (local cleanup + dedup):
  python Backend/scripts/reconcile_mac_sms.py --days 60 --dry-run

Step 2 (save queue to Backend/app_data/missed_sms_queue.json):
  python Backend/scripts/reconcile_mac_sms.py --days 60

Step 3 (later, push remaining queue to /add-record with "Missed" tag):
  python Backend/scripts/reconcile_mac_sms.py --push --local
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from import_from_mac_messages import APPLE_EPOCH_OFFSET, KNOWN_BANK_HINTS, decode_attributed_body  # noqa: E402
from llm_parser import should_skip  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))
APP_DATA_DIR = os.path.join(BACKEND_DIR, "app_data")
QUEUE_PATH = os.path.join(APP_DATA_DIR, "missed_sms_queue.json")
DRY_RUN_PATH = os.path.join(APP_DATA_DIR, "reconcile_dry_run.json")

NON_TXN_PATTERNS = re.compile(
    r"\b("
    r"otp|one\s*time\s*password|verification\s*code|cvv|pin\b|"
    r"statement\s*(is\s*)?(generated|ready)|total\s*due|min\s*due|minimum\s*due|"
    r"payment\s*due|due\s*date|is\s*due\s*(on|in)|bill\s*for\s*\w+\s*generated|"
    r"auto[-\s]*debit\s*reminder|upcoming\s*bill|pay\s*now!|"
    r"new\s*bill\s*alert|smartpay\s*scheduled|smartpay\s*stopped|will\s*auto[-\s]*debit|will\s*not\s*debit|"
    r"declined|failed|unsuccessful|could\s*not\s*be\s*processed|"
    r"credit\s*limit\s*increase|increase\s*limit|spending\s*power|upgrade\s*your\s*card|pre[-\s]*approved|"
    r"access\s*loan|providing\s*consent|require\s*consent|authorize\s*the\s*transfer|"
    r"incomplete\s*application|confirm\s*(your\s*)?(emi\s*)?tenure|for\s*loan\s*of|"
    r"ready\s*for\s*disbursal|verify\s*the\s*disbursal|initiate\s*disbursal|"
    r"emi\s*facility|convert\s*(it|your\s*credit\s*card\s*outstanding.*)?\s*into\s*emi|"
    r"kyc|e-kyc|reward\s*points\s*expir|offer\s*valid|cashback\s*offer|"
    r"requested\s*by|collect\s*request|mandate\s*created"
    r")\b",
    re.IGNORECASE,
)

AMOUNT_RE = re.compile(
    r"(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)

REFNO_RE = re.compile(
    r"(?:ref(?:\s*no\.?|\s*id)?|utr|rrn|txn\s*id)[:\s#-]*([A-Za-z0-9]{6,22})",
    re.IGNORECASE,
)


def _extract_amount(body: str) -> Optional[float]:
    m = AMOUNT_RE.search(body)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def _extract_refno(body: str) -> Optional[str]:
    m = REFNO_RE.search(body)
    return m.group(1).strip().upper() if m else None


def _parse_iso_epoch(raw: str) -> Optional[float]:
    if not raw:
        return None
    s = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.timestamp()
    except ValueError:
        return None


def load_local_existing_txns(user: str) -> List[Dict[str, Any]]:
    """Load existing transactions from Backend/app_data/txns_{user}_*.json."""
    pattern = os.path.join(APP_DATA_DIR, f"txns_{user}_*.json")
    all_txns: List[Dict[str, Any]] = []
    for path in glob.glob(pattern):
        try:
            with open(path, "r", encoding="utf-8") as f:
                items = json.load(f)
            if isinstance(items, list):
                for item in items:
                    epoch = _parse_iso_epoch(str(item.get("_docId") or ""))
                    try:
                        amt = float(str(item.get("amount", "")).replace(",", ""))
                    except ValueError:
                        amt = None
                    ref = str(item.get("refNo") or "").strip().upper()
                    if ref in ("N/A", "NA", "NONE", "NULL"):
                        ref = ""
                    all_txns.append(
                        {
                            "docId": item.get("_docId"),
                            "epoch": epoch,
                            "amount": amt,
                            "refNo": ref,
                            "merchant": item.get("to_from"),
                        }
                    )
        except Exception:
            continue
    return all_txns


def load_remote_existing_txns(user: str, base_url: str, from_dt: datetime) -> List[Dict[str, Any]]:
    """Fetch all accounts (Credit Card + Savings) since from_dt via GET /records."""
    since_ms = int(from_dt.timestamp() * 1000)
    url = f"{base_url}/records?uname=ritariya&key=210102&since={since_ms}"
    req = urllib.request.Request(url, headers={"user": user}, method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    txns: List[Dict[str, Any]] = []
    if not isinstance(data, dict):
        return txns
    for _bank, accounts in data.items():
        if not isinstance(accounts, dict):
            continue
        for _acc, docs in accounts.items():
            if not isinstance(docs, dict):
                continue
            for doc_id, item in docs.items():
                if not isinstance(item, dict):
                    continue
                epoch = _parse_iso_epoch(str(doc_id))
                try:
                    amt = float(str(item.get("amount", "")).replace(",", ""))
                except ValueError:
                    amt = None
                ref = str(item.get("refNo") or "").strip().upper()
                if ref in ("N/A", "NA", "NONE", "NULL"):
                    ref = ""
                txns.append(
                    {
                        "docId": doc_id,
                        "epoch": epoch,
                        "amount": amt,
                        "refNo": ref,
                        "merchant": item.get("to_from"),
                    }
                )
    return txns


def is_duplicate_txn(
    sms_epoch: float,
    sms_amount: Optional[float],
    sms_refno: Optional[str],
    existing: List[Dict[str, Any]],
    tolerance_seconds: int = 300,
) -> Optional[str]:
    """Return match reason if SMS matches an existing transaction, else None."""
    for ex in existing:
        if sms_refno and ex.get("refNo") and sms_refno == ex["refNo"]:
            return f"refNo:{sms_refno}"
        if (
            sms_amount is not None
            and ex.get("amount") is not None
            and ex.get("epoch") is not None
            and abs(sms_amount - ex["amount"]) <= 0.5
            and abs(sms_epoch - ex["epoch"]) <= tolerance_seconds
        ):
            return f"amt+time({ex['amount']}@{ex['docId']})"
    return None


def read_mac_messages(db_path: str, from_dt: datetime, to_dt: datetime) -> List[Dict[str, Any]]:
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"Messages DB not found at {db_path}")

    # Apple Cocoa nanoseconds since 2001-01-01 UTC
    start_ns = int((from_dt.timestamp() - APPLE_EPOCH_OFFSET) * 1_000_000_000)
    end_ns = int((to_dt.timestamp() - APPLE_EPOCH_OFFSET) * 1_000_000_000)

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.OperationalError as e:
        raise PermissionError(
            f"Cannot open {db_path} ({e}). On macOS, grant Full Disk Access to Terminal "
            f"or run: cp ~/Library/Messages/chat.db /tmp/chat.db && python Backend/scripts/reconcile_mac_sms.py --db /tmp/chat.db --dry-run"
        ) from e
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            m.date,
            COALESCE(h.id, ''),
            m.text,
            m.attributedBody
        FROM message m
        LEFT JOIN handle h ON m.handle_id = h.ROWID
        WHERE m.is_from_me = 0
          AND m.date >= ?
          AND m.date <= ?
        ORDER BY m.date ASC
        """,
        (start_ns, end_ns),
    )

    rows: List[Dict[str, Any]] = []
    for raw_date, sender, text, attr_body in cur.fetchall():
        body = (text or "").strip()
        if not body and attr_body:
            body = decode_attributed_body(attr_body)
        if not body:
            continue
        unix_ts = (raw_date / 1_000_000_000) + APPLE_EPOCH_OFFSET
        dt_ist = datetime.fromtimestamp(unix_ts, tz=IST)
        rows.append(
            {
                "address": sender.strip(),
                "body": body,
                "epoch": unix_ts,
                "iso_ist": dt_ist.strftime("%Y-%m-%dT%H:%M:%S"),
                "readable_date": dt_ist.strftime("%d/%m/%y %I:%M %p"),
            }
        )
    conn.close()
    return rows


def is_bank_sender(address: str) -> bool:
    up = address.upper().strip()
    if up.endswith("-P"):
        return False
    return any(hint in up for hint in KNOWN_BANK_HINTS)


def reconcile(
    user: str,
    db_path: str,
    from_dt: datetime,
    to_dt: datetime,
    dry_run: bool,
    fetch_all_url: Optional[str] = None,
) -> List[Dict[str, Any]]:
    messages = read_mac_messages(db_path, from_dt, to_dt)
    existing = load_local_existing_txns(user)
    if fetch_all_url:
        try:
            remote_txns = load_remote_existing_txns(user, fetch_all_url, from_dt)
            seen_ids = {e.get("docId") for e in existing if e.get("docId")}
            for rt in remote_txns:
                if rt.get("docId") not in seen_ids:
                    existing.append(rt)
        except Exception as e:
            print(f"[WARNING] Could not fetch remote records ({e}); using local cache only.")

    bank_msgs = 0
    skipped_non_txn = 0
    skipped_no_amt = 0
    deduped = 0
    seen_bodies = set()
    missing: List[Dict[str, Any]] = []

    for msg in messages:
        if not is_bank_sender(msg["address"]):
            continue
        bank_msgs += 1

        skip, reason = should_skip(msg["address"], msg["body"], None)
        if skip or NON_TXN_PATTERNS.search(msg["body"]):
            skipped_non_txn += 1
            continue

        amt = _extract_amount(msg["body"])
        if amt is None or amt <= 0:
            skipped_no_amt += 1
            continue

        norm_body = " ".join(msg["body"].split())
        if norm_body in seen_bodies:
            deduped += 1
            continue
        seen_bodies.add(norm_body)

        refno = _extract_refno(msg["body"])
        dup_reason = is_duplicate_txn(msg["epoch"], amt, refno, existing)
        if dup_reason:
            deduped += 1
            continue

        missing.append(
            {
                "address": msg["address"],
                "readable_date": msg["readable_date"],
                "iso_ist": msg["iso_ist"],
                "amount": amt,
                "refNo": refno,
                "body": msg["body"],
            }
        )

    print(f"Window: {from_dt.strftime('%Y-%m-%d')} -> {to_dt.strftime('%Y-%m-%d')}")
    print(f"Local existing txns loaded: {len(existing)}")
    print(f"Total incoming SMS in window: {len(messages)}")
    print(f"  Bank/card SMS: {bank_msgs}")
    print(f"  Filtered (non-txn/OTP/promo/statement): {skipped_non_txn}")
    print(f"  Filtered (no rupee amount): {skipped_no_amt}")
    print(f"  Already in app (deduped): {deduped}")
    print(f"  Missing transactional SMS: {len(missing)}")
    print("-" * 60)

    for idx, item in enumerate(missing[:50], 1):
        snippet = item["body"].replace("\n", " ")[:90]
        print(f"{idx:2d}. [{item['readable_date']}] {item['address']} | ₹{item['amount']:.2f} | {snippet}")
    if len(missing) > 25:
        print(f"... and {len(missing) - 25} more.")

    os.makedirs(APP_DATA_DIR, exist_ok=True)
    if not dry_run:
        with open(QUEUE_PATH, "w", encoding="utf-8") as f:
            json.dump(missing, f, indent=2)
        print(f"\nSaved {len(missing)} missed SMS to {QUEUE_PATH}")
    else:
        with open(DRY_RUN_PATH, "w", encoding="utf-8") as f:
            json.dump(missing, f, indent=2)
        print(f"\n[DRY-RUN] Saved {len(missing)} preview SMS to {DRY_RUN_PATH} (not queued/pushed).")

    return missing


def push_queue(user: str, base_url: str, delay_sec: float = 0.6) -> None:
    if not os.path.exists(QUEUE_PATH):
        print(f"Queue file not found: {QUEUE_PATH}. Run without --push first.")
        return
    with open(QUEUE_PATH, "r", encoding="utf-8") as f:
        queue = json.load(f)

    print(f"Pushing {len(queue)} missed SMS to {base_url}/add-record ...")
    for idx, item in enumerate(queue, 1):
        payload = json.dumps(
            {
                "address": item["address"],
                "body": item["body"],
                "readable_date": item["readable_date"],
                "tags": ["Missed"],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/add-record",
            data=payload,
            headers={"Content-Type": "application/json", "user": user},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                print(f"[{idx}/{len(queue)}] {item['readable_date']} ₹{item['amount']} -> {res.get('message')}")
        except Exception as e:
            print(f"[{idx}/{len(queue)}] ERROR: {e}")
        time.sleep(delay_sec)


def main() -> None:
    parser = argparse.ArgumentParser(description="Clean up and reconcile missed Mac Messages SMS.")
    parser.add_argument("--user", default="Ritam")
    parser.add_argument("--days", type=int, default=60, help="Lookback days (default: 60)")
    parser.add_argument("--from-date", help="YYYY-MM-DD")
    parser.add_argument("--to-date", help="YYYY-MM-DD")
    parser.add_argument("--db", default=os.path.expanduser("~/Library/Messages/chat.db"))
    parser.add_argument("--dry-run", action="store_true", help="Preview only; do not write queue or push")
    parser.add_argument("--fetch-all", action="store_true", help="Also fetch Savings + CC records from /records?since= to dedupe all accounts")
    parser.add_argument("--push", action="store_true", help="Push saved missed_sms_queue.json to /add-record")
    parser.add_argument("--local", action="store_true", help="Use http://127.0.0.1:5001 (default)")
    parser.add_argument("--prod", action="store_true", help="Use https://finance---api.vercel.app")
    args = parser.parse_args()

    url = "https://finance---api.vercel.app" if args.prod else "http://127.0.0.1:5001"

    if args.push:
        push_queue(args.user, url)
        return

    now_ist = datetime.now(IST)
    to_dt = datetime.strptime(args.to_date, "%Y-%m-%d").replace(tzinfo=IST, hour=23, minute=59, second=59) if args.to_date else now_ist
    from_dt = datetime.strptime(args.from_date, "%Y-%m-%d").replace(tzinfo=IST) if args.from_date else (to_dt - timedelta(days=args.days))

    reconcile(
        args.user,
        args.db,
        from_dt,
        to_dt,
        dry_run=args.dry_run,
        fetch_all_url=url if args.fetch_all else None,
    )


if __name__ == "__main__":
    main()
