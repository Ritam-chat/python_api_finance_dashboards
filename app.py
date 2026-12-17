from flask import Flask, jsonify, request
from flask_restful import Api, Resource
from flasgger import Swagger
import re
import urllib.parse
from datetime import datetime

import fb_manager
import cards
from benefits import routes as benefit_routes
from formatter import get_msg_to_json
from llm_parser import should_skip, scrub_sms, parse_with_llm, reconstruct, detect_bank
from flask_cors import CORS, cross_origin

app = Flask(__name__)
CORS(app)
api = Api(app)

swagger = Swagger(app)
#
# class UppercaseText(Resource):
#     def get(self):
#         """
#         This method responds to the GET request for this endpoint and returns the data in uppercase.
#         ---
#         tags:
#         - Text Processing
#         parameters:
#             - name: text
#               in: query
#               type: string
#               required: true
#               description: The text to be converted to uppercase
#         responses:
#             200:
#                 description: A successful GET request
#                 content:
#                     application/json:
#                       schema:
#                         type: object
#                         properties:
#                             text:
#                                 type: string
#                                 description: The text in uppercase
#         """
#         text = request.args.get('text')
#
#         return jsonify({"text": text.upper()})
#
class Records(Resource):
    def get(self):
        """
        This method responds to the GET request for returning a number of books.
        ---
        tags:
        - Records
        parameters:
            - name: count
              in: query
              type: integer
              required: false
              description: The number of books to return
            - name: sort
              in: query
              type: string
              enum: ['ASC', 'DESC']
              required: false
              description: Sort order for the books
        responses:
            200:
                description: A successful GET request
                schema:
                    type: object
                    properties:
                        books:
                            type: array
                            items:
                                type: object
                                properties:
                                    title:
                                        type: string
                                        description: The title of the book
                                    author:
                                        type: string
                                        description: The author of the book
        """

        name = request.args.get('uname')
        key = request.args.get('key')
        since = request.args.get('since')
        user = request.headers.get('user', 'Ritam')
        if name == 'ritariya' and key == '210102':
            books = fb_manager.get_all_records(user, since=since)
        else:
            return "Unable to Authenticate", 500 
        return books, 200


class ReconcileRecords(Resource):
    def post(self):
        """
        Detect directly deleted Firestore documents using count() per subcollection.
        """
        name = request.args.get('uname')
        key = request.args.get('key')
        if name != 'ritariya' or key != '210102':
            return {"message": "Unable to Authenticate"}, 401
        user = request.headers.get('user', 'Ritam')
        payload = request.get_json(silent=True) or {}
        window_start = str(payload.get('windowStart') or '').strip()
        counts = payload.get('counts') or {}
        valid_ids = fb_manager.reconcile_deleted_records(user, window_start, counts)
        return {"validIdsByAccount": valid_ids}, 200


class UpdateRecords(Resource):
    def post(self):
        """
        This method responds to the GET request for returning a number of books.
        ---
        tags:
        - Records
        parameters:
            - name: count
              in: query
              type: integer
              required: false
              description: The number of books to return
            - name: sort
              in: query
              type: string
              enum: ['ASC', 'DESC']
              required: false
              description: Sort order for the books
        responses:
            200:
                description: A successful GET request
                schema:
                    type: object
                    properties:
                        books:
                            type: array
                            items:
                                type: object
                                properties:
                                    title:
                                        type: string
                                        description: The title of the book
                                    author:
                                        type: string
                                        description: The author of the book
        """

        data = request.json

        if 'user' in request.headers:
           user = request.headers['user']
        else:
            user = 'Ritam'

        success = fb_manager.update_records(user , data)

        if success:
            return {"message": "Record added successfully"}, 200
        else:
            return {"message": "Failed to add record"}, 500


def _extract_gps(data: dict) -> str:
    """Extract GPS coordinates from request payload in 'Lat, Long' format."""
    raw_gps = data.get('gps')
    if isinstance(raw_gps, str) and raw_gps.strip():
        parts = [p.strip() for p in raw_gps.split(',') if p.strip()]
        if len(parts) == 2:
            return f"{parts[0]}, {parts[1]}"
        return raw_gps.strip()

    lat = data.get('lat') or data.get('latitude')
    lon = data.get('long') or data.get('lng') or data.get('longitude')
    if lat is not None and lon is not None and str(lat).strip() and str(lon).strip():
        return f"{str(lat).strip()}, {str(lon).strip()}"
    return ""


class AddRecord(Resource):
    def post(self):
        data = request.json
        if not data:
            return {"message": "Empty body"}, 400

        address = data.get('address', '')
        body = data.get('body', '')
        readable_date = data.get('readable_date', '')
        user = request.headers.get('user', 'Ritam')
        
        try:
            time_id = str(datetime.strptime(readable_date, "%d/%m/%y %I:%M %p").isoformat())
        except:
             # Fallback timestamp logic if unparseable
            time_id = readable_date.replace('/', '-').replace(' ', '_')

        # Fetch User Settings
        settings = fb_manager.get_settings(user)
        configured_banks = settings.get('configuredBanks', [])

        # Validate Bank Presence (dynamically checking user's configured banks)
        bank_name = detect_bank(address, configured_banks)
        bank_configured = any(b.get('bankName', '').upper() == bank_name.upper() for b in configured_banks)
        
        if not bank_configured:
            stash_data = {"raw": body, "skip_reason": "needs_review_not_configured", "readable_date": readable_date, "user": user}
            fb_manager.add_to_stash(f"{user}/Stash/{address}/{time_id}", stash_data)
            return {"message": "Skipped: needs_review_not_configured"}, 200

        # Stage 1: Pre-validation (whitelisting user's configured banks)
        skip, reason = should_skip(address, body, configured_banks)
        if skip:
            stash_data = {"raw": body, "skip_reason": reason, "readable_date": readable_date, "user": user}
            fb_manager.add_to_stash(f"{user}/Stash/{address}/{time_id}", stash_data)
            return {"message": f"Skipped: {reason}"}, 200

        # Stage 2: Scrub
        scrubbed_body, tokens = scrub_sms(body)

        # Stage 3: LLM parse
        llm_result = parse_with_llm(scrubbed_body, address, readable_date)

        if llm_result is None:
            # LLM call failed — fallback
            stash_data = {"raw": body, "skip_reason": "llm_error", "readable_date": readable_date, "user": user}
            fb_manager.add_to_stash(f"{user}/Stash/{address}/{time_id}", stash_data)
            return {"message": "Stashed: LLM error"}, 200

        if not llm_result.get("is_transaction"):
            stash_data = {"raw": body, "skip_reason": "llm_classified_non_transaction", "readable_date": readable_date, "user": user}
            fb_manager.add_to_stash(f"{user}/Stash/{address}/{time_id}", stash_data)
            return {"message": "Skipped: not a transaction"}, 200

        # Reconstruct
        transaction = reconstruct(llm_result, tokens)
        if re.search(r'@\s*UPI[_\s]', body or "", re.IGNORECASE):
            transaction["mode"] = "UPI"
            t_tags = list(transaction.get("tags") or [])
            if not any(str(t).strip().upper() == "UPI" for t in t_tags):
                t_tags.append("UPI")
            transaction["tags"] = t_tags
        # Auto-tag Self Transfer when payee/recipient matches user's name on bank/UPI transfers
        user_tokens = [w for w in str(user or "").strip().split() if len(w) >= 3]
        tf_val = str(transaction.get("to_from") or "")
        mode_low = str(transaction.get("mode") or "").strip().lower()
        if user_tokens and tf_val and mode_low in ("", "upi", "net banking", "bank", "transfer"):
            if any(re.search(rf'\b{re.escape(tok)}\b', tf_val, re.IGNORECASE) for tok in user_tokens):
                t_tags = list(transaction.get("tags") or [])
                if not any(str(t).strip().lower() in ("self transfer", "self-transfer", "self") for t in t_tags):
                    t_tags.append("Self Transfer")
                transaction["tags"] = t_tags
        extra_tags = data.get("tags") or []
        if isinstance(extra_tags, list) and extra_tags:
            existing_tags = list(transaction.get("tags") or [])
            for t in extra_tags:
                ts = str(t).strip()
                if ts and ts not in existing_tags:
                    existing_tags.append(ts)
            transaction["tags"] = existing_tags
        gps = _extract_gps(data)
        if gps:
            transaction["gps"] = gps
        elif "gps" not in transaction:
            transaction["gps"] = ""
        account = str(transaction.get("account") or "UNKNOWN").strip()
        if account.isdigit() and len(account) > 4:
            account = account[-4:]
            transaction["account"] = account

        # Validate Account Specifics (including linked debit cards under Savings accounts)
        configs_for_bank = [b for b in configured_banks if b.get('bankName', '').upper() == bank_name.upper()]
        has_specific_tails = any(
            bool(b.get('accountDigits', '').strip()) or bool(b.get('linkedCards'))
            for b in configs_for_bank
        )

        if has_specific_tails:
            matched_tail = any(
                account.endswith(b.get('accountDigits', '').strip())
                for b in configs_for_bank
                if b.get('accountDigits', '').strip()
            )
            if not matched_tail:
                # Check linkedCards on Savings accounts (e.g. HDFC 2148 -> 5808, KOTAK 4522 -> 4210)
                linked_match = None
                for b in configs_for_bank:
                    linked = b.get('linkedCards') or {}
                    if isinstance(linked, dict):
                        for card_tail, card_label in linked.items():
                            ct = str(card_tail).strip()
                            if ct and account.endswith(ct):
                                linked_match = (b.get('accountDigits', '').strip(), str(card_label or '').strip())
                                break
                    if linked_match:
                        break
                if linked_match and linked_match[0]:
                    account = linked_match[0]
                    transaction["account"] = account
                    transaction["accountType"] = "Savings"
                    t_tags = list(transaction.get("tags") or [])
                    for lbl in ("Debit Card Transaction", linked_match[1]):
                        if lbl and lbl not in t_tags:
                            t_tags.append(lbl)
                    transaction["tags"] = t_tags
                    matched_tail = True

            if not matched_tail:
                stash_data = {"raw": body, "skip_reason": "needs_review_not_configured_account", "readable_date": readable_date, "user": user}
                fb_manager.add_to_stash(f"{user}/Stash/{address}/{time_id}", stash_data)
                return {"message": "Skipped: needs_review_not_configured_account"}, 200
        
        # Crosscheck for existing duplicate (vendor, time, amount, refNo) and replace if found
        dup_id = fb_manager.find_duplicate_record(user, bank_name, account, time_id, transaction)
        target_id = dup_id or time_id
        fb_manager.add_record(f"{user}/{bank_name}/{account}/{target_id}", transaction)
        if dup_id:
            return {"message": "Record updated (duplicate replaced)", "replaced": True}, 200
        return {"message": "Record added successfully"}, 200
        
class ImportBatch(Resource):
    def get(self):
        success = True
        import xml.etree.ElementTree as ET

        tree = ET.parse('sms.xml')

        root = tree.getroot()
        stash = []
        records = []
        for x in root.iter():
            if x.tag !='sms':
                continue
            key, json, time = get_msg_to_json(x,"%d-%b-%Y %I:%M:%S %p")
            if key is None or key == '':
                print(f"\n\nSkipped Record : {x.get('body')}\n\n")
                continue

            if len(json) == 0:
                rec = {'address' : x.get('address'),'body' : x.get('body'),'readable_date':x.get('readable_date')}
                path = f"Ritam/Stash/{key.split('_')[0]}/{time}"
                # success = fb_manager.add_to_stash(path, x)
                stash.append([path,rec])
            else:
                print(time, json['refNo'],x.get('readable_date'))
                path = f"Ritam/{key.replace('_', '/')}/{time}"
                # success = fb_manager.add_record(path, json)
                records.append([path,json])

        # print(records)
        # success = fb_manager.import_all_from_xml(records,stash)

        if success:
            return "Done", 200
        return "Error", 500


class Wake(Resource):
    def get(self):
        success = True

        if success:
            return "Woke-up, Thank u :-)", 200
        return "Error", 500

class Authenticate(Resource):
    def get(self):
        username = request.headers.get('Username', '')
        password = request.headers.get('Password', '')
        success = fb_manager.verify_creds(username, password)
        if success:
            return {"message": "User Authenticated!"}, 200
        return {"message": "Invalid username or password"}, 401

class Settings(Resource):
    def get(self):
        user = request.headers.get('user', 'Ritam')
        data = fb_manager.get_settings(user)
        return data, 200

    def post(self):
        user = request.headers.get('user', 'Ritam')
        data = request.json
        success = fb_manager.update_settings(user, data)
        if success:
            return {"message": "Settings updated successfully"}, 200
        return {"message": "Failed to update settings"}, 500

class ManualRecord(Resource):
    def post(self):
        """
        Save a manually entered transaction directly to Firestore.
        """
        from datetime import timedelta, timezone
        user = request.headers.get('user', 'Ritam')
        data = request.get_json(silent=True) or {}
        bank = str(data.get('bank') or 'Unknown').strip().upper()
        account = str(data.get('account') or 'Manual').strip()
        to_from = str(data.get('to_from') or '').strip()
        amount = data.get('amount')
        if not to_from or amount is None:
            return {"message": "bank, amount, and to_from are required"}, 400

        ist = timezone(timedelta(hours=5, minutes=30))
        raw_date = str(data.get('date') or '').strip()
        try:
            dt = datetime.fromisoformat(raw_date.replace('Z', '+00:00'))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ist)
            else:
                dt = dt.astimezone(ist)
        except Exception:
            dt = datetime.now(ist)

        time_id = dt.strftime("%Y-%m-%dT%H:%M:%S")
        h12 = dt.hour % 12 or 12
        ampm = "PM" if dt.hour >= 12 else "AM"
        readable_time = f"{dt.strftime('%d/%m/%y')} {h12}:{dt.strftime('%M')} {ampm}"

        transaction = {
            "is_transaction": True,
            "type": str(data.get('type') or 'Debit'),
            "mode": str(data.get('mode') or ('Card' if data.get('accountType') == 'Credit Card' else 'Manual')),
            "accountType": str(data.get('accountType') or 'Savings'),
            "to_from": to_from,
            "account": account,
            "amount": str(amount),
            "refNo": str(data.get('refNo') or 'N/A'),
            "time": readable_time,
            "category": str(data.get('category') or 'Uncategorized'),
            "tags": list(data.get('tags') or []),
            "gps": str(data.get('gps') or ''),
        }

        ok = fb_manager.add_record(f"{user}/{bank}/{account}/{time_id}", transaction)
        if not ok:
            return {"message": "Failed to save manual record"}, 500
        return {"message": "Record added successfully", "id": time_id}, 200


class StashResource(Resource):
    def get(self):
        user = request.headers.get('user', 'Ritam')
        since = request.args.get('since')
        return fb_manager.get_stash_items(user, since=since), 200

    def delete(self):
        user = request.headers.get('user', 'Ritam')
        address = request.args.get('address', '')
        doc_id = request.args.get('id', '')
        ok = fb_manager.delete_stash_item(user, address, doc_id)
        return ({"message": "Deleted"}, 200) if ok else ({"message": "Failed"}, 400)

    def post(self):
        user = request.headers.get('user', 'Ritam')
        address = request.args.get('address', '')
        doc_id = request.args.get('id', '')
        data = request.get_json(silent=True) or {}
        ok = fb_manager.update_stash_item(user, address, doc_id, data)
        return ({"message": "Updated"}, 200) if ok else ({"message": "Failed"}, 400)


class StashClearResource(Resource):
    def delete(self):
        user = request.headers.get('user', 'Ritam')
        ok = fb_manager.clear_stash(user)
        return ({"message": "Cleared"}, 200) if ok else ({"message": "Failed"}, 400)


api.add_resource(Authenticate, "/auth")
api.add_resource(AddRecord, "/add-record")
api.add_resource(ManualRecord, "/manual-record")
api.add_resource(Records, "/records")
api.add_resource(ReconcileRecords, "/records/reconcile")
api.add_resource(UpdateRecords, "/update-records")
api.add_resource(ImportBatch, "/add-batch")
api.add_resource(Wake, "/wake-up")
api.add_resource(Settings, "/settings")
api.add_resource(StashResource, "/stash")
api.add_resource(StashClearResource, "/stash/clear")
cards.register_routes(api)
benefit_routes.register_routes(api)

if __name__ == "__main__":
    import os
    port = int(os.environ.get("PORT", 5001))
    app.run(host="0.0.0.0", port=port, debug=True)
