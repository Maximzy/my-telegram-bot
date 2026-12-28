"""Live USDT/UAH and GRAM/UAH rates for Telegram crypto checkout.

GRAM is the native coin of the TON network (Toncoin renamed to Gram).
Fetches public tickers with short timeouts, caches them in memory, and never
raises into checkout. Independent of payment_service.py and Monobank webhooks.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING

CACHE_TTL_SEC = 90
STALE_FALLBACK_SEC = 30 * 60
HTTP_TIMEOUT_SEC = 4.5
USER_AGENT = "NezukoUCShop/1.0 (+crypto-rates)"

UNAVAILABLE_GRAM = "Оплата GRAM тимчасово недоступна. Оберіть картку або USDT (TON)."
UNAVAILABLE_USDT = "Оплата USDT (TON) тимчасово недоступна. Оберіть картку або GRAM."
UNAVAILABLE_BOTH = "Криптооплата тимчасово недоступна. Спробуйте оплату карткою."

_lock = threading.RLock()
_cache = {
    "usdt_uah": None,
    "gram_usd": None,
    "gram_uah": None,
}
_fetch_impl = None


def set_fetch_impl(fn):
    """Override HTTP GET for tests. Pass None to restore the default client."""
    global _fetch_impl
    _fetch_impl = fn


def reset_cache():
    with _lock:
        _cache["usdt_uah"] = None
        _cache["gram_usd"] = None
        _cache["gram_uah"] = None


def _now_ts():
    return time.time()


def _iso(ts):
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return ""


def _http_get(url, timeout=HTTP_TIMEOUT_SEC):
    if _fetch_impl is not None:
        return _fetch_impl(url, timeout)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json,text/plain,*/*"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        charset = "utf-8"
        try:
            charset = resp.headers.get_content_charset() or "utf-8"
        except Exception:
            pass
        return raw.decode(charset, errors="replace")


def _http_json(url, timeout=HTTP_TIMEOUT_SEC):
    text = _http_get(url, timeout=timeout)
    if not text:
        return None
    return json.loads(text)


def _positive_float(value):
    try:
        number = float(str(value).replace(",", "").replace(" ", "").strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _entry(rate, source, ts=None):
    ts = _now_ts() if ts is None else ts
    return {
        "rate": float(rate),
        "source": source,
        "updated_at": ts,
        "updated_at_iso": _iso(ts),
        "available": True,
    }


def _cached_locked(key, allow_stale=False):
    item = _cache.get(key)
    if not item or not item.get("available"):
        return None
    age = _now_ts() - float(item.get("updated_at") or 0)
    if age <= CACHE_TTL_SEC:
        return dict(item)
    if allow_stale and age <= STALE_FALLBACK_SEC:
        stale = dict(item)
        stale["stale"] = True
        return stale
    return None


def _store_locked(key, entry):
    _cache[key] = dict(entry)
    return dict(entry)


def _unavailable():
    return {
        "rate": None,
        "source": "",
        "updated_at": None,
        "updated_at_iso": "",
        "available": False,
    }


def _try_sources(fetchers):
    last_error = None
    for fetcher in fetchers:
        try:
            result = fetcher()
            if result and result.get("available") and _positive_float(result.get("rate")):
                return result
        except Exception as exc:
            last_error = exc
            logging.info("crypto rate source %s failed: %s", getattr(fetcher, "__name__", fetcher), exc)
    if last_error:
        logging.info("all crypto rate sources failed: %s", last_error)
    return None


def _fetch_usdt_uah_binance():
    data = _http_json("https://api.binance.com/api/v3/ticker/price?symbol=USDTUAH")
    rate = _positive_float((data or {}).get("price"))
    if rate:
        return _entry(rate, "binance")
    return None


def _fetch_usdt_uah_coingecko():
    data = _http_json("https://api.coingecko.com/api/v3/simple/price?ids=tether&vs_currencies=uah,usd")
    tether = (data or {}).get("tether") or {}
    rate = _positive_float(tether.get("uah"))
    if rate:
        return _entry(rate, "coingecko")
    return None


def _fetch_usdt_uah_monobank():
    rows = _http_json("https://api.monobank.ua/bank/currency")
    if not isinstance(rows, list):
        return None
    usd_uah = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            code_a = int(row.get("currencyCodeA") or 0)
            code_b = int(row.get("currencyCodeB") or 0)
        except (TypeError, ValueError):
            continue
        if code_b != 980 or code_a != 840:
            continue
        rate = _positive_float(row.get("rateCross") or row.get("rateSell") or row.get("rateBuy"))
        if rate:
            usd_uah = rate
            break
    if usd_uah:
        return _entry(usd_uah, "monobank")
    return None


def _fetch_usdt_uah_nbu():
    rows = _http_json("https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?valcode=USD&json")
    if not isinstance(rows, list) or not rows:
        return None
    rate = _positive_float((rows[0] or {}).get("rate"))
    if rate:
        return _entry(rate, "nbu")
    return None


def _tonapi_price(currency):
    data = _http_json(f"https://tonapi.io/v2/rates?tokens=ton&currencies={currency}")
    rates = (data or {}).get("rates") or {}
    token = rates.get("TON") or rates.get("ton") or {}
    prices = token.get("prices") or token
    return _positive_float(prices.get(currency.upper()) or prices.get(currency.lower()))


def _fetch_gram_usd_tonapi():
    rate = _tonapi_price("usd")
    if rate:
        return _entry(rate, "tonapi")
    return None


def _fetch_gram_usd_coingecko():
    data = _http_json(
        "https://api.coingecko.com/api/v3/simple/price?ids=the-open-network&vs_currencies=usd,uah"
    )
    gram = (data or {}).get("the-open-network") or {}
    rate = _positive_float(gram.get("usd"))
    if rate:
        return _entry(rate, "coingecko")
    return None


def _fetch_gram_usd_binance():
    data = _http_json("https://api.binance.com/api/v3/ticker/price?symbol=GRAMUSDT")
    rate = _positive_float((data or {}).get("price"))
    if rate:
        return _entry(rate, "binance")
    return None


def _fetch_gram_uah_tonapi():
    rate = _tonapi_price("uah")
    if rate:
        return _entry(rate, "tonapi")
    return None


def _fetch_gram_uah_coingecko():
    data = _http_json(
        "https://api.coingecko.com/api/v3/simple/price?ids=the-open-network&vs_currencies=uah,usd"
    )
    gram = (data or {}).get("the-open-network") or {}
    rate = _positive_float(gram.get("uah"))
    if rate:
        return _entry(rate, "coingecko")
    return None


def get_usdt_uah(force=False):
    if not force:
        with _lock:
            fresh = _cached_locked("usdt_uah")
            if fresh:
                return fresh
    fetched = _try_sources((
        _fetch_usdt_uah_binance,
        _fetch_usdt_uah_coingecko,
        _fetch_usdt_uah_monobank,
        _fetch_usdt_uah_nbu,
    ))
    with _lock:
        if fetched:
            return _store_locked("usdt_uah", fetched)
        stale = _cached_locked("usdt_uah", allow_stale=True)
        if stale:
            return stale
        return _unavailable()


def get_gram_usd(force=False):
    if not force:
        with _lock:
            fresh = _cached_locked("gram_usd")
            if fresh:
                return fresh
    fetched = _try_sources((
        _fetch_gram_usd_binance,
        _fetch_gram_usd_tonapi,
        _fetch_gram_usd_coingecko,
    ))
    with _lock:
        if fetched:
            return _store_locked("gram_usd", fetched)
        stale = _cached_locked("gram_usd", allow_stale=True)
        if stale:
            return stale
        return _unavailable()


def get_gram_uah(force=False):
    if not force:
        with _lock:
            fresh = _cached_locked("gram_uah")
            if fresh:
                return fresh
    gram_usd = get_gram_usd(force=force)
    usdt_uah = get_usdt_uah(force=force)
    if gram_usd.get("available") and usdt_uah.get("available"):
        rate = float(gram_usd["rate"]) * float(usdt_uah["rate"])
        ts = min(float(gram_usd.get("updated_at") or 0), float(usdt_uah.get("updated_at") or 0)) or _now_ts()
        entry = _entry(rate, f"{gram_usd.get('source')}+{usdt_uah.get('source')}", ts=ts)
        with _lock:
            return _store_locked("gram_uah", entry)
    fetched = _try_sources((
        _fetch_gram_uah_tonapi,
        _fetch_gram_uah_coingecko,
    ))
    with _lock:
        if fetched:
            return _store_locked("gram_uah", fetched)
        stale = _cached_locked("gram_uah", allow_stale=True)
        if stale:
            return stale
        return _unavailable()


def get_rates(force=False):
    usdt = get_usdt_uah(force=force)
    gram_usd = get_gram_usd(force=force)
    gram_uah = get_gram_uah(force=force)
    return {
        "usdt_uah": usdt,
        "gram_usd": gram_usd,
        "gram_uah": gram_uah,
        "usdt_available": bool(usdt.get("available")),
        "gram_available": bool(gram_uah.get("available")),
    }


def _ceil_to(value, places):
    cleaned = Decimal(str(round(float(value), 8)))
    quant = Decimal("1") if places <= 0 else Decimal("0.1") ** places
    return cleaned.quantize(quant, rounding=ROUND_CEILING)


def round_up_usdt(amount):
    value = _positive_float(amount) or 0.0
    if value <= 0:
        return Decimal("0.00")
    rounded = _ceil_to(value, 2)
    if rounded < Decimal("0.01"):
        rounded = Decimal("0.01")
    return rounded


def round_up_gram(amount, gram_uah_rate=None):
    value = _positive_float(amount) or 0.0
    if value <= 0:
        return Decimal("0.00")
    rounded = _ceil_to(value, 2)
    if rounded < Decimal("0.01"):
        rounded = Decimal("0.01")
    return rounded


def format_crypto_amount(amount, currency):
    quantized = amount if isinstance(amount, Decimal) else Decimal(str(amount or 0))
    return f"{quantized:.2f}"


def _quote_amount_ok(quote):
    try:
        amount = float(quote.get("amount") or 0)
    except (TypeError, ValueError):
        return False
    return math.isfinite(amount) and amount > 0


def quote_crypto_from_uah(payable_uah, currency, rates=None):
    """Convert a final UAH payable amount into a rounded-up crypto amount."""
    currency = str(currency or "").upper()
    payable = float(payable_uah or 0)
    rates = rates or get_rates()
    if payable <= 0:
        return {
            "ok": True,
            "amount": "0",
            "amount_display": "0",
            "rate_uah": None,
            "currency": currency,
            "available": True,
        }
    if not math.isfinite(payable):
        return {"ok": False, "available": False, "error": "Невірна сума оплати", "currency": currency}
    if currency in ("USDT", "USDT_TON"):
        info = rates.get("usdt_uah") or {}
        if not info.get("available"):
            return {"ok": False, "available": False, "error": UNAVAILABLE_USDT, "currency": "USDT_TON"}
        rate = float(info["rate"])
        raw = payable / rate
        rounded = round_up_usdt(raw)
        quote = {
            "ok": True,
            "available": True,
            "currency": "USDT_TON",
            "amount": format_crypto_amount(rounded, "USDT_TON"),
            "amount_display": format_crypto_amount(rounded, "USDT_TON"),
            "rate_uah": rate,
            "updated_at": info.get("updated_at"),
            "updated_at_iso": info.get("updated_at_iso") or "",
            "source": info.get("source") or "",
        }
        if not _quote_amount_ok(quote):
            return {"ok": False, "available": False, "error": UNAVAILABLE_USDT, "currency": "USDT_TON"}
        return quote
    if currency in ("GRAM", "GRAM_TON"):
        info = rates.get("gram_uah") or {}
        if not info.get("available"):
            return {"ok": False, "available": False, "error": UNAVAILABLE_GRAM, "currency": "GRAM"}
        rate = float(info["rate"])
        raw = payable / rate
        rounded = round_up_gram(raw, rate)
        display = format_crypto_amount(rounded, "GRAM")
        quote = {
            "ok": True,
            "available": True,
            "currency": "GRAM",
            "amount": display,
            "amount_display": display,
            "rate_uah": rate,
            "updated_at": info.get("updated_at"),
            "updated_at_iso": info.get("updated_at_iso") or "",
            "source": info.get("source") or "",
        }
        if not _quote_amount_ok(quote):
            return {"ok": False, "available": False, "error": UNAVAILABLE_GRAM, "currency": "GRAM"}
        return quote
    return {"ok": False, "available": False, "error": "Невідома криптовалюта", "currency": currency}


def quote_crypto_from_usd(payable_usd, currency, rates=None):
    """Convert a USD amount (Fragment auto-price) into GRAM or USDT."""
    currency = str(currency or "").upper()
    try:
        usd = float(payable_usd or 0)
    except (TypeError, ValueError):
        usd = 0.0
    rates = rates or get_rates()
    if usd <= 0:
        return {
            "ok": True,
            "amount": "0",
            "amount_display": "0",
            "rate_uah": None,
            "currency": currency,
            "available": True,
        }
    if not math.isfinite(usd):
        return {"ok": False, "available": False, "error": "Невірна сума оплати", "currency": currency}
    usdt_uah = (rates.get("usdt_uah") or {})
    if currency in ("USDT", "USDT_TON"):
        rounded = round_up_usdt(usd)
        rate_uah = float(usdt_uah["rate"]) if usdt_uah.get("available") else None
        display = format_crypto_amount(rounded, "USDT_TON")
        quote = {
            "ok": True,
            "available": True,
            "currency": "USDT_TON",
            "amount": display,
            "amount_display": display,
            "rate_uah": rate_uah,
            "usd_amount": usd,
            "updated_at": usdt_uah.get("updated_at"),
            "updated_at_iso": usdt_uah.get("updated_at_iso") or "",
            "source": "fragment-usd",
        }
        if not _quote_amount_ok(quote):
            return {"ok": False, "available": False, "error": UNAVAILABLE_USDT, "currency": "USDT_TON"}
        return quote
    if currency in ("GRAM", "GRAM_TON"):
        gram_usd = rates.get("gram_usd") or {}
        gram_uah = rates.get("gram_uah") or {}
        if not gram_usd.get("available"):
            return {"ok": False, "available": False, "error": UNAVAILABLE_GRAM, "currency": "GRAM"}
        rate_usd = float(gram_usd["rate"])
        raw = usd / rate_usd
        rate_uah = float(gram_uah["rate"]) if gram_uah.get("available") else None
        rounded = round_up_gram(raw, rate_uah)
        display = format_crypto_amount(rounded, "GRAM")
        quote = {
            "ok": True,
            "available": True,
            "currency": "GRAM",
            "amount": display,
            "amount_display": display,
            "rate_uah": rate_uah,
            "rate_usd": rate_usd,
            "usd_amount": usd,
            "updated_at": gram_usd.get("updated_at"),
            "updated_at_iso": gram_usd.get("updated_at_iso") or "",
            "source": gram_usd.get("source") or "fragment-usd",
        }
        if not _quote_amount_ok(quote):
            return {"ok": False, "available": False, "error": UNAVAILABLE_GRAM, "currency": "GRAM"}
        return quote
    return {"ok": False, "available": False, "error": "Невідома криптовалюта", "currency": currency}
