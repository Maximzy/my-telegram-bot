"""Automatic Telegram Stars / Premium delivery via Fragment providers.

Primary provider: fragment_space (https://api.fragment-api.space, no-KYC, 0.25% fee),
paid from the shop's own TON wallet (FRAGMENT_WALLET_SEED).
Optional providers: fragmentapi and qonix (FRAGMENT_API_KEY).

Safety rules:
- Disabled unless FRAGMENT_AUTO_DELIVERY_ENABLED or the admin toggle turns it on.
- One delivery row per order (primary key) is claimed atomically before any
  purchase call, so webhook retries, double clicks and restarts never buy twice.
- A purchase whose outcome is unknown (network error / timeout) is marked
  "uncertain" and is NEVER retried automatically.
- Any problem falls back to manual fulfillment and notifies the admin.
- The wallet seed and API keys are never returned, stored in the DB, or logged.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime

FRAGMENT_SPACE_BASE = "https://api.fragment-api.space"
FRAGMENTAPI_BASE = "https://v1.fragmentapi.app/api/v1/partner"
QONIX_BASE = "https://api.qonixcore.com/v1"
PROVIDERS = ("fragment_space", "fragmentapi", "qonix")
SETTING_ENABLED = "fragment_auto_delivery_enabled"
SETTING_PAYMENT_METHOD = "fragment_payment_method"
PAYMENT_METHODS = ("auto", "usdt_ton", "ton")
USDT_TON_JETTON_MASTER = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"
TONAPI_BASE = "https://tonapi.io/v2"
TONCENTER_BASE = "https://toncenter.com"
# TonCenter v3 sits behind Cloudflare, which rejects the default Python-urllib User-Agent (403).
TONCENTER_HEADERS = {"User-Agent": "nezuko-shop/1.0"}
USDT_TON_DECIMALS = 6
BALANCE_CACHE_TTL_SEC = 60
# TON kept on the wallet for network fees when paying Stars in USDT on TON.
USDT_GAS_RESERVE_TON = 0.05
BALANCE_TIMEOUT_SEC = 8
HTTP_TIMEOUT_SEC = 60
POLL_INTERVAL_SEC = 3
POLL_MAX_SEC = 90
MIN_STARS = 50
PREMIUM_MONTHS = (3, 6, 12)

_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
_STARS_PACK_RE = re.compile(r"⭐\s*(\d+)\s*Зірок", re.IGNORECASE)
_PREMIUM_LABELS = {
    "telegram premium 3 міс": 3,
    "telegram premium 6 міс": 6,
    "telegram premium 12 міс": 12,
    "prem_3m": 3,
    "prem_6m": 6,
    "prem_12m": 12,
}
_TRUE = ("1", "true", "yes", "on", "enabled")
_FALSE = ("0", "false", "no", "off", "disabled")

_ctx = {}
_http_impl = None  # tests inject a fake transport
_lock = threading.Lock()
_balance_cache = {}  # address -> (monotonic time, balances dict)
_balance_cache_lock = threading.Lock()
# Anonymous TonCenter allows about 1 request per second. Keep >= 1.1 s between calls.
_TONCENTER_MIN_INTERVAL_SEC = 1.1
_TONCENTER_RETRY_429_SEC = 1.5
_toncenter_gate = threading.Lock()
_toncenter_last = 0.0


def configure(**kwargs):
    """Wire DB / settings / notification callbacks from main.py."""
    _ctx.update(kwargs)


def set_http_impl(fn):
    global _http_impl
    _http_impl = fn


def _now():
    fn = _ctx.get("now")
    if fn:
        return fn()
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _db_exec(sql, params=()):
    return _ctx["db_exec"](sql, params)


def _db_one(sql, params=()):
    return _ctx["db_query_one"](sql, params)


def _db_all(sql, params=()):
    return _ctx["db_query"](sql, params)


def _rowcount(cur):
    try:
        return int(getattr(cur, "rowcount", -1))
    except (TypeError, ValueError):
        return -1


def _get_setting(key, default=""):
    fn = _ctx.get("get_setting")
    return fn(key, default) if fn else default


def _set_setting(key, value):
    _ctx["set_setting"](key, value)


# ── schema ────────────────────────────────────────────────────────────────
def ensure_schema(connection, execute):
    """Create the delivery tracking table. Safe to run on every start."""
    execute(
        connection,
        "CREATE TABLE IF NOT EXISTS fragment_deliveries ("
        "order_id TEXT PRIMARY KEY, kind TEXT, recipient TEXT, quantity INTEGER DEFAULT 0, "
        "months INTEGER DEFAULT 0, provider TEXT, status TEXT, provider_ref TEXT, "
        "cost_ton REAL, error TEXT, attempts INTEGER DEFAULT 0, notified INTEGER DEFAULT 0, "
        "created_at TEXT, updated_at TEXT)",
    )
    # Which currency paid for the delivery: 'usdt_ton' or 'ton'. Old rows stay NULL.
    execute(connection, "ALTER TABLE fragment_deliveries ADD COLUMN payment_method TEXT")


# ── configuration ─────────────────────────────────────────────────────────
def provider_name() -> str:
    raw = (os.environ.get("FRAGMENT_PROVIDER") or "fragment_space").strip().lower()
    return raw if raw in PROVIDERS else "fragment_space"


def _env_enabled():
    raw = (os.environ.get("FRAGMENT_AUTO_DELIVERY_ENABLED") or "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return None


def is_enabled() -> bool:
    db_val = str(_get_setting(SETTING_ENABLED, "") or "").strip().lower()
    if db_val in _TRUE:
        return True
    if db_val in _FALSE:
        return False
    return bool(_env_enabled())


def set_enabled(enabled: bool):
    _set_setting(SETTING_ENABLED, "1" if enabled else "0")


def _normalize_payment_method(raw):
    value = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if value in ("usdt", "usdt_ton", "usdtton"):
        return "usdt_ton"
    if value in ("ton", "gram", "grams"):
        return "ton"
    if value == "auto":
        return "auto"
    return None


def payment_method_setting() -> str:
    """Configured currency mode: DB setting, else FRAGMENT_PAYMENT_METHOD, else 'auto'."""
    db_val = _normalize_payment_method(_get_setting(SETTING_PAYMENT_METHOD, ""))
    if db_val:
        return db_val
    env_val = _normalize_payment_method(os.environ.get("FRAGMENT_PAYMENT_METHOD"))
    return env_val or "auto"


def set_payment_method(method) -> bool:
    value = _normalize_payment_method(method)
    if not value:
        return False
    _set_setting(SETTING_PAYMENT_METHOD, value)
    return True


def _float_env(name):
    raw = (os.environ.get(name) or "").strip().replace(",", ".")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


DEFAULT_MAX_ORDER_STARS = 10000
DEFAULT_MAX_ORDER_TON = 50.0
DEFAULT_DAILY_MAX_TON = 200.0
DEFAULT_DAILY_MAX_STARS = 50000


def _limit_env(name, default):
    """Env limit; unset/invalid -> safe default. Explicit '0'/'off' disables."""
    raw = (os.environ.get(name) or "").strip().lower().replace(",", ".")
    if raw in ("0", "off", "none", "unlimited"):
        return None
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def max_order_stars():
    v = _limit_env("FRAGMENT_MAX_ORDER_STARS", DEFAULT_MAX_ORDER_STARS)
    return int(v) if v else None


def max_order_ton():
    return _limit_env("FRAGMENT_MAX_ORDER_TON", DEFAULT_MAX_ORDER_TON)


def daily_max_ton():
    return _limit_env("FRAGMENT_DAILY_MAX_TON", DEFAULT_DAILY_MAX_TON)


def daily_max_stars():
    v = _limit_env("FRAGMENT_DAILY_MAX_STARS", DEFAULT_DAILY_MAX_STARS)
    return int(v) if v else None


def _daily_usage(exclude_order_id=""):
    """Stars and TON spent (or in flight) by auto-delivery since local midnight."""
    day = datetime.now().strftime("%Y-%m-%d")
    rows = _db_all(
        "SELECT kind, quantity, cost_ton, status FROM fragment_deliveries "
        "WHERE order_id != ? AND status IN ('delivered', 'processing', 'uncertain') "
        "AND COALESCE(updated_at, created_at, '') LIKE ?",
        (str(exclude_order_id or ""), day + "%"),
    )
    stars, ton = 0, 0.0
    for kind, qty, cost, _status in rows or []:
        if str(kind or "") == "stars":
            try:
                stars += int(qty or 0)
            except (TypeError, ValueError):
                pass
        try:
            ton += float(cost or 0)
        except (TypeError, ValueError):
            pass
    return stars, ton


def _wallet_seed_b64():
    """Return the base64 seed for fragment_space, or '' if missing/invalid."""
    raw = (os.environ.get("FRAGMENT_WALLET_SEED") or "").strip()
    if not raw:
        return ""
    words = raw.split()
    if len(words) > 1:
        if len(words) not in (12, 24):
            return ""
        phrase = " ".join(w.lower() for w in words)
        return base64.b64encode(phrase.encode("utf-8")).decode("ascii")
    # Already base64? Accept only if it decodes to a word phrase.
    try:
        decoded = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=False).decode("utf-8")
        if len(decoded.split()) in (12, 24):
            return raw
    except Exception:
        pass
    return ""


def _api_key():
    return (os.environ.get("FRAGMENT_API_KEY") or "").strip()


def is_configured() -> bool:
    if provider_name() == "fragment_space":
        return bool(_wallet_seed_b64())
    return bool(_api_key())


def _secrets():
    out = []
    raw = (os.environ.get("FRAGMENT_WALLET_SEED") or "").strip()
    if raw:
        out.append(raw)
        out.extend(w for w in raw.split() if len(w) >= 3)
        seed_b64 = _wallet_seed_b64()
        if seed_b64:
            out.append(seed_b64)
    key = _api_key()
    if key:
        out.append(key)
    return out


def redact(text) -> str:
    text = str(text or "")
    for secret in _secrets():
        if secret and secret in text:
            text = text.replace(secret, "***")
    return text[:500]


# ── recipient / product parsing ───────────────────────────────────────────
def normalize_username(raw):
    value = str(raw or "").strip()
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if value.lower().startswith(prefix):
            value = value[len(prefix):]
            break
    value = value.lstrip("@").strip()
    if not _USERNAME_RE.match(value):
        return None
    return value


def classify_pack(pack):
    """Return {'kind': 'stars', 'stars': n} / {'kind': 'premium', 'months': m} / None."""
    text = str(pack or "").strip()
    if not text or "бонус" in text.lower():
        return None
    months = _PREMIUM_LABELS.get(text.lower())
    if months:
        return {"kind": "premium", "months": months}
    m = _STARS_PACK_RE.search(text)
    if m:
        return {"kind": "stars", "stars": int(m.group(1))}
    return None


# ── HTTP ──────────────────────────────────────────────────────────────────
def _http(method, url, headers=None, body=None, timeout=HTTP_TIMEOUT_SEC):
    """Return (status_code, parsed_json_or_dict). Raises on transport failure."""
    if _http_impl is not None:
        return _http_impl(method, url, headers or {}, body, timeout)
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    try:
        parsed = json.loads(raw) if raw else {}
    except Exception:
        parsed = {"raw": raw[:300]}
    if not isinstance(parsed, dict):
        parsed = {"data": parsed}
    return status, parsed


class ProviderError(Exception):
    def __init__(self, message, uncertain=False, ref="", insufficient=False, payment_method="",
                 unsupported_method=False, async_insufficient_usdt=False):
        super().__init__(message)
        self.uncertain = uncertain
        self.ref = ref
        # True only for an explicit pre-purchase "not enough balance" rejection.
        self.insufficient = insufficient
        # True only for an explicit pre-purchase rejection of the payment method itself.
        self.unsupported_method = unsupported_method
        self.payment_method = payment_method
        # True only when an accepted job later failed because the wallet has no USDT.
        self.async_insufficient_usdt = async_insufficient_usdt


def _err_text(status, payload):
    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, dict):
        code = err.get("error_code") or err.get("code") or ""
        msg = err.get("message") or ""
        text = f"{code}: {msg}".strip(": ")
    else:
        text = str(err or payload.get("message") or payload.get("detail") or "")
    return redact(f"HTTP {status} {text}".strip())


_INSUFFICIENT_CODES = ("INSUFFICIENT_BALANCE", "INSUFFICIENT_WALLET_BALANCE", "INSUFFICIENT_FUNDS",
                       "INSUFFICIENT_USDT", "INSUFFICIENT_TON")


def _payload_has_request_id(payload):
    if not isinstance(payload, dict):
        return False
    if payload.get("request_id"):
        return True
    data = payload.get("data")
    return isinstance(data, dict) and bool(data.get("request_id"))


def _is_pre_purchase_insufficient(status, payload):
    """True only when the purchase POST itself was rejected for low balance (nothing spent).

    Never true for 5xx, timeouts, or any response that already carries a request_id.
    """
    if not isinstance(payload, dict):
        return False
    if status >= 500 or status < 400:
        if not (status < 500 and payload.get("success") is False):
            return False
    if _payload_has_request_id(payload):
        return False
    text = _err_text(status, payload).upper()
    if any(code in text for code in _INSUFFICIENT_CODES):
        return True
    low = text.lower()
    return "insufficient" in low and ("balance" in low or "fund" in low or "usdt" in low)


def _is_pre_purchase_unsupported_method(status, payload):
    """True only when the purchase POST was rejected because the payment method is not supported."""
    if not isinstance(payload, dict):
        return False
    if status >= 500:
        return False
    if status < 400 and payload.get("success") is not False:
        return False
    if _payload_has_request_id(payload):
        return False
    low = _err_text(status, payload).lower()
    if "payment_method" not in low and "payment method" not in low and "usdt" not in low:
        return False
    return any(w in low for w in (
        "unsupported", "not supported", "not_supported", "invalid", "only ton", "not allowed", "unknown",
    ))


# ── wallet balances (optional, public data only) ───────────────────────────
def wallet_address() -> str:
    return (os.environ.get("FRAGMENT_WALLET_ADDRESS") or "").strip()


def _b64_addr_key(addr):
    """Normalize a friendly TON address to its 32-byte hash (hex) for comparison."""
    raw = str(addr or "").strip()
    if not raw:
        return ""
    if ":" in raw:
        return raw.split(":", 1)[1].lower()
    try:
        decoded = base64.b64decode(raw.replace("-", "+").replace("_", "/") + "=" * (-len(raw) % 4))
        if len(decoded) == 36:
            return decoded[2:34].hex()
    except Exception:
        pass
    return raw.lower()


def wallet_balances(force=False):
    """Return {'ton': float, 'usdt': float, 'address': str} or None when unknown.

    Uses public TON APIs and only the public address from FRAGMENT_WALLET_ADDRESS.
    The seed is never used or sent anywhere for this lookup.
    TonAPI is tried first; if it fails, TonCenter is used as a fallback.
    A successful result is cached per address for BALANCE_CACHE_TTL_SEC seconds.
    Pass force=True to bypass the cached value and query the network again.
    """
    address = wallet_address()
    if not address or provider_name() != "fragment_space":
        return None
    if not force:
        cached = _cached_wallet_balance(address)
        if cached is not None:
            return cached
    result, tonapi_reason = _tonapi_wallet_balances(address)
    if result is None:
        result, toncenter_reason = _toncenter_wallet_balances(address)
        if result is None:
            logging.warning(
                "fragment wallet balance unavailable: tonapi: %s; toncenter: %s",
                redact(tonapi_reason), redact(toncenter_reason),
            )
            return None
    with _balance_cache_lock:
        _balance_cache[address] = (time.monotonic(), dict(result))
    return dict(result)


def _cached_wallet_balance(address):
    """Return a fresh (within TTL) cached balance for the address, or None."""
    with _balance_cache_lock:
        entry = _balance_cache.get(address)
        if not entry:
            return None
        saved_at, value = entry
        if time.monotonic() - saved_at > BALANCE_CACHE_TTL_SEC:
            return None
        return dict(value)


def reset_wallet_balance_cache():
    """Drop all cached wallet balances (used by tests)."""
    with _balance_cache_lock:
        _balance_cache.clear()


def _tonapi_wallet_balances(address):
    """Return (balances, '') from TonAPI, or (None, reason)."""
    quoted = urllib.parse.quote(address, safe="")
    try:
        st, acc = _http("GET", f"{TONAPI_BASE}/accounts/{quoted}", timeout=BALANCE_TIMEOUT_SEC)
        if st != 200 or not isinstance(acc, dict) or acc.get("balance") is None or "raw" in acc:
            return None, f"HTTP {st}"
        ton = int(str(acc.get("balance"))) / 1e9
        st, jets = _http("GET", f"{TONAPI_BASE}/accounts/{quoted}/jettons", timeout=BALANCE_TIMEOUT_SEC)
        if st != 200 or not isinstance(jets, dict) or "raw" in jets:
            return None, f"jettons HTTP {st}"
    except Exception as exc:
        return None, redact(exc) or exc.__class__.__name__
    usdt = 0.0
    master_key = _b64_addr_key(USDT_TON_JETTON_MASTER)
    for entry in jets.get("balances") or []:
        if not isinstance(entry, dict):
            continue
        jetton = entry.get("jetton") if isinstance(entry.get("jetton"), dict) else {}
        if _b64_addr_key(jetton.get("address")) != master_key:
            continue
        try:
            decimals = int(jetton.get("decimals", 6))
            usdt = int(str(entry.get("balance") or "0")) / (10 ** decimals)
        except (TypeError, ValueError):
            usdt = 0.0
    return {"ton": ton, "usdt": usdt, "address": address}, ""


def _toncenter_pace():
    """Wait so consecutive TonCenter requests are at least _TONCENTER_MIN_INTERVAL_SEC apart.

    Skipped while tests inject a fake HTTP transport, so the suite stays fast.
    """
    global _toncenter_last
    with _toncenter_gate:
        interval = float(_TONCENTER_MIN_INTERVAL_SEC or 0)
        if _toncenter_last and interval > 0 and _http_impl is None:
            wait = interval - (time.monotonic() - _toncenter_last)
            if wait > 0:
                time.sleep(wait)
        _toncenter_last = time.monotonic()


def _toncenter_get(url):
    _toncenter_pace()
    return _http("GET", url, headers=TONCENTER_HEADERS, timeout=BALANCE_TIMEOUT_SEC)


def _toncenter_wallet_balances(address):
    """Return (balances, '') from TonCenter, or (None, reason)."""
    quoted = urllib.parse.quote(address, safe="")
    master_q = urllib.parse.quote(USDT_TON_JETTON_MASTER, safe="")
    try:
        st, acc = _toncenter_get(f"{TONCENTER_BASE}/api/v2/getAddressBalance?address={quoted}")
        if st != 200 or not isinstance(acc, dict) or acc.get("ok") is not True or acc.get("result") is None:
            return None, f"HTTP {st}"
        ton = int(str(acc.get("result"))) / 1e9
        jet_url = (
            f"{TONCENTER_BASE}/api/v3/jetton/wallets?owner_address={quoted}&jetton_address={master_q}"
        )
        st, jets = _toncenter_get(jet_url)
        if st == 429:
            if _http_impl is None:
                time.sleep(float(_TONCENTER_RETRY_429_SEC or 0))
            st, jets = _toncenter_get(jet_url)
        if st != 200 or not isinstance(jets, dict) or not isinstance(jets.get("jetton_wallets"), list):
            return None, f"jettons HTTP {st}"
    except Exception as exc:
        return None, redact(exc) or exc.__class__.__name__
    usdt = 0.0
    master_key = _b64_addr_key(USDT_TON_JETTON_MASTER)
    for entry in jets.get("jetton_wallets") or []:
        if not isinstance(entry, dict):
            continue
        jetton = entry.get("jetton")
        if isinstance(jetton, dict):
            jetton = jetton.get("address")
        # TonCenter v3 returns raw "0:<hex>" master addresses; _b64_addr_key handles both forms.
        if _b64_addr_key(jetton) != master_key:
            continue
        try:
            usdt = int(str(entry.get("balance") or "0")) / (10 ** USDT_TON_DECIMALS)
        except (TypeError, ValueError):
            return None, "invalid jetton balance"
    return {"ton": ton, "usdt": usdt, "address": address}, ""


def _price_estimates(item):
    """Return (ton_needed, usdt_needed) for the item, or (None, None)."""
    prices = _space_prices()
    if not prices:
        return None, None
    try:
        rate = float(prices.get("commission_rate_no_kyc") or 0.25) / 100.0
        if item["kind"] == "stars":
            n = int(item["stars"])
            ton = float(prices["stars"]["price_with_commission_no_kyc"]) * n
            usdt_raw = prices["stars"].get("price_per_star_usdt_ton")
            usdt = float(usdt_raw) * n * (1 + rate) if usdt_raw is not None else None
        else:
            prem = prices["premium"][f"{int(item['months'])}_months"]
            ton = float(prem["price_with_commission_no_kyc"])
            usdt_raw = prem.get("base_usdt_ton")
            usdt = float(usdt_raw) * (1 + rate) if usdt_raw is not None else None
        return ton, usdt
    except Exception:
        return None, None


def _auto_first_method(item, balances):
    """Pick the first currency for Stars in 'auto' mode."""
    if not balances:
        return "usdt_ton"  # user prefers USDT on TON; TON is tried only after an explicit low-balance rejection
    ton_needed, usdt_needed = _price_estimates(item)
    ton_bal = float(balances.get("ton") or 0)
    usdt_bal = float(balances.get("usdt") or 0)
    if usdt_needed is not None and usdt_bal + 1e-9 >= usdt_needed and ton_bal + 1e-9 >= USDT_GAS_RESERVE_TON:
        return "usdt_ton"
    if usdt_needed is None and usdt_bal > 0 and ton_bal + 1e-9 >= USDT_GAS_RESERVE_TON:
        return "usdt_ton"  # USDT price unknown, but the wallet holds USDT and gas
    if ton_needed is not None and ton_bal + 1e-9 >= ton_needed + USDT_GAS_RESERVE_TON:
        return "ton"
    # Neither is clearly enough: still try USDT first, then TON on explicit low balance.
    return "usdt_ton"


def _space_prices():
    try:
        status, payload = _http("GET", FRAGMENT_SPACE_BASE + "/api/v1/prices", timeout=10)
        if status == 200 and payload.get("success", True):
            return payload
    except Exception as exc:
        logging.info("fragment prices unavailable: %s", redact(exc))
    return None


def _estimate_cost_ton(item):
    prices = _space_prices()
    if not prices:
        return None
    try:
        if item["kind"] == "stars":
            per = float(prices["stars"]["price_with_commission_no_kyc"])
            return per * int(item["stars"])
        prem = prices["premium"][f"{int(item['months'])}_months"]
        return float(prem["price_with_commission_no_kyc"])
    except Exception:
        return None


def _is_async_insufficient_usdt(state, err):
    """True only for a finished failed job whose error is specifically missing USDT.

    Generic INSUFFICIENT_BALANCE, timeouts and other failures are not included:
    those do not prove the USDT payment was rejected before funds moved.
    """
    if str(state or "").lower() != "failed":
        return False
    text = str(err or "")
    low = text.lower()
    if "insufficient_usdt" in low or "insufficient usdt" in low:
        return True
    return "usdt balance is" in low and ("required" in low or "insufficient" in low)


def _space_poll(request_id):
    deadline = time.time() + POLL_MAX_SEC
    while True:
        try:
            status, payload = _http(
                "GET", FRAGMENT_SPACE_BASE + "/api/v1/queue/" + urllib.parse.quote(str(request_id)), timeout=20
            )
        except Exception as exc:
            raise ProviderError(f"Не вдалося перевірити статус запиту: {redact(exc)}", uncertain=True, ref=request_id)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        state = str(data.get("status") or "").lower()
        if state == "completed":
            return data
        if state in ("failed", "timeout", "reconciliation_required"):
            err = data.get("error") or data.get("error_details") or state
            if isinstance(err, dict):
                code = err.get("error_code") or err.get("code") or ""
                msg = err.get("message") or ""
                err = f"{code}: {msg}".strip(": ") or state
            # failed/timeout does not prove funds did not move -> uncertain unless clearly rejected
            uncertain = state in ("timeout", "reconciliation_required")
            raise ProviderError(
                redact(f"Fragment: {state} ({err})"),
                uncertain=uncertain,
                ref=request_id,
                async_insufficient_usdt=_is_async_insufficient_usdt(state, err),
            )
        if time.time() >= deadline:
            raise ProviderError(f"Fragment ще обробляє запит ({state or 'queued'})", uncertain=True, ref=request_id)
        time.sleep(POLL_INTERVAL_SEC)


def _space_buy_once(item, username, order_id, method):
    seed = _wallet_seed_b64()
    body = {"username": "@" + username, "seed": seed, "payment_method": method}
    if item["kind"] == "stars":
        path = "/api/v1/stars/buy"
        body["amount"] = int(item["stars"])
    else:
        path = "/api/v1/premium/buy"
        body["duration"] = int(item["months"])
    try:
        status, payload = _http("POST", FRAGMENT_SPACE_BASE + path, body=body)
    except Exception as exc:
        raise ProviderError(f"Помилка з'єднання з Fragment: {redact(exc)}", uncertain=True, payment_method=method)
    if status >= 500:
        raise ProviderError(_err_text(status, payload), uncertain=True, payment_method=method)
    if status >= 400 or payload.get("success") is False:
        raise ProviderError(
            _err_text(status, payload),
            insufficient=_is_pre_purchase_insufficient(status, payload),
            unsupported_method=_is_pre_purchase_unsupported_method(status, payload),
            payment_method=method,
        )
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    request_id = str(data.get("request_id") or "")
    state = str(data.get("status") or "").lower()
    if request_id and state != "completed":
        _update(order_id, provider_ref=request_id)
        try:
            data = _space_poll(request_id)
        except ProviderError as exc:
            exc.payment_method = method
            raise
    ref = request_id or str(data.get("transaction_hash") or data.get("transaction_id") or data.get("tx_hash") or "")
    cost = None
    keys = ("cost_usdt", "amount_usdt", "total_usdt", "paid_usdt") if method == "usdt_ton" else ()
    for key in keys + ("cost_ton", "amount_ton", "total_ton", "paid_ton"):
        try:
            if data.get(key) is not None:
                cost = float(data.get(key))
                break
        except (TypeError, ValueError):
            pass
    return {"ref": ref, "cost_ton": cost, "payment_method": method}


def _buy_fragment_space(item, username, order_id, mode=None):
    """Buy Stars or Premium via fragment_space, choosing USDT on TON or TON.

    auto: use live balances when known, otherwise try usdt_ton first and switch to ton
    ONLY after an explicit pre-purchase rejection (low balance, or unsupported method
    for Premium). Timeouts / 5xx / unknown outcomes never trigger a second purchase.
    """
    mode = _normalize_payment_method(mode) or payment_method_setting()
    if mode == "ton":
        first = "ton"
    elif mode == "usdt_ton":
        first = "usdt_ton"
    else:
        first = _auto_first_method(item, wallet_balances())
    _record_method(order_id, first)
    try:
        return _space_buy_once(item, username, order_id, first)
    except ProviderError as exc:
        if first != "usdt_ton" or exc.uncertain:
            raise
        rejected_method = item["kind"] == "premium" and exc.unsupported_method
        low_balance_in_auto = mode == "auto" and exc.insufficient
        async_usdt_in_auto = mode == "auto" and bool(getattr(exc, "async_insufficient_usdt", False))
        if not (rejected_method or low_balance_in_auto or async_usdt_in_auto):
            raise
        logging.info(
            "fragment: USDT on TON rejected (%s), trying TON for %s",
            "unsupported method" if rejected_method else (
                "insufficient USDT after accept" if async_usdt_in_auto else "low balance"
            ),
            order_id,
        )
        _record_method(order_id, "ton")
        if async_usdt_in_auto:
            # Drop the failed USDT job id before submitting the TON purchase.
            try:
                _update(order_id, provider_ref="")
            except Exception as clear_exc:
                logging.info("fragment provider ref not cleared: %s", redact(clear_exc))
        try:
            result = _space_buy_once(item, username, order_id, "ton")
        except ProviderError as exc2:
            if exc2.insufficient and (low_balance_in_auto or async_usdt_in_auto):
                raise ProviderError(
                    "Недостатньо USDT і TON на гаманці: " + str(exc2),
                    uncertain=exc2.uncertain, ref=exc2.ref, insufficient=True, payment_method="ton",
                )
            raise
        result["fallback_from"] = "usdt_ton"
        return result


def _partner_recipient_hash(base, headers, kind, username, item):
    if kind == "stars":
        q = urllib.parse.urlencode({"username": username, "quantity": int(item["stars"])})
        url = f"{base}/star/recipient/search?{q}"
    else:
        q = urllib.parse.urlencode({"username": username, "months": int(item["months"])})
        url = f"{base}/premium/recipient/search?{q}"
    status, payload = _http("GET", url, headers=headers, timeout=20)
    if status >= 400:
        raise ProviderError(_err_text(status, payload))
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    h = data.get("recipient_hash") or data.get("recipient") or ""
    if isinstance(h, dict):
        h = h.get("recipient_hash") or ""
    if not h:
        raise ProviderError("Отримувача не знайдено у провайдера")
    return str(h)


def _buy_partner(base, item, username, order_id):
    key = _api_key()
    headers = {"API-Key": key, "Idempotency-Key": str(uuid.uuid5(uuid.NAMESPACE_URL, "fragment-order-" + str(order_id)))}
    try:
        rh = _partner_recipient_hash(base, headers, item["kind"], username, item)
        if item["kind"] == "stars":
            path, body = "/orders/star", {"username": username, "recipient_hash": rh, "quantity": int(item["stars"]), "wallet_type": "TON"}
        else:
            path, body = "/orders/premium", {"username": username, "recipient_hash": rh, "months": int(item["months"]), "wallet_type": "TON"}
        status, payload = _http("POST", base + path, headers=headers, body=body)
    except ProviderError:
        raise
    except Exception as exc:
        raise ProviderError(f"Помилка з'єднання з провайдером: {redact(exc)}", uncertain=True)
    if status >= 500:
        raise ProviderError(_err_text(status, payload), uncertain=True)
    if status >= 400 or payload.get("success") is False:
        raise ProviderError(_err_text(status, payload))
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    ref = str(data.get("order_id") or data.get("id") or "")
    state = str(data.get("status") or "").lower()
    cost = None
    try:
        if data.get("amount") is not None:
            cost = float(data.get("amount"))
    except (TypeError, ValueError):
        pass
    if state in ("failed", "error", "cancelled", "canceled"):
        raise ProviderError(redact(f"Провайдер: {state}"), ref=ref)
    if state and state not in ("completed", "done", "success", "delivered") and ref:
        _update(order_id, provider_ref=ref)
        deadline = time.time() + POLL_MAX_SEC
        while True:
            time.sleep(POLL_INTERVAL_SEC)
            try:
                st, pl = _http("GET", f"{base}/orders/{urllib.parse.quote(ref)}", headers={"API-Key": key}, timeout=20)
            except Exception as exc:
                raise ProviderError(f"Не вдалося перевірити статус: {redact(exc)}", uncertain=True, ref=ref)
            d = pl.get("data") if isinstance(pl.get("data"), dict) else pl
            state = str(d.get("status") or "").lower()
            if state in ("completed", "done", "success", "delivered"):
                break
            if state in ("failed", "error", "cancelled", "canceled"):
                raise ProviderError(redact(f"Провайдер: {state}"), ref=ref)
            if time.time() >= deadline:
                raise ProviderError(f"Провайдер ще обробляє замовлення ({state or 'pending'})", uncertain=True, ref=ref)
    return {"ref": ref, "cost_ton": cost}


def _buy(item, username, order_id, mode=None):
    provider = provider_name()
    if provider == "fragmentapi":
        return _buy_partner(FRAGMENTAPI_BASE, item, username, order_id)
    if provider == "qonix":
        return _buy_partner(QONIX_BASE, item, username, order_id)
    return _buy_fragment_space(item, username, order_id, mode=mode)


# ── delivery records ──────────────────────────────────────────────────────
_COLS = ("order_id", "kind", "recipient", "quantity", "months", "provider", "status",
         "provider_ref", "cost_ton", "error", "attempts", "created_at", "updated_at", "payment_method")


def _record_method(order_id, method):
    try:
        _update(order_id, payment_method=method or "")
    except Exception as exc:
        logging.info("fragment payment method not recorded: %s", redact(exc))


def get_delivery(order_id):
    row = _db_one(
        "SELECT " + ", ".join(_COLS) + " FROM fragment_deliveries WHERE order_id=?", (str(order_id),)
    )
    if not row:
        return None
    return dict(zip(_COLS, row))


def _update(order_id, **fields):
    if not fields:
        return
    fields["updated_at"] = _now()
    sets = ", ".join(f"{k}=?" for k in fields)
    _db_exec(f"UPDATE fragment_deliveries SET {sets} WHERE order_id=?", tuple(fields.values()) + (str(order_id),))


def _claim(order_id, item, recipient, retry=False):
    """Atomically claim the right to buy for this order. Returns True if claimed."""
    now = _now()
    qty = int(item.get("stars") or 0)
    months = int(item.get("months") or 0)
    if retry:
        cur = _db_exec(
            "UPDATE fragment_deliveries SET status='processing', attempts=attempts+1, error='', updated_at=? "
            "WHERE order_id=? AND status IN ('manual', 'failed')",
            (now, str(order_id)),
        )
        return _rowcount(cur) == 1
    try:
        _db_exec(
            "INSERT INTO fragment_deliveries (order_id, kind, recipient, quantity, months, provider, status, attempts, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (str(order_id), item["kind"], recipient or "", qty, months, provider_name(), "processing", 1, now, now),
        )
        return True
    except Exception:
        return False  # row already exists -> already handled


def _order_row(order_id):
    return _db_one("SELECT id, pack, player_id, chat_id, status FROM orders WHERE id=?", (str(order_id),))


def _notify_admin(text):
    fn = _ctx.get("notify_admin")
    if fn:
        try:
            fn(text)
        except Exception as exc:
            logging.warning("fragment admin notify failed: %s", redact(exc))


def _notify_buyer(chat_id, item):
    fn = _ctx.get("notify_buyer")
    if fn and chat_id:
        try:
            fn(chat_id, item)
        except Exception as exc:
            logging.warning("fragment buyer notify failed: %s", redact(exc))


def _complete_order(order_id, chat_id, pack):
    fn = _ctx.get("complete_order")
    if fn:
        try:
            fn(order_id, chat_id, pack)
        except Exception as exc:
            logging.warning("fragment complete order failed: %s", redact(exc))


def _item_label(item):
    if item["kind"] == "stars":
        return f"{item.get('stars')} ⭐"
    return f"Premium {item.get('months')} міс."


def _is_insufficient_delivery_error(exc):
    if getattr(exc, "insufficient", False) or getattr(exc, "async_insufficient_usdt", False):
        return True
    low = str(exc or "").lower()
    return (
        any(code.lower() in low for code in _INSUFFICIENT_CODES)
        or ("insufficient" in low and any(w in low for w in ("balance", "fund", "usdt", "ton", "gram")))
        or ("usdt balance is" in low and "required" in low)
        or "недостатньо" in low
    )


def _notify_insufficient_balance(exc):
    fn = _ctx.get("on_insufficient_balance")
    if fn and _is_insufficient_delivery_error(exc):
        try:
            fn()
        except Exception as hook_exc:
            logging.warning("fragment insufficient balance hook failed: %s", type(hook_exc).__name__)


def _fallback(order_id, reason, status="manual", item=None, recipient="", ref=""):
    _update(order_id, status=status, error=redact(reason), **({"provider_ref": ref} if ref else {}))
    label = _item_label(item) if item else ""
    _notify_admin(
        "🧩 FRAGMENT: потрібна ручна видача\n"
        f"🆔 {order_id}\n🎁 {label}\n📲 @{recipient or '—'}\n⚠️ {redact(reason)}"
        + (f"\n🔗 Запит: {ref}" if ref else "")
    )
    return {"ok": False, "status": status, "reason": reason}


def deliver_order(order_id, retry=False, trigger="auto"):
    """Try to deliver a paid Stars/Premium order. Never raises."""
    try:
        return _deliver_order(order_id, retry=retry, trigger=trigger)
    except Exception as exc:
        logging.error("fragment delivery crashed for %s: %s", order_id, redact(exc))
        try:
            row = get_delivery(order_id)
            if row and row["status"] == "processing":
                return _fallback(order_id, f"Внутрішня помилка: {redact(exc)}", status="uncertain")
        except Exception:
            pass
        return {"ok": False, "status": "error", "reason": "internal"}


def _deliver_order(order_id, retry=False, trigger="auto"):
    order_id = str(order_id or "").strip()
    row = _order_row(order_id)
    if not row:
        return {"ok": False, "status": "missing", "reason": "Замовлення не знайдено"}
    _oid, pack, tg_tag, chat_id, order_status = row
    item = classify_pack(pack)
    if not item:
        return {"ok": False, "status": "skipped", "reason": "Не Stars/Premium"}
    existing = get_delivery(order_id)
    if existing and not retry:
        return {"ok": existing["status"] == "delivered", "status": existing["status"], "reason": "already_tracked"}
    if retry:
        if not existing:
            return {"ok": False, "status": "missing", "reason": "Для цього замовлення немає запису Fragment"}
        if existing["status"] not in ("manual", "failed"):
            msg = {
                "delivered": "Вже доставлено",
                "processing": "Видача вже виконується",
                "uncertain": "Результат невідомий — перевірте гаманець перед повторною видачею",
            }.get(existing["status"], "Повтор неможливий")
            return {"ok": False, "status": existing["status"], "reason": msg}
    if str(order_status or "") in ("canceled", "cancelled", "refunded", "failed"):
        return {"ok": False, "status": "skipped", "reason": "Замовлення скасовано"}
    if str(order_status or "") == "done" and not retry:
        return {"ok": False, "status": "skipped", "reason": "Замовлення вже виконано"}

    recipient = normalize_username(tg_tag)
    if not _claim(order_id, item, recipient or str(tg_tag or ""), retry=retry):
        cur = get_delivery(order_id)
        return {"ok": False, "status": (cur or {}).get("status", "processing"), "reason": "already_tracked"}

    if not is_enabled():
        return _fallback(order_id, "Автовидача Fragment вимкнена", item=item, recipient=recipient)
    if not is_configured():
        return _fallback(order_id, "Провайдер Fragment не налаштований (немає seed/API key)", item=item, recipient=recipient)
    if not recipient:
        return _fallback(order_id, "Немає коректного Telegram username отримувача", item=item, recipient=str(tg_tag or ""))
    if item["kind"] == "stars":
        if int(item["stars"]) < MIN_STARS:
            return _fallback(order_id, f"Fragment приймає від {MIN_STARS} зірок", item=item, recipient=recipient)
        cap = max_order_stars()
        if cap and int(item["stars"]) > cap:
            return _fallback(order_id, f"Перевищено ліміт {cap} зірок на замовлення", item=item, recipient=recipient)
    elif int(item["months"]) not in PREMIUM_MONTHS:
        return _fallback(order_id, "Невідомий термін Premium", item=item, recipient=recipient)

    estimate = _estimate_cost_ton(item)
    ton_cap = max_order_ton()
    ton_cap_explicit = bool((os.environ.get("FRAGMENT_MAX_ORDER_TON") or "").strip())
    if ton_cap:
        if estimate is None and ton_cap_explicit:
            return _fallback(order_id, "Не вдалося оцінити вартість у TON для перевірки ліміту", item=item, recipient=recipient)
        if estimate is not None and estimate > ton_cap:
            return _fallback(order_id, f"Вартість ~{estimate:.3f} TON перевищує ліміт {ton_cap} TON", item=item, recipient=recipient)
    try:
        used_stars, used_ton = _daily_usage(order_id)
    except Exception as exc:
        logging.warning("fragment daily usage check failed: %s", redact(exc))
        used_stars, used_ton = None, None
    day_stars_cap = daily_max_stars()
    if day_stars_cap and item["kind"] == "stars" and used_stars is not None:
        if used_stars + int(item["stars"]) > day_stars_cap:
            return _fallback(
                order_id,
                f"Перевищено денний ліміт {day_stars_cap} зірок (сьогодні вже {used_stars})",
                item=item, recipient=recipient,
            )
    day_ton_cap = daily_max_ton()
    if day_ton_cap and used_ton is not None and estimate is not None:
        if used_ton + float(estimate) > day_ton_cap:
            return _fallback(
                order_id,
                f"Перевищено денний ліміт {day_ton_cap} TON (сьогодні вже ~{used_ton:.3f} TON)",
                item=item, recipient=recipient,
            )
    if estimate is not None:
        _update(order_id, cost_ton=round(estimate, 6))

    try:
        result = _buy(item, recipient, order_id)
    except ProviderError as exc:
        status = "uncertain" if exc.uncertain else "failed"
        result = _fallback(order_id, str(exc), status=status, item=item, recipient=recipient, ref=exc.ref)
        _notify_insufficient_balance(exc)
        return result
    except Exception as exc:
        return _fallback(order_id, f"Невідомий результат: {redact(exc)}", status="uncertain", item=item, recipient=recipient)

    fields = {"status": "delivered", "error": "", "provider_ref": result.get("ref") or ""}
    if result.get("cost_ton") is not None:
        fields["cost_ton"] = result["cost_ton"]
    _update(order_id, **fields)
    _complete_order(order_id, chat_id, pack)
    _notify_buyer(chat_id, item)
    _notify_admin(
        "🧩 FRAGMENT: автовидача виконана\n"
        f"🆔 {order_id}\n🎁 {_item_label(item)}\n📲 @{recipient}\n🏷 {provider_name()}"
        + (f"\n🔗 {result.get('ref')}" if result.get("ref") else "")
        + (f"\n💱 {'USDT (TON)' if result.get('payment_method') == 'usdt_ton' else 'TON'}" if result.get("payment_method") else "")
    )
    return {"ok": True, "status": "delivered", "payment_method": result.get("payment_method") or ""}


def schedule_delivery(order_id, trigger="auto"):
    """Run delivery in a background thread so payment flows are never blocked or broken."""
    def _run():
        deliver_order(order_id, trigger=trigger)
    try:
        threading.Thread(target=_run, daemon=True, name=f"fragment-{order_id}").start()
    except Exception as exc:
        logging.warning("fragment schedule failed: %s", redact(exc))


def maybe_schedule_for_paid_order(order_id):
    """Hook for payment confirmation paths. Only Stars/Premium orders are touched."""
    try:
        row = _order_row(order_id)
        if not row or not classify_pack(row[1]):
            return False
        schedule_delivery(order_id)
        return True
    except Exception as exc:
        logging.warning("fragment hook failed: %s", redact(exc))
        return False


def recover_interrupted():
    """After a restart, a row stuck in 'processing' has an unknown outcome."""
    try:
        rows = _db_all("SELECT order_id FROM fragment_deliveries WHERE status='processing'")
        for (oid,) in rows or []:
            _update(oid, status="uncertain", error="Сервер перезапустився під час видачі — перевірте гаманець")
        return len(rows or [])
    except Exception as exc:
        logging.warning("fragment recover failed: %s", redact(exc))
        return 0


# ── admin ─────────────────────────────────────────────────────────────────
def admin_status(limit=20):
    rows = _db_all(
        "SELECT " + ", ".join(_COLS) + " FROM fragment_deliveries ORDER BY updated_at DESC, created_at DESC LIMIT ?",
        (int(limit),),
    ) or []
    recent = []
    for r in rows:
        d = dict(zip(_COLS, r))
        recent.append({
            "order_id": d["order_id"],
            "kind": d["kind"],
            "recipient": d["recipient"] or "",
            "quantity": d["quantity"] or 0,
            "months": d["months"] or 0,
            "provider": d["provider"] or "",
            "status": d["status"] or "",
            "provider_ref": d["provider_ref"] or "",
            "cost_ton": d["cost_ton"],
            "error": redact(d["error"] or ""),
            "attempts": d["attempts"] or 0,
            "updated_at": d["updated_at"] or "",
            "can_retry": d["status"] in ("manual", "failed") and not str(d["order_id"]).startswith("TEST-"),
            "is_test": str(d["order_id"]).startswith("TEST-"),
            "payment_method": d.get("payment_method") or "",
        })
    env_enabled = _env_enabled()
    balances = None
    try:
        balances = wallet_balances()
    except Exception:
        balances = None
    return {
        "ok": True,
        "enabled": is_enabled(),
        "env_enabled": env_enabled,
        "db_toggle": str(_get_setting(SETTING_ENABLED, "") or ""),
        "configured": is_configured(),
        "provider": provider_name(),
        "provider_env": (os.environ.get("FRAGMENT_PROVIDER") or "").strip().lower(),
        "max_order_stars": max_order_stars(),
        "max_order_ton": max_order_ton(),
        "payment_method": payment_method_setting(),
        "payment_method_options": list(PAYMENT_METHODS),
        "payment_method_env": _normalize_payment_method(os.environ.get("FRAGMENT_PAYMENT_METHOD")) or "",
        "wallet_address_configured": bool(wallet_address()),
        "wallet_balances": (
            {"ton": round(balances["ton"], 4), "usdt": round(balances["usdt"], 4)} if balances else None
        ),
        "recent": recent,
    }


TEST_ORDER_PREFIX = "TEST-"


def delete_test_deliveries(order_id: str | None = None) -> int:
    """Delete finished admin test deliveries (order_id starting with 'TEST-').

    Real customer orders are never touched, and test rows that are still
    'pending' or 'processing' are kept. Pass order_id to delete one test row,
    or None to delete every finished test row. Returns the number of deleted rows.
    Raises ValueError if order_id is given and does not start with 'TEST-'.
    """
    # substr(...) instead of LIKE 'TEST-%': in LIKE the '_' is a wildcard and
    # SQLite compares LIKE case-insensitively, so 'testX...' could slip through.
    finished = "substr(order_id, 1, 5) = ? AND COALESCE(status, '') NOT IN ('pending', 'processing')"
    if order_id is not None:
        oid = str(order_id).strip()
        if not oid.startswith(TEST_ORDER_PREFIX):
            raise ValueError("Можна видаляти лише тестові записи TEST-")
        cur = _db_exec(
            "DELETE FROM fragment_deliveries WHERE order_id = ? AND " + finished,
            (oid, TEST_ORDER_PREFIX),
        )
    else:
        cur = _db_exec(
            "DELETE FROM fragment_deliveries WHERE " + finished,
            (TEST_ORDER_PREFIX,),
        )
    n = _rowcount(cur)
    return n if n > 0 else 0


# ── admin test send ───────────────────────────────────────────────────────
def _friendly_error(text):
    low = str(text or "").lower()
    if "insufficient" in low or "balance" in low and "low" in low:
        return "Недостатньо TON на гаманці Fragment. Поповніть гаманець і спробуйте ще раз."
    if "invalid_seed" in low or "invalid_wallet_seed" in low:
        return "Fragment не прийняв seed-фразу гаманця. Перевірте FRAGMENT_WALLET_SEED."
    if "user_not_found" in low or "recipient" in low and "not" in low:
        return "Fragment не знайшов отримувача з таким username."
    return ""


def admin_test_send(recipient_username, product_type, amount, payment_method=None):
    """Admin-only manual test purchase. Returns a dict safe to show in the admin UI."""
    kind = str(product_type or "").strip().lower()
    try:
        qty = int(str(amount).strip())
    except (TypeError, ValueError):
        return {"ok": False, "status": "invalid", "error": "Кількість має бути цілим числом"}
    if kind == "stars":
        if qty < MIN_STARS:
            return {"ok": False, "status": "invalid", "error": f"Мінімум {MIN_STARS} зірок"}
        item = {"kind": "stars", "stars": qty}
    elif kind == "premium":
        if qty not in PREMIUM_MONTHS:
            return {"ok": False, "status": "invalid", "error": "Premium доступний на 3, 6 або 12 місяців"}
        item = {"kind": "premium", "months": qty}
    else:
        return {"ok": False, "status": "invalid", "error": "Тип має бути stars або premium"}
    recipient = normalize_username(recipient_username)
    if not recipient:
        return {"ok": False, "status": "invalid", "error": "Вкажіть коректний Telegram username отримувача"}
    mode = None
    if payment_method is not None and str(payment_method).strip() != "":
        mode = _normalize_payment_method(payment_method)
        if not mode:
            return {"ok": False, "status": "invalid", "error": "Валюта має бути auto, usdt_ton або ton"}
    if not is_configured():
        return {"ok": False, "status": "not_configured",
                "error": "Fragment не налаштовано: додайте FRAGMENT_WALLET_SEED (або FRAGMENT_API_KEY) у змінні середовища Render"}
    if kind == "stars":
        cap = max_order_stars()
        if cap and qty > cap:
            return {"ok": False, "status": "over_cap", "error": f"Перевищено ліміт {cap} зірок на одну відправку"}
    estimate = _estimate_cost_ton(item)
    ton_cap = max_order_ton()
    if ton_cap:
        if estimate is None:
            return {"ok": False, "status": "over_cap", "error": "Не вдалося оцінити вартість у TON для перевірки ліміту"}
        if estimate > ton_cap:
            return {"ok": False, "status": "over_cap",
                    "error": f"Вартість ~{estimate:.3f} TON перевищує ліміт {ton_cap} TON"}

    test_id = "TEST-" + uuid.uuid4().hex[:10].upper()
    now = _now()
    _db_exec(
        "INSERT INTO fragment_deliveries (order_id, kind, recipient, quantity, months, provider, status, attempts, cost_ton, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (test_id, item["kind"], recipient, int(item.get("stars") or 0), int(item.get("months") or 0),
         provider_name(), "processing", 1, round(estimate, 6) if estimate is not None else None, now, now),
    )
    label = _item_label(item)
    try:
        result = _buy(item, recipient, test_id, mode=mode)
    except ProviderError as exc:
        status = "uncertain" if exc.uncertain else "failed"
        err = redact(str(exc))
        _update(test_id, status=status, error=err, **({"provider_ref": exc.ref} if exc.ref else {}))
        _notify_insufficient_balance(exc)
        friendly = _friendly_error(err) or f"Fragment повернув помилку: {err}"
        if status == "uncertain":
            friendly = "Результат невідомий (збій зв'язку або таймаут). Перевірте гаманець перед повторною спробою. " + friendly
        return {"ok": False, "status": status, "test_id": test_id, "error": redact(friendly)}
    except Exception as exc:
        err = redact(str(exc))
        _update(test_id, status="uncertain", error=err)
        return {"ok": False, "status": "uncertain", "test_id": test_id,
                "error": "Результат невідомий. Перевірте гаманець перед повторною спробою."}
    fields = {"status": "delivered", "error": "", "provider_ref": result.get("ref") or ""}
    if result.get("cost_ton") is not None:
        fields["cost_ton"] = result["cost_ton"]
    _update(test_id, **fields)
    used = result.get("payment_method") or ""
    used_label = {"usdt_ton": "USDT (TON)", "ton": "TON"}.get(used, "")
    return {"ok": True, "status": "delivered", "test_id": test_id,
            "message": f"Тестова відправка виконана: {label} → @{recipient}" + (f" · оплата: {used_label}" if used_label else ""),
            "payment_method": used,
            "provider_ref": result.get("ref") or ""}
