import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import fb_manager

db = fb_manager.get_db()
if not db:
    print("Database could not be initialized.")
    exit(1)

banks = ['YES BANK', 'AXIS', 'HDFC', 'SBI', 'KOTAK', 'HSBC', 'IDFC', 'ONE']
deleted_count = 0

print("Scanning for corrupt import records (15 Nov 2026 - 23 Nov 2026)...")

for bank in banks:
    bank_doc = db.collection('Ritam').document(bank)
    for acct_col in bank_doc.collections():
        for d in acct_col.stream():
            # Check if timestamp is in the corrupted import range
            if '2026-11-15' <= d.id[:10] <= '2026-11-23':
                data = d.to_dict()
                amt = data.get('amount')
                # Check for the known available credit limit amounts or corrupt imports
                try:
                    amt_float = float(str(amt).replace(',', ''))
                except ValueError:
                    amt_float = 0
                
                # Delete any record where amount was the available limit
                if amt_float > 10000 and amt_float not in [94000]: # 94000 was the real HSBC repayment
                    print(f"Deleting corrupt record: {bank}/{acct_col.id}/{d.id} with Amount: {amt}")
                    d.reference.delete()
                    deleted_count += 1
                elif amt_float in [22466.01, 22516.01, 23873.21, 24122.21]:
                    print(f"Deleting corrupt record: {bank}/{acct_col.id}/{d.id} with Amount: {amt}")
                    d.reference.delete()
                    deleted_count += 1

print(f"\n✅ Cleaned up {deleted_count} corrupt records.")
