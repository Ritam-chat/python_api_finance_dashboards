import os
import json
import time
from csv import excel
import concurrent.futures

from pyairtable import Api


import firebase_admin
from firebase_admin import credentials
from firebase_admin import firestore
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

cert_candidates = [
    os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"),
    os.path.join(BASE_DIR, 'app_data', 'Cert.json'),
    os.path.join(BASE_DIR, 'app_data', 'cert.json'),
    os.path.join(BASE_DIR, 'SA.json'),
]

db = None

def get_db():
    global db
    if db is not None:
        return db

    # Check if credentials are provided via environment variable
    cert_env = os.environ.get("FIREBASE_CERT_JSON") or os.environ.get("GOOGLE_CREDENTIALS_JSON")
    if cert_env:
        try:
            cred_dict = json.loads(cert_env)
            cred = credentials.Certificate(cred_dict)
            try:
                firebase_admin.get_app()
            except ValueError:
                firebase_admin.initialize_app(cred)
            db = firestore.client()
            return db
        except Exception as e:
            print(f"[ERROR] Failed to initialize Firebase with FIREBASE_CERT_JSON: {e}")

    for p in cert_candidates:
        if p and os.path.exists(p) and os.path.getsize(p) > 0:
            try:
                os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = p
                cred = credentials.Certificate(p)
                try:
                    firebase_admin.get_app()
                except ValueError:
                    firebase_admin.initialize_app(cred)
                db = firestore.client()
                return db
            except Exception as e:
                print(f"[ERROR] Failed to initialize Firebase with {p}: {e}")
                return None

    print(f"[WARNING] Firebase credentials not found or empty in {BASE_DIR}/app_data/Cert.json or SA.json.")
    return None

# Try initializing on startup
get_db()


def update_records(user, records):
    current_db = get_db()
    if current_db is None:
        print("[ERROR] Firebase database not initialized. Cannot update records.")
        return False

    success = True
    now_ms = int(time.time() * 1000)
    batch = current_db.batch()
    for key in records:
        bank, acc, k = key.split('~')
        db_ref = current_db.collection(user).document(bank).collection(acc).document(k)
        payload = {**records[key], "updatedAt": now_ms}
        batch.set(db_ref, payload, merge=True)
    try:
        batch.commit()
        success = True
        invalidate_records_cache()
        # Patch local per-card txn disk/memory cache in-place so edits to older txns reflect immediately
        try:
            import cards as _cards_mod
            for key, fields in records.items():
                parts = key.split('~')
                if len(parts) == 3:
                    _cards_mod.patch_cached_transaction(user, parts[0], parts[1], parts[2], fields)
        except Exception:
            pass
    except Exception as e:
        success = False
        print(f"\n\nError : {e}")

    return success


def import_all_from_xml(records,stash):
    current_db = get_db()
    if current_db is None:
        print("[ERROR] Firebase database not initialized. Cannot import.")
        return False

    success = True
    record_batch = current_db.batch()
    stash_batch = current_db.batch()
    now_ms = int(time.time() * 1000)
    for item in records:
        path = item[0]
        rec_data = {**item[1], "updatedAt": now_ms}
        record_ref = current_db.document(path)
        record_batch.set(record_ref, rec_data)

    for item in stash:
        path = item[0]
        json = item[1]
        stash_ref = current_db.document(path)
        stash_batch.set(stash_ref,json)

    try:
        record_batch.commit()
        rec_success = True
    except Exception as e:
        rec_success = False
        print(f"\n\nRec Error : {e}")

    try:
        stash_batch.commit()
        sts_success = True
    except Exception as e:
        sts_success = False
        print(f"\n\nsts Error : {e}")

    return sts_success and rec_success

EXCLUDE_BANKS = {
    'Memo',
    'Settings',
    'userInfo',
    'Stash',
    'Cards',
    'Statements',
    'BenefitAggregates',
    'BenefitUsage',
    'RewardReconciliation',
    'MerchantRules',
    'Offers',
}

_RECORDS_CACHE = {}
_CACHE_TIMESTAMP = 0
CACHE_TTL = 0  # Always read fresh from Firestore across serverless instances; _RECORDS_CACHE is kept as quota-error fallback

def invalidate_records_cache():
    global _CACHE_TIMESTAMP
    _CACHE_TIMESTAMP = 0

def get_all_records(user='Ritam', since=None):
    global _RECORDS_CACHE, _CACHE_TIMESTAMP

    # Return cached data if fresh (only when full fetch requested)
    if not since and _RECORDS_CACHE and (time.time() - _CACHE_TIMESTAMP < CACHE_TTL):
        return _RECORDS_CACHE

    current_db = get_db()
    if current_db is None:
        print(f"[ERROR] Firebase database not initialized. Please copy your Firebase service account key to {BASE_DIR}/app_data/Cert.json")
        return _RECORDS_CACHE or {}

    since_ms = None
    since_iso = None
    if since:
        try:
            from datetime import datetime, timezone, timedelta
            ist = timezone(timedelta(hours=5, minutes=30))
            ms = float(since)
            if ms < 1e12:
                ms = ms * 1000.0
            since_ms = int(ms)
            since_iso = datetime.fromtimestamp(ms / 1000.0, tz=ist).strftime("%Y-%m-%dT%H:%M:%S")
        except Exception:
            since_ms = None
            since_iso = None

    # Quick probe with 2.0s deadline to fail fast if Firestore quota is exceeded
    try:
        from google.api_core.retry import Retry
        current_db.collection(user).document('AXIS').get(retry=Retry(maximum=1.0, deadline=2.0), timeout=2.0)
    except Exception as e:
        if 'Quota' in str(e) or 'ResourceExhausted' in str(e) or '429' in str(e):
            print(f"[WARNING] Firestore read quota exceeded on Firebase project: {e}")
            return _RECORDS_CACHE or {}

    json_data = {}

    def fetch_collection(bank_name, coll_ref):
        coll_id = coll_ref.id
        docs = {}
        if since_ms is not None and since_iso:
            from google.cloud.firestore_v1.field_path import FieldPath
            from google.cloud.firestore_v1.base_query import FieldFilter
            # 1) Records created/updated/backfilled after last sync (regardless of txn date)
            for transaction in coll_ref.where(filter=FieldFilter('updatedAt', '>=', since_ms)).stream():
                if transaction.exists:
                    docs[transaction.id] = transaction.to_dict()
            # 2) Legacy records without updatedAt whose docId is >= since_iso
            for transaction in coll_ref.where(FieldPath.document_id(), '>=', coll_ref.document(since_iso)).stream():
                if transaction.exists and transaction.id not in docs:
                    docs[transaction.id] = transaction.to_dict()
        else:
            for transaction in coll_ref.stream():
                if transaction.exists:
                    docs[transaction.id] = transaction.to_dict()
        return bank_name, coll_id, docs

    try:
        tasks = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            for bank in current_db.collection(user).list_documents():
                bank_name = bank.id
                if bank_name in EXCLUDE_BANKS:
                    continue
                for acc in bank.collections():
                    tasks.append(executor.submit(fetch_collection, bank_name, acc))

            for future in concurrent.futures.as_completed(tasks):
                try:
                    bname, acc_id, docs = future.result()
                    if bname not in json_data:
                        json_data[bname] = {}
                    json_data[bname][acc_id] = docs
                except Exception as e:
                    print(f"[ERROR] Failed fetching subcollection: {e}")

        if json_data and not since_iso:
            _RECORDS_CACHE = json_data
            _CACHE_TIMESTAMP = time.time()
        return json_data or _RECORDS_CACHE or {}
    except Exception as e:
        print(f"[ERROR] Firestore error in get_all_records: {e}")
        return _RECORDS_CACHE or {}


def reconcile_deleted_records(user: str, window_start: str, client_counts: dict) -> dict:
    """
    Use Firestore count() (~1 read per subcollection) to detect direct DB deletions.
    Only fetches IDs (.select([])) for subcollections where server_count < client_count.
    """
    current_db = get_db()
    if current_db is None or not window_start or not isinstance(client_counts, dict):
        return {}

    from google.cloud.firestore_v1.field_path import FieldPath

    valid_ids_by_account = {}
    for acct_key, client_count in client_counts.items():
        if "/" not in acct_key:
            continue
        bank_name, acc_id = acct_key.split("/", 1)
        if bank_name in EXCLUDE_BANKS:
            continue
        try:
            coll_ref = current_db.collection(user).document(bank_name).collection(acc_id)
            agg = coll_ref.where(FieldPath.document_id(), ">=", coll_ref.document(window_start)).count().get()
            server_count = agg[0][0].value if agg and agg[0] else 0
            if server_count < int(client_count):
                live_ids = [
                    d.id
                    for d in coll_ref.where(FieldPath.document_id(), ">=", coll_ref.document(window_start)).select([]).stream()
                ]
                valid_ids_by_account[acct_key] = live_ids
                try:
                    import cards as _cards
                    _cards.prune_cached_transactions(user, bank_name, acc_id, window_start, set(live_ids))
                except Exception:
                    pass
        except Exception as e:
            print(f"[WARNING] reconcile_deleted_records failed for {acct_key}: {e}")

    return valid_ids_by_account


def add_to_stash(path, data):
    current_db = get_db()
    if current_db is None:
        print("[ERROR] Firebase database not initialized.")
        return False

    payload = {**data}
    if "updatedAt" not in payload:
        payload["updatedAt"] = int(time.time() * 1000)
    current_db.document(path).set(payload)
    return True


def get_stash_items(user='Ritam', since=None):
    current_db = get_db()
    if current_db is None:
        return []

    since_ms = 0
    if since:
        try:
            since_ms = int(float(since))
        except Exception:
            since_ms = 0

    items = []
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter
        stash_doc = current_db.collection(user).document('Stash')
        for sc in stash_doc.collections():
            query = sc.where(filter=FieldFilter('updatedAt', '>', since_ms)) if since_ms > 0 else sc
            for doc in query.stream():
                if not doc.exists:
                    continue
                d = doc.to_dict() or {}
                upd = d.get('updatedAt')
                if not upd:
                    try:
                        from datetime import datetime, timezone, timedelta
                        ist = timezone(timedelta(hours=5, minutes=30))
                        upd = int(datetime.fromisoformat(doc.id[:19]).replace(tzinfo=ist).timestamp() * 1000)
                    except Exception:
                        upd = 0
                items.append({
                    'id': doc.id,
                    'address': sc.id,
                    'raw': d.get('raw', ''),
                    'skip_reason': d.get('skip_reason', ''),
                    'readable_date': d.get('readable_date') or doc.id,
                    'user': d.get('user', user),
                    'updatedAt': upd,
                })
    except Exception as e:
        print(f"[ERROR] get_stash_items failed: {e}")
    items.sort(key=lambda x: (str(x.get('id') or ''), x.get('updatedAt', 0)), reverse=True)
    return items


def delete_stash_item(user, address, doc_id):
    current_db = get_db()
    if current_db is None or not address or not doc_id:
        return False
    try:
        current_db.collection(user).document('Stash').collection(address).document(doc_id).delete()
        return True
    except Exception as e:
        print(f"[ERROR] delete_stash_item failed: {e}")
        return False


def update_stash_item(user, address, doc_id, data):
    current_db = get_db()
    if current_db is None or not address or not doc_id:
        return False
    try:
        payload = {**(data or {}), 'updatedAt': int(time.time() * 1000)}
        current_db.collection(user).document('Stash').collection(address).document(doc_id).set(payload, merge=True)
        return True
    except Exception as e:
        print(f"[ERROR] update_stash_item failed: {e}")
        return False


def clear_stash(user='Ritam'):
    current_db = get_db()
    if current_db is None:
        return False
    try:
        stash_doc = current_db.collection(user).document('Stash')
        for sc in stash_doc.collections():
            batch = current_db.batch()
            count = 0
            for doc in sc.stream():
                batch.delete(doc.reference)
                count += 1
                if count % 400 == 0:
                    batch.commit()
                    batch = current_db.batch()
            if count % 400 != 0:
                batch.commit()
        return True
    except Exception as e:
        print(f"[ERROR] clear_stash failed: {e}")
        return False

def find_duplicate_record(user, bank_name, account, time_id, transaction):
    """
    Crosscheck +/- 10 min window around time_id for an existing record matching
    amount + (refNo OR vendor name). Returns existing doc_id if found, else None.
    """
    current_db = get_db()
    if current_db is None or not time_id:
        return None
    try:
        from datetime import datetime, timedelta, timezone
        from google.cloud.firestore_v1.field_path import FieldPath

        ist = timezone(timedelta(hours=5, minutes=30))
        dt = datetime.fromisoformat(str(time_id)[:19]).replace(tzinfo=ist)
        start_iso = (dt - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S")
        end_iso = (dt + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S")

        new_amt = float(str(transaction.get("amount") or "0").replace(",", ""))
        new_ref = str(transaction.get("refNo") or "").strip().upper()
        if new_ref in ("", "N/A", "NA", "NONE", "NULL"):
            new_ref = ""
        new_vendor = str(transaction.get("to_from") or "").strip().lower()

        coll = current_db.collection(user).document(bank_name).collection(str(account))
        query = (
            coll.where(FieldPath.document_id(), ">=", coll.document(start_iso))
            .where(FieldPath.document_id(), "<=", coll.document(end_iso))
        )
        for doc in query.stream():
            if not doc.exists:
                continue
            d = doc.to_dict() or {}
            try:
                old_amt = float(str(d.get("amount") or "0").replace(",", ""))
            except Exception:
                continue
            if abs(old_amt - new_amt) > 0.01:
                continue

            old_ref = str(d.get("refNo") or "").strip().upper()
            if old_ref in ("", "N/A", "NA", "NONE", "NULL"):
                old_ref = ""
            if new_ref and old_ref and new_ref == old_ref:
                return doc.id

            old_vendor = str(d.get("to_from") or "").strip().lower()
            if new_vendor and old_vendor:
                v_new = "".join(c for c in new_vendor if c.isalnum() or c.isspace()).strip()
                v_old = "".join(c for c in old_vendor if c.isalnum() or c.isspace()).strip()
                if v_new and v_old and (v_new in v_old or v_old in v_new or v_new.split()[0] == v_old.split()[0]):
                    return doc.id
            elif doc.id == time_id:
                return doc.id
    except Exception as e:
        print(f"[WARNING] find_duplicate_record failed: {e}")
    return None


def add_record(path, data):
    current_db = get_db()
    if current_db is None:
        print("[ERROR] Firebase database not initialized.")
        return False

    payload = {**data, "updatedAt": int(time.time() * 1000)}
    current_db.document(path).set(payload)
    invalidate_records_cache()
    return True


def get_settings(user='Ritam'):
    current_db = get_db()
    if current_db is None:
        return {}

    try:
        from google.api_core.retry import Retry
        doc_ref = current_db.collection(user).document('Settings')
        doc = doc_ref.get(retry=Retry(maximum=1.0, deadline=2.0), timeout=2.0)
        if doc.exists:
            return doc.to_dict()
    except Exception as e:
        print(f"[WARNING] Settings fetch error: {e}")
        return {}
    return {}

def update_settings(user, data):
    current_db = get_db()
    if current_db is None:
        return False

    doc_ref = current_db.collection(user).document('Settings')
    try:
        doc_ref.set(data, merge=True)
        return True
    except Exception as e:
        print(f"Settings Error: {e}")
        return False


def decrypt(encrypted_message, key):
    key_int = int(''.join(str(ord(c)) for c in key))
    decrypted = ""
    for char in encrypted_message:
        if char.isalpha():
            if char.islower():
                decrypted += chr((ord(char) - ord('a') - key_int) % 26 + ord('a'))
            else:
                decrypted += chr((ord(char) - ord('A') - key_int) % 26 + ord('A'))
        else:
            decrypted += char
    return decrypted

def verify_creds(username, password):
    current_db = get_db()
    if not current_db or not username:
        return False
    try:
        from google.api_core.retry import Retry
        doc_ref = current_db.collection(username).document('userInfo')
        doc = doc_ref.get(retry=Retry(maximum=1.0, deadline=2.0), timeout=2.0)
        if doc.exists:
            stored_pw = doc.to_dict().get('password', '')
            if decrypt(stored_pw, username) == password:
                return True
    except Exception as e:
        print(f"[WARNING] verify_creds error: {e}")
        return False
    return False

if __name__ == '__main__':
    ## Show getting certain records
    print("Started")