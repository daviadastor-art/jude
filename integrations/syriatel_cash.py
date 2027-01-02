"""API Syria integration for automatic Syriatel Cash deposit verification.

The public API documentation defines a single API v1 endpoint authenticated by
X-Api-Key. We use find_tx when the user supplies a transaction number and
history when the user supplies the sender's phone number.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import aiohttp

from config import settings

logger = logging.getLogger(__name__)

BASE_URL = getattr(
    settings,
    "SYRIATEL_API_BASE_URL",
    "https://apisyria.com/api/v1",
).rstrip("?")
DEFAULT_TIMEOUT_SECONDS = 12
MAX_RETRIES = 2


def _normalize_ref(value: str) -> str:
    """Normalize user/API references without changing their semantic value."""
    return str(value or "").strip().replace(" ", "").replace("-", "").upper()


def _normalize_phone(value: str) -> str:
    """Normalize Syrian GSM values while retaining the leading zero."""
    return _normalize_ref(value).replace("+963", "0")


def _is_phone(value: str) -> bool:
    ref = _normalize_phone(value)
    return ref.startswith("09") and len(ref) == 10 and ref.isdigit()


def _parse_amount(value):
    try:
        # API values are documented as strings; reject malformed values rather
        # than accidentally treating them as zero.
        return int(Decimal(str(value).replace(",", "").strip()))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _parse_decimal(value):
    try:
        parsed = Decimal(str(value).replace(",", "").strip())
        return parsed if parsed.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _parse_date(value):
    if not value:
        return None
    text = str(value).strip()
    candidates = (
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S%z",
    )
    for fmt in candidates:
        try:
            parsed = datetime.strptime(text, fmt)
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone(timedelta(hours=3))).replace(tzinfo=None)
            return parsed
        except ValueError:
            continue
    return None


def _created_datetime(created_at):
    if not created_at:
        return None
    if isinstance(created_at, datetime):
        if created_at.tzinfo is not None:
            return created_at.astimezone(timezone(timedelta(hours=3))).replace(tzinfo=None)
        return created_at.replace(tzinfo=None)
    return _parse_date(created_at)


def _api_configured():
    token = str(getattr(settings, "SYRIATEL_API_TOKEN", "") or "").strip()
    account = str(getattr(settings, "SYRIATEL_API_QUERY", "") or "").strip()
    return token, account


def friendly_verification_reason(result):
    """Map API/provider failures to safe Arabic explanations; never expose raw HTTP errors."""
    result = result if isinstance(result, dict) else {}
    reason = str(result.get("reason") or "unknown").strip()
    normalized = reason.lower().replace("-", "_").replace(" ", "_")
    provider_reason = str(result.get("provider_reason") or "").strip().lower()
    try:
        status = int(result.get("http_status") or 0)
    except (TypeError, ValueError):
        status = 0

    if reason == "api_http_error":
        hint = provider_reason.replace("-", "_").replace(" ", "_")
        if status == 404:
            if any(word in hint for word in ("endpoint", "route", "resource", "path")):
                return "واجهة التحقق المطلوبة غير موجودة لدى API Syria؛ يلزم مراجعة إعدادات التكامل."
            return "لم يتم العثور على المعاملة في سجل API Syria."
        if status in (400, 422):
            return "رقم المعاملة أو بيانات الاستعلام غير صحيحة."
        if status in (401, 403):
            return "تعذّر التحقق بسبب صلاحية أو إعداد اتصال API Syria؛ يحتاج الأمر مراجعة الإعدادات."
        if status == 409:
            return "المعاملة منفذة أو مسجلة سابقاً لدى المزوّد."
        if status == 429:
            return "خدمة API Syria مشغولة حالياً؛ أعد المحاولة بعد قليل."
        if status >= 500:
            return "حدث خلل مؤقت في خدمة API Syria."
        return "تعذّر إكمال الاستعلام من خدمة API Syria."

    aliases = {
        "not_found": "لم يتم العثور على المعاملة في سجل المزوّد.",
        "transaction_not_found": "لم يتم العثور على المعاملة في سجل المزوّد.",
        "invalid_transaction_number": "رقم المعاملة غير صحيح؛ راجع الرقم الموجود في الإيصال.",
        "invalid_reference": "مرجع المعاملة غير صحيح؛ راجع بيانات الإيصال.",
        "reference_required": "رقم المعاملة أو مرجع الإيصال غير متوفر.",
        "amount_mismatch": "المبلغ المسجل لدى المزوّد لا يطابق مبلغ الطلب.",
        "currency_mismatch": "العملة المسجلة لدى المزوّد لا تطابق عملة الطلب.",
        "outside_time_window": "تاريخ المعاملة خارج فترة البحث المعتمدة.",
        "account_required": "عنوان أو حساب الاستلام غير مضبوط في إعدادات المزوّد.",
        "not_configured": "خدمة التحقق أو بيانات API Syria غير مهيأة.",
        "network_error": "تعذّر الاتصال بخدمة API Syria؛ حاول مرة أخرى لاحقاً.",
        "invalid_response": "أرسل API Syria استجابة غير مفهومة؛ يلزم فحص الخدمة.",
        "api_error": "حدث خطأ في خدمة API Syria.",
        "unknown": "تعذّر تحديد سبب فشل التحقق؛ يلزم مراجعة الطلب يدوياً.",
    }
    if normalized in aliases:
        return aliases[normalized]
    if normalized.isdigit():
        return friendly_verification_reason({"reason": "api_http_error", "http_status": int(normalized)})
    searchable = f"{normalized} {provider_reason}"
    if any(word in searchable for word in ("already_processed", "already_paid", "duplicate", "executed", "completed", "منفذ", "منفذة", "منفذه", "سبق")):
        return "المعاملة منفذة أو مسجلة سابقاً لدى المزوّد."
    if any(word in searchable for word in ("not_found", "notfound", "does_not_exist", "غير_موجود", "لا_يوجد")):
        return "لم يتم العثور على المعاملة في سجل المزوّد."
    if any(word in searchable for word in ("invalid", "incorrect", "wrong", "خاطئ", "خاطئة", "غير_صحيح")):
        return "رقم المعاملة أو بيانات الاستعلام غير صحيحة."
    if any(word in searchable for word in ("api", "server", "internal", "exception")):
        return "حدث خطأ في خدمة API Syria؛ يلزم مراجعة الخدمة أو إعداداتها."
    return "تعذّر تأكيد الحوالة آلياً؛ بقي الطلب بانتظار المراجعة اليدوية."


def _transaction_amount(tx):
    return _parse_amount(tx.get("amount") if tx.get("amount") is not None else tx.get("net"))


def _transaction_reference(tx):
    return _normalize_ref(tx.get("transaction_no") or tx.get("tx") or tx.get("id"))


def _transaction_sender(tx):
    return _normalize_phone(
        tx.get("from") or tx.get("from_gsm") or tx.get("sender") or tx.get("sender_gsm")
    )


def _within_time_window(tx, created_at, tolerance_minutes=180):
    """Allow API/server clock skew while rejecting stale/future transactions."""
    created_dt = _created_datetime(created_at)
    tx_dt = _parse_date(tx.get("date") or tx.get("created_at") or tx.get("timestamp"))
    if not created_dt or not tx_dt:
        return True
    diff_minutes = (tx_dt - created_dt).total_seconds() / 60.0
    # Syria API timestamps are commonly UTC+3, while the bot DB may be UTC.
    return -190 <= diff_minutes <= (int(tolerance_minutes) + 180)


def _extract_items(data):
    payload = data.get("data") if isinstance(data, dict) else {}
    if not isinstance(payload, dict):
        return []
    items = payload.get("items") or payload.get("transactions") or []
    return items if isinstance(items, list) else []


async def _request(params):
    """GET API Syria with header-only secret handling and bounded retries."""
    token = str(getattr(settings, "SYRIATEL_API_TOKEN", "") or "").strip()
    if not token:
        return {"ok": False, "reason": "not_configured"}

    headers = {
        "X-Api-Key": token,
        "Accept": "application/json",
        "User-Agent": "CaesarBot-SyriatelVerifier/1.0",
    }
    timeout = aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT_SECONDS)
    for attempt in range(MAX_RETRIES):
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                query = urlencode(params)
                async with session.get(f"{BASE_URL}?{query}", headers=headers) as response:
                    status = response.status
                    data = await response.json(content_type=None)
            if status == 429 or status >= 500:
                if attempt + 1 < MAX_RETRIES:
                    await asyncio.sleep(0.35 * (attempt + 1))
                    continue
            if not isinstance(data, dict):
                return {"ok": False, "reason": "invalid_response", "http_status": status}
            if status >= 400:
                # Do not expose API key or full response to the user/logs.
                provider_reason = ""
                for key in ("code", "error", "message"):
                    candidate = data.get(key)
                    if isinstance(candidate, (str, int, float)) and str(candidate).strip():
                        provider_reason = str(candidate).strip()[:100]
                        break
                return {
                    "ok": False,
                    "reason": "api_http_error",
                    "http_status": status,
                    "provider_reason": provider_reason,
                }
            if data.get("success") is not True:
                return {
                    "ok": False,
                    "reason": str(data.get("code") or data.get("message") or "api_error"),
                }
            return {"ok": True, "data": data}
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            if attempt + 1 < MAX_RETRIES:
                await asyncio.sleep(0.35 * (attempt + 1))
                continue
            logger.warning("API Syria verification request failed: %s", type(exc).__name__)
            return {"ok": False, "reason": "network_error"}
        except Exception:
            logger.exception("Unexpected API Syria verification error")
            return {"ok": False, "reason": "api_error"}
    return {"ok": False, "reason": "api_error"}


async def get_syriatel_cash_balance(gsm=None):
    """Read the configured Syriatel wallet balance through API SYRIA."""
    _, configured_account = _api_configured()
    account = str(gsm or configured_account or "").strip()
    if not account:
        return {"ok": False, "reason": "not_configured"}
    result = await _request({"resource": "syriatel", "action": "balance", "gsm": account})
    if not result.get("ok"):
        return result
    payload = (result.get("data") or {}).get("data") or {}
    balance = _parse_decimal(payload.get("balance")) if isinstance(payload, dict) else None
    if balance is None:
        return {"ok": False, "reason": "invalid_response"}
    merchant_balance = _parse_decimal(payload.get("merchant_balance")) if payload.get("merchant_balance") is not None else None
    return {
        "ok": True,
        "balance": balance,
        "merchant_balance": merchant_balance,
        "account": account,
    }


async def get_shamcash_balance(account_address=None, currency="SYP"):
    """Read balances for a linked ShamCash account and return the requested currency."""
    account = str(account_address or getattr(settings, "SHAM_CASH_API_QUERY", "") or "").strip()
    if not account:
        return {"ok": False, "reason": "not_configured"}
    result = await _request({
        "resource": "shamcash",
        "action": "balance",
        "account_address": account,
    })
    if not result.get("ok"):
        return result
    payload = (result.get("data") or {}).get("data") or {}
    items = payload.get("balances") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return {"ok": False, "reason": "invalid_response"}
    balances = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        code = str(item.get("currency") or "").strip().upper()
        value = _parse_decimal(item.get("balance"))
        if code and value is not None:
            balances[code] = value
    selected = str(currency or "SYP").strip().upper()
    if selected not in balances:
        return {"ok": False, "reason": "currency_not_found"}
    return {"ok": True, "balance": balances[selected], "balances": balances, "currency": selected, "account": account}


async def get_incoming_history(query=None, period="7"):
    """Fetch incoming Syriatel history for the configured account."""
    _, configured_account = _api_configured()
    account = str(query or configured_account).strip()
    if not account:
        return {"ok": False, "reason": "not_configured"}
    selected_period = str(period or "7")
    if selected_period not in {"7", "30", "all"}:
        selected_period = "7"
    result = await _request({
        "resource": "syriatel",
        "action": "history",
        "gsm": account,
        "period": selected_period,
    })
    if not result.get("ok"):
        return result
    return {
        "ok": True,
        "transactions": _extract_items(result["data"]),
        "raw": result["data"],
    }


async def find_transaction(transaction_number, query=None, period="7"):
    """Find one transaction using API Syria's dedicated find_tx endpoint."""
    _, configured_account = _api_configured()
    account = str(query or configured_account).strip()
    tx_ref = _normalize_ref(transaction_number)
    if not account or not tx_ref:
        return {"ok": False, "reason": "not_configured" if not account else "invalid_reference"}
    if not tx_ref.isdigit() or not 3 <= len(tx_ref) <= 30:
        return {"ok": False, "reason": "invalid_transaction_number"}
    selected_period = str(period or "7")
    if selected_period not in {"7", "30", "all"}:
        selected_period = "7"
    result = await _request({
        "resource": "syriatel",
        "action": "find_tx",
        "tx": tx_ref,
        "gsm": account,
        "period": selected_period,
    })
    if not result.get("ok"):
        return result
    payload = result["data"].get("data") or {}
    if payload.get("found") is not True or not isinstance(payload.get("transaction"), dict):
        return {"ok": False, "reason": "not_found", "raw": result["data"]}
    tx = payload["transaction"]
    return {"ok": True, "transaction": tx, "external_ref": _transaction_reference(tx) or tx_ref, "raw": result["data"]}


def find_matching_transaction(transactions, expected_amount, user_reference, created_at=None, tolerance_minutes=180):
    """Match exact amount plus transaction number or sender GSM."""
    expected = _parse_amount(expected_amount)
    ref = _normalize_ref(user_reference)
    if expected is None or expected < 1 or not ref:
        return {"ok": False, "reason": "invalid_reference"}
    phone_ref = _normalize_phone(user_reference) if _is_phone(user_reference) else None
    for tx in transactions or []:
        if not isinstance(tx, dict) or _transaction_amount(tx) != expected:
            continue
        if phone_ref:
            if _transaction_sender(tx) != phone_ref:
                continue
        elif _transaction_reference(tx) != ref:
            continue
        if not _within_time_window(tx, created_at, tolerance_minutes):
            continue
        external_ref = _transaction_reference(tx) or ref
        return {"ok": True, "transaction": tx, "external_ref": external_ref}
    return {"ok": False, "reason": "not_found"}


async def verify_incoming_deposit(expected_amount, user_reference, created_at=None):
    """Verify a deposit using find_tx for transaction numbers or history for GSM."""
    reference = str(user_reference or "").strip()
    if not reference or reference == "مكتوب داخل الإيصال":
        return {"ok": False, "reason": "reference_required"}

    if _is_phone(reference):
        history = await get_incoming_history(period="7")
        if not history.get("ok"):
            return history
        return find_matching_transaction(
            history.get("transactions") or [],
            expected_amount,
            reference,
            created_at=created_at,
        )

    # API Syria requires a numeric transaction number for find_tx. This avoids
    # downloading a broad history for normal transaction-number verification.
    direct = await find_transaction(reference, period="7")
    if not direct.get("ok"):
        return direct
    tx = direct.get("transaction") or {}
    expected = _parse_amount(expected_amount)
    if _transaction_amount(tx) != expected:
        return {"ok": False, "reason": "amount_mismatch"}
    if not _within_time_window(tx, created_at):
        return {"ok": False, "reason": "outside_time_window"}
    return direct


def _sham_transaction_reference(tx):
    return _normalize_ref(tx.get("tran_id") or tx.get("transaction_no") or tx.get("tx"))


def _sham_transaction_currency(tx):
    return _normalize_ref(tx.get("currency") or tx.get("currency_code"))


def _sham_transaction_amount(tx):
    return _parse_decimal(tx.get("amount") if tx.get("amount") is not None else tx.get("value"))


def _sham_transaction_date(tx):
    return tx.get("datetime") or tx.get("date") or tx.get("created_at")


async def get_shamcash_logs(account_address, period="7"):
    """Fetch incoming ShamCash logs for the exact receiving account."""
    account = str(account_address or "").strip()
    if not account:
        return {"ok": False, "reason": "account_required"}
    result = await _request({
        "resource": "shamcash",
        "action": "logs",
        "account_address": account,
    })
    if not result.get("ok"):
        return result
    payload = result["data"].get("data") or {}
    items = payload.get("items") if isinstance(payload, dict) else []
    return {
        "ok": True,
        "transactions": items if isinstance(items, list) else [],
        "raw": result["data"],
    }


def _incoming_time(raw):
    """Provider timestamps without an offset are local Damascus wall time."""
    local = timezone(timedelta(hours=3))
    text = str(raw or "").strip()
    try:
        if text.isdecimal() and len(text) in (10,13):
            return datetime.fromtimestamp(int(text)/(1000 if len(text)==13 else 1), timezone.utc)
        if ':' not in text:
            return None
        dt = datetime.fromisoformat(text.replace("/", "-").replace("Z","+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=local)
    except (ValueError, OSError, OverflowError):
        return None


async def recent_incoming(gateway, reference, destination, now=None):
    """Only exact references in the receiving account's incoming feed are eligible."""
    ref = str(reference).strip()
    if not (ref.isascii() and ref.isdecimal() and 3 <= len(ref) <= 30):
        return {"ok":False,"reason":"invalid_transaction_number"}
    sham = gateway in ("sham_syp","sham_usd")
    currency = "USD" if gateway=="sham_usd" else "SYP"
    address = str(destination or "").strip()
    if sham:
        address = address or str(getattr(settings,"SHAM_CASH_API_QUERY","") or "").strip()
        feeds = [await get_shamcash_logs(address)]
    elif gateway=="syriatel":
        import re
        numbers = list(dict.fromkeys(re.findall(r"(?<!\d)(?:\+?9639|09)\d{8}(?!\d)", address)))
        if address and not numbers:
            return {"ok":False,"reason":"account_required"}
        feeds = await asyncio.gather(*(get_incoming_history(query=num) for num in (numbers or [None])))
    else:
        return {"ok":False,"reason":"invalid_reference"}
    now = now or datetime.now(timezone.utc)
    matches = []
    for feed in feeds:
        if not feed.get("ok"):
            return feed
        for tx in feed.get("transactions") or []:
            if not isinstance(tx,dict):
                continue
            found = _sham_transaction_reference(tx) if sham else _transaction_reference(tx)
            if found != ref:
                continue
            direction = str(tx.get("direction") or tx.get("flow") or "").lower().strip()
            if direction and direction not in ("in","incoming","inbound","credit","received","receive","deposit","وارد","استلام"):
                continue
            if str(tx.get("type","")).lower() in ("out","outgoing","sent","send","debit","withdraw","صادر"):
                continue
            if str(tx.get("status","")).lower() in ("failed","pending","reversed","rejected","cancelled","canceled","expired","refunded"):
                continue
            unit = _sham_transaction_currency(tx)
            if (sham or unit) and unit != currency:
                continue
            dt = _incoming_time(_sham_transaction_date(tx) or tx.get("timestamp"))
            if not dt or not now-timedelta(minutes=30) <= dt <= now:
                continue
            amount = _sham_transaction_amount(tx) if sham else _parse_decimal(tx.get("amount",tx.get("net")))
            if not amount or amount<=0 or amount>1000000000000:
                continue
            if currency=="SYP" and amount!=amount.to_integral_value():
                continue
            if currency=="USD" and amount != amount.quantize(Decimal("0.01")):
                continue
            matches.append({"ok":True,"amount":amount,"external_ref":found,"currency":currency,
                            "expires":dt.timestamp()+1800})
    return matches[0] if len(matches)==1 else {"ok":False,"reason":"not_found"}


async def find_shamcash_transaction(transaction_number, account_address):
    """Find a ShamCash transaction using API Syria's documented find_tx endpoint."""
    account = str(account_address or "").strip()
    tx_ref = _normalize_ref(transaction_number)
    if not account:
        return {"ok": False, "reason": "account_required"}
    if not tx_ref.isdigit() or not 3 <= len(tx_ref) <= 30:
        return {"ok": False, "reason": "invalid_transaction_number"}
    result = await _request({
        "resource": "shamcash",
        "action": "find_tx",
        "tx": tx_ref,
        "account_address": account,
    })
    if not result.get("ok"):
        return result
    payload = result["data"].get("data") or {}
    if payload.get("found") is not True or not isinstance(payload.get("transaction"), dict):
        return {"ok": False, "reason": "not_found", "raw": result["data"]}
    tx = payload["transaction"]
    return {
        "ok": True,
        "transaction": tx,
        "external_ref": _sham_transaction_reference(tx) or tx_ref,
        "raw": result["data"],
    }


def find_matching_shamcash_transaction(
    transactions, expected_amount, expected_currency, created_at=None, user_reference=None
):
    """Match ShamCash amount/currency, optionally by transaction number."""
    expected = _parse_decimal(expected_amount)
    currency = _normalize_ref(expected_currency)
    reference = _normalize_ref(user_reference)
    if expected is None or expected < 1 or currency not in {"SYP", "USD", "EUR"}:
        return {"ok": False, "reason": "invalid_reference"}
    for tx in transactions or []:
        if not isinstance(tx, dict):
            continue
        if _sham_transaction_amount(tx) != expected:
            continue
        if _sham_transaction_currency(tx) != currency:
            continue
        if reference and _sham_transaction_reference(tx) != reference:
            continue
        if not _within_time_window({"date": _sham_transaction_date(tx)}, created_at):
            continue
        external_ref = _sham_transaction_reference(tx) or reference
        return {"ok": True, "transaction": tx, "external_ref": external_ref}
    return {"ok": False, "reason": "not_found"}


async def verify_shamcash_deposit(
    expected_amount, expected_currency, user_reference, account_address, created_at=None
):
    """Verify ShamCash using find_tx for a transaction number or logs otherwise."""
    reference = str(user_reference or "").strip()
    if not reference or reference == "مكتوب داخل الإيصال":
        return {"ok": False, "reason": "reference_required"}
    if reference.isdigit() and 3 <= len(_normalize_ref(reference)) <= 30:
        direct = await find_shamcash_transaction(reference, account_address)
        if not direct.get("ok"):
            return direct
        tx = direct.get("transaction") or {}
        if _sham_transaction_amount(tx) != _parse_decimal(expected_amount):
            return {"ok": False, "reason": "amount_mismatch"}
        if _sham_transaction_currency(tx) != _normalize_ref(expected_currency):
            return {"ok": False, "reason": "currency_mismatch"}
        if not _within_time_window({"date": _sham_transaction_date(tx)}, created_at):
            return {"ok": False, "reason": "outside_time_window"}
        return direct
    logs = await get_shamcash_logs(account_address, period="7")
    if not logs.get("ok"):
        return logs
    return find_matching_shamcash_transaction(
        logs.get("transactions") or [], expected_amount, expected_currency,
        created_at=created_at, user_reference=reference,
    )


async def transfer_shamcash(
    *, recipient, amount, currency, idempotency_key, request_id,
    source_account=None, confirm_code=None,
):
    """Send one Sham Cash payout. Never automatically retry this financial POST."""
    token = str(getattr(settings, "SYRIATEL_API_TOKEN", "") or "").strip()
    source = str(
        source_account
        or getattr(settings, "SHAM_CASH_TRANSFER_SOURCE_ACCOUNT_ADDRESS", "")
        or ""
    ).strip()
    target = str(recipient or "").strip()
    code = str(idempotency_key or "").strip()
    money_currency = str(currency or "").strip().upper()
    try:
        money_amount = Decimal(str(amount))
        parsed_key = uuid.UUID(code)
    except (InvalidOperation, TypeError, ValueError, AttributeError):
        return {"ok": False, "uncertain": False, "reason": "invalid_request"}
    if not token or not source:
        return {"ok": False, "uncertain": False, "reason": "not_configured"}
    if not target or money_amount <= 0 or money_currency not in {"SYP", "USD"}:
        return {"ok": False, "uncertain": False, "reason": "invalid_request"}
    if parsed_key.version != 4:
        return {"ok": False, "uncertain": False, "reason": "invalid_idempotency_key"}

    payload = {
        "account_address": source,
        "receive_key": target,
        "amount": format(money_amount, "f"),
        "currency": money_currency,
        "idempotency_key": str(parsed_key),
        "note": f"Bot withdrawal #{int(request_id)}"[:180],
    }
    code_to_send = str(
        confirm_code
        if confirm_code is not None
        else getattr(settings, "SHAM_CASH_TRANSFER_CONFIRM_CODE", "")
        or ""
    ).strip()
    if code_to_send:
        payload["confirm_code"] = code_to_send

    headers = {
        "X-Api-Key": token,
        "Accept": "application/json",
        "User-Agent": "JudeBot-ShamCashPayout/1.0",
    }
    timeout = aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT_SECONDS)
    url = f"{BASE_URL}?resource=shamcash&action=transfer"
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                url, headers=headers, data=payload, allow_redirects=False
            ) as response:
                status = response.status
                try:
                    body = await response.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError):
                    logger.warning("Sham Cash payout returned non-JSON HTTP %s", status)
                    return {"ok": False, "uncertain": True, "reason": "invalid_response"}
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.warning("Sham Cash payout transport failed (%s); outcome is uncertain", type(exc).__name__)
        return {"ok": False, "uncertain": True, "reason": "network_error"}
    except Exception as exc:
        logger.error("Unexpected Sham Cash payout error (%s); outcome is uncertain", type(exc).__name__)
        return {"ok": False, "uncertain": True, "reason": "api_error"}

    if not isinstance(body, dict):
        return {"ok": False, "uncertain": True, "reason": "invalid_response"}
    if status >= 500 or status == 409 or 300 <= status < 400 or status == 429:
        return {"ok": False, "uncertain": True, "reason": "provider_uncertain", "http_status": status}
    if status >= 400:
        return {"ok": False, "uncertain": False, "reason": "provider_rejected", "http_status": status}
    if body.get("success") is not True:
        return {"ok": False, "uncertain": True, "reason": "provider_uncertain", "http_status": status}

    data = body.get("data") or {}
    transfer = data.get("transfer") if isinstance(data, dict) else None
    recipient_data = data.get("recipient") if isinstance(data, dict) else None
    if not isinstance(transfer, dict) or not isinstance(recipient_data, dict):
        return {"ok": False, "uncertain": True, "reason": "response_mismatch", "http_status": status}
    try:
        returned_amount = Decimal(str(transfer.get("amount")))
    except (InvalidOperation, TypeError, ValueError):
        return {"ok": False, "uncertain": True, "reason": "response_mismatch", "http_status": status}
    if (
        returned_amount != money_amount
        or str(transfer.get("currency") or "").upper() != money_currency
        or str(recipient_data.get("address") or "").strip() != target
    ):
        return {"ok": False, "uncertain": True, "reason": "response_mismatch", "http_status": status}

    return {
        "ok": True,
        "uncertain": False,
        "reason": "transferred",
        "amount": format(returned_amount, "f"),
        "currency": money_currency,
        "recipient": target,
        "http_status": status,
    }
