"""Live USDT/UAH and GRAM/UAH rates for Telegram crypto checkout.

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

GRAM_JETTON = "EQC47093oX5Xhb0xuk2lCr2RhS8rj-vul61u4W2UH5ORmG_O"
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


def _cached(key, allow_stale=False):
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


def _store(key, entry):
    _cache[key] = dict(entry)
    return dict(entry)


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


def _fetch_gram_usd_ston():
    data = _http_json(f"https://api.ston.fi/v1/assets/{GRAM_JETTON}")
    asset = (data or {}).get("asset") or data or {}
    rate = _positive_float(asset.get("dex_usd_price") or asset.get("dex_price_usd"))
    if rate:
        return _entry(rate, "stonfi")
    return None


def _fetch_gram_usd_tonapi():
    data = _http_json(
        f"https://tonapi.io/v2/rates?tokens={GRAM_JETTON}&currencies=usd"
    )
    rates = (data or {}).get("rates") or {}
    token = rates.get(GRAM_JETTON) or rates.get(GRAM_JETTON.lower()) or {}
    prices = token.get("prices") or token
    rate = _positive_float(prices.get("USD") or prices.get("usd"))
    if rate:
        return _entry(rate, "tonapi")
    return None


def _fetch_gram_usd_dedust():
    data = _http_json(f"https://api.dedust.io/v2/assets/{GRAM_JETTON}")
    if isinstance(data, dict):
        rate = _positive_float(
            data.get("price")
            or data.get("usd_price")
            or ((data.get("asset") or {}).get("price"))
        )
        if rate:
            return _entry(rate, "dedust")
    return None


def _fetch_gram_usd_coingecko():
    data = _http_json("https://api.coingecko.com/api/v3/simple/price?ids=gram-2&vs_currencies=usd,uah")
    gram = (data or {}).get("gram-2") or {}
    rate = _positive_float(gram.get("usd"))
    if rate:
        return _entry(rate, "coingecko")
    return None


def _fetch_gram_uah_coingecko():
    data = _http_json("https://api.coingecko.com/api/v3/simple/price?ids=gram-2&vs_currencies=uah,usd")
    gram = (data or {}).get("gram-2") or {}
    rate = _positive_float(gram.get("uah"))
    if rate:
        return _entry(rate, "coingecko")
    return None


def get_usdt_uah(force=False):
    with _lock:
        if not force:
            fresh = _cached("usdt_uah")
            if fresh:
                return fresh
        fetched = _try_sources((
            _fetch_usdt_uah_binance,
            _fetch_usdt_uah_coingecko,
            _fetch_usdt_uah_monobank,
            _fetch_usdt_uah_nbu,
        ))
        if fetched:
            return _store("usdt_uah", fetched)
        stale = _cached("usdt_uah", allow_stale=True)
        if stale:
            return stale
        return {
            "rate": None,
            "source": "",
            "updated_at": None,
            "updated_at_iso": "",
            "available": False,
        }


def get_gram_usd(force=False):
    with _lock:
        if not force:
            fresh = _cached("gram_usd")
            if fresh:
                return fresh
        fetched = _try_sources((
            _fetch_gram_usd_ston,
            _fetch_gram_usd_tonapi,
            _fetch_gram_usd_dedust,
            _fetch_gram_usd_coingecko,
        ))
        if fetched:
            return _store("gram_usd", fetched)
        stale = _cached("gram_usd", allow_stale=True)
        if stale:
            return stale
        return {
            "rate": None,
            "source": "",
            "updated_at": None,
            "updated_at_iso": "",
            "available": False,
        }


def get_gram_uah(force=False):
    gram_usd = get_gram_usd(force=force)
    usdt_uah = get_usdt_uah(force=force)
    if gram_usd.get("available") and usdt_uah.get("available"):
        rate = float(gram_usd["rate"]) * float(usdt_uah["rate"])
        ts = min(float(gram_usd.get("updated_at") or 0), float(usdt_uah.get("updated_at") or 0)) or _now_ts()
        entry = _entry(rate, f"{gram_usd.get('source')}+{usdt_uah.get('source')}", ts=ts)
        with _lock:
            return _store("gram_uah", entry)
    try:
        direct = _fetch_gram_uah_coingecko()
        if direct:
            with _lock:
                return _store("gram_uah", direct)
    except Exception as exc:
        logging.info("direct GRAM/UAH fallback failed: %s", exc)
    with _lock:
        stale = _cached("gram_uah", allow_stale=True)
        if stale:
            return stale
    return {
        "rate": None,
        "source": "",
        "updated_at": None,
        "updated_at_iso": "",
        "available": False,
    }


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
    # Normalize binary float noise (e.g. 1.6500000000000001) before ceiling.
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
        return Decimal("0")
    rate = _positive_float(gram_uah_rate)
    # Cheap tokens (1 GRAM < 1 UAH) are paid in whole coins; otherwise 2 decimals.
    if rate is not None and rate < 1:
        rounded = _ceil_to(value, 0)
        if rounded < 1:
            rounded = Decimal("1")
        return rounded
    rounded = _ceil_to(value, 2)
    if rounded < Decimal("0.01"):
        rounded = Decimal("0.01")
    return rounded


def format_crypto_amount(amount, currency):
    currency = str(currency or "").upper()
    if currency in ("USDT", "USDT_TON"):
        quantized = round_up_usdt(amount) if not isinstance(amount, Decimal) else amount
        return f"{quantized:.2f}"
    quantized = amount if isinstance(amount, Decimal) else Decimal(str(amount or 0))
    if quantized == quantized.to_integral_value():
        return str(int(quantized))
    return f"{quantized:.2f}"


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
    if currency in ("USDT", "USDT_TON"):
        info = rates.get("usdt_uah") or {}
        if not info.get("available"):
            return {"ok": False, "available": False, "error": UNAVAILABLE_USDT, "currency": "USDT_TON"}
        rate = float(info["rate"])
        raw = payable / rate
        rounded = round_up_usdt(raw)
        return {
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
    if currency in ("GRAM", "GRAM_TON"):
        info = rates.get("gram_uah") or {}
        if not info.get("available"):
            return {"ok": False, "available": False, "error": UNAVAILABLE_GRAM, "currency": "GRAM"}
        rate = float(info["rate"])
        raw = payable / rate
        rounded = round_up_gram(raw, rate)
        display = format_crypto_amount(rounded, "GRAM")
        return {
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
    return {"ok": False, "available": False, "error": "Невідома криптовалюта", "currency": currency}


def quote_crypto_from_usd(payable_usd, currency, rates=None):
    """Convert a USD amount (Fragment auto-price) into GRAM or USDT."""
    currency = str(currency or "").upper()
    usd = float(payable_usd or 0)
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
    usdt_uah = (rates.get("usdt_uah") or {})
    if currency in ("USDT", "USDT_TON"):
        rounded = round_up_usdt(usd)
        rate_uah = float(usdt_uah["rate"]) if usdt_uah.get("available") else None
        display = format_crypto_amount(rounded, "USDT_TON")
        return {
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
    if currency in ("GRAM", "GRAM_TON"):
        gram_usd = rates.get("gram_usd") or {}
        gram_uah = rates.get("gram_uah") or {}
        if not gram_usd.get("available"):
            return {"ok": False, "available": False, "error": UNAVAILABLE_GRAM, "currency": "GRAM"}
        rate_usd = float(gram_usd["rate"])
        raw = usd / rate_usd
        rate_uah = float(gram_uah["rate"]) if gram_uah.get("available") else None
        rounded = round_up_gram(raw, rate_uah if rate_uah is not None else (rate_usd * float(usdt_uah.get("rate") or 0) or None))
        display = format_crypto_amount(rounded, "GRAM")
        return {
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
    return {"ok": False, "available": False, "error": "Невідома криптовалюта", "currency": currency}
