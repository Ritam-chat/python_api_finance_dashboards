import os
import re
import json
import logging
from openai import OpenAI

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are an expert bank SMS parser for Indian banking and credit card SMS.
Analyze the SMS and extract the financial transaction details into a JSON object.
Return ONLY valid raw JSON with NO markdown or code fences.

If the SMS is NOT a financial transaction (e.g. promotional offer, bill alert without payment, OTP, general update), return exactly:
{"is_transaction": false}

If the SMS IS a financial transaction (debit, credit, spend, payment, transfer), return:
{
  "is_transaction": true,
  "type": "Debit" or "Credit",
  "mode": "UPI" | "Card" | "Withdrawal" | "Repayment" | "Refund" | "Net Banking" | "BANK",
  "accountType": "Savings" or "Credit Card",
  "to_from": "Clean merchant, payee name, or vendor (e.g. Zomato, Dmart, Star Bazaar, Zepto, Asif, Tip Top Store). Clean any UPI_ prefix.",
  "account": "last 3-5 digits of account or card (e.g. 2981, 0128, 6449)",
  "amount": "The exact transaction amount as a numeric string (e.g. '10', '115.00', '41.07'). NEVER use available balance, credit limit, or outstanding balance as amount!",
  "refNo": "reference number or UTR if present, else 'N/A'",
  "time": "use readable_date provided",
  "tags": ["1-3 tags from: Shopping, Food, Travel, Fuel, Bills, CC Repayment, Grocery, UPI, Transfer, Entertainment, Health"],
  "gps": ""
}

CRITICAL RULES FOR AMOUNT:
1. 'amount' MUST be the actual transaction amount that was spent, debited, credited, or paid.
2. NEVER use 'Available Limit' (Avl Lmt), 'Available Balance' (Avl Bal), 'Credit Limit', or 'Total Limit' as the amount!
3. Do not include currency symbols or commas in 'amount' (e.g. use '115.00', not 'INR 115.00').
4. For YES BANK Credit Card SMS: "@UPI_MERCHANT" means mode is "UPI" (strip "UPI_" from to_from and include "UPI" in tags), whereas "@MERCHANT" (without "UPI_") means mode is "Card".
"""

def should_skip(address: str, body: str, configured_banks: list = None) -> tuple[bool, str]:
    body_lower = body.lower()
    addr_upper = address.upper()
    
    known_banks = [
        "HDFCBK", "SBIINB", "SBISMS", "ONECRD", "IDFCBK", "AXISBK", "ICICIB", 
        "KOTAKB", "KOTAK", "HSBCBK", "HSBCIN", "HSBC", "PAYTMB", "YESBNK", 
        "BOIIND", "CANBNK", "UNIONB", "AMEXIN", "AMEX", "RBLBNK", "RBL", 
        "SCISMS", "SCB", "FEDBNK", "INDUSB", "KIWIBK"
    ]

    # Dynamically whitelist any bank configured by the user
    if configured_banks:
        for b in configured_banks:
            bname = (b.get('bankName') or '').strip().upper()
            if bname and (bname in addr_upper or addr_upper.startswith(bname)):
                known_banks.append(bname)

    if not any(bank in addr_upper for bank in known_banks):
        return True, f"Address '{address}' not in known bank whitelist"

    if len(body) < 30:
        return True, "Body less than 30 characters"

    otp_patterns = ["otp", "one time password", "verification code", "use code", "do not share", "is your", "expires in", "valid for"]
    if any(pat in body_lower for pat in otp_patterns):
        return True, "Contains OTP indicator"

    promo_patterns = ["win", "congratulations", "% off", "unsubscribe", "reply stop", "limited time", "upgrade your plan"]
    if any(pat in body_lower for pat in promo_patterns):
        # Only skip if not an actual spend alert
        if not any(sp in body_lower for sp in ["spent", "debited", "charged", "credited"]):
            return True, "Contains promotional indicator"

    alert_patterns = ["due date", "minimum due", "payment due", "statement generated", "your bill", "standing instruction"]
    if any(pat in body_lower for pat in alert_patterns):
        if not any(sp in body_lower for sp in ["payment received", "payment of inr", "received a payment", "successfully paid", "has been debited"]):
            return True, "Contains non-transaction alert indicator"

    currency_patterns = ["rs.", "inr", "rs", "₹", "debited", "credited", "spent", "transferred", "withdrawn", "received", "payment of"]
    if not any(pat in body_lower for pat in currency_patterns):
        return True, "No currency/transaction indicator"

    return False, ""


def scrub_sms(body: str) -> tuple[str, dict]:
    """Clean SMS body for parsing and strip available limit/balance/due noise so LLM never picks it as amount."""
    tokens = {}
    cleaned = re.sub(
        r'(?:Avl|Available)\s*(?:Lmt|Limit|Bal|Balance)\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*[\d,]+(?:\.\d+)?(?:\s*[;,]?\s*due\s*(?:INR|Rs\.?|₹)?\s*[\d,]+(?:\.\d+)?)?\.?',
        '',
        body or '',
        flags=re.IGNORECASE,
    )
    return cleaned.strip(), tokens

def parse_with_llm(scrubbed_body: str, address: str, readable_date: str) -> dict | None:
    api_key = os.environ.get("NVIDIA_API_KEY")
    if not api_key:
        env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
        if os.path.exists(env_file):
            try:
                with open(env_file, "r", encoding="utf-8") as f:
                    for line in f:
                        if "=" in line and not line.strip().startswith("#"):
                            k, v = line.strip().split("=", 1)
                            if k.strip() == "NVIDIA_API_KEY":
                                api_key = v.strip().strip("'\"")
                                os.environ["NVIDIA_API_KEY"] = api_key
                                break
            except Exception:
                pass

    if not api_key:
        logger.error("NVIDIA_API_KEY missing - Fallback active")
        return None

    client = OpenAI(
        base_url="https://integrate.api.nvidia.com/v1",
        api_key=api_key,
        timeout=15.0,
        max_retries=0,
    )

    models_to_try = [
        os.environ.get("NVIDIA_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b"),
        "nvidia/nemotron-3.5-super-vl-120b-a12b",
    ]

    for model in models_to_try:
        try:
            extra_kwargs = (
                {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
                if "nemotron" in model.lower()
                else {}
            )
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": f"SMS Sender: {address}\nSMS Body: {scrubbed_body}\nDate: {readable_date}"}
                ],
                temperature=0.0,
                max_tokens=800,
                **extra_kwargs,
            )

            content = response.choices[0].message.content
            if not content:
                logger.error(f"LLM Parse Error with model {model}: empty content")
                continue
            raw = content.strip()
            
            if raw.startswith("```json"): raw = raw[7:]
            if raw.startswith("```"): raw = raw[3:]
            if raw.endswith("```"): raw = raw[:-3]
            
            parsed = json.loads(raw.strip())
            return parsed
            
        except Exception as e:
            logger.error(f"LLM Parse Error with model {model}: {e}")
            continue

    return None

def reconstruct(llm_json: dict, tokens: dict) -> dict:
    if not llm_json or not isinstance(llm_json, dict):
        return llm_json or {}
    
    res = dict(llm_json)
    
    # Clean amount: strip currency prefix/suffixes and commas
    if "amount" in res:
        raw_amt = str(res["amount"]).replace(",", "").strip()
        m = re.search(r'(\d+(?:\.\d+)?)', raw_amt)
        if m:
            res["amount"] = m.group(1)
            
    # Clean account: extract last 4 digits so XXXXX546792 -> 6792
    if "account" in res and res["account"]:
        raw_acct = str(res["account"]).strip()
        all_digits = "".join(re.findall(r'\d+', raw_acct))
        if len(all_digits) >= 4:
            res["account"] = all_digits[-4:]
        elif all_digits:
            res["account"] = all_digits

    # Clean to_from & enforce UPI mode when UPI_ prefix or UPI tag is present
    has_upi_tag = any(str(t).strip().upper() == "UPI" for t in (res.get("tags") or []))
    if "to_from" in res and res["to_from"]:
        tf = str(res["to_from"]).strip()
        if re.match(r'^(?:UPI_|UPI\s+)', tf, flags=re.IGNORECASE):
            res["mode"] = "UPI"
            tf = re.sub(r'^(?:UPI_|UPI\s+)', '', tf, flags=re.IGNORECASE).strip()
        res["to_from"] = tf
    if has_upi_tag and str(res.get("mode") or "").strip().lower() in ("", "card", "debit"):
        res["mode"] = "UPI"

    return res

def detect_bank(address: str, configured_banks: list = None) -> str:
    addr_upper = address.upper()
    
    # Check configured banks first for exact matching
    if configured_banks:
        for b in configured_banks:
            bname = (b.get('bankName') or '').strip().upper()
            if bname and (bname in addr_upper or addr_upper.startswith(bname)):
                return b.get('bankName')
                
    if 'HDFC' in addr_upper: return 'HDFC'
    if 'SBI' in addr_upper: return 'SBI'
    if 'ONECRD' in addr_upper: return 'ONE'
    if 'IDFC' in addr_upper: return 'IDFC'
    if 'AXIS' in addr_upper: return 'AXIS'
    if 'ICICI' in addr_upper: return 'ICICI'
    if 'KOTAK' in addr_upper: return 'KOTAK'
    if 'HSBC' in addr_upper: return 'HSBC'
    if 'AMEX' in addr_upper: return 'AMEX'
    if 'RBL' in addr_upper: return 'RBL'
    if 'PAYTM' in addr_upper: return 'PAYTM'
    if 'YESB' in addr_upper: return 'YES BANK'
    if 'BOI' in addr_upper: return 'BOI'
    if 'CANBNK' in addr_upper: return 'CANARA'
    if 'UNION' in addr_upper: return 'UNION'
    return 'Unknown'
